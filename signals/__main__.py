"""
Signal runner (SCRUM-146).

  python -m signals list [--family F]
  python -m signals run --lake LAKE --root STORE --underlying NIFTY --from 2022-11-01 --to 2026-11-12 [--ids a,b] [--family F]
                        [--no-chain-store] [--no-live]
  python -m signals validate-iv --lake LAKE --root STORE --underlying NIFTY --from 2026-11-03 --to 2026-11-10
  python -m signals report day-night --root STORE --underlying NIFTY
  python -m signals smoke [--root STORE]           # the whole catalogue on the synthetic market (no lake needed)
  python -m signals nightly [--lake L] [--root STORE] [--date D]   # cron: every signal for the newest closed session
  python -m signals coverage [--root STORE]        # per signal: rows, days, missing days, days per era
  python -m signals compact [--root STORE] [--date D | --all]   # cron 10:20 UTC: a day's small live files into one (independent of the nightly replay)
  python -m signals health [--lake L] [--date D]   # inputs of every signal present for the day (exit 1 on a failure)

`run` works in two passes so four years of option minutes never sit in memory at once:
  pass 1, month by month: the option chain (with CHAIN_WARMUP days before the month for signals that look back over sessions), the
          per-minute ATM table, and every signal that reads the chain or the ticks; written to the store, the ATM table under derived/atm
  pass 2, the whole range at once: index, VIX, futures, participant and event data (small), the ATM table read back from the store, and
          the pass-1 outputs injected, for every other signal
Every run is appended to STORE/trials.jsonl.  LAKE may be the production lake or a research snapshot (python -m research.snapshot); the
runner only reads it.  STORE must be outside the lake.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from signals import catalogue
from signals.framework import REGISTRY, Context, log_trial, read_output, specs, write_output

PASS1_INPUTS = {"chain", "ticks_fo", "fills"}
CHAIN_WARMUP = {"option_volume": 35, "spread_gate": 35, "oi_quadrant": 5, "day_night_returns": 5, "pin_test": 1, "volume_burst": 30}
DEFAULT_WARMUP = 3
INDEX_HISTORY_FROM = date(2022, 1, 3)
PASS2_LOOKBACK_DAYS = 400       # ATM history read back for pass 2, so trailing windows (z-scores, vol-of-vol) are full on a one-day run
# Constituent minutes read back for pass 2 (SCRUM-284: read from INDEX_HISTORY_FROM with the index, they were ~6.4 M BANKNIFTY rows, and
# the nightly failed out of memory every night from 17 Nov 2026).  Their only readers, basket_fair_value, constituent_flow,
# expiry_inverted_v and implied_corr_proxy, look back at most 20 sessions after a shift(1) or a diff, plus the previous close: 22 sessions.
# None has an expanding window, an ewm or "since the start" logic.  60 calendar days is about 40 NSE sessions: room for holidays and for
# up to ~18 sessions with no constituent minutes in the window.  Only more missing sessions than that would change a value (the windows
# count rows, so the long read would reach further back).  The index keeps its history from INDEX_HISTORY_FROM.
STOCKS_LOOKBACK_DAYS = 60
UNDERLYINGS = ("NIFTY", "BANKNIFTY")


def is_pass1(sid: str) -> bool:
    return bool(set(REGISTRY[sid][0].inputs) & PASS1_INPUTS)


def months(d0: date, d1: date) -> list[tuple[date, date]]:
    out, a = [], date(d0.year, d0.month, 1)
    while a <= d1:
        b = date(a.year + (a.month // 12), a.month % 12 + 1, 1) - timedelta(days=1)
        out.append((max(a, d0), min(b, d1)))
        a = b + timedelta(days=1)
    return out


def _within(df: pd.DataFrame, key: str, a: date, b: date) -> pd.DataFrame:
    if df is None or not len(df):
        return df
    d = pd.to_datetime(df[key]).dt.date
    return df[(d >= a) & (d <= b)]


def _write_derived(root: Path, name: str, underlying: str, df: pd.DataFrame) -> int:
    if df is None or not len(df):
        return 0
    days = pd.to_datetime(df["ts"]).dt.date
    for d, part in df.groupby(days):
        folder = Path(root) / "derived" / name / f"underlying={underlying}" / f"date={d}"
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / "part.parquet.tmp"
        part.to_parquet(tmp, index=False)
        tmp.replace(folder / "part.parquet")
    return len(df)


def _read_derived(root: Path, name: str, underlying: str, d0: date, d1: date) -> pd.DataFrame:
    base = Path(root) / "derived" / name / f"underlying={underlying}"
    files = [f for f in sorted(base.glob("date=*/part.parquet")) if d0 <= date.fromisoformat(f.parent.name[5:]) <= d1]
    return pd.concat([pd.read_parquet(f) for f in files], ignore_index=True) if files else pd.DataFrame()


CANDLE_LAYER = "intraday/source=candles/bucket=1m"
SHARED = ("contract_table", "spot", "vix", "futures", "fut_front", "expiries", "eras", "chain", "smile", "atm", "daily", "tod")


def every_bucket_ids(ids: Optional[list[str]] = None) -> list[str]:
    """Snapshot signals that can be computed at every 1-minute bar from candles (option, future and index minutes): every
    non-live-only signal on the snapshot grid.  Live-only ones need quotes, vendor Greeks or the 5-level book (ticks, from 2026-11-03);
    signals already on the 1-minute grid have per-minute history in the normal run."""
    return [s.id for s in specs() if s.grid == "snap" and s.kind == "signal" and not s.live_only and (not ids or s.id in ids)]


def run_every_bucket(lake: Path, root: Path, underlying: str, d0: date, d1: date, ids: Optional[list[str]] = None,
                     log=print) -> dict:
    """Per-minute history of the snapshot signals from 1-minute candles (the batch history keeps them at 09:20, 12:00 and 15:15 only),
    month by month, into <store>/signals/<id>/v<n>/intraday/source=candles/bucket=1m/.  Resumable by month (a rerun rewrites the
    days it covers).  The live era's tick-based per-bucket rows are a different layer (intraday/bucket=...), never mixed with these."""
    from signals.lakeio import load_raw
    lake, root = Path(lake).resolve(), Path(root).resolve()
    if root == lake or lake in root.parents:
        raise SystemExit("the store must be outside the lake")
    chosen = every_bucket_ids(ids)
    stats: dict[str, int] = {}
    warm = max([CHAIN_WARMUP.get(s, DEFAULT_WARMUP) for s in chosen] + [DEFAULT_WARMUP])
    # the daily realised measures, HAR forecasts and time-of-day profile need years of index minutes (as pass 2 of the normal run);
    # every row is known at a close before the day it is used on, so computing them once on the whole range is point in time
    long = load_raw(lake, underlying, min(d0, INDEX_HISTORY_FROM), d1, option_from=d1 + timedelta(days=1), ticks=False)
    lc = Context(underlying, long)
    anchors = {"daily": lc.get("daily"), "tod": lc.get("tod")}
    del long, lc
    for a, b in months(d0, d1):
        raw = load_raw(lake, underlying, a - timedelta(days=warm + 10), b, option_from=a - timedelta(days=warm), ticks=False)
        if raw["opt_1m"] is None or not len(raw["opt_1m"]):
            log(f"every bucket {underlying} {a}..{b}: no option minutes, skipped")
            continue
        base = Context(underlying, raw, cache=dict(anchors))
        cache = {k: base.get(k) for k in SHARED}                      # the chain is built once per month, shared by every signal
        ctx = Context(underlying, raw, snaps="all", cache=cache)
        for sid in chosen:
            spec = REGISTRY[sid][0]
            try:
                out = _within(ctx.compute(sid), "date", a, b)
            except Exception as exc:                                  # noqa: BLE001 -- one signal must not stop the month
                log(f"every bucket {underlying} {a}..{b} {sid} failed: {exc!r}")
                continue
            if out is not None and len(out) and "ts" not in out.columns:
                out = out.assign(ts=pd.to_datetime(out["known_at"]) - pd.Timedelta(minutes=1))
            stats[sid] = stats.get(sid, 0) + write_output(root, spec, out, layer=CANDLE_LAYER)
        log(f"every bucket {underlying} {a}..{b}: {sum(stats.values()):,} rows so far")
    for sid in chosen:
        log_trial(root, REGISTRY[sid][0], underlying, d0, d1, stats.get(sid, 0), {"layer": CANDLE_LAYER})
    return stats


