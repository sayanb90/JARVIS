/* JARVIS admin: data browser, read-only SQL console, subscription list.  Plain JS, no libraries. */
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const fmtInt = (x) => (x == null ? '–' : Math.round(x).toLocaleString('en-IN'));
const state = { tab: 'data', catalog: [], service: null, vendor: '', table: null, day: null, page: 1, size: 200, symbol: '', order: 'stored',
                qpage: 1, sql: '', subs: null, subSub: 'eq', eqFilter: '', eqPage: 1, plan: null };
let req = 0;

async function api(path, params, body, extraHeaders) {
  const opt = body ? { method: 'POST', headers: { 'content-type': 'application/json', 'x-jarvis-admin': '1', ...(extraHeaders || {}) }, body: JSON.stringify(body) } : {};
  const r = await fetch(path + (params ? '?' + new URLSearchParams(params) : ''), opt);
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (e) { /* not json */ }
    throw new Error(msg);
  }
  return r.json();
}
function setStatus(t, kind = 'ok') { $('status').textContent = t; $('context').className = 'context' + (kind === 'err' ? ' err' : kind === 'busy' ? ' busy' : ''); }
const fail = (e) => setStatus(e.message || String(e), 'err');
const fill = (el, items, sel) => { el.innerHTML = items.map(([v, l]) => `<option value="${esc(v)}">${esc(l)}</option>`).join(''); if (sel != null) el.value = sel; };

function readHash() { return Object.fromEntries(new URLSearchParams(location.hash.slice(1)).entries()); }
function writeHash() {
  const p = { tab: state.tab };
  if (state.tab === 'data') Object.assign(p, { service: state.service || '', table: state.table || '', day: state.day || '', page: state.page,
                                                size: state.size, symbol: state.symbol, order: state.order, vendor: state.vendor });
  if (state.tab === 'subs') p.sub = state.subSub;
  history.replaceState(null, '', '#' + new URLSearchParams(p).toString());
}

/* ---------------------------------------------------------------- shared grid + pager */
function renderGrid(tableEl, columns, rows, firstRow = 1) {
  if (!columns.length) { tableEl.innerHTML = '<tbody><tr><td class="null">No rows.</td></tr></tbody>'; return; }
  const numeric = columns.map((_, j) => rows.length && rows.every((r) => r[j] == null || typeof r[j] === 'number'));
  tableEl.innerHTML = `<thead><tr><th class="rn">#</th>${columns.map((c) => `<th>${esc(c)}</th>`).join('')}</tr></thead><tbody>` +
    (rows.length ? rows.map((r, i) => `<tr><td class="rn">${fmtInt(firstRow + i)}</td>` + r.map((v, j) => v == null
      ? '<td class="null">null</td>'
      : `<td class="${numeric[j] ? 'n' : ''}">${esc(typeof v === 'number' && !Number.isInteger(v) ? +v.toPrecision(12) : v)}</td>`).join('') + '</tr>').join('')
      : `<tr><td class="null" colspan="${columns.length + 1}">No rows.</td></tr>`) + '</tbody>';
}

/* numbered pager: « ‹ 1 … 4 5 [6] 7 8 … N › » ; onGo(page) fetches only that page */
function renderPager(el, page, pages, info, onGo) {
  if (!pages) { el.innerHTML = `<span class="info">${info || ''}</span>`; return; }
  const nums = new Set([1, pages, page - 2, page - 1, page, page + 1, page + 2].filter((p) => p >= 1 && p <= pages));
  const list = [...nums].sort((a, b) => a - b);
  let html = `<span class="info">${info}</span><button data-p="1" ${page === 1 ? 'disabled' : ''} aria-label="First page">«</button><button data-p="${page - 1}" ${page === 1 ? 'disabled' : ''} aria-label="Previous page">‹</button>`;
  list.forEach((p, i) => {
    if (i && p - list[i - 1] > 1) html += '<span class="gap">…</span>';
    html += `<button class="num" data-p="${p}" ${p === page ? 'aria-current="page"' : ''}>${fmtInt(p)}</button>`;
  });
  html += `<button data-p="${page + 1}" ${page === pages ? 'disabled' : ''} aria-label="Next page">›</button><button data-p="${pages}" ${page === pages ? 'disabled' : ''} aria-label="Last page">»</button>`;
  el.innerHTML = html;
  el.querySelectorAll('button[data-p]').forEach((b) => b.onclick = () => onGo(+b.dataset.p));
}

/* ---------------------------------------------------------------- sections */
function setTab(tab) {
  state.tab = tab;
  for (const t of ['data', 'query', 'subs', 'jobs']) { $('tab-' + t).setAttribute('aria-selected', t === tab); $('view-' + t).hidden = t !== tab; }
  writeHash();
  if (tab === 'query' && !$('schema').dataset.loaded) loadSchema().catch(fail);
  if (tab === 'subs') loadSubs().catch(fail);
  if (tab === 'jobs') loadJobs().catch(fail);
  if (tab !== 'jobs') stopJobsTimer();
  if (tab === 'data') setStatus(state.table ? `${state.service}.${state.table}` : 'Pick a table');
}
for (const t of ['data', 'query', 'subs', 'jobs']) $('tab-' + t).onclick = () => setTab(t);

/* ================================================================ Data */
const svc = () => state.catalog.find((s) => s.service === state.service);
const tbl = () => (svc() ? svc().tables.find((t) => t.name === state.table) : null);
const shown = () => (svc() ? svc().tables.filter((t) => !state.vendor || t.vendors.includes(state.vendor)) : []);       // the vendor filter narrows the tables of a service

