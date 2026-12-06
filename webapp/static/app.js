/* JARVIS intraday viewer: plain JS + Plotly (served locally from /vendor/plotly.min.js).
   Structure: four sections (Equities, Market, Derivatives, Candles), each with its own controls, key figures and sub-tabs.
   Every chart is its own Plotly figure with its own HTML legend; time charts in one section zoom together. */
const $ = (id) => document.getElementById(id);
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const fmt = (x, d = 2) => (x == null || Number.isNaN(x) ? '–' : Number(x).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d }));
const fmtInt = (x) => (x == null || Number.isNaN(x) ? '–' : Math.round(x).toLocaleString('en-IN'));
const CURRENCY_NAME = { GBp: 'GBp (pence)' };
const shM = (x) => (x == null ? '–' : Math.abs(x) >= 1e5 ? (x / 1e6).toLocaleString('en-US', { maximumFractionDigits: 2 }) + ' M' : fmtInt(x));           // shares in millions ...
const shL = (x) => (x == null || Math.abs(x) < 1e5 ? '' : (x / 1e5).toLocaleString('en-IN', { maximumFractionDigits: 2 }) + ' L');                        // ... and in lakhs
const shBoth = (x) => (shL(x) ? `${shM(x)} (${shL(x)})` : shM(x));
const fmtBig = (x) => {                           // Indian lakh / crore, as traders read them
  if (x == null) return '–';
  const a = Math.abs(x);
  if (a >= 1e7) return (x / 1e7).toLocaleString('en-IN', { maximumFractionDigits: 2 }) + ' Cr';
  if (a >= 1e5) return (x / 1e5).toLocaleString('en-IN', { maximumFractionDigits: 2 }) + ' L';
  return fmtInt(x);
};
const signed = (x, f = fmtInt) => (x == null ? '–' : `<span class="${x >= 0 ? 'pos' : 'neg'}">${x > 0 ? '+' : ''}${f(x)}</span>`);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const niceDate = (d) => (d ? new Date(d + 'T00:00:00').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' }) : '');
const WIDTH_LABEL = { 0: 'Ticks (raw)', 1: '1 second', 5: '5 seconds', 15: '15 seconds', 30: '30 seconds', 60: '1 minute', 300: '5 minutes' };
const precisionText = (w) => (w === 0 ? 'every tick' : `${WIDTH_LABEL[w]} bars`);
const countText = (n, w) => (w === 0 ? `${fmtInt(n)} ticks (raw)` : `${fmtInt(n)} bars of ${WIDTH_LABEL[w]}`);
const nearestDay = (days, want) => days.reduce((best, d) => (Math.abs(new Date(d) - new Date(want)) < Math.abs(new Date(best) - new Date(want)) ? d : best), days[0]);
const VOLWIN_LABEL = { 60: '1 minute', 300: '5 minutes', 900: '15 minutes', 1800: '30 minutes' };
const SUBS = { instrument: ['price', 'book', 'vol'], overview: ['heat', 'liq', 'table'], fo: ['summary', 'chain', 'oi', 'contract', 'greeks'],
               candles: ['chart', 'profile'], data: ['coverage', 'signals', 'run', 'storage'], history: ['chart', 'volume'], signals: ['live', 'chart', 'strike', 'chain', 'history', 'daily'],
               research: ['runs', 'campaign', 'backtests'], paper: ['overview'] };
const CANDLE_LABEL = { 1: '1 minute', 3: '3 minutes', 5: '5 minutes', 15: '15 minutes', 30: '30 minutes', 60: '1 hour' };
const SOURCE_LABEL = { live: 'live feed', rest: 'REST candle API' };

const state = {
  meta: null, day: null, tab: 'instrument', sub: { instrument: 'price', overview: 'heat', fo: 'summary', candles: 'chart', data: 'coverage', history: 'chart', signals: 'live', research: 'runs', paper: 'overview' },
  sg: { underlying: 'NIFTY', data: null, timer: null, retry: null, days: [], pick: null, cpick: null, hpick: null, cexp: null, ccol: null, sexp: null, scale: 'raw', prev: true },
  hx: { instruments: null, symbol: null, tf: '1d', span: 365, type: 'candle', data: null, vol: { market: '', date: '', sort: 'volume', n: 20 } },
  dt: null, dtMarkets: null, dtRange: 'ohlc',
  rs: { runs: null, run: null, pick: null, bts: null, bt: null, btPick: null, cgs: null, cg: null, cgPick: null },
  pp: { list: null, one: null, pick: null, day: null, sym: null },
  cSymbol: null, cMarket: null, cList: [], cMinutes: 1, cBins: 40, cSource: 'auto', cData: null,
  symbol: null, width: 1, volwin: 300, data: null,
  overview: [], sort: ['volume', -1], heatN: 20, heatMetric: 'realised_vol_pct',
  underlying: null, expiry: null, foData: null, foContract: null, foContractData: null, greeksData: null, range: 10, focus: 'active',
};
let reqId = 0, foReq = 0, fcReq = 0, cdReq = 0;
const phone = () => window.innerWidth < 640;

/* ---------------------------------------------------------------- plumbing */
async function api(path, params) {
  const r = await fetch(path + '?' + new URLSearchParams(params));
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (e) { /* not json */ }
    throw new Error(msg);
  }
  return r.json();
}
function setStatus(t, kind = 'ok') {
  $('status').textContent = t;
  $('context').className = 'context' + (kind === 'err' ? ' err' : kind === 'busy' ? ' busy' : '');
}
const fail = (e) => setStatus(e.message || String(e), 'err');
const fillSelect = (el, items, sel) => {
  el.innerHTML = items.map((it) => it.group
    ? `<optgroup label="${esc(it.group)}">${it.items.map(([v, l]) => `<option value="${esc(v)}">${esc(l)}</option>`).join('')}</optgroup>`
    : `<option value="${esc(it[0])}">${esc(it[1])}</option>`).join('');
  if (sel != null) el.value = sel;
};

function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  return Object.fromEntries(p.entries());
}
function writeHash() {
  const p = { tab: state.tab, date: state.day || '' };
  p.sub = state.sub[state.tab];
  if (state.tab === 'instrument') Object.assign(p, { symbol: state.symbol || '', width: state.width, volwin: state.volwin });
  if (state.tab === 'research') Object.assign(p, { run: state.rs.pick || '', bt: state.rs.btPick || '', cg: state.rs.cgPick || '' });
  if (state.tab === 'paper') Object.assign(p, { pp: state.pp.pick || '', ppday: state.pp.day || '' });
  if (state.tab === 'candles') Object.assign(p, { symbol: state.cSymbol || '', minutes: state.cMinutes, bins: state.cBins, source: state.cSource });
  if (state.tab === 'fo') Object.assign(p, { underlying: state.underlying || '', expiry: state.expiry || '', contract: state.foContract || '',
                                              width: state.width, volwin: state.volwin, range: state.range, focus: state.focus });
  history.replaceState(null, '', '#' + new URLSearchParams(p).toString());
}

/* ---------------------------------------------------------------- charts */
function theme() {
  return { fg: css('--fg'), fg2: css('--fg2'), muted: css('--muted'), grid: css('--grid'), line: css('--line'), up: css('--up'), down: css('--down'),
           acc: css('--accent'), orange: css('--orange'), purple: css('--purple'), teal: css('--teal'), yellow: css('--yellow') };
}
function baseLayout(extra = {}) {
  const t = theme(), p = phone();
  return Object.assign({
    margin: { l: p ? 46 : 64, r: p ? 10 : 20, t: 8, b: 30 }, paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
    font: { color: t.fg2, family: css('--font') || 'sans-serif', size: 11 }, showlegend: false, dragmode: p ? false : 'zoom',
    hoverlabel: { bgcolor: '#1c1c1f', bordercolor: 'rgba(255,255,255,.18)', font: { color: t.fg, size: 12 } },
  }, extra);
}
const timeAxis = (extra = {}) => Object.assign({ type: 'date', gridcolor: theme().grid, linecolor: theme().line, zeroline: false, tickformat: '%H:%M',
                                                 hoverformat: '%H:%M:%S', showspikes: true, spikemode: 'across', spikethickness: 1, spikecolor: theme().muted, spikedash: 'dot' }, extra);
const valAxis = (extra = {}) => Object.assign({ gridcolor: theme().grid, linecolor: theme().line, zerolinecolor: theme().line, tickfont: { size: 10 }, automargin: true }, extra);
const config = () => ({ responsive: true, displaylogo: false, displayModeBar: !phone() && 'hover', scrollZoom: false,
                        modeBarButtonsToRemove: ['select2d', 'lasso2d', 'autoScale2d', 'toImage'] });

/* one HTML legend per chart: [{name, color, kind: line|bar|dash, traces: [i, ...], off: hidden by default}].
   plot(id, traces, layout, items) draws the chart with the series the viewer last chose to show or hide. */
const legendOff = {};
const isOff = (chartId, it) => legendOff[chartId + '|' + it.key] ?? !!it.off;
/* Lazy charts: a Plotly figure is drawn only when its box is within 400 px of the screen (or when it first becomes visible), so a page with many
   charts draws the few on screen first and the rest as the reader scrolls.  Hidden sub-tabs draw when shown. */
(function lazyPlots() {
  if (!window.Plotly || !('IntersectionObserver' in window) || window.JARVIS_EAGER_PLOTS) return;
  const react = Plotly.react.bind(Plotly), purge = Plotly.purge.bind(Plotly), waiting = new Map();
  const io = new IntersectionObserver((entries) => entries.forEach((e) => {
    const a = e.isIntersecting && waiting.get(e.target);
    if (a) { waiting.delete(e.target); io.unobserve(e.target); draw(...a); }
  }), { rootMargin: '400px 0px' });
  // handlers attached with el.on(...) before the figure exists are kept and attached once it is drawn
  const draw = (n, ...rest) => {
    const queued = n.__queued || [];
    delete n.__queued; if (n.on && n.on.stub) delete n.on;
    return react(n, ...rest).then((r) => { queued.forEach(([ev, fn]) => n.on(ev, fn)); return r; });
  };
  const node = (el) => (typeof el === 'string' ? document.getElementById(el) : el);
  Plotly.react = (el, ...rest) => {
    const n = node(el);
    if (!n) return react(el, ...rest);
    const r = n.getBoundingClientRect();
    if (r.height > 0 && r.top < innerHeight + 400 && r.bottom > -400) { waiting.delete(n); return draw(n, ...rest); }
    if (!n.on) { n.on = (ev, fn) => { (n.__queued = n.__queued || []).push([ev, fn]); }; n.on.stub = true; }
    waiting.set(n, [n, ...rest]); io.observe(n);
    return Promise.resolve(n);
  };
  Plotly.purge = (el) => { const n = node(el); if (n && waiting.delete(n)) io.unobserve(n); return n ? purge(n) : undefined; };
})();

function plot(chartId, traces, layout, items, cfg) {
  (items || []).forEach((it) => { it.key = it.key || it.name; if (isOff(chartId, it)) it.traces.forEach((i) => { traces[i].visible = false; }); });
  Plotly.react(chartId, traces, layout, cfg || config());
  if (items) legend(chartId, items);
}
function legend(chartId, items) {
  const el = document.querySelector(`.legend[data-for="${chartId}"]`);
  if (!el) return;
  el.innerHTML = items.map((it, k) => `<button type="button" data-k="${k}" class="${isOff(chartId, it) ? 'off' : ''}" aria-pressed="${!isOff(chartId, it)}" title="Show or hide">` +
    `<i class="${it.kind || 'line'}" style="color:${it.color}"></i>${esc(it.name)}</button>`).join('');
  el.querySelectorAll('button').forEach((b) => b.onclick = () => {
    const it = items[+b.dataset.k];
    const off = b.classList.toggle('off');
    b.setAttribute('aria-pressed', !off);
    legendOff[chartId + '|' + it.key] = off;
    Plotly.restyle(chartId, { visible: off ? false : true }, it.traces);
  });
}

/* time charts in one group share their zoom */
const groups = {};
function syncGroup(name, ids) {
  groups[name] = ids;
  let busy = false;
  ids.forEach((id) => {
    const div = $(id);
    if (!div || !div.on) return;
    div.removeAllListeners && div.removeAllListeners('plotly_relayout');
    div.on('plotly_relayout', (ev) => {
      if (busy) return;
      let upd = null;
      if (ev['xaxis.range[0]'] !== undefined) upd = { 'xaxis.range': [ev['xaxis.range[0]'], ev['xaxis.range[1]']] };
      else if (ev['xaxis.range']) upd = { 'xaxis.range': ev['xaxis.range'] };
      else if (ev['xaxis.autorange']) upd = { 'xaxis.autorange': true };
      if (!upd) return;
      busy = true;
      Promise.all(ids.filter((o) => o !== id && $(o) && $(o).data).map((o) => Plotly.relayout(o, upd))).finally(() => { busy = false; });
    });
  });
}
function resizeVisible() {
  document.querySelectorAll('.view:not([hidden]) .subview:not([hidden]) .plot').forEach((p) => { if (p.data) Plotly.Plots.resize(p); });
}

/* ---------------------------------------------------------------- sections and sub-tabs */
/* the days a section can show: the Candles section also reads days that only have REST minute candles */
const daysFor = (tab) => (tab === 'candles' ? state.meta.candle_days : tab === 'signals' ? [...new Set([...(state.sg.days || []), ...state.meta.days])].sort().reverse() : state.meta.days);
function syncDays(tab) {                               // limit the date picker to this section's days; move to the nearest one if needed
  const days = daysFor(tab), picker = $('date');
  if (!days.length) return false;
  picker.min = days[days.length - 1]; picker.max = days[0];
  if (!days.includes(state.day)) {
    const was = state.day, day = nearestDay(days, was);
    const note = $('date-note');
    note.textContent = `No data on ${niceDate(was)} in this section · showing ${niceDate(day)}`; note.hidden = false;
    clearTimeout(note._t); note._t = setTimeout(() => { note.hidden = true; }, 8000);
    state.day = day; state.foContractData = null; state.greeksData = null;
  }
  picker.value = state.day;
  return true;
}
function setTab(tab, load = true) {
  state.tab = tab;
  for (const t of Object.keys(SUBS)) {
    $('tab-' + t).setAttribute('aria-selected', t === tab);
    $('view-' + t).hidden = t !== tab;
  }
  showSub(tab, state.sub[tab], false);
  const dayPicker = document.querySelector('label.day');
  if (dayPicker) dayPicker.hidden = tab === 'data' || tab === 'history' || tab === 'research' || tab === 'paper';                                  // the Data tab is not about one trading day
  clearInterval(state.sg.timer); clearTimeout(state.sg.retry);
  if (!load) return;
  if (tab === 'signals') { $('date').value = state.day; loadSignals().catch(fail); state.sg.timer = setInterval(() => loadSignals().catch(fail), 15000); return; }
  if (tab === 'history') { loadHistory().catch(fail); return; }
  if (tab === 'data') { loadData().catch(fail); return; }
  if (tab === 'research') { loadResearch().catch(fail); return; }
  if (tab === 'paper') { loadPaper().catch(fail); return; }
  if (!syncDays(tab)) { setStatus('No data for this section yet', 'err'); return; }
  if (tab === 'fo') loadFoUnderlyings().catch(fail);
  else if (tab === 'overview') loadOverview().catch(fail);
  else if (tab === 'candles') loadCandleSymbols().catch(fail);
  else loadSymbols().catch(fail);
}
function showSub(tab, sub, rerender = true) {
  if (!SUBS[tab].includes(sub)) sub = SUBS[tab][0];
  state.sub[tab] = sub;
  const view = $('view-' + tab);
  view.querySelectorAll(`.subtabs[data-tab="${tab}"] button`).forEach((b) => b.setAttribute('aria-selected', b.dataset.sub === sub));
  view.querySelectorAll('.subview').forEach((v) => { v.hidden = v.dataset.sub !== sub; });
  writeHash();
  if (rerender) requestAnimationFrame(() => { resizeVisible(); if (tab === 'fo' && sub === 'chain') centreChain(); });
}
document.querySelectorAll('.subtabs').forEach((nav) => nav.querySelectorAll('button').forEach((b) => b.onclick = () => {
  showSub(nav.dataset.tab, b.dataset.sub);
  if (nav.dataset.tab === 'fo' && b.dataset.sub === 'contract' && !state.foContractData && state.foContract) loadFoContract(state.foContract);
  if (nav.dataset.tab === 'fo' && b.dataset.sub === 'greeks') loadGreeks();
  if (nav.dataset.tab === 'data' && state.dt) renderData();
  if (nav.dataset.tab === 'research') loadResearch().catch(fail);
  if (nav.dataset.tab === 'history') (b.dataset.sub === 'volume' ? loadVolume() : (state.hx.data ? (renderHxChart(), loadHxChart()) : loadHxChart())).catch(fail);
}));

/* ---------------------------------------------------------------- start-up */
async function init() {
  const h = readHash();
  state.rs.pick = h.run || null; state.rs.btPick = h.bt || null; state.rs.cgPick = h.cg || null;
  state.pp.pick = h.pp || null; state.pp.day = h.ppday || null;
  try { state.meta = await api('/api/meta', {}); } catch (e) { fail(new Error('Cannot reach the API: ' + e.message)); return; }
  $('demo-banner').hidden = !state.meta.demo;
  $('admin-links').hidden = !state.meta.admin;
  const widths = state.meta.widths.map((w) => [w, WIDTH_LABEL[w] || w + ' s']);
  const wins = state.meta.vol_windows.map((w) => [w, VOLWIN_LABEL[w] || w + ' s']);
  state.width = state.meta.widths.includes(+h.width) ? +h.width : 1;
  state.volwin = state.meta.vol_windows.includes(+h.volwin) ? +h.volwin : 300;
  for (const id of ['width', 'fo-width', 'fo-greeks-width']) fillSelect($(id), widths, state.width);
  for (const id of ['volwin', 'fo-volwin']) fillSelect($(id), wins, state.volwin);
  const cm = (state.meta.candle_minutes || [1]).map((m) => [m, CANDLE_LABEL[m] || m + ' min']);
  const cb = (state.meta.profile_bins || [40]).map((b) => [b, `about ${b}`]);
  state.cMinutes = (state.meta.candle_minutes || []).includes(+h.minutes) ? +h.minutes : 1;
  state.cBins = (state.meta.profile_bins || []).includes(+h.bins) ? +h.bins : 40;
  state.cSource = ['auto', 'live', 'rest'].includes(h.source) ? h.source : 'auto';
  fillSelect($('cd-minutes'), cm, state.cMinutes); fillSelect($('cd-bins'), cb, state.cBins); $('cd-source').value = state.cSource;
  if (!state.meta.days.length && !(state.meta.candle_days || []).length) {        // no intraday data yet: Data and History still say what there is
    ['instrument', 'overview', 'fo', 'candles'].forEach((t) => { $('tab-' + t).hidden = true; });
    const t = ['history', 'research', 'paper'].includes(h.tab) ? h.tab : 'data';                          // the lake may hold prices and history but no intraday ticks
    $('empty').hidden = true; state.sub[t] = SUBS[t].includes(h.sub) ? h.sub : SUBS[t][0]; setTab(t); return;
  }
  const picker = $('date');                                                       // a date picker limited to the days that have data
  const all = [...new Set([...state.meta.days, ...(state.meta.candle_days || [])])].sort().reverse();
  picker.min = all[all.length - 1]; picker.max = all[0];
  state.day = all.includes(h.date) ? h.date : all[0];
  picker.value = state.day;
  state.symbol = h.symbol || null; state.underlying = h.underlying || null; state.expiry = h.expiry || null; state.foContract = h.contract || null;
  state.cSymbol = h.tab === 'candles' ? h.symbol || null : null;
  if (['5', '10', '20', '0'].includes(h.range)) state.range = +h.range;
  if (['active', 'atm', 'all'].includes(h.focus)) state.focus = h.focus;
  $('chain-range').value = String(state.range); $('oi-focus').value = state.focus;
  const tab = SUBS[h.tab] ? h.tab : state.meta.days.length ? 'instrument' : 'candles';
  if (h.sub) state.sub[tab] = h.sub;
  setTab(tab);
}

/* ================================================================ Equities */
async function loadSymbols() {
  setStatus('Loading instruments…', 'busy');
  const syms = await api('/api/symbols', { date: state.day });
  fillSelect($('symbol'), syms.map((s) => [s.symbol, s.symbol.replace(/\.NS$/, '')]));
  if (!syms.find((s) => s.symbol === state.symbol)) state.symbol = syms[0].symbol;
  $('symbol').value = state.symbol;
  await refreshEquity();
}

async function refreshEquity() {
  const id = ++reqId;
  writeHash();
  setStatus('Loading ' + state.symbol + '…', 'busy');
  try {
    const d = await api('/api/day', { date: state.day, symbol: state.symbol, width: state.width, vol_window: state.volwin });
    if (id !== reqId) return;
    state.data = d;
    $('eq-title').textContent = state.symbol.replace(/\.NS$/, '');
    $('eq-sub').textContent = `NSE · ${precisionText(d.width)}`;
    renderKpis('cards', equityKpis(d.summary));
    renderSeries(d, EQ);
    setStatus(`${state.symbol} · ${state.day} · ${countText(d.series.ts.length, d.width)} · times in IST`);
  } catch (e) { if (id === reqId) fail(e); }
}

function renderKpis(target, items) {
  $(target).style.setProperty('--n', items.length);                 // one row on desktop
  $(target).style.setProperty('--nt', items.length <= 4 ? items.length : Math.ceil(items.length / 2));   // two even rows on tablets
  $(target).innerHTML = items.map(([k, v, sub]) => `<div class="kpi"><b>${k}</b><span>${v}</span>${sub ? `<small>${sub}</small>` : ''}</div>`).join('');
}
function equityKpis(s) {
  return [
    ['Last', fmt(s.close), `${signed(s.return_pct, (x) => fmt(x) + '%')} on the open`],
    ['Day high', fmt(s.high), `low ${fmt(s.low)} · open ${fmt(s.open)}`],
    ['Volume', shM(s.volume), [shL(s.volume), `VWAP ${fmt(s.vwap)}`].filter(Boolean).join(' · ')],
    ['Spread', fmt(s.median_spread_bps, 2) + ' bps', `mean ${fmt(s.avg_spread_bps, 2)} bps`],
    ['Realised vol', fmt(s.realised_vol_pct, 1) + '%', 'annualised'],
    [state.width === 0 ? 'Ticks' : 'Bars', fmtInt(s.bars), `book on ${fmt(s.book_coverage_pct, 0)}%`],
  ];
}

/* chart ids per group: Equities (EQ) and the derivatives Contract sub-tab (FC) use the same renderer */
const EQ = { key: 'eq', group: 'eq', price: 'eq-price', volume: 'eq-volume', depth: 'eq-depth', imb: 'eq-imb', spread: 'eq-spread', vol: 'eq-vol', book: 'book-body', note: 'note' };
const FC = { key: 'fc', group: 'fc', price: 'fc-price', volume: 'fc-volume', depth: 'fc-depth', imb: 'fc-imb', spread: 'fc-spread', book: 'fo-contract-book-body', note: 'fo-contract-note' };