def run(lake: Path, root: Path, underlying: str, d0: date, d1: date, ids: Optional[list[str]] = None, family: Optional[str] = None,
        chain_store: bool = True, live: bool = True, provenance: Optional[dict] = None, log=print) -> dict:
    from signals.lakeio import load_raw
    lake, root = Path(lake).resolve(), Path(root).resolve()
    if root == lake or lake in root.parents:
        raise SystemExit("the store must be outside the lake")
    chosen = [s.id for s in specs(family=family) if (not ids or s.id in ids)]
    if not live:
        chosen = [s for s in chosen if not REGISTRY[s][0].live_only]
    p1 = [s for s in chosen if is_pass1(s)]
    p2 = [s for s in chosen if not is_pass1(s)]
    stats: dict[str, int] = {}
    warm = max([CHAIN_WARMUP.get(s, DEFAULT_WARMUP) for s in p1] + [DEFAULT_WARMUP])
    for a, b in months(d0, d1):
        raw = load_raw(lake, underlying, a - timedelta(days=warm + 10), b, option_from=a - timedelta(days=warm), ticks=live)
        ctx = Context(underlying, raw)
        if raw["opt_1m"] is not None and len(raw["opt_1m"]):
            if chain_store:
                _write_derived(root, "option_chain", underlying, _within(ctx.get("chain"), "ts", a, b))
            _write_derived(root, "atm", underlying, _within(ctx.get("atm"), "ts", a, b))
        for sid in p1:
            spec = REGISTRY[sid][0]
            key = "ts" if spec.grid == "1m" else "date"
            out = _within(ctx.compute(sid), key, a, b)
            n = write_output(root, spec, out)
            stats[sid] = stats.get(sid, 0) + n
        log(f"pass 1 {underlying} {a}..{b}: {sum(stats.values()):,} rows so far")
    stocks_from = d0 - timedelta(days=STOCKS_LOOKBACK_DAYS)
    raw = load_raw(lake, underlying, min(d0, INDEX_HISTORY_FROM), d1, option_from=d1 + timedelta(days=1), ticks=False, stocks_from=stocks_from)
    log(f"pass 2 {underlying}: {len(raw['index_1m']):,} index minutes, {len(raw['stocks_1m']):,} constituent minutes from {stocks_from}")
    atm = _read_derived(root, "atm", underlying, d0 - timedelta(days=PASS2_LOOKBACK_DAYS), d1)
    injected = {s.id: read_output(root, s.id, underlying) for s in specs() if is_pass1(s.id)}
    ctx = Context(underlying, raw, cache={"atm": atm} if len(atm) else {"atm": pd.DataFrame()}, signals={k: v for k, v in injected.items() if len(v)})
    for sid in p2:
        spec = REGISTRY[sid][0]
        key = "ts" if spec.grid == "1m" else "date"
        out = _within(ctx.compute(sid), key, d0, d1)
        stats[sid] = write_output(root, spec, out)
    for sid in chosen:
        log_trial(root, REGISTRY[sid][0], underlying, d0, d1, stats.get(sid, 0), provenance)
    log(f"pass 2 {underlying}: {len(p2)} signals; total {sum(stats.values()):,} rows")
    return stats