function renderServiceCards() {
  const s = svc();
  $('svc-cards').innerHTML = shown().length ? shown().map((t) => `<button class="svc-card${t.available ? '' : ' off'}" data-t="${t.name}" aria-pressed="${t.name === state.table}">
      <b>${esc(t.title)}</b><small>${esc(t.vendor || '')}${t.vendor ? ' · ' : ''}${t.available ? (t.days.length ? `${t.days.length} day${t.days.length > 1 ? 's' : ''} · latest ${t.days[0]}` : esc(t.query_name || 'derived per day')) : 'no data yet'}</small></button>`).join('')
    : `<div class="empty" style="grid-column:1/-1"><p>${state.vendor ? `No ${esc(state.vendor)} tables in this service.` : 'No tables in this service yet. Signals and computed tables are in the Query tab.'}</p></div>`;
  $('svc-cards').querySelectorAll('.svc-card').forEach((b) => b.onclick = () => selectTable(b.dataset.t));
}

function selectService(name, keepTable) {
  state.service = name;
  $('service').value = name;
  const s = svc();
  const list = shown();
  fill($('table-name'), list.map((t) => [t.name, t.title + (t.available ? '' : ' (no data)')]));
  const pick = keepTable && list.find((t) => t.name === keepTable) ? keepTable : (list.find((t) => t.available) || list[0] || {}).name;
  renderServiceCards();
  if (pick) selectTable(pick, keepTable ? state.day : null, keepTable ? state.page : 1);
  else { state.table = null; renderGrid($('grid'), [], []); $('pager').innerHTML = ''; $('tbl-title').textContent = s.title; $('tbl-meta').textContent = ''; writeHash(); }
}

function selectTable(name, day = null, page = 1) {
  state.table = name; state.page = page;
  const t = tbl();
  $('table-name').value = name;
  $('svc-cards').querySelectorAll('.svc-card').forEach((b) => b.setAttribute('aria-pressed', b.dataset.t === name));
  $('day-field').hidden = !t.days.length;
  state.days = t.days;                                                            // a date picker limited to the days that have data
  state.day = t.days.includes(day) ? day : (t.days[0] || null);
  const picker = $('day');
  picker.min = t.days.length ? t.days[t.days.length - 1] : ''; picker.max = t.days.length ? t.days[0] : '';
  picker.value = state.day || '';
  loadPage();
}

async function loadPage() {
  const t = tbl();
  if (!t) return;
  const id = ++req;
  writeHash();
  $('tbl-title').innerHTML = `${esc(t.title)}<span class="hint">${esc(t.query_name || state.service + ' · derived from ticks')}</span>`;
  setStatus(`Loading ${state.service}.${state.table}…`, 'busy');
  const params = { service: state.service, name: state.table, page: state.page, size: state.size, order: state.order };
  if (state.day) params.day = state.day;
  if (state.symbol) params.symbol = state.symbol;
  try {
    const d = await api('/admin/api/table', params);
    if (id !== req) return;
    state.page = d.page;
    const first = (d.page - 1) * state.size + 1;
    renderGrid($('grid'), d.columns, d.rows, first);
    $('tbl-meta').textContent = (t.vendor ? `Vendor: ${t.vendor} · ` : '') + t.about;
    const info = d.total ? `Rows ${fmtInt(first)}–${fmtInt(first + d.rows.length - 1)} of ${fmtInt(d.total)} · ${d.elapsed_ms} ms` : 'No rows';
    renderPager($('pager'), d.page, d.total ? d.pages : 0, info, (p) => { state.page = p; loadPage(); $('grid').parentElement.scrollTop = 0; });
    writeHash();
    if (state.tab === 'data') setStatus(`${state.service}.${state.table}${state.day ? ' · ' + state.day : ''}${state.symbol ? ' · ' + state.symbol : ''} · page ${fmtInt(d.page)} of ${fmtInt(d.pages)}`);
  } catch (e) { if (id === req) { fail(e); renderGrid($('grid'), [], []); $('pager').innerHTML = `<div class="err-box">${esc(e.message)}</div>`; } }
}

$('service').onchange = (e) => selectService(e.target.value);
$('vendor').onchange = (e) => { state.vendor = e.target.value; selectService(state.service, state.table); };
$('table-name').onchange = (e) => selectTable(e.target.value);
$('day').onchange = (e) => {
  const days = state.days || [];
  const want = e.target.value;
  if (!want || !days.length) { e.target.value = state.day || ''; return; }
  const near = (a, b) => Math.abs(new Date(a) - new Date(b));
  const day = days.includes(want) ? want : days.reduce((best, d) => (near(d, want) < near(best, want) ? d : best), days[0]);
  e.target.value = day;                                                           // no data that day: move to the nearest day that has some
  if (day !== want) setStatus(`No data on ${want} · showing ${day}`);
  state.day = day; state.page = 1; loadPage();
};
$('order').onchange = (e) => { state.order = e.target.value; state.page = 1; loadPage(); };
$('size').onchange = (e) => { state.size = +e.target.value; state.page = 1; loadPage(); };
let symTimer;
$('symbol').oninput = (e) => { clearTimeout(symTimer); symTimer = setTimeout(() => { state.symbol = e.target.value.trim().toUpperCase(); state.page = 1; loadPage(); }, 450); };

