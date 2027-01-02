"""Every number and list the sessions obey.  An agent cannot change them: the installed copy is root-owned and deploy/** needs the owner."""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

VISION, TRADESTONE, TRIBUNAL, RUNNER, OWNER = "vision", "tradestone", "tribunal", "runner", "owner"
AGENTS = (VISION, TRADESTONE)
LANES = ("dev", "run")                          # dev: code and draft PRs.  run: jobs, checks of signals, running experiments

HAIKU, SONNET, OPUS = "claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6"
# (model, effort), from cheap to strong.  Effort is how long the model thinks.  Sonnet at high effort costs about what Opus costs at low effort
# and does less well at code (published comparisons, Dec 2026), so it is not a step.
STEPS = ((HAIKU, "medium"), (SONNET, "medium"), (OPUS, "low"), (OPUS, "high"))
CODE_STEP = 1                                   # code starts at Sonnet
LEVELS = (1, 2, 3)                              # how hard a task is; for code the level is the step in STEPS
HARD_LEVEL = 2
# Code that changes one of these is at least of HARD_LEVEL: signal maths, stored data, the live feed, orders.
HARD_FILES = (
    "analytics/**", "signals/engine/**", "signals/options/**",
    *(f"signals/{f}.py" for f in ("anchors", "backfill_job", "framework", "lakeio", "live_runner", "normalise", "repair_job", "retention",
                                  "synthetic")),
    "data_layer/upstox/**",
    *(f"data_layer/{f}.py" for f in ("bars_from_ticks", "bus", "greeks_calc", "lake", "lake_cleanup", "live_book", "option_bars", "storage",
                                     "tick_policy", "tick_store", "ticks")),
    "trading/**",
)

# --- when
MARKET_UTC = (3 * 60 + 35, 10 * 60 + 10)        # weekdays; five minutes wider on both sides than ops.curfew.SESSION_UTC (03:40-10:05)
SLOT_STEP_MIN, ROOM_MIN = 15, 60                # the timer looks this often; a session needs this much time before the market window
SLOT_GRACE_MIN = 10                             # the timer's start counts for a slot this long after it
ASKED_A_DAY = 3                                 # sessions that the owner asks for in a chat, for each UTC day
ASKED_ROOM_MIN = 40                             # with less time than this before the next scheduled session, such a session waits until after it
SLOT_GAP_MIN = 10                               # and it ends this long before the scheduled one starts
MARKET_MARGIN_MIN = 15                          # a task script must end this long before the market window
# Starts of tradestone's own heavy jobs (weekdays 0 = Monday, UTC): a heavy task script must be finished before the next one.
# tests/unit/test_tribunal.py compares this list with deploy/crontab.
HEAVY_STARTS = {
    "signals-nightly": ((0, 1, 2, 3, 4), 14 * 60 + 15),
    "signals-coverage": ((5,), 12 * 60 + 20),
    "expired-backfill": ((5,), 12 * 60 + 40),
    "signal-backfill": ((0, 1, 2, 3, 4), 16 * 60),
    "signal-backfill-weekend": ((5, 6), 3 * 60 + 30),
    "signal-repair": ((0, 1, 2, 3, 4), 16 * 60 + 30),
    "signal-repair-weekend": ((5, 6), 4 * 60),
    "research-agent": ((5,), 20 * 60 + 10),
}

# --- how much
WORTH_DAYS, WORTH_POINTS = 14, 15               # a week's worth is measured on the sessions of so many days, once they moved the plan this much
QUIET_UTC = (18 * 60 + 30, 30)                  # 00:00 to 06:00 IST: only sessions that start then measure it; by day the owner chats
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
LOST_TURN_SEC = 60                              # a turn that ran this long and reported no cost counts as its maximum
CONTEST_LIMIT = 3                               # so many question/answer messages in a row on one task, then the orchestrator settles it
CLOSE_RESERVE_MIN = 8                           # kept free at the end for the closing turn and the summary
FAILED_SESSIONS_OFF = 2                         # so many failed sessions in a row switch the timer off
TURN_LIMITS = {                                 # model: (steps inside one turn, minutes, dollars at API list prices)
    HAIKU: (20, 10, 0.50),
    SONNET: (40, 20, 2.00),
    OPUS: (120, 40, 6.00),
}
CODE_LIMITS = {SONNET: (120, 40, 3.00), OPUS: (120, 40, 6.00)}         # the same for a turn that writes code
REUSE_MIN = 55                                  # Claude keeps a conversation cheap to go on with for an hour after its last turn

# --- what a task script may do
WRITABLE = ("store/signals", "store/derived", "store/reduced", "store/reports", "store/viewer-cache")    # computed data only
MAX_WRITES = 20
MAX_TASK_MIN = 420
KEEP_FREE_GB = 30                               # a backup never takes the disk below this
TASK_MEMORY, TURN_MEMORY = "6G", "5G"


