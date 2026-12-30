// Real-browser smoke test of the viewer.  Usage: node smoke.js <base-url>
// Runs against the synthetic demo lake with derivatives (3 days, 10 stocks, NIFTY and BANKNIFTY chains).
// Exits non-zero (and prints why) if the page is broken.  Needs the `playwright` npm package and a Chromium.
const { chromium } = require('playwright');
const fail = (m) => { console.error('FAIL: ' + m); process.exitCode = 1; };
const status = (p) => p.textContent('#status');
// charts are drawn lazily (only near the screen), so a test that waits for one scrolls it into view first
const reveal = (p, id) => p.evaluate((i) => { const e = document.getElementById(i); if (e) e.scrollIntoView({ block: 'center' }); }, id);
const plotted = (p, id) => p.evaluate((i) => { const d = document.getElementById(i); return !!(d && d.data && d.querySelector('.main-svg')); }, id);
(async () => {
  const base = process.argv[2];
  const browser = await chromium.launch();
  const errors = [];
  const watch = (p, allow422 = false) => { p.on('pageerror', (e) => errors.push('pageerror ' + e.message)); p.on('console', (m) => { if (m.type() === 'error' && !(allow422 && /status of 422/.test(m.text()))) errors.push(m.text()); }); };
  const open = async (vw, vh, hash = '') => {
    const p = await (await browser.newContext({ viewport: { width: vw, height: vh } })).newPage(); watch(p);
    await p.goto(base + '/' + hash);
    return p;
  };

  // ---------------- Equities (desktop) ----------------
  const page = await open(1400, 1000);
  await page.waitForSelector('#eq-price .main-svg', { timeout: 20000 });
  // the trading day is a date picker limited to the days that have data (SCRUM-132)
  const picker = await page.$eval('#date', (e) => ({ tag: e.tagName, type: e.type, value: e.value, min: e.min, max: e.max }));
  const syms = await page.$$eval('#symbol option', (o) => o.map((x) => x.value));
  if (picker.tag !== 'INPUT' || picker.type !== 'date') fail('the trading day is not a date picker: ' + JSON.stringify(picker));
  if (!(picker.min < picker.max) || picker.value !== picker.max) fail('the picker should start on the newest day, between the first and the last: ' + JSON.stringify(picker));
  // a day without data moves to the nearest day that has data and says so
  await page.fill('#date', '2031-01-01');
  await page.waitForFunction((mx) => document.getElementById('date').value === mx && !document.getElementById('date-note').hidden, picker.max, { timeout: 10000 })
    .catch(() => fail('a day without data should snap to the nearest day and show a note'));
  await page.waitForSelector('#eq-price .main-svg', { timeout: 20000 });
  // the precision selector has the Ticks option first
  const widths = await page.$$eval('#width option', (o) => o.map((x) => x.textContent));
  if (widths[0] !== 'Ticks (raw)' || widths.length !== 7) fail('precision options: ' + widths);
  if (syms.length !== 10) fail('expected 10 equities (derivatives listed separately), got ' + syms.length);
  if (await page.isHidden('#demo-banner')) fail('demo banner not shown');
  if ((await page.$$eval('#cards .kpi', (c) => c.length)) !== 6) fail('expected 6 key figures');
  // every chart has its own legend and Plotly's shared legend is off
  for (const id of ['eq-price', 'eq-volume']) {
    if (await page.evaluate((i) => document.getElementById(i).layout.showlegend, id)) fail(id + ': Plotly legend should be off');
    if ((await page.$$eval(`.legend[data-for="${id}"] button`, (b) => b.length)) < 2) fail(id + ': per-chart legend missing');
  }
  // raw bid/ask starts hidden; its legend entry shows it
  const bidVisible = () => page.evaluate(() => document.getElementById('eq-price').data[1].visible);
  if ((await bidVisible()) !== false) fail('bid/ask should start hidden at 1-second resolution');
  await page.click('.legend[data-for="eq-price"] button:nth-child(2)');
  if ((await bidVisible()) === false) fail('legend click did not show bid/ask');

  // sub-tabs: order book and volatility render their own charts; hover updates the book card
  await page.click('.subtabs[data-tab="instrument"] button[data-sub="book"]');
  await page.waitForSelector('#eq-depth .main-svg');
  for (const id of ['eq-depth', 'eq-imb', 'eq-spread']) if (!(await plotted(page, id))) fail('order book chart missing: ' + id);
  if (await page.isVisible('#eq-price')) fail('price chart should be hidden on the order book tab');
  const box = await (await page.$('#eq-depth .nsewdrag')).boundingBox();
  await page.mouse.move(box.x + box.width * 0.3, box.y + 40);
  await page.mouse.move(box.x + box.width * 0.31, box.y + 45);
  await page.waitForTimeout(400);
  const book = await page.textContent('#book-body');
  if (!/Bid/.test(book) || !/Ask/.test(book) || !/IST/.test(book)) fail('book card not updated: ' + book.slice(0, 80));
  // live depth: the card switches to a five-level ladder (demo lakes serve a synthetic one) and back
  await page.click('.seg[data-book="eq"] button[data-mode="live"]');
  await page.waitForSelector('#book-body .ladder5', { timeout: 10000 });
  if ((await page.$$eval('#book-body .ladder5 tr.ask', (r) => r.length)) !== 5 || (await page.$$eval('#book-body .ladder5 tr.bid', (r) => r.length)) !== 5) fail('live ladder should show 5 ask and 5 bid levels');
  if (!/live, not stored/.test(await page.textContent('#book-body'))) fail('live ladder should say it is not stored');
  await page.click('.seg[data-book="eq"] button[data-mode="cursor"]');
  await page.waitForFunction(() => !document.querySelector('#book-body .ladder5'));
  await page.click('.subtabs[data-tab="instrument"] button[data-sub="vol"]');
  await page.waitForSelector('#eq-vol .main-svg');
  if (!/sub=vol/.test(page.url())) fail('sub-tab not in the URL: ' + page.url());

  // change instrument and width: charts re-render and the URL follows
  await page.selectOption('#symbol', 'INFY.NS');
  await page.waitForFunction(() => /INFY\.NS/.test(document.getElementById('status').textContent));
  await page.selectOption('#width', '60');
  await page.waitForFunction(() => /1 minute/.test(document.getElementById('status').textContent));
  const n = await page.evaluate(() => document.getElementById('eq-vol').data[0].x.length);
  if (n > 375 || n < 100) fail('1-minute bars out of range: ' + n);
  if (!/symbol=INFY.NS/.test(page.url()) || !/width=60/.test(page.url())) fail('hash not updated: ' + page.url());

  // ---------------- Market ----------------
  await page.click('#tab-overview');
  await page.waitForSelector('#chart-heat .main-svg');
  const tiles = await page.evaluate(() => document.getElementById('chart-heat').data[0].labels.length);
  if (tiles !== 10) fail('heat map tiles ' + tiles);
  await page.selectOption('#heat-n', '10');
  if ((await page.$$eval('#lead-vol li', (l) => l.length)) !== 5) fail('most volatile list should have 5 rows');
  const top = await page.textContent('#lead-vol li:first-child .sym');
  const vols = await page.evaluate(() => document.getElementById('chart-heat').data[0].customdata.map((c) => c[0]));
  if (vols.join() !== [...vols].sort((a, b) => b - a).join()) fail('heat map is not ranked by volatility');
  await page.click('.subtabs[data-tab="overview"] button[data-sub="table"]');
  await page.waitForSelector('#table tbody tr');
  if ((await page.$$eval('#table tbody tr', (r) => r.length)) !== 10) fail('table rows');
  await page.click('th[data-k="realised_vol_pct"]');
  const first = await page.textContent('#table tbody tr:first-child td:first-child');
  if (first.trim() !== top.trim()) fail(`table sorted by volatility starts with ${first}, list with ${top}`);
  await page.click('#table tbody tr:first-child');
  await page.waitForSelector('#view-instrument:not([hidden])');
  await page.waitForFunction((s) => document.getElementById('status').textContent.includes(s), top.trim());

  // ---------------- Derivatives ----------------
  const fo = await open(1400, 1000, '#tab=fo');
  await fo.waitForSelector('#fo-body:not([hidden])', { timeout: 20000 });
  const unds = await fo.$$eval('#underlying option', (o) => o.map((x) => x.value));
  if (unds.join() !== 'BANKNIFTY,NIFTY') fail('underlyings ' + unds);
  await fo.selectOption('#underlying', 'NIFTY');
  await fo.waitForFunction(() => /^NIFTY ·/.test(document.getElementById('status').textContent));
  if ((await fo.$$eval('#fo-cards .kpi', (c) => c.length)) !== 6) fail('derivatives key figures');
  if ((await fo.$$eval('#fo-futures tbody tr', (r) => r.length)) !== 2) fail('NIFTY should list 2 futures');
  await fo.click('.subtabs[data-tab="fo"] button[data-sub="chain"]');
  const chainRows = await fo.$$eval('#fo-chain tbody tr', (r) => r.length);
  if (chainRows !== 21) fail('ATM ± 10 should show 21 strikes, got ' + chainRows);
  if ((await fo.$$eval('#fo-chain tr.atm', (r) => r.length)) !== 1) fail('exactly one at-the-money row');
  const heads = await fo.$$eval('#fo-chain thead th', (h) => h.map((x) => x.textContent.trim()));
  if (!heads.includes('IV') || !heads.includes('\u0394') || heads.length !== 13) fail('chain should carry IV and delta columns: ' + heads);
  const atmDelta = await fo.$eval('#fo-chain tr.atm td.ce.gk:nth-child(5)', (td) => parseFloat(td.textContent));
  if (!(atmDelta > 0.3 && atmDelta < 0.7)) fail('at-the-money call delta should be near 0.5, got ' + atmDelta);
  await fo.selectOption('#chain-range', '0');
  if ((await fo.$$eval('#fo-chain tbody tr', (r) => r.length)) !== 25) fail('all strikes should show 25 rows');
  await fo.click('.subtabs[data-tab="fo"] button[data-sub="oi"]');
  await fo.waitForSelector('#chart-oi .main-svg');
  const bars = await fo.evaluate(() => document.getElementById('chart-oi').data[0].y.length);
  if (bars !== 15) fail('most active should chart 15 strikes, got ' + bars);
  if (await fo.evaluate(() => document.getElementById('chart-oi').layout.showlegend)) fail('OI chart: Plotly legend should be off');
  // clicking a chain cell opens that contract with price + open interest
  await fo.click('.subtabs[data-tab="fo"] button[data-sub="chain"]');
  await fo.click('#fo-chain tr.atm td.ce[data-s]:not(.oi)');
  await fo.waitForSelector('#fc-price .main-svg', { timeout: 20000 });
  await fo.waitForFunction(() => /_CE_/.test(document.getElementById('status').textContent));
  const oiTrace = await fo.evaluate(() => document.getElementById('fc-price').data.some((t) => t.name === 'Open interest'));
  if (!oiTrace) fail('contract chart has no open-interest series');
  if (!/sub=contract/.test(fo.url()) || !/contract=NIFTY_/.test(fo.url())) fail('contract not in the URL: ' + fo.url());
  for (const id of ['fc-depth', 'fc-imb']) { await reveal(fo, id); await fo.waitForTimeout(400); }
  for (const id of ['fc-depth', 'fc-imb']) if (!(await plotted(fo, id))) fail('contract view is missing ' + id);
  await fo.click('.seg[data-book="fc"] button[data-mode="live"]');
  await fo.waitForSelector('#fo-contract-book-body .ladder5');
  if ((await fo.$$eval('#fo-contract-book-body .ladder5 tr.bid', (r) => r.length)) !== 5) fail('contract live ladder should show 5 bid levels');
  // Greeks tab for an option: six charts, six figures; a future has none
  await fo.click('.subtabs[data-tab="fo"] button[data-sub="greeks"]');
  await fo.waitForSelector('#gk-iv .main-svg', { timeout: 20000 });
  for (const k of ['iv', 'delta', 'gamma', 'theta', 'vega', 'rho']) if (!(await plotted(fo, 'gk-' + k))) fail('Greeks chart missing: ' + k);
  if ((await fo.$$eval('#fo-greeks-cards .kpi', (c) => c.length)) !== 6) fail('Greeks key figures');
  if (!/_CE_/.test(await fo.$eval('#fo-greeks-contract', (s) => s.value))) fail('Greeks tab should hold the clicked call');
  // deep link straight to a contract
  const fo2 = await open(1400, 1000, '#tab=fo&sub=contract&underlying=BANKNIFTY&contract=BANKNIFTY_FUT_24_NOV_26');
  await fo2.waitForFunction(() => /BANKNIFTY_FUT_24_NOV_26/.test(document.getElementById('status').textContent), null, { timeout: 20000 });

  // ---------------- Signals tab (SCRUM-199): live rows from the test's store, sparklines, read only ----------------
  const sg = await open(1400, 1000, '#tab=signals&sub=live');
  await sg.waitForFunction(() => document.querySelectorAll('#sg-families tbody tr').length > 1, null, { timeout: 20000 });
  if ((await sg.$$eval('#sg-families svg.spark', (x) => x.length)) < 1) fail('Signals tab: no sparkline');
  if (!/Live|Stale/.test(await sg.$eval('#sg-cards', (c) => c.textContent))) fail('Signals tab: status card');
  // SCRUM-206: a click on a signal opens its day chart; the other views load without errors
  await sg.click('#sg-families tr.clk');
  await reveal(sg, 'chart-sg');
  await sg.waitForFunction(() => { const d = document.getElementById('chart-sg'); return !!(d && d.data && d.querySelector('.main-svg')); }, null, { timeout: 20000 })
    .catch(() => fail('Signals tab: the signal chart was not drawn'));
  for (const sub of ['strike', 'chain', 'history', 'daily']) { await sg.click(`.subtabs[data-tab="signals"] button[data-sub="${sub}"]`); await sg.waitForTimeout(800); }
  await sg.context().close();

  // ---------------- every section on a phone: no sideways scrolling ----------------
  const views = ['#tab=instrument&sub=price', '#tab=instrument&sub=book', '#tab=overview&sub=heat', '#tab=overview&sub=table',
                 '#tab=fo&sub=summary&underlying=NIFTY', '#tab=fo&sub=chain&underlying=NIFTY', '#tab=fo&sub=oi&underlying=NIFTY',
                 '#tab=fo&sub=contract&underlying=NIFTY&contract=NIFTY_FUT_27_OCT_26', '#tab=fo&sub=greeks&underlying=NIFTY',
                 '#tab=signals&sub=live', '#tab=signals&sub=chart', '#tab=signals&sub=strike', '#tab=signals&sub=chain', '#tab=signals&sub=history', '#tab=signals&sub=daily'];
  for (const h of views) {
    const ph = await open(390, 844, h);
    await ph.waitForFunction(() => !document.getElementById('context').classList.contains('busy'), null, { timeout: 20000 });
    await ph.waitForTimeout(300);
    if (await ph.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)) fail('horizontal scroll on a phone: ' + h);
    await ph.context().close();
  }

  // ---------------- /admin: login, browse a table page by page, read-only query, subscriptions ----------------
  const anon = await (await browser.newContext()).newPage();
  if ((await anon.goto(base + '/admin')).status() !== 401) fail('/admin must ask for the admin password');
  for (const [w, h] of [[1400, 1000], [390, 844]]) {
    const ad = await (await browser.newContext({ viewport: { width: w, height: h }, httpCredentials: { username: 'admin', password: 'smoke-pass' } })).newPage(); watch(ad, true);   // refused queries answer 422 by design
    await ad.goto(base + '/admin#tab=data&service=market&table=bars_1s_legacy');
    await ad.waitForSelector('#grid tbody tr td.rn', { timeout: 20000 });
    if ((await ad.$$eval('#grid tbody tr', (r) => r.length)) !== 200) fail('admin grid should show 200 rows');
    await ad.click('#pager button[aria-label="Next page"]');
    await ad.waitForFunction(() => /page 2 of/.test(document.getElementById('status').textContent));
    if ((await ad.textContent('#grid tbody tr:first-child td.rn')).trim() !== '201') fail('page 2 should start at row 201');
    if (await ad.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)) fail(`admin data page scrolls sideways at ${w}px`);
    await ad.click('#tab-query'); await ad.click('#run');
    await ad.waitForFunction(() => /Query ok/.test(document.getElementById('status').textContent) || /no such|Catalog/i.test(document.getElementById('status').textContent), null, { timeout: 20000 });
    await ad.waitForSelector('#schema summary[data-name="signals.vrp"]', { state: 'attached' });                                            // the stored signals are listed
    if (await ad.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)) fail(`admin query page scrolls sideways at ${w}px`);
    await ad.evaluate(() => { location.hash = 'tab=query&sql=' + encodeURIComponent("SELECT 7 + 1 AS eight, 'a & b' AS t"); });       // a query link fills the box and waits for Run
    await ad.waitForFunction(() => /press Run/.test(document.getElementById('status').textContent));
    if ((await ad.inputValue('#sql')) !== "SELECT 7 + 1 AS eight, 'a & b' AS t") fail('a query link should fill the box');
    if (/eight/.test(await ad.textContent('#qgrid'))) fail('a query link must not run by itself');
    await ad.click('#run');
    await ad.waitForFunction(() => /eight/.test(document.getElementById('qgrid').textContent));
    await ad.evaluate(() => { location.hash = 'tab=query&table=signals.vrp'; });                       // a table link shows that table's rows straight away
    await ad.waitForFunction(() => /vrp_diff/.test(document.getElementById('qgrid').textContent));
    if (!/FROM signals.vrp/.test(await ad.inputValue('#sql'))) fail('a table link should leave its query in the box');
    await ad.selectOption('#f-col', 'underlying');                                                      // a filter picked in words is written into the query
    await ad.waitForFunction(() => document.querySelectorAll('#f-list option').length > 0);
    await ad.fill('#f-val', 'NIFTY'); await ad.click('#f-add');
    await ad.waitForFunction(() => /underlying = 'NIFTY'/.test(document.getElementById('sql').value) && document.querySelector('#f-chips .chip'));
    if (await ad.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)) fail(`admin filter bar scrolls sideways at ${w}px`);
    await ad.click('#f-chips .chip');
    await ad.waitForFunction(() => !/underlying = /.test(document.getElementById('sql').value) && !document.querySelector('#f-chips .chip'));
    await ad.fill('#sql', 'DROP VIEW market.bars_1s_legacy'); await ad.click('#run');
    await ad.waitForSelector('#qpager .err-box');
    await ad.click('#tab-subs');
    await ad.waitForSelector('#eq-grid tbody tr');
    if (await ad.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)) fail(`admin subscriptions page scrolls sideways at ${w}px`);
    await ad.context().close();
  }

  // ---------------- bad input falls back instead of a blank page ----------------
  const p3 = await open(1200, 900, '#date=2026-10-23&symbol=NOSUCH.NS');
  await p3.waitForSelector('#eq-price .main-svg', { timeout: 20000 });

  if (errors.length) fail('browser errors: ' + JSON.stringify(errors.slice(0, 5)));
    // ---------------- History tab: prices and volume (the demo lake has no daily candles or 1-minute bars, so it must say so) ----------------
  {
    const hp = await open(1400, 1000, '#tab=history');
    await reveal(hp, 'hx-chart');
    await hp.waitForFunction(() => { const m = document.getElementById('hx-msg'); const c = document.getElementById('hx-chart'); return (m && !m.hidden) || (c && c.data); }, null, { timeout: 30000 })
      .catch(() => fail('the History tab neither drew a chart nor said why not'));
    if (await hp.$eval('label.day', (e) => !e.hidden)) fail('the trading-day picker should be hidden on the History tab');
    await hp.click('.subtabs[data-tab="history"] button[data-sub="volume"]');
    await reveal(hp, 'hv-chart');
    await hp.waitForFunction(() => { const m = document.getElementById('hv-msg'); const c = document.getElementById('hv-chart'); const s = document.getElementById('status').textContent;
      return (m && !m.hidden) || (c && c.data) || /tickers on|No prices|no daily/i.test(s); }, null, { timeout: 30000 }).catch(() => fail('the Most traded view neither drew a chart nor said why not'));
  }

  // ---------------- Data tab: coverage, historical run, storage ----------------
  {
    const dp = await open(1400, 1000, '#tab=data');
    await dp.waitForSelector('#dt-cards .kpi', { timeout: 20000 });
    const kpis = await dp.$$eval('#dt-cards .kpi', (k) => k.length);
    if (kpis !== 6) fail('the Data tab should show six key figures, not ' + kpis);
    await dp.waitForSelector('#dt-table tbody tr', { timeout: 20000 });
    if (!(await dp.$$eval('#dt-table tbody tr', (r) => r.length))) fail('the dataset table is empty');
    if (await dp.$eval('label.day', (e) => !e.hidden)) fail('the trading-day picker should be hidden on the Data tab');
    await reveal(dp, 'dt-range');
    await dp.waitForFunction(() => { const d = document.getElementById('dt-range'); return (d && d.data) || !document.getElementById('dt-range-msg').hidden; }, null, { timeout: 60000 }).catch(() => fail('the range chart or its message never appeared'));
    await dp.click('.subtabs[data-tab="data"] button[data-sub="run"]');
    await dp.waitForSelector('#dt-stages li', { timeout: 10000 }).catch(() => fail('the historical-run stages are missing'));
    if ((await dp.$$eval('#dt-stages li', (l) => l.length)) !== 9) fail('the historical run should list nine stages');
    await dp.click('.subtabs[data-tab="data"] button[data-sub="storage"]');
    await dp.waitForSelector('#dt-storage-cards .kpi', { timeout: 10000 }).catch(() => fail('the storage figures are missing'));
    if (await plotted(dp, 'dt-storage') === false && !(await dp.$eval('#dt-storage', (e) => /empty/.test(e.textContent)))) fail('the storage chart is not drawn');
    await dp.click('#tab-instrument');                                                          // and back: the trading-day picker returns
    await dp.waitForSelector('#eq-price .main-svg', { timeout: 20000 });
    if (await dp.$eval('label.day', (e) => e.hidden)) fail('the trading-day picker should come back on the other tabs');
  }

  await browser.close();
  if (!process.exitCode) console.log('OK');
})().catch((e) => { console.error('FAIL: ' + e.message); process.exit(1); });