/* ================================================================ Query */
const EXAMPLES = [
  ['Raw ticks, latest day', "SELECT *\nFROM market.ticks\nWHERE date = (SELECT max(date) FROM market.ticks)"],
  ['Last 50 ticks of one symbol', "SELECT ts, ltp, vol_today, bid, bid_qty, ask, ask_qty, oi\nFROM market.ticks\nWHERE date = (SELECT max(date) FROM market.ticks) AND symbol = 'RELIANCE.NS'\nORDER BY ts DESC\nLIMIT 50"],
  ['Widest average spreads today (bps)', "SELECT symbol, avg((ask - bid) / ((ask + bid) / 2) * 1e4) AS spread_bps, count(*) AS ticks\nFROM market.ticks\nWHERE date = (SELECT max(date) FROM market.ticks) AND bid > 0 AND ask >= bid\nGROUP BY symbol\nORDER BY spread_bps DESC"],
  ['Option chain contracts for one expiry', "SELECT symbol, instrument_type, strike, lot_size\nFROM reference.fo_contracts\nWHERE underlying = 'NIFTY' AND expiry = (SELECT min(expiry) FROM reference.fo_contracts WHERE underlying = 'NIFTY' AND expiry >= current_date)\nORDER BY strike, instrument_type"],
  ['Daily closes, last 20 days', "SELECT date, symbol, close, volume\nFROM aggregates.ohlc_daily\nWHERE symbol = 'RELIANCE.NS'\nORDER BY date DESC\nLIMIT 20"],
  ['A signal by day', "SELECT date, known_at, vix, vix_chg, vix_pct, regime\nFROM signals.vix_regime\nWHERE underlying = 'NIFTY'\nORDER BY date DESC\nLIMIT 20"],
  ['A signal by second, latest day', "SELECT known_at, expiry, skew1, skew2, skew1_tod_z\nFROM signals.skew_ticks\nWHERE underlying = 'NIFTY' AND date = (SELECT max(date) FROM signals.skew_ticks)\nORDER BY known_at DESC\nLIMIT 200"],
  ['Live rows of one signal, latest session', "SELECT known_at, underlying, d_iv, ret, beta_prev, residual\nFROM signals.live\nWHERE date = (SELECT max(date) FROM signals.live) AND signal = 'residual_iv' AND underlying = 'BANKNIFTY'\nORDER BY known_at DESC\nLIMIT 200"],
];
let linkedSql = false;                                             // the box was filled by a link (#tab=query&sql=...): the user reads it, then presses Run
function fillFromLink(sql) {
  if (!sql) return;
  $('sql').value = sql; linkedSql = true;
  setStatus('Query filled in from the link: press Run');
}
function followQueryLink(h) {                                      // #tab=query&table=market.ticks shows that table's rows; &sql=... alone only fills the box
  if (h.tab !== 'query') return;
  if (h.table) openTable(h.table).catch((e) => (h.sql ? fillFromLink(h.sql) : fail(e)));
  else fillFromLink(h.sql);
}
async function openTable(name) {                                   // a table on its raw rows: the server writes the query (latest day, every column)
  setStatus(`Opening ${name}…`, 'busy');
  $('sql').value = (await api('/admin/api/open', { table: name })).sql;
  await runQuery(1);
}
async function loadSchema() {
  const views = await api('/admin/api/schema');
  $('schema').dataset.loaded = '1';
  $('schema').classList.add('schema');
  const groups = {};
  for (const [v, cols] of Object.entries(views)) (groups[v.split('.')[0]] ||= []).push([v, cols]);
  $('schema').innerHTML = Object.keys(groups).length ? Object.entries(groups).map(([g, tables]) => `<details class="group"${g === 'signals' ? '' : ' open'}><summary>${esc(g)} (${tables.length})</summary>${
    tables.map(([v, cols]) => `<details><summary data-name="${esc(v)}">${esc(v)}</summary><button class="open-rows" data-name="${esc(v)}">Show rows</button><div class="cols">${cols.map(esc).join(', ')}</div></details>`).join('')}</details>`).join('')
    : '<p class="muted">No tables yet.</p>';
  $('schema').querySelectorAll('summary[data-name]').forEach((s) => s.ondblclick = () => insertAtCursor(s.dataset.name));
  $('schema').querySelectorAll('.open-rows').forEach((b) => b.onclick = () => openTable(b.dataset.name).catch(fail));
  $('examples').innerHTML = EXAMPLES.map(([t], i) => `<button class="example" data-i="${i}">${esc(t)}</button>`).join('');
  $('examples').querySelectorAll('.example').forEach((b) => b.onclick = () => { $('sql').value = EXAMPLES[+b.dataset.i][1]; runQuery(1); });
  if (!state.sql) setStatus(linkedSql ? 'Query filled in from the link: press Run' : 'Ready: one SELECT at a time');       // never overwrite a query that already ran
}
function insertAtCursor(text) {
  const ta = $('sql'), s = ta.selectionStart, e = ta.selectionEnd;
  ta.value = ta.value.slice(0, s) + text + ta.value.slice(e); ta.focus(); ta.selectionStart = ta.selectionEnd = s + text.length;
}
/* Filters: picked in words above the rows, written into the query by the server.  `base` is the query without them, `shown` the text with them:
   when the box holds anything else, someone edited it, and that text becomes the new base. */
