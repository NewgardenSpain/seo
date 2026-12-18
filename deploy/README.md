# Despliegue de seo-updater con ng-deploy

App privada (SSO de Entra) en `https://cloud-seo.newgarden.es`. Sustituye al servidor LAN y al workflow de GitHub Actions (retirado: un `push` ya no despliega nada).

## Credenciales: Platform es la única fuente
La app no guarda credenciales de Shopify. Pide a Platform (`POST /v1/credentials/shopify/token`) un token por tienda y lo cachea en memoria. `STORES_JSON` solo contiene código, nombre y dominio de cada tienda (no es secreto).

En el repo de platform (`~/platform`), una sola vez:
```bash
C='docker compose run --rm -T --no-deps api node dist/cli.js'
$C app:add seo "SEO Updater"
$C token:issue seo seo-vps                      # se muestra una sola vez → PLATFORM_TOKEN
$C grant:add seo shopify token --org europa     # repetir con usa, uk, mx (o --shop <dominio> para acotar)
```
Solo el permiso `token`; esta app no necesita `read`.

## Secretos (root, 0400, `/etc/newgarden/apps/seo/`)
| Fichero | Contenido |
|---|---|
| `postgres_password` | `openssl rand -hex 32` |
| `app.env` | `DATABASE_URL=postgresql://seo:<postgres_password>@db:5432/seo`, `PLATFORM_URL=https://cloud-platform-api.newgarden.es`, `PLATFORM_TOKEN=ngs_…`, `STORES_JSON={"ES":{"name":"España","domain":"….myshopify.com"}}`, `SHOPIFY_API_VERSION=2026-07`, `FAQ_WRITES_ENABLED=true` |

## Alta
```bash
docker build -t newgarden-seo-updater:1.0.0 .
ng-deploy seo --compose deploy/compose.yml --service app --port 3000 --health-path /health --private --local --dry-run
ng-deploy seo --compose deploy/compose.yml --service app --port 3000 --health-path /health --private --local
ng-check seo && ng-health seo --external
```

## Acceso e identidad
Privado con SSO de Entra. El middleware toma el actor de `X-Auth-Request-Email` (lo fija el perímetro) y rechaza con 401 lo que llegue sin identidad (`SEO_REQUIRE_IDENTITY=1`; solo `/health` queda exento). Es seguro porque la app no publica puertos y solo es alcanzable desde Traefik. `audit_log.actor` y `runs.created_by` guardan el correo de cada usuario. Cualquier usuario autorizado en Entra puede usar la app; no hay roles de negocio.

## Migración de datos (requiere autorización específica)
Los runs y la auditoría actuales están en el Postgres del servidor LAN y los Excel en su volumen `seo_data`. Antes de apagarlo:
```bash
# en el servidor antiguo
scripts/backup-postgres.sh ./backups                         # volcado -Fc
docker run --rm -v <proyecto>_seo_data:/d -v "$PWD":/o alpine tar czf /o/seo_data.tgz -C /d .
# en el nuevo, con la app parada y la base vacía
docker exec -i seo-db-1 pg_restore -U seo -d seo --no-owner --clean --if-exists < seo-XXXX.dump
```
El volcado contiene `audit_log` (append-only: el trigger se recrea con `init_db`). No está probado en este servidor.

## Actualizar
```bash
docker build -t newgarden-seo-updater:1.0.1 .   # y subir la etiqueta en deploy/compose.yml
ng-update seo --compose deploy/compose.yml --local --data-external
```