def default_lake() -> Path:
    """The latest research snapshot when one exists (read-only, closed files only), else the production lake."""
    from data_layer.lake import LAKE_DIR
    try:
        from research.snapshot import DEFAULT_ROOT
        latest = DEFAULT_ROOT / "snapshots" / "latest"
        if (latest / "manifest.json").exists():
            return latest.resolve()
    except Exception:                                                       # noqa: BLE001
        pass
    return Path(LAKE_DIR)


def default_store() -> Path:
    import os
    if os.environ.get("JARVIS_SIGNAL_STORE"):
        return Path(os.environ["JARVIS_SIGNAL_STORE"])
    from research.snapshot import DEFAULT_ROOT
    return DEFAULT_ROOT / "store"


def newest_tick_day(lake: Path) -> Optional[date]:
    """The newest day with a compacted tick file (the session is over and the feed has written ticks.parquet), in either segment."""
    days = set()
    for f in Path(lake).glob("ticks/segment=*/date=*/ticks.parquet"):
        try:
            days.add(date.fromisoformat(f.parent.name.split("=", 1)[1]))
        except ValueError:
            continue
    return max(days) if days else None


def underlying_job(lake: Path, root: Path, underlying: str, bars_day: Optional[date], tick_day: Optional[date], prov: dict,
                   log=print) -> dict:
    """One underlying's nightly work: the batch signals of `bars_day`, then the live era's replay of `tick_day`.  A failed batch step is
    reported in "error" (the replay still runs: it does not depend on it); a failed replay in "replay_error"."""
    from signals import cadence as cadence_mod
    from signals.live_runner import live_signal_ids, replay_day
    from signals.engine import core as engine_core
    res = {"rows": 0, "intraday_rows": 0, "error": None, "replay_error": None}
    if bars_day:
        try:
            # live=False: no tick files are loaded here (the live-only signals come from the engine replay below; loading the day's
            # ticks into pandas took 13 GB and was killed on 16 Nov 2026)
            res["rows"] = sum(run(lake, root, underlying, bars_day, bars_day, live=False, provenance=prov, log=log).values())
        except Exception as exc:                # noqa: BLE001 -- MemoryError included: reported, and the nightly exits non-zero
            res["error"] = f"batch signals {bars_day} raised {exc!r}"
            log(f"nightly: {underlying} {res['error']}")
    if not tick_day:
        return res
    cad = cadence_mod.load(live_signal_ids())
    if engine_core.engine_kind() == "operators":    # the live era, replayed by the live engine's own code (engine v2: all cadences at once)
        try:
            res["intraday_rows"] += engine_core.replay_day(lake, root, underlying, tick_day, cad, log=log)
            log(f"nightly: replay {underlying} {tick_day} done, {res['intraday_rows']:,} rows")
        except Exception as exc:                # noqa: BLE001 -- the daily signals above are already written
            res["replay_error"] = repr(exc)
            log(f"intraday replay {underlying} {tick_day} failed: {exc!r}")
        return res
    for c, ids in cadence_mod.groups(cad).items():  # the first engine: each cadence group replayed by the runner
        try:
            res["intraday_rows"] += replay_day(lake, root, underlying, tick_day, bucket=c, ids=ids)
        except Exception as exc:                # noqa: BLE001 -- the daily signals above are already written
            res["replay_error"] = repr(exc)
            log(f"intraday replay {underlying} {tick_day} {c} failed: {exc!r}")
    return res