const filt = { base: '', shown: '', list: [], req: 0 };
const OPS = ['is', 'is not', 'contains', 'at least', 'at most', 'is empty', 'is not empty'];
const noValue = (op) => op === 'is empty' || op === 'is not empty';
function syncFilters() {
  const now = $('sql').value;
  if (now !== filt.shown) { filt.base = filt.shown = now; filt.list = []; }
}
async function setFilters(change) {                                // change: the present filters -> the new ones
  syncFilters();
  $('f-add').disabled = true;
  setStatus('Filtering…', 'busy');
  try {
    const list = change(filt.list);
    const sql = list.length ? (await api('/admin/api/filter', null, { sql: filt.base, filters: list })).sql : filt.base;
    $('sql').value = filt.shown = sql; filt.list = list;
    await runQuery(1);
    return true;
  } catch (e) { fail(e); return false; } finally { $('f-add').disabled = false; }
}
function drawFilters(columns) {
  if (columns && columns.length) {
    const keep = $('f-col').value;
    fill($('f-col'), [['', 'Choose a column…'], ...columns.map((c) => [c, c])], columns.includes(keep) ? keep : '');
    if (!$('f-col').value) chooseColumn('');
  }
  $('fbar').hidden = !$('f-col').options.length;
  $('f-chips').innerHTML = filt.list.map((f, i) => `<button class="chip" data-i="${i}" title="Remove this filter">${esc(f.column)} ${esc(f.op)}${noValue(f.op) ? '' : ` <b>${esc(f.value)}</b>`} ✕</button>`).join('')
    + (filt.list.length > 1 ? '<button class="clear">Clear all</button>' : '');
  $('f-chips').querySelectorAll('.chip').forEach((b) => b.onclick = () => setFilters((l) => l.filter((_, i) => i !== +b.dataset.i)));
  $('f-chips').querySelectorAll('.clear').forEach((b) => b.onclick = () => setFilters(() => []));
}
async function chooseColumn(col) {
  const id = ++filt.req, val = $('f-val');
  $('f-col').value = col; $('f-list').innerHTML = ''; val.type = 'search'; val.value = ''; val.placeholder = '';
  fill($('f-op'), OPS.map((o) => [o, o]), 'is');
  $('f-op').hidden = val.hidden = $('f-add').hidden = !col;
  if (!col) return;
  syncFilters();
  val.placeholder = 'Loading values…';
  try {
    const d = await api('/admin/api/values', null, { sql: filt.base, column: col });
    if (id !== filt.req) return;
    if (d.kind === 'date') val.type = 'date';
    if (d.kind === 'other') { fill($('f-op'), ['contains', 'is empty', 'is not empty'].map((o) => [o, o])); }
    $('f-list').innerHTML = d.values.map((v) => `<option value="${esc(v)}"></option>`).join('');
    val.placeholder = d.values.length >= 300 ? 'Type a value (first 300 listed)' : d.values.length ? 'Choose or type a value' : d.kind === 'time' ? '2026-12-29 or 2026-12-29 09:30' : 'Type a value';
  } catch (e) { if (id === filt.req) { val.placeholder = 'Type a value'; fail(e); } }
}
async function addFilter() {
  const f = { column: $('f-col').value, op: $('f-op').value, value: noValue($('f-op').value) ? '' : $('f-val').value.trim() };
  if (!f.column || (!f.value && !noValue(f.op))) { setStatus('Choose a column and a value first', 'err'); return; }
  if (await setFilters((l) => [...l, f])) $('f-val').value = '';
}
$('f-col').onchange = (e) => chooseColumn(e.target.value);
$('f-op').onchange = (e) => { $('f-val').hidden = noValue(e.target.value); };
$('f-add').onclick = addFilter;
$('f-val').onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); addFilter(); } };
$('qgrid').onclick = (e) => {                                      // a click on a column's title picks that column
  const th = e.target.closest('th:not(.rn)');
  if (th) { chooseColumn(th.textContent); $('fbar').scrollIntoView({ block: 'nearest' }); }
};

async function runQuery(page = 1) {
  syncFilters();
  state.sql = $('sql').value || ' '; state.qpage = page;
  const id = ++req;
  $('run').disabled = true;
  setStatus('Running…', 'busy');
  try {
    const d = await api('/admin/api/query', null, { sql: state.sql, page, size: 200 });
    if (id !== req) return;
    const first = (page - 1) * d.size + 1;
    renderGrid($('qgrid'), d.columns, d.rows, first);
    drawFilters(d.columns);
    $('qmeta').textContent = `${d.elapsed_ms} ms`;
    const info = d.rows.length ? `Rows ${fmtInt(first)}–${fmtInt(first + d.rows.length - 1)}${d.has_more ? '' : ' (end)'}` : 'No rows';
    $('qpager').innerHTML = `<span class="info">${info}</span><button id="qprev" ${page === 1 ? 'disabled' : ''}>‹ Previous</button><span class="gap">Page ${fmtInt(page)}</span><button id="qnext" ${d.has_more ? '' : 'disabled'}>Next ›</button>`;
    $('qprev').onclick = () => runQuery(page - 1); $('qnext').onclick = () => runQuery(page + 1);
    setStatus(`Query ok · page ${page} · ${d.elapsed_ms} ms`);
  } catch (e) {
    if (id === req) { fail(e); drawFilters(null); $('qgrid').innerHTML = ''; $('qpager').innerHTML = `<div class="err-box">${esc(e.message)}</div>`; }
  } finally { $('run').disabled = false; }
}
$('run').onclick = () => runQuery(1);
$('sql').onkeydown = (e) => { if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); runQuery(1); } };

/* ================================================================ Subscriptions */
function showSubSub(sub) {
  state.subSub = sub;
  document.querySelectorAll('#view-subs .subtabs button').forEach((b) => b.setAttribute('aria-selected', b.dataset.sub === sub));
  document.querySelectorAll('#view-subs .subview').forEach((v) => { v.hidden = v.dataset.sub !== sub; });
  writeHash();
}
document.querySelectorAll('#view-subs .subtabs button').forEach((b) => b.onclick = () => showSubSub(b.dataset.sub));

