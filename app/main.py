from __future__ import annotations

import asyncio, contextvars, json, logging, os, re, time, uuid
from html import escape
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from openpyxl import load_workbook, Workbook
from psycopg.rows import dict_row
from app.faq_parser import parse_faq
from app.richtext import html_to_richtext

HOST=os.getenv('HOST','0.0.0.0'); PORT=int(os.getenv('PORT','3000'))
DB=os.getenv('DATABASE_URL','postgresql://seo:change-me@localhost:5432/seo')
DATA=Path(os.getenv('DATA_DIR','./data')); DATA.mkdir(parents=True,exist_ok=True)
API_VERSION=os.getenv('SHOPIFY_API_VERSION','2026-07')
FAQ_WRITES=os.getenv('FAQ_WRITES_ENABLED','true').lower()=='true'
STORES=json.loads(os.getenv('STORES_JSON','{}'))
FIELDS={
 'handle':('Slug recomendado','handle'), 'title':('H1','title'),
 'seoTitle':('Meta Title','seo.title'), 'seoDescription':('Meta Description','seo.description'),
 'descriptionHtml':('Descripción y Características Técnicas','descriptionHtml'),
 'shortDescription':('Descripción Corta','metafield:custom.descripcion_corta'),
 'faq':('FAQ','metafield:newgarden.faq')}
OPTIONAL_COLUMNS={'FAQ'}
REQUIRED=['URL Actual','Fecha de consulta','Slug actual',*[x[0] for x in FIELDS.values() if x[0] not in OPTIONAL_COLUMNS]]
def canon(h):
 # Tolera sufijos entre paréntesis ("Descripción y Características Técnicas (HTML)"), mayúsculas y espacios extra.
 return re.sub(r'\s+',' ',re.sub(r'\([^)]*\)','',str(h or ''))).strip().casefold()
# Otros nombres con los que llega una columna en los Excel.
ALIASES={'Preguntas Frecuentes - FAQs':'FAQ'}
CANON={**{canon(h):h for h in [*REQUIRED,*OPTIONAL_COLUMNS]},**{canon(a):h for a,h in ALIASES.items()}}

def db(): return psycopg.connect(DB, row_factory=dict_row)
def init_db():
 with db() as c:
  c.execute('''CREATE TABLE IF NOT EXISTS runs(id text primary key, store_code text not null, filename text not null, status text not null, created_at timestamptz not null, analyzed_at timestamptz, executed_at timestamptz, created_by text, total_rows int default 0, original_path text not null, rollback_of text, validation_errors jsonb not null default '[]'::jsonb, kind text not null default 'product')''')
  c.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'product'")
  c.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS validation_errors jsonb NOT NULL DEFAULT '[]'::jsonb")
  c.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS ignored_columns jsonb NOT NULL DEFAULT '[]'::jsonb")
  c.execute('''CREATE TABLE IF NOT EXISTS run_products(id bigserial primary key, run_id text references runs(id) on delete cascade, row_number int, product_id text, current_handle text, recommended_handle text, url_actual text, status text not null, before_json jsonb, proposed_json jsonb, after_json jsonb, changes_json jsonb, errors_json jsonb, included boolean default true)''')
  c.execute('''CREATE TABLE IF NOT EXISTS audit_log(id bigserial primary key, ts timestamptz not null default now(), request_id text, actor text not null, ip text, user_agent text, action text not null, run_id text, store_code text, status text not null default 'ok', detail jsonb not null default '{}'::jsonb)''')
  c.execute('CREATE INDEX IF NOT EXISTS audit_log_ts_idx ON audit_log(ts desc)')
  c.execute('CREATE INDEX IF NOT EXISTS audit_log_action_idx ON audit_log(action, ts desc)')
  c.execute('CREATE INDEX IF NOT EXISTS audit_log_run_idx ON audit_log(run_id)')
  # Append-only: el registro de auditoría no se puede modificar ni borrar desde la aplicación.
  c.execute("""CREATE OR REPLACE FUNCTION audit_log_immutable() RETURNS trigger AS $$ BEGIN RAISE EXCEPTION 'audit_log es de solo anadir'; END $$ LANGUAGE plpgsql""")
  c.execute('DROP TRIGGER IF EXISTS audit_log_no_change ON audit_log')
  c.execute('CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON audit_log FOR EACH ROW EXECUTE FUNCTION audit_log_immutable()')
init_db()

log=logging.getLogger('audit')
# Contexto de la petición en curso (copiado también a las tareas en segundo plano creadas desde ella).
AUDIT_CTX:contextvars.ContextVar[dict]=contextvars.ContextVar('audit_ctx',default={})
def audit(action,run_id=None,store_code=None,status='ok',**detail):
 """Registra un evento de uso. Nunca debe romper la operación auditada."""
 ctx=AUDIT_CTX.get()
 try:
  with db() as c: c.execute('insert into audit_log(request_id,actor,ip,user_agent,action,run_id,store_code,status,detail) values(%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)',(ctx.get('request_id'),ctx.get('actor') or 'system',ctx.get('ip'),ctx.get('user_agent'),action,run_id,store_code,status,json.dumps(detail,ensure_ascii=False,default=str)))
 except Exception: log.exception('No se pudo escribir en audit_log (%s)',action)

