"""
Signal repair job (SCRUM-362): fill the days that are missing from the live era's signal history.

  python -m signals repair status                         # the days to merge and to replay, per underlying; changes nothing
  python -m signals repair run [--until 20:00] [--underlying NIFTY,BANKNIFTY] [--from 2026-11-03] [--to DAY] [--retry]

From 2026-11-03 the history of the tick-based signals is what the nightly replays from the day's recorded ticks.  A night whose replay or
merge failed left a hole that nothing filled: the nightly only ever does the newest day.  For every session with a closed tick file,
from the oldest to yesterday, this job looks at the store:

  merge     the day's staging folder holds a replay that finished: only the merge is missing (minutes)
  replay    the day has no per-bucket history at all, or a staging folder whose replay did not finish: replay it, then merge (about an hour)
  (done)    the day has history and no staging folder: left alone, whatever signals it holds (some exist only near an expiry)

All merges come first: replaying a day starts by deleting that day's staging folder.  Replays go oldest first, because a day's time-of-day
baselines read the sessions before it.  Each replay and each merge runs in a process of its own, as in the nightly (SCRUM-361).

Safe to run unattended:
  * one index-day at a time, and none is started that could not end (EST_MINUTES) before --until, or before the weekday hours of the market
    session and the nightly (BUSY_UTC);
  * never beside the signal backfill (it holds the backfill's own lock, and waits up to BACKFILL_WAIT_MINUTES for a running one) or a
    running nightly (its lock), and not below --min-free-gb;
  * the store itself is the progress: stop it any time and run it again.  A day that failed MAX_ATTEMPTS times is reported and no longer
    tried, until --retry (<store>/repair/state.json);
  * exit code 0: finished, or stopped on time or memory (run it again); 1: a day failed; 3: refused to start.
When nothing is missing it is a quick no-op.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from signals.backfill_job import TICK_ERA, UNDERLYINGS, _now, free_gb
from signals.nightly_proc import merge_job, nightly_lock, run_in_child, underlying_job, wait_until

BUSY_UTC = (3 * 60 + 40, 14 * 60 + 15)       # minutes since midnight, weekdays: the session, then the nightly (12:15 to about 14:10)
UNTIL = "20:00"                              # the research agent (Saturday 20:10) and the evidence job (21:20) come after
EST_MINUTES = {"merge": 15, "replay": 75}    # measured: a replay and its merge take 50 to 55 minutes
MIN_FREE_GB = 6.0
BACKFILL_WAIT_MINUTES = 120                  # the backfill waits for the nightly itself (SCRUM-378); a repair that gave up at once would lose the day
MAX_ATTEMPTS = 2
SESSION_END = timedelta(hours=10)            # UTC: a finished replay has staged rows up to here


@dataclass(frozen=True)
class Task:
    kind: str                                # merge or replay
    underlying: str
    day: date

    @property
    def key(self) -> str:
        return f"{self.underlying} {self.day}"


@dataclass
class Result:
    code: int
    message: str
    done: int = 0


# ---------------------------------------------------------------------------------------------- what is missing
def sessions(lake: Path, d0: date, d1: date) -> list[date]:
    """The sessions of d0..d1 with a closed F&O tick file.  Holidays are left out: the feeds recorded a little on 10 and 24 Nov 2026."""
    from signals.history_coverage import _holidays
    closed = _holidays(Path(lake))
    out = []
    for f in (Path(lake) / "ticks" / "segment=fo").glob("date=*/ticks.parquet"):
        try:
            d = date.fromisoformat(f.parent.name.split("=", 1)[1])
        except ValueError:
            continue
        if d0 <= d <= d1 and d.weekday() < 5 and d not in closed:
            out.append(d)
    return sorted(out)


def replay_finished(staging: Path, day: date) -> bool:
    """Whether a staging folder holds a whole replay.  replay_day marks one that ended; the folders from before the mark (SCRUM-361 and
    earlier) count when their rows reach the end of the session."""
    import pandas as pd
    from signals.engine.core import REPLAY_ENDED
    if (staging / REPLAY_ENDED).exists():
        return True
    end = pd.Timestamp(day) + SESSION_END
    for layer in sorted(staging.glob("*--*")):
        files = sorted(layer.glob("part-*.parquet"), key=lambda f: int(f.stem.split("-")[1]))
        try:
            if files and pd.to_datetime(pd.read_parquet(files[-1], columns=["ts"])["ts"]).max() >= end:
                return True
        except Exception:                    # noqa: BLE001 -- a torn file: the replay died while writing it
            return False
    return False


def has_history(store: Path, underlying: str, day: date) -> bool:
    """Any tick-based per-bucket file of the day (the candle layer, source=candles, does not count)."""
    import signals.catalogue  # noqa: F401 -- registers every signal
    from signals.framework import REGISTRY
    for sid, (spec, _) in REGISTRY.items():
        base = Path(store) / "signals" / sid / f"v{spec.version}" / "intraday"
        if any((b / f"underlying={underlying}" / f"date={day}" / "part.parquet").exists() for b in base.glob("bucket=*")):
            return True
    return False


def find(lake: Path, store: Path, d0: date, d1: date, underlyings: Iterable[str] = UNDERLYINGS) -> list[Task]:
    """What is missing, in the order it is done: every merge, then the replays by day."""
    from signals.engine.core import staging_dir
    merges, replays = [], []
    for d in sessions(lake, d0, d1):
        for u in underlyings:
            staging = staging_dir(store, u, d)
            if staging.exists():
                (merges if replay_finished(staging, d) else replays).append((u, d))
            elif not has_history(store, u, d):
                replays.append((u, d))
    return [Task("merge", u, d) for u, d in merges] + [Task("replay", u, d) for u, d in replays]


# ---------------------------------------------------------------------------------------------- state: only the failures
def state_path(store: Path) -> Path:
    return Path(store) / "repair" / "state.json"


def load_state(store: Path) -> dict:
    try:
        return json.loads(state_path(store).read_text())
    except (OSError, ValueError):
        return {}


def save_state(store: Path, st: dict) -> None:
    p = state_path(store)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, indent=1))
    os.replace(tmp, p)


def given_up(st: dict, t: Task) -> bool:
    return st.get(t.key, {}).get("attempts", 0) >= MAX_ATTEMPTS


# ---------------------------------------------------------------------------------------------- when it may run
def no_time(now: datetime, minutes: float, deadline: datetime) -> Optional[str]:
    """Why a task of `minutes` may not start now, or None."""
    end = now + timedelta(minutes=minutes)
    if end > deadline:
        return f"a task of up to {minutes:g} minutes would not end before {deadline:%H:%M} UTC"
    d = now.date()
    while d <= end.date():
        midnight = datetime(d.year, d.month, d.day)
        if d.weekday() < 5 and now < midnight + timedelta(minutes=BUSY_UTC[1]) and end >= midnight + timedelta(minutes=BUSY_UTC[0]):
            return "it would run into the market session or the nightly (weekdays 03:40-14:15 UTC)"
        d += timedelta(days=1)
    return None


@contextmanager
def backfill_lock(store: Path):
    """The signal backfill's own lock: True when we hold it (then the backfill refuses to start), False when it is running."""
    p = Path(store) / "backfill" / "lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def backfill_running(store: Path) -> bool:
    with backfill_lock(store) as ours:
        return not ours