async function loadSubs() {
  setStatus('Loading the subscription list…', 'busy');
  const d = await api('/admin/api/universe');
  state.subs = d;
  const eq = d.equities, keyed = eq.filter((r) => r.instrument_key).length, ticking = eq.filter((r) => r.ticks > 0).length;
  const foN = d.fo.reduce((a, r) => a + r.futures + r.calls + r.puts, 0);
  $('subs-sub').textContent = `India list from ${d.source}${d.tick_day ? ' · ticks on ' + d.tick_day : ' · no ticks collected yet'}`;
  $('subs-kpis').style.setProperty('--n', 4); $('subs-kpis').style.setProperty('--nt', 2);
  $('subs-kpis').innerHTML = [
    ['Equities subscribed', fmtInt(eq.length), `${fmtInt(keyed)} with an Upstox key`],
    ['Ticking', fmtInt(ticking), d.tick_day ? `of ${fmtInt(eq.length)} on ${d.tick_day}` : 'no ticks yet'],
    ['F&O contracts', fmtInt(foN), `${d.fo.length} underlying${d.fo.length === 1 ? '' : 's'}`],
    ['Instrument file', d.eq_table ? fmtInt(d.eq_listings) : 'not imported', d.eq_table ? 'NSE equities known' : 'run fo_instruments import'],
  ].map(([k, v, s]) => `<div class="kpi"><b>${k}</b><span>${v}</span><small>${esc(s)}</small></div>`).join('');
  renderEq();
  const cols = ['Underlying', 'Futures', 'Calls', 'Puts', 'Expiries', 'Contracts ticking', 'Ticks'];
  renderGrid($('fo-grid'), d.fo.length ? cols : [], d.fo.map((r) => [r.underlying, r.futures, r.calls, r.puts, r.expiries, r.ticking, r.ticks]));
  const wl = d.watchlist;
  renderGrid($('wl-grid'), wl.length ? Object.keys(wl[0]) : [], wl.map((r) => Object.values(r)));
  renderHistory();
  showSubSub(state.subSub);
  setStatus(`${fmtInt(eq.length)} equities · ${fmtInt(foN)} F&O contracts`);
}

function renderEq() {
  const f = state.eqFilter;
  const rows = state.subs.equities.filter((r) => !f || r.symbol.includes(f) || (r.name || '').toUpperCase().includes(f));
  const size = 200, pages = Math.max(1, Math.ceil(rows.length / size));
  state.eqPage = Math.min(state.eqPage, pages);
  const slice = rows.slice((state.eqPage - 1) * size, state.eqPage * size);
  $('eq-hint').textContent = `${fmtInt(rows.length)} shown`;
  renderGrid($('eq-grid'), ['symbol', 'name', 'isin', 'upstox_key', 'listed', 'ticks', 'first_tick', 'last_tick', 'last_price'],
    slice.map((r) => [r.symbol, r.name, r.isin, r.instrument_key, r.listed == null ? null : r.listed ? 'yes' : 'NOT IN FILE', r.ticks, r.first_tick, r.last_tick, r.last_price]),
    (state.eqPage - 1) * size + 1);
  renderPager($('eq-pager'), state.eqPage, rows.length ? pages : 0, `${fmtInt(rows.length)} instruments`, (p) => { state.eqPage = p; renderEq(); });
}
$('eq-filter').oninput = (e) => { state.eqFilter = e.target.value.trim().toUpperCase(); state.eqPage = 1; renderEq(); };

function renderHistory() {
  const h = state.subs.history;
  $('hist-grid').innerHTML = h.length ? `<thead><tr><th>Version</th><th>India instruments</th><th></th></tr></thead><tbody>` +
    h.map((v) => `<tr><td>${esc(v.name)}</td><td class="n">${fmtInt(v.india)}</td><td><button class="btn" data-v="${esc(v.name)}">Restore</button></td></tr>`).join('') + '</tbody>'
    : '<tbody><tr><td class="null">No saved versions yet: one is kept every time a list is applied.</td></tr></tbody>';
  $('hist-grid').querySelectorAll('button[data-v]').forEach((b) => b.onclick = async () => {
    if (!confirm(`Make ${b.dataset.v} the active list? The current list is saved first.`)) return;
    try { await api('/admin/api/universe/restore', null, { name: b.dataset.v }); await loadSubs(); setStatus('Restored ' + b.dataset.v); } catch (e) { fail(e); }
  });
}