def _child_main(job, kwargs: dict, cap_mb: Optional[int], conn) -> None:
    """The body of an underlying's child process: the same address-space cap as the parent, then `job`; its result (or the error) goes
    back on `conn`.  Its output goes to the inherited stdout, so to the nightly's log."""
    import resource
    import traceback
    code = 0
    try:
        if cap_mb:
            resource.setrlimit(resource.RLIMIT_AS, (cap_mb * 1024 * 1024, resource.getrlimit(resource.RLIMIT_AS)[1]))
        res = job(**kwargs, log=lambda *x: print(*x, flush=True))
        conn.send({"ok": True, "result": res})
    except BaseException as exc:                # noqa: BLE001 -- whatever happened, the parent must hear of it
        traceback.print_exc()
        code = 1
        try:
            conn.send({"ok": False, "error": repr(exc)})
        except Exception:                       # noqa: BLE001 -- out of memory even for this: the exit code still tells
            pass
    finally:
        conn.close()
        sys.stdout.flush()
        sys.stderr.flush()
    if code:
        os._exit(code)


def _run_in_child(job, kwargs: dict, cap_mb: Optional[int], name: str) -> dict:
    """Run `job(**kwargs)` in a fresh process (spawn: nothing of this process's memory is inherited).  Returns its result, or a result
    with "error" when it raised or died (a MemoryError, the kernel's OOM handling, a signal)."""
    import multiprocessing as mp
    ctx = mp.get_context("spawn")
    recv, send = ctx.Pipe(duplex=False)
    p = ctx.Process(target=_child_main, args=(job, kwargs, cap_mb, send), name=name)
    p.start()
    send.close()                                # only the child holds the write end: recv() sees EOF if it dies before it answers
    msg = None
    try:
        msg = recv.recv()
    except EOFError:
        pass
    finally:
        recv.close()
    p.join()
    if msg and msg.get("ok") and p.exitcode == 0:
        return msg["result"]
    if msg and not msg.get("ok"):
        why = f"raised {msg['error']}"
    elif p.exitcode is not None and p.exitcode < 0:
        import signal as _signal
        why = f"child died of signal {_signal.Signals(-p.exitcode).name}"
    else:
        why = f"child exited with code {p.exitcode}"
    return {"rows": 0, "intraday_rows": 0, "error": why, "replay_error": None}


def is_session_day(lake: Path, day: date) -> bool:
    """A day the lake has 1-minute bars for (as signals.health.latest_day): a session, on which the batch must write rows."""
    from signals.lakeio import _day_files
    return bool(_day_files(Path(lake) / "bars" / "interval=1m", day, day))