app=FastAPI(title='Newgarden SEO Updater',docs_url=None,redoc_url=None)
app.mount('/static', StaticFiles(directory=Path(__file__).parent/'static'), name='static')

@app.on_event('startup')
def recover_interrupted_runs():
 with db() as c:
  c.execute("update run_products set status='ERROR',errors_json='[\"El servidor se reinició durante la ejecución; comprobar Shopify antes de reintentar.\"]'::jsonb where status in ('UPDATING','REQUESTED') and run_id in (select id from runs where status='EXECUTING')")
  c.execute("update runs set status='COMPLETED_WITH_ERRORS' where status='EXECUTING'")

def request_actor(request):
 """Identidad del solicitante. Hoy: usuario Basic Auth o 'anonymous'. Cuando existan cuentas, resolverla solo aquí."""
 auth=request.headers.get('authorization','')
 if auth.startswith('Basic '):
  import base64
  try: return base64.b64decode(auth[6:]).decode().split(':',1)[0] or 'anonymous'
  except Exception: pass
 return 'anonymous'

@app.middleware('http')
async def internal_auth(request: Request, call_next):
 user=os.getenv('AUTH_USER',''); password=os.getenv('AUTH_PASSWORD','')
 path=request.url.path
 ctx={'request_id':uuid.uuid4().hex[:12],'ip':request.client.host if request.client else None,'user_agent':(request.headers.get('user-agent') or '')[:300],'actor':'anonymous'}
 if user and password and path not in ['/health']:
  auth=request.headers.get('authorization','')
  import base64
  try: valid=auth.startswith('Basic ') and base64.b64decode(auth[6:]).decode()==f'{user}:{password}'
  except Exception: valid=False
  if not valid:
   AUDIT_CTX.set({**ctx,'actor':request_actor(request)})
   audit('auth.failed',status='denied',method=request.method,path=path)
   return Response(status_code=401,headers={'WWW-Authenticate':'Basic realm="Newgarden interno"'})
 ctx['actor']=request_actor(request) if (user and password) else 'anonymous'
 AUDIT_CTX.set(ctx)
 return await call_next(request)

@app.get('/health')
def health():
 try:
  with db() as c: c.execute('select 1')
  return {'status':'ok','database':'ok'}
 except Exception: return JSONResponse({'status':'degraded','database':'unavailable'},status_code=503)

TOKEN_CACHE={}
def client_credentials_token(code,s):
 # Apps del Dev Dashboard (B2B, Web Corporativa): el token dura 24 h, se renueva con 5 min de margen.
 cached=TOKEN_CACHE.get(code)
 if cached and cached[1]-300>time.time(): return cached[0]
 cid=os.getenv(s.get('client_id_env','')); secret=os.getenv(s.get('client_secret_env',''))
 if not cid or not secret: raise HTTPException(503,f'Faltan las variables "{s.get("client_id_env")}" / "{s.get("client_secret_env")}" (client credentials) para la tienda {code}. Configúralas en .env y recrea el contenedor app.')
 try:
  r=httpx.post(f"https://{s['domain']}/admin/oauth/access_token",json={'grant_type':'client_credentials','client_id':cid,'client_secret':secret},timeout=30)
  token=r.json().get('access_token') if r.status_code==200 else None
  if not token: raise HTTPException(502,f'Shopify no concedió token a la app de la tienda {code} (HTTP {r.status_code}). Revisa el Client ID/secret y que la app esté instalada.')
  TOKEN_CACHE[code]=(token,time.time()+int(r.json().get('expires_in',3600)))
  return token
 except httpx.HTTPError as e: raise HTTPException(502,f'No se pudo contactar con Shopify para renovar el token de {code}.') from e

def store_cfg(code):
 s=STORES.get(code)
 if not s or not s.get('domain'): raise HTTPException(400,'Tienda no configurada en el servidor.')
 if s.get('client_id_env'): return s,client_credentials_token(code,s)
 env=s.get('token_env',''); token=os.getenv(env) if env else None
 if not token: raise HTTPException(503,f'Falta la variable de entorno "{env}" indicada en token_env para la tienda {code}. Configúrala en .env y recrea el contenedor app.')
 return s,token

