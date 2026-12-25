"""
python -m research <command> [...]: the research tools (SCRUM-223).  Every command prints one JSON object; on a refusal it prints {"error": ...} and
exits 2.  None of them reads the sealed test set (no --final here) and none runs during the market session.

  signals       [--underlying NIFTY] [--from D] [--to D] [--brief] [--ids a,b]   catalogue: every signal, its columns and coverage
  regimes       [--features @rv30,@rv120,@ret60] [--states 3] [--write]   a hidden-Markov regime model, walk-forward; --write stores its
                filtered state probabilities as the signal regime_state
  model         --features A,B,... [--target sign|move_vs_implied] [--horizons 120,180] [--train 12M] [--predict 3M] [--write]
                walk-forward logistic and shallow-tree models over many signals; --write stores the predictions as the signal combo_score
  combo-screen  --a SIG.COL --b SIG.COL | --all-pairs A,B,C... | --preset liquidity_burst  [--horizons 60,120,180] [--target T] [--at HH:MM]
                does B predict better when A is extreme, and do A and B together beat either alone (research/combos.py)
  run-check     [--run latest|ID] [--min-option-trials 3] [--min-combo-trials 0]   the goal's done check of a weekly run: exit 0 only when it logged enough option
                trials held 2-3 hours with a stop, backtested every idea it rejected, and screened daily signals per session
  signal-stats  --signal ID --column C [--from D] [--to D] [--horizons 5,15,30,close] [--at HH:MM] [--when COL==VALUE]
                [--target return|abs_move|move_vs_implied]   (move_vs_implied: |move| / the ATM implied move; horizons 60,120,180)
                forward returns by quintile (or by value, for a column with few values), IC overall and by year.  A daily signal (or
                any signal with --at, IST) is scored once per session when its value is known; others every minute
  trials        [--strategy S] [--family H] [--kind K] [--run R] [--last 50] [--settings]     the trial log and the journal
  trials        --trial ID     one trial with its full settings
  backtest      --config FILE [--from D] [--to D] [--baseline 5] [--max-minutes 25] [--run R]   one backtest + random baseline, logged;
                refused up front when its estimated runtime (timed on its first sessions) is over --max-minutes
  sweep         --config FILE --grid JSON [--from D] [--to D] [--max-trials 50] [--run R]
  walkforward   --config FILE [--grid JSON] [--from D] [--to D] [--train 12M] [--validation 3M] [--run R]   at most 3 per run, logged with the gate
                [--search optuna --space JSON --opt-trials 20]   each training window searched with Optuna inside the constraints
  optimise      --config FILE --space JSON [--from D] [--to D] [--max-trials 30] [--run R]   Optuna TPE on training data, at most 2 per run, logged
  audit         [--track 1|2] [--from D] [--to D] [--signals a,b] [--refresh]  data quality per signal and day; the lake's datasets
  screen        [--track 1|2] [--from D] [--to D] [--signals a,b] [--refresh] [--target return,move_vs_implied]  every signal column against forward returns (research/screen.py)
  evidence      [--underlying NIFTY,BANKNIFTY] [--asof D] [--history-from D] [--refresh]   evidence weights per signal (research/evidence.py)
  weights       [--underlying NIFTY] [--signal ID] [--top 40]               the newest evidence table (read only)
  validate      --file recommendation.json                                 the harness's check of a recommendation
  agent-run     [--run ID] [--max-turns 150] [--max-minutes 360] [--claude claude] [--print-prompt]   (weekly: at most USD 5; one retry after a usage limit)
                the weekly research agent (research/agent): Claude Code headless with only the commands above; cron, Saturdays
  forward-test  start --strategy ID [--sessions 20] [--min-trades 10] | start --source replay --config FILE [...] | record [--date D] | status
                forward tests of tick-era strategies (research/forward.py): a live registry strategy judged on the paper trader's ledger, or
                settings outside the registry on a backtester replay; started by the owner only, never by the agent
  campaign      [--iterations 6] [--max-turns 40] [--patience 2] [--week-iterations 6] [--week-turns 240] [--new | --resume-only]
                a research campaign (research/campaign.py): iterations of the agent, each a fresh session reading campaign.json
  cadence       extract | check --what stored|engine|random|planted | status | run
                are 1 s signals worth it against 5, 10 and 60 s (research/cadence.py, SCRUM-364); the owner's, never the agent's; `run` opens the
                result once, after the four checks passed
  option-speed  extract | check --what stored|engine|random|planted [--rehearse] | status | width | run
                do option trades need 1 s signals or is 10 s enough (research/option_speed.py, SCRUM-381): 6 questions, sessions from 24 Dec 2026;
                the owner's, never the agent's; `run` opens the result once

--from defaults to 2024-01-01 (with --track 2: the first day of the tick era); --to to the day before the test set (Track 1), or yesterday when --from is after it (Track 2, the tick era).
Only walkforward takes a range that spans the test set: its windows are built on each side, never across it.  --grid is a JSON object: {"exit.stop_loss_pct": [0.003, 0.005]}.
The research folder is $JARVIS_RESEARCH_DIR (default logs/research).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path


def _grid(s: str | None) -> dict:
    if not s:
        return {}
    g = json.loads(s)
    if not isinstance(g, dict):
        raise ValueError("--grid: a JSON object of setting path -> list of values")
    return g


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m research", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    cmds = {n: sub.add_parser(n) for n in ("signals", "signal-stats", "trials", "backtest", "sweep", "walkforward", "audit", "screen", "quality", "evidence",
                                               "weights", "validate", "agent-run", "optimise", "campaign",
                                               "forward-test", "combo-screen", "run-check", "model", "regimes", "cadence", "option-speed")}
    for n in ("signals", "signal-stats", "backtest", "sweep", "walkforward", "audit", "screen", "quality", "optimise", "combo-screen", "model", "regimes"):
        x = cmds[n]
        x.add_argument("--underlying", default="NIFTY")
        x.add_argument("--from", dest="d0", type=date.fromisoformat, default=None)
        x.add_argument("--to", dest="d1", type=date.fromisoformat, default=None)
        x.add_argument("--lake", default=None)
        x.add_argument("--store", default=None)
    for n in ("backtest", "sweep", "walkforward", "optimise"):
        cmds[n].add_argument("--config", required=True, help="strategy settings: a TOML or JSON file (as backtester/examples), or the JSON object itself")
        cmds[n].add_argument("--run", default=os.getenv("JARVIS_AGENT_RUN"), help="the agent run these trials belong to")
    rc = cmds["run-check"]
    rc.add_argument("--run", default="latest", help="a weekly run id, or latest")
    rc.add_argument("--min-option-trials", type=int, default=3, help="option trials held 120-375 minutes with a stop that the run must have logged")
    rc.add_argument("--min-combo-trials", type=int, default=0, help="trials whose entry reads two or more signals, or combo_score")
    md = cmds["model"]
    md.add_argument("--features", required=True, help="comma-separated SIG.COL (with :chgN / :neg, or @rvN), up to 30")
    md.add_argument("--target", default="sign", choices=("sign", "move_vs_implied"))
    md.add_argument("--horizons", default="120,180")
    md.add_argument("--prepare", choices=("clock", "raw"), default="clock",
                    help="clock: each input against the same clock time of the 60 sessions before; raw: the values, standardised")
    md.add_argument("--train", default="12M")
    md.add_argument("--predict", default="3M")
    md.add_argument("--write", action="store_true", help="store the out-of-sample predictions as the signal combo_score, of the models that beat the best single feature")
    md.add_argument("--keep-all", action="store_true", help="keep near-copies and columns that only follow the index level (to compare)")
    md.add_argument("--models", default="logit,tree", help="any of logit,tree,mlp (v1 always runs; mlp gets an adoption verdict against it)")
    rg = cmds["regimes"]
    rg.add_argument("--features", default=None, help="comma-separated columns (default @rv30,@rv120,@ret60)")
    rg.add_argument("--states", type=int, default=3)
    rg.add_argument("--train", default="12M")
    rg.add_argument("--predict", default="3M")
    rg.add_argument("--write", action="store_true", help="store the filtered state probabilities as the signal regime_state")
    cs = cmds["combo-screen"]
    cs.add_argument("--a", default=None, help="SIG.COL[:chgN][:neg], or @rvN (the index's N-minute realised volatility)")
    cs.add_argument("--b", default=None)
    cs.add_argument("--all-pairs", default=None, help="comma-separated columns (2 to 20): every pair, ranked by lift, with q-values")
    cs.add_argument("--preset", default=None, help="a named rule: liquidity_burst")
    cs.add_argument("--horizons", default="60,120,180")
    cs.add_argument("--target", default="return", choices=("return", "abs_move", "move_vs_implied"))
    cs.add_argument("--at", default=None, help="HH:MM IST: one sample per session at this time (default: one every horizon, no overlap)")
    cmds["signal-stats"].add_argument("--signal", required=True)
    cmds["signal-stats"].add_argument("--column", required=True)
    cmds["signal-stats"].add_argument("--horizons", default=None,
                                      help="minutes, comma separated; 'close' is to the session's last bar (default 5,15,30; move_vs_implied: 60,120,180)")
    cmds["signal-stats"].add_argument("--target", default="return", choices=("return", "abs_move", "move_vs_implied"),
                                      help="the signed forward return, its size, or its size over the move the ATM implied volatility priced")
    cmds["signal-stats"].add_argument("--at", default=None, help="HH:MM IST: one decision per session at this time (daily signals: when known)")
    cmds["signal-stats"].add_argument("--when", default=None, help="keep decisions where another column of the signal meets COL==VALUE (!=, <, <=, >, >=)")
    cmds["quality"].add_argument("--signals", default=None, help="only these signals, comma separated")
    cmds["signals"].add_argument("--brief", action="store_true", help="one line per signal: id, grid, coverage, columns")
    cmds["signals"].add_argument("--ids", default=None, help="only these signals, comma separated")
    t = cmds["trials"]
    for k in ("strategy", "family", "kind", "run"):
        t.add_argument(f"--{k}", default=None)
    t.add_argument("--last", type=int, default=50)
    t.add_argument("--trial", default=None, help="one trial by its id, with its full settings")
    t.add_argument("--settings", action="store_true", help="the full settings of every trial listed")
    cmds["backtest"].add_argument("--baseline", "--baseline-runs", dest="baseline", type=int, default=5,
                                  help="random-entry runs (default 5 for a screening backtest; the walk-forward gate uses 20)")
    for n in ("backtest", "sweep", "walkforward"):
        cmds[n].add_argument("--max-minutes", type=float, default=None,
                             help="refuse when the estimated runtime is longer (default 25; walkforward 55)")
    cmds["backtest"].add_argument("--seed", type=int, default=0)
    cmds["sweep"].add_argument("--grid", required=True)
    cmds["sweep"].add_argument("--max-trials", type=int, default=50)
    w = cmds["walkforward"]
    w.add_argument("--grid", default=None)
    w.add_argument("--train", default="12M")
    w.add_argument("--validation", "--test", dest="test", default="3M", help="validation window after each training window")
    w.add_argument("--embargo", type=int, default=5)
    w.add_argument("--objective", choices=("net", "sharpe"), default="net")
    w.add_argument("--baseline", type=int, default=20)
    w.add_argument("--search", choices=("grid", "optuna"), default="grid", help="optuna: search each training window inside the constraints")
    w.add_argument("--space", default=None, help='with --search optuna: {"exit.stop_loss_pct": {"low": 0.002, "high": 0.01}}')
    w.add_argument("--opt-trials", type=int, default=20)
    o = cmds["optimise"]
    o.add_argument("--space", required=True, help='JSON: {"entry.all.0.value": {"low": 0.5, "high": 3}, "instrument.strike": ["atm", "atm+1"]}')
    o.add_argument("--max-trials", type=int, default=30, help="at most 100")
    o.add_argument("--seed", type=int, default=0)
    f = cmds["forward-test"]
    f.add_argument("action", choices=("start", "record", "status"))
    f.add_argument("--strategy", default=None, help="start: a live strategy id of the registry (python -m trading strategies list)")
    f.add_argument("--source", choices=("paper", "replay"), default="paper",
                   help="start: paper (default: the paper trader's ledger, needs --strategy) or replay (settings not in the registry, needs --config)")
    f.add_argument("--config", default=None, help="start --source replay: strategy settings, a TOML or JSON file or the JSON object itself")
    f.add_argument("--sessions", type=int, default=20, help="start: sessions to run, 20 to 30")
    f.add_argument("--min-trades", type=int, default=10, help="start: trades the gate needs over the sessions")
    f.add_argument("--date", type=date.fromisoformat, default=None, help="record: sessions up to this day (default today, after the close)")
    f.add_argument("--lake", default=None)
    f.add_argument("--store", default=None)
    cd = cmds["cadence"]
    cd.add_argument("action", choices=("extract", "check", "status", "run"))
    cd.add_argument("--what", choices=("stored", "engine", "random", "planted"), default=None, help="check: which one")
    cd.add_argument("--underlying", default=None, help="NIFTY or BANKNIFTY (extract: default both)")
    cd.add_argument("--days", default=None, help="sessions of the study, comma separated (extract: default all)")
    cd.add_argument("--runs", type=int, default=20, help="check --what random: sets of random signals")
    cd.add_argument("--lake", default=None)
    cd.add_argument("--store", default=None)
    os_ = cmds["option-speed"]
    os_.add_argument("action", choices=("extract", "check", "status", "width", "run"))
    os_.add_argument("--what", choices=("stored", "engine", "random", "planted"), default=None, help="check: which one")
    os_.add_argument("--underlying", default=None, help="NIFTY or BANKNIFTY (extract: default both)")
    os_.add_argument("--days", default=None, help="sessions, comma separated (extract: default all that are missing)")
    os_.add_argument("--runs", type=int, default=20, help="check --what random: sets of random signals")
    os_.add_argument("--rehearse", action="store_true", help="check --what random|planted: on the first study's sessions; not counted as passed")
    os_.add_argument("--lake", default=None)
    os_.add_argument("--store", default=None)
    c = cmds["campaign"]
    c.add_argument("--iterations", type=int, default=6)
    c.add_argument("--max-turns", type=int, default=40, help="per iteration")
    c.add_argument("--max-minutes", type=float, default=75, help="wall time per iteration")
    c.add_argument("--patience", type=int, default=2, help="stop after this many iterations in a row without a better walk-forward")
    c.add_argument("--week-iterations", type=int, default=6, help="weekly cap: iterations")
    c.add_argument("--week-turns", type=int, default=240, help="weekly cap: turns")
    c.add_argument("--new", action="store_true", help="start a new campaign even when one is paused")
    c.add_argument("--resume-only", action="store_true", help="only resume a paused campaign; never start one (the Sunday cron line)")
    c.add_argument("--claude", default=os.getenv("JARVIS_CLAUDE_BIN", "claude"), help="the Claude Code executable")
    c.add_argument("--allow-thin-data", action="store_true", help="start even when no signal covers one walk-forward window of Track 1")
    for n in ("audit", "screen"):
        x = cmds[n]
        x.add_argument("--track", type=int, choices=(1, 2), default=1,
                       help="1: the minute-candle history before the test set; 2: the tick era (from 2026-11-03) to yesterday")
        x.add_argument("--signals", default=None, help="comma-separated signal ids (default: every signal in the store)")
        x.add_argument("--refresh", action="store_true", help="recompute even when this range is cached")
    cmds["screen"].add_argument("--target", default="return,move_vs_implied",
                                help="comma-separated: return (signed), abs_move (size), move_vs_implied (size over the ATM implied move, 60/120/180 min)")
    ev = cmds["evidence"]
    ev.add_argument("--underlying", default="NIFTY,BANKNIFTY", help="comma separated")
    ev.add_argument("--asof", type=date.fromisoformat, default=None, help="sessions up to this day (default: yesterday)")
    ev.add_argument("--history-from", type=date.fromisoformat, default=None,
                    help="also write a dated table for every past session from this day that has none (for backtests with [sizing] evidence)")
    ev.add_argument("--refresh", action="store_true", help="with --history-from: rewrite existing tables")
    ev.add_argument("--lake", default=None)
    ev.add_argument("--store", default=None)
    wt = cmds["weights"]
    wt.add_argument("--underlying", default="NIFTY")
    wt.add_argument("--signal", default=None, help="one signal id, or one 'signal.column'")
    wt.add_argument("--top", type=int, default=40)
    cmds["validate"].add_argument("--file", required=True)
    ag = cmds["agent-run"]
    ag.add_argument("--run", default=None, help="run id (default: today's date, -2, -3 ... if taken; a survey adds -survey)")
    ag.add_argument("--mode", choices=("weekly", "survey"), default="weekly",
                    help="weekly: the recommendation run; survey: the first pass (audit, screen and evidence first, then the initial report)")
    ag.add_argument("--claude", default=os.getenv("JARVIS_CLAUDE_BIN", "claude"), help="the Claude Code executable")
    ag.add_argument("--max-turns", type=int, default=None)
    ag.add_argument("--max-minutes", type=float, default=None)
    ag.add_argument("--print-prompt", action="store_true", help="print the prompt and the command, run nothing")
    ag.add_argument("--allow-thin-data", action="store_true",
                    help="start even when no signal covers one walk-forward window of Track 1 (refused by default: outcome no-data)")
    a = ap.parse_args(argv)
    if getattr(a, "d0", 0) is None:
        from backtester.testset import TRACK2_FROM
        a.d0 = TRACK2_FROM if getattr(a, "track", 1) == 2 else date(2024, 1, 1)
    if a.cmd == "agent-run":
        return _agent_run(a)
    if a.cmd == "campaign":
        return _campaign(a)
    if a.cmd == "forward-test":
        return _forward(a)
    if a.cmd == "cadence":
        return _cadence(a)
    if a.cmd == "option-speed":
        from research import option_speed
        return _cadence(a, option_speed)

    from research import tools
    try:
        if a.cmd == "trials":
            out = tools.trials(a.strategy, a.family, a.kind, a.run, a.last, a.trial, a.settings)
        elif a.cmd == "run-check":
            out = tools.run_check(a.run, a.min_option_trials, a.min_combo_trials)
            print(json.dumps(out, indent=1, default=str))
            return 0 if out["passed"] else 1
        elif a.cmd == "weights":
            out = tools.weights(a.underlying, a.signal, a.top)
        elif a.cmd == "validate":
            out = tools.validate(json.loads(Path(a.file).read_text()))
        else:
            tools.market_hours_guard()
            from data_layer.lake import LAKE_DIR
            lake = Path(a.lake or os.getenv("JARVIS_LAKE") or LAKE_DIR)
            store = Path(a.store or os.getenv("JARVIS_SIGNAL_STORE") or "store")
            if a.cmd == "signals":
                ids = [x.strip() for x in a.ids.split(",") if x.strip()] if a.ids else None
                out = tools.catalogue(lake, store, a.underlying, a.d0, a.d1, brief=a.brief, ids=ids)
            elif a.cmd == "signal-stats":
                spec_h = a.horizons or ("60,120,180" if a.target == "move_vs_implied" else "5,15,30")
                hs = tuple("close" if x.strip() == "close" else int(x) for x in spec_h.split(",") if x.strip())
                out = tools.signal_stats(lake, store, a.underlying, a.signal, a.column, a.d0, a.d1, hs, at=a.at, when=a.when, target=a.target)
            elif a.cmd == "model":
                hs = tuple(int(x) for x in a.horizons.split(",") if x.strip())
                out = tools.model(lake, store, a.underlying, a.features.split(","), a.d0, a.d1, hs, a.target, a.train, a.predict, a.write,
                                  tuple(x.strip() for x in a.models.split(",") if x.strip()), a.prepare, a.keep_all)
            elif a.cmd == "quality":
                out = tools.quality(lake, store, a.underlying, a.d0, a.d1, [x.strip() for x in a.signals.split(",") if x.strip()] if a.signals else None)
            elif a.cmd == "regimes":
                feats = a.features.split(",") if a.features else None
                out = tools.regimes(lake, store, a.underlying, a.d0, a.d1, feats, a.states, a.train, a.predict, a.write)
            elif a.cmd == "combo-screen":
                hs = tuple("close" if x.strip() == "close" else int(x) for x in a.horizons.split(",") if x.strip())
                pairs = [x for x in a.all_pairs.split(",") if x.strip()] if a.all_pairs else None
                out = tools.combo_screen(lake, store, a.underlying, a.d0, a.d1, a.a, a.b, pairs, a.preset, hs, a.target, a.at)
            elif a.cmd == "evidence":
                out = {u: tools.evidence(lake, store, u, a.asof, a.history_from, a.refresh) for u in a.underlying.split(",") if u.strip()}
            elif a.cmd in ("audit", "screen"):
                sigs = [x.strip() for x in a.signals.split(",") if x.strip()] if a.signals else None
                tg = [x.strip() for x in a.target.split(",") if x.strip()] if a.cmd == "screen" else None
                out = tools.survey(a.cmd, lake, store, a.underlying, a.d0, a.d1, sigs, a.refresh, targets=tg)
            elif a.cmd == "backtest":
                out = tools.backtest(lake, store, a.config, a.d0, a.d1, a.baseline, a.seed, a.run, max_minutes=a.max_minutes)
            elif a.cmd == "sweep":
                out = tools.sweep(lake, store, a.config, _grid(a.grid), a.d0, a.d1, a.max_trials, a.run, max_minutes=a.max_minutes)
            elif a.cmd == "optimise":
                out = tools.optimise(lake, store, a.config, _grid(a.space), a.d0, a.d1, a.run, a.max_trials, a.seed)
            else:
                kw = {"search": "optuna", "space": _grid(a.space), "opt_trials": a.opt_trials} if a.search == "optuna" else {}
                out = tools.walkforward(lake, store, a.config, _grid(a.grid), a.d0, a.d1, a.run, train=a.train, test=a.test, embargo=a.embargo,
                                        objective=a.objective, baseline=a.baseline, max_minutes=a.max_minutes, **kw)
    except (tools.Refused, ValueError, KeyError, FileNotFoundError) as exc:
        _log_call(a, None, exc)
        return _error(exc)
    _log_call(a, out)
    print(json.dumps(out, indent=1, default=str))
    return 0 if a.cmd != "validate" or out["valid"] else 1


LOGGED_ARGS = ("underlying", "d0", "d1", "signal", "column", "at", "when", "target", "horizons", "signals", "track", "a", "b", "all_pairs", "preset",
               "ids", "brief", "kind", "strategy")


def _log_call(a, out, exc: Exception | None = None) -> None:
    """Every command an agent run makes goes into calls.jsonl (SCRUM-342: run-check reads how it screened and what was reported missing)."""
    from research import tools
    run = os.getenv("JARVIS_AGENT_RUN")
    if not run:
        return
    try:
        tools.log_call(run, a.cmd, {k: getattr(a, k, None) for k in LOGGED_ARGS}, out if isinstance(out, dict) else None,
                       str(exc) if exc is not None else None)
    except OSError:                                                   # the log must never break the answer
        pass


def _error(exc: Exception) -> int:
    """Exit 2 with {"error": ...}.  A refusal is an answer: the message only.  Anything else (a KeyError, a bad file) is also a possible
    bug: the JSON gets its type and the line of our code that raised it, and the traceback goes to stderr, which the cron log keeps.
    On 7 and 8 Dec 2026 research-evidence printed only {"error": "'t'"} and the line was lost (SCRUM-277)."""
    from research import tools
    if isinstance(exc, tools.Refused):
        print(json.dumps({"error": str(exc)}))
        return 2
    import traceback
    from signals.backfill_job import where_failed
    traceback.print_exception(exc, file=sys.stderr)
    print(json.dumps({"error": str(exc), "type": type(exc).__name__, "where": where_failed(exc)}))
    return 2


def _agent_run(a) -> int:
    from research import agent
    m = agent.MODES[a.mode]
    turns = a.max_turns or m["max_turns"]
    if a.print_prompt:
        print(" ".join(agent.command(agent.find_claude(a.claude) or a.claude, turns, m.get("max_cost_usd"), agent.pinned_model())))     # what a run would start
        print(agent.prompt(a.run or "RUN", turns, a.mode))
        return 0
    try:
        meta = agent.run(a.run, a.claude, turns, a.max_minutes or m["max_minutes"], a.mode, a.allow_thin_data)
    except agent.tools.Refused as exc:
        print(f"research-agent: refused: {exc}")
        return 2
    what = (f"{meta.get('seed_strategies', 0)} seed strategies, {meta.get('hypotheses', 0)} hypotheses" if a.mode == "survey" else
            f"{meta['proposals']} proposals ({meta['promotable']} promotable)")
    print(f"research-agent: run {meta['run_id']} done: {meta['outcome']}, {what}, "
          f"{meta.get('num_turns')} turns, {meta['duration_s'] / 60:.0f} min" + (f"; {meta['detail']}" if meta.get("detail") else "")
          + f"; {agent.model_line(meta)}")
    return meta["exit_code"]


def _forward(a) -> int:
    from research import forward, tools
    try:
        if a.action == "status":
            out = forward.status()
        elif a.action == "start":
            if a.source == "paper":
                if not a.strategy or a.config:
                    raise tools.Refused("start needs --strategy ID (a live registry strategy, judged on the paper trader); settings outside the "
                                        "registry: --source replay --config FILE")
                out = forward.start_paper(a.strategy, a.sessions, a.min_trades)
            else:
                if not a.config or a.strategy:
                    raise tools.Refused("start --source replay needs --config (and no --strategy: a registry strategy runs on the paper trader)")
                out = forward.start(tools._load_config(a.config), a.sessions, a.min_trades)
        else:
            tools.market_hours_guard()
            from data_layer.lake import LAKE_DIR
            lake = Path(a.lake or os.getenv("JARVIS_LAKE") or LAKE_DIR)
            store = Path(a.store or os.getenv("JARVIS_SIGNAL_STORE") or "store")
            out = {"forward_tests": forward.record(lake, store, a.date, log=lambda m: print(m, file=sys.stderr))}
    except (tools.Refused, ValueError, KeyError, FileNotFoundError) as exc:
        return _error(exc)
    print(json.dumps(out, indent=1, default=str))
    return 0


def _cadence(a, study=None) -> int:
    from backtester.testset import Sealed
    from research import cadence, tools
    try:
        out = (study or cadence).command(a)
    except (cadence.Refused, Sealed) as exc:
        return _error(tools.Refused(str(exc)))
    except (tools.Refused, ValueError, KeyError, FileNotFoundError) as exc:
        return _error(exc)
    print(json.dumps(out, indent=1, default=str))
    return 0 if out.get("passed", True) else 1


def _campaign(a) -> int:
    from research import campaign
    try:
        st = campaign.run(a.iterations, a.max_turns, a.claude, a.patience, a.new, a.max_minutes, a.week_iterations, a.week_turns, a.resume_only,
                          a.allow_thin_data)
    except campaign.agent.tools.Refused as exc:
        print(f"research-campaign: refused: {exc}")
        return 0 if a.resume_only and "is paused" in str(exc) else 2
    if st is None:
        print("research-campaign: nothing to resume")
        return 0
    best = st.get("best") or {}
    print(f"research-campaign: campaign {st['campaign_id']} {st['status']} ({st['stop_reason']}): {len(st['iterations'])} iterations, "
          f"best walk-forward net {best.get('net', '–')}" + (f" ({best.get('trial_id')})" if best else "")
          + (f"; resumes after {st['resume_after']}" if st.get("resume_after") else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