def nightly(lake: Path, root: Path, day: Optional[date] = None, underlyings=UNDERLYINGS, log=print, isolate: bool = True,
            cap_mb: Optional[int] = None, job=None) -> dict:
    """Compute every signal for the newest closed session (or `day`) for each underlying.  Idempotent: a rerun rewrites that day.

    SCRUM-284: each underlying runs in a process of its own (`isolate`; spawn, under the address-space cap `cap_mb`), so BANKNIFTY starts
    with fresh memory, and one underlying's exception, MemoryError or death stops neither the other nor the live-table cleanup.
    "failures" names each underlying whose batch step raised, whose process died, or that wrote no daily rows on a session day;
    `python -m signals nightly` exits non-zero when there is any.  `job` replaces underlying_job (tests)."""
    from signals.health import latest_day
    job = job or underlying_job
    bars_day = day or latest_day(lake)               # the newest session with 1-minute bars: the daily (batch) signals
    tick_day = day or newest_tick_day(lake) or bars_day   # the newest closed tick day: the live era's replay and the live table
    if bars_day is None and tick_day is None:
        raise SystemExit("no 1-minute bars in the lake")
    day = bars_day or tick_day
    log(f"nightly: batch signals for {bars_day}, live-era replay and live table for {tick_day}")
    if tick_day:                                 # the day's index, VIX and futures minutes from our own ticks (the vendor's candles of it arrive the next day)
        try:
            from data_layer.bars_from_ticks import build_day
            build_day(lake, tick_day, log=log)
        except Exception as exc:                 # noqa: BLE001 -- the replay and the batch signals do not depend on it
            log(f"bars from ticks {tick_day} failed: {exc!r}")
    prov = {}
    if (Path(lake) / "manifest.json").exists():
        from research.access import provenance_of
        prov = provenance_of(Path(lake))
    session = bool(bars_day) and is_session_day(lake, bars_day)
    out, intraday, failures, replay_errors = {}, {}, {}, {}
    for u in underlyings:
        kwargs = {"lake": lake, "root": root, "underlying": u, "bars_day": bars_day, "tick_day": tick_day, "prov": prov}
        if isolate:
            log(f"nightly: {u} in a process of its own")
            res = _run_in_child(job, kwargs, cap_mb, f"nightly-{u}")
        else:
            try:
                res = job(**kwargs, log=log)
            except Exception as exc:             # noqa: BLE001 -- as a dead child: reported, the others still run
                res = {"rows": 0, "intraday_rows": 0, "error": f"raised {exc!r}", "replay_error": None}
        out[u], intraday[u] = res.get("rows", 0), res.get("intraday_rows", 0)
        if res.get("replay_error"):
            replay_errors[u] = res["replay_error"]
        if res.get("error"):
            failures[u] = res["error"]
        elif session and not out[u]:
            failures[u] = f"wrote 0 daily rows for the session {bars_day}"
        if u in failures:
            log(f"nightly: failed {u}: {failures[u]}")
    from signals import retention                # the day's live table: compare with the history, compact, remove old days
    live = retention.nightly(root, tick_day or day, log=log)
    return {"day": str(day), "tick_day": str(tick_day), "rows": out, "intraday_rows": intraday, "live_table": live,
            "failures": failures, "replay_errors": replay_errors}


def coverage(root: Path, underlyings=UNDERLYINGS) -> pd.DataFrame:
    """Per signal and underlying: rows, first and last day, days present, trading days missing between them (against the sessions
    of `expiry_last_hour`, which has one row per session), and days per era."""
    from signals.options.core import era_of
    rows = []
    for u in underlyings:
        sessions = read_output(root, "expiry_last_hour", u)
        cal = sorted(set(pd.to_datetime(sessions["date"]).dt.date)) if len(sessions) else []
        for s in specs():
            df = read_output(root, s.id, u)
            key = "ts" if s.grid == "1m" else "date"
            if not len(df):
                rows.append({"underlying": u, "signal": s.id, "family": s.family, "kind": s.kind, "live_only": s.live_only, "rows": 0})
                continue
            days = sorted(set(pd.to_datetime(df[key]).dt.date))
            span = [d for d in cal if days[0] <= d <= days[-1]]
            missing = [d for d in span if d not in set(days)]
            eras = pd.Series([era_of(d) for d in days]).value_counts().to_dict()
            rows.append({"underlying": u, "signal": s.id, "family": s.family, "kind": s.kind, "live_only": s.live_only, "rows": len(df),
                         "first": days[0], "last": days[-1], "days": len(days), "missing_days": len(missing),
                         "min_sample": s.min_sample, "below_min_sample": s.live_only and len(days) < s.min_sample,
                         **{f"days_{k}": v for k, v in eras.items()}})
    return pd.DataFrame(rows)


IV_GATE_DAYS = 8                     # live sessions the IV gate compares (JARVIS_IV_GATE_DAYS), newest first


def has_option_candles(lake: Path, underlying: str, day: date) -> bool:
    """Whether the vendor's 1-minute candles (lake/bars) hold any option of `underlying` on `day`.  Option candles come only from the
    expired-contract backfill (bars_from_ticks builds index, VIX and futures bars), so the newest tick days usually have none."""
    import duckdb
    from signals.lakeio import _day_files, _q
    files = _day_files(Path(lake) / "bars" / "interval=1m", day, day)
    if not files:
        return False
    sql = f"SELECT 1 FROM read_parquet({_q(files)}, union_by_name=true) WHERE regexp_matches(symbol, ?) LIMIT 1"
    return duckdb.connect().execute(sql, [f"^{underlying}_[0-9.]+_(CE|PE)_"]).fetchone() is not None


def gate_days(lake: Path, d0: date, d1: date, n: Optional[int] = None, underlying: Optional[str] = None) -> list[date]:
    """The newest `n` days in [d0, d1] with tick files, newest first; with `underlying`, only days that also have its option candles
    (SCRUM-258: the 8 newest tick days had none on 6 Dec 2026, and the gate compared nothing)."""
    import os
    from data_layer.tick_store import tick_days
    n = n or int(os.getenv("JARVIS_IV_GATE_DAYS") or IV_GATE_DAYS)
    days = sorted((date.fromisoformat(d) for d in tick_days(Path(lake))), reverse=True)
    out = []
    for d in days:
        if len(out) >= n:
            break
        if d0 <= d <= d1 and (underlying is None or has_option_candles(lake, underlying, d)):
            out.append(d)
    return out