async def gql(code, token, query, variables=None):
 s=STORES[code]; url=f"https://{s['domain']}/admin/api/{API_VERSION}/graphql.json"
 async with httpx.AsyncClient(timeout=45) as client:
  for attempt in range(6):
   r=await client.post(url,headers={'X-Shopify-Access-Token':token,'Content-Type':'application/json'},json={'query':query,'variables':variables or {}})
   if r.status_code in (401,403): raise HTTPException(502,'Shopify rechazó la autenticación o los permisos.')
   if r.status_code==429:
    if attempt==5: raise RuntimeError('Shopify mantiene el rate limit tras varios reintentos.')
    await asyncio.sleep(float(r.headers.get('Retry-After',min(2**attempt,20)))); continue
   r.raise_for_status(); body=r.json()
   errors=body.get('errors') or []
   throttled=any((e.get('extensions') or {}).get('code') in ('THROTTLED','RATE_LIMITED') for e in errors)
   if throttled and attempt<5:
    await asyncio.sleep(min(2**attempt,20)); continue
   if errors: raise RuntimeError('GraphQL: '+json.dumps(errors,ensure_ascii=False))
   return body['data']

def mf(alias,ns,key): return f'{alias}:metafield(namespace:"{ns}",key:"{key}"){{type value}}'
BASE='id handle title descriptionHtml seo{title description}'
# Metacampos por campo: (alias GraphQL, namespace, key, tipo, clave del snapshot, cabecera Matrixify)
META={
 'shortDescription':('short','custom','descripcion_corta','multi_line_text_field','shortDescription'),
 'faq':('faq','newgarden','faq','rich_text_field','faqRawValue'),
 'seoHeading':('seoh','custom','seo_title','single_line_text_field','seoHeading'),
 'seoSubtitle':('subt','custom','seo_subtitle','single_line_text_field','seoSubtitle'),
 'seoText':('text','custom','seo_text_collections_page','rich_text_field','seoTextRawValue')}
KINDS={
 'product':{'path':'products','owner':'PRODUCT','type':'Product','by':'productByIdentifier','ident':'ProductIdentifierInput','mut':'productUpdate','inp':'product','inptype':'ProductUpdateInput','label':'producto','single':'product',
  'metas':['shortDescription','faq'],
  'fields':[('handle','recommendedHandle','handle'),('title','title','title'),('seoTitle','seoTitle','seoTitle'),('seoDescription','seoDescription','seoDescription'),('descriptionHtml','descriptionHtml','descriptionHtml'),('shortDescription','shortDescription','shortDescription'),('faq','faqRaw','faqRawValue')]},
 # Colecciones: H1 -> title nativo, Meta Title -> seo.title y custom.seo_title, Meta Description -> seo.description, Descripción Corta -> custom.seo_subtitle,
 # Descripción Corta además -> descriptionHtml nativo (descripción de la colección).
 # Descripción HTML -> custom.seo_text_collections_page (rich text).
 'collection':{'path':'collections','owner':'COLLECTION','type':'Collection','by':'collectionByIdentifier','ident':'CollectionIdentifierInput','mut':'collectionUpdate','inp':'input','inptype':'CollectionInput','label':'colección','single':'collection',
  'metas':['seoHeading','seoSubtitle','seoText'],
  'fields':[('handle','recommendedHandle','handle'),('seoTitle','seoTitle','seoTitle'),('seoDescription','seoDescription','seoDescription'),('title','title','title'),('seoHeading','seoTitle','seoHeading'),('seoSubtitle','shortDescription','seoSubtitle'),('descriptionHtml','shortDescription','descriptionHtml'),('seoText','descriptionHtml','seoTextRawValue')]}}
for _k in KINDS.values():
 frag=BASE+' '+' '.join(mf(META[f][0],*META[f][1:3]) for f in _k['metas'])
 _k['lookup']='query($identifier: %s!){ %s(identifier:$identifier){ %s } }'%(_k['ident'],_k['by'],frag)
 _k['node']='query($id:ID!){node(id:$id){... on %s{%s}}}'%(_k['type'],frag)
 _k['update']='mutation($%s:%s!){ %s(%s:$%s){ %s{%s} userErrors{field message} } }'%(_k['inp'],_k['inptype'],_k['mut'],_k['inp'],_k['inp'],_k['single'],frag)
 _k['defs']='query{'+' '.join('%s:metafieldDefinitions(first:1,ownerType:%s,namespace:"%s",key:"%s"){nodes{type{name}}}'%(META[f][0],_k['owner'],META[f][1],META[f][2]) for f in _k['metas'])+'}'

def val(v):
 if v is None:return ''
 return str(v).strip()
