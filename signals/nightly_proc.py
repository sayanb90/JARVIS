"""
The per-underlying work of `python -m signals nightly`, run in a spawned process of its own (SCRUM-284).

This lives outside signals/__main__.py on purpose (SCRUM-285).  Under `python -m signals` that file is the module `__main__`, and a
function defined there is pickled as `__main__.<name>`.  multiprocessing's spawn does not re-run a package's __main__.py in the child
(spawn._fixup_main_from_name skips names ending in ".__main__"), so the child could not find its target: every underlying failed with
"AttributeError: module '__main__' has no attribute '_child_main'" on the first nightly after the SCRUM-284 deploy.  A spawn target and
the job it runs must live in an importable module like this one.
"""

from __future__ import annotations

import fcntl
import os
import sys
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Callable, Optional


def underlying_job(lake: Path, root: Path, underlying: str, bars_day: Optional[date], tick_day: Optional[date], prov: dict,
                   log=print) -> dict:
    """One underlying's nightly work: the batch signals of `bars_day`, then the live era's replay of `tick_day`.  A failed batch step is
    reported in "error" (the replay still runs: it does not depend on it); a failed replay in "replay_error".  Engine v2's rows are only
    staged here: "staged" tells the nightly to run merge_job for them, once this process and the engine's memory are gone (SCRUM-361)."""
    import signals.__main__ as cli                # run() lives there; looked up at call time
    from signals import cadence as cadence_mod
    from signals.live_runner import live_signal_ids, replay_day
    from signals.engine import core as engine_core
    res = {"rows": 0, "intraday_rows": 0, "error": None, "replay_error": None, "staged": False}
    if bars_day:
        try:
            # live=False: no tick files are loaded here (the live-only signals come from the engine replay below; loading the day's
            # ticks into pandas took 13 GB and was killed on 16 Nov 2026)
            res["rows"] = sum(cli.run(lake, root, underlying, bars_day, bars_day, live=False, provenance=prov, log=log).values())
        except Exception as exc:                # noqa: BLE001 -- MemoryError included: reported, and the nightly exits non-zero
            res["error"] = f"batch signals {bars_day} raised {exc!r}"
            log(f"nightly: {underlying} {res['error']}")
    if not tick_day:
        return res
    cad = cadence_mod.load(live_signal_ids())
    if engine_core.engine_kind() == "operators":    # the live era, replayed by the live engine's own code (engine v2: all cadences at once)
        try:
            res["intraday_rows"] += engine_core.replay_day(lake, root, underlying, tick_day, cad, log=log, merge=False)
            res["staged"] = bool(res["intraday_rows"]) and engine_core.staging_dir(root, underlying, tick_day).exists()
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


def merge_job(root: Path, underlying: str, day: date, log=print) -> dict:
    """The merge of a day underlying_job staged, in a process that never held the engine."""
    from signals.engine import core as engine_core
    return {"intraday_rows": engine_core.merge_staged(root, underlying, day, log=log)}


def _child_main(job, kwargs: dict, cap_mb: Optional[int], conn) -> None:
    """The body of a child process (an underlying's job, or its merge): the same address-space cap as the parent, then `job`; its result
    (or the error) goes back on `conn`.  Its output goes to the inherited stdout, so to the nightly's log."""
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


def run_in_child(job, kwargs: dict, cap_mb: Optional[int], name: str) -> dict:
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


@contextmanager
def nightly_lock(root: Path):
    """Held by a running nightly, and by the repair job (signals/repair_job.py) while it works on a day: two replays at once would not fit
    in the box's memory.  Yields False when the other one holds it: the repair then stops, the nightly goes on without it."""
    p = Path(root) / "nightly.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def nightly_running(root: Path) -> bool:
    with nightly_lock(root) as free:
        return not free


def wait_until(ready: Callable[[], bool], minutes: float, why: str, log: Callable = print, sleep: Callable[[float], None] = time.sleep,
               every_s: float = 30.0) -> bool:
    """Ask ready() every `every_s` seconds for up to `minutes`; returns whether it became true.  Says `why` once when it has to wait."""
    if ready():
        return True
    log(f"waiting up to {minutes:g} minutes: {why}")
    for n in range(1, int(minutes * 60 / every_s) + 1):
        sleep(every_s)
        if ready():
            log(f"waited {n * every_s / 60:.0f} min")
            return True
    return False


def is_session_day(lake: Path, day: date) -> bool:
    """A day the lake has 1-minute bars for (as signals.health.latest_day): a session, on which the batch must write rows.
    A market holiday is none, whatever the lake holds of it."""
    from data_layer.market_calendar import holidays
    from signals.lakeio import _day_files
    return bool(_day_files(Path(lake) / "bars" / "interval=1m", day, day, holidays(Path(lake))))
