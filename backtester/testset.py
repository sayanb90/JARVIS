"""
The test set (SCRUM-234, was "the holdout" in SCRUM-153): a fixed stretch of history kept out of every backtest, sweep and walk-forward until a strategy
is considered for promotion.  We use the machine-learning names:

  training      the walk-forward windows where settings are tuned
  validation    the window right after each training window, where ideas are judged and compared
  test set      sealed; read once, at a promotion decision, and every look is logged

Tuning on data and then judging on the same data proves nothing; the test set is the one judgement that was never tuned on.

Declared in research/testset.toml (or the file named by $JARVIS_TEST_SET_FILE):

  [test_set]
  start = 2026-06-01        # first sealed day
  end = 2026-10-31          # last sealed day (required): later days are open for training and validation
  declared = 2026-12-04

Two tracks (owner, 4 Dec 2026).  Track 1: the signals the minute-candle history supports; its test set is the window above.  Track 2: the tick era
(from TRACK2_FROM), too short for a historical test set; its test is forward paper trading (SCRUM-240), so the whole tick era is open here.

  load()                        the declared TestSet, or None when no file exists
  check(d0, d1, final=False)    raises Sealed when [d0, d1] overlaps the test set and `final` is not set
  open_spans(d0, d1)            [d0, d1] minus the test set: the spans a walk-forward may build windows in (never across the test set)
  track(day)                    1 before the tick era, 2 from it
  record_use(log, ...)          appends a "test" line to the trial log: every look at the test set is counted

The test set is fixed, not rolling: moving it forward each week would hand last week's sealed days to the tuning.  Declare a new one only after a
promotion decision has used this one.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FILE = REPO / "research" / "testset.toml"
KIND = "test"                                  # trial-log kind of a look at the test set
LEGACY_KINDS = ("holdout",)                    # the same, as written before SCRUM-234
TRACK2_FROM = date(2026, 11, 3)                # first day of the tick era (signals/backfill_job.py TICK_ERA)
ONE = timedelta(days=1)


class Sealed(ValueError):
    pass


@dataclass(frozen=True)
class TestSet:
    start: date
    end: date
    declared: date | None = None
    file: str = ""

    __test__ = False                           # not a pytest test class

    def overlaps(self, d0: date, d1: date) -> bool:
        return d0 <= self.end and d1 >= self.start

    def contains(self, d: date) -> bool:
        return self.start <= d <= self.end

    def describe(self) -> dict:
        return {"start": str(self.start), "end": str(self.end), "declared": str(self.declared) if self.declared else None, "file": self.file}


def path() -> Path:
    return Path(os.getenv("JARVIS_TEST_SET_FILE") or os.getenv("JARVIS_HOLDOUT_FILE") or FILE)


def _day(v) -> date | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    return v if isinstance(v, date) else date.fromisoformat(str(v))


def load(p: Path | None = None) -> TestSet | None:
    p = Path(p) if p else path()
    if not p.exists():
        return None
    with p.open("rb") as fh:
        doc = tomllib.load(fh)
    sec = doc.get("test_set")
    if sec is None and "holdout" in doc:       # a file from before SCRUM-234: open-ended, every day from start sealed
        sec = {**doc["holdout"], "end": doc["holdout"].get("end", date.max)}
    if not sec or sec.get("start") is None:
        return None
    if sec.get("end") is None:
        raise ValueError(f"{p}: [test_set] needs an `end` (the last sealed day); later days are open for training and validation")
    ts = TestSet(_day(sec["start"]), _day(sec["end"]), _day(sec.get("declared")), str(p))
    if ts.end < ts.start:
        raise ValueError(f"{p}: test set end {ts.end} is before its start {ts.start}")
    return ts


def check(d0: date, d1: date, final: bool = False, p: Path | None = None) -> TestSet | None:
    """The test set, after making sure [d0, d1] may be read."""
    ts = load(p)
    if ts is not None and ts.overlaps(d0, d1) and not final:
        hint = []
        if d0 < ts.start:
            hint.append(f"end on {ts.start - ONE} or earlier")
        if ts.end < date.max and d1 > ts.end:
            hint.append(f"start on {ts.end + ONE} or later")
        raise Sealed(f"{d0}..{d1} overlaps the sealed test set ({ts.start}..{ts.end}, declared in {ts.file}): "
                     f"{' or '.join(hint) or 'choose dates outside it'}.  Reading the test set is a promotion decision: --final, and it is logged.")
    return ts


def open_spans(d0: date, d1: date, ts: TestSet | None = None, final: bool = False) -> list:
    """[d0, d1] without the test set, as (from, to) spans in order; the whole range when `final` or no test set is declared."""
    if final or ts is None or not ts.overlaps(d0, d1):
        return [(d0, d1)]
    out = []
    if d0 < ts.start:
        out.append((d0, ts.start - ONE))
    if ts.end < date.max and d1 > ts.end:
        out.append((ts.end + ONE, d1))
    return out


def track(day: date) -> int:
    return 2 if day >= TRACK2_FROM else 1


def is_test_kind(kind) -> bool:
    return kind == KIND or kind in LEGACY_KINDS


def normalise(trial: dict) -> dict:
    """A trial-log line as read today: legacy "holdout" lines read as "test"."""
    if trial.get("kind") in LEGACY_KINDS:
        trial = {**trial, "kind": KIND}
        if "holdout_start" in trial:
            trial["test_start"] = trial.pop("holdout_start")
    return trial


def record_use(log: Path, command: str, strategy: str, d0: date, d1: date, ts: TestSet | None) -> None:
    from backtester.sweep import log_trial
    log_trial(log, {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": KIND, "command": command, "strategy": strategy,
                    "from": str(d0), "to": str(d1), "test_start": str(ts.start) if ts else None,
                    "test_end": str(ts.end) if ts and ts.end < date.max else None})