function renderSeries(d, ids) {
  const s = d.series, S = d.summary, t = s.ts, T = theme(), step = d.width <= 5 ? 'hv' : 'linear', win = VOLWIN_LABEL[d.vol_window];
  const hasBook = d.has_book, hasOi = d.has_oi && s.oi;
  const p99 = (arr) => { const v = arr.filter((x) => x != null).sort((a, b) => a - b); return v.length ? v[Math.floor(v.length * 0.99)] : 1; };
  const line = (y, name, color, w = 1.4, more = {}) => Object.assign({ x: t, y, name, type: 'scattergl', mode: 'lines', line: { color, width: w, shape: step } }, more);
  // thousands of SVG bars lock up the browser at 1-second resolution: draw dense series as filled GPU steps instead
  const dense = t.length > 1500;
  const bars = (y, name, color, opacity, more = {}) => dense
    ? Object.assign({ x: t, y, name, type: 'scattergl', mode: 'lines', line: { color, width: 0.6, shape: 'hv' }, fill: 'tozeroy', fillcolor: color, opacity }, more)
    : Object.assign({ x: t, y, name, type: 'bar', marker: { color, opacity } }, more);
  const charts = [];

  // price (+ open interest for derivatives)
  {
    const tr = [line(s.close, 'Last', T.acc, 1.6)], lg = [{ name: 'Last', color: T.acc, traces: [0] }];
    if (hasBook) {
      tr.push(line(s.bid, 'Best bid', T.up, 0.7, { opacity: 0.8 }), line(s.ask, 'Best ask', T.down, 0.7, { opacity: 0.8 }));
      lg.push({ name: 'Bid / ask', color: T.fg2, traces: [1, 2], off: true });
    }
    tr.push({ x: [t[0], t[t.length - 1]], y: [S.vwap, S.vwap], name: 'VWAP', type: 'scatter', mode: 'lines', line: { color: T.muted, width: 1, dash: 'dash' }, hoverinfo: 'skip' });
    lg.push({ name: 'VWAP', color: T.muted, kind: 'dash', traces: [tr.length - 1] });
    const layout = baseLayout({ hovermode: 'x unified', xaxis: timeAxis(), yaxis: valAxis({ tickformat: ',.2f', title: phone() ? '' : { text: '₹', font: { size: 11 } } }) });
    if (hasOi) {
      tr.push(Object.assign(line(s.oi, 'Open interest', T.yellow, 1.3), { yaxis: 'y2' }));
      lg.push({ name: 'Open interest (right)', key: 'oi', color: T.yellow, traces: [tr.length - 1] });
      layout.yaxis2 = valAxis({ overlaying: 'y', side: 'right', showgrid: false, tickformat: '.3s' });
      layout.margin = Object.assign({}, layout.margin, { r: phone() ? 40 : 56 });
    }
    plot(ids.price, tr, layout, lg); charts.push(ids.price);
  }
  // volume
  {
    const tr = [bars(s.volume, 'Volume per bar', T.acc, 0.7),
                Object.assign(line(s.cum_volume, 'Cumulative', T.fg2, 1.2), { yaxis: 'y2' })];
    plot(ids.volume, tr, baseLayout({ hovermode: 'x unified', bargap: 0, xaxis: timeAxis(), yaxis: valAxis({ tickformat: '.2s' }),
      yaxis2: valAxis({ overlaying: 'y', side: 'right', showgrid: false, tickformat: '.2s', rangemode: 'tozero' }),
      margin: { l: phone() ? 46 : 64, r: phone() ? 40 : 56, t: 8, b: 30 } }),
      [{ name: 'Per bar', color: T.acc, kind: 'bar', traces: [0] }, { name: 'Cumulative (right)', key: 'cum', color: T.fg2, traces: [1] }]);
    charts.push(ids.volume);
  }
  // size at best: bid up, ask down (raw faint + smoothed)
  if (ids.depth) {
    const neg = (arr) => arr.map((v) => (v == null ? null : -v));
    const qmax = Math.max(p99(s.bid_qty), p99(s.ask_qty), 1) * 1.15;
    const tr = [bars(s.bid_qty, 'Bid size', T.up, 0.25, { hoverinfo: 'skip' }), bars(neg(s.ask_qty), 'Ask size', T.down, 0.25, { hoverinfo: 'skip' }),
                line(s.bid_qty_avg, `Bid (${win} avg)`, T.up, 1.6), line(neg(s.ask_qty_avg), `Ask (${win} avg)`, T.down, 1.6)];
    plot(ids.depth, tr, baseLayout({ hovermode: 'x unified', barmode: 'relative', bargap: 0, xaxis: timeAxis(), yaxis: valAxis({ range: [-qmax, qmax], tickformat: '.2s' }) }),
      [{ name: `Bid (${win} avg)`, key: 'bid', color: T.up, traces: [2] }, { name: `Ask (${win} avg)`, key: 'ask', color: T.down, traces: [3] },
       { name: 'Every second', key: 'raw', color: T.muted, kind: 'bar', traces: [0, 1], off: true }]);
    charts.push(ids.depth);
  }
  if (ids.imb) {
    const tr = [line(s.imbalance_avg, `Imbalance (${win} avg)`, T.yellow, 1.5)];
    plot(ids.imb, tr, baseLayout({ hovermode: 'x unified', xaxis: timeAxis(), yaxis: valAxis({ range: [-1, 1], tickvals: [-1, -0.5, 0, 0.5, 1] }) }),
      [{ name: `${win} average · +1 all bid, −1 all ask`, key: 'imb', color: T.yellow, traces: [0] }]);
    charts.push(ids.imb);
  }
  // spread
  {
    const smax = Math.max(p99(s.spread_bps), 0.1) * 1.2;
    const tr = [line(s.spread_bps, 'Spread (raw)', T.orange, 0.6, { opacity: 0.25, hoverinfo: 'skip' }), line(s.spread_bps_avg, `Spread (${win} avg)`, T.orange, 1.8)];
    plot(ids.spread, tr, baseLayout({ hovermode: 'x unified', xaxis: timeAxis(), yaxis: valAxis({ range: [0, smax], ticksuffix: ' bps' }) }),
      [{ name: `${win} average`, key: 'avg', color: T.orange, traces: [1] }, { name: 'Every second', key: 'raw', color: T.orange, kind: 'bar', traces: [0], off: true }]);
    charts.push(ids.spread);
  }
  if (ids.vol) {
    plot(ids.vol, [line(s.vol_ann, 'Realised vol', T.purple, 1.6)],
      baseLayout({ hovermode: 'x unified', xaxis: timeAxis(), yaxis: valAxis({ rangemode: 'tozero', ticksuffix: '%' }) }),
      [{ name: `${win} window`, key: 'vol', color: T.purple, traces: [0] }]);
    charts.push(ids.vol);
  }
  syncGroup(ids.group, charts);
  const at = new Map(t.map((x, i) => [x, i]));
  charts.forEach((c) => {
    const el = $(c);
    el.removeAllListeners && el.removeAllListeners('plotly_hover');
    el.on('plotly_hover', (ev) => {
      const p = ev.points.find((q) => q.data.x && q.data.x.length === t.length) || ev.points[0];
      const i = p && p.data.x.length === t.length ? p.pointIndex : at.get(String(p && p.x).replace('T', ' ').slice(0, 19));
      if (i != null) bookAt(d, i, ids);
    });
  });
  $(ids.note).textContent = hasBook ? '' : 'This day has no book data (bars from the REST candle API carry no bid or ask), so the book and spread charts are empty.';
  bookAt(d, t.length - 1, ids);
  requestAnimationFrame(resizeVisible);
}

function bookAt(d, i, ids) {
  const s = d.series;
  if (bookMode[ids.key] === 'live') return;            // the live ladder owns the card while it is switched on
  if (i == null || s.ts[i] == null) return;
  const row = (cls, label, px, q) => `<tr class="${cls}"><td>${label}</td><td>${px == null ? '–' : fmt(px)}</td><td>${q == null ? '–' : fmtInt(q)}</td></tr>`;
  const kv = [['Spread', s.spread[i] == null ? '–' : `${fmt(s.spread[i])} · ${fmt(s.spread_bps[i], 2)} bps`], ['Mid', fmt(s.mid[i])],
              ['Imbalance', s.imbalance[i] == null ? '–' : fmt(s.imbalance[i], 2)], ['Last', fmt(s.close[i])], ['Volume', fmtInt(s.volume[i])]];
  if (s.oi && s.oi[i] != null) kv.push(['Open interest', fmtInt(s.oi[i])]);
  kv.push([`Vol (${VOLWIN_LABEL[d.vol_window]})`, s.vol_ann[i] == null ? '–' : fmt(s.vol_ann[i], 1) + '%']);
  $(ids.book).innerHTML = `<div class="ts">${s.ts[i].slice(11)} IST</div>
    <table class="ladder"><tr><td></td><td>Price</td><td>Size</td></tr>${row('ask', 'Ask', s.ask[i], s.ask_qty[i])}${row('bid', 'Bid', s.bid[i], s.bid_qty[i])}</table>
    <dl class="kv">${kv.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>`;
}

/* ================================================================ Market */
const COLS = [
  ['symbol', 'Instrument', (v) => v.replace(/\.NS$/, '')], ['close', 'Last', fmt], ['return_pct', 'Return', (v) => signed(v, (x) => fmt(x) + '%')],
  ['volume', 'Volume', fmtBig], ['turnover', 'Traded value', (v) => '₹' + fmtBig(v)], ['vwap', 'VWAP', fmt],
  ['realised_vol_pct', 'Realised vol', (v) => fmt(v, 1) + '%'], ['median_spread_bps', 'Spread (bps)', (v) => fmt(v, 2)],
  ['avg_bid_qty', 'Avg bid size', fmtInt], ['avg_ask_qty', 'Avg ask size', fmtInt], ['bars', 'Bars', fmtInt],
];

async function loadOverview() {
  const id = ++reqId;
  writeHash();
  setStatus('Loading market…', 'busy');
  const rows = await api('/api/overview', { date: state.day });
  if (id !== reqId) return;
  rows.forEach((r) => { r.turnover = r.vwap != null && r.volume != null ? r.vwap * r.volume : (r.close || 0) * (r.volume || 0); });
  state.overview = rows;
  renderOverview();
  setStatus(`${rows.length} instruments · ${state.day} · times in IST`);
}

function renderOverview() {
  const rows = state.overview, T = theme();
  $('mk-sub').textContent = `NSE · ${rows.length} instruments`;
  const tot = rows.reduce((a, r) => a + (r.turnover || 0), 0);
  const ups = rows.filter((r) => r.return_pct > 0).length;
  const vols = rows.map((r) => r.realised_vol_pct).filter((v) => v != null).sort((a, b) => a - b);
  const med = vols.length ? vols[Math.floor(vols.length / 2)] : null;
  const top = [...rows].sort((a, b) => (b.realised_vol_pct || 0) - (a.realised_vol_pct || 0))[0];
  renderKpis('mk-cards', [
    ['Traded value', '₹' + fmtBig(tot), `${rows.length} instruments`],
    ['Advancers', `${ups} / ${rows.length}`, `${rows.length - ups} declined or flat`],
    ['Median vol', fmt(med, 1) + '%', 'annualised'],
    ['Most volatile', top ? top.symbol.replace(/\.NS$/, '') : '–', top ? fmt(top.realised_vol_pct, 1) + '%' : ''],
  ]);
  renderHeat(); renderLeaders(); renderScatter(); renderTable();
}

function renderHeat() {
  const T = theme(), metric = state.heatMetric;
  const ranked = [...state.overview].filter((r) => r.realised_vol_pct != null).sort((a, b) => b.realised_vol_pct - a.realised_vol_pct);
  const rows = state.heatN ? ranked.slice(0, state.heatN) : ranked;
  const label = { realised_vol_pct: 'volatility', return_pct: 'return', median_spread_bps: 'spread' }[metric];
  $('heat-title').textContent = state.heatN && ranked.length > state.heatN ? `Top ${state.heatN} most volatile` : 'All instruments by volatility';
  $('heat-legend').textContent = `Tile size = traded value · colour = ${label}`;
  const vals = rows.map((r) => r[metric]);
  const diverging = metric === 'return_pct';
  const amax = Math.max(...vals.map((v) => Math.abs(v || 0)), 0.01);
  const trace = {
    type: 'treemap', labels: rows.map((r) => r.symbol.replace(/\.NS$/, '')), parents: rows.map(() => ''), ids: rows.map((r) => r.symbol),
    values: rows.map((r) => Math.max(r.turnover || 0, 1)), branchvalues: 'total',
    customdata: rows.map((r) => [r.realised_vol_pct, r.return_pct, r.median_spread_bps, r.turnover]),
    texttemplate: '<b>%{label}</b><br>%{customdata[0]:.1f}% vol<br>%{customdata[1]:+.2f}%',
    hovertemplate: '<b>%{label}</b><br>Realised vol %{customdata[0]:.1f}%<br>Return %{customdata[1]:+.2f}%<br>Spread %{customdata[2]:.2f} bps<br>Traded ₹%{customdata[3]:,.0f}<extra></extra>',
    textfont: { size: phone() ? 11 : 13, color: '#fff' }, textposition: 'middle center', pathbar: { visible: false }, tiling: { pad: 0 }, root: { color: 'rgba(0,0,0,0)' },
    marker: { colors: vals, line: { width: 2, color: '#000' }, pad: { t: 0, l: 0, r: 0, b: 0 }, showscale: !phone(),
      colorscale: diverging ? [[0, '#d70015'], [0.5, '#2c2c2e'], [1, '#248a3d']] : [[0, '#1f2a37'], [0.4, '#7c3a10'], [0.75, '#e8590c'], [1, '#e5243b']],
      cmin: diverging ? -amax : Math.min(...vals), cmax: diverging ? amax : Math.max(...vals),
      colorbar: { thickness: 10, len: 0.8, outlinewidth: 0, tickfont: { size: 10, color: T.fg2 }, ticksuffix: metric === 'median_spread_bps' ? ' bps' : '%' } },
  };
  Plotly.react('chart-heat', [trace], baseLayout({ margin: { l: 0, r: 0, t: 0, b: 0 } }), Object.assign(config(), { displayModeBar: false }));
  const el = $('chart-heat');
  el.removeAllListeners && el.removeAllListeners('plotly_treemapclick');
  el.on('plotly_treemapclick', (ev) => { openEquity(ev.points[0].id); return false; });
}

function renderLeaders() {
  const rows = state.overview;
  const list = (target, sorted, val, max, cls) => {
    $(target).innerHTML = sorted.slice(0, 5).map((r, i) => `<li data-s="${esc(r.symbol)}"><span class="i">${i + 1}</span><span class="sym">${esc(r.symbol.replace(/\.NS$/, ''))}</span><span class="${cls ? cls(r) : ''}">${val(r)}</span>
      <span class="bar"><i style="width:${Math.max(4, Math.abs(max(r)) * 100).toFixed(1)}%"></i></span></li>`).join('');
    $(target).querySelectorAll('li').forEach((li) => li.onclick = () => openEquity(li.dataset.s));
  };
  const byVol = [...rows].sort((a, b) => (b.realised_vol_pct || 0) - (a.realised_vol_pct || 0));
  const vmax = byVol.length ? byVol[0].realised_vol_pct || 1 : 1;
  list('lead-vol', byVol, (r) => fmt(r.realised_vol_pct, 1) + '%', (r) => (r.realised_vol_pct || 0) / vmax);
  const byMove = [...rows].sort((a, b) => Math.abs(b.return_pct || 0) - Math.abs(a.return_pct || 0));
  const mmax = byMove.length ? Math.abs(byMove[0].return_pct || 1) || 1 : 1;
  list('lead-move', byMove, (r) => (r.return_pct > 0 ? '+' : '') + fmt(r.return_pct) + '%', (r) => (r.return_pct || 0) / mmax, (r) => (r.return_pct >= 0 ? 'pos' : 'neg'));
}

function renderScatter() {
  const rows = state.overview, T = theme();
  const mx = Math.max(...rows.map((r) => r.turnover || 0), 1);
  Plotly.react('chart-scatter', [{
    type: 'scatter', mode: 'markers+text', x: rows.map((r) => r.realised_vol_pct), y: rows.map((r) => r.median_spread_bps),
    text: rows.map((r) => r.symbol.replace(/\.NS$/, '')), textposition: 'top center', textfont: { size: 10, color: T.fg2 },
    customdata: rows.map((r) => r.symbol),
    marker: { size: rows.map((r) => 8 + 34 * Math.sqrt((r.turnover || 0) / mx)), color: rows.map((r) => r.return_pct),
              colorscale: [[0, '#ff453a'], [0.5, '#8e8e93'], [1, '#30d158']], cmid: 0, opacity: 0.75, line: { width: 0 } },
    hovertemplate: '<b>%{text}</b><br>vol %{x:.1f}%<br>spread %{y:.2f} bps<extra></extra>',
  }], baseLayout({ hovermode: 'closest', dragmode: false,
    xaxis: valAxis({ title: { text: 'Realised volatility (%)', font: { size: 11 } }, ticksuffix: '%' }),
    yaxis: valAxis({ title: { text: 'Median spread (bps)', font: { size: 11 } }, rangemode: 'tozero' }),
    margin: { l: phone() ? 50 : 70, r: 20, t: 16, b: 50 } }), Object.assign(config(), { displayModeBar: false }));
  const el = $('chart-scatter');
  el.removeAllListeners && el.removeAllListeners('plotly_click');
  el.on('plotly_click', (ev) => openEquity(ev.points[0].customdata));
}

function renderTable() {
  const rows = [...state.overview];
  const [key, dir] = state.sort;
  rows.sort((a, b) => (a[key] > b[key] ? 1 : a[key] < b[key] ? -1 : 0) * dir * (key === 'symbol' ? -1 : 1));
  $('table').innerHTML = '<thead><tr>' + COLS.map(([k, l]) => `<th data-k="${k}">${l}${state.sort[0] === k ? (state.sort[1] < 0 ? ' ▾' : ' ▴') : ''}</th>`).join('') + '</tr></thead><tbody>' +
    rows.map((r) => `<tr data-s="${esc(r.symbol)}">` + COLS.map(([k, , f]) => `<td>${r[k] == null ? '–' : f(r[k])}</td>`).join('') + '</tr>').join('') + '</tbody>';
  $('table').querySelectorAll('th').forEach((th) => th.onclick = () => { const k = th.dataset.k; state.sort = [k, state.sort[0] === k ? -state.sort[1] : -1]; renderTable(); });
  $('table').querySelectorAll('tbody tr').forEach((tr) => tr.onclick = () => openEquity(tr.dataset.s));
}

function openEquity(sym) { state.symbol = sym; state.sub.instrument = 'price'; setTab('instrument'); }

/* ================================================================ Derivatives */
async function loadFoUnderlyings() {
  setStatus('Loading underlyings…', 'busy');
  const meta = await api('/api/fo/meta', { date: state.day });
  if (!meta.underlyings.length) {
    fillSelect($('underlying'), []); fillSelect($('expiry'), []);
    state.foData = null; $('fo-empty').hidden = false; $('fo-body').hidden = true;
    $('fo-title').textContent = 'Derivatives'; $('fo-sub').textContent = 'NSE';
    setStatus('No futures or options collected on ' + state.day); return;
  }
  fillSelect($('underlying'), meta.underlyings.map((u) => [u, u]),
    (state.underlying = meta.underlyings.includes(state.underlying) ? state.underlying : meta.underlyings[0]));
  await refreshFo();
}

async function refreshFo() {
  const id = ++foReq;
  writeHash();
  setStatus('Loading ' + state.underlying + '…', 'busy');
  try {
    const params = { date: state.day, underlying: state.underlying };
    if (state.expiry) params.expiry = state.expiry;
    const d = await api('/api/fo/chain', params);
    if (id !== foReq) return;
    state.foData = d; state.expiry = d.expiry;
    fillSelect($('expiry'), d.expiries.length ? d.expiries.map((e) => [e, niceDate(e)]) : [['', 'none collected']], d.expiry || '');
    renderFo(d);
    writeHash();
    setStatus(`${d.underlying} · ${state.day} · ${d.futures.length} futures · ${d.chain.length} strikes${d.expiry ? ' for ' + d.expiry : ''}`);
  } catch (e) { if (id === foReq) fail(e); }
}

function maxPain(chain) {
  let best = null;
  for (const k of chain) {
    let pay = 0;
    for (const s of chain) pay += (s.ce_oi || 0) * Math.max(0, k.strike - s.strike) + (s.pe_oi || 0) * Math.max(0, s.strike - k.strike);
    if (best == null || pay < best[1]) best = [k.strike, pay];
  }
  return best ? best[0] : null;
}

function renderFo(d) {
  const has = d && (d.futures.length || d.chain.length);
  $('fo-empty').hidden = !!has; $('fo-body').hidden = !has;
  if (!has) return;
  $('fo-title').textContent = d.underlying;
  $('fo-sub').textContent = `NSE${d.lot_size ? ' · lot size ' + fmtInt(d.lot_size) : ''}`;
  const fut = d.futures[0];
  const mp = d.chain.length ? maxPain(d.chain) : null;
  renderKpis('fo-cards', [
    ['Spot (proxy)', fmt(d.spot), fut ? `near future, ${niceDate(fut.expiry)}` : ''],
    ['ATM strike', fmtInt(d.atm_strike), d.expiry ? `expiry ${niceDate(d.expiry)}` : 'no options'],
    ['Put / call OI', d.pcr == null ? '–' : d.pcr.toFixed(2), d.pcr == null ? '' : d.pcr > 1 ? 'more put interest' : 'more call interest'],
    ['Max pain', fmtInt(mp), mp && d.spot ? `${signed(mp - d.spot, fmtInt)} from spot` : ''],
    ['Call OI', fmtBig(d.total_call_oi), 'this expiry'],
    ['Put OI', fmtBig(d.total_put_oi), 'this expiry'],
  ]);
  renderFoFutures(d); renderKeyStrikes(d); renderChain(d); renderOi(d); fillContracts(d);
}

function renderFoFutures(d) {
  $('fo-futures').innerHTML = '<thead><tr><th>Expiry</th><th>Last</th><th>Basis</th><th>OI</th><th>OI change</th><th>Volume</th></tr></thead><tbody>' +
    d.futures.map((r) => `<tr data-s="${esc(r.symbol)}"><td>${niceDate(r.expiry)}</td><td>${fmt(r.close)}</td>
      <td>${r === d.futures[0] ? '<span class="muted">near</span>' : signed(r.close - d.futures[0].close, fmt)}</td>
      <td>${fmtBig(r.oi)}</td><td>${signed(r.oi_change)}</td><td>${fmtBig(r.volume)}</td></tr>`).join('') +
    (d.futures.length ? '' : '<tr><td colspan="6" class="muted">No futures collected for this underlying.</td></tr>') + '</tbody>';
  $('fo-futures').querySelectorAll('tbody tr[data-s]').forEach((tr) => tr.onclick = () => openContract(tr.dataset.s));
}

function renderKeyStrikes(d) {
  if (!d.chain.length) { $('fo-keys').innerHTML = '<p class="muted">No options collected for this underlying.</p>'; return; }
  const top = (side) => [...d.chain].filter((r) => r[side + '_oi']).sort((a, b) => b[side + '_oi'] - a[side + '_oi']).slice(0, 3);
  const mx = Math.max(...d.chain.map((r) => Math.max(r.ce_oi || 0, r.pe_oi || 0)), 1);
  const block = (title, side, color, hint) => `<h4 style="margin:6px 0 4px;font-size:12px;color:var(--muted);font-weight:500">${title} <span class="muted">· ${hint}</span></h4>
    <ol class="rank">${top(side).map((r, i) => `<li data-s="${esc(r[side + '_symbol'])}"><span class="i">${i + 1}</span><span class="sym">${fmtInt(r.strike)} ${side.toUpperCase()}</span><span>${fmtBig(r[side + '_oi'])}</span>
      <span class="bar"><i style="width:${(r[side + '_oi'] / mx * 100).toFixed(1)}%;background:${color}"></i></span></li>`).join('')}</ol>`;
  $('fo-keys').innerHTML = block('Calls', 'ce', 'var(--teal)', 'often read as resistance') + block('Puts', 'pe', 'var(--orange)', 'often read as support');
  $('fo-keys').querySelectorAll('li').forEach((li) => li.onclick = () => openContract(li.dataset.s));
}

function strikesAround(d, n) {
  if (!n || !d.chain.length) return d.chain;
  let i = d.chain.findIndex((r) => r.strike === d.atm_strike);
  if (i < 0) i = Math.floor(d.chain.length / 2);
  const lo = Math.max(0, Math.min(i - n, d.chain.length - (2 * n + 1)));   // near an end of the ladder, borrow rows from the other side
  return d.chain.slice(lo, lo + 2 * n + 1);
}

function renderChain(d) {
  $('fo-chain-title').innerHTML = `Option chain<span class="hint">${esc(d.underlying)} · ${d.expiry ? niceDate(d.expiry) : 'no option expiry collected'}</span>`;
  const rows = strikesAround(d, state.range);
  const mxc = Math.max(...rows.map((r) => r.ce_oi || 0), 1), mxp = Math.max(...rows.map((r) => r.pe_oi || 0), 1);
  const hasGk = rows.some((r) => r.ce_iv != null || r.pe_iv != null || r.ce_delta != null || r.pe_delta != null);
  const cell = (sym, html, cls) => sym ? `<td class="${cls}" data-s="${esc(sym)}">${html}</td>` : `<td class="${cls} na">–</td>`;
  const body = rows.map((r) => {
    const itm = (d.spot != null ? (r.strike < d.spot ? ' itm-ce' : r.strike > d.spot ? ' itm-pe' : '') : '');
    return `<tr class="${r.strike === d.atm_strike ? 'atm' : ''}${itm}">` +
      cell(r.ce_symbol, fmtBig(r.ce_oi), 'ce oi" style="--w:' + ((r.ce_oi || 0) / mxc * 100).toFixed(1) + '%') +
      cell(r.ce_symbol, r.ce_oi_change == null ? '–' : signed(r.ce_oi_change, fmtBig), 'ce opt') +
      cell(r.ce_symbol, fmtBig(r.ce_volume), 'ce opt') +
      (hasGk ? cell(r.ce_symbol, fmt(r.ce_iv, 1), 'ce opt gk') + cell(r.ce_symbol, fmt(r.ce_delta, 2), 'ce opt gk') : '') + cell(r.ce_symbol, fmt(r.ce_close), 'ce') +
      `<td class="strike">${fmtInt(r.strike)}</td>` +
      cell(r.pe_symbol, fmt(r.pe_close), 'pe') +
      (hasGk ? cell(r.pe_symbol, fmt(r.pe_delta, 2), 'pe opt gk') + cell(r.pe_symbol, fmt(r.pe_iv, 1), 'pe opt gk') : '') + cell(r.pe_symbol, fmtBig(r.pe_volume), 'pe opt') +
      cell(r.pe_symbol, r.pe_oi_change == null ? '–' : signed(r.pe_oi_change, fmtBig), 'pe opt') +
      cell(r.pe_symbol, fmtBig(r.pe_oi), 'pe oi" style="--w:' + ((r.pe_oi || 0) / mxp * 100).toFixed(1) + '%') + '</tr>';
  }).join('');
  $('fo-chain').innerHTML = `<thead><tr><th>Call OI</th><th class="opt">OI chg</th><th class="opt">Volume</th>${hasGk ? '<th class="opt">IV</th><th class="opt">&Delta;</th>' : ''}<th>Call last</th><th class="strike">Strike</th>
    <th>Put last</th>${hasGk ? '<th class="opt">&Delta;</th><th class="opt">IV</th>' : ''}<th class="opt">Volume</th><th class="opt">OI chg</th><th>Put OI</th></tr></thead>
    <tbody>${body || '<tr><td colspan="13" class="muted">No options collected for this expiry.</td></tr>'}</tbody>`;
  $('fo-chain').querySelectorAll('td[data-s]').forEach((td) => td.onclick = () => openContract(td.dataset.s));
  centreChain();
}
function centreChain() {                               // scroll only the table (never the page) so the money row is in view
  const atm = $('fo-chain').querySelector('tr.atm'), box = $('fo-chain').parentElement;
  if (atm && box.clientHeight) box.scrollTop = Math.max(0, atm.offsetTop - box.clientHeight / 2 + atm.offsetHeight / 2);
}