def parse_xlsx(data:bytes):
 try: wb=load_workbook(filename=__import__('io').BytesIO(data),read_only=True,data_only=True)
 except Exception as e: raise HTTPException(400,'El archivo no es un XLSX válido.') from e
 ws=wb.active
 rows=ws.iter_rows(values_only=True)
 header=next(rows,None)
 if not header: raise HTTPException(400,'La hoja está vacía.')
 headers=[canon(x) for x in header]
 names=[CANON.get(h,h) for h in headers]
 duplicates=sorted({n for n in names if n and names.count(n)>1})
 if duplicates: raise HTTPException(400,'Encabezados duplicados: '+', '.join(duplicates))
 missing=[h for h in REQUIRED if h not in names]
 if missing: raise HTTPException(400,'Faltan columnas requeridas: '+', '.join(missing))
 ix={CANON[h]:i for i,h in enumerate(headers) if h in CANON}; result=[]; errors=[]; handles={}
 def raw(row,name): 
  i=ix.get(name); v=row[i] if i is not None and i<len(row) else None
  return None if v is None else str(v)
 for rn,row in enumerate(rows,2):
  if not any(x is not None and str(x).strip() for x in row): continue
  d=lambda name: val(raw(row,name))
  slug=d('Slug actual')
  if not slug: errors.append(f'Fila {rn}: Slug actual vacío'); continue
  if slug in handles: errors.append(f'Fila {rn}: Slug actual duplicado ({slug})')
  handles[slug]=rn
  result.append({'rowNumber':rn,'urlActual':d('URL Actual'),'fechaConsulta':d('Fecha de consulta'),'currentHandle':slug,'recommendedHandle':d('Slug recomendado'),
   'title':d('H1'),'seoTitle':d('Meta Title'),'seoDescription':d('Meta Description'),'descriptionHtml':raw(row,'Descripción y Características Técnicas') or '','shortDescription':raw(row,'Descripción Corta') or '','faqRaw':raw(row,'FAQ') or ''})
 kinds={('collection' if '/collections/' in r['urlActual'] else 'product' if '/products/' in r['urlActual'] else None) for r in result}-{None}
 if len(kinds)>1: raise HTTPException(400,'El archivo mezcla URLs de productos y de colecciones; sube un archivo para cada tipo.')
 kind=kinds.pop() if kinds else 'product'
 # Columnas que no se van a escribir: se avisa en el análisis para que no se pierdan en silencio.
 ignored=[str(original).strip() for original,h in zip(header,headers) if h and (h not in CANON or (kind=='collection' and CANON[h]=='FAQ'))]
 return result,errors,kind,ignored

def snapshot(p):
 mv=lambda a:(p.get(a) or {}).get('value')
 return {'productId':p['id'],'handle':p['handle'],'title':p['title'],'descriptionHtml':p.get('descriptionHtml') or '', 'seoTitle':(p.get('seo') or {}).get('title'),'seoDescription':(p.get('seo') or {}).get('description'),'shortDescription':mv('short'),'faqRawValue':mv('faq'),'seoHeading':mv('seoh'),'seoSubtitle':mv('subt'),'seoTextRawValue':mv('text')}
def normalize(field,v):
 if v is None:return None
 if field in ('title','seoTitle','seoDescription','seoHeading','seoSubtitle'): return re.sub(r'\r\n?','\n',v).rstrip()
 if field=='descriptionHtml':
  # Shopify reformatea el HTML al guardarlo (p. ej. inserta saltos de línea tras <li>); comparar sin whitespace.
  return re.sub(r'\s+','',v)
 if field in ('faq','seoText'):
  # JSON rich text: comparar estructura, no el orden de claves que devuelva Shopify.
  try: return json.dumps(json.loads(v),sort_keys=True,ensure_ascii=False)
  except Exception: return v
 return v
def changes_for(src,before,duplicate_handles,kind='product'):
 proposed={k:src.get(k) for k in ['recommendedHandle','title','seoTitle','seoDescription','descriptionHtml','shortDescription','faqRaw']}
 out=[]; errs=[]
 for field,sourcekey,target in KINDS[kind]['fields']:
  new=src.get(sourcekey)
  if new is None or not str(new).strip(): continue
  if field=='handle':
   new=new.strip().lower()
   if not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*',new): errs.append('Handle recomendado inválido'); continue
   if new in duplicate_handles: errs.append(f'Handle recomendado duplicado: {new}'); continue
  if field in ('seoHeading','seoSubtitle'): new=re.sub(r'\s+',' ',new).strip()
  if field=='faq':
   if not FAQ_WRITES: errs.append('Escritura FAQ deshabilitada por configuración del servidor.'); continue
   try:
    new=parse_faq(new)
   except ValueError as exc: errs.append(f'FAQ no válida: {exc}'); continue
  if field=='seoText':
   try: new=html_to_richtext(new)
   except ValueError as exc: errs.append(f'Descripción HTML no convertible a rich text: {exc}'); continue
  old=before.get(target)
  if field in ('faq','seoText') and old:
   try: old=json.dumps(json.loads(old),ensure_ascii=False,separators=(',',':'))
   except Exception: pass
  if normalize(field,old)!=normalize(field,new): out.append({'field':field,'before':old,'after':new,'target':target})
 return out,errs,proposed

@app.get('/',response_class=HTMLResponse)
def home():
 audit('page.view')
 stores=''.join(f'<option value="{escape(str(k), quote=True)}">{escape(str(v.get("name",k)))}</option>' for k,v in STORES.items())
 return (Path(__file__).parent/'templates'/'index.html').read_text(encoding='utf-8').replace('{{stores}}',stores)