@dataclass(frozen=True)
class Config:
    """/etc/tribunal/config.json, root-owned.  Unknown keys and wrong values stop the session."""
    slots: tuple = ("11:00", "23:00")           # UTC: 16:30 and 04:30 IST.  Any quarter of an hour outside market hours
    tasks: dict = field(default_factory=lambda: {"dev": 3, "run": 3})
    turns: dict = field(default_factory=lambda: {VISION: 10, TRADESTONE: 10, TRIBUNAL: 5})
    minutes: int = 150
    opus_turns: int = 4
    # The scheduled sessions' own share of the plan's week.  What the owner uses in chats, and sessions the owner asked for there, do not count.
    week_share: int = 55                        # per cent of the plan's week; above it no new turn starts until the reset
    # Dollars at API list prices that fill a week of the plan: an estimate, not a bill.  Measured 31 Dec to 2 Jan: about 280 while usage counted
    # half, so about 140 without that; 120 to be careful.  session.week_worth corrects it with the plan's own percentage.
    week_worth: float = 120
    week_resets: str = "Sat 17:00"              # UTC, from the plan's usage page


def load_config(path: Path) -> Config:
    raw = json.loads(Path(path).read_text())
    base = Config()
    unknown = set(raw) - set(base.__dataclass_fields__)
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    cfg = replace(base, **{k: tuple(v) if k == "slots" else v for k, v in raw.items()})
    for s in cfg.slots:
        if (at := slot_minutes(s)) % SLOT_STEP_MIN or MARKET_UTC[0] - ROOM_MIN < at < MARKET_UTC[1]:
            raise ValueError(f"{path}: the slot {s} must be on a quarter of an hour, outside market hours and {ROOM_MIN} minutes before them")
    for name, keys, top in (("tasks", LANES, 6), ("turns", (VISION, TRADESTONE, TRIBUNAL), 20)):
        d = getattr(cfg, name)
        if not isinstance(d, dict) or set(d) != set(keys) or not all(_whole(v, 0, top) for v in d.values()):
            raise ValueError(f"{path}: {name} needs {list(keys)}, each 0 to {top}")
    if not _whole(cfg.minutes, 10, 170) or not _whole(cfg.opus_turns, 0, 12):
        raise ValueError(f"{path}: minutes must be 10 to 170 and opus_turns 0 to 12")
    worth = cfg.week_worth
    if not _whole(cfg.week_share, 1, 100) or isinstance(worth, bool) or not isinstance(worth, (int, float)) or not 1 <= worth <= 5000:
        raise ValueError(f"{path}: week_share must be 1 to 100 (per cent) and week_worth 1 to 5000 (dollars)")
    week_start(datetime(2026, 1, 1), cfg.week_resets)
    if cfg.turns[TRIBUNAL] < 3:
        raise ValueError(f"{path}: the orchestrator needs at least 3 turns (plan, one repeat, close)")
    return cfg


def _whole(v, lo: int, hi: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def slot_minutes(slot: str) -> int:
    h, m = slot.split(":")
    if not (len(h) == len(m) == 2 and 0 <= int(h) < 24 and 0 <= int(m) < 60):
        raise ValueError(f"bad slot {slot!r}")
    return int(h) * 60 + int(m)


def week_start(now: datetime, resets: str) -> datetime:
    """The plan's last weekly reset, e.g. of "Sat 17:00" (UTC)."""
    day, _, at = str(resets).partition(" ")
    if day not in DAYS:
        raise ValueError(f"bad weekly reset {resets!r}")
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=DAYS.index(day) - now.weekday(), minutes=slot_minutes(at))
    return start if start <= now else start - timedelta(days=7)


def in_market(now: datetime) -> bool:
    """now is naive UTC."""
    return now.weekday() < 5 and MARKET_UTC[0] <= now.hour * 60 + now.minute < MARKET_UTC[1]


def next_market(now: datetime) -> datetime:
    """The start of the next market window; `now` itself when inside one."""
    if in_market(now):
        return now
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return min(at for i in range(8) if (at := day + timedelta(days=i, minutes=MARKET_UTC[0])).weekday() < 5 and at >= now)


def next_heavy_job(now: datetime) -> tuple[datetime, str]:
    """(start, name) of tradestone's next heavy job."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return min((at, name) for name, (weekdays, minute) in HEAVY_STARTS.items() for i in range(8)
               if (at := day + timedelta(days=i, minutes=minute)).weekday() in weekdays and at >= now)


def slot_now(now: datetime, slots) -> str | None:
    """The slot whose start was less than SLOT_GRACE_MIN minutes ago."""
    minute = now.hour * 60 + now.minute
    return next((s for s in slots if (minute - slot_minutes(s)) % 1440 < SLOT_GRACE_MIN), None)


def next_slot(now: datetime, slots) -> datetime | None:
    """The start of the next scheduled session."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return min((at for i in range(2) for s in slots if (at := day + timedelta(days=i, minutes=slot_minutes(s))) > now), default=None)


def ist(at: datetime) -> str:
    return f"{at + timedelta(hours=5, minutes=30):%H:%M} IST"
