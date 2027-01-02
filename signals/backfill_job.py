"""
Signal history backfill job (SCRUM-214): every signal that 1-minute candles can produce, from 2022 to yesterday, resumable and safe to
leave on a schedule.

  python -m signals backfill plan                         # which signals can and cannot be backfilled, and why
  python -m signals backfill run [--underlying NIFTY,BANKNIFTY] [--from 2022-11-01] [--max-minutes 360]
  python -m signals backfill status                       # months done, failed and pending per underlying and layer
  python -m signals backfill run --redo --from 2024-11-01 [--to 2026-11-02] [--underlying BANKNIFTY] [--layers history]
                                    [--signals term_slope,event_variance]   # recompute finished months (SCRUM-294)

What it runs (both existing runners, `signals run` and `signals run --every-bucket`, one calendar month at a time):
  history   every signal that needs no ticks, at its own grid: 1-minute signals per minute, snapshot signals at 09:20 / 12:00 / 15:15,
            daily and expiry signals per session.  Signals that need the live feed (ticks, the 5-level book, vendor Greeks) are left out:
            they exist only from 2026-11-03 and the nightly job computes them.
  minute    the snapshot signals at every 1-minute bar from candles (layer intraday/source=candles/bucket=1m), up to 2026-11-02; from
            2026-11-03 the live engine's tick-based rows cover every bucket.
Months go oldest first on purpose: the daily signals (HAR forecast, 250-session percentiles, vol-of-vol) read the earlier months' output.

Safe to run unattended:
  * a gate first: our candle IV against Upstox's IV on the live sessions (`validate-iv`); an underlying that fails it is skipped and said so;
  * progress in <store>/backfill/state.json: a finished month is never redone, a failed one is retried, the newest (still open) month is
    redone each run; stop it any time and run it again;
  * one run at a time (a lock file), a time limit (--max-minutes), and it stops before the gate and between months when the free memory
    is below --min-free-gb or when the market session starts (heavy jobs never run 03:40-10:05 UTC on weekdays);
  * never beside a running nightly (its lock): it waits for it, up to NIGHTLY_WAIT_MINUTES, and keeps its own lock meanwhile so that the
    repair stays behind it; the time limit counts from the end of the wait (SCRUM-378);
  * a memory cap on the process itself (SCRUM-255, JARVIS_BACKFILL_MAX_RSS_GB, default 6): a watchdog thread stops the job (exit code 4,
    the reason in <store>/backfill/last_stop.json and in `status`) before the kernel's OOM killer does.  On 6 Dec 2026 the IV gate loaded
    a month of ticks, reached 14.7 GB in 3 minutes and was killed with nothing recorded;
  * --redo recomputes finished months in --from..--to (by underlying and layer, optionally only --signals): it marks them "queued" in
    state.json and runs them; a redo stopped by the time limit, memory or the session goes on at the next plain run, and a redone
    month is not redone again.  A month that ran before its inputs existed (participant files) needs this;
  * late option prices are picked up by themselves: the vendor serves an option's candles only after the contract has expired, so the open
    month runs without them.  Each month records how many expiries it had per day; when a day of the last LATE_DAYS has more now, its month
    and the ones after it (their averages look back) are queued for a redo.  Before this, a day was computed once, the morning after, and the
    signals from option prices stopped without a word: on 25 Dec 2026 NIFTY's ended on 1 Dec with prices in the lake to 15 Dec;
  * a failed month keeps the error and where in our code it was raised (state.json "where", `status`), and the log gets the full
    traceback; three failed months in a row stop that underlying only, the others go on (SCRUM-269);
  * exit code 0: finished or stopped on the time limit (run again); 1: a month failed; 3: refused to start (session hours, lock, nightly, memory);
    4: stopped by the memory cap.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import resource
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from signals.nightly_proc import nightly_running, wait_until

START_DEFAULT = date(2022, 11, 1)            # the history from candles starts here (the IV gate and the chain are built for this era)
TICK_ERA = date(2026, 11, 3)                 # from here the live engine's tick-based rows exist
SESSION_UTC = (3 * 60 + 40, 10 * 60 + 5)     # minutes since midnight UTC: no heavy job in this window on weekdays
UNDERLYINGS = ("NIFTY", "BANKNIFTY")
GATE_VALID_DAYS = 14
MAX_CONSECUTIVE_FAILURES = 3
NIGHTLY_WAIT_MINUTES = 90                    # the nightly (14:15 UTC) takes up to about 2:15 h (11 to 24 Dec 2026); this job starts at 16:00
EVENING_END_UTC = 21 * 60                    # weekdays: a run that starts before this ends by then; the evidence job (21:20) reads the history
LAYERS = ("history", "minute")
MAX_RSS_GB = 6.0                             # the job's own memory cap (JARVIS_BACKFILL_MAX_RSS_GB); the box has 16 GB, the feeds need 3-5
EXIT_MEMORY = 4
LATE_DAYS = 100                              # how far back option candles can still arrive: a monthly contract's start about two months before its expiry


# ---------------------------------------------------------------------------------------------- what can be backfilled
# live-only signals and the candle proxy that stands in for them in the history (None: there is none)
PROXY = {"signed_flow": "vol_demand_proxy", "opening_flow": "opening_flow_daily", "illiquidity": "amihud", "pin_full": "pin",
         "pcr_full": "pcr_near", "gex_full": "gex"}
NEEDS = {"ticks_fo": "tick prices, quotes and the 5-level book from the live feed (from 2026-11-03)",
         "participant": "NSE participant-wise OI files", "weights": "index constituent weights (history: today's snapshot only)",
         "events": "the scheduled-events file", "fills": "your own fills (paper trading)"}


def plan() -> pd.DataFrame:
    """One row per registered signal: can the history be built from 1-minute candles, how, and what stands in when it cannot."""
    import signals.catalogue  # noqa: F401 -- registers every signal
    from signals.framework import REGISTRY
    rows = []
    for sid, (s, _) in sorted(REGISTRY.items(), key=lambda kv: (kv[1][0].family, kv[0])):
        needs = [NEEDS[i] for i in s.inputs if i in NEEDS]
        if s.live_only:
            verdict, how = "no", "needs the live feed: " + "; ".join(needs or ["tick data"])
            if PROXY.get(sid):
                how += f" -> candle proxy: {PROXY[sid]}"
        elif s.kind == "label":
            verdict, how = "yes", "forward-looking outcome kept for research"
        elif s.grid == "1m":
            verdict, how = "yes", "per minute"
        elif s.grid == "snap":
            verdict, how = "yes", "at 09:20 / 12:00 / 15:15, and every minute from candles (minute layer)"
        else:
            verdict, how = "yes", f"per session ({s.grid})"
        partial = [n for n in needs if not s.live_only]
        if partial:
            verdict = "partly" if "weights" in " ".join(partial) else verdict
            how += "; also uses " + "; ".join(partial)
        rows.append({"signal": sid, "family": s.family, "grid": s.grid, "backfill": verdict, "how": how})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------------------------- state
def state_path(root: Path) -> Path:
    return Path(root) / "backfill" / "state.json"


def load_state(root: Path) -> dict:
    try:
        return json.loads(state_path(root).read_text())
    except (OSError, ValueError):
        return {}


def save_state(root: Path, st: dict) -> None:
    p = state_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, indent=1, default=str))
    os.replace(tmp, p)


def stop_path(root: Path) -> Path:
    return Path(root) / "backfill" / "last_stop.json"


def record_stop(root: Path, reason: str, at: Optional[datetime] = None) -> None:
    p = stop_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"at": (at or _now()).isoformat(timespec="seconds"), "reason": reason}))


def last_stop(root: Path) -> Optional[dict]:
    try:
        return json.loads(stop_path(root).read_text())
    except (OSError, ValueError):
        return None


def rss_gb() -> float:
    """This process's resident memory (VmRSS), in GB; 0 where /proc is not there."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def max_rss_gb() -> float:
    try:
        return float(os.getenv("JARVIS_BACKFILL_MAX_RSS_GB") or MAX_RSS_GB)
    except ValueError:
        return MAX_RSS_GB