async function tickerText() {
  const f = $('csv').files[0];
  if (f) {
    if (f.size > 1_000_000) throw new Error('file larger than 1 MB');
    return await f.text();
  }
  return $('paste').value;
}
const tags = (list, cls) => list.length ? `<div class="tags">${list.slice(0, 120).map((s) => `<span class="tag ${cls}">${esc(s.replace(/\.NS$/, ''))}</span>`).join('')}${list.length > 120 ? `<span class="muted">+${list.length - 120} more</span>` : ''}</div>` : '<span class="muted">none</span>';
$('preview').onclick = async () => {
  try {
    const text = await tickerText();
    if (!text.trim()) { fail(new Error('choose a CSV file or paste tickers first')); return; }
    setStatus('Matching tickers…', 'busy');
    const p = await api('/admin/api/universe/preview', null, { tickers: text, mode: $('mode').value });
    state.plan = { text, mode: $('mode').value, india: p.india.length, added: p.added.length, removed: p.removed.length };
    const unk = p.unknown.map((u) => u.ticker + (u.suggestions.length ? ` → ${u.suggestions.join(' / ')}?` : ''));
    $('plan').innerHTML = `<div class="plan">
      <div class="big">${fmtInt(p.rows.length)} <span class="muted" style="font-size:13px;font-weight:400">of ${fmtInt(p.requested)} tickers matched${p.eq_table ? '' : ' (instrument file not imported: only tickers already in the list can match)'}</span></div>
      <p class="muted">${p.mode === 'replace' ? 'The India list becomes' : 'The India list grows to'} <b>${fmtInt(p.india.length)}</b> instruments.</p>
      <h4>Added (${p.added.length})</h4>${tags(p.added, 'add')}
      <h4>Removed (${p.removed.length})</h4>${tags(p.removed, 'rm')}
      <h4>Not matched (${unk.length + p.invalid.length}), skipped</h4>${tags(unk.concat(p.invalid), 'unk')}</div>`;
    $('apply').disabled = !p.rows.length;
    $('up-meta').textContent = p.rows.length ? 'Review, then Apply.' : '';
    setStatus(`Preview: ${p.rows.length} matched, ${p.added.length} added, ${p.removed.length} removed`);
  } catch (e) { fail(e); }
};
$('apply').onclick = async () => {
  if (!state.plan) return;
  const pl = state.plan;
  if (!confirm(`Set the India list to ${pl.india} instruments (+${pl.added} added, −${pl.removed} removed)? The current list is saved under History first.`)) return;
  try {
    const r = await api('/admin/api/universe/apply', null, { tickers: state.plan.text, mode: state.plan.mode });
    $('apply').disabled = true; state.plan = null;
    $('up-meta').textContent = `Saved: ${r.india} India instruments (+${r.added.length} / −${r.removed.length}). Takes effect at the next session start.`;
    await loadSubs(); showSubSub('upload');
    setStatus('Subscription list updated');
  } catch (e) { fail(e); }
};
['csv', 'paste', 'mode'].forEach((id) => { $(id).addEventListener('change', () => { $('apply').disabled = true; state.plan = null; }); });
$('paste').addEventListener('input', () => { $('apply').disabled = true; state.plan = null; });

/* ---------------------------------------------------------------- jobs */
const JOB_ORDER = ['failed', 'lost', 'late', 'stopped', 'running', 'ok', 'never', 'untracked'];
const JOB_NOTE = { failed: 'the last run exited with an error', lost: 'started but never reported an end', late: 'should have started and did not', stopped: 'the last run was stopped on purpose',
                   running: 'running now', ok: 'the last run succeeded', never: 'wrapped, no run yet and none due since the crontab was installed', untracked: 'not wrapped by the heartbeat yet' };