function oiRows(d) {
  if (state.focus === 'all') return d.chain;
  if (state.focus === 'atm') return strikesAround(d, 10);
  const top = [...d.chain].sort((a, b) => ((b.ce_oi || 0) + (b.pe_oi || 0)) - ((a.ce_oi || 0) + (a.pe_oi || 0))).slice(0, 15);
  return top.sort((a, b) => a.strike - b.strike);
}

function renderOi(d) {
  const T = theme(), rows = oiRows(d), strikes = rows.map((r) => fmtInt(r.strike));
  const all = state.focus === 'all';
  const h = Math.max(phone() ? 360 : 420, all ? rows.length * 22 + 60 : 0);
  $('chart-oi').style.height = h + 'px';
  $('oi-scroll').classList.toggle('scroll-y', all);
  const atmLabel = d.atm_strike != null ? fmtInt(d.atm_strike) : null;
  const shapes = atmLabel && strikes.includes(atmLabel) ? [{ type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: atmLabel, y1: atmLabel, line: { color: T.acc, width: 1, dash: 'dot' } }] : [];
  const bar = (side, color, sign) => ({ type: 'bar', orientation: 'h', y: strikes, x: rows.map((r) => sign * (r[side + '_oi'] || 0)), name: side === 'ce' ? 'Calls' : 'Puts',
    marker: { color }, customdata: rows.map((r) => r[side + '_oi'] || 0), hovertemplate: `Strike %{y}<br>${side === 'ce' ? 'Call' : 'Put'} OI %{customdata:,}<extra></extra>` });
  plot('chart-oi', [bar('ce', T.teal, -1), bar('pe', T.orange, 1)], baseLayout({
    barmode: 'overlay', bargap: 0.25, hovermode: 'closest', dragmode: false, shapes, height: h,
    xaxis: valAxis({ tickformat: '~s', title: { text: '← calls · puts →', font: { size: 11 } } }),
    yaxis: valAxis({ type: 'category', categoryorder: 'array', categoryarray: strikes, tickfont: { size: 11 } }),
    margin: { l: phone() ? 58 : 72, r: 16, t: 8, b: 44 } }),
    [{ name: 'Calls', color: T.teal, kind: 'bar', traces: [0] }, { name: 'Puts', color: T.orange, kind: 'bar', traces: [1] }], Object.assign(config(), { displayModeBar: false }));
  const chg = (side, color) => ({ type: 'bar', orientation: 'h', y: strikes, x: rows.map((r) => r[side + '_oi_change'] || 0), name: side === 'ce' ? 'Calls' : 'Puts',
    marker: { color }, hovertemplate: `Strike %{y}<br>${side === 'ce' ? 'Call' : 'Put'} OI change %{x:+,}<extra></extra>` });
  const hc = Math.max(phone() ? 300 : 360, rows.length * 22 + 60);
  $('chart-oichg').style.height = hc + 'px';
  plot('chart-oichg', [chg('ce', T.teal), chg('pe', T.orange)], baseLayout({
    barmode: 'group', bargap: 0.2, hovermode: 'closest', dragmode: false, shapes, height: hc,
    xaxis: valAxis({ tickformat: '~s', zerolinecolor: T.fg2 }), yaxis: valAxis({ type: 'category', categoryorder: 'array', categoryarray: strikes, tickfont: { size: 11 } }),
    margin: { l: phone() ? 58 : 72, r: 16, t: 8, b: 30 } }),
    [{ name: 'Calls', color: T.teal, kind: 'bar', traces: [0] }, { name: 'Puts', color: T.orange, kind: 'bar', traces: [1] }], Object.assign(config(), { displayModeBar: false }));
  for (const id of ['chart-oi', 'chart-oichg']) {
    const el = $(id);
    el.removeAllListeners && el.removeAllListeners('plotly_click');
    el.on('plotly_click', (ev) => {
      const r = rows[ev.points[0].pointIndex];
      const sym = r && (ev.points[0].curveNumber === 0 ? r.ce_symbol : r.pe_symbol);
      if (sym) openContract(sym);
    });
  }
}

/* ---------------------------------------------------------------- Derivatives: one contract */
const FO_TYPE = (sym, d) => {
  const f = d.futures.find((x) => x.symbol === sym);
  if (f) return { label: `${d.underlying} future · ${niceDate(f.expiry)}`, kind: 'FUT' };
  for (const r of d.chain) {
    if (r.ce_symbol === sym) return { label: `${d.underlying} ${fmtInt(r.strike)} call · ${niceDate(d.expiry)}`, kind: 'CE' };
    if (r.pe_symbol === sym) return { label: `${d.underlying} ${fmtInt(r.strike)} put · ${niceDate(d.expiry)}`, kind: 'PE' };
  }
  return { label: sym, kind: '' };
};

function fillContracts(d) {
  const groupsOut = [];
  if (d.futures.length) groupsOut.push({ group: 'Futures', items: d.futures.map((f) => [f.symbol, `Future · ${niceDate(f.expiry)}`]) });
  const near = strikesAround(d, 20);
  const ce = near.filter((r) => r.ce_symbol).map((r) => [r.ce_symbol, `${fmtInt(r.strike)} call`]);
  const pe = near.filter((r) => r.pe_symbol).map((r) => [r.pe_symbol, `${fmtInt(r.strike)} put`]);
  if (ce.length) groupsOut.push({ group: `Calls · ${niceDate(d.expiry)}`, items: ce });
  if (pe.length) groupsOut.push({ group: `Puts · ${niceDate(d.expiry)}`, items: pe });
  const flat = groupsOut.flatMap((g) => g.items.map(([v]) => v));
  const atmCe = (d.chain.find((r) => r.strike === d.atm_strike) || {}).ce_symbol;
  const sel = flat.includes(state.foContract) ? state.foContract : (d.futures[0] ? d.futures[0].symbol : atmCe || flat[0] || null);
  fillSelect($('fo-contract'), groupsOut, sel);
  const optGroups = groupsOut.filter((g) => g.group !== 'Futures');
  const optFlat = optGroups.flatMap((g) => g.items.map(([v]) => v));
  fillSelect($('fo-greeks-contract'), optGroups, optFlat.includes(sel) ? sel : (atmCe || optFlat[0] || null));
  state.foContract = sel; state.foContractData = null; state.greeksData = null;
  if (sel && state.sub.fo === 'contract') loadFoContract(sel);
  if (state.sub.fo === 'greeks') loadGreeks();
}

function openContract(sym) {
  if (!sym) return;
  state.foContract = sym;
  if (![...$('fo-contract').options].some((o) => o.value === sym)) {
    const o = document.createElement('option'); o.value = sym; o.textContent = FO_TYPE(sym, state.foData).label; $('fo-contract').appendChild(o);
  }
  $('fo-contract').value = sym;
  if (OPTION_RE.test(sym)) {
    if (![...$('fo-greeks-contract').options].some((o) => o.value === sym)) {
      const o = document.createElement('option'); o.value = sym; o.textContent = FO_TYPE(sym, state.foData).label; $('fo-greeks-contract').appendChild(o);
    }
    $('fo-greeks-contract').value = sym;
  }
  state.greeksData = null;
  showSub('fo', 'contract');
  loadFoContract(sym);
}

async function loadFoContract(sym) {
  if (!sym) return;
  const id = ++fcReq;
  writeHash();
  setStatus('Loading ' + sym + '…', 'busy');
  try {
    const d = await api('/api/day', { date: state.day, symbol: sym, width: state.width, vol_window: state.volwin });
    if (id !== fcReq) return;
    state.foContractData = d;
    const s = d.summary;
    $('fo-contract-meta').textContent = FO_TYPE(sym, state.foData).label + ` · ${precisionText(d.width)}`;
    renderKpis('fo-contract-cards', [
      ['Last', fmt(s.close), `${signed(s.return_pct, (x) => fmt(x) + '%')} on the open`],
      ['Day high', fmt(s.high), `low ${fmt(s.low)} · VWAP ${fmt(s.vwap)}`],
      ['Volume', fmtBig(s.volume), `${fmtInt(s.bars)} bars`],
      ['Open interest', fmtBig(s.oi_last), s.oi_change == null ? '' : `${signed(s.oi_change, fmtBig)} today`],
      ['Spread', fmt(s.median_spread_bps, 2) + ' bps', `book on ${fmt(s.book_coverage_pct, 0)}%`],
      ['Realised vol', fmt(s.realised_vol_pct, 1) + '%', 'annualised'],
    ]);
    renderSeries(d, FC);
    setStatus(`${sym} · ${state.day} · ${countText(d.series.ts.length, d.width)} · times in IST`);
  } catch (e) { if (id === fcReq) fail(e); }
}

/* ---------------------------------------------------------------- Greeks (options only) */
const OPTION_RE = /_(CE|PE)_/;
let gkReq = 0;
function clearGreeks() { ['iv', 'delta', 'gamma', 'theta', 'vega', 'rho'].forEach((k) => { const el = $('gk-' + k); if (el.data) Plotly.purge(el); }); $('fo-greeks-cards').innerHTML = ''; }
async function loadGreeks() {
  const sym = $('fo-greeks-contract').value;            // always an option; the futures belong to the Contract view
  if (!state.day) return;
  if (!sym || !OPTION_RE.test(sym)) {
    clearGreeks(); $('fo-greeks-meta').textContent = '';
    $('fo-greeks-note').textContent = 'Greeks apply to options: pick a call or put, or click one in the option chain.'; return;
  }
  const id = ++gkReq;
  setStatus('Loading Greeks for ' + sym + '…', 'busy');
  try {
    const d = await api('/api/fo/greeks', { date: state.day, symbol: sym, width: state.width });
    if (id !== gkReq) return;
    state.greeksData = d;
    $('fo-greeks-meta').textContent = FO_TYPE(sym, state.foData).label + ` · ${precisionText(d.width)}`;
    if (!d.available || !d.series.ts || !d.series.ts.length) {
      clearGreeks();
      $('fo-greeks-note').textContent = 'No Greeks stored for this option on this day.';
      setStatus(`${sym} · ${state.day} · no Greeks stored`); return;
    }
    const comp = d.computed || [];
    $('fo-greeks-note').textContent = comp.length
      ? `Last reading in each bar. ${comp.join(', ')} ${comp.length > 1 ? 'are' : 'is'} computed from IV and the underlying future (Black-Scholes); the rest come from the feed.`
      : (['theta', 'vega', 'rho'].every((k) => d.series[k].every((v) => v == null))
        ? 'IV, delta and gamma from the feed. Theta, vega and rho are not available for this day.'
        : 'Last reading in each bar, as delivered by the feed.');
    renderGreeks(d);
    setStatus(`${sym} · ${state.day} · ${countText(d.series.ts.length, d.width)} · times in IST`);
  } catch (e) { if (id === gkReq) fail(e); }
}
function renderGreeks(d) {
  const s = d.series, t = s.ts, T = theme(), step = d.width <= 5 ? 'hv' : 'linear';
  const defs = [['iv', 'IV', T.purple, '%', ',.2f'], ['delta', 'Delta', T.acc, '', '.3f'], ['gamma', 'Gamma', T.teal, '', '.5f'],
                ['theta', 'Theta', T.down, '', ',.2f'], ['vega', 'Vega', T.yellow, '', ',.2f'], ['rho', 'Rho', T.orange, '', ',.2f']];
  const last = (a) => { for (let i = a.length - 1; i >= 0; i--) if (a[i] != null) return a[i]; return null; };
  renderKpis('fo-greeks-cards', [['IV', fmt(last(s.iv), 1) + '%', 'implied volatility'], ['Delta', fmt(last(s.delta), 3), ''], ['Gamma', fmt(last(s.gamma), 5), ''],
    ['Theta', fmt(last(s.theta), 2), 'per day' + ((d.computed || []).includes('theta') ? ' · computed' : '')], ['Vega', fmt(last(s.vega), 2), 'per vol point' + ((d.computed || []).includes('vega') ? ' · computed' : '')], ['Rho', fmt(last(s.rho), 2), 'per rate point' + ((d.computed || []).includes('rho') ? ' · computed' : '')]]);
  const ids = [];
  defs.forEach(([k, name, color, suffix, tf]) => {
    const id = 'gk-' + k;
    plot(id, [{ x: t, y: s[k], name, type: 'scattergl', mode: 'lines', line: { color, width: 1.6, shape: step } }],
      baseLayout({ hovermode: 'x unified', xaxis: timeAxis(), yaxis: valAxis({ tickformat: tf, ticksuffix: suffix }) }),
      [{ name, color, traces: [0] }]);
    ids.push(id);
  });
  syncGroup('gk', ids);
  requestAnimationFrame(resizeVisible);
}

/* ---------------------------------------------------------------- live five-level book (memory only, never stored) */
const bookMode = { eq: 'cursor', fc: 'cursor' };
const BOOKS = { eq: { body: 'book-body', symbol: () => state.symbol, data: () => state.data, ids: EQ },
                fc: { body: 'fo-contract-book-body', symbol: () => state.foContract, data: () => state.foContractData, ids: FC } };
const liveBusy = {};
function ladderHtml(b) {
  const mx = Math.max(1, ...b.bids.map((x) => x[1]), ...b.asks.map((x) => x[1]));
  const row = (cls, [p, q]) => `<tr class="${cls}"><td class="q" style="--w:${(q / mx * 100).toFixed(0)}%">${fmtInt(q)}</td><td class="px">${fmt(p)}</td></tr>`;
  const bb = b.bids[0], ba = b.asks[0];
  const sum = (a) => a.reduce((t, x) => t + x[1], 0), tb = sum(b.bids), ta = sum(b.asks);
  const kv = [['Spread', bb && ba ? `${fmt(ba[0] - bb[0])} · ${fmt((ba[0] - bb[0]) / ((ba[0] + bb[0]) / 2) * 1e4, 2)} bps` : '–'],
              ['Bid size (5)', fmtInt(tb)], ['Ask size (5)', fmtInt(ta)], ['Imbalance (5)', tb + ta ? fmt((tb - ta) / (tb + ta), 2) : '–'], ['Last', fmt(b.ltp)]];
  const at = new Date(b.ts).toLocaleTimeString('en-GB', { timeZone: 'Asia/Kolkata', hour12: false });
  return `<div class="ts">${at} IST · ${b.age_s < 1 ? 'just now' : fmt(b.age_s, 0) + ' s ago'} · live, not stored</div>
    <table class="ladder5"><tr class="hd"><td class="muted">Size</td><td class="px muted">Price</td></tr>${b.asks.slice(0, 5).reverse().map((x) => row('ask', x)).join('')}
    <tr class="mid"><td colspan="2">${bb && ba ? 'spread ' + fmt(ba[0] - bb[0]) : ''}</td></tr>${b.bids.slice(0, 5).map((x) => row('bid', x)).join('')}</table>
    <dl class="kv">${kv.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>`;
}
async function pollLive(key) {
  const B = BOOKS[key], sym = B.symbol(), el = $(B.body);
  if (!sym || liveBusy[key]) return;
  liveBusy[key] = true;
  try {
    const b = await api('/api/live_book', { symbol: sym });
    if (bookMode[key] === 'live' && sym === B.symbol()) el.innerHTML = ladderHtml(b);
  } catch (e) {
    if (bookMode[key] === 'live') el.innerHTML = `<p class="muted">Live depth needs the feed to be running during market hours.<br>${esc(e.message)}</p>`;
  } finally { liveBusy[key] = false; }
}
function setBookMode(key, mode) {
  bookMode[key] = mode;
  document.querySelectorAll(`.seg[data-book="${key}"] button`).forEach((b) => b.setAttribute('aria-pressed', b.dataset.mode === mode));
  const B = BOOKS[key];
  if (mode === 'live') { $(B.body).innerHTML = '<p class="muted">Waiting for the first update…</p>'; pollLive(key); }
  else { const d = B.data(); if (d) bookAt(d, d.series.ts.length - 1, B.ids); else $(B.body).textContent = 'Hover a chart to see the best bid and ask at that second.'; }
}
document.querySelectorAll('.seg').forEach((seg) => seg.querySelectorAll('button').forEach((b) => b.onclick = () => setBookMode(seg.dataset.book, b.dataset.mode)));
setInterval(() => {                                        // one timer; only cards that are on screen and switched to live poll
  if (document.hidden) return;
  for (const key of Object.keys(BOOKS)) if (bookMode[key] === 'live' && $(BOOKS[key].body).offsetParent !== null) pollLive(key);
}, 1000);

/* ================================================================ Candles: minute candles and the volume profile */
async function loadCandleSymbols() {
  setStatus('Loading instruments…', 'busy');
  const syms = await api('/api/candles/symbols', { date: state.day });
  state.cList = syms;
  $('cd-list').innerHTML = searchOptions(syms);
  if (!syms.find((x) => x.symbol === state.cSymbol)) {                                // keep the market the viewer was in, else India, else the first
    state.cSymbol = (syms.find((x) => x.market === state.cMarket) || syms.find((x) => x.market === 'IN') || syms[0]).symbol;
  }
  state.cMarket = syncPickers(CD_PICK, syms, state.cSymbol).market;
  await refreshCandles();
}
function pickCd(sym) { state.cSymbol = sym; state.cMarket = syncPickers(CD_PICK, state.cList, sym).market; refreshCandles(); }

async function refreshCandles() {
  const id = ++cdReq;
  writeHash();
  setStatus('Loading ' + state.cSymbol + '…', 'busy');
  $('cd-source-field').hidden = state.cMarket !== 'IN';                               // only India has both a live feed and REST candles
  try {
    const d = await api('/api/candles', { date: state.day, symbol: state.cSymbol, minutes: state.cMinutes, bins: state.cBins, source: state.cMarket === 'IN' ? state.cSource : 'auto' });
    if (id !== cdReq) return;
    state.cData = d;
    const ex = d.exchange, ticker = d.symbol.replace(/\.NS$/, '');
    $('cd-title').textContent = d.name ? `${d.name} (${ticker})` : ticker;
    $('cd-sub').textContent = `${ex.exchange} · ${CURRENCY_NAME[ex.currency] || ex.currency} · ${ex.tz_label}`;
    renderKpis('cd-cards', candleKpis(d.summary, d.profile, ex));
    renderCandles(d);
    setStatus(`${ticker} · ${fmtInt(d.summary.candles)} candles · times in ${ex.tz_label}`);
  } catch (e) {
    if (id !== cdReq) return;
    state.cData = null; $('cd-cards').innerHTML = '';                       // never leave the previous instrument's charts under an error
    ['cd-price', 'cd-volume', 'cd-profile'].forEach((c) => { if ($(c).data) Plotly.purge(c); });
    $('cd-levels').innerHTML = ''; $('cd-note').textContent = '';
    fail(e);
  }
}

function candleKpis(S, P, ex) {
  const c = ex.currency, has = P && P.poc != null;
  return [
    ['Last price', `${fmt(S.close)} ${c}`, `${signed(S.return_pct, (x) => fmt(x) + '%')} on the open`],
    ['Day high', `${fmt(S.high)} ${c}`, `low ${fmt(S.low)} · open ${fmt(S.open)}`],
    ['Volume', shM(S.volume), shL(S.volume) ? `${shL(S.volume)} shares` : 'shares'],
    ['Most traded price', has ? `${fmt(P.poc)} ${c}` : '–', has ? `value area ${fmt(P.val)}–${fmt(P.vah)}` : ''],
    ['Candles', fmtInt(S.candles), `${S.first_time}–${S.last_time} ${ex.tz_label}`],
    ['Up / down', `${fmtInt(S.up_candles)} / ${fmtInt(S.down_candles)}`, `peak volume at ${S.peak_time}`],
  ];
}

function renderCandles(d) {
  const s = d.series, P = d.profile || {}, S = d.summary, T = theme(), t = s.ts, hasP = !!(P.prices && P.prices.length);
  const ex = d.exchange, cur = ex.currency, day = t[0].slice(0, 10);
  const hm = (v, add) => { const [h, m] = v.split(':').map(Number), x = h * 60 + m + add; return `${String(Math.floor(x / 60)).padStart(2, '0')}:${String(x % 60).padStart(2, '0')}`; };
  const range = [`${day} ${hm(ex.open, -5)}`, `${day} ${hm(ex.close, 5)}`];        // this exchange's session in its own time, so a gap in the capture shows as a gap
  const breaks = ex.lunch ? [{ pattern: 'hour', bounds: ex.lunch.map((v) => { const [h, m] = v.split(':').map(Number); return h + m / 60; }) }] : [];
  $('cd-price-hint').textContent = `${ex.tz_label} · ${cur}`;
  const pocAt = hasP ? P.volume.indexOf(Math.max(...P.volume)) : -1;
  const hline = (y, color, dash, w = 1) => ({ type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: y, y1: y, line: { color, width: w, dash } });
  const levelShapes = hasP ? [
    { type: 'rect', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: P.val, y1: P.vah, fillcolor: T.acc, opacity: 0.07, line: { width: 0 }, layer: 'below' },
    hline(P.poc, T.orange, 'dash', 1.2), hline(P.vah, T.muted, 'dot'), hline(P.val, T.muted, 'dot')] : [];

  // candles, running VWAP and the profile on the same price axis
  {
    const tr = [{ type: 'candlestick', x: t, open: s.open, high: s.high, low: s.low, close: s.close, name: 'Price', whiskerwidth: 0.5,
                  increasing: { line: { color: T.up, width: 1 }, fillcolor: T.up }, decreasing: { line: { color: T.down, width: 1 }, fillcolor: T.down } },
                { x: t, y: s.vwap, name: 'VWAP', type: 'scatter', mode: 'lines', line: { color: T.yellow, width: 1.4 }, hovertemplate: 'VWAP %{y:,.2f}<extra></extra>' }];
    const lg = [{ name: 'Candles', color: T.acc, kind: 'bar', traces: [0] }, { name: 'VWAP', color: T.yellow, traces: [1] }];
    if (hasP) {
      tr.push({ type: 'bar', orientation: 'h', x: P.volume, y: P.prices, width: P.step * 0.9, xaxis: 'x2', yaxis: 'y', name: 'Volume at price',
                marker: { color: P.prices.map((_, i) => (i === pocAt ? T.orange : T.acc)), opacity: 0.5 }, hovertemplate: '%{y:,.2f} · %{x:,.0f} shares<extra></extra>' });
      lg.push({ name: 'Volume profile (right)', key: 'prof', color: T.acc, kind: 'bar', traces: [2] });
    }
    const layout = baseLayout({
      hovermode: 'closest', shapes: levelShapes,
      xaxis: timeAxis({ domain: [0, hasP ? 0.8 : 1], range, rangebreaks: breaks, rangeslider: { visible: false }, hoverformat: '%H:%M' }),
      xaxis2: { domain: [0.82, 1], anchor: 'y', showgrid: false, showticklabels: false, zeroline: false, showline: false, rangemode: 'tozero' },
      yaxis: valAxis({ tickformat: ',.2f', title: phone() ? '' : { text: cur, font: { size: 11 } } }),
    });
    plot('cd-price', tr, layout, lg);
  }
  // volume per candle, coloured by direction
  {
    const w = d.minutes * 60000 * 0.85;
    plot('cd-volume', [{ x: t, y: s.volume, type: 'bar', width: w, marker: { color: s.up.map((u) => (u ? T.up : T.down)), opacity: 0.75 },
                         hovertemplate: '%{x|%H:%M} · %{y:,.0f}<extra></extra>' }],
      baseLayout({ bargap: 0, xaxis: timeAxis({ range, rangebreaks: breaks, hoverformat: '%H:%M' }), yaxis: valAxis({ tickformat: '.2s', rangemode: 'tozero' }) }),
      [{ name: 'Volume', color: T.acc, kind: 'bar', traces: [0] }]);
    syncGroup('cd', ['cd-price', 'cd-volume']);
  }
  // the profile on its own, up volume against down volume, with the levels marked
  if (hasP) {
    const tr = [{ type: 'bar', orientation: 'h', x: P.up, y: P.prices, width: P.step * 0.9, name: 'Up candles', marker: { color: T.up, opacity: 0.65 },
                  hovertemplate: '%{y:,.2f} · up %{x:,.0f}<extra></extra>' },
                { type: 'bar', orientation: 'h', x: P.down, y: P.prices, width: P.step * 0.9, name: 'Down candles', marker: { color: T.down, opacity: 0.65 },
                  hovertemplate: '%{y:,.2f} · down %{x:,.0f}<extra></extra>' }];
    const note = (y, text, color) => ({ xref: 'paper', x: 1, xanchor: 'right', yref: 'y', y, yanchor: 'bottom', text, showarrow: false, font: { size: 10, color } });
    plot('cd-profile', tr, baseLayout({
      barmode: 'stack', hovermode: 'closest', bargap: 0, shapes: levelShapes,
      annotations: [note(P.vah, 'VAH', T.muted), note(P.poc, 'POC', T.orange), note(P.val, 'VAL', T.muted)],
      xaxis: { gridcolor: T.grid, linecolor: T.line, zeroline: false, tickformat: '.2s', rangemode: 'tozero' },
      yaxis: valAxis({ tickformat: ',.2f' }),
    }), [{ name: 'Up candles', color: T.up, kind: 'bar', traces: [0] }, { name: 'Down candles', color: T.down, kind: 'bar', traces: [1] }]);
  } else if ($('cd-profile').data) Plotly.purge('cd-profile');

  // key levels against the last price
  const last = S.close;
  const rows = [['Day high', S.high], ['Value area high', P.vah], ['VWAP', S.vwap], ['Most traded price', P.poc], ['Value area low', P.val], ['Day low', S.low]]
    .filter(([, v]) => v != null).sort((a, b) => b[1] - a[1]);
  $('cd-levels').innerHTML = `<thead><tr><th>Level</th><th class="num">Price (${cur})</th><th class="num">vs last</th></tr></thead><tbody>` +
    rows.map(([k, v]) => `<tr><td>${k}</td><td class="num">${fmt(v)}</td><td class="num">${signed((v / last - 1) * 100, (x) => fmt(x) + '%')}</td></tr>`).join('') +
    `<tr><td>Last</td><td class="num"><b>${fmt(last)}</b></td><td class="num">–</td></tr></tbody>`;
  $('cd-note').textContent = hasP
    ? `Volume by price: each candle's volume is spread across its price range. Most traded price (POC) is the level with the most volume; the value area (VAL to VAH) holds ${P.value_area_pct.toFixed(0)}% of the day's volume.`
      + (d.source === 'rest' ? ' VWAP is computed from the candles.' : '')
    : 'No traded volume on this day.';
  requestAnimationFrame(resizeVisible);
}