class MemoryWatchdog:
    """Checks this process's memory every `interval` seconds; above `cap_gb` it calls `on_breach(reason)`, which by default logs the
    reason, records it (last_stop.json) and ends the process with exit code 4.  Ending the process from a thread is deliberate: the
    allocation that crosses the cap is usually inside one DuckDB or pandas call, so there is no point between months to stop at, and the
    alternative is the kernel killing it (and maybe something else) with nothing written."""

    def __init__(self, cap_gb: float, root: Optional[Path] = None, log: Callable = print, interval: float = 1.0,
                 rss: Callable[[], float] = rss_gb, on_breach: Optional[Callable[[str], None]] = None):
        self.cap_gb, self.root, self.log, self.interval, self.rss = cap_gb, root, log, interval, rss
        self.on_breach = on_breach or self._exit
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, name="backfill-memory-watchdog", daemon=True)

    def _exit(self, reason: str) -> None:
        try:
            self.log(reason)
            if self.root is not None:
                record_stop(self.root, reason)
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os._exit(EXIT_MEMORY)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            used = self.rss()
            if used > self.cap_gb:
                self.on_breach(f"stopped: memory cap reached ({used:.1f} GB used, cap {self.cap_gb:g} GB, JARVIS_BACKFILL_MAX_RSS_GB); "
                               "nothing after the last saved month was kept")
                return

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join(timeout=5)


