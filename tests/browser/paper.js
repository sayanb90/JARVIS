// The Paper tab (SCRUM-155) in a real browser.  Usage: node paper.js <base-url> empty|full
// "full" runs against tests/unit/test_paper_monitor.py's fixture: one live strategy, nine paper days and one missing day.
const { chromium } = require('playwright');
const fail = (m) => { console.error('FAIL: ' + m); process.exitCode = 1; };
(async () => {
  const [base, mode] = process.argv.slice(2);
  const browser = await chromium.launch();
  const errors = [];
  for (const [w, h] of [[1400, 1000], [390, 844]]) {
    const p = await (await browser.newContext({ viewport: { width: w, height: h } })).newPage();
    p.on('pageerror', (e) => errors.push('pageerror ' + e.message));
    p.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
    await p.goto(base + '/#tab=paper');
    await p.waitForSelector('#pp-list tbody', { timeout: 20000 });
    if (await p.isHidden('#view-paper')) fail('the Paper view is not shown');
    const list = await p.textContent('#pp-list');
    if (mode === 'empty') {
      if (!/No strategy has been live yet/.test(list)) fail('empty: no "No strategy has been live yet" message: ' + list);
      if (!(await p.isHidden('#pp-eq-panel'))) fail('empty: an equity panel is shown');
    } else {
      const rows = await p.$$eval('#pp-list tbody tr[data-id]', (r) => r.map((x) => x.textContent));
      if (rows.length !== 1 || !/live/.test(rows[0])) fail('expected one live strategy: ' + rows.join(' | '));
      await p.waitForFunction(() => !document.getElementById('pp-eq-panel').hidden, null, { timeout: 10000 }).catch(() => fail('no equity panel'));
      await p.evaluate(() => document.getElementById('pp-equity').scrollIntoView({ block: 'center' }));
      await p.waitForFunction(() => { const d = document.getElementById('pp-equity'); return d.data && d.querySelector('.main-svg'); }, null, { timeout: 15000 })
        .catch(() => fail('the equity curve is not drawn'));
      const eq = await p.evaluate(() => { const d = document.getElementById('pp-equity').data; return { y: d[2].y, gaps: d[2].connectgaps, miss: d[3].x.length }; });
      if (!eq.y.includes(null) || eq.gaps !== false || eq.miss < 1) fail('a missing day is not a gap on the curve: ' + JSON.stringify(eq).slice(0, 300));
      const legend = await p.textContent('.legend[data-for="pp-equity"]');
      for (const want of ['Paper net', 'Missing day']) if (!legend.includes(want)) fail('legend lacks ' + want);
      if ((await p.$$eval('#pp-cards .kpi', (c) => c.length)) !== 6) fail('expected 6 key figures');
      const cards = await p.textContent('#pp-cards');
      if (!/Sessions\s*9 \/ 20/.test(cards)) fail('sessions against the review minimum: ' + cards);
      const days = await p.textContent('#pp-days');
      if (!/missing/.test(days) || !/gap/.test(days)) fail('the days table does not show the gap');
      if (await p.isHidden('#pp-day-panel')) fail('no trades panel');
      await p.evaluate(() => document.getElementById('pp-price').scrollIntoView({ block: 'center' }));
      await p.waitForFunction(() => { const d = document.getElementById('pp-price'); return d.data && d.data.length === 3 && d.data[1].x.length > 0; }, null, { timeout: 15000 })
        .catch(() => fail('the trades are not on the price chart'));
      if ((await p.$$eval('#pp-trades tbody tr', (r) => r.length)) < 1) fail('no trades in the table');
      const opts = await p.$$eval('#pp-day option', (o) => o.map((x) => x.value));
      if (opts.length !== 9) fail('expected 9 days to pick, got ' + opts.length);
      if (process.env.PP_SHOT) await p.screenshot({ path: `${process.env.PP_SHOT}-${w}.png`, fullPage: true });   // to look at it by hand
      await p.selectOption('#pp-day', opts[opts.length - 1]);
      await p.waitForFunction((v) => location.hash.includes('ppday=' + v), opts[opts.length - 1], { timeout: 10000 }).catch(() => fail('the chosen day is not in the address'));
    }
    const overflow = await p.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    if (overflow > 1) fail(`${w}px: the page scrolls sideways by ${overflow}px`);
  }
  await browser.close();
  if (errors.length) fail('console errors: ' + errors.join(' | '));
  if (!process.exitCode) console.log('OK');
})();