GATE_BAND = 0.06                     # strikes kept: the session's futures low - 6 % to high + 6 % (compare_chains keeps |k| <= 2 %)


def iv_rows_of_day(lake: Path, underlying: str, day: date) -> pd.DataFrame:
    """The IV comparison of one session (SCRUM-257: a session of NIFTY F&O ticks is ~10 M rows; held in pandas and copied by the tick
    providers it took the backfill past its 6 GB cap on 6 Dec 2026, before it saved a month).

    The candles are read once (no ticks, no stock minutes).  Then ONE EXPIRY AT A TIME, for the options whose strike lies within
    GATE_BAND of the session's futures range: DuckDB reduces their ticks to one row per (minute, option) (lakeio.read_option_minutes,
    the rows chain_live builds), and the same chain builder runs on them.  Exact: build_chain works per (ts, expiry) on the index-minute
    grid (forward by put-call parity on the most at-the-money pairs, IV, Greeks), and only |k| <= 2 % is compared, far inside the band."""
    import duckdb
    from signals.lakeio import load_raw, read_option_minutes
    from signals.options.live import chain_of_minutes
    from signals.options.validate import compare_chains
    raw = load_raw(lake, underlying, day - timedelta(days=5), day, option_from=day, ticks=False, stocks=False)
    ct = raw["contracts"]
    opts = ct[ct["instrument_type"].isin(["CE", "PE"]) & (ct["expiry"] >= day)]
    ref = raw["fut_1m"] if len(raw["fut_1m"]) else raw["index_1m"]
    ref = ref[pd.to_datetime(ref["ts"]).dt.date == day]
    if len(ref):
        lo, hi = float(ref["low"].min()) * (1 - GATE_BAND), float(ref["high"].max()) * (1 + GATE_BAND)
        opts = opts[opts["strike"].between(lo, hi)]
    con = duckdb.connect()
    parts = []
    for _, g in opts.groupby("expiry", sort=True):
        syms = sorted(g["symbol"])
        part = dict(raw)
        part["opt_1m"] = raw["opt_1m"][raw["opt_1m"]["symbol"].isin(syms)]
        ctx = Context(underlying, part)
        m = compare_chains(ctx.get("chain"), chain_of_minutes(ctx, read_option_minutes(lake, day, syms, con)))
        if len(m):
            parts.append(m)
        del part, ctx
    con.close()
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def validate_iv(lake: Path, root: Path, underlying: str, d0: date, d1: date, max_days: Optional[int] = None) -> dict:
    """Our candle IV against Upstox's IV on the live sessions, ONE SESSION AT A TIME (SCRUM-255: loading every F&O tick of the tick era
    at once took 14.7 GB and the kernel killed the backfill on 6 Dec 2026) and one expiry at a time within it (SCRUM-257).  Only the
    small comparison frames are kept; the gate is taken over the newest `max_days` sessions together."""
    import gc
    from signals.options.validate import gate
    days = gate_days(lake, d0, d1, max_days, underlying)
    parts = []
    for day in days:
        m = iv_rows_of_day(lake, underlying, day)
        if len(m):
            parts.append(m)
        del m
        gc.collect()
    res = gate(pd.concat(parts, ignore_index=True) if parts else pd.DataFrame())
    if not days:
        res["reason"] = (f"no session from {d0} to {d1} has both ticks and option candles of {underlying} "
                         "(option candles come from the expired-contract backfill)")
    res.update(underlying=underlying, first=str(d0), last=str(d1), days=[str(d) for d in days])
    out = Path(root) / "reports" / f"iv_gate_{underlying}_{d0}_{d1}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=1, default=str))
    return res