REPO = Path(__file__).resolve().parents[1]


def where_failed(exc: BaseException, frames: int = 3) -> str:
    """The last `frames` lines of our own code in the traceback ("signals/options/basket.py:250 manipulation_flag"), innermost last.
    On 6 Dec 2026 the state file kept only "TypeError: int() argument must be ... not 'NAType'" for 2024-09..11, and finding the line
    took a separate diagnostic run on the VPS (SCRUM-269)."""
    ours = []
    for f in traceback.extract_tb(exc.__traceback__):
        try:
            rel = Path(f.filename).resolve().relative_to(REPO)
        except ValueError:
            continue
        if rel.parts and rel.parts[0] in (".venv", "venv"):
            continue
        ours.append(f"{rel}:{f.lineno} {f.name}")
    return " < ".join(reversed(ours[-frames:]))


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def in_session_hours(t: datetime) -> bool:
    minutes = t.hour * 60 + t.minute
    return t.weekday() < 5 and SESSION_UTC[0] <= minutes < SESSION_UTC[1]


def free_gb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        pass
    return float("inf")                                                   # unknown: do not block


def _months(d0: date, d1: date) -> list[tuple[date, date]]:
    from signals.__main__ import months
    return months(d0, d1)


# ---------------------------------------------------------------------------------------------- the runners
def _run_history(lake: Path, root: Path, underlying: str, a: date, b: date, ids: Optional[tuple] = None) -> dict:
    from signals.__main__ import run
    return run(lake, root, underlying, a, b, ids=list(ids) if ids else None, live=False,
               provenance={"job": "backfill", "layer": "history"}, log=lambda *_: None)


def _run_minute(lake: Path, root: Path, underlying: str, a: date, b: date, ids: Optional[tuple] = None) -> dict:
    from signals.__main__ import run_every_bucket
    return run_every_bucket(lake, root, underlying, a, b, ids=list(ids) if ids else None, log=lambda *_: None)


def queue_redo(st: dict, underlyings, layers, d0: date, d1: date, ids: Optional[tuple], at: str) -> list[str]:
    """Mark the finished months of d0..d1 as queued for a redo (SCRUM-294).  The old record is kept under "before"; a month already
    queued or not yet run is left as it is.  Returns "U layer YYYY-MM" for each month queued."""
    out = []
    for u in underlyings:
        ust = st.setdefault(u, {})
        for layer in layers:
            done = ust.setdefault(layer, {})
            for a, _ in _months(d0, d1):
                key = f"{a:%Y-%m}"
                prev = done.get(key)
                if not prev or not prev.get("ok"):
                    continue
                done[key] = {"ok": False, "queued": "redo", "ids": list(ids) if ids else None, "at": at,
                             "before": {k: prev[k] for k in ("rows", "signals", "through", "at", "options") if k in prev}}
                out.append(f"{u} {layer} {key}")
    return out


def _queued(v: dict) -> bool:
    return bool(v) and not v.get("ok") and v.get("queued") == "redo"