const shortT = (t) => (t ? t.replace('T', ' ').slice(5, 16) : '–');
const dur = (s) => (s == null ? '–' : s < 90 ? Math.round(s) + ' s' : s < 5400 ? Math.round(s / 60) + ' min' : (s / 3600).toFixed(1) + ' h');
let jobsTimer = null, jobsData = null, openJob = null;
function stopJobsTimer() { if (jobsTimer) { clearInterval(jobsTimer); jobsTimer = null; } }
async function loadJobs() {
  setStatus('Loading jobs…', 'busy');
  const [jd, dh] = await Promise.all([api('/admin/api/jobs'), api('/admin/api/jobs/data').catch(() => null)]);
  jobsData = jd;
  renderJobs();
  renderData(dh);
  $('jobs-sub').textContent = `Jobs from the ${jobsData.source}, their state from the job heartbeat, and the tail of each log. Times are UTC.`;
  setStatus(`${jobsData.jobs.length} jobs, ${jobsData.now} UTC`);
  if (openJob) loadLog().catch(fail);
}
const fmtMs = (ms) => (ms == null ? '–' : ms < 60000 ? Math.round(ms).toLocaleString() + ' ms' : ms < 3600000 ? (ms / 60000).toFixed(1) + ' min' : (ms / 3600000).toFixed(1) + ' h');
const fmtN = (n) => (n == null ? '–' : Number(n).toLocaleString());
function renderJobs() {
  const d = jobsData; if (!d) return;
  const sel = $('jobs-filter'), want = sel.value;
  fill(sel, [['', 'All'], ...JOB_ORDER.filter((s) => d.counts[s]).map((s) => [s, `${s} (${d.counts[s]})`])], want);
  $('jobs-kpis').style.setProperty('--n', 5);
  const attention = d.jobs.filter((j) => ['failed', 'lost', 'late'].includes(j.state) || ['WARN', 'FAIL'].includes(j.check_tag)).length;
  const ck = d.checks || {};
  $('jobs-kpis').innerHTML = [['Jobs', d.jobs.length, 'in the crontab'], ['Need attention', attention, 'failed, lost, late or a check'],
    ['Running', d.counts.running || 0, 'right now'], ['Checks', `${ck.PASS || 0} / ${(ck.PASS || 0) + (ck.WARN || 0) + (ck.FAIL || 0)}`, `${ck.WARN || 0} warn · ${ck.FAIL || 0} fail`],
    ['Not tracked', d.counts.untracked || 0, 'cron line not wrapped']]
    .map(([k, v, s]) => `<div class="kpi"><b>${k}</b><span>${v}</span><small>${s}</small></div>`).join('');
  const rows = d.jobs.filter((j) => !sel.value || j.state === sel.value)
    .sort((a, b) => JOB_ORDER.indexOf(a.state) - JOB_ORDER.indexOf(b.state) || a.name.localeCompare(b.name));
  const beat = (j) => (j.beat_ms != null
    ? `<span class="beat">${fmtMs(j.beat_ms)} ago</span><small>${esc(j.beat_text || '')}</small>`
    : `<span>${(j.history || []).map((h) => `<i class="dot-run ${h.code == null ? 'run' : h.code === 0 ? 'ok' : 'bad'}" title="${esc(shortT(h.start))} exit ${h.code == null ? '?' : h.code}"></i>`).join('') || '–'}</span>`);
  $('jobs-grid').innerHTML = '<thead><tr><th>Job</th><th>State</th><th>Heartbeat</th><th>Last run</th><th>Written</th><th>Check</th><th>Next run</th></tr></thead><tbody>'
    + rows.map((j) => `<tr data-job="${esc(j.name)}" class="${j.name === openJob ? 'sel' : ''}" title="${esc(j.command)}">
      <td><b>${esc(j.name)}</b><small><code>${esc(j.schedule)}</code></small></td><td><span class="pill ${j.state}" title="${esc(JOB_NOTE[j.state] || '')}">${j.state}</span></td>
      <td class="stack">${beat(j)}</td>
      <td class="stack"><span>${j.last_start ? shortT(j.last_start) : (j.log_written ? 'log ' + shortT(j.log_written) : '–')}</span><small>${dur(j.secs)}${j.exit_code == null ? '' : ' · exit ' + j.exit_code}</small></td>
      <td class="stack written"><span title="${esc(j.written || '')}">${esc(j.written || '–')}</span><small>${j.written_at ? shortT(j.written_at) : ''}</small></td>
      <td>${j.check_tag ? `<span class="check ${j.check_tag}">${j.check_tag}</span> <small>${esc(j.check_text || '')}</small>` : '–'}</td>
      <td>${shortT(j.next_run)}</td></tr>`).join('')
    + '</tbody>';
  $('jobs-grid').querySelectorAll('tbody tr').forEach((tr) => { tr.onclick = () => { openJob = tr.dataset.job; renderJobs(); loadLog().catch(fail); }; });
}
function renderData(h) {
  const box = $('jobs-data-body'), s = h && h.summary;
  if (!s) { box.innerHTML = '<p class="hint">No tick statistics yet: <code>python -m data_layer.tick_stats daily</code> runs after the close (cron <code>tick-stats</code>).</p>'; $('jobs-data-hint').textContent = ''; return; }
  $('jobs-data-hint').textContent = `last session ${s.day}${s.closed ? ' (NSE closed)' : ''} against the median of the ${s.baseline_days} sessions before it`;
  const seg = (k, name) => { const g = (s.segments || {})[k]; if (!g) return ''; const share = g.share_of_median;
    const cls = share == null ? '' : share < 0.7 ? 'FAIL' : share < 0.9 ? 'WARN' : 'PASS';
    const live = (h.pace || {})[k];
    return `<div class="kpi"><b>${name}</b><span>${fmtN(g.ticks)}</span><small>ticks · ${fmtN(g.symbols)} symbols · ${share == null ? 'no baseline yet' : `<span class="check ${cls}">${Math.round(share * 100)}%</span> of the usual ${fmtN(g.median_ticks_20d)}`} · median gap ${fmtMs(g.gap_p50_ms_median_symbol)}</small>`
      + (live ? `<small>today so far ${fmtN(live.ticks)} · <span class="check ${live.share < 0.7 ? 'WARN' : 'PASS'}">${Math.round(live.share * 100)}%</span> of the usual ${fmtN(live.expected)} by now</small>` : '') + '</div>'; };
  const slow = (s.slow || []).slice(0, 12);
  box.innerHTML = `<div class="kpis" style="--n:3">${seg('fo', 'F&amp;O ticks')}${seg('eq', 'Equity ticks')}
      <div class="kpi"><b>Slow instruments</b><span>${s.slow_count == null ? '–' : s.slow_count}</span><small>median gap ≥ 3× its usual, ticks ≤ half · missing ${s.missing_count == null ? '–' : s.missing_count}</small></div></div>`
    + (slow.length ? `<table class="grid"><thead><tr><th>Instrument</th><th>Seg</th><th class="n">Ticks</th><th class="n">Usual</th><th class="n">Median gap</th><th class="n">Usual gap</th></tr></thead><tbody>`
      + slow.map((x) => `<tr><td><code>${esc(x.symbol)}</code></td><td>${esc(x.seg)}</td><td class="n">${fmtN(x.ticks)}</td><td class="n">${fmtN(x.ticks_20d)}</td><td class="n">${fmtMs(x.gap_p50_ms)}</td><td class="n">${fmtMs(x.gap_p50_ms_20d)}</td></tr>`).join('')
      + '</tbody></table>' : '');
}
async function loadLog() {
  const j = jobsData && jobsData.jobs.find((x) => x.name === openJob);
  if (!j) return;
  $('log-panel').hidden = false; $('log-title').textContent = j.name; $('log-hint').textContent = (j.log || '') + (j.started_by ? ' · started by ' + j.started_by : '');
  showActions(j);
  try {
    const r = await api('/admin/api/jobs/log', { name: j.name, lines: $('log-lines').value });
    const box = $('log-text'), atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 8;
    box.textContent = r.text || '(the log is empty)';
    if (atEnd || !box.dataset.shown) box.scrollTop = box.scrollHeight;
    box.dataset.shown = '1';
  } catch (e) { $('log-text').textContent = e.message; }
}
function showActions(j) {
  const on = jobsData && jobsData.control, running = j.state === 'running';
  $('job-actions').hidden = !on;
  $('job-start').hidden = running; $('job-restart').hidden = !running; $('job-stop').hidden = !running; $('job-kill').hidden = !running;
}
/* Every start or stop asks for the admin username and password again (an accidental click must not run a job).  The password is kept
   only for the one action, sent in a header, and cleared. */