def smoke(root: Optional[Path] = None) -> dict:
    """Every signal on the synthetic market; returns {id: rows}.  Writes to `root` when given."""
    from signals.synthetic import make_raw
    ctx = Context("NIFTY", make_raw())
    out = {}
    for s in specs():
        df = ctx.compute(s.id)
        out[s.id] = len(df)
        if root:
            write_output(root, s, df)
    return out


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["backfill"]:                                      # its own options: python -m signals backfill --help
        from signals import backfill_job
        return backfill_job.main(args[1:])
    ap = argparse.ArgumentParser(prog="python -m signals", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("backfill", help="the history of every candle-based signal since 2022, resumable (plan | run | status)", add_help=False)
    ls = sub.add_parser("list")
    ls.add_argument("--family")
    for name in ("run", "validate-iv"):
        r = sub.add_parser(name)
        r.add_argument("--lake", type=Path, required=True)
        r.add_argument("--root", type=Path, required=True)
        r.add_argument("--underlying", choices=("NIFTY", "BANKNIFTY", "SENSEX"), required=True)
        r.add_argument("--from", dest="d0", type=date.fromisoformat, required=True)
        r.add_argument("--to", dest="d1", type=date.fromisoformat, required=True)
        if name == "run":
            r.add_argument("--ids", default="")
            r.add_argument("--family")
            r.add_argument("--no-chain-store", action="store_true")
            r.add_argument("--no-live", action="store_true")
            r.add_argument("--every-bucket", action="store_true",
                           help="instead: per-minute history of the snapshot signals from candles (layer intraday/source=candles/bucket=1m)")
    rp = sub.add_parser("report")
    rp.add_argument("what", choices=("day-night",))
    rp.add_argument("--root", type=Path, required=True)
    rp.add_argument("--underlying", required=True)
    sm = sub.add_parser("smoke")
    sm.add_argument("--root", type=Path)
    nt = sub.add_parser("nightly", help="every signal for the newest closed session (cron)")
    nt.add_argument("--lake", type=Path, default=None, help="default: the latest research snapshot, else the lake")
    nt.add_argument("--root", type=Path, default=None, help="default: $JARVIS_SIGNAL_STORE or <research root>/store")
    nt.add_argument("--date", type=date.fromisoformat)
    cp = sub.add_parser("compact", help="merge a day's small live files into one file (cron 10:20 UTC); --all: every uncompacted live day (not today's while it is written)")
    cp.add_argument("--root", type=Path, default=None, help="default: $JARVIS_SIGNAL_STORE or <research root>/store")
    cp.add_argument("--date", type=date.fromisoformat, default=None, help="default: today (UTC)")
    cp.add_argument("--all", action="store_true")
    an = sub.add_parser("anchors", help="save the pre-open anchors the live engines load at their start (cron, 03:30 UTC)")
    an.add_argument("--lake", type=Path, default=None)
    an.add_argument("--root", type=Path, default=None)
    an.add_argument("--underlying", default="NIFTY,BANKNIFTY")
    an.add_argument("--day", type=date.fromisoformat, default=None, help="default: today (UTC)")
    lv = sub.add_parser("live", help="compute the live signals during the session (cron, 03:44 UTC)")
    lv.add_argument("--lake", type=Path, default=None, help="default: the production lake (live ticks are not in snapshots)")
    lv.add_argument("--root", type=Path, default=None)
    lv.add_argument("--underlying", default="NIFTY,BANKNIFTY")
    lv.add_argument("--until", default="10:02", help="UTC time to stop (before the 10:05 compaction)")
    lv.add_argument("--cadences", default=None, help="compute only these cadences, e.g. 1s,10s or 1min (default all; JARVIS_SIGNAL_CADENCES): "
                    "the one-minute signals in a process of their own keep their 3-5 s close away from the 1 s signals")
    lt = sub.add_parser("latency", help="tick-to-trade latency per leg (p50 / p95 / p99) from logs/latency-<day>.jsonl")
    lt.add_argument("day")
    lt.add_argument("--logs", default="logs")
    fz = sub.add_parser("feasibility", help="cost of every live signal at 1 s, 10 s and 1 min on a synthetic 2,000-contract session")
    fz.add_argument("--contracts", type=int, default=2000)
    fz.add_argument("--minutes", type=int, default=30)
    fz.add_argument("--out", type=Path, default=None, help="also write the markdown report here")
    fz.add_argument("--engine", choices=["operators", "runner"], default="operators")
    cv = sub.add_parser("coverage")
    cv.add_argument("--root", type=Path, default=None)
    hl = sub.add_parser("health", add_help=False)
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "check-day":
        import argparse as _ap
        from data_layer.lake import LAKE_DIR
        from signals.engine.core import check_day
        p = _ap.ArgumentParser(prog="python -m signals check-day")
        p.add_argument("day")
        p.add_argument("--underlying", default="NIFTY")
        p.add_argument("--minutes", type=int, default=60)
        p.add_argument("--bucket", default="1min")
        p.add_argument("--lake", type=Path, default=None)
        x = p.parse_args(argv[1:])
        res = check_day(x.lake or LAKE_DIR, x.underlying, x.day, x.minutes, x.bucket)
        for k, v in res.items():
            print(f"{k:<24} {v}")
        bad = [k for k, v in res.items() if not (v == "ok" or str(v).startswith("no rows"))]
        print(f"{'OK' if not bad else 'DIFFERENCES'}: {len(res) - len(bad)} of {len(res)} signals agree")
        return 1 if bad else 0
    if argv and argv[0] == "watch":
        from signals.watch import main as watch_main
        return watch_main(argv[1:])
    if argv and argv[0] == "health":
        from signals.health import main as health_main
        return health_main(argv[1:])
    a = ap.parse_args(argv)
    if a.cmd == "nightly":
        from signals.live_runner import cap_memory
        mb = cap_memory(var="JARVIS_SIGNAL_NIGHTLY_MAX_MB", default=10240)        # a runaway job fails with MemoryError, never OOM-kills the feeds
        say = lambda *x: print(*x, flush=True)                                      # noqa: E731 -- a killed process must not lose its lines
        say(f"nightly: memory cap {mb} MB")
        res = nightly(a.lake or default_lake(), a.root or default_store(), a.date, log=say, cap_mb=mb)
        say(json.dumps(res, default=str))
        for u, why in res["failures"].items():                                      # last, so the Jobs tab's `written` line names it
            say(f"nightly: failed {u}: {why}")
        return 1 if res["failures"] else 0
    if a.cmd == "compact":
        from signals import retention
        store = a.root or default_store()
        days = None if a.all else [a.date or datetime.now(timezone.utc).date()]
        res = retention.compact_days(store, days, log=lambda *x: print(*x, flush=True))
        print(json.dumps(res), flush=True)
        return 1 if any(r.get("error") for r in res) else 0
    if a.cmd == "anchors":
        from signals.live_runner import cap_memory
        cap_memory(var="JARVIS_SIGNAL_NIGHTLY_MAX_MB", default=10240)
        from signals import anchors
        opts = (("--underlying", a.underlying), ("--day", a.day), ("--lake", a.lake), ("--root", a.root))
        return anchors.main([x for flag, v in opts if v is not None for x in (flag, str(v))])      # a flag only with its value: omitted options are dropped as pairs
    if a.cmd == "live":
        import logging
        from data_layer.lake import ENV_FILE, LAKE_DIR
        from signals import engine
        from signals.live_runner import cap_memory
        from dotenv import load_dotenv
        load_dotenv(ENV_FILE)         # as the feeds do: a setting the crontab lacks (JARVIS_TICK_BUS ...) still reaches the engine; the crontab's own values win
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
        mb = cap_memory()
        logging.getLogger("signals.engine").info("memory cap %d MB", mb)
        from signals.engine import core
        kind = core.engine_kind()                                   # JARVIS_SIGNAL_ENGINE: operators (default) or runner
        logging.getLogger("signals.engine").info("engine %s", kind)
        start = core.start if kind == "operators" else engine.start
        from datetime import datetime as _dt
        until = pd.Timestamp(_dt.combine(_dt.utcnow().date(), _dt.strptime(a.until, "%H:%M").time()))
        from signals import cadence as _cad
        only = _cad.parse_only(a.cadences)
        extra = {"cadences": only} if kind == "operators" else {}
        res = core.supervise(lambda: start(a.lake or LAKE_DIR, a.root or default_store(), a.underlying.split(","), a.until, **extra), until)
        print(json.dumps(res, default=str))
        return 0
    if a.cmd == "latency":
        from trading import latency
        rep = latency.report(Path(a.logs), a.day)
        print(rep.to_string(index=False) if len(rep) else f"no latency records in {latency.log_path(Path(a.logs), a.day)}")
        return 0
    if a.cmd == "feasibility":
        from signals import feasibility
        md = feasibility.to_markdown(feasibility.report(a.contracts, a.minutes, engine=a.engine))
        print(md)
        if a.out:
            Path(a.out).write_text(md)
        return 0
    if a.cmd == "coverage":
        root = a.root or default_store()
        cov = coverage(root)
        out = Path(root) / "reports" / f"coverage_{date.today()}.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        cov.to_csv(out, index=False)
        print(cov.to_string(index=False))
        print(f"written {out}")
        return 0
    if a.cmd == "list":
        for s in specs(family=a.family):
            flags = ",".join(x for x in (s.kind if s.kind != "signal" else "", "live" if s.live_only else "") if x)
            print(f"{s.family:12} {s.id:26} v{s.version} {s.grid:6} {flags:12} {','.join(s.tickets):22} {s.doc.split(': ', 1)[0]}")
        return 0
    if a.cmd == "run":
        prov = {}
        snap = a.lake / "manifest.json"
        if snap.exists():
            from research.access import provenance_of
            prov = provenance_of(a.lake)
        if a.every_bucket:
            run_every_bucket(a.lake, a.root, a.underlying, a.d0, a.d1, [x for x in a.ids.split(",") if x] or None)
            return 0
        run(a.lake, a.root, a.underlying, a.d0, a.d1, [x for x in a.ids.split(",") if x] or None, a.family, not a.no_chain_store,
            not a.no_live, prov)
        return 0
    if a.cmd == "validate-iv":
        res = validate_iv(a.lake, a.root, a.underlying, a.d0, a.d1)
        print(json.dumps(res, indent=1, default=str))
        return 0 if res.get("pass") else 1
    if a.cmd == "report":
        from signals.options.holding import summarise_day_night
        print(summarise_day_night(read_output(a.root, "day_night_returns", a.underlying)).to_string(index=False))
        return 0
    if a.cmd == "smoke":
        res = smoke(a.root)
        for k, v in sorted(res.items()):
            print(f"{k:26} {v:8,}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