def option_expiries(lake: Path, underlying: str, d0: date, d1: date) -> dict[str, int]:
    """{day: how many expiries have option candles that day} from lake/bars, for the days that have any."""
    import duckdb
    from signals.lakeio import _day_files, _q
    out: dict[str, int] = {}
    con = duckdb.connect()
    con.execute("SET threads = 2")
    for f in _day_files(Path(lake) / "bars" / "interval=1m", d0, d1):
        day = Path(f).parent.name.split("=", 1)[1]
        n = con.execute(f"SELECT count(DISTINCT regexp_extract(symbol, '_(?:CE|PE)_(.+)$', 1)) FROM read_parquet({_q([f])}) "
                        "WHERE regexp_matches(symbol, ?)", [f"^{underlying}_[0-9.]+_(CE|PE)_"]).fetchone()[0]
        if n:
            out[day] = max(int(n), out.get(day, 0))
    return out


def late_month(done: dict, expiries: dict[str, int]) -> Optional[str]:
    """The first finished month with a day that has more option expiries now than when it was computed (a record without counts had none)."""
    for key in sorted(done):
        v = done[key]
        if not v.get("ok") or not v.get("through"):
            continue
        had = v.get("options") or {}
        if any(n > had.get(d, 0) for d, n in expiries.items() if d[:7] == key and d <= v["through"]):
            return key
    return None


def _gate(lake: Path, root: Path, underlying: str, d0: date, d1: date) -> dict:
    from signals.__main__ import validate_iv
    return validate_iv(lake, root, underlying, d0, d1)


@dataclass
class Result:
    code: int
    message: str
    chunks: int = 0
    rows: int = 0


