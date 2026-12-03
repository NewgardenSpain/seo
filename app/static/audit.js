const $ = (s) => document.querySelector(s);
const PAGE = 100;
const actionNames = {
  'page.view': 'Abrir la herramienta', 'page.audit': 'Abrir auditoría', 'auth.failed': 'Acceso denegado',
  'run.list': 'Listar histórico', 'run.view': 'Ver run', 'run.analyze': 'Analizar archivo',
  'product.include': 'Incluir/excluir fila', 'run.execute': 'Ejecutar run', 'product.update': 'Actualizar producto',
  'run.finish': 'Fin de ejecución', 'run.rollback': 'Crear rollback', 'run.export_matrixify': 'Exportar Matrixify', 'audit.export': 'Exportar auditoría (CSV)',
};
const statusNames = {
  ok: 'Correcto', denied: 'Denegado', rejected: 'Rechazado', error: 'Error', stale: 'Datos modificados',
  verification_failed: 'Verificación fallida', validation_failed: 'Validación fallida', with_errors: 'Con errores',
};
const badClass = new Set(['denied', 'rejected', 'error', 'stale', 'verification_failed', 'validation_failed', 'with_errors']);
let rows = [];
let lastId = null;

function esc(v) {
  const m = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  return String(v ?? '').replace(/[&<>"']/g, (c) => m[c]);
}
function query(beforeId, limit = PAGE) {
  const p = new URLSearchParams(); if (limit) p.set('limit', limit);
  for (const [k, id] of [['action', 'f-action'], ['status', 'f-status'], ['actor', 'f-actor'], ['run_id', 'f-run']]) {
    const v = $('#' + id).value.trim(); if (v) p.set(k, v);
  }
  const since = $('#f-since').value; if (since) p.set('since', new Date(since).toISOString());
  if (beforeId) p.set('before_id', beforeId);
  return p;
}
function fillOptions(sel, values, names) {
  const current = sel.value; const known = new Set([...sel.options].map((o) => o.value));
  for (const v of values) if (v && !known.has(v)) sel.add(new Option(names[v] || v, v));
  sel.value = current;
}
function render() {
  $('#audit-rows').innerHTML = rows.map((r) => {
    const d = r.detail && Object.keys(r.detail).length ? JSON.stringify(r.detail, null, 1) : '';
    return `<tr><td>${esc(new Date(r.ts).toLocaleString('es-ES'))}</td><td>${esc(r.actor)}</td><td>${esc(r.ip)}</td>
      <td>${esc(actionNames[r.action] || r.action)}<span class="preview">${esc(r.action)}</span></td>
      <td><span class="badge${badClass.has(r.status) ? ' danger' : ''}">${esc(statusNames[r.status] || r.status)}</span></td>
      <td>${esc(r.store_code)}</td>
      <td>${r.run_id ? `<span class="preview">${esc(r.run_id)}</span>` : ''}${d ? `<details><summary>Detalle</summary><pre class="value-text">${esc(d)}</pre></details>` : ''}</td></tr>`;
  }).join('');
}
async function load(append = false) {
  $('#audit-error').textContent = '';
  try {
    const res = await fetch('/api/audit?' + query(append ? lastId : null));
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `Error ${res.status}`);
    const data = await res.json();
    rows = append ? rows.concat(data) : data;
    lastId = rows.length ? rows[rows.length - 1].id : null;
    fillOptions($('#f-action'), rows.map((r) => r.action), actionNames);
    fillOptions($('#f-status'), rows.map((r) => r.status), statusNames);
    render();
    $('#audit-caption').textContent = rows.length ? `${rows.length} eventos (más recientes primero)` : 'Sin eventos para estos filtros';
    $('#audit-more').hidden = data.length < PAGE;
  } catch (e) { $('#audit-error').textContent = e.message; }
}
$('#audit-filters').addEventListener('submit', (e) => { e.preventDefault(); load(); });
$('#audit-csv').addEventListener('click', () => { window.location.href = '/api/audit.csv?' + query(null, null); });
$('#audit-more').addEventListener('click', () => load(true));
load();