def row_out(r):
 return {'id':r['id'],'rowNumber':r['row_number'],'productId':r['product_id'],'currentHandle':r['current_handle'],'recommendedHandle':r['recommended_handle'],'urlActual':r['url_actual'],'status':r['status'],'before':r['before_json'],'proposed':r['proposed_json'],'after':r['after_json'],'changes':r['changes_json'] or [],'errors':r['errors_json'] or [],'included':r['included']}
def get_run(run_id):
 with db() as c:
  run=c.execute('select * from runs where id=%s',(run_id,)).fetchone()
  if not run: raise HTTPException(404,'Run no encontrado')
  products=c.execute('select * from run_products where run_id=%s order by row_number',(run_id,)).fetchall()
 return run,[row_out(p) for p in products]
def run_response(r,products):
 summary={'total':len(products),'found':sum(bool(p['productId']) for p in products),'notFound':sum(p['status']=='NOT_FOUND' for p in products),'withChanges':sum(bool(p['changes']) and p['status'] in ('READY','BLOCKED','VERIFIED') for p in products),'noChanges':sum(p['status']=='NO_CHANGES' for p in products),'blocked':sum(p['status']=='BLOCKED' for p in products),'verified':sum(p['status']=='VERIFIED' for p in products),'ready':r['status']=='ANALYZED' and any(p['status']=='READY' and p['included'] for p in products)}
 return {'id':r['id'],'kind':r.get('kind') or 'product','store_code':r['store_code'],'status':r['status'],'rollbackOf':r.get('rollback_of'),'summary':summary,'products':products,'validationErrors':r.get('validation_errors') or [],'ignoredColumns':r.get('ignored_columns') or []}

@app.post('/api/runs/analyze')
async def analyze(store_code:str=Form(...),file:UploadFile=File(...)):
 if not file.filename.lower().endswith('.xlsx'):
  audit('run.analyze',store_code=store_code,status='rejected',filename=Path(file.filename).name,reason='extension'); raise HTTPException(400,'Solo se aceptan archivos .xlsx')
 raw=await file.read()
 if len(raw)>25*1024*1024:
  audit('run.analyze',store_code=store_code,status='rejected',filename=Path(file.filename).name,reason='size',bytes=len(raw)); raise HTTPException(413,'El XLSX supera 25 MB')
 source,errors,kind,ignored=parse_xlsx(raw); K=KINDS[kind]
 rid=str(uuid.uuid4()); path=DATA/f'{rid}.xlsx'; path.write_bytes(raw)
 with db() as c: c.execute('insert into runs(id,store_code,filename,status,created_at,created_by,total_rows,original_path,kind) values(%s,%s,%s,%s,%s,%s,%s,%s,%s)',(rid,store_code,Path(file.filename).name,'ANALYZING',datetime.now(timezone.utc),os.getenv('AUTH_USER','internal'),len(source),str(path),kind))
 normalized_recs=[p['recommendedHandle'].strip().lower() for p in source if p['recommendedHandle']]
 duplicate={v for v in normalized_recs if normalized_recs.count(v)>1}
 try:
  cfg,token=store_cfg(store_code)
  # Validate metafield definitions up front; a missing/mismatched definition blocks its field only.
  data=await gql(store_code,token,K['defs'])
  defs={f:bool(data[META[f][0]]['nodes'] and data[META[f][0]]['nodes'][0]['type']['name']==META[f][3]) for f in K['metas']}
 except Exception as e:
  with db() as c: c.execute("update runs set status='FAILED' where id=%s",(rid,))
  audit('run.analyze',run_id=rid,store_code=store_code,status='error',filename=Path(file.filename).name,error=str(e)[:500])
  raise HTTPException(502,'No se pudo validar la conexión Shopify o las definiciones metafield: '+str(e))
 for src in source:
  errs=[]; before=None; product_id=None; changes=[]; state='PENDING'
  try:
   data=await gql(store_code,token,K['lookup'],{'identifier':{'handle':src['currentHandle']}})
   prod=data[K['by']]
   if not prod:
    # El handle del Excel puede haberse renombrado en Shopify: se sigue el redirect que Shopify creó.
    red=(await gql(store_code,token,'query($q:String!){urlRedirects(first:1,query:$q){nodes{path target}}}',{'q':'path:"/%s/'%K['path']+src['currentHandle']+'"'}))['urlRedirects']['nodes']
    m=re.fullmatch(r'/%s/([^/?#]+)'%K['path'],red[0]['target']) if red and red[0]['path']=='/%s/'%K['path']+src['currentHandle'] else None
    if m:
     prod=(await gql(store_code,token,K['lookup'],{'identifier':{'handle':m.group(1)}}))[K['by']]
     if prod and src['recommendedHandle'].strip().lower()==src['currentHandle']: src={**src,'recommendedHandle':prod['handle']}
   if not prod: state='NOT_FOUND'; errs.append(f"No existe {K['label']} con Slug actual.")
   else:
    before=snapshot(prod); product_id=before['productId']
    # Definition checks prevent writes to incompatible custom fields.
    changes,errs,proposed=changes_for(src,before,duplicate,kind)
    for f in K['metas']:
     if not defs[f] and any(c['field']==f for c in changes):
      changes=[c for c in changes if c['field']!=f]; errs.append(f"Definición {META[f][1]}.{META[f][2]} ausente o tipo incorrecto ({META[f][3]})")
    critical=any('ocupado' in x or 'duplicado' in x or 'inválido' in x for x in errs)
    if not changes and not errs: state='NO_CHANGES'
    elif critical or (errs and not changes): state='BLOCKED'
    elif changes: state='READY'
    else: state='BLOCKED'
    # Handle occupancy check via exact identifier; never use it to resolve this row's product.
    hc=next((c for c in changes if c['field']=='handle'),None)
    if hc:
     occupied=(await gql(store_code,token,K['lookup'],{'identifier':{'handle':hc['after']}}))[K['by']]
     if occupied and occupied['id']!=product_id: changes.remove(hc); errs.append(f"Handle recomendado ocupado por otra {K['label']} de Shopify" if kind=='collection' else 'Handle recomendado ocupado por otro producto Shopify'); state='BLOCKED'
  except Exception as e: state='ERROR'; errs.append(str(e))
  with db() as c:
   c.execute('insert into run_products(run_id,row_number,product_id,current_handle,recommended_handle,url_actual,status,before_json,proposed_json,changes_json,errors_json) values(%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb)',(rid,src['rowNumber'],product_id,src['currentHandle'],src['recommendedHandle'] or None,src['urlActual'],state,json.dumps(before) if before else None,json.dumps(src),json.dumps(changes),json.dumps(errs)))
 with db() as c:
  final='VALIDATION_FAILED' if errors else 'ANALYZED'
  c.execute("update runs set status=%s,analyzed_at=now(),validation_errors=%s::jsonb,ignored_columns=%s::jsonb where id=%s",(final,json.dumps(errors),json.dumps(ignored),rid))
 run,ps=get_run(rid)
 audit('run.analyze',run_id=rid,store_code=store_code,status='ok' if final=='ANALYZED' else 'validation_failed',filename=Path(file.filename).name,kind=kind,rows=len(source),bytes=len(raw),validation_errors=len(errors),ignored_columns=ignored,ready=sum(p['status']=='READY' for p in ps))
 return run_response(run,ps)

