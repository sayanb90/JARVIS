"""
python -m backtester run --config backtester/examples/fut_noise_breakout.toml --from 2024-11-01 --to 2026-11-20 [--lake L] [--store S] [--out logs/backtests]
python -m backtester run ... [--baseline 20]        also: the random-entry baseline (0 to skip), cost sensitivity, breakdowns, data check, manifest
python -m backtester check --config C --from D --to D           only the data check: does every signal the strategy reads have values on every day?
python -m backtester sweep --config C --grid G.toml --from D --to D [--max-trials 50] [--trials PATH]
python -m backtester spreads [--underlying NIFTY] [--from 2026-11-03] [--to D]     half-spreads from the tick era's quotes, for `spread = "measured"`

`run` replays a strategy over history (SCRUM-217) and writes trades.csv, daily.csv, skipped.csv, summary.json, manifest.json and data_check.csv to
<out>/<name>-<from>-<to>/, then prints the summary.  The summary says whether the strategy beats random entries (SCRUM-221): read that first.
`sweep` backtests every combination of a small grid and appends each trial to the trial log (default <out>/trials.jsonl): the best of many tries
is in-sample, and the trial count is what later corrects for it.  Reads the lake and the signal store; writes only under --out.  Heavy over long
ranges: not between 03:40 and 10:05 UTC on a weekday.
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
    for x in (ck, sw):
        x.add_argument("--config", required=True)
        x.add_argument("--from", dest="d0", type=date.fromisoformat, required=True)
        x.add_argument("--to", dest="d1", type=date.fromisoformat, required=True)
        x.add_argument("--lake", default=None)
        x.add_argument("--store", default=None)
        x.add_argument("--out", default="logs/backtests")
        x.add_argument("--force", action="store_true")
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
    if not a.force and now.weekday() < 5 and (3 * 60 + 40) <= now.hour * 60 + now.minute < (10 * 60 + 5):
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
    if a.cmd == "sweep":
        import tomllib
        from backtester import sweep
        with open(a.grid, "rb") as fh:
            grid = tomllib.load(fh).get("grid", {})
        trials = Path(a.trials) if a.trials else Path(a.out) / "trials.jsonl"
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


if __name__ == "__main__":
    raise SystemExit(main())
