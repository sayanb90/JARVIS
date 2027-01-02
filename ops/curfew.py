"""When Vision may run a heavy command (SCRUM-261).

Heavy work (a backfill, a replay, a month of ticks, the full test suite) never runs during the market session: 03:40-10:05 UTC on weekdays,
the same window `signals/backfill_job.py` stops at.  It also waits while tradestone's own `signal-backfill` or `signal-repair` job is
running, and when the box has less than MIN_FREE_GB of memory available (the feeds and engines need 3-5 GB of the 16).

This module is stdlib-only and imports nothing from the repository on purpose: setup.sh installs a root-owned copy next to the guard hook
(/usr/local/lib/vision/), where it must not load code that the vision user can edit.  tests/unit/test_vision_guard.py checks that
SESSION_UTC here equals signals.backfill_job.SESSION_UTC, so the window still has one definition that counts.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

SESSION_UTC = (3 * 60 + 40, 10 * 60 + 5)        # minutes since midnight UTC, weekdays: = signals.backfill_job.SESSION_UTC
MIN_FREE_GB = 6.0                               # below this MemAvailable, no heavy command starts
# tradestone's own heavy cron jobs outside the nightly's hours (deploy/crontab)
HEAVY_RUNNING = ("signal-backfill", "signal-repair", "signal-backfill-weekend", "signal-repair-weekend")
MAX_RUNNING_HOURS = 14                          # = data_layer.jobrun.MAX_RUNNING_HOURS: an older start without an end is a lost run
RUNS_TAIL_BYTES = 512 * 1024                    # runs.jsonl keeps 45 days; the last run of a job is near its end

PROD_ROOT = Path("/home/tradestone/JARVIS")
PROD_RUNS = PROD_ROOT / "logs/jobs/runs.jsonl"


def in_curfew(now: datetime) -> bool:
    """True on a weekday between 03:40 and 10:05 UTC (now is naive UTC)."""
    minutes = now.hour * 60 + now.minute
    return now.weekday() < 5 and SESSION_UTC[0] <= minutes < SESSION_UTC[1]


def mem_available_gb(meminfo: Path = Path("/proc/meminfo")) -> float | None:
    """MemAvailable in GB, or None when it cannot be read."""
    try:
        for line in Path(meminfo).read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _tail_lines(path: Path, nbytes: int = RUNS_TAIL_BYTES) -> list[str]:
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - nbytes))
        data = f.read().decode("utf-8", "replace")
    lines = data.splitlines()
    return lines[1:] if size > nbytes else lines            # the first line of a cut tail is torn


def job_running(job: str, now: datetime, runs: Path = PROD_RUNS, proc: Path = Path("/proc")) -> bool:
    """Is `job` running, from jobrun's runs.jsonl: its last start has no end, is less than MAX_RUNNING_HOURS old, and its pid exists.
    A file that cannot be read counts as not running: the memory check still guards a box that is busy."""
    try:
        lines = _tail_lines(Path(runs))
    except OSError:
        return False
    last: dict | None = None
    ended: set[str] = set()
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("job") != job:
            continue
        if rec.get("ev") == "start":
            last = rec
        elif rec.get("ev") == "end":
            ended.add(str(rec.get("id", "")))
    if last is None or str(last.get("id", "")) in ended:
        return False
    try:
        started = datetime.fromisoformat(str(last.get("at", "")).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return False
    if now - started > timedelta(hours=MAX_RUNNING_HOURS):
        return False
    pid = last.get("pid")
    return isinstance(pid, int) and pid > 0 and (Path(proc) / str(pid)).exists()


def heavy_refusal(now: datetime, *, runs: Path = PROD_RUNS, meminfo: Path = Path("/proc/meminfo"), proc: Path = Path("/proc"),
                  min_free_gb: float = MIN_FREE_GB) -> str | None:
    """Why a heavy command may not start now, or None when it may."""
    if in_curfew(now):
        return (f"market session curfew: heavy commands never run 03:40-10:05 UTC on weekdays (now {now:%a %H:%M} UTC); "
                f"run it after 10:05 UTC")
    for job in HEAVY_RUNNING:
        if job_running(job, now, runs, proc):
            return f"tradestone's {job} job is running (logs/jobs/runs.jsonl); wait until it ends"
    free = mem_available_gb(meminfo)
    if free is None:
        return "MemAvailable could not be read: refusing a heavy command on a box whose memory is unknown"
    if free < min_free_gb:
        return f"only {free:.1f} GB of memory available (a heavy command needs {min_free_gb:.0f} GB free)"
    return None