/* ---------------------------------------------------------------- wiring */
$('date').onchange = (e) => {
  const want = e.target.value;
  if (!want) { e.target.value = state.day; return; }                              // cleared: keep the current day
  const days = daysFor(state.tab);
  const day = days.includes(want) ? want : nearestDay(days, want);
  const note = $('date-note');
  note.hidden = day === want;
  if (day !== want) {                                                             // no data that day: say so and move to the nearest day with data
    note.textContent = `No data on ${niceDate(want)} · showing ${niceDate(day)}`;
    clearTimeout(note._t); note._t = setTimeout(() => { note.hidden = true; }, 8000);
  }
  e.target.value = day;
  state.day = day; state.foContractData = null; state.greeksData = null; state.sg.moved = true; setTab(state.tab);
};
/* ================================================================ History: prices and volume per instrument */
const HX_TF = [['1d', 'Daily'], ['1m', '1 minute'], ['5m', '5 minutes'], ['15m', '15 minutes'], ['60m', '1 hour']];
const HX_RANGES = {
  '1d': [['1 month', 31], ['3 months', 92], ['6 months', 183], ['1 year', 365], ['5 years', 1826], ['10 years', 3652], ['All', 40000]],
  '1m': [['1 day', 1], ['2 days', 2], ['5 days', 5], ['10 days', 10], ['30 days', 30]],
  '5m': [['5 days', 5], ['10 days', 10], ['30 days', 30], ['90 days', 90]],
  '15m': [['10 days', 10], ['30 days', 30], ['90 days', 90], ['180 days', 180]],
  '60m': [['30 days', 30], ['90 days', 90], ['180 days', 180], ['1 year', 365], ['2 years', 730]],
};
const HX_BAR = { '1d': 'daily', '1m': '1-minute', '5m': '5-minute', '15m': '15-minute', '60m': 'hourly' };
const HX_DEFAULT = { '1d': 365, '1m': 5, '5m': 30, '15m': 90, '60m': 365 };
async function loadHistory() {
  setStatus('Reading the instrument list…', 'busy');
  if (!state.hx.instruments) {
    state.hx.instruments = await api('/api/history/instruments', {});
    $('hx-list').innerHTML = searchOptions(state.hx.instruments);
    fillSelect($('hx-tf'), HX_TF, state.hx.tf);
    const mk = [...new Set(state.hx.instruments.filter((i) => i.daily_days).map((i) => i.market))].sort();
    fillSelect($('hv-market'), [['', 'All markets'], ...mk.map((m) => [m, MARKET_NAME[m] || m])], state.hx.vol.market);
  }
  if (!state.hx.instruments.length) { showHxMsg('The lake has no daily candles or 1-minute bars yet.'); setStatus('No prices yet', 'err'); return; }
  if (!state.hx.symbol) {
    const pick = state.hx.instruments.find((i) => i.symbol === 'NSE_INDEX:Nifty 50') || state.hx.instruments.find((i) => i.daily_days) || state.hx.instruments[0];
    state.hx.symbol = pick.symbol;
  }
  $('hx-symbol').value = '';
  syncHxPickers();
  fillHxRanges();
  if (state.sub.history === 'volume') await loadVolume(); else await loadHxChart();
}
// Market -> Group (Indices, then sectors) -> Instrument: each list stays short. Index membership is not stored, so a stock is grouped by sector.
const instLabel = (i) => { const t = i.symbol.replace(/^[A-Z_]+:/, '').replace(/\.NS$/, ''); return i.name && i.name !== t ? `${i.name} (${t})` : t; };
const groupChoice = {};                                   // picker -> {market, group} while the viewer has narrowed to one group; otherwise the group shows All
function syncPickers(ids, all, symbol) {
  const cur = all.find((i) => i.symbol === symbol) || all[0];
  const markets = [...new Set(all.map((i) => i.market))].sort((a, b) => (a === 'IN' ? -1 : b === 'IN' ? 1 : a.localeCompare(b)));
  fillSelect($(ids.market), markets.map((m) => [m, MARKET_NAME[m] || m]), cur.market);
  const inMarket = all.filter((i) => i.market === cur.market);
  const groups = [...new Set(inMarket.map((i) => i.group))].sort((a, b) => (a === 'Indices' ? -1 : b === 'Indices' ? 1 : a.localeCompare(b)));
  const ch = groupChoice[ids.group], narrowed = !!ch && ch.market === cur.market && groups.includes(ch.group);
  fillSelect($(ids.group), [['__all__', `All (${inMarket.length})`], ...groups.map((g) => [g, `${g} (${inMarket.filter((i) => i.group === g).length})`])], narrowed ? ch.group : '__all__');
  const members = (narrowed ? inMarket.filter((i) => i.group === ch.group) : inMarket)
    .sort((a, b) => ((a.group === 'Indices' ? 0 : 1) - (b.group === 'Indices' ? 0 : 1)) || instLabel(a).localeCompare(instLabel(b)));
  fillSelect($(ids.inst), members.map((i) => [i.symbol, instLabel(i)]), cur.symbol);
  return cur;
}
function bindPickers(ids, getAll, onPick) {
  const first = (pred) => (getAll() || []).find(pred);
  $(ids.market).onchange = (e) => { delete groupChoice[ids.group]; const f = first((i) => i.market === e.target.value && i.group === 'Indices') || first((i) => i.market === e.target.value); if (f) onPick(f.symbol); };
  $(ids.group).onchange = (e) => {
    const market = $(ids.market).value;
    if (e.target.value === '__all__') { delete groupChoice[ids.group]; onPick($(ids.inst).value); return; }          // back to everything in the market, same instrument
    groupChoice[ids.group] = { market, group: e.target.value };
    const f = first((i) => i.market === market && i.group === e.target.value); if (f) onPick(f.symbol);
  };
  $(ids.inst).onchange = (e) => onPick(e.target.value);
  $(ids.search).onchange = (e) => {
    const v = e.target.value.trim().toLowerCase();
    const hit = first((i) => i.symbol.toLowerCase() === v) || first((i) => (i.name || '').toLowerCase() === v) || first((i) => i.symbol.replace(/\.NS$/, '').toLowerCase() === v);
    if (!hit) { setStatus(`No instrument called "${e.target.value.trim()}"`, 'err'); return; }
    e.target.value = ''; delete groupChoice[ids.group]; onPick(hit.symbol);
  };
  $(ids.search).onfocus = (e) => e.target.select();
}
const searchOptions = (all) => all.map((i) => `<option value="${esc(i.symbol)}">${esc((i.name ? i.name + ' · ' : '') + (MARKET_NAME[i.market] || i.market))}</option>`).join('');
const HX_PICK = { market: 'hx-market', group: 'hx-group', inst: 'hx-inst', search: 'hx-symbol' };
const CD_PICK = { market: 'cd-market', group: 'cd-group', inst: 'cd-symbol', search: 'cd-search' };
function syncHxPickers() { syncPickers(HX_PICK, state.hx.instruments, state.hx.symbol); }
function pickHx(sym) { state.hx.symbol = sym; syncHxPickers(); loadHxChart().catch(fail); }
function fillHxRanges() {
  const rs = HX_RANGES[state.hx.tf];
  if (!rs.some((r) => r[1] === state.hx.span)) state.hx.span = HX_DEFAULT[state.hx.tf];
  fillSelect($('hx-range'), rs.map((r) => [r[1], r[0]]), state.hx.span);
  $('hx-tf').value = state.hx.tf;
}
function showHxMsg(t) { const el = $('hx-chart'); if (el.data) Plotly.purge(el); el.style.display = 'none'; $('hx-msg').hidden = false; $('hx-msg').textContent = t; $('hx-cards').innerHTML = ''; $('hx-legend').innerHTML = ''; }
let hxReq = 0;
async function loadHxChart() {
  const sym = state.hx.symbol, me = ++hxReq;
  if (!sym) return;
  setStatus(`Loading ${sym}…`, 'busy');
  let d;
  try { d = await api('/api/history/bars', { symbol: sym, tf: state.hx.tf, span: state.hx.span }); }
  catch (e) { if (me === hxReq) { showHxMsg(e.message); setStatus(e.message, 'err'); $('hx-title').textContent = sym; } return; }
  if (me !== hxReq) return;                                             // a newer request is on its way
  state.hx.data = d; renderHxChart();
  setStatus(`${sym} · ${fmtInt(d.bars)} bars · ${d.from.slice(0, 10)} to ${d.to.slice(0, 10)}`);
}
function renderHxChart() {
  const d = state.hx.data, T = theme(), el = $('hx-chart'), inst = (state.hx.instruments || []).find((i) => i.symbol === d.symbol) || {};
  el.style.display = ''; $('hx-msg').hidden = true;
  const candle = state.hx.type === 'candle', intraday = d.tf !== '1d';
  $('hx-title').textContent = inst.name ? `${inst.name} (${d.symbol.replace(/^[A-Z_]+:/, '')})` : d.symbol;
  $('hx-sub').textContent = [MARKET_NAME[d.market] || d.market, CURRENCY_NAME[d.currency] || d.currency, intraday ? `${HX_BAR[d.tf]} bars · ${d.tz}` : 'daily bars'].filter(Boolean).join(' · ');
  $('hx-chart-title').textContent = candle ? 'Candles' : 'Close';
  const n = d.close.length, first = d.close[0], last = d.close[n - 1], chg = (last / first - 1) * 100;
  const hi = Math.max(...d.high), lo = Math.min(...d.low), totVol = d.volume.reduce((a, b) => a + b, 0);
  const volKpi = !d.has_volume ? ['Volume', 'none', d.is_index ? 'an index has no traded volume' : 'no volume in the bars']
    : intraday ? ['Volume in range', shM(totVol), [shL(totVol), `${shBoth(totVol / n)} a bar`].filter(Boolean).join(' · ')] : ['Average volume', shM(totVol / n), [shL(totVol / n), 'per day'].filter(Boolean).join(' · ')];
  renderKpis('hx-cards', [
    ['Last price', `${fmt(last)} ${d.currency}`, intraday ? d.t[n - 1] : niceDate(d.t[n - 1])], ['Change over the range', signed(chg, (x) => fmt(x) + '%'), `from ${fmt(first)}`],
    ['High', `${fmt(hi)} ${d.currency}`, ''], ['Low', `${fmt(lo)} ${d.currency}`, ''], volKpi, ['Bars', fmtInt(d.bars), d.clipped ? 'range cut to fit a chart' : `since ${niceDate(d.from.slice(0, 10))}`],
  ]);
  const x = d.t, volTrace = d.has_volume ? [{ type: 'bar', x, y: d.volume, yaxis: 'y2', name: 'Volume', marker: { color: d.close.map((c, i) => (c >= d.open[i] ? T.up : T.down)), opacity: 0.55 },
                                              hovertemplate: 'Volume %{y:,.0f}<extra></extra>' }] : [];
  const price = candle
    ? { type: 'candlestick', x, open: d.open, high: d.high, low: d.low, close: d.close, name: d.symbol, increasing: { line: { color: T.up, width: 1 }, fillcolor: T.up }, decreasing: { line: { color: T.down, width: 1 }, fillcolor: T.down } }
    : { type: 'scatter', mode: 'lines', x, y: d.close, name: 'Close', line: { color: T.acc, width: 1.6 }, hovertemplate: '%{y:,.2f}<extra></extra>' };
  const breaks = [{ bounds: ['sat', 'mon'] }];                                                  // no flat stretches over weekends, holidays or the night
  if (d.missing_days.length) breaks.push({ values: d.missing_days });
  if (intraday && d.session) breaks.push({ pattern: 'hour', bounds: [d.session[1] / 60, d.session[0] / 60] });
  const hgt = phone() ? 420 : 540;
  el.style.height = hgt + 'px';
  Plotly.react(el, [price, ...volTrace], baseLayout({
    height: hgt, margin: { l: phone() ? 50 : 70, r: phone() ? 8 : 20, t: 8, b: 34 }, hovermode: 'x unified', bargap: 0.15,
    xaxis: { type: 'date', rangebreaks: breaks, rangeslider: { visible: false }, gridcolor: T.grid, linecolor: T.line, tickfont: { size: 10 }, showspikes: true, spikemode: 'across', spikethickness: 1, spikecolor: T.muted, spikedash: 'dot' },
    yaxis: { domain: d.has_volume ? [0.27, 1] : [0, 1], gridcolor: T.grid, zeroline: false, tickfont: { size: 10 }, automargin: true, tickformat: ',.2f', fixedrange: false },
    yaxis2: { domain: [0, 0.2], showgrid: false, tickfont: { size: 10 }, tickformat: '.2s', zeroline: false, automargin: true },
  }), config());
  $('hx-legend').innerHTML = candle ? `<span class="it"><i class="sw" style="background:${T.up}"></i>Up bar</span><span class="it"><i class="sw" style="background:${T.down}"></i>Down bar</span>` +
      (d.has_volume ? '<span class="it" style="color:var(--muted)">Volume below, coloured the same way</span>' : '')
    : `<span class="it"><i class="sw" style="background:${T.acc}"></i>Close</span>` + (d.has_volume ? '<span class="it" style="color:var(--muted)">Volume below: green up bar, red down bar</span>' : '');
  const notes = [];
  if (d.adjusted) notes.push('Daily prices are adjusted by Yahoo for splits and dividends, as of the day they were downloaded.');
  if (d.source === 'bars_1m') notes.push(d.market === 'IN' ? '1-minute bars come from Upstox.' : '1-minute bars come from Yahoo, which keeps about a month.');
  if (d.is_index) notes.push('An index has no traded volume; its daily candles are rolled up from the 1-minute bars (since 2022).');
  if (d.missing_days.length) notes.push(`Weekdays with no data (holidays, or days not collected) are skipped on the axis: ${d.missing_days.length}.`);
  if (d.clipped) notes.push('The range was cut to the most a chart can show for these bars; pick fewer days or wider bars.');
  $('hx-note').textContent = notes.join(' ');
}
async function loadVolume() {
  const v = state.hx.vol, me = ++hvReq;
  setStatus('Ranking by volume…', 'busy');
  let d;
  try { d = await api('/api/history/volume', { market: v.market, date: v.date, sort: v.sort, n: v.n }); }
  catch (e) { if (me === hvReq) { const el = $('hv-chart'); if (el.data) Plotly.purge(el); el.style.display = 'none'; $('hv-msg').hidden = false; $('hv-msg').textContent = e.message; $('hv-table').innerHTML = ''; setStatus(e.message, 'err'); } return; }
  if (me !== hvReq) return;
  v.date = d.date; $('hv-date').value = d.date; $('hv-date').max = d.latest;
  $('hx-title').textContent = 'Most traded'; $('hx-sub').textContent = 'Most shares traded on a day, and how unusual that volume is.';
  renderVolume(d);
  setStatus(`${d.rows.length} tickers on ${niceDate(d.date)}`);
}
let hvReq = 0;
function renderVolume(d) {
  const T = theme(), el = $('hv-chart'), sort = d.sort;
  el.style.display = ''; $('hv-msg').hidden = true;
  const metric = { volume: ['volume', 'Volume', fmtBig], rvol: ['rvol', 'Volume vs 20-day average', (x) => fmt(x, 1) + '×'], change: ['change_pct', 'Price change', (x) => fmt(x) + '%'], value: ['value', 'Traded value', fmtBig] }[sort];
  const rows = d.rows.filter((r) => r[metric[0]] != null);
  $('hv-title').textContent = `Most traded by ${metric[1].toLowerCase()}`;
  $('hv-hint').textContent = `${niceDate(d.date)}${d.market ? ' · ' + (MARKET_NAME[d.market] || d.market) : ' · all markets'}`;
  const hgt = Math.max(160, rows.length * 24 + 50);
  el.style.height = hgt + 'px';
  Plotly.react(el, [{ type: 'bar', orientation: 'h', y: rows.map((r) => r.symbol.replace(/\.NS$/, '')), x: rows.map((r) => r[metric[0]]), width: 0.65,
    marker: { color: sort === 'change' ? rows.map((r) => (r.change_pct >= 0 ? T.up : T.down)) : T.acc }, text: rows.map((r) => metric[2](r[metric[0]])), textposition: 'outside', cliponaxis: false, textfont: { size: 11, color: T.fg2 },
    customdata: rows.map((r) => [r.name || '', metric[2](r[metric[0]])]), hovertemplate: '<b>%{y}</b> %{customdata[0]}<br>%{customdata[1]}<extra></extra>' }],
    baseLayout({ height: hgt, margin: { l: phone() ? 70 : 96, r: 70, t: 6, b: 18 }, bargap: 0.3,
                 xaxis: { showgrid: false, showticklabels: false, fixedrange: true, range: [Math.min(0, ...rows.map((r) => r[metric[0]])) * 1.2, Math.max(...rows.map((r) => r[metric[0]])) * 1.2] },
                 yaxis: { autorange: 'reversed', showgrid: false, tickfont: { size: 11 }, fixedrange: true } }), Object.assign(config(), { displayModeBar: false }));
  $('hv-table').innerHTML = '<thead><tr><th>#</th><th class="l">Ticker</th><th class="l dt-wide">Name</th><th>Close</th><th>Change</th><th>Volume</th><th>vs 20-day avg</th><th class="dt-wide" title="Each market uses its own currency: shown when one market is selected">Traded value</th></tr></thead><tbody>' +
    d.rows.map((r, i) => `<tr data-s="${esc(r.symbol)}"><td>${i + 1}</td><td class="l">${esc(r.symbol)}</td><td class="l dt-wide">${esc(r.name || '')}</td><td>${fmt(r.close)}</td><td>${signed(r.change_pct, (x) => fmt(x) + '%')}</td>` +
      `<td>${fmtBig(r.volume)}</td><td>${r.rvol == null ? '–' : fmt(r.rvol, 1) + '×'}</td><td class="dt-wide">${d.market ? fmtBig(r.value) : '–'}</td></tr>`).join('') + '</tbody>';
  $('hv-table').querySelectorAll('tbody tr').forEach((tr) => tr.onclick = () => { state.hx.symbol = tr.dataset.s; state.hx.tf = '1d'; state.sub.history = 'chart'; fillHxRanges(); setTab('history'); });
  $('hv-note').textContent = d.note + (d.market ? '' : ' Across markets, traded value is not ranked because each market uses its own currency.');
}
bindPickers(HX_PICK, () => state.hx.instruments, pickHx);
$('hx-tf').onchange = (e) => { state.hx.tf = e.target.value; state.hx.span = HX_DEFAULT[state.hx.tf]; fillHxRanges(); loadHxChart().catch(fail); };
$('hx-range').onchange = (e) => { state.hx.span = +e.target.value; loadHxChart().catch(fail); };
document.querySelectorAll('#hx-type button').forEach((b) => b.onclick = () => {
  state.hx.type = b.dataset.t; document.querySelectorAll('#hx-type button').forEach((o) => o.setAttribute('aria-pressed', o === b)); if (state.hx.data) renderHxChart();
});
$('hv-market').onchange = (e) => { state.hx.vol.market = e.target.value; if (state.hx.vol.market === '' && state.hx.vol.sort === 'value') { state.hx.vol.sort = 'volume'; $('hv-sort').value = 'volume'; } loadVolume().catch(fail); };
$('hv-date').onchange = (e) => { state.hx.vol.date = e.target.value; loadVolume().catch(fail); };
$('hv-sort').onchange = (e) => { state.hx.vol.sort = e.target.value; if (state.hx.vol.sort === 'value' && !state.hx.vol.market) { const us = $('hv-market').querySelector('option[value="IN"]'); state.hx.vol.market = us ? 'IN' : ($('hv-market').options[1] || {}).value || ''; $('hv-market').value = state.hx.vol.market; } loadVolume().catch(fail); };
$('hv-n').onchange = (e) => { state.hx.vol.n = +e.target.value; loadVolume().catch(fail); };

/* ================================================================ Data: what the lake holds */
const DT_STATE = {                                           // state -> [name, colour code, swatch colour, glyph in the cell]
  ok: ['Data', 3, '#2997ff', ''], open: ['Open: segments not compacted', 4, '#ff9f0a', '…'], missing: ['Missing', 5, '#ff453a', '×'],
  closed: ['Closed day', 1, '#2c2c2e', ''], pending: ['Today, not yet', 2, '#55555b', ''], before: ['Before capture began', 0, '#18181b', ''], none: ['', 1, '#2c2c2e', ''],
};
const MARKET_NAME = { IN: 'India', US: 'United States', UK: 'United Kingdom', EU: 'Europe', JP: 'Japan', KR: 'South Korea', TW: 'Taiwan', SG: 'Singapore', CN: 'China', HK: 'Hong Kong' };
const STAGE_INFO = {
  universe: ['Global stock universe', 'S&P 500, FTSE 100, STOXX 600, Nikkei 225, KOSPI 200, Taiwan 50, STI, CSI 300, Hang Seng'],
  daily: ['Daily candles', 'Yahoo, all markets, up to 20 years, loaded into the lake'],
  '1m': ['Yahoo 1-minute bars', 'the last 29 days, every market but India: all Yahoo serves'],
  fx: ['FX rates', 'daily, against the dollar'],
  fundamentals: ['Fundamentals', 'Yahoo annual statements, then the pillar inputs and the completeness check'],
  'trial-spot': ['Upstox trial: candles', 'three stocks and the indices, proves the endpoint before the long run'],
  'trial-expired': ['Upstox trial: expired contracts', 'one NIFTY expiry; needs the token and Upstox Plus'],
  spot: ['Upstox 1-minute candles since 2022', '500 stocks and the index keys'],
  expired: ['Upstox expired options and futures', 'NIFTY and BANKNIFTY, five strikes either side of the money'],
};
const BF_NAME = { spot: 'Stocks and indices', expired: 'Expired options and futures', 'expired-list': 'Expired option lists', 'expired-list-fut': 'Expired future lists' };
const fmtBytes = (n) => (n == null ? '–' : n >= 1e9 ? (n / 1e9).toFixed(n >= 1e10 ? 1 : 2) + ' GB' : n >= 1e6 ? (n / 1e6).toFixed(1) + ' MB' : n >= 1e3 ? Math.round(n / 1e3) + ' KB' : n + ' B');
const dtDays = (a, b) => Math.round((new Date(b) - new Date(a)) / 864e5) + 1;
const years = (a, b) => ((new Date(b) - new Date(a)) / (365.25 * 864e5));

async function loadData() {
  setStatus('Reading what the lake holds…', 'busy');
  state.dt = await api('/api/coverage', {});
  state.sh = null;                                                         // the signal history is read again with the rest
  renderData();
  setStatus(`${state.dt.live_sessions} live sessions · ${state.dt.gaps_recent} gap${state.dt.gaps_recent === 1 ? '' : 's'} in the last ${state.dt.recent_days} days`);
  if (!state.dtMarkets) api('/api/coverage/markets', {}).then((m) => { state.dtMarkets = m; renderData(); }).catch(fail);
}
function renderData() {
  const j = state.dt;
  if (!j) return;
  $('dt-sub').textContent = j.demo ? 'Synthetic demo lake.' : `Read at ${j.generated.replace('T', ' ').replace('Z', ' UTC')}`;
  renderDataKpis();
  const sub = state.sub.data;
  if (sub === 'coverage') { renderStrip(); renderRange(); renderDatasetTable(); renderMarketsTable(); }
  else if (sub === 'signals') { if (state.sh) renderSignalHistory(); else loadSignalHistory().catch(fail); }
  else if (sub === 'run') renderRun();
  else renderStorage();
}
function renderDataKpis() {
  const j = state.dt, ds = Object.fromEntries(j.datasets.map((d) => [d.id, d]));
  const m = state.dtMarkets && !state.dtMarkets.error ? state.dtMarkets : null;
  const one = ds.bars_1m, daily = ds.ohlc;
  const ticks = ds.ticks_eq.days ? ds.ticks_eq : ds.ticks_fo;
  const done = j.history_run.stages.filter((s) => s.status === 'ok').length;
  const snap = j.snapshot;
  const age = snap && snap.present && snap.created ? Math.max(0, (Date.now() - new Date(snap.created)) / 864e5) : null;
  renderKpis('dt-cards', [
    ['Live sessions', fmtInt(j.live_sessions), ticks.days ? `since ${niceDate(ticks.first)}` : 'none yet'],
    ['1-minute bars', one.days ? `${fmtInt(one.days)} days` : '–', m && m.bars_1m.length ? `${m.bars_1m.length} market${m.bars_1m.length === 1 ? '' : 's'} · from ${m.bars_1m.map((r) => r.first).sort()[0].slice(0, 4)}` : (one.days ? `${niceDate(one.first)} to ${niceDate(one.last)}` : 'not collected yet')],
    ['Daily candles', daily.days ? `${years(daily.first, daily.last).toFixed(1)} years` : '–', daily.days ? `${daily.first.slice(0, 4)} to ${daily.last.slice(0, 4)}` : 'none yet'],
    ['Gaps, last ' + j.recent_days + ' days', j.gaps_recent ? `<span class="neg">× ${j.gaps_recent}</span>` : '0', 'open days, no data'],
    ['Snapshot', snap && snap.present ? (age == null ? 'present' : age < 1 ? 'today' : `${age.toFixed(0)} d old`) : 'not set up', snap && snap.present && snap.newest_tick_day ? `ticks to ${niceDate(snap.newest_tick_day)}` : 'deploy/research/setup.sh'],
    ['Historical run', j.history_run.present ? `${done} of ${j.history_run.stages.length}` : 'not run', j.history_run.present ? 'stages done' : 'deploy/historical-run.sh'],
  ]);
}