def do_task(t: Task, lake: Path, store: Path, cap_mb: Optional[int], child: Callable = run_in_child) -> tuple[int, Optional[str]]:
    """Run one task in processes of its own; returns (rows written, error)."""
    if t.kind == "replay":
        kwargs = {"lake": lake, "root": store, "underlying": t.underlying, "bars_day": None, "tick_day": t.day, "prov": {}}
        res = child(underlying_job, kwargs, cap_mb, f"repair-{t.underlying}")
        why = res.get("error") or res.get("replay_error")
        if why:
            return 0, f"replay: {why}"
        if not res.get("staged"):
            return 0, "replay: it gave no rows"
    res = child(merge_job, {"root": store, "underlying": t.underlying, "day": t.day}, cap_mb, f"repair-merge-{t.underlying}")
    if res.get("error"):
        return 0, f"merge: {res['error']}"
    return res.get("intraday_rows", 0), None


def run_job(lake: Path, store: Path, underlyings: Iterable[str] = UNDERLYINGS, d0: date = TICK_ERA, d1: Optional[date] = None,
            until: str = UNTIL, min_free_gb: float = MIN_FREE_GB, cap_mb: Optional[int] = None, retry: bool = False,
            now: Callable[[], datetime] = _now, memory: Callable[[], float] = free_gb, log: Callable = print, task: Callable = do_task,
            clock: Callable[[], float] = time.monotonic, wait_minutes: float = BACKFILL_WAIT_MINUTES,
            sleep: Callable[[float], None] = time.sleep) -> Result:
    lake, store = Path(lake).resolve(), Path(store).resolve()
    if store == lake or lake in store.parents:
        raise SystemExit("the store must be outside the lake")
    t0 = now()
    h, m = map(int, until.split(":"))
    deadline = t0.replace(hour=h, minute=m, second=0, microsecond=0)
    why = no_time(t0, 0, deadline)
    if why:
        return Result(3, f"refused: {why}")
    yesterday = t0.date() - timedelta(days=1)                             # today is the nightly's
    wait_until(lambda: not backfill_running(store), wait_minutes, "the signal backfill is running", log, sleep)
    with backfill_lock(store) as ours:
        if not ours:
            return Result(3, "refused: the signal backfill is running (or another repair)")
        st = load_state(store)
        if retry:
            st = {}
            save_state(store, st)
        tasks = find(lake, store, d0, min(d1 or yesterday, yesterday), underlyings)
        log(f"repair: {sum(t.kind == 'merge' for t in tasks)} day(s) to merge, {sum(t.kind == 'replay' for t in tasks)} to replay")
        done, stop = 0, ""
        for t in tasks:
            if given_up(st, t):
                continue
            stop = no_time(now(), EST_MINUTES[t.kind], deadline) or ""
            if not stop and memory() < min_free_gb:
                stop = f"free memory below {min_free_gb:g} GB"
            if stop:
                break
            with nightly_lock(store) as free:
                if not free:
                    stop = "the nightly is running"
                    break
                log(f"repair: {t.kind} {t.key}: start")
                c0 = clock()
                try:
                    rows, err = task(t, lake, store, cap_mb)
                except Exception as exc:                                  # noqa: BLE001 -- recorded; the other days go on
                    rows, err = 0, f"raised {exc!r}"
            took = f"{(clock() - c0) / 60:.0f} min"
            if err:
                n = st.get(t.key, {}).get("attempts", 0) + 1
                st[t.key] = {"attempts": n, "error": err[:300], "at": now().isoformat(timespec="seconds")}
                log(f"repair: failed {t.key} after {took}: {err}" + ("; not tried again without --retry" if n >= MAX_ATTEMPTS else ""))
            else:
                st.pop(t.key, None)
                done += 1
                log(f"repair: {t.kind} {t.key} done, {rows:,} rows, {took}")
            save_state(store, st)
        left = find(lake, store, d0, min(d1 or yesterday, yesterday), underlyings)
    bad = [t.key for t in left if t.key in st]
    msg = f"{done} index-day(s) done, {len(left)} left" + (f"; stopped: {stop}" if stop else "")
    msg += f"; failed: {', '.join(bad)}" if bad else ""
    return Result(1 if bad else 0, msg, done)