@app.get('/api/runs')
def runs():
 audit('run.list')
 with db() as c: return [dict(x) for x in c.execute('select id,store_code,status,created_at,total_rows from runs order by created_at desc limit 100').fetchall()]
@app.get('/api/runs/{rid}')
def run_detail(rid):
 r,p=get_run(rid); audit('run.view',run_id=rid,store_code=r['store_code']); return run_response(r,p)
@app.patch('/api/products/{pid}')
async def include(pid:int,request:Request):
 body=await request.json()
 with db() as c:
  changed=c.execute('update run_products set included=%s where id=%s returning id',(bool(body.get('included')),pid)).fetchone()
 if not changed: raise HTTPException(404,'Producto no encontrado')
 audit('product.include',included=bool(body.get('included')),run_product_id=pid)
 return {'ok':True}

def build_input(p,current=None):
 inp={'id':p['product_id']}
 for ch in p['changes_json'] or []:
  f=ch['field']; v=ch['after']
  if f in ('title','descriptionHtml'): inp[f]=v
  elif f=='handle': inp['handle']=v; inp['redirectNewHandle']=True
  elif f in ('seoTitle','seoDescription'):
   inp.setdefault('seo',{})['title' if f=='seoTitle' else 'description']=v
  elif f in META: inp.setdefault('metafields',[]).append({'namespace':META[f][1],'key':META[f][2],'type':META[f][3],'value':v})
 # ProductUpdateInput.seo / CollectionInput.seo replace the whole object: a missing subfield is cleared in Shopify.
 # Always resend the untouched one from the live snapshot.
 if 'seo' in inp and current:
  for key,field in (('title','seoTitle'),('description','seoDescription')):
   if key not in inp['seo'] and current.get(field) is not None: inp['seo'][key]=current[field]
 return inp
@app.post('/api/runs/{rid}/execute')
async def execute(rid):
 run,ps=get_run(rid)
 if run['status']!='ANALYZED': raise HTTPException(409,'Solo se puede ejecutar un análisis válido.')
 if not any(p['status']=='READY' and p['included'] for p in ps): raise HTTPException(409,'No hay productos listos e incluidos para ejecutar.')
 store_cfg(run['store_code'])
 with db() as c:c.execute("update runs set status='EXECUTING' where id=%s",(rid,))
 audit('run.execute',run_id=rid,store_code=run['store_code'],rollback_of=run.get('rollback_of'),products=sum(p['status']=='READY' and p['included'] for p in ps))
 asyncio.create_task(execute_worker(rid))
 return {'id':rid,'status':'EXECUTING'}