function renderStrip() {
  const j = state.dt, T = theme();
  const rows = j.datasets.filter((d) => d.recent.length);
  const el = $('dt-strip');
  if (!rows.length) { if (el.data) Plotly.purge(el); el.innerHTML = '<p class="muted">No dated datasets yet.</p>'; $('dt-legend').innerHTML = ''; return; }
  if (el.querySelector('p')) el.innerHTML = '';
  const order = ['before', 'closed', 'pending', 'ok', 'open', 'missing'];
  const colors = order.map((k) => DT_STATE[k][2]);
  const scale = []; order.forEach((k, i) => { scale.push([i / 6, colors[i]], [(i + 1) / 6, colors[i]]); });
  const hgt = Math.max(150, rows.length * 34 + 64);
  el.style.height = hgt + 'px';
  const days = rows[0].recent.map((r) => r.d);
  const code = (s) => order.indexOf(s);
  Plotly.react(el, [{
    type: 'heatmap', x: days, y: rows.map((d) => d.short), z: rows.map((d) => d.recent.map((r) => code(r.s))), zmin: -0.5, zmax: 5.5, colorscale: scale, showscale: false,
    text: rows.map((d) => d.recent.map((r) => DT_STATE[r.s][3])), texttemplate: '%{text}', textfont: { size: 11, color: '#fff' },
    customdata: rows.map((d) => d.recent.map((r) => [d.label, niceDate(r.d), DT_STATE[r.s][0] || 'Not a daily series'])),
    hovertemplate: '<b>%{customdata[0]}</b><br>%{customdata[1]}<br>%{customdata[2]}<extra></extra>', xgap: 2, ygap: 2,
  }], baseLayout({ height: hgt, margin: { l: phone() ? 92 : 118, r: 8, t: 6, b: 34 }, xaxis: { type: 'date', tickformat: '%d %b', showgrid: false, linecolor: T.line, tickfont: { size: 10 }, fixedrange: true },
                   yaxis: { autorange: 'reversed', showgrid: false, tickfont: { size: 11 }, fixedrange: true } }), Object.assign(config(), { displayModeBar: false }));
  $('dt-legend').innerHTML = ['ok', 'missing', 'open', 'closed', 'pending', 'before'].map((k) =>
    `<span class="it"><i class="sw" style="background:${DT_STATE[k][2]}${k === 'before' ? ';border:1px solid #3a3a3f' : ''}">${DT_STATE[k][3]}</i>${esc(DT_STATE[k][0])}</span>`).join('');
}

function renderRange() {
  const el = $('dt-range'), msg = $('dt-range-msg'), which = state.dtRange;
  document.querySelectorAll('#dt-range-seg button').forEach((b) => b.setAttribute('aria-pressed', b.dataset.r === which));
  const m = state.dtMarkets;
  const hide = (t) => { if (el.data) Plotly.purge(el); el.style.display = 'none'; msg.hidden = false; msg.textContent = t; };
  if (!m) { hide('Reading the bars tables…'); return; }
  if (m.error) { hide('The bars tables could not be read: ' + m.error); return; }
  const rows = m[which];
  if (!rows.length) { hide(which === 'ohlc' ? 'No daily candles in the lake yet.' : 'No 1-minute bars in the lake yet.'); return; }
  el.style.display = ''; msg.hidden = true;
  const T = theme(), t0 = rows.map((r) => r.first).sort()[0], t1 = rows.map((r) => r.last).sort().slice(-1)[0];
  const span = new Date(t1) - new Date(t0) || 864e5;
  const hgt = Math.max(150, rows.length * 34 + 60);
  el.style.height = hgt + 'px';
  $('dt-range-hint').textContent = which === 'ohlc' ? 'first to last day per market' : 'first to last day per market; India from Upstox, the rest from Yahoo';
  const count = (r) => (which === 'ohlc' ? `${fmtInt(r.symbols)} symbol${r.symbols === 1 ? '' : 's'}` : `${fmtBig(r.bars)} bars`);
  const label = (r) => `${niceDate(r.first)} to ${niceDate(r.last)} · ${count(r)}`;
  const shortLabel = (r) => `${r.first.slice(0, 4)}–${r.last.slice(0, 4)} · ${count(r)}`;
  Plotly.react(el, [{
    type: 'bar', orientation: 'h', y: rows.map((r) => MARKET_NAME[r.market] || r.market), base: rows.map((r) => r.first),
    x: rows.map((r) => Math.max(new Date(r.last) - new Date(r.first), 864e5)), marker: { color: T.acc, line: { color: T.acc, width: 2 } },
    text: rows.map(phone() ? shortLabel : label), textposition: 'outside', cliponaxis: false, textfont: { size: 11, color: T.fg2 }, width: 0.55,
    customdata: rows.map(label), hovertemplate: '<b>%{y}</b><br>%{customdata}<extra></extra>',
  }], baseLayout({ height: hgt, margin: { l: phone() ? 92 : 118, r: 8, t: 6, b: 34 }, bargap: 0.35,
                   xaxis: Object.assign({ type: 'date', gridcolor: T.grid, linecolor: T.line, tickfont: { size: 10 }, fixedrange: true,
                                          range: [new Date(new Date(t0) - span * 0.02).toISOString().slice(0, 10), new Date(+new Date(t1) + span * (phone() ? 1.1 : 0.7)).toISOString().slice(0, 10)] }, yearTicks(t0, t1)),
                   yaxis: { autorange: 'reversed', showgrid: false, tickfont: { size: 11 }, fixedrange: true } }), Object.assign(config(), { displayModeBar: false }));
}
/* year ticks only up to the last day, so the axis never shows years that have not happened */
function yearTicks(t0, t1) {
  const a = new Date(t0).getFullYear(), b = new Date(t1).getFullYear(), n = b - a;
  if (n < 1) return { tickformat: '%d %b %Y', nticks: 4 };
  const step = n <= 6 ? 1 : n <= 14 ? 2 : 5, vals = [];
  for (let y = Math.ceil(a / step) * step; y <= b; y += step) vals.push(y + '-01-01');
  return { tickvals: vals, ticktext: vals.map((v) => v.slice(0, 4)) };
}
function renderDatasetTable() {
  const rows = state.dt.datasets;
  $('dt-table').innerHTML = '<thead><tr><th>Dataset</th><th class="l dt-wide">Kind</th><th class="l dt-wide">Source</th><th class="dt-wide">First</th><th>Last</th><th>Days</th><th>Gaps</th><th class="l dt-wide">What it holds</th></tr></thead><tbody>' +
    rows.map((d) => `<tr><td>${esc(d.label)}</td><td class="l dt-wide"><span class="badge">${d.kind === 'live' ? 'recorded live' : 'backfillable'}</span></td><td class="l dt-wide">${esc(d.source)}</td>` +
      `<td class="dt-wide">${d.first ? niceDate(d.first) : '–'}</td><td>${d.last ? niceDate(d.last) : 'none yet'}</td><td>${d.daily ? fmtInt(d.days) : (d.days ? fmtInt(d.days) + ' fetch days' : '–')}</td>` +
      `<td>${d.daily && d.missing ? `<span class="gaps">× ${fmtInt(d.missing)}</span>` : (d.daily && d.days ? '0' : '–')}</td><td class="note-cell dt-wide">${esc(d.note)}</td></tr>`).join('') + '</tbody>';
}
function renderMarketsTable() {
  const m = state.dtMarkets, panel = $('dt-markets-panel');
  if (!m || m.error || (!m.ohlc.length && !m.bars_1m.length)) { panel.hidden = true; return; }
  panel.hidden = false;
  const by = {};
  m.ohlc.forEach((r) => { by[r.market] = Object.assign(by[r.market] || {}, { dFirst: r.first, dLast: r.last, dSym: r.symbols }); });
  m.bars_1m.forEach((r) => { by[r.market] = Object.assign(by[r.market] || {}, { mFirst: r.first, mLast: r.last, mBars: r.bars, mSym: r.symbols_latest }); });
  $('dt-markets').innerHTML = '<thead><tr><th>Market</th><th>Daily from</th><th>Daily to</th><th>Symbols</th><th>1-minute from</th><th>1-minute to</th><th>Symbols on the last day</th><th>Bars</th></tr></thead><tbody>' +
    Object.keys(by).sort().map((k) => { const r = by[k]; return `<tr><td>${esc(MARKET_NAME[k] || k)}</td><td>${r.dFirst ? niceDate(r.dFirst) : '–'}</td><td>${r.dLast ? niceDate(r.dLast) : '–'}</td><td>${fmtInt(r.dSym)}</td>` +
      `<td>${r.mFirst ? niceDate(r.mFirst) : '–'}</td><td>${r.mLast ? niceDate(r.mLast) : '–'}</td><td>${fmtInt(r.mSym)}</td><td>${fmtBig(r.mBars)}</td></tr>`; }).join('') + '</tbody>';
}