def run_job(lake: Path, root: Path, underlyings=UNDERLYINGS, d0: date = START_DEFAULT, d1: Optional[date] = None, layers=LAYERS,
            max_minutes: float = 360, min_free_gb: float = 5.0, now: Callable[[], datetime] = _now, log: Callable = print,
            wait_minutes: float = NIGHTLY_WAIT_MINUTES, sleep: Callable[[float], None] = time.sleep,
            run_history: Callable = _run_history, run_minute: Callable = _run_minute, gate: Callable = _gate,
            memory: Callable = free_gb, session_check: bool = True, clock: Callable = time.monotonic,
            max_rss: Optional[float] = None, watchdog: bool = True, redo: Optional[tuple[date, date]] = None,
            ids: Optional[tuple] = None, options: Callable = option_expiries) -> Result:
    lake, root = Path(lake).resolve(), Path(root).resolve()
    if root == lake or lake in root.parents:
        raise SystemExit("the store must be outside the lake")
    t0 = now()
    if session_check and in_session_hours(t0):
        return Result(3, "refused: the market session is running (heavy jobs never run 03:40-10:05 UTC on weekdays); try again after 10:05 UTC")
    lockf = root / "backfill" / "lock"
    lockf.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lockf, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return Result(3, "refused: another backfill run holds the lock")
    # The lock is held during the wait, so that the repair (16:30 UTC) waits behind this run and does not go first (SCRUM-378).
    if not wait_until(lambda: not nightly_running(root), wait_minutes, "the nightly signals job is running", log, sleep):
        fh.close()
        return Result(3, f"refused: the nightly signals job was still running after {wait_minutes:g} minutes; the next run goes on from here")
    t0 = now()
    if session_check and in_session_hours(t0):
        fh.close()
        return Result(3, "refused: the market session started while this run waited for the nightly")
    if session_check and t0.weekday() < 5 and (left := EVENING_END_UTC - t0.hour * 60 - t0.minute) > 0:
        max_minutes = min(max_minutes, left)
    clock_yesterday = t0.date() - timedelta(days=1)
    yesterday = d1 or clock_yesterday                                     # --to bounds the months only
    start = clock()
    st = load_state(root)
    if redo:
        q = queue_redo(st, underlyings, layers, redo[0], redo[1], ids, t0.isoformat(timespec="seconds"))
        save_state(root, st)
        log(f"redo: {len(q)} month(s) queued" + (f" for {', '.join(ids)}" if ids else "") + (f": {q[0]} .. {q[-1]}" if q else ""))
    chunks = rows = 0
    stop = ""
    gave_up: dict[str, str] = {}                                          # underlying -> why the rest of its months were left for the next run
    dog = MemoryWatchdog(max_rss if max_rss is not None else max_rss_gb(), root, log) if watchdog else None
    if dog:
        dog.__enter__()
    try:
        for u in underlyings:
            ust = st.setdefault(u, {})
            g = ust.get("gate") or {}
            fresh = g.get("pass") and (t0 - datetime.fromisoformat(g["at"])).days < GATE_VALID_DAYS if g.get("at") else False
            if not fresh:
                if memory() < min_free_gb:
                    stop = f"free memory below {min_free_gb:g} GB before the IV gate of {u}"
                    break
                try:
                    # the gate compares the live sessions, TICK_ERA to yesterday by the clock, whatever --to is (SCRUM-276: with
                    # --to 2024-09-30 the window was 2026-11-03..2024-09-30, the gate failed and no month ran)
                    res = gate(lake, root, u, TICK_ERA, clock_yesterday)
                except Exception as exc:                                  # noqa: BLE001 -- recorded, the underlying is skipped
                    res = {"pass": False, "reason": f"gate failed to run: {exc!r}"[:200]}
                ust["gate"] = {"pass": bool(res.get("pass")), "at": t0.isoformat(timespec="seconds"),
                               "median_abs": res.get("median_abs"), "p95_abs": res.get("p95_abs"), "n": res.get("n"), "reason": res.get("reason")}
                save_state(root, st)
            if not ust["gate"]["pass"]:
                log(f"{u}: skipped, the IV gate failed ({ust['gate'].get('reason') or 'median ' + str(ust['gate'].get('median_abs'))})")
                continue
            # counted once, before any month runs: candles that arrive during the run are seen by the next one
            expiries = options(lake, u, max(d0, yesterday - timedelta(days=LATE_DAYS)), yesterday)
            ust["options_through"] = max(expiries, default=ust.get("options_through"))
            failures = 0                                                  # a streak stops this underlying only, not the others (SCRUM-269)
            for layer in layers:
                last = yesterday if layer == "history" else min(yesterday, TICK_ERA - timedelta(days=1))
                done = ust.setdefault(layer, {})
                late = late_month(done, expiries)
                if late:
                    q = queue_redo(st, (u,), (layer,), max(d0, date.fromisoformat(f"{late}-01")), last, None, t0.isoformat(timespec="seconds"))
                    log(f"{u} {layer}: option prices arrived after {late} was computed, {len(q)} month(s) queued")
                for a, b in _months(d0, last):
                    key = f"{a:%Y-%m}"
                    prev = done.get(key) or {}
                    redo_of = prev.get("before") if _queued(prev) or prev.get("redo_failed") else None
                    month_ids = tuple(prev["ids"]) if redo_of is not None and prev.get("ids") else None
                    through = date.fromisoformat(prev["through"]) if prev.get("ok") and prev.get("through") else None
                    if through is not None and through >= b:                  # covered to the end of the month (or to yesterday): nothing to do
                        continue
                    first = a if through is None else through + timedelta(days=1)    # the open month grows by the days since the last run
                    if (clock() - start) / 60 >= max_minutes:
                        stop = f"time limit of {max_minutes:g} minutes reached"
                        break
                    if session_check and in_session_hours(now()):
                        stop = "the market session started"
                        break
                    if memory() < min_free_gb:
                        stop = f"free memory below {min_free_gb:g} GB"
                        break
                    c0 = clock()
                    try:
                        runner = run_history if layer == "history" else run_minute
                        stats = runner(lake, root, u, first, b, ids=month_ids) if month_ids else runner(lake, root, u, first, b)
                        n = int(sum(stats.values())) if stats else 0
                        if month_ids:                                     # only these signals were recomputed: keep the others' counts
                            sig = dict((redo_of or {}).get("signals", {}))
                            sig.update({k: int(v) for k, v in (stats or {}).items()})
                            total = int(sum(sig.values()))
                        else:
                            old_sig = prev.get("signals", {}) if through is not None else {}
                            sig = {k: int(v) + int(old_sig.get(k, 0)) for k, v in (stats or {}).items()}
                            sig.update({k: v for k, v in old_sig.items() if k not in sig})
                            total = n + (prev.get("rows", 0) if through is not None else 0)
                        done[key] = {"ok": True, "through": b.isoformat(), "rows": total,
                                     "secs": round(clock() - c0, 1), "at": now().isoformat(timespec="seconds"),
                                     "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024), "signals": sig}
                        # a redo of some signals only keeps the old counts: the others have not seen the new candles
                        old_opt = (redo_of or {}).get("options") if month_ids else prev.get("options") if through is not None else None
                        new_opt = {} if month_ids else {d: k for d, k in expiries.items() if first.isoformat() <= d <= b.isoformat()}
                        done[key]["options"] = {**(old_opt or {}), **new_opt}
                        if redo_of is not None:
                            done[key]["redone"] = {"before_rows": redo_of.get("rows"), "ids": list(month_ids) if month_ids else None}
                        chunks, rows, failures = chunks + 1, rows + n, 0
                        log(f"{u} {layer} {first}..{b}: {n:,} rows in {done[key]['secs']} s")
                    except Exception as exc:                              # noqa: BLE001 -- recorded and retried next run, from the start of the month
                        done[key] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300], "where": where_failed(exc)[:300],
                                     "at": now().isoformat(timespec="seconds")}
                        if redo_of is not None:                           # a failed redo is retried as a redo (same signals)
                            done[key].update({"redo_failed": True, "ids": list(month_ids) if month_ids else None, "before": redo_of})
                        failures += 1
                        log(f"{u} {layer} {first}..{b}: FAILED {done[key]['error']} at {done[key]['where'] or '?'}")
                        log("".join(traceback.format_exception(exc)).rstrip())
                    save_state(root, st)
                    if failures >= MAX_CONSECUTIVE_FAILURES:
                        gave_up[u] = f"{failures} months failed in a row ({layer})"
                        log(f"{u}: {gave_up[u]}; its other months are left for the next run, the other underlyings go on")
                        break
                if stop or u in gave_up:
                    break
            if stop:
                break
    finally:
        if dog:
            dog.__exit__()
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
    if stop:
        record_stop(root, stop, now())
    else:
        stop_path(root).unlink(missing_ok=True)                           # a clean run clears an old stop reason
    bad = sum(1 for u in st.values() if isinstance(u, dict) for L in LAYERS for v in (u.get(L) or {}).values()
              if not v.get("ok") and not _queued(v))
    msg = f"{chunks} month(s) done, {rows:,} rows" + (f"; stopped: {stop}" if stop else "; nothing left to do" if chunks == 0 else "; finished")
    msg += "".join(f"; {u} stopped after {why}" for u, why in gave_up.items())
    return Result(1 if bad else 0, msg + (f"; {bad} month(s) failed, they will be retried" if bad else ""), chunks, rows)