def status_text(lake: Path, store: Path, d0: date = TICK_ERA, today: Optional[date] = None) -> str:
    st = load_state(store)
    tasks = find(lake, store, d0, (today or _now().date()) - timedelta(days=1))
    out = [f"signal repair, store {store}"]
    for u in UNDERLYINGS:
        for kind in ("merge", "replay"):
            days = [t.day for t in tasks if t.underlying == u and t.kind == kind]
            out.append(f"{u:<10} to {kind:<7} {len(days):>3}" + (f": {', '.join(map(str, days))}" if days else ""))
    for t in tasks:
        if t.key in st:
            v = st[t.key]
            out.append(f"FAILED {t.key} ({v['attempts']}x, {v['at'][:16]}): {v['error']}" + ("; needs --retry" if given_up(st, t) else ""))
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------- command line
def main(argv: Optional[list[str]] = None) -> int:
    from data_layer.lake import LAKE_DIR
    from signals.__main__ import default_store
    ap = argparse.ArgumentParser(prog="python -m signals repair", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("status", "run"):
        p = sub.add_parser(name)
        p.add_argument("--lake", type=Path, default=None, help="default: the production lake (a past day's files are closed)")
        p.add_argument("--root", type=Path, default=None)
        p.add_argument("--from", dest="d0", type=date.fromisoformat, default=TICK_ERA)
        if name == "run":
            p.add_argument("--to", dest="d1", type=date.fromisoformat, default=None, help="default: yesterday")
            p.add_argument("--underlying", default=",".join(UNDERLYINGS))
            p.add_argument("--until", default=UNTIL, help="UTC; no day is started that could not end before it")
            p.add_argument("--min-free-gb", type=float, default=MIN_FREE_GB)
            p.add_argument("--retry", action="store_true", help="try the days again that failed too often")
    a = ap.parse_args(argv)
    lake, store = a.lake or Path(LAKE_DIR), a.root or default_store()
    if a.cmd == "status":
        print(status_text(lake, store, a.d0))
        return 0
    us = tuple(x.strip().upper() for x in a.underlying.split(",") if x.strip())
    if not us or any(u not in UNDERLYINGS for u in us):
        ap.error(f"underlying must be in {UNDERLYINGS}")
    cap = int(os.getenv("JARVIS_SIGNAL_NIGHTLY_MAX_MB") or 10240)          # each child's address space, as in the nightly
    stamp = lambda: f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}"      # noqa: E731
    res = run_job(lake, store, us, a.d0, a.d1, a.until, a.min_free_gb, cap, a.retry, log=lambda x: print(f"{stamp()} {x}", flush=True))
    print(f"{stamp()} signal repair: {res.message}")
    return res.code


if __name__ == "__main__":
    sys.exit(main())