// Signal history (SCRUM-251): the signal store per signal, Track 1 (minute candles, the backfill) and Track 2 (ticks); folder listings only
state.sh = null; state.shFilter = 'low';
async function loadSignalHistory() {
  setStatus('Reading the signal store…', 'busy');
  state.sh = await api('/api/coverage/signals', {});
  renderSignalHistory();
  setStatus(`signal store read: ${state.sh.counts.at_threshold} of ${state.sh.counts.rows_backfillable} backfillable rows at the threshold`);
}
const pct = (x) => (x == null ? '–' : Math.round(x * 100) + ' %');
function renderSignalHistory() {
  const j = state.sh, m = j.min_coverage, t1 = j.tracks['1'], t2 = j.tracks['2'], c = j.counts;
  const ban = $('sh-banner');
  ban.hidden = !(j.no_track1 || j.verdict.status !== 'OK');
  ban.className = 'alert' + (j.verdict.status === 'WARN' && !j.no_track1 ? ' warn' : '');
  ban.innerHTML = j.no_track1 ? `<b>No Track 1 history</b>No backfillable signal has a single day between ${niceDate(t1.from)} and ${niceDate(t1.to)} in ${esc(j.store)}${j.exists ? '' : ' (the folder does not exist)'}. Research and the agent have nothing to test on until the backfill runs (cron job signal-backfill; progress below).`
    : `<b>${j.verdict.status === 'FAIL' ? 'Track 1 history is thin' : 'Some signals are short of history'}</b>${esc(j.verdict.detail)}`;
  renderKpis('sh-cards', [
    ['At threshold', `${fmtInt(c.at_threshold)} / ${fmtInt(c.rows_backfillable)}`, `backfillable signal × underlying with ≥ ${pct(m)} of Track 1`],
    ['Signals', fmtInt(c.signals), `${fmtInt(c.backfillable)} can be built from candles`],
    ['Track 1', `${fmtInt(t1.open_days)} days`, `${niceDate(t1.from)} to ${niceDate(t1.to)}, minute candles`],
    ['Track 2', `${fmtInt(t2.open_days)} days`, t2.from ? `${niceDate(t2.from)} to ${niceDate(t2.to)}, ticks` : 'not started'],
  ]);
  const bf = j.backfill || [];
  $('sh-backfill').innerHTML = '<thead><tr><th>Underlying</th><th class="l">Layer</th><th class="l">IV gate</th><th>Months</th><th>Rows</th><th>Failed</th><th>Next</th></tr></thead><tbody>' +
    bf.map((r) => `<tr><td>${esc(r.underlying)}</td><td class="l">${esc(r.layer)}</td><td class="l">${esc(r.gate)}${r.gate === 'failed' && r.gate_reason ? ` <span class="muted">(${esc(r.gate_reason)})</span>` : ''}</td>` +
      `<td><span class="cov${r.done < r.total ? ' low' : ''}"><i style="width:${r.total ? Math.round(100 * r.done / r.total) : 0}%"></i></span>${fmtInt(r.done)} / ${fmtInt(r.total)}</td>` +
      `<td>${fmtBig(r.rows)}</td><td>${r.failed.length ? `<span class="gaps">× ${r.failed.length}</span>` : '0'}</td><td>${r.next ? esc(r.next) : 'complete'}</td></tr>`).join('') + '</tbody>';
  document.querySelectorAll('#sh-seg button').forEach((b) => b.setAttribute('aria-pressed', b.dataset.f === state.shFilter));
  const low = (r) => r.backfillable && (r.coverage_track1 || 0) < m;
  const rows = j.signals.filter((r) => state.shFilter === 'all' || low(r))
    .sort((a, b) => (b.backfillable - a.backfillable) || ((a.coverage_track1 || 0) - (b.coverage_track1 || 0)) || a.signal.localeCompare(b.signal) || a.underlying.localeCompare(b.underlying));
  $('sh-hint').textContent = `${rows.length} of ${j.signals.length} rows · threshold ${pct(m)} (JARVIS_TRACK1_MIN_COVERAGE)`;
  $('sh-table').innerHTML = '<thead><tr><th class="l">Signal</th><th>Underlying</th><th class="l dt-wide">Backfill</th><th>Track 1</th><th>Track 2</th><th class="dt-wide">First</th><th>Last</th><th>Gaps</th></tr></thead><tbody>' +
    (rows.length ? rows.map((r) => `<tr><td class="l">${esc(r.signal)} <span class="muted">${esc(r.version || '')}</span></td><td>${esc(r.underlying)}</td>` +
      `<td class="l dt-wide"><span class="badge" title="${esc(r.how)}">${r.backfill === 'no' ? 'live only' : r.backfill === 'partly' ? 'partly' : 'from candles'}</span></td>` +
      `<td>${r.backfillable ? `<span class="cov${low(r) ? ' low' : ''}"><i style="width:${Math.round(100 * (r.coverage_track1 || 0))}%"></i></span>` : ''}${fmtInt(r.days_track1)} <span class="muted">${pct(r.coverage_track1)}</span></td>` +
      `<td>${fmtInt(r.days_track2)}</td><td class="dt-wide">${r.first_day ? niceDate(r.first_day) : '–'}</td><td>${r.last_day ? niceDate(r.last_day) : 'none'}</td>` +
      `<td>${r.gap_days ? `<span class="gaps">× ${fmtInt(r.gap_days)}</span>` : (r.first_day ? '0' : '–')}</td></tr>`).join('')
      : `<tr><td colspan="8" class="muted">Every backfillable signal has at least ${pct(m)} of Track 1.</td></tr>`) + '</tbody>';
  const rep = j.report;
  $('sh-report-hint').textContent = rep ? `${rep.name} · ${niceDate(rep.day)}${rep.total_rows > rep.rows.length ? ` · first ${rep.rows.length} of ${rep.total_rows} rows` : ''}` : '';
  $('sh-report').innerHTML = !rep ? '<p class="muted" style="padding:12px 16px">No weekly report yet (<code>python -m signals coverage</code> writes one to the store\'s reports folder).</p>'
    : `<table><thead><tr>${rep.columns.map((k) => `<th>${esc(k)}</th>`).join('')}</tr></thead><tbody>${rep.rows.map((r) => `<tr>${rep.columns.map((k) => `<td>${esc(r[k] ?? '')}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
  $('sh-note').textContent = `Store ${j.store}. Track 1 is the minute-candle history the backfill builds, Track 2 the tick era. Open days are weekdays less the NSE holidays the calendar knows (older holidays count as open, so full coverage of old years reads about 94 %). A gap is a day inside a signal's own range where another signal has data and it has none. Read at ${j.today}; cached for a minute.`;
}
document.querySelectorAll('#sh-seg button').forEach((b) => b.onclick = () => { state.shFilter = b.dataset.f; if (state.sh) renderSignalHistory(); });

const STAGE_ICON = { ok: ['✓', 'done'], partial: ['◐', 'partial: run again'], failed: ['✕', 'failed'], pending: ['○', 'not run yet'] };
function renderRun() {
  const j = state.dt, h = j.history_run;
  $('dt-stages').innerHTML = (h.present ? '' : '<p class="muted">No historical run recorded yet. On the server: <code>bash deploy/historical-run.sh</code> (a dry run), then <code>--apply</code>.</p>') +
    '<ol class="stages">' + h.stages.map((s) => { const [ic, txt] = STAGE_ICON[s.status] || STAGE_ICON.pending, [name, what] = STAGE_INFO[s.stage] || [s.stage, ''];
      return `<li><i class="ico ${s.status}" aria-hidden="true">${ic}</i><b>${esc(name)}</b><span class="st">${txt}${s.date ? ' · ' + niceDate(s.date) : ''}</span><small>${esc(what)}</small></li>`; }).join('') + '</ol>';
  const sn = j.snapshot;
  $('dt-snapshot').innerHTML = !sn.present ? '<p class="muted">Not set up. Research reads frozen snapshots of the lake through a read-only user: <code>deploy/research/setup.sh</code>.</p>'
    : sn.id ? `<dl class="sk"><dt>Latest</dt><dd>${esc(sn.id)}</dd><dt>Made</dt><dd>${esc(sn.created.replace('T', ' ').replace('Z', ' UTC'))}</dd><dt>Files</dt><dd>${fmtInt(sn.files)} · ${fmtBytes(sn.bytes)}</dd>` +
        `<dt>Newest tick day</dt><dd>${sn.newest_tick_day ? niceDate(sn.newest_tick_day) : '–'}</dd><dt>Snapshots kept</dt><dd>${fmtInt(sn.count)}</dd>` +
        `<dt>Skipped (open or in flight)</dt><dd>${fmtInt(sn.skipped)}</dd><dt>Warnings</dt><dd>${sn.warnings ? `<span class="gaps">× ${fmtInt(sn.warnings)}</span>` : '0'}</dd></dl>` +
        (sn.ok ? '' : `<p class="muted" style="margin-top:10px">${esc(sn.line)}</p>`)
      : `<p class="muted">${esc(sn.line || 'The snapshot cannot be read.')}</p>`;
  const bf = j.backfill;
  $('dt-bf-legend').innerHTML = [['ok', 'Stored', '#2997ff'], ['empty', 'Empty (no data that month)', '#5c5c61'], ['error', 'Error: retried next run', '#ff453a']]
    .map(([k, n, c]) => `<span class="it"><i class="sw" style="background:${c}">${k === 'error' ? '×' : ''}</i>${n}</span>`).join('');
  $('dt-backfill').innerHTML = !bf.present ? '<p class="muted">No Upstox backfill recorded yet: <code>python -m data_layer.upstox.backfill status</code> on the server.</p>' :
    bf.kinds.map((k) => { const tot = Math.max(k.ok + k.empty + k.error, 1);
      return `<div class="meter"><div class="meter-head"><b>${esc(BF_NAME[k.kind] || k.kind)}</b><span>${fmtInt(k.ok)} stored · ${fmtInt(k.empty)} empty · ${k.error ? `<span class="gaps">× ${fmtInt(k.error)} error${k.error === 1 ? '' : 's'}</span>` : '0 errors'} · ${fmtBig(k.rows)} bars</span></div>` +
        `<div class="meter-bar" aria-hidden="true"><i class="ok" style="width:${100 * k.ok / tot}%"></i><i class="empty" style="width:${100 * k.empty / tot}%"></i><i class="error" style="width:${100 * k.error / tot}%"></i></div></div>`; }).join('') +
    `<p class="note">Last activity ${bf.last ? esc(bf.last.replace('T', ' ').replace('Z', ' UTC')) : '–'}. The bar shows the split of the pieces fetched so far, not progress: the total is not known until the run ends.</p>` +
    (bf.errors.length ? '<ul class="errs">' + bf.errors.map((e) => `<li>× ${esc(e.task)} · ${esc(e.msg)}</li>`).join('') + '</ul>' : '');
}

function renderStorage() {
  const st = state.dt.storage, T = theme(), el = $('dt-storage');
  const years = st.runway_days ? st.runway_days / 250 : null;
  renderKpis('dt-storage-cards', [
    ['Lake', fmtBytes(st.total), `${st.rows.length} datasets`], ['Disk free', fmtBytes(st.free), ''],
    ['A tick day', fmtBytes(st.tick_day_avg), st.tick_days_counted ? `average of the last ${st.tick_days_counted} session${st.tick_days_counted === 1 ? '' : 's'}` : 'no ticks yet'],
    ['Room for ticks', years ? (years > 50 ? '50+ years' : `${years.toFixed(1)} years`) : '–', years ? 'at that rate, 250 sessions a year' : ''],
  ]);
  if (!st.rows.length) { if (el.data) Plotly.purge(el); el.style.height = 'auto'; el.innerHTML = '<p class="muted">The lake is empty.</p>'; return; }
  if (el.querySelector('p')) el.innerHTML = '';
  const rows = st.rows.filter((r) => r.bytes > 0);
  const hgt = Math.max(150, rows.length * 30 + 50);
  el.style.height = hgt + 'px';
  Plotly.react(el, [{ type: 'bar', orientation: 'h', y: rows.map((r) => r.name), x: rows.map((r) => r.bytes), marker: { color: T.acc }, width: 0.6,
    text: rows.map((r) => fmtBytes(r.bytes)), textposition: 'outside', cliponaxis: false, textfont: { size: 11, color: T.fg2 },
    customdata: rows.map((r) => fmtBytes(r.bytes)), hovertemplate: '<b>%{y}</b><br>%{customdata}<extra></extra>' }],
    baseLayout({ height: hgt, margin: { l: phone() ? 120 : 160, r: 60, t: 6, b: 24 }, bargap: 0.3, xaxis: { showgrid: false, showticklabels: false, fixedrange: true, range: [0, Math.max(...rows.map((r) => r.bytes)) * 1.18] },
                 yaxis: { autorange: 'reversed', showgrid: false, tickfont: { size: 11 }, fixedrange: true } }), Object.assign(config(), { displayModeBar: false }));
  $('dt-storage-note').textContent = 'Room for ticks counts only the daily raw-tick growth. The history backfill and Yahoo bars add a fixed several GB on top.';
}
document.querySelectorAll('#dt-range-seg button').forEach((b) => b.onclick = () => { state.dtRange = b.dataset.r; renderRange(); });

$('symbol').onchange = (e) => { state.symbol = e.target.value; refreshEquity(); };
const setWidth = (v) => { state.width = +v; $('width').value = v; $('fo-width').value = v; $('fo-greeks-width').value = v; state.greeksData = null; };
const setWin = (v) => { state.volwin = +v; $('volwin').value = v; $('fo-volwin').value = v; };
$('width').onchange = (e) => { setWidth(e.target.value); refreshEquity(); };
$('volwin').onchange = (e) => { setWin(e.target.value); refreshEquity(); };
$('fo-width').onchange = (e) => { setWidth(e.target.value); loadFoContract(state.foContract); };
$('fo-volwin').onchange = (e) => { setWin(e.target.value); loadFoContract(state.foContract); };
bindPickers(CD_PICK, () => state.cList, pickCd);
$('cd-minutes').onchange = (e) => { state.cMinutes = +e.target.value; refreshCandles(); };
$('cd-bins').onchange = (e) => { state.cBins = +e.target.value; refreshCandles(); };
$('cd-source').onchange = (e) => { state.cSource = e.target.value; refreshCandles(); };
$('heat-n').onchange = (e) => { state.heatN = +e.target.value; renderHeat(); };
$('heat-metric').onchange = (e) => { state.heatMetric = e.target.value; renderHeat(); };
$('underlying').onchange = (e) => { state.underlying = e.target.value; state.expiry = null; state.foContract = null; refreshFo(); };
$('expiry').onchange = (e) => { state.expiry = e.target.value; refreshFo(); };
$('chain-range').onchange = (e) => { state.range = +e.target.value; writeHash(); if (state.foData) renderChain(state.foData); };
$('oi-focus').onchange = (e) => { state.focus = e.target.value; writeHash(); if (state.foData) renderOi(state.foData); };
$('fo-contract').onchange = (e) => { state.foContract = e.target.value; state.greeksData = null; loadFoContract(state.foContract); };
$('fo-greeks-width').onchange = (e) => { setWidth(e.target.value); loadGreeks(); };
$('fo-greeks-contract').onchange = (e) => {
  state.foContract = e.target.value; state.foContractData = null; state.greeksData = null;
  if ([...$('fo-contract').options].some((o) => o.value === state.foContract)) $('fo-contract').value = state.foContract;
  loadGreeks();
};
for (const t of Object.keys(SUBS)) $('tab-' + t).onclick = () => setTab(t);
let lastPhone = phone();
window.addEventListener('resize', () => {                // re-layout charts when crossing the phone breakpoint
  if (phone() === lastPhone) return;
  lastPhone = phone();
  if (state.tab === 'instrument' && state.data) renderSeries(state.data, EQ);
  if (state.tab === 'overview' && state.overview.length) renderOverview();
  if (state.tab === 'candles' && state.cData) renderCandles(state.cData);
  if (state.tab === 'data' && state.dt) renderData();
  if (state.tab === 'history' && state.hx.data) renderHxChart();
  if (state.tab === 'fo' && state.foData) { renderFo(state.foData); if (state.foContractData) renderSeries(state.foContractData, FC); }
});
init();


/* ===================== Signals tab (SCRUM-199, SCRUM-206): families, a signal's day, by strike, chain and smile, history ===================== */
const escHtml = esc;
const IST_MS = 5.5 * 3600e3;
const ist = (iso) => (iso ? new Date(Date.parse(iso + (/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? '' : 'Z')) + IST_MS).toISOString().slice(0, 19) : null);   // naive UTC iso -> IST wall clock, for the time axes
const SG_COLORS = () => { const t = theme(); return [t.acc, t.orange, t.teal, t.purple, t.yellow, t.up, t.down, t.fg2]; };
function spark(series) {
  const pts = (series || []).filter((p) => p[1] != null);
  if (pts.length < 2) return '';
  const ys = pts.map((p) => p[1]), lo = Math.min(...ys), hi = Math.max(...ys), w = 120, h = 24;
  const xy = pts.map((p, i) => `${(i / (pts.length - 1) * w).toFixed(1)},${(h - 2 - (hi > lo ? (p[1] - lo) / (hi - lo) : 0.5) * (h - 4)).toFixed(1)}`);
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" aria-hidden="true"><polyline points="${xy.join(' ')}"/></svg>`;
}
const zCell = (z) => (z == null ? '<span class="muted">–</span>' : `<span class="${Math.abs(z) >= 2 ? (z > 0 ? 'pos' : 'neg') : ''}">${fmt(z, 1)}</span>`);
const timeIst = (iso) => (iso ? new Date(iso + (iso.endsWith('Z') ? '' : 'Z')).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '–');
const sgKey = (s) => `${s.signal}|${s.bucket}`;
const sgFind = (key) => ((state.sg.data && state.sg.data.signals) || []).find((s) => sgKey(s) === key);
const sgReq = {};                                                                     // the newest request per view: a slow answer for an older choice is dropped
const sgNext = (name) => (sgReq[name] = (sgReq[name] || 0) + 1);
const sgParams = (extra = {}) => Object.fromEntries(Object.entries(Object.assign({ underlying: state.sg.underlying, date: state.day || '' }, extra)).filter(([, v]) => v !== '' && v != null));
const sgToday = () => new Date().toISOString().slice(0, 10);

async function loadSignals() {
  state.sg.underlying = $('sg-underlying').value || state.sg.underlying;
  const id = sgNext('live');
  const j = await api('/api/signals/live', sgParams());
  if (id !== sgReq.live) return;
  state.sg.data = j;
  state.sg.days = j.days || [];
  if (!j.signals.length && j.days.length && !j.days.includes(state.day) && !state.sg.moved) {    // the viewer opens on the newest day with prices: move to the newest day with signals, once
    state.sg.moved = true; state.day = j.days[0]; $('date').value = state.day;
    const note = $('date-note'); note.textContent = `No signals on that day · showing ${niceDate(state.day)}`; note.hidden = false;
    clearTimeout(note._t); note._t = setTimeout(() => { note.hidden = true; }, 8000);
    return loadSignals();
  }
  renderSignals();
  if (j.load && !j.load.loaded) {                                                     // the first read of a day takes a while: say so and look again
    setStatus(`Reading ${state.day}'s signals: ${fmtInt(j.load.files_done)} of ${fmtInt(j.load.files_total)} files`, 'busy');
    clearTimeout(state.sg.retry); state.sg.retry = setTimeout(() => { if (state.tab === 'signals') loadSignals().catch(fail); }, 3000);
    return;
  }
  refreshSgSub();
}
function refreshSgSub() {
  const sub = state.sub.signals;
  if (sub === 'chart') loadSgChart().catch(fail);
  else if (sub === 'strike') loadSgStrike().catch(fail);
  else if (sub === 'chain') loadSgChain().catch(fail);
  else if (sub === 'history') loadSgHistory().catch(fail);
}
function renderSignals() {
  const j = state.sg.data;
  if (!j) return;
  renderKpis('sg-cards', [
    ['Status', j.newest ? (j.stale ? 'Stale' : 'Live') : 'No data', j.newest ? `newest ${timeIst(j.newest)} IST` : (j.days.length ? `no rows on ${j.date}` : 'the engines have not written rows yet')],
    ['Cadence', j.cadence.length ? j.cadence.join(' · ') : '–', 'bucket widths'],
    ['Live signals', fmtInt(new Set(j.signals.map((s) => s.signal)).size), j.date],
    ['Daily signals', fmtInt(j.daily.length), 'from the last close'],
  ]);
  // overview: one panel per family
  const fams = [];
  j.signals.forEach((s) => { let f = fams.find((x) => x.key === s.family); if (!f) { f = { key: s.family, label: s.family_label, rows: [] }; fams.push(f); } f.rows.push(s); });
  $('sg-families').innerHTML = fams.map((f) => `<div class="panel"><header><h3>${escHtml(f.label)}<span class="hint">${f.rows.length} series</span></h3></header>
    <div class="table-wrap"><table class="sg-table sg-fixed"><colgroup><col style="width:25%"><col style="width:8%"><col style="width:15%"><col style="width:14%"><col style="width:12%"><col style="width:7%"><col style="width:19%"></colgroup><thead><tr><th>Signal</th><th>Bucket</th><th>As of (IST)</th><th>Column</th><th class="num">Value</th><th class="num">z</th><th>Today</th></tr></thead><tbody>${f.rows.map((s) => {
    const now = s.now && s.headline != null && s.now.values[s.headline] != null ? s.now : null;
    const v = now ? now.values[s.headline] : (s.headline != null ? s.values[s.headline] : null);
    const asOf = now ? `${timeIst(now.known_at)}${now.provisional ? ' <span class="muted">forming</span>' : ''}` : timeIst(s.known_at);
    const tag = s.kind === 'contract' ? ` <span class="sg-tag" title="one row per contract; the table shows ${s.front_future ? "the front future's" : 'the median across contracts'}">${fmtInt(s.contracts)} contracts</span>`
      : s.kind === 'events' ? ` <span class="sg-tag">${fmtInt(s.events)} events</span>` : '';
    const lbl = s.kind === 'events' ? `${s.headline || ''}` : (s.headline || '');
    return `<tr class="clk" data-key="${escHtml(sgKey(s))}" tabindex="0" title="${escHtml(s.doc)}"><td>${escHtml(s.signal)}${tag}</td><td>${escHtml(s.bucket)}</td><td>${asOf}</td><td>${escHtml(lbl)}</td>
      <td class="num">${fmt(v, 4)}</td><td class="num">${zCell(s.headline != null ? s.z[s.headline] : null)}</td><td>${spark(s.series)}</td></tr>`; }).join('')}</tbody></table></div></div>`).join('')
    || '<div class="panel"><div class="body muted">No live rows for this day yet.</div></div>';
  $('sg-families').querySelectorAll('tr.clk').forEach((tr) => {
    const go = () => { state.sg.pick = tr.dataset.key; showSub('signals', 'chart'); refreshSgSub(); };
    tr.onclick = go; tr.onkeydown = (e) => { if (e.key === 'Enter') go(); };
  });
  $('sg-note').textContent = j.load && j.load.error ? `Showing part of the day: ${j.load.error}` : j.store && !j.store.exists ? `The signal store ${j.store.path} does not exist on this machine: set JARVIS_SIGNAL_STORE for the viewer (its service reads .env, not the crontab) and restart it.`
    : (j.stale && j.newest ? 'Stale: the newest bucket is older than two buckets. Check the F&O feed and the engines (python -m signals watch).'
      : (!j.signals.length && j.store ? `No live rows for ${j.date} in ${j.store.path}${j.store.from_env ? '' : ' (JARVIS_SIGNAL_STORE is not set for the viewer)'}.` : ''));
  $('sg-daily').innerHTML = `<thead><tr><th>Signal</th><th>Family</th><th>Session</th><th>Values</th></tr></thead><tbody>${j.daily.map((d) =>
    `<tr title="${escHtml(d.doc || '')}"><td>${escHtml(d.signal)}</td><td>${escHtml(d.family_label || '')}</td><td>${escHtml(d.date)}</td><td class="wrap">${Object.entries(d.values).slice(0, 6).map(([k, x]) => `${escHtml(k)} ${fmt(x, 4)}`).join(' · ')}</td></tr>`).join('') ||
    '<tr><td colspan="4" class="muted">The nightly job has not written any daily signals yet.</td></tr>'}</tbody>`;
  fillSgPickers();
  setStatus(j.newest ? `${state.sg.underlying}: ${j.signals.length} live series · newest ${timeIst(j.newest)} IST` : `${state.sg.underlying}: no live rows on ${j.date}`);
}
function sgOptions(filter, selected) {                                                // <option>s of the live signals, grouped by family
  const j = state.sg.data;
  const groups = [];
  ((j && j.signals) || []).filter(filter).forEach((s) => {
    let g = groups.find((x) => x.group === s.family_label);
    if (!g) { g = { group: s.family_label, items: [] }; groups.push(g); }
    g.items.push([sgKey(s), `${s.signal} · ${s.bucket}`]);
  });
  return groups;
}
function fillSgPickers() {
  const j = state.sg.data;
  if (!j) return;
  const all = sgOptions(() => true), con = sgOptions((s) => s.kind === 'contract');
  if (all.length && !sgFind(state.sg.pick)) state.sg.pick = all[0].items[0][0];
  if (con.length && !((j.signals.find((s) => sgKey(s) === state.sg.cpick) || {}).kind === 'contract')) state.sg.cpick = con[0].items[0][0];
  fillSelect($('sg-pick'), all, state.sg.pick);
  fillSelect($('sg-cpick'), con, state.sg.cpick);
  const hist = [...all.map((g) => ({ group: g.group, items: g.items })), { group: 'Daily signals', items: j.daily.map((d) => [d.signal + '|1d', d.signal]) }];
  if (!state.sg.hpick) state.sg.hpick = (all[0] && all[0].items[0][0]) || '';
  fillSelect($('sg-hpick'), hist, state.sg.hpick);
}

/* ---- one signal's day */
const stdz = (v) => { const x = v.filter((a) => a != null); const m = x.reduce((a, b) => a + b, 0) / (x.length || 1); const sd = Math.sqrt(x.reduce((a, b) => a + (b - m) ** 2, 0) / (x.length || 1)) || 1; return v.map((a) => (a == null ? null : (a - m) / sd)); };
async function loadSgChart() {
  const key = state.sg.pick;
  const s = sgFind(key);
  if (!s) { $('sg-chart-msg').hidden = false; $('sg-chart-msg').textContent = 'No signal chosen yet.'; return; }
  const id = sgNext('chart');
  const d = await api('/api/signals/series', sgParams({ signal: s.signal, bucket: s.bucket }));
  if (id !== sgReq.chart) return;
  state.sg.series = d;
  renderSgChart();
}
function renderSgChart() {
  const d = state.sg.series;
  if (!d) return;
  const s = sgFind(`${d.signal}|${d.bucket}`) || {};
  $('sg-chart-title').textContent = `${d.signal} · ${d.bucket}`;
  $('sg-chart-hint').textContent = `${d.family_label || ''}${d.kind === 'contract' ? (s.front_future ? " · the front future's series" : ' · median across contracts') : ''} · times in IST`;
  $('sg-chart-doc').textContent = d.doc || '';
  const msg = $('sg-chart-msg'), ev = $('sg-events');
  msg.hidden = true; $('sg-events-panel').hidden = true;
  if (d.kind === 'events') {
    $('chart-sg').closest('.panel').hidden = true; $('sg-z-panel').hidden = true; $('sg-events-panel').hidden = false;
    ev.innerHTML = `<thead><tr><th>Time (IST)</th><th>Symbol</th><th class="num">Lots</th><th class="num">Price</th><th class="num">Side</th><th class="num">OI change</th></tr></thead><tbody>${(d.events || []).slice().reverse().map((e) =>
      `<tr><td>${timeIst(e.known_at)}</td><td>${escHtml(e.symbol || '')}</td><td class="num">${fmt(e.lots, 0)}</td><td class="num">${fmt(e.ltp)}</td><td class="num ${e.sign > 0 ? 'pos' : 'neg'}">${e.sign > 0 ? 'buy' : 'sell'}</td><td class="num">${fmt(e.oi_jump, 0)}</td></tr>`).join('')
      || '<tr><td colspan="6" class="muted">No block prints yet.</td></tr>'}</tbody>`;
    return;
  }
  $('chart-sg').closest('.panel').hidden = false; $('sg-z-panel').hidden = false;
  const cols = Object.keys(d.series);
  if (!d.t.length || !cols.length) { msg.hidden = false; msg.textContent = 'No rows for this signal on this day yet.'; Plotly.purge('chart-sg'); Plotly.purge('chart-sg-z'); $('sg-z-panel').hidden = true; $('sg-legend').innerHTML = ''; return; }
  const colors = SG_COLORS(), T = theme(), x = d.t.map(ist), norm = state.sg.scale === 'z';
  const traces = [], items = [];
  cols.forEach((c, i) => {
    const y = norm ? stdz(d.series[c]) : d.series[c];
    traces.push({ type: 'scatter', mode: 'lines', x, y, name: c, line: { color: colors[i % colors.length], width: 1.6 }, connectgaps: false, hovertemplate: `${c} %{y:.4f}<extra></extra>` });
    items.push({ name: c, color: colors[i % colors.length], traces: [traces.length - 1 - 0], off: i > 0 });
  });
  if (state.sg.prev && d.prev && d.prev.series[cols[0]]) {                            // the previous session on the same clock, for the headline
    const c = cols[0], y = norm ? stdz(d.prev.series[c]) : d.prev.series[c];
    traces.push({ type: 'scatter', mode: 'lines', x: d.prev.t.map(ist), y, name: `${c} on ${d.prev.date}`, line: { color: colors[0], width: 1.2, dash: 'dot' }, opacity: 0.55, hovertemplate: `${d.prev.date} %{y:.4f}<extra></extra>` });
    items.push({ name: `${d.prev.date}`, color: colors[0], kind: 'dash', traces: [traces.length - 1] });
  }
  plot('chart-sg', traces, baseLayout({ margin: { l: phone() ? 46 : 70, r: 14, t: 8, b: 30 }, xaxis: timeAxis(), yaxis: valAxis(), hovermode: 'x unified' }), items);
  // the time-of-day z of the headline, with the +-2 band
  const head = d.headline && d.z[d.headline] ? d.headline : Object.keys(d.z)[0];
  const zt = [], zi = [];
  if (head) {
    zt.push({ type: 'scatter', mode: 'lines', x, y: d.z[head], name: `${head} z`, line: { color: colors[0], width: 1.4 }, hovertemplate: 'z %{y:.2f}<extra></extra>' });
    zt.push({ type: 'scatter', mode: 'lines', x: [x[0], x[x.length - 1]], y: [2, 2], line: { color: T.up, width: 1, dash: 'dot' }, hoverinfo: 'skip', showlegend: false });
    zt.push({ type: 'scatter', mode: 'lines', x: [x[0], x[x.length - 1]], y: [-2, -2], line: { color: T.down, width: 1, dash: 'dot' }, hoverinfo: 'skip', showlegend: false });
    zi.push({ name: `${head}: against the same time of day in the last 20 sessions`, color: colors[0], traces: [0] });
    plot('chart-sg-z', zt, baseLayout({ margin: { l: phone() ? 46 : 70, r: 14, t: 8, b: 30 }, xaxis: timeAxis(), yaxis: valAxis({ zeroline: true }) }), zi);
    $('sg-z-panel').hidden = false;
  } else {
    Plotly.purge('chart-sg-z'); legend('chart-sg-z', []); $('sg-z-panel').hidden = true;
  }
  syncGroup('sg', ['chart-sg', 'chart-sg-z']);
  const last = d.series[cols[0]][d.series[cols[0]].length - 1];
  $('sg-chart-kpi').textContent = `${cols[0]} ${fmt(last, 4)}${head && d.z[head] ? ` · z ${fmt(d.z[head][d.z[head].length - 1], 1)}` : ''} · ${fmtInt(d.n)} rows today`;
  requestAnimationFrame(resizeVisible);
}

/* ---- per-contract signals by strike */
async function loadSgStrike() {
  const s = sgFind(state.sg.cpick);
  if (!s) { $('sg-strike-msg').hidden = false; $('sg-strike-msg').textContent = 'No per-contract signal has rows on this day yet.'; return; }
  const id = sgNext('strike');
  const d = await api('/api/signals/contracts', sgParams({ signal: s.signal, bucket: s.bucket, expiry: state.sg.cexp || '', column: state.sg.ccol || '' }));
  if (id !== sgReq.strike) return;
  state.sg.contracts = d;
  state.sg.cexp = d.expiry; state.sg.ccol = d.column;
  renderSgStrike();
}
function renderSgStrike() {
  const d = state.sg.contracts;
  if (!d) return;
  fillSelect($('sg-cexp'), d.expiries.map((e) => [e, e]), d.expiry);
  fillSelect($('sg-ccol'), d.columns.map((c) => [c, c]), d.column);
  $('sg-strike-doc').textContent = d.doc || '';
  const msg = $('sg-strike-msg');
  msg.hidden = true;
  const T = theme(), snap = d.snapshot;
  const heatOnly = !snap || !snap.rows.length;
  if (heatOnly) { msg.hidden = false; msg.textContent = 'No contract rows for this expiry yet.'; Plotly.purge('chart-sg-strike'); $('sg-strike-table').innerHTML = ''; }
  const side = (r) => String(r.cp || '')[0];
  const mk = (sd, name, color) => { const r = snap.rows.filter((q) => side(q) === sd && q.values[d.column] != null); return { type: 'scatter', mode: 'lines+markers', x: r.map((q) => q.strike), y: r.map((q) => q.values[d.column]), name, line: { color, width: 1.6 }, marker: { size: 5 }, hovertemplate: `${name} %{x}: %{y:.4f}<extra></extra>` }; };
  if (!heatOnly) {
  const traces = [mk('C', 'Calls', T.up), mk('P', 'Puts', T.down)];
  $('sg-strike-hint').textContent = `${d.column} by strike, newest row of each contract (latest ${timeIst(snap.known_at)} IST) · expiry ${d.expiry}`;
  plot('chart-sg-strike', traces, baseLayout({ margin: { l: phone() ? 46 : 70, r: 14, t: 8, b: 36 }, xaxis: Object.assign(valAxis(), { title: { text: 'strike', font: { size: 11 } } }), yaxis: valAxis(), hovermode: 'x unified' }),
    [{ name: 'Calls', color: T.up, traces: [0] }, { name: 'Puts', color: T.down, traces: [1] }]);
  const cols = d.columns.slice(0, 5);
  $('sg-strike-table').innerHTML = `<thead><tr><th class="num">Strike</th><th>C/P</th>${cols.map((c) => `<th class="num">${escHtml(c)}</th>`).join('')}<th class="num">z</th></tr></thead><tbody>${snap.rows.map((r) =>
    `<tr><td class="num">${fmt(r.strike, 0)}</td><td>${escHtml(String(r.cp || ''))}</td>${cols.map((c) => `<td class="num">${fmt(r.values[c], 4)}</td>`).join('')}<td class="num">${zCell(r.z[d.column])}</td></tr>`).join('')}</tbody>`;
  }
  // strike x time, one panel for calls and one for puts
  const h = d.heat;
  const heat = (id, key, title) => {
    if (!h || !h[key].length) { Plotly.purge(id); return; }
    const z = h[key].flat().filter((v) => v != null), signed = z.length && Math.min(...z) < 0 && Math.max(...z) > 0;
    const m = signed ? Math.max(Math.abs(Math.min(...z)), Math.abs(Math.max(...z))) : null;
    Plotly.react(id, [{ type: 'heatmap', x: h.times.map(ist), y: h.strikes, z: h[key], colorscale: signed ? 'RdBu' : 'Viridis', reversescale: signed, zmid: signed ? 0 : undefined, zmin: signed ? -m : undefined, zmax: signed ? m : undefined,
      colorbar: { thickness: 8, len: 0.9, tickfont: { size: 10 } }, hovertemplate: `${title} %{y} %{x|%H:%M}: %{z:.4f}<extra></extra>` }],
      baseLayout({ margin: { l: phone() ? 46 : 60, r: 6, t: 8, b: 30 }, xaxis: timeAxis(), yaxis: valAxis({ title: { text: title, font: { size: 11 } } }) }), config());
  };
  heat('chart-sg-heat-c', 'call', 'Calls: strike');
  heat('chart-sg-heat-p', 'put', 'Puts: strike');
  requestAnimationFrame(resizeVisible);
}

/* ---- chain: the chain signals over the day, the IV smile */
async function loadSgChain() {
  const id = sgNext('chain');
  const [c, sm] = await Promise.all([api('/api/signals/chain', sgParams()), api('/api/signals/smile', sgParams({ expiry: state.sg.sexp || '' })).catch((e) => ({ error: e.message }))]);
  if (id !== sgReq.chain) return;
  state.sg.chain = c; state.sg.smile = sm;
  if (sm && sm.expiry) state.sg.sexp = sm.expiry;
  renderSgChain();
}
function renderSgChain() {
  const c = state.sg.chain, sm = state.sg.smile;
  if (!c) return;
  const colors = SG_COLORS();
  $('sg-chain-panels').innerHTML = c.panels.map((p, i) => `<div class="panel"><header><h3>${escHtml(p.title)}</h3></header><div class="body sg-grid">${p.charts.map((ch, j) =>
    `<div class="sg-mini" title="${escHtml(ch.doc)}"><div class="sg-mini-head"><b>${escHtml(ch.signal)}</b><span class="muted">${escHtml(ch.column)} · ${escHtml(ch.bucket)}</span><span class="sg-last">${fmt(ch.last, 4)} ${zCell(ch.z)}</span></div><div id="sgc-${i}-${j}" class="plot h-sm"></div></div>`).join('')}</div></div>`).join('')
    || '<div class="panel"><div class="body muted">No chain signals have rows on this day yet.</div></div>';
  c.panels.forEach((p, i) => p.charts.forEach((ch, j) => {
    Plotly.react(`sgc-${i}-${j}`, [{ type: 'scatter', mode: 'lines', x: ch.t.map(ist), y: ch.v, line: { color: colors[(i + j) % colors.length], width: 1.4 }, hovertemplate: `${ch.column} %{y:.4f}<extra></extra>` }],
      baseLayout({ margin: { l: 46, r: 6, t: 4, b: 22 }, xaxis: timeAxis(), yaxis: valAxis() }), Object.assign(config(), { displayModeBar: false }));
  }));
  const msg = $('sg-smile-msg'), T = theme();
  if (!sm || sm.error || !sm.latest) {
    msg.hidden = false; msg.textContent = sm && sm.error ? `Smile unavailable: ${sm.error}` : 'No option ticks with IV for this day in the lake yet.';
    ['chart-sg-smile', 'chart-sg-smile-heat', 'chart-sg-atm'].forEach((id) => Plotly.purge(id)); return;
  }
  msg.hidden = true;
  fillSelect($('sg-sexp'), sm.expiries.map((e) => [e, e]), sm.expiry);
  const L = sm.latest;
  $('sg-smile-hint').textContent = `vendor IV by strike at ${timeIst(L.at)} IST · expiry ${sm.expiry} · ATM ${fmt(L.atm_strike, 0)}`;
  plot('chart-sg-smile', [{ type: 'scatter', mode: 'lines+markers', x: L.strikes, y: L.call.map((v) => (v == null ? null : v * 100)), name: 'Calls', line: { color: T.up, width: 1.6 }, marker: { size: 4 }, hovertemplate: 'call %{x}: %{y:.2f}%<extra></extra>' },
    { type: 'scatter', mode: 'lines+markers', x: L.strikes, y: L.put.map((v) => (v == null ? null : v * 100)), name: 'Puts', line: { color: T.down, width: 1.6 }, marker: { size: 4 }, hovertemplate: 'put %{x}: %{y:.2f}%<extra></extra>' }],
    baseLayout({ margin: { l: phone() ? 46 : 60, r: 14, t: 8, b: 36 }, xaxis: Object.assign(valAxis(), { title: { text: 'strike', font: { size: 11 } } }), yaxis: valAxis({ ticksuffix: '%' }), hovermode: 'x unified' }),
    [{ name: 'Calls', color: T.up, traces: [0] }, { name: 'Puts', color: T.down, traces: [1] }]);
  const O = sm.over_time;
  Plotly.react('chart-sg-smile-heat', [{ type: 'heatmap', x: O.times.map(ist), y: O.strikes, z: O.iv.map((r) => r.map((v) => (v == null ? null : v * 100))), colorscale: 'Viridis',
    colorbar: { thickness: 8, len: 0.9, ticksuffix: '%', tickfont: { size: 10 } }, hovertemplate: 'strike %{y} %{x|%H:%M}: %{z:.2f}%<extra></extra>' }],
    baseLayout({ margin: { l: phone() ? 46 : 60, r: 6, t: 8, b: 30 }, xaxis: timeAxis(), yaxis: valAxis({ title: { text: 'strike', font: { size: 11 } } }) }), config());
  Plotly.react('chart-sg-atm', [{ type: 'scatter', mode: 'lines', x: sm.atm.map((a) => ist(a.t)), y: sm.atm.map((a) => (a.iv == null ? null : a.iv * 100)), line: { color: T.acc, width: 1.6 }, hovertemplate: 'ATM IV %{y:.2f}%<extra></extra>' }],
    baseLayout({ margin: { l: phone() ? 46 : 60, r: 14, t: 8, b: 30 }, xaxis: timeAxis(), yaxis: valAxis({ ticksuffix: '%' }) }), config());
  requestAnimationFrame(resizeVisible);
}

/* ---- a signal across days */
async function loadSgHistory() {
  const [sid, bucket] = (state.sg.hpick || '').split('|');
  if (!sid) return;
  const id = sgNext('hist');
  const d = await api('/api/signals/history', { underlying: state.sg.underlying, signal: sid, bucket: bucket === '1d' ? '1min' : bucket });
  if (id !== sgReq.hist) return;
  state.sg.hist = d;
  renderSgHistory();
}
function renderSgHistory() {
  const d = state.sg.hist;
  if (!d) return;
  const msg = $('sg-hist-msg'), tbl = $('sg-htable');
  $('sg-hist-doc').textContent = d.doc || '';
  if (!d.available) {
    msg.hidden = false; msg.textContent = 'The nightly job has not written history for this signal yet (python -m signals nightly, then the history steps in the runbook).';
    tbl.innerHTML = ''; Plotly.purge('chart-sg-hist'); $('chart-sg-hist').closest('.panel').hidden = true; return;
  }
  msg.hidden = true;
  if (d.kind === 'daily') {
    $('chart-sg-hist').closest('.panel').hidden = true;
    const keys = [...new Set(d.days.flatMap((r) => Object.keys(r.values)))].slice(0, 8);
    tbl.innerHTML = `<thead><tr><th>Session</th>${keys.map((k) => `<th class="num">${escHtml(k)}</th>`).join('')}</tr></thead><tbody>${d.days.slice().reverse().map((r) =>
      `<tr><td>${escHtml(r.date)}</td>${keys.map((k) => `<td class="num">${fmt(r.values[k], 4)}</td>`).join('')}</tr>`).join('')}</tbody>`;
    return;
  }
  $('chart-sg-hist').closest('.panel').hidden = false;
  const colors = SG_COLORS(), T = theme();
  const traces = d.paths.map((p, i) => ({ type: 'scatter', mode: 'lines', x: p.minutes.map((m) => new Date(Date.UTC(2000, 0, 1) + (m * 60e3) + IST_MS).toISOString().slice(0, 19)), y: p.v, name: p.date,
    line: { color: colors[i % colors.length], width: i === d.paths.length - 1 ? 2 : 1.2 }, opacity: i === d.paths.length - 1 ? 1 : 0.7, hovertemplate: `${p.date} %{y:.4f}<extra></extra>` }));
  plot('chart-sg-hist', traces, baseLayout({ margin: { l: phone() ? 46 : 70, r: 14, t: 8, b: 30 }, xaxis: timeAxis(), yaxis: valAxis(), hovermode: 'x unified' }),
    d.paths.map((p, i) => ({ name: p.date, color: colors[i % colors.length], traces: [i] })));
  $('sg-hist-hint').textContent = `${d.headline || ''} through the day, last ${d.paths.length} sessions · times in IST`;
  const h = d.headline;
  tbl.innerHTML = `<thead><tr><th>Session</th><th class="num">Rows</th><th class="num">Open</th><th class="num">Close</th><th class="num">Low</th><th class="num">High</th><th class="num">Mean</th></tr></thead><tbody>${d.days.slice().reverse().map((r) => {
    const c = (r.columns || {})[h] || {};
    return `<tr><td>${escHtml(r.date)}</td><td class="num">${fmtInt(r.n)}</td><td class="num">${fmt(c.open, 4)}</td><td class="num">${fmt(c.close, 4)}</td><td class="num">${fmt(c.low, 4)}</td><td class="num">${fmt(c.high, 4)}</td><td class="num">${fmt(c.mean, 4)}</td></tr>`; }).join('')}</tbody>`;
  requestAnimationFrame(resizeVisible);
}

/* ---- wiring */
if ($('sg-underlying')) $('sg-underlying').onchange = () => { state.sg.pick = state.sg.cpick = state.sg.hpick = null; state.sg.cexp = state.sg.ccol = state.sg.sexp = null; loadSignals().catch(fail); };
$('sg-pick').onchange = (e) => { state.sg.pick = e.target.value; loadSgChart().catch(fail); };
$('sg-cpick').onchange = (e) => { state.sg.cpick = e.target.value; state.sg.cexp = state.sg.ccol = null; loadSgStrike().catch(fail); };
$('sg-cexp').onchange = (e) => { state.sg.cexp = e.target.value; loadSgStrike().catch(fail); };
$('sg-ccol').onchange = (e) => { state.sg.ccol = e.target.value; loadSgStrike().catch(fail); };
$('sg-sexp').onchange = (e) => { state.sg.sexp = e.target.value; loadSgChain().catch(fail); };
$('sg-hpick').onchange = (e) => { state.sg.hpick = e.target.value; loadSgHistory().catch(fail); };
$('sg-scale').querySelectorAll('button').forEach((b) => b.onclick = () => { state.sg.scale = b.dataset.s; $('sg-scale').querySelectorAll('button').forEach((x) => x.setAttribute('aria-pressed', x === b)); renderSgChart(); });
$('sg-prev').onchange = (e) => { state.sg.prev = e.target.checked; renderSgChart(); };
document.querySelectorAll('.subtabs[data-tab="signals"] button').forEach((b) => b.addEventListener('click', () => { if (state.sg.data) refreshSgSub(); }));


/* ---------------------------------------------------------------- Research tab (SCRUM-225): the agent's runs and the backtester's outputs */
const RS_OUTCOME = { valid: ['accepted', 'pos'], invalid: ['rejected', 'neg'], limited: ['usage limit', 'warn'], 'no-recommendation': ['no answer', 'neg'], timeout: ['timed out', 'neg'],
                     'cli-failed': ['CLI failed', 'neg'], running: ['running', 'muted'], unknown: ['unknown', 'muted'] };
const rsOutcome = (o) => { const [t, c] = RS_OUTCOME[o] || [o || '–', 'muted']; return `<span class="${c}">${esc(t)}</span>`; };
const rsMins = (s) => (s == null ? '–' : s < 90 ? `${Math.round(s)} s` : `${Math.round(s / 60)} min`);
const rsNum = (x, d = 0) => (x == null ? '–' : `<span class="${x > 0 ? 'pos' : x < 0 ? 'neg' : ''}">${fmt(x, d)}</span>`);
const rsYes = (b) => (b ? '<span class="pos">✓ yes</span>' : '<span class="muted">✕ no</span>');
const rsTrack = (t) => (t === 2 ? '<span class="rs-badge t2" title="the tick era: weeks of history, low confidence until its evidence weight grows">Track 2 · low confidence</span>'
  : t === 1 ? '<span class="rs-badge t1" title="the minute-candle history">Track 1</span>' : '<span class="rs-badge">track ?</span>');
const rsWeight = (w, label = 'evidence') => (w == null ? `<span class="rs-badge w-lo">${label} –</span>`
  : `<span class="rs-badge ${w >= 0.5 ? 'w-hi' : w >= 0.2 ? 'w-mid' : 'w-lo'}" title="evidence weight in [0, 1]: rises with sessions of history, falls when an edge decays">${label} ${fmt(w, 2)}</span>`);
const rsRefs = (xs) => (xs || []).map((x) => `<code>${esc(x)}</code>`).join(' ') || '–';

async function loadResearch() {
  const sub = state.sub.research;
  setStatus('Reading the research folder…', 'busy');
  if (sub === 'runs') {
    state.rs.runs = await api('/api/research/runs', {});
    renderRsRuns();
    const runs = state.rs.runs.runs;
    if (!state.rs.pick && runs.length) state.rs.pick = runs[0].run_id;
    if (state.rs.pick && runs.some((r) => r.run_id === state.rs.pick)) await loadRsRun(state.rs.pick);
    else $('rs-run').innerHTML = '';
    setStatus(runs.length ? `${runs.length} agent run${runs.length === 1 ? '' : 's'} · ${fmtInt(state.rs.runs.trials_in_log)} trials in the log` : 'No agent runs yet');
  } else if (sub === 'campaign') {
    state.rs.cgs = await api('/api/research/campaigns', {});
    renderRsCampaigns();
    const cgs = state.rs.cgs.campaigns;
    if (!state.rs.cgPick && cgs.length) state.rs.cgPick = cgs[0].campaign_id;
    if (state.rs.cgPick && cgs.some((c) => c.campaign_id === state.rs.cgPick)) await loadRsCampaign(state.rs.cgPick);
    else $('rs-cg').innerHTML = '';
    setStatus(cgs.length ? `${cgs.length} campaign${cgs.length === 1 ? '' : 's'}` : 'No campaigns yet');
  } else {
    state.rs.bts = await api('/api/backtests', {});
    renderRsBacktests();
    const bts = state.rs.bts.backtests;
    if (!state.rs.btPick && bts.length) state.rs.btPick = bts[0].name;
    if (state.rs.btPick && bts.some((b) => b.name === state.rs.btPick)) await loadRsBacktest(state.rs.btPick);
    else clearRsBacktest();
    setStatus(bts.length ? `${bts.length} backtest${bts.length === 1 ? '' : 's'}` : 'No backtests yet');
  }
  writeHash();
}

/* Campaigns (SCRUM-239): iterations, the hypothesis leaderboard, rejected ideas, and the week's usage against the cap */
const RS_CG = { running: ['running', 'muted'], paused: ['paused', 'warn'], done: ['done', 'pos'] };
const RS_STOP = { 'no-improvement': 'no better walk-forward twice in a row', candidate: 'a walk-forward passed the gate', iterations: 'every iteration ran',
                  'usage-limit': 'the plan\'s usage limit', curfew: 'the market session is near', 'weekly-cap': 'the weekly cap' };
const rsCg = (st, why) => { const [t, c] = RS_CG[st] || [st || '–', 'muted']; return `<span class="${c}">${esc(t)}</span>${why ? ` <span class="muted">· ${esc(RS_STOP[why] || why)}</span>` : ''}`; };
const rsStatus = (s) => `<span class="rs-badge st-${esc(s || 'open')}">${esc(s || '–')}</span>`;
const rsOf = (n, cap) => `${fmtInt(n)}${cap ? ` / ${fmtInt(cap)}` : ''}`;
const rsMeter = (n, cap) => { const f = cap ? Math.min(1, n / cap) : 0; return `<span class="rs-meter" role="img" aria-label="${fmtInt(n)} of ${fmtInt(cap)}"><i style="width:${(f * 100).toFixed(0)}%" class="${f >= 1 ? 'full' : ''}"></i></span>`; };

function rsUsageCards(u, last) {
  renderKpis('rs-cards', [
    ['Iterations this week', `${rsOf(u.iterations, u.cap_iterations)} ${rsMeter(u.iterations, u.cap_iterations)}`, `since ${niceDate(u.since.slice(0, 10))}`],
    ['Turns this week', `${rsOf(u.turns, u.cap_turns)} ${rsMeter(u.turns, u.cap_turns)}`, 'the weekly cap refuses a new iteration'],
    ['Cost figure', u.cost_usd == null ? '–' : `$${fmt(u.cost_usd, 2)}`, `${fmtBig(u.input_tokens)} in / ${fmtBig(u.output_tokens)} out tokens`],
    ['Last campaign', last ? rsCg(last.status) : '–', last ? (last.resume_after ? `resumes ${esc(last.resume_after.slice(0, 16).replace('T', ' '))} UTC` : esc(RS_STOP[last.stop_reason] || last.stop_reason || '')) : 'none yet'],
  ]);
}

function renderRsCampaigns() {
  const j = state.rs.cgs, cgs = j.campaigns;
  rsUsageCards(j.usage, cgs[0]);
  $('rs-sub').textContent = `Research campaigns: iterations of the agent, each reading the campaign's state. Folder: ${j.folder}`;
  if (!cgs.length) {
    $('rs-cgs').innerHTML = '<tbody><tr><td class="muted">No campaigns yet. Start one on the server with <code>python -m research campaign</code> (the Saturday cron line <code>research-campaign</code> is off until enabled).</td></tr></tbody>';
    return;
  }
  $('rs-cgs').innerHTML = '<thead><tr><th class="l">Campaign</th><th class="l">Status</th><th>Iterations</th><th>Best walk-forward net</th><th class="dt-wide">Turns</th><th class="dt-wide">Cost</th></tr></thead><tbody>' +
    cgs.map((c) => `<tr data-c="${esc(c.campaign_id)}" class="${c.campaign_id === state.rs.cgPick ? 'sel' : ''}"><td class="l">${esc(c.campaign_id)}</td><td class="l">${rsCg(c.status, c.stop_reason)}</td>` +
      `<td>${rsOf(c.iterations, c.planned)}</td><td>${c.best ? rsNum(c.best.net) : '–'}</td><td class="dt-wide">${fmtInt(c.turns)}</td><td class="dt-wide">${c.cost_usd == null ? '–' : '$' + fmt(c.cost_usd, 2)}</td></tr>`).join('') + '</tbody>';
  $('rs-cgs').querySelectorAll('tr[data-c]').forEach((tr) => tr.onclick = () => { state.rs.cgPick = tr.dataset.c; renderRsCampaigns(); loadRsCampaign(tr.dataset.c).then(writeHash).catch(fail); });
}