def progress(root: Path, d0: date = START_DEFAULT, today: Optional[date] = None) -> list[dict]:
    """Per underlying and layer, from <store>/backfill/state.json: {"underlying", "layer", "gate" (passed / failed / not run), "gate_reason",
    "done", "total", "rows", "failed" (months), "next" (month)}.  An underlying the job has not reached yet shows 0 done."""
    st = load_state(root)
    today = today or _now().date()
    out = []
    for u in UNDERLYINGS:
        ust = st.get(u) or {}
        g = ust.get("gate") or {}
        gate = "not run" if not g else "passed" if g.get("pass") else "failed"
        for layer in LAYERS:
            last = today - timedelta(days=1) if layer == "history" else min(today - timedelta(days=1), TICK_ERA - timedelta(days=1))
            want = [f"{a:%Y-%m}" for a, _ in _months(d0, last)]
            d = ust.get(layer) or {}
            ok = [k for k in want if d.get(k, {}).get("ok")]
            out.append({"underlying": u, "layer": layer, "gate": gate, "gate_reason": g.get("reason") or (f"median {g['median_abs']}" if
                        "median_abs" in g else None), "gate_at": str(g.get("at", ""))[:10] or None, "done": len(ok), "total": len(want),
                        "rows": sum(d[k].get("rows", 0) for k in ok),
                        "failed": sorted(k for k, v in d.items() if not v.get("ok") and not _queued(v)),
                        "redo": sorted(k for k, v in d.items() if _queued(v)),
                        "next": next((k for k in want if k not in ok), None)})
    return out


