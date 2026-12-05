"""
python -m backtester run --config backtester/examples/fut_noise_breakout.toml --from 2024-11-01 --to 2026-11-20 [--lake L] [--store S] [--out logs/backtests]
python -m backtester run ... [--baseline 20]        also: the random-entry baseline (0 to skip), cost sensitivity, breakdowns, data check, manifest
python -m backtester check --config C --from D --to D           only the data check: does every signal the strategy reads have values on every day?
python -m backtester sweep --config C --grid G.toml --from D --to D [--max-trials 50] [--trials PATH]
python -m backtester walkforward --config C [--grid G.toml] --from D --to D [--train 12M] [--validation 3M] [--step 3M] [--embargo 5] [--objective net]
python -m backtester walkforward ... --search optuna --space S.toml [--opt-trials 30]     each training window searched with Optuna, in the constraints
python -m backtester optimise --config C --space S.toml --from D --to D [--max-trials 100] [--seed 0] [--constraints research/constraints.toml]
python -m backtester test-set                     the sealed test set: every command refuses dates in it unless --final (and logs that use)
python -m backtester spreads [--underlying NIFTY] [--from 2026-11-03] [--to D]     half-spreads from the tick era's quotes, for `spread = "measured"`

`run` replays a strategy over history (SCRUM-217) and writes trades.csv, daily.csv, skipped.csv, summary.json, manifest.json and data_check.csv to
<out>/<name>-<from>-<to>/, then prints the summary.  The summary says whether the strategy beats random entries (SCRUM-221): read that first.
`sweep` backtests every combination of a small grid and appends each trial to the trial log (default <out>/trials.jsonl): the best of many tries
is in-sample, and the trial count is what later corrects for it.  `walkforward` (SCRUM-153) chooses the settings on each training window, judges
them on the validation window that follows, and reports the validation windows stitched together, their random baseline, the deflated Sharpe and
the promotion gate.  `optimise` (SCRUM-238) searches a space of settings with Optuna TPE on training data only (a range that reaches the test
set is refused), each trial clamped to the owner's constraints (research/constraints.toml) and scored net P&L - 0.5 x CVaR(5 %) of daily net; every trial
is logged (kind "opt") and counted by the deflated Sharpe.  A range that spans the test set is split around it: windows are built on each side, never across it.  Reads the lake and the
signal store; writes only under --out.  Heavy over long ranges: not between 03:40 and 10:05 UTC on a weekday.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m backtester", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--config", required=True)
    r.add_argument("--from", dest="d0", type=date.fromisoformat, required=True)
    r.add_argument("--to", dest="d1", type=date.fromisoformat, required=True)
    r.add_argument("--lake", default=None)
    r.add_argument("--store", default=None)
    r.add_argument("--out", default="logs/backtests")
    r.add_argument("--force", action="store_true", help="run during the market session (03:40-10:05 UTC on a weekday)")
    r.add_argument("--baseline", type=int, default=20, help="random-entry runs to compare against (0: skip)")
    r.add_argument("--seed", type=int, default=0)
    ck = sub.add_parser("check", help="signal coverage per day for a strategy, before running it")
    sw = sub.add_parser("sweep", help="backtest every combination of a small grid; every trial is logged")
    wf = sub.add_parser("walkforward", help="choose settings on training windows, judge them on the validation windows that follow")
    for x in (ck, sw, wf):
        x.add_argument("--config", required=True)
        x.add_argument("--from", dest="d0", type=date.fromisoformat, required=True)
        x.add_argument("--to", dest="d1", type=date.fromisoformat, required=True)
        x.add_argument("--lake", default=None)
        x.add_argument("--store", default=None)
        x.add_argument("--out", default="logs/backtests")
        x.add_argument("--force", action="store_true")
    for x in (r, ck, sw, wf):
        x.add_argument("--final", action="store_true", help="allow dates in the sealed test set (a promotion decision; logged)")
    wf.add_argument("--grid", default=None, help="TOML with a [grid] table (none: the settings are fixed, only judged out of sample)")
    wf.add_argument("--train", default="12M", help="training window: 12M (months) or 250D (trading days)")
    wf.add_argument("--validation", "--test", dest="test", default="3M", help="validation window after each training window")
    wf.add_argument("--step", default=None, help="default: the validation window")
    wf.add_argument("--embargo", type=int, default=5, help="trading days skipped between each training window and its validation window")
    wf.add_argument("--objective", choices=("net", "sharpe"), default="net")
    wf.add_argument("--baseline", type=int, default=20)
    wf.add_argument("--seed", type=int, default=0)
    wf.add_argument("--max-trials", type=int, default=50)
    wf.add_argument("--min-trades", type=int, default=30)
    wf.add_argument("--min-days", type=int, default=60)
    wf.add_argument("--trials", default=None, help="trial log (default <out>/trials.jsonl)")
    wf.add_argument("--search", choices=("grid", "optuna"), default="grid", help="optuna: search each training window (needs --space)")
    wf.add_argument("--space", default=None, help="TOML file with a [space] table, or JSON (backtester/optimise.py)")
    wf.add_argument("--opt-trials", type=int, default=30, help="Optuna trials per training window (at most 100)")
    op = sub.add_parser("optimise", help="Optuna TPE over a space of settings, training data only, inside the constraints; every trial logged")
    op.add_argument("--config", required=True)
    op.add_argument("--space", required=True, help="TOML file with a [space] table, or JSON (backtester/optimise.py)")
    op.add_argument("--from", dest="d0", type=date.fromisoformat, required=True)
    op.add_argument("--to", dest="d1", type=date.fromisoformat, required=True)
    op.add_argument("--lake", default=None)
    op.add_argument("--store", default=None)
    op.add_argument("--out", default="logs/backtests")
    op.add_argument("--force", action="store_true")
    op.add_argument("--max-trials", type=int, default=100, help="Optuna trials (default and cap 100)")
    op.add_argument("--seed", type=int, default=0)
    op.add_argument("--constraints", default=None, help="default research/constraints.toml ($JARVIS_CONSTRAINTS_FILE)")
    op.add_argument("--trials", default=None, help="trial log (default <out>/trials.jsonl)")
    sub.add_parser("test-set", help="show the sealed test set")
    sw.add_argument("--grid", required=True, help="TOML with a [grid] table: dotted setting path = [values]")
    sw.add_argument("--max-trials", type=int, default=50)
    sw.add_argument("--trials", default=None, help="trial log (default <out>/trials.jsonl)")
    sp = sub.add_parser("spreads", help="measure half-spreads from the tick era's quotes -> <store>/reports/spreads-<U>.parquet")
    sp.add_argument("--underlying", default="NIFTY")
    sp.add_argument("--from", dest="d0", type=date.fromisoformat, default=date(2026, 11, 3))
    sp.add_argument("--to", dest="d1", type=date.fromisoformat, default=None)
    sp.add_argument("--lake", default=None)
    sp.add_argument("--store", default=None)
    sp.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    from backtester import testset
    if a.cmd == "test-set":
        ts = testset.load()
        print(json.dumps({"file": str(testset.path()), **(ts.describe() if ts else {}),
                          "meaning": (f"{ts.start}..{ts.end} is sealed; training and validation may use the days on either side"
                                      if ts else "no test set declared"),
                          "tracks": {"1": f"minute-candle signals, before {testset.TRACK2_FROM}: tested on the test set",
                                     "2": f"tick era, from {testset.TRACK2_FROM}: tested by forward paper trading"}}, indent=1))
        return 0
    if not getattr(a, "force", False) and now.weekday() < 5 and (3 * 60 + 40) <= now.hour * 60 + now.minute < (10 * 60 + 5):
        print("refused: heavy job during the market session (03:40-10:05 UTC); use --force to override", file=sys.stderr)
        return 3
    from backtester import report, spec
    from backtester.engine import Backtest
    from data_layer.lake import LAKE_DIR
    lake = Path(a.lake or os.getenv("JARVIS_LAKE") or LAKE_DIR)
    store = Path(a.store or os.getenv("JARVIS_SIGNAL_STORE") or "store")
    if a.cmd == "spreads":
        from backtester import spreads
        df = spreads.measure(lake, a.underlying, a.d0, a.d1 or now.date())
        out = spreads.table_path(store, a.underlying)
        out.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(out, index=False)
        top = df[df[["premium", "moneyness", "dte", "tod"]].isna().all(axis=1)] if len(df) else df
        print(top.to_string(index=False) if len(top) else "no quotes in the range")
        print(f"written: {out} ({len(df)} buckets)", file=sys.stderr)
        return 0
    say = lambda *x: print(*x, file=sys.stderr, flush=True)          # noqa: E731
    trials = Path(getattr(a, "trials", None) or Path(a.out) / "trials.jsonl")
    if a.cmd == "walkforward":                                       # splits the range around the test set itself
        return _walkforward(a, lake, store, trials, say)
    if a.cmd == "optimise":                                          # never reads the test set: no --final
        return _optimise(a, lake, store, trials, say)
    try:
        ts = testset.check(a.d0, a.d1, a.final)
    except testset.Sealed as exc:
        say(f"refused: {exc}")
        return 4
    if a.final:
        testset.record_use(trials, a.cmd, spec.load(a.config).name, a.d0, a.d1, ts)
        say(f"FINAL: reading the sealed test set ({ts.start}..{ts.end}); this use is logged in {trials}" if ts else "FINAL: no test set declared")
    if a.cmd == "sweep":
        import tomllib
        from backtester import sweep
        with open(a.grid, "rb") as fh:
            grid = tomllib.load(fh).get("grid", {})
        try:
            table = sweep.run(spec.load_dict(a.config), grid, lake, store, a.d0, a.d1, trials, cap=a.max_trials,
                              log=lambda i, n, p, m: say(f"trial {i}/{n} {p}: net {m.get('net')} trades {m.get('trades')}"))
        except (ValueError, KeyError) as exc:
            say(f"sweep refused: {exc}")
            return 2
        name = spec.load(a.config).name
        out = Path(a.out) / f"sweep-{name}-{a.d0}-{a.d1}.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        table.to_csv(out, index=False)
        print(table.head(20).to_string(index=False))
        say(f"{len(table)} trials, logged to {trials} ({len(sweep.read_trials(trials))} in the log). The best of {len(table)} is in-sample: "
            f"check it with `run` (random baseline) on other dates before believing it.  Table: {out}")
        return 0
    from backtester import datacheck, manifest, validate
    st = spec.load(a.config)
    bt = Backtest(st, lake, store, a.d0, a.d1)
    per_day, cover = datacheck.check(bt)
    if a.cmd == "check":
        print(json.dumps(cover, indent=1, default=str))
        for line in datacheck.notes(cover):
            say(line)
        return 1 if datacheck.notes(cover) else 0
    res = bt.run(log=lambda d, n: say(f"{d}: {n} trades so far"))
    res.notes.extend(datacheck.notes(cover))
    extra = {"data_check": cover, "cost_sensitivity": validate.cost_sensitivity(res), "breakdown": validate.breakdown(res, bt.prices)}
    if a.baseline > 0:
        say(f"random-entry baseline: {a.baseline} runs")
        extra["random_baseline"] = validate.random_baseline(bt, res, a.baseline, a.seed, log=lambda i, n, net: say(f"  random {i}/{n}: net {net:,.0f}"))
    man = manifest.build(st, a.d0, a.d1, lake, store, a.config, {"baseline_runs": a.baseline, "seed": a.seed})
    folder = report.write(res, Path(a.out) / f"{st.name}-{a.d0}-{a.d1}", extra, man, per_day)
    print(json.dumps({**report.summary(res), **extra}, indent=1, default=str))
    if extra.get("random_baseline"):
        say(f"VERDICT: {extra['random_baseline']['verdict']} (percentile {extra['random_baseline']['percentile']:.0%})")
    say(f"written: {folder}")
    return 0


def _space(arg: str | None) -> dict:
    """--space: a TOML file with a [space] table, or the table as JSON."""
    import tomllib
    if not arg:
        return {}
    if arg.lstrip().startswith("{"):
        return json.loads(arg)
    with open(arg, "rb") as fh:
        return tomllib.load(fh).get("space", {})


def _optimise(a, lake, store, trials, say) -> int:
    from backtester import constraints, optimise, spec, testset
    config = spec.load_dict(a.config)
    try:
        out = optimise.run(config, _space(a.space), lake, store, a.d0, a.d1, trials, a.max_trials, a.seed, constraints.load(a.constraints),
                           log=lambda i, n, p, sc: say(f"trial {i}/{n} {p}: reward {sc['reward']} net {sc['net']} trades {sc['trades']}"
                                                       + ("" if sc["feasible"] else f" INFEASIBLE ({'; '.join(sc['reasons'])})")))
    except testset.Sealed as exc:
        say(f"refused: {exc}  The optimiser searches training data only: end before the test set or start after it.")
        return 4
    except (ValueError, KeyError) as exc:
        say(f"optimise refused: {exc}")
        return 2
    table = out.pop("table")
    folder = Path(a.out) / f"opt-{spec.from_dict(config).name}-{a.d0}-{a.d1}"
    folder.mkdir(parents=True, exist_ok=True)
    table.to_csv(folder / "trials.csv", index=False)
    (folder / "summary.json").write_text(json.dumps(out, indent=1, default=str))
    print(json.dumps(out, indent=1, default=str))
    say(f"{out['trials']} trials ({out['feasible']} inside the constraints), logged to {trials}.  {out['note']}.  Written: {folder}")
    return 0


def _walkforward(a, lake, store, trials, say) -> int:
    import tomllib
    from backtester import manifest, report, spec, testset, walkforward
    grid = {}
    if a.grid:
        with open(a.grid, "rb") as fh:
            grid = tomllib.load(fh).get("grid", {})
    config = spec.load_dict(a.config)
    try:
        wf = walkforward.run(config, grid, lake, store, a.d0, a.d1, trials, a.train, a.test, a.step, a.embargo, a.objective, a.baseline, a.seed,
                             a.max_trials, a.final, a.min_trades, a.min_days, log=say, search=a.search, space=_space(a.space),
                             opt_trials=a.opt_trials)
    except testset.Sealed as exc:
        say(f"refused: {exc}")
        return 4
    except (ValueError, KeyError) as exc:
        say(f"walk-forward refused: {exc}")
        return 2
    import pandas as pd
    st = spec.from_dict(config)
    extra = {"walk_forward": {"run_id": wf["run_id"], "settings": wf["settings"], "windows": wf["windows"]},
             "random_baseline": wf["random_baseline"], "deflated_sharpe": wf["deflated_sharpe"], "gate": wf["gate"]}
    man = manifest.build(st, a.d0, a.d1, lake, store, a.config, {"walk_forward": wf["settings"], "trials": str(trials)})
    folder = report.write(wf["result"], Path(a.out) / f"wf-{st.name}-{a.d0}-{a.d1}", extra, man)
    pd.json_normalize(wf["windows"]).to_csv(folder / "windows.csv", index=False)
    print(json.dumps({"oos": wf["oos"], **extra}, indent=1, default=str))
    g = wf["gate"]
    say(("PROMOTABLE: " if g["promotable"] else "NOT PROMOTABLE: ") + ("; ".join(g["reasons"]) or "every check passed")
        + f" (validation windows: {len(wf['windows'])}; the test set is still sealed)" * (not a.final))
    if g.get("evidence", {}).get("paper_only"):
        say(f"PAPER-ONLY: {g['evidence']['reason']}")
    say(f"written: {folder}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