async def execute_worker(rid):
 run,ps=get_run(rid)
 cfg,token=store_cfg(run['store_code'])
 K=KINDS[run.get('kind') or 'product']
 overall='COMPLETED'
 for p in ps:
  if p['status']!='READY' or not p['included']: continue
  try:
   now=(await gql(run['store_code'],token,K['lookup'],{'identifier':{'handle':p['currentHandle']}}))[K['by']]
   # If handle was changed after analysis, resolve only by GID to preserve identity.
   if not now or now['id']!=p['productId']:
    # GID direct lookup
    now=(await gql(run['store_code'],token,K['node'],{'id':p['productId']}))['node']
   actual=snapshot(now) if now else None
   if not actual or any(normalize(ch['field'],actual.get(ch['target']))!=normalize(ch['field'],ch['before']) for ch in p['changes']):
    with db() as c: c.execute("update run_products set status='STALE_DATA',errors_json=%s::jsonb where id=%s",(json.dumps(['Shopify cambió desde el análisis; se omitió la escritura.']),p['id']))
    overall='COMPLETED_WITH_ERRORS'; audit('product.update',run_id=rid,store_code=run['store_code'],status='stale',product_id=p['productId'],handle=p['currentHandle']); continue
   with db() as c:c.execute("update run_products set status='UPDATING' where id=%s",(p['id'],))
   data=await gql(run['store_code'],token,K['update'],{K['inp']:build_input({'product_id':p['productId'],'changes_json':p['changes']},actual)})
   result=data[K['mut']]; user_errors=result.get('userErrors') or []
   if user_errors: raise RuntimeError(json.dumps(user_errors,ensure_ascii=False))
   # verify by GID: this remains valid after a handle change.
   afternode=(await gql(run['store_code'],token,K['node'],{'id':p['productId']}))['node']
   after=snapshot(afternode)
   failed=[ch['field'] for ch in p['changes'] if normalize(ch['field'],after.get(ch['target']))!=normalize(ch['field'],ch['after'])]
   changed={ch['field'] for ch in p['changes']}
   failed+=[f'{f} (borrado sin pedirlo)' for f in ('seoTitle','seoDescription') if f not in changed and normalize(f,after.get(f))!=normalize(f,actual.get(f))]
   if failed: status='VERIFICATION_FAILED'; overall='COMPLETED_WITH_ERRORS'; errs=[f'Verificación no coincide: {", ".join(failed)}']
   else: status='VERIFIED'; errs=[]
   audit('product.update',run_id=rid,store_code=run['store_code'],status='ok' if status=='VERIFIED' else 'verification_failed',product_id=p['productId'],handle=p['currentHandle'],fields=[ch['field'] for ch in p['changes']],errors=errs)
   with db() as c:c.execute('update run_products set status=%s,after_json=%s::jsonb,errors_json=%s::jsonb where id=%s',(status,json.dumps(after),json.dumps(errs),p['id']))
  except Exception as e:
   overall='COMPLETED_WITH_ERRORS'; audit('product.update',run_id=rid,store_code=run['store_code'],status='error',product_id=p['productId'],handle=p['currentHandle'],error=str(e)[:500])
   with db() as c:c.execute("update run_products set status='ERROR',errors_json=%s::jsonb where id=%s",(json.dumps([str(e)]),p['id']))
 with db() as c:
  c.execute('update runs set status=%s,executed_at=now() where id=%s',(overall,rid))
  if run['rollback_of'] and overall=='COMPLETED': c.execute("update runs set status='ROLLED_BACK' where id=%s",(run['rollback_of'],))
 audit('run.finish',run_id=rid,store_code=run['store_code'],status='ok' if overall=='COMPLETED' else 'with_errors',result=overall)
 return {'id':rid,'status':overall}

@app.post('/api/runs/{rid}/rollback')
async def rollback(rid):
 original,products=get_run(rid)
 if original['status'] not in ('COMPLETED','COMPLETED_WITH_ERRORS','ROLLED_BACK'):
  raise HTTPException(409,'Solo se puede revertir una ejecución que haya terminado.')
 candidates=[p for p in products if p['status']=='VERIFIED' and p['after'] and p['included']]
 if not candidates: raise HTTPException(409,'No hay productos verificados para revertir.')
 new_id=str(uuid.uuid4())
 with db() as c:
  c.execute("insert into runs(id,store_code,filename,status,created_at,created_by,total_rows,original_path,rollback_of,kind) values(%s,%s,%s,'ANALYZED',now(),%s,%s,%s,%s,%s)",(new_id,original['store_code'],f'Rollback de {rid}',os.getenv('AUTH_USER','internal'),len(candidates),original['original_path'],rid,original.get('kind') or 'product'))
  for p in candidates:
   reverse=[]
   for ch in p['changes']:
    reverse.append({**ch,'before':ch['after'],'after':ch['before']})
   c.execute('''insert into run_products(run_id,row_number,product_id,current_handle,recommended_handle,url_actual,status,before_json,proposed_json,changes_json,errors_json)
    values(%s,%s,%s,%s,%s,%s,'READY',%s::jsonb,%s::jsonb,%s::jsonb,'[]'::jsonb)''',
    (new_id,p['rowNumber'],p['productId'],p['after']['handle'],p['before']['handle'],p['urlActual'],json.dumps(p['after']),json.dumps({'rollbackOf':rid}),json.dumps(reverse)))
 original2,ps=get_run(new_id)
 audit('run.rollback',run_id=new_id,store_code=original['store_code'],rollback_of=rid,products=len(candidates))
 return run_response(original2,ps)