def status_text(root: Path, d0: date = START_DEFAULT, today: Optional[date] = None) -> str:
    st = load_state(root)
    out = [f"signal backfill, store {root}"]
    ls = last_stop(root)
    if ls:
        out.append(f"last stop {ls.get('at', '')[:16].replace('T', ' ')} UTC: {ls.get('reason')}")
    if not st:
        return "\n".join(out + ["nothing has run yet: python -m signals backfill run"])
    for u in UNDERLYINGS:
        if not st.get(u):
            continue
        rows = [r for r in progress(root, d0, today) if r["underlying"] == u]
        g = rows[0]
        out.append(f"{u}: IV gate " + ("passed" if g["gate"] == "passed" else f"FAILED ({g['gate_reason']})") + f" on {g['gate_at'] or ''}")
        if st[u].get("options_through"):
            out.append(f"  option prices to {st[u]['options_through']}: the signals that need them end there until the next contract has expired")
        for r in rows:
            out.append(f"  {r['layer']:<8} {r['done']}/{r['total']} months, {r['rows']:,} rows" + (f", next {r['next']}" if r["next"] else ", complete")
                       + (f", FAILED: {', '.join(r['failed'])}" if r["failed"] else "")
                       + (f", queued for redo: {r['redo'][0]}..{r['redo'][-1]} ({len(r['redo'])})" if r["redo"] else ""))
            for k in r["failed"]:
                v = (st[u].get(r["layer"]) or {}).get(k) or {}
                out.append(f"    {k}: {v.get('error', '?')}" + (f" at {v['where']}" if v.get("where") else ""))
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------- command line
def main(argv: Optional[list[str]] = None) -> int:
    from signals.__main__ import default_lake, default_store
    ap = argparse.ArgumentParser(prog="python -m signals backfill", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan")
    s = sub.add_parser("status")
    s.add_argument("--root", type=Path, default=None)
    r = sub.add_parser("run")
    r.add_argument("--lake", type=Path, default=None)
    r.add_argument("--root", type=Path, default=None)
    r.add_argument("--underlying", default=",".join(UNDERLYINGS))
    r.add_argument("--from", dest="d0", type=date.fromisoformat, default=None, help=f"default: {START_DEFAULT}")
    r.add_argument("--to", dest="d1", type=date.fromisoformat, default=None, help="default: yesterday")
    r.add_argument("--layers", default=",".join(LAYERS))
    r.add_argument("--max-minutes", type=float, default=360)
    r.add_argument("--min-free-gb", type=float, default=5.0)
    r.add_argument("--redo", action="store_true", help="recompute the finished months of --from..--to (needs --from)")
    r.add_argument("--signals", default=None, help="with --redo: only these signal ids (comma separated)")
    a = ap.parse_args(argv)
    if a.cmd == "plan":
        df = plan()
        with pd.option_context("display.width", 250, "display.max_colwidth", 120, "display.max_rows", 500):
            print(df.to_string(index=False))
        print("\n" + df["backfill"].value_counts().to_string())
        return 0
    root = a.root or default_store()
    if a.cmd == "status":
        print(status_text(root))
        return 0
    if a.redo and a.d0 is None:
        ap.error("--redo needs --from (the first month to recompute)")
    ids = tuple(x.strip() for x in a.signals.split(",") if x.strip()) if a.signals else None
    if ids and not a.redo:
        ap.error("--signals only goes with --redo (a normal month always computes every signal)")
    if ids:
        import signals.catalogue  # noqa: F401 -- registers every signal
        from signals.framework import REGISTRY
        unknown = [x for x in ids if x not in REGISTRY]
        if unknown:
            ap.error(f"unknown signal id(s): {', '.join(unknown)}")
    d0 = a.d0 or START_DEFAULT
    us = tuple(x.strip().upper() for x in a.underlying.split(",") if x.strip())
    ls = tuple(x.strip() for x in a.layers.split(",") if x.strip())
    if any(u not in UNDERLYINGS for u in us) or any(x not in LAYERS for x in ls):
        ap.error(f"underlying must be in {UNDERLYINGS}, layers in {LAYERS}")
    redo = (d0, a.d1 or (_now().date() - timedelta(days=1))) if a.redo else None
    res = run_job(a.lake or default_lake(), root, us, START_DEFAULT if a.redo else d0, a.d1, ls, a.max_minutes, a.min_free_gb,
                  log=lambda m: print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} {m}", flush=True), redo=redo, ids=ids)
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} signal backfill: {res.message}")
    print(status_text(root))
    return res.code


if __name__ == "__main__":
    sys.exit(main())