function askCredentials(text, error) {
  return new Promise((resolve) => {
    const dlg = $('confirm-dlg'), user = $('confirm-user'), pass = $('confirm-pass'), err = $('confirm-err');
    $('confirm-title').textContent = 'Confirm with your password';
    $('confirm-text').textContent = text; err.hidden = !error; err.textContent = error || ''; pass.value = '';
    const done = (v) => { dlg.close(); pass.value = ''; $('confirm-form').onsubmit = null; $('confirm-cancel').onclick = null; dlg.oncancel = null; resolve(v); };
    $('confirm-form').onsubmit = (e) => { e.preventDefault(); done({ user: user.value, pass: pass.value }); };
    $('confirm-cancel').onclick = () => done(null);
    dlg.oncancel = (e) => { e.preventDefault(); done(null); };
    dlg.showModal(); (user.value ? pass : user).focus();
  });
}
const confirmHeader = (c) => ({ 'x-jarvis-confirm': btoa(unescape(encodeURIComponent(c.user + ':' + c.pass))) });
async function jobAction(path, name, creds, extra = {}) {
  return api(path, null, { name, ...extra }, confirmHeader(creds));
}
async function waitNotRunning(name, secs = 20) {
  for (let i = 0; i < secs * 2; i++) {
    jobsData = await api('/admin/api/jobs');
    const j = jobsData.jobs.find((x) => x.name === name);
    if (!j || j.state !== 'running') return true;
    await new Promise((r) => setTimeout(r, 500));
  }
  return false;
}
async function control(kind) {
  const name = openJob; if (!name) return;
  const ask = { start: `Run ${name} now?`, stop: `Stop ${name}? The running process is asked to finish (SIGTERM).`,
                kill: `Force stop ${name}? It is killed at once (SIGKILL) and gets no chance to clean up.`,
                restart: `Restart ${name}? It is stopped, then started again from the beginning.` }[kind];
  let error = '';
  for (let attempt = 0; attempt < 3; attempt++) {
    let creds = await askCredentials(ask, error);
    if (!creds) return;
    try {
      setStatus(`${kind} ${name}…`, 'busy');
      if (kind === 'start') await jobAction('/admin/api/jobs/start', name, creds);
      else if (kind === 'stop') await jobAction('/admin/api/jobs/stop', name, creds);
      else if (kind === 'kill') await jobAction('/admin/api/jobs/stop', name, creds, { force: true });
      else {
        await jobAction('/admin/api/jobs/stop', name, creds);
        if (!(await waitNotRunning(name))) throw new Error('it did not stop within 20 s: use Force stop, then Run now');
        await jobAction('/admin/api/jobs/start', name, creds);
      }
      await new Promise((r) => setTimeout(r, 800));
      await loadJobs();
      setStatus(`${name}: ${kind} done`);
      return;
    } catch (e) {
      if (/^password confirmation failed/.test(e.message || '')) { error = 'Wrong username or password. Try again.'; continue; }   // ask again
      fail(e); loadJobs().catch(() => {}); return;
    } finally { creds = null; }
  }
  fail(new Error('Too many wrong passwords.'));
}
$('job-start').onclick = () => control('start');
$('job-restart').onclick = () => control('restart');
$('job-stop').onclick = () => control('stop');
$('job-kill').onclick = () => control('kill');
$('jobs-filter').onchange = renderJobs;
$('jobs-refresh').onclick = () => loadJobs().catch(fail);
$('log-refresh').onclick = () => loadLog().catch(fail);
$('log-lines').onchange = () => loadLog().catch(fail);
$('log-close').onclick = () => { openJob = null; $('log-panel').hidden = true; renderJobs(); };
$('jobs-auto').onchange = (e) => { stopJobsTimer(); if (e.target.checked) jobsTimer = setInterval(() => loadJobs().catch(fail), 15000); };

/* ---------------------------------------------------------------- start-up */
async function init() {
  const h = readHash();
  try { state.catalog = await api('/admin/api/catalog'); } catch (e) { fail(e); return; }
  fill($('service'), state.catalog.map((s) => [s.service, s.title]));
  const vendors = [...new Set(state.catalog.flatMap((s) => s.tables.flatMap((t) => t.vendors)))].sort();
  fill($('vendor'), [['', 'All vendors'], ...vendors.map((v) => [v, v])]);
  if (vendors.includes(h.vendor)) { state.vendor = h.vendor; $('vendor').value = h.vendor; }
  if (['50', '100', '200', '500'].includes(h.size)) { state.size = +h.size; $('size').value = h.size; }
  if (['stored', 'asc', 'desc'].includes(h.order)) { state.order = h.order; $('order').value = h.order; }
  if (h.symbol) { state.symbol = h.symbol.toUpperCase(); $('symbol').value = state.symbol; }
  if (h.sub) state.subSub = h.sub;
  const service = state.catalog.find((s) => s.service === h.service) ? h.service : 'market';
  state.day = h.day || null; state.page = +h.page || 1;
  selectService(service, h.table || null);
  setTab(['data', 'query', 'subs', 'jobs'].includes(h.tab) ? h.tab : 'data');
  followQueryLink(h);
}
window.addEventListener('hashchange', () => { const h = readHash(); if (h.tab === 'query' && (h.sql || h.table)) { setTab('query'); followQueryLink(h); } });   // a link opened in this same tab
init();