@app.get('/api/runs/{rid}/matrixify')
def matrixify(rid):
 run,ps=get_run(rid)
 wb=Workbook(); ws=wb.active; ws.title='Collections' if run.get('kind')=='collection' else 'Products'
 eligible=[p for p in ps if p['status']=='READY' and p['included']]
 audit('run.export_matrixify',run_id=rid,store_code=run['store_code'],products=len(eligible))
 names={'handle':'Handle','title':'Title','descriptionHtml':'Body HTML','seoTitle':'SEO Title','seoDescription':'SEO Description',**{f:f'Metafield: {m[1]}.{m[2]} [{m[3]}]' for f,m in META.items()}}
 fields=list(dict.fromkeys(ch['field'] for p in eligible for ch in p['changes']))
 headers=['ID','Handle']+[names[f] for f in fields]; ws.append(headers)
 for p in eligible:
  byfield={ch['field']:ch for ch in p['changes']}; before=p['before'] or {}; values=[]
  values.append(p['productId'].rsplit('/',1)[-1])
  values.append(byfield['handle']['after'] if 'handle' in byfield else p['currentHandle'])
  for f in fields:
   if f in byfield: values.append(byfield[f]['after'])
   else:
    target=next(t for fl,_,t in KINDS[run.get('kind') or 'product']['fields'] if fl==f)
    values.append(before.get(target))
  ws.append(values)
 import io
 bio=io.BytesIO();wb.save(bio)
 return Response(bio.getvalue(),media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',headers={'Content-Disposition':f'attachment; filename="matrixify-{rid}.xlsx"'})

@app.get('/audit',response_class=HTMLResponse)
def audit_page():
 audit('page.audit')
 return (Path(__file__).parent/'templates'/'audit.html').read_text(encoding='utf-8')

def audit_query(limit,before_id,action,actor,run_id,status,since):
 where=[];args=[]
 for col,v in (('action',action),('actor',actor),('run_id',run_id),('status',status)):
  if v: where.append(f'{col}=%s'); args.append(v)
 if before_id: where.append('id<%s'); args.append(before_id)
 if since:
  try: args.append(datetime.fromisoformat(since)); where.append('ts>=%s')
  except ValueError: raise HTTPException(400,'since debe ser una fecha ISO 8601')
 args.append(limit)
 with db() as c: return c.execute('select * from audit_log'+(' where '+' and '.join(where) if where else '')+' order by id desc limit %s',args).fetchall()

@app.get('/api/audit')
def audit_list(limit:int=100,before_id:int|None=None,action:str|None=None,actor:str|None=None,run_id:str|None=None,status:str|None=None,since:str|None=None):
 """Consulta del registro de auditoría (más reciente primero). Paginación por before_id."""
 return audit_query(max(1,min(limit,1000)),before_id,action,actor,run_id,status,since)

def csv_safe(v):
 # Evita inyección de fórmulas al abrir el CSV en Excel/Sheets.
 v='' if v is None else str(v)
 return "'"+v if v[:1] in ('=','+','-','@','\t','\r') else v

@app.get('/api/audit.csv')
def audit_csv(action:str|None=None,actor:str|None=None,run_id:str|None=None,status:str|None=None,since:str|None=None,limit:int=50000):
 """Exporta el registro (mismos filtros que /api/audit) a CSV UTF-8 con BOM, para abrir directamente en Excel."""
 import csv, io
 rows=audit_query(max(1,min(limit,100000)),None,action,actor,run_id,status,since)
 buf=io.StringIO(); w=csv.writer(buf)
 w.writerow(['id','fecha_utc','usuario','ip','user_agent','accion','resultado','tienda','run_id','request_id','detalle'])
 for r in rows:
  w.writerow([r['id'],r['ts'].astimezone(timezone.utc).isoformat(timespec='seconds'),*[csv_safe(r[k]) for k in ('actor','ip','user_agent','action','status','store_code','run_id','request_id')],csv_safe(json.dumps(r['detail'],ensure_ascii=False))])
 audit('audit.export',rows=len(rows),action_filter=action,actor_filter=actor,run_filter=run_id,status_filter=status,since=since)
 return Response(('\ufeff'+buf.getvalue()).encode('utf-8'),media_type='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename="auditoria-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.csv"'})