async function loadRsCampaign(id) {
  state.rs.cg = await api('/api/research/campaigns/' + encodeURIComponent(id), {});
  renderRsCampaign();
}

function renderRsCampaign() {
  const c = state.rs.cg, best = c.best;
  const head = `<div class="panel"><header><h3>${esc(c.campaign_id)}<span class="hint">${rsCg(c.status, c.stop_reason)}</span></h3></header><div class="body">` +
    `<p>${best ? `Best walk-forward: <b>${esc(best.title || '')}</b> net ${rsNum(best.net)} over ${fmtInt(best.trades)} trades (<code>${esc(best.trial_id)}</code>, iteration ${fmtInt(best.iteration)})` : 'No walk-forward cited yet.'}` +
    `${c.candidate ? ` · <span class="pos">candidate for a promotion decision: ${esc(c.candidate.title)} (<code>${esc(c.candidate.trial_id)}</code>)</span>` : ''}` +
    `${c.resume_after ? ` · resumes after ${esc(c.resume_after.replace('T', ' ').slice(0, 16))} UTC` : ''}</p></div></div>`;
  const board = c.leaderboard.length ? '<div class="table-wrap"><table id="rs-cg-board"><thead><tr><th class="l">Hypothesis</th><th class="l">Status</th><th>Track</th><th>Best walk-forward net</th><th class="dt-wide">Trials</th><th class="l dt-wide">Next</th></tr></thead><tbody>' +
    c.leaderboard.map((h) => `<tr><td class="l"><b>${esc(h.id)}</b> ${esc(h.hypothesis)}</td><td class="l">${rsStatus(h.status)}</td><td>${rsTrack(h.track)}</td>` +
      `<td>${h.best_wf ? `${rsNum(h.best_wf.net)} <code>${esc(h.best_wf.trial_id)}</code>${h.best_wf.promotable ? ' <span class="pos">✓ gate</span>' : ''}` : '–'}</td>` +
      `<td class="dt-wide">${fmtInt(h.trials)}${h.missing.length ? ` <span class="neg">(${h.missing.length} not in the log)</span>` : ''}</td><td class="l note-cell dt-wide">${esc(h.note || '')}</td></tr>`).join('') + '</tbody></table></div>'
    : '<p class="muted">The backlog is empty.</p>';
  const iters = '<div class="table-wrap"><table id="rs-cg-iters"><thead><tr><th>#</th><th class="l">Outcome</th><th>Best net</th><th>Turns</th><th class="dt-wide">Time</th><th class="dt-wide">Cost</th><th class="l dt-wide">Summary</th></tr></thead><tbody>' +
    c.iterations.map((it) => `<tr><td>${fmtInt(it.i)}</td><td class="l">${rsOutcome(it.outcome)}</td><td>${it.best ? rsNum(it.best.net) : '–'}</td><td>${it.turns == null ? '–' : rsOf(it.turns, it.max_turns)}</td>` +
      `<td class="dt-wide">${rsMins(it.duration_s)}</td><td class="dt-wide">${it.cost_usd == null ? '–' : '$' + fmt(it.cost_usd, 2)}</td><td class="l note-cell dt-wide">${esc(it.summary || it.detail || (it.errors || []).join('; '))}</td></tr>`).join('') + '</tbody></table></div>';
  const rej = c.rejected.length ? '<ul class="rs-list" id="rs-cg-rejected">' + c.rejected.map((r) => `<li><b>${esc(r.idea)}</b>: ${esc(r.why || '')}${r.iteration ? ` <span class="muted">(iteration ${fmtInt(r.iteration)})</span>` : ''}</li>`).join('') + '</ul>' : '<p class="muted">None yet.</p>';
  const qs = c.open_questions.length ? '<ul class="rs-list">' + c.open_questions.map((q) => `<li>${esc(q)}</li>`).join('') + '</ul>' : '<p class="muted">None.</p>';
  $('rs-cg').innerHTML = head +
    `<div class="panel"><header><h3>Hypothesis leaderboard<span class="hint">promising first, then by the best walk-forward each cites (from the trial log)</span></h3></header>${board}</div>` +
    `<div class="panel"><header><h3>Iterations<span class="hint">${fmtInt(c.iterations.length)} of ${fmtInt(c.planned)}; ${fmtInt(c.no_improvement || 0)} in a row without a better walk-forward</span></h3></header>${iters}</div>` +
    `<div class="panel"><header><h3>Rejected ideas</h3></header><div class="body">${rej}</div></div>` +
    `<div class="panel"><header><h3>Open questions</h3></header><div class="body">${qs}</div></div>`;
}

function renderRsRuns() {
  const j = state.rs.runs, runs = j.runs, last = runs[0];
  renderKpis('rs-cards', [
    ['Agent runs', fmtInt(runs.length), last ? `last ${niceDate(last.run_id.slice(0, 10))}` : 'none yet'],
    ['Last outcome', last ? rsOutcome(last.outcome) : '–', last ? `${last.proposals || 0} proposal${last.proposals === 1 ? '' : 's'}` : 'cron: Saturday 20:10 UTC'],
    ['Promotable', fmtInt(runs.reduce((n, r) => n + (r.promotable || 0), 0)), 'all runs, from the gate'],
    ['Trials logged', fmtInt(j.trials_in_log), `${fmtInt(j.walkforwards)} walk-forward${j.walkforwards === 1 ? '' : 's'}`],
  ]);
  $('rs-sub').textContent = `The weekly research agent's recommendations, and the backtester's results. Folder: ${j.folder}`;
  if (!runs.length) {
    $('rs-runs').innerHTML = '<tbody><tr><td class="muted">No agent runs yet. The first runs on Saturday night (cron <code>research-agent</code>), or by hand on the server: <code>python -m research agent-run</code>.</td></tr></tbody>';
    return;
  }
  $('rs-runs').innerHTML = '<thead><tr><th class="l">Run</th><th class="l">Outcome</th><th>Proposals</th><th>Promotable</th><th>Turns</th><th>Time</th><th class="dt-wide">Tokens in / out</th><th class="l dt-wide">Summary</th></tr></thead><tbody>' +
    runs.map((r) => `<tr data-r="${esc(r.run_id)}" class="${r.run_id === state.rs.pick ? 'sel' : ''}"><td class="l">${esc(r.run_id)}${r.mode === 'survey' ? ' <span class="rs-badge">survey</span>' : r.mode === 'campaign' ? ' <span class="rs-badge">campaign</span>' : ''}</td><td class="l">${rsOutcome(r.outcome)}</td>` +
      `<td>${r.mode === 'survey' ? (r.seed_strategies == null ? '–' : `${fmtInt(r.seed_strategies)} seeds`) : fmtInt(r.proposals)}</td><td>${r.promotable ? `<span class="pos">${fmtInt(r.promotable)}</span>` : '0'}</td><td>${r.num_turns == null ? '–' : fmtInt(r.num_turns) + (r.max_turns ? ` / ${r.max_turns}` : '')}</td>` +
      `<td>${rsMins(r.duration_s)}</td><td class="dt-wide">${fmtBig(r.tokens.input_tokens)} / ${fmtBig(r.tokens.output_tokens)}</td><td class="l note-cell dt-wide">${esc(r.summary || r.detail || '')}</td></tr>`).join('') + '</tbody>';
  $('rs-runs').querySelectorAll('tr[data-r]').forEach((tr) => tr.onclick = () => { state.rs.pick = tr.dataset.r; renderRsRuns(); loadRsRun(tr.dataset.r).then(writeHash).catch(fail); });
}

async function loadRsRun(id) {
  const d = await api('/api/research/runs/' + encodeURIComponent(id), {});
  state.rs.run = d;
  renderRsRun();
}

function rsTrialRow(ev) {
  const t = ev.trial || {}, q = ev.quoted || {};
  const kind = t.kind || '–';
  return `<tr><td class="l"><code>${esc(ev.trial_id || '?')}</code>${ev.in_log ? '' : ' <span class="neg">not in the log</span>'}</td><td class="l">${esc(kind)}</td>` +
    `<td class="dt-wide">${t.from ? `${niceDate(t.from)} to ${niceDate(t.to)}` : '–'}</td><td>${rsNum(t.net)}</td><td>${fmtInt(t.trades)}</td>` +
    `<td>${t.sharpe_daily_annualised == null ? '–' : fmt(t.sharpe_daily_annualised, 2)}</td><td>${t.p_value == null ? '–' : fmt(t.p_value, 3)}</td>` +
    `<td>${t.dsr == null ? '–' : fmt(t.dsr, 3)}</td><td class="l dt-wide">${Object.keys(q).length ? esc(Object.entries(q).map(([k, v]) => `${k} ${v}`).join(', ')) : '–'}</td></tr>`;
}

function renderRsRun() {
  const d = state.rs.run, el = $('rs-run');
  if (!d) { el.innerHTML = ''; return; }
  const r = d.run;
  let h = `<div class="panel"><header><h3>Run ${esc(r.run_id)}<span class="hint">${r.started ? esc(r.started.replace('T', ' ')) + ' UTC · ' : ''}${rsMins(r.duration_s)} · ${r.num_turns == null ? '–' : fmtInt(r.num_turns)} turns</span></h3></header><div class="body">`;
  if (!d.answered) h += `<p><b>No recommendation.</b> ${rsOutcome(r.outcome)}${r.detail ? ' · ' + esc(r.detail) : ''}</p>`;
  else {
    h += `<p>${d.valid ? '<span class="pos">✓ Accepted by the harness</span>' : '<span class="neg">✕ Rejected by the harness</span>'}: ` +
      (d.valid ? (d.report ? 'every cited trial exists, the seed strategies are valid and buy only.' : 'every cited trial exists and every quoted number matches the log.')
        : 'the answer is kept for reading, but it is not a recommendation.') + '</p>';
    if (d.errors.length) h += '<ul class="rs-errors">' + d.errors.map((e) => `<li class="neg">${esc(e)}</li>`).join('') + '</ul>';
    if (d.summary) h += `<p>${esc(d.summary)}</p>`;
    if (d.next) h += `<p class="muted">Next: ${esc(d.next)}</p>`;
  }
  h += '</div></div>';
  if (d.report) h += renderRsReport(d.report);
  d.proposals.forEach((p, i) => {
    h += `<div class="panel"><header><h3>${i + 1}. ${esc(p.title || '?')}<span class="hint">promotable: ${p.promotable && d.valid ? 'yes' : 'no'}${p.config_hash ? ' · config ' + esc(p.config_hash) : ''}</span></h3></header><div class="body">` +
      `<p><b>Hypothesis.</b> ${esc(p.hypothesis || '')}</p>` + (p.risks ? `<p><b>Risks.</b> ${esc(p.risks)}</p>` : '') +
      `<p>Promotable (from the logged walk-forward): ${rsYes(p.promotable && d.valid)}${!p.promotable && p.gate_reasons.length ? ` <span class="muted">· ${esc(p.gate_reasons.join('; '))}</span>` : ''}</p></div>` +
      '<div class="table-wrap"><table><thead><tr><th class="l">Trial</th><th class="l">Kind</th><th class="dt-wide">Range</th><th>Net ₹</th><th>Trades</th><th>Sharpe</th><th>p vs random</th><th>Deflated Sharpe</th><th class="l dt-wide">Quoted</th></tr></thead><tbody>' +
      p.evidence.map(rsTrialRow).join('') + '</tbody></table></div>';
    p.evidence.filter((e) => e.windows.length).forEach((e) => {
      h += `<div class="table-wrap"><table><thead><tr><th>Window</th><th class="l">Training</th><th class="l">Validation</th><th class="l dt-wide">Chosen on training</th><th>Training net ₹</th><th>Validation net ₹</th><th>Validation trades</th></tr></thead><tbody>` +
        e.windows.map((w) => `<tr><td>${fmtInt(w.window)}</td><td class="l">${w.train_from ? niceDate(w.train_from) + ' – ' + niceDate(w.train_to) : '–'}</td>` +
          `<td class="l">${w.test_from ? niceDate(w.test_from) + ' – ' + niceDate(w.test_to) : '–'}</td><td class="l dt-wide"><code>${esc(JSON.stringify(w.params || {}))}</code></td>` +
          `<td>${rsNum(w.train_net)}</td><td>${rsNum(w.test_net)}</td><td>${fmtInt(w.test_trades)}</td></tr>`).join('') + '</tbody></table></div>';
    });
    h += `<details class="body"><summary>Settings</summary><pre>${esc(JSON.stringify(p.config, null, 1))}</pre></details></div>`;
  });
  if (d.rejected_ideas.length) h += '<div class="panel"><header><h3>Ideas the agent dropped</h3></header><div class="body"><ul>' +
    d.rejected_ideas.map((x) => `<li>${esc(typeof x === 'object' ? `${x.idea}: ${x.why}` : x)}</li>`).join('') + '</ul></div></div>';
  el.innerHTML = h;
}

