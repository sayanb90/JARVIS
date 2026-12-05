// The Research tab (SCRUM-225) in a real browser.  Usage: node research.js <base-url> empty|full
// "full" runs against tests/unit/test_webapp_research.py's fixtures: an accepted run, a rejected one, an unanswered one, two backtests.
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
    await p.goto(base + '/#tab=research');
    await p.waitForSelector('#rs-runs tbody', { timeout: 20000 });
    if (await p.isHidden('#view-research')) fail('the Research view is not shown');
    const runsText = await p.textContent('#rs-runs');
    if (mode === 'empty') {
      if (!/No agent runs yet/.test(runsText)) fail('empty: no "No agent runs yet" message: ' + runsText);
      await p.click('.subtabs[data-tab="research"] button[data-sub="backtests"]');
      await p.waitForFunction(() => /No backtests/.test(document.getElementById('rs-bts').textContent), null, { timeout: 10000 })
        .catch(() => fail('empty: no "No backtests" message'));
      await p.click('.subtabs[data-tab="research"] button[data-sub="campaign"]');
      await p.waitForFunction(() => /No campaigns yet/.test(document.getElementById('rs-cgs').textContent), null, { timeout: 10000 })
        .catch(() => fail('empty: no "No campaigns yet" message'));
    } else {
      const rows = await p.$$eval('#rs-runs tbody tr', (r) => r.map((x) => x.textContent));
      if (rows.length !== 4) fail('expected 4 runs, got ' + rows.length);
      if (!/survey/.test(rows[2]) || !/3 seeds/.test(rows[2])) fail('the survey run is not marked: ' + rows[2]);
      if (!/rejected/.test(rows[1])) fail('the invalid run is not shown as rejected: ' + rows[1]);
      if (!/timed out/.test(rows[0])) fail('the hung run is not shown as timed out: ' + rows[0]);
      // the newest run is selected first: no answer
      await p.waitForFunction(() => /No recommendation/.test(document.getElementById('rs-run').textContent), null, { timeout: 10000 })
        .catch(() => fail('the newest run (no answer) does not say so'));
      await p.click('#rs-runs tbody tr:nth-child(2)');
      await p.waitForFunction(() => /Rejected by the harness/.test(document.getElementById('rs-run').textContent), null, { timeout: 10000 })
        .catch(() => fail('a rejected recommendation is not shown as rejected'));
      const rej = await p.textContent('#rs-run');
      if (!/not in the trial log/.test(rej) || /Promotable \(from the logged walk-forward\): ✓/.test(rej)) fail('rejected run details: ' + rej.slice(0, 400));
      await p.click('#rs-runs tbody tr:nth-child(3)');
      await p.waitForFunction(() => /Seed strategies/.test(document.getElementById('rs-run').textContent), null, { timeout: 10000 })
        .catch(() => fail('the survey report is not shown'));
      const sv = await p.textContent('#rs-run');
      for (const want of ['Data to capture', 'book depth beyond level 5', 'Signals to retune', '5-minute mean', 'Hypotheses', 'momentum after a strong z',
                          'Track 1', 'Track 2 · low confidence', 'quoted 0.62', 'table 0.58', 'not in the log', 'seed 3']) if (!sv.includes(want)) fail('survey report lacks ' + want);
      const ranks = await p.$$eval('#rs-run table', (ts) => { const t = ts.find((x) => /Hypothesis/.test(x.textContent)); return t ? [...t.querySelectorAll('tbody tr td:first-child')].map((c) => c.textContent) : []; });
      if (ranks.join(',') !== '1,2') fail('hypotheses not ranked: ' + ranks);
      await p.click('#rs-runs tbody tr:nth-child(4)');
      await p.waitForFunction(() => /Accepted by the harness/.test(document.getElementById('rs-run').textContent) && /trend long/.test(document.getElementById('rs-run').textContent), null, { timeout: 10000 })
        .catch(() => fail('the accepted run is not shown as accepted'));
      const ok = await p.textContent('#rs-run');
      for (const want of ['trend long', 'momentum after a strong z', 'wf1', 'bt1', '✓ yes', 'noise band on BANKNIFTY']) if (!ok.includes(want)) fail('accepted run lacks ' + want);
      if (!(await p.evaluate(() => location.hash.includes('run=2026-12-05')))) fail('the chosen run is not in the address');
      // campaigns (SCRUM-239): the list, the week's usage against the cap, the newest campaign's leaderboard, iterations and rejected ideas
      await p.click('.subtabs[data-tab="research"] button[data-sub="campaign"]');
      await p.waitForSelector('#rs-cgs tbody tr[data-c]', { timeout: 10000 });
      const cgs = await p.$$eval('#rs-cgs tbody tr[data-c]', (r) => r.map((x) => x.textContent));
      if (cgs.length !== 2 || !/paused/.test(cgs[0]) || !/usage limit/.test(cgs[0]) || !/done/.test(cgs[1])) fail('campaign list: ' + cgs.join(' | '));
      const cards = await p.textContent('#rs-cards');
      if (!/Iterations this week\s*3 \/ 6/.test(cards) || !/80 \/ 240/.test(cards)) fail('usage against the cap: ' + cards);
      await p.waitForSelector('#rs-cg-board tbody tr', { timeout: 10000 });
      const board = await p.$$eval('#rs-cg-board tbody tr', (r) => r.map((x) => x.textContent));
      if (board.length !== 3 || !/^h1/.test(board[0]) || !/promising/.test(board[0]) || !/wf1/.test(board[0]) || !/✓ gate/.test(board[0])) fail('leaderboard: ' + board.join(' | '));
      if (!/not in the log/.test(board[1]) || !/rejected/.test(board[2])) fail('leaderboard order or missing trials: ' + board.join(' | '));
      const cg = await p.textContent('#rs-cg');
      for (const want of ['trend survived the walk-forward', 'usage limit', 'expiry-day straddle buying', 'does the edge survive', 'resumes after 2026-12-12 11:00'])
        if (!cg.includes(want)) fail('campaign view lacks ' + want);
      if ((await p.$$eval('#rs-cg-iters tbody tr', (r) => r.length)) !== 3) fail('expected 3 iterations');
      await p.click('#rs-cgs tbody tr[data-c="2026-12-05-campaign"]');
      await p.waitForFunction(() => /backlog is empty/.test(document.getElementById('rs-cg').textContent), null, { timeout: 10000 })
        .catch(() => fail('the older campaign is not shown'));
      if (!(await p.evaluate(() => location.hash.includes('cg=2026-12-05-campaign')))) fail('the chosen campaign is not in the address');
      const overflowCg = await p.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      if (overflowCg > 1) fail(`${w}px: the campaign view scrolls sideways by ${overflowCg}px`);
      await p.click('.subtabs[data-tab="research"] button[data-sub="backtests"]');
      await p.waitForSelector('#rs-bts tbody tr[data-b]', { timeout: 10000 });
      if ((await p.$$eval('#rs-bts tbody tr[data-b]', (r) => r.length)) !== 2) fail('expected 2 backtests');
      await p.click('#rs-bts tbody tr[data-b="wf-edge-2024-01-01-2026-05-29"]');
      await p.evaluate(() => document.getElementById('rs-bt-equity').scrollIntoView({ block: 'center' }));
      await p.waitForFunction(() => { const d = document.getElementById('rs-bt-equity'); return d.data && d.querySelector('.main-svg') && d.data[0].x.length === 30; }, null, { timeout: 15000 })
        .catch(() => fail('the equity curve is not drawn'));
      if (await p.isHidden('#rs-bt-windows-panel')) fail('walk-forward windows not shown');
      if ((await p.$$eval('#rs-bt-trades tbody tr', (r) => r.length)) !== 30) fail('expected 30 trades');
      if ((await p.$$eval('#rs-bt-cards .kpi', (c) => c.length)) !== 6) fail('expected 6 key figures');
    }
    const overflow = await p.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    if (overflow > 1) fail(`${w}px: the page scrolls sideways by ${overflow}px`);
  }
  await browser.close();
  if (errors.length) fail('console errors: ' + errors.join(' | '));
  if (!process.exitCode) console.log('OK');
})();