function renderRsReport(r) {
  const panel = (title, hint, inner) => `<div class="panel"><header><h3>${title}<span class="hint">${hint}</span></h3></header>${inner}</div>`;
  const table = (head, rows) => `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${rows || '<tr><td class="muted">none</td></tr>'}</tbody></table></div>`;
  let h = '';
  h += panel('Data to capture', 'what to collect, or collect better', table('<th class="l">What</th><th class="l">Why</th><th class="l dt-wide">Evidence</th>',
    r.data_to_capture.map((x) => `<tr><td class="l">${esc(x.what)}</td><td class="l note-cell">${esc(x.why)}</td><td class="l dt-wide">${rsRefs(x.evidence)}</td></tr>`).join('')));
  h += panel('Signals to retune', 'capture, smoothing, horizon or redundancy', table('<th class="l">Signal</th><th class="l">Now</th><th class="l">Proposed</th><th class="l dt-wide">Evidence</th>',
    r.signals_to_retune.map((x) => `<tr><td class="l"><code>${esc(x.signal)}</code></td><td class="l note-cell">${esc(String(x.current))}</td><td class="l note-cell">${esc(String(x.proposed))}</td><td class="l dt-wide">${rsRefs(x.evidence)}</td></tr>`).join('')));
  h += panel('Hypotheses', 'ranked; the evidence weight quoted by the agent and the one in the table', table('<th>#</th><th class="l">Hypothesis</th><th class="l">Track</th><th class="l">Evidence</th><th class="l dt-wide">Trials</th>',
    r.hypotheses.map((x) => {
      const tw = x.table_weight ? Object.values(x.table_weight).filter((v) => v != null) : [];
      return `<tr><td>${fmtInt(x.rank)}</td><td class="l note-cell">${esc(x.hypothesis)}${(x.signals || []).length ? `<br><span class="muted">${rsRefs(x.signals)}</span>` : ''}</td>` +
        `<td class="l">${rsTrack(x.track)}</td><td class="l">${rsWeight(x.evidence_weight, 'quoted')} ${rsWeight(tw.length ? Math.max(...tw) : null, 'table')}</td>` +
        `<td class="l dt-wide">${(x.trials || []).map((t) => `<code>${esc(t.trial_id)}</code>${t.in_log ? '' : ' <span class="neg">not in the log</span>'}`).join(' ') || '–'}</td></tr>`;
    }).join('')));
  h += panel('Seed strategies', 'three to five starting points for the campaigns; buy only', '<div class="body">' + (r.seed_strategies.map((x) =>
    `<details><summary><b>${esc(x.title || '?')}</b> ${rsTrack(x.track)}${x.hypothesis_rank ? ` <span class="muted">hypothesis ${fmtInt(x.hypothesis_rank)}</span>` : ''}` +
    `${x.harness.config_hash ? ` <span class="muted">· config ${esc(x.harness.config_hash)}</span>` : ''}${x.harness.valid_config === false ? ' <span class="neg">invalid config</span>' : ''}</summary>` +
    `<pre>${esc(JSON.stringify(x.config, null, 1))}</pre></details>`).join('') || '<p class="muted">none</p>') + '</div>');
  return h;
}

function renderRsBacktests() {
  const j = state.rs.bts, rows = j.backtests;
  if (!rows.length) {
    $('rs-bts').innerHTML = `<tbody><tr><td class="muted">No backtests in ${esc(j.folder)} yet: <code>python -m backtester run --config … --from … --to …</code>.</td></tr></tbody>`;
    return;
  }
  $('rs-bts').innerHTML = '<thead><tr><th class="l">Name</th><th class="l">Kind</th><th class="dt-wide">From</th><th>To</th><th>Trades</th><th>Net ₹</th><th>Sharpe</th><th class="dt-wide">Max drawdown ₹</th><th>p vs random</th><th>Gate</th></tr></thead><tbody>' +
    rows.map((b) => `<tr data-b="${esc(b.name)}" class="${b.name === state.rs.btPick ? 'sel' : ''}"><td class="l">${esc(b.name)}</td><td class="l">${esc(b.kind)}</td>` +
      `<td class="dt-wide">${b.first_day ? niceDate(b.first_day) : '–'}</td><td>${b.last_day ? niceDate(b.last_day) : '–'}</td><td>${fmtInt(b.trades)}</td><td>${rsNum(b.net)}</td>` +
      `<td>${b.sharpe == null ? '–' : fmt(b.sharpe, 2)}</td><td class="dt-wide">${rsNum(b.max_drawdown)}</td><td>${b.p_value == null ? '–' : fmt(b.p_value, 3)}</td>` +
      `<td>${b.promotable == null ? '–' : rsYes(b.promotable)}</td></tr>`).join('') + '</tbody>';
  $('rs-bts').querySelectorAll('tr[data-b]').forEach((tr) => tr.onclick = () => { state.rs.btPick = tr.dataset.b; renderRsBacktests(); loadRsBacktest(tr.dataset.b).then(writeHash).catch(fail); });
}

function clearRsBacktest() {
  ['rs-bt-panel', 'rs-bt-windows-panel', 'rs-bt-trades-panel'].forEach((id) => { $(id).hidden = true; });
  $('rs-bt-cards').innerHTML = '';
}

async function loadRsBacktest(name) {
  state.rs.bt = await api('/api/backtests/' + encodeURIComponent(name), {});
  renderRsBacktest();
}

function renderRsBacktest() {
  const d = state.rs.bt, s = d.summary || {}, T = theme();
  const rb = s.random_baseline || {}, ds = s.deflated_sharpe || {}, g = s.gate;
  renderKpis('rs-bt-cards', [
    ['Net after costs', `₹${fmtBig(s.net)}`, `${fmtInt(s.trades)} trades · ${fmtInt(s.days_traded)} days traded`],
    ['Sharpe', s.sharpe_daily_annualised == null ? '–' : fmt(s.sharpe_daily_annualised, 2), 'daily, annualised'],
    ['Max drawdown', `₹${fmtBig(s.max_drawdown)}`, s.worst_day == null ? '' : `worst day ₹${fmtBig(s.worst_day)}`],
    ['vs random entries', rb.p_value == null ? '–' : `p ${fmt(rb.p_value, 3)}`, rb.runs ? `${rb.runs} random runs` : (rb.p_value == null ? 'not run' : 'random-entry baseline')],
    ['Deflated Sharpe', ds.dsr == null ? '–' : fmt(ds.dsr, 3), ds.trials ? `${fmtInt(ds.trials)} tries in the family` : 'walk-forward only'],
    ['Gate', g ? rsYes(g.promotable) : '–', g && !g.promotable ? esc((g.reasons || []).join('; ')) : (g ? 'promotable' : 'walk-forward only')],
  ]);
  $('rs-bt-title').textContent = `Net P&L after costs · ${d.name}`;
  $('rs-bt-panel').hidden = !d.daily.length;
  if (d.daily.length) {
    const x = d.daily.map((r) => r.day);
    Plotly.react('rs-bt-equity', [
      { type: 'scatter', mode: 'lines', x, y: d.daily.map((r) => r.cum_net), name: 'Cumulative net', line: { color: T.acc, width: 2 },
        hovertemplate: '%{x|%d %b %Y}<br>Cumulative net ₹%{y:,.0f}<extra></extra>' },
      { type: 'scatter', mode: 'lines', x, y: d.daily.map((r) => r.drawdown), name: 'Drawdown', fill: 'tozeroy', line: { color: T.down, width: 1 },
        fillcolor: 'rgba(255,69,58,.15)', hovertemplate: '%{x|%d %b %Y}<br>Drawdown ₹%{y:,.0f}<extra></extra>' },
    ], baseLayout({ height: 300, showlegend: true, legend: { orientation: 'h', y: 1.12, x: 0 }, xaxis: { type: 'date', gridcolor: T.grid, linecolor: T.line },
                    yaxis: valAxis({ tickprefix: '₹' }) }), config());
  }
  $('rs-bt-windows-panel').hidden = !d.windows.length;
  if (d.windows.length) {
    const cols = Object.keys(d.windows[0]).filter((k) => !/neighbourhood/.test(k)).slice(0, 12);
    const label = (k) => k.replace(/^train([._])/, 'training$1').replace(/^test([._])/, 'validation$1').replace(/[_.]/g, ' ');   // walk-forward's test windows are validation windows
    $('rs-bt-windows').innerHTML = '<thead><tr>' + cols.map((k) => `<th>${esc(label(k))}</th>`).join('') + '</tr></thead><tbody>' +
      d.windows.map((w) => '<tr>' + cols.map((k) => `<td>${w[k] == null ? '–' : typeof w[k] === 'number' ? fmt(w[k], Number.isInteger(w[k]) ? 0 : 2) : esc(w[k])}</td>`).join('') + '</tr>').join('') + '</tbody>';
  }
  $('rs-bt-trades-panel').hidden = !d.trades.length;
  if (d.trades.length) {
    $('rs-bt-trades-hint').textContent = d.trades_shown < d.trades_total ? `the last ${fmtInt(d.trades_shown)} of ${fmtInt(d.trades_total)}` : `${fmtInt(d.trades_total)} trades`;
    const want = ['day', 'symbol', 'entry_time', 'exit_time', 'direction', 'qty', 'entry_price', 'exit_price', 'exit_reason', 'gross', 'costs', 'net'];
    const cols = want.filter((k) => k in d.trades[0]);
    $('rs-bt-trades').innerHTML = '<thead><tr>' + cols.map((k) => `<th>${esc(k.replace(/_/g, ' '))}</th>`).join('') + '</tr></thead><tbody>' +
      d.trades.slice().reverse().map((t) => '<tr>' + cols.map((k) => `<td>${['gross', 'net'].includes(k) ? rsNum(t[k], 0) : t[k] == null ? '–' : typeof t[k] === 'number' ? fmt(t[k], Number.isInteger(t[k]) ? 0 : 2) : esc(t[k])}</td>`).join('') + '</tr>').join('') + '</tbody>';
  }
  requestAnimationFrame(resizeVisible);
}


/* ---------------------------------------------------------------- Paper tab (SCRUM-155): live registry strategies on the paper trader */
const PP_STATE = { ok: ['✓ ok', 'pos'], unclosed: ['⚠ unclosed', 'warn'], running: ['● running', 'muted'], missing: ['✕ missing', 'neg'], pending: ['pending', 'muted'] };
const ppState = (st) => { const [t, c] = PP_STATE[st] || [st || '–', 'muted']; return `<span class="${c}">${esc(t)}</span>`; };
const ppWhere = (w) => (w == null ? '<span class="muted">no range</span>' : w === 'inside' ? '<span class="pos">✓ inside</span>'
  : w === 'below' ? '<span class="neg">▼ below</span>' : '<span class="warn">▲ above</span>');
const ppRs = (x) => (x == null ? '–' : `₹${fmtBig(x)}`);
const ppPct = (x) => (x == null ? '–' : `${fmt(x * 100, 0)}%`);
const ppParity = (p) => (p == null ? '<span class="muted">not run</span>' : p.match ? '<span class="pos">✓ matches</span>' : '<span class="neg">✕ differs</span>');

async function loadPaper() {
  setStatus('Reading the paper ledgers…', 'busy');
  state.pp.list = await api('/api/paper', {});
  renderPpList();
  const ss = state.pp.list.strategies;
  if (!state.pp.pick && ss.length) state.pp.pick = ss[0].id;
  if (state.pp.pick && ss.some((x) => x.id === state.pp.pick)) await loadPpOne(state.pp.pick, state.pp.day);
  else clearPp();
  setStatus(ss.length ? `${ss.length} strateg${ss.length === 1 ? 'y' : 'ies'} · times in IST` : 'No strategy has been live on the paper trader yet');
  writeHash();
}

function renderPpList() {
  const j = state.pp.list, ss = j.strategies;
  $('pp-sub').textContent = `Live registry strategies on the paper trader, against the backtest's expected range. Folder: ${j.folder}`;
  if (!ss.length) {
    $('pp-list').innerHTML = '<tbody><tr><td class="muted">No strategy has been live yet. The owner sets one live with <code>python -m trading strategies set ID live --note ...</code>; the paper trader picks it up at the next open.</td></tr></tbody>';
    return;
  }
  $('pp-list').innerHTML = '<thead><tr><th>Strategy</th><th>Status</th><th>Live since</th><th>Sessions</th><th>Trades</th><th>Net</th><th>Win ratio</th><th>Missing days</th><th>Flags</th></tr></thead><tbody>' +
    ss.map((x) => {
      const t = x.totals || {}, rv = x.review || {}, v = t.vs_range || {};
      const flags = [...(t.breaches || []).length ? [`${t.breaches.length} risk limit`] : [], ...(t.parity_failures || []).length ? [`parity differs ${t.parity_failures.length}×`] : [],
                     ...Object.entries(v).filter(([, w]) => w === 'below' || w === 'above').map(([k, w]) => `${k} ${w} range`)];
      return `<tr data-id="${esc(x.id)}" class="${x.id === state.pp.pick ? 'sel' : ''}" tabindex="0"><td><code>${esc(x.id)}</code> <span class="muted">${esc(x.underlying || '')}</span></td>` +
        `<td>${x.status === 'live' ? '<span class="pos">● live</span>' : `<span class="muted">${esc(x.status)}</span>`}</td><td>${esc(niceDate(x.since))}</td>` +
        `<td>${fmtInt(t.sessions)} / ${fmtInt(rv.sessions)}</td><td>${fmtInt(t.trades)} / ${fmtInt(rv.trades)}</td><td>${rsNum(t.net, 0)}</td><td>${ppPct(t.win_ratio)}</td>` +
        `<td>${(t.missing || []).length ? `<span class="neg">${t.missing.length}</span>` : '0'}</td><td>${flags.length ? `<span class="warn">⚠ ${esc(flags.join(' · '))}</span>` : '<span class="muted">–</span>'}</td></tr>`;
    }).join('') + '</tbody>';
  $('pp-list').querySelectorAll('tr[data-id]').forEach((tr) => {
    const go = () => { state.pp.pick = tr.dataset.id; state.pp.day = null; state.pp.sym = null; renderPpList(); loadPpOne(state.pp.pick).catch(fail); };
    tr.onclick = go; tr.onkeydown = (e) => { if (e.key === 'Enter') go(); };
  });
}

function clearPp() {
  ['pp-eq-panel', 'pp-metrics-panel', 'pp-day-panel', 'pp-days-panel'].forEach((id) => { $(id).hidden = true; });
  $('pp-cards').innerHTML = '';
}

async function loadPpOne(id, day) {
  const d = await api('/api/paper/' + encodeURIComponent(id), day ? { day } : {});
  state.pp.one = d; state.pp.day = d.day;
  const syms = Object.keys(d.bars || {}).filter((k) => k !== 'error');
  if (!syms.includes(state.pp.sym)) state.pp.sym = syms[0] || null;
  renderPpOne();
  writeHash();
}

function renderPpOne() {
  const d = state.pp.one, t = d.totals || {}, rv = d.review || {}, r = t.range || {}, v = t.vs_range || {}, T = theme();
  const rng = (k, f) => (r[k] ? `expected ${f(r[k][0])} to ${f(r[k][1])}` : (d.expected && d.expected.error ? 'no backtest range' : ''));
  renderKpis('pp-cards', [
    ['Net since live', `${signed(t.net, (x) => '₹' + fmtBig(x))}`, `${ppWhere(v.net)} · ${rng('net', ppRs)}`],
    ['Sessions', `${fmtInt(t.sessions)} / ${fmtInt(rv.sessions)}`, rv.forward_test ? `forward test ${esc(rv.forward_test)}` : 'review minimum'],
    ['Trades', `${fmtInt(t.trades)} / ${fmtInt(rv.trades)}`, `${ppWhere(v.trades)} · ${rng('trades', fmtInt)}`],
    ['Win ratio', ppPct(t.win_ratio), `${ppWhere(v.win_ratio)} · ${rng('win_ratio', ppPct)}`],
    ['Drawdown', ppRs(t.drawdown), `${ppWhere(v.drawdown)} · ${rng('drawdown', ppRs)}`],
    ['Missing days', fmtInt((t.missing || []).length), (t.missing || []).length ? `gaps: ${esc(t.missing.map(niceDate).join(', '))}` : 'every market day has a ledger'],
  ]);
  const rows = (d.days || []).filter((x) => x.state !== 'pending');
  $('pp-eq-panel').hidden = !rows.length;
  if (rows.length) {
    $('pp-eq-title').textContent = `Net P&L since going live · ${d.id}`;
    const banded = rows.filter((x) => x.band);
    const miss = rows.filter((x) => x.state === 'missing');
    const traces = [
      { type: 'scatter', mode: 'lines', x: banded.map((x) => x.day), y: banded.map((x) => x.band[0]), line: { width: 0 }, hoverinfo: 'skip', name: 'range low' },
      { type: 'scatter', mode: 'lines', x: banded.map((x) => x.day), y: banded.map((x) => x.band[1]), line: { width: 0 }, fill: 'tonexty',
        fillcolor: 'rgba(142,142,147,.22)', name: 'Backtest 90 % range', customdata: banded.map((x) => x.band[0]),
        hovertemplate: '%{x|%d %b %Y}<br>Backtest range ₹%{customdata:,.0f} to ₹%{y:,.0f}<extra></extra>' },
      { type: 'scatter', mode: 'lines+markers', x: rows.map((x) => x.day), y: rows.map((x) => x.equity), connectgaps: false, name: 'Paper net',
        line: { color: T.acc, width: 2 }, marker: { size: 8, color: T.acc, line: { color: css('--bg') || '#000', width: 2 } },
        customdata: rows.map((x) => [x.trades ?? 0, x.net ?? 0]), hovertemplate: '%{x|%d %b %Y}<br>Cumulative net ₹%{y:,.0f}<br>%{customdata[0]} trades, day ₹%{customdata[1]:,.0f}<extra></extra>' },
      { type: 'scatter', mode: 'markers', x: miss.map((x) => x.day), y: miss.map(() => 0), name: 'Missing day', marker: { symbol: 'x-thin-open', size: 10, color: T.down, line: { width: 2 } },
        hovertemplate: '%{x|%d %b %Y}<br>Missing: no paper ledger (a gap, not a flat day)<extra></extra>' },
    ];
    plot('pp-equity', traces, baseLayout({ height: 300, hovermode: 'closest', xaxis: { type: 'date', gridcolor: T.grid, linecolor: T.line, hoverformat: '%d %b %Y' },
                                           yaxis: valAxis({ tickprefix: '₹' }) }),
         [{ name: 'Paper net', color: T.acc, traces: [2] }, { name: 'Backtest 90 % range', color: 'rgba(142,142,147,.6)', kind: 'bar', traces: [0, 1] },
          { name: 'Missing day', color: T.down, kind: 'dash', traces: [3] }]);
  }
  $('pp-metrics-panel').hidden = !d.totals;
  $('pp-metrics-hint').textContent = d.expected && !d.expected.error ? `backtest of ${niceDate(d.expected.from)} to ${niceDate(d.expected.to)} · ${d.expected.days} days`
    : (d.expected && d.expected.error ? d.expected.error : '');
  if (d.totals) {
    const line = (label, k, f) => `<tr><td>${label}</td><td>${f(t[k])}</td><td>${r[k] ? `${f(r[k][0])} to ${f(r[k][1])}` : '–'}</td><td>${ppWhere(v[k])}</td></tr>`;
    $('pp-metrics').innerHTML = '<thead><tr><th>Since going live</th><th>Paper</th><th>Backtest range (90 %)</th><th>Where</th></tr></thead><tbody>' +
      line('Net after costs', 'net', ppRs) + line('Trades', 'trades', fmtInt) + line('Win ratio', 'win_ratio', ppPct) + line('Costs', 'costs', ppRs) +
      line('Drawdown', 'drawdown', ppRs) +
      `<tr><td>Risk-limit breaches</td><td colspan="3">${(t.breaches || []).length ? `<span class="warn">⚠ ${esc(t.breaches.join('; '))}</span>` : '<span class="muted">none</span>'}</td></tr>` +
      `<tr><td>Parity with the backtest</td><td colspan="3">${(t.parity_failures || []).length ? `<span class="neg">✕ differs on ${esc(t.parity_failures.map(niceDate).join(', '))}</span>` : '<span class="pos">✓ no difference found</span>'}</td></tr>` +
      '</tbody>';
  }
  const have = (d.days || []).filter((x) => !['missing', 'pending'].includes(x.state));
  $('pp-day-panel').hidden = !have.length;
  if (have.length) {
    fillSelect($('pp-day'), have.slice().reverse().map((x) => [x.day, `${niceDate(x.day)} · ${x.trades} trades`]), d.day);
    const syms = Object.keys(d.bars || {}).filter((k) => k !== 'error');
    fillSelect($('pp-sym'), syms.length ? syms.map((x) => [x, x]) : [['', 'no trades']], state.pp.sym || '');
    $('pp-sym').disabled = !syms.length;
    $('pp-day-title').textContent = `Trades · ${niceDate(d.day)}`;
    renderPpPrice();
    $('pp-trades').innerHTML = d.trades.length ? '<thead><tr><th>Contract</th><th>Side</th><th>Lots</th><th>Entry (IST)</th><th>Entry</th><th>Exit (IST)</th><th>Exit</th><th>Reason</th><th>Costs</th><th>Net</th></tr></thead><tbody>' +
      d.trades.map((x) => `<tr><td><code>${esc(x.symbol)}</code></td><td>${x.direction > 0 ? 'buy' : 'sell'}</td><td>${fmtInt(x.lots)}</td><td>${esc(x.entry_at.slice(11, 19))}</td>` +
        `<td>${fmt(x.entry_price)}</td><td>${esc(x.exit_at.slice(11, 19))}</td><td>${fmt(x.exit_price)}</td><td>${/^risk limit/.test(x.exit_reason) ? `<span class="warn">⚠ ${esc(x.exit_reason)}</span>` : esc(x.exit_reason)}</td>` +
        `<td>${fmt(x.costs, 0)}</td><td>${rsNum(x.net, 0)}</td></tr>`).join('') + '</tbody>'
      : '<tbody><tr><td class="muted">No trades on this day.</td></tr></tbody>';
  }
  $('pp-days-panel').hidden = !(d.days || []).length;
  if ((d.days || []).length) {
    $('pp-days').innerHTML = '<thead><tr><th>Day</th><th>State</th><th>Trades</th><th>Net</th><th>Cumulative</th><th>Backtest range</th><th>Parity</th><th>Risk limit</th></tr></thead><tbody>' +
      d.days.slice().reverse().map((x) => `<tr><td>${esc(niceDate(x.day))}</td><td>${ppState(x.state)}</td><td>${x.trades == null ? '–' : fmtInt(x.trades)}</td>` +
        `<td>${x.net == null ? '–' : rsNum(x.net, 0)}</td><td>${x.equity == null ? '<span class="muted">gap</span>' : rsNum(x.equity, 0)}</td>` +
        `<td>${x.band ? `${ppRs(x.band[0])} to ${ppRs(x.band[1])}` : '–'}</td><td>${['missing', 'pending'].includes(x.state) ? '–' : ppParity(x.parity)}</td>` +
        `<td>${x.breach ? `<span class="warn">⚠ ${esc(x.breach)}</span>` : '–'}</td></tr>`).join('') + '</tbody>';
  }
  requestAnimationFrame(resizeVisible);
}

function renderPpPrice() {
  const d = state.pp.one, T = theme(), sym = state.pp.sym, b = (d.bars || {})[sym];
  if (!b) { Plotly.purge('pp-price'); $('pp-price').innerHTML = `<p class="muted">${esc((d.bars || {}).error || 'No trades on this day.')}</p>`; return; }
  $('pp-price').innerHTML = '';
  const tr = d.trades.filter((x) => x.symbol === sym);
  const trace = (pts, name, symbol, color) => ({ type: 'scatter', mode: 'markers', name, x: pts.map((p) => p.t), y: pts.map((p) => p.y), text: pts.map((p) => p.text),
    marker: { symbol, size: 11, color, line: { color: css('--bg') || '#000', width: 2 } }, hovertemplate: '%{x|%H:%M:%S}<br>%{text}<extra></extra>' });
  const entries = tr.map((x) => ({ t: x.entry_at, y: x.entry_price, text: `${x.direction > 0 ? 'Buy' : 'Sell'} ${x.lots} lot(s) at ${fmt(x.entry_price)}` }));
  const exits = tr.map((x) => ({ t: x.exit_at, y: x.exit_price, text: `Exit at ${fmt(x.exit_price)} · ${x.exit_reason} · net ₹${fmtInt(x.net)}` }));
  plot('pp-price', [
    { type: 'scatter', mode: 'lines', x: b.t, y: b.close, name: sym, line: { color: T.fg2, width: 2 }, hovertemplate: '%{x|%H:%M}<br>Close %{y:,.2f}<extra></extra>' },
    trace(entries, 'Entry', 'triangle-up', T.acc), trace(exits, 'Exit', 'circle', T.orange),
  ], baseLayout({ height: 280, hovermode: 'closest', xaxis: timeAxis(), yaxis: valAxis() }), null);
}
$('pp-day').onchange = (e) => { state.pp.day = e.target.value; state.pp.sym = null; loadPpOne(state.pp.pick, state.pp.day).catch(fail); };
$('pp-sym').onchange = (e) => { state.pp.sym = e.target.value; renderPpPrice(); };
