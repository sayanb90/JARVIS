"""
The sealed holdout (SCRUM-153): the most recent stretch of data, kept out of every backtest, sweep and walk-forward until a strategy is considered for
promotion.  Tuning on data and then judging on the same data proves nothing; the holdout is the one judgement that was never tuned on.

Declared in research/holdout.toml (or the file named by $JARVIS_HOLDOUT_FILE):

  [holdout]
  start = 2026-06-01        # every day on or after this is sealed
  declared = 2026-12-04     # when it was set (owner, 4 Dec 2026: the last 6 months)

  load()                        the declared start date, or None when no file exists
  check(d0, d1, final=False)    raises Sealed when [d0, d1] reaches the holdout and `final` is not set
  record_use(log, ...)          appends a "holdout" line to the trial log: every look at the holdout is counted

The holdout is fixed, not rolling: moving it forward each week would hand last week's sealed days to the tuning.  New data after the start date stays
sealed until the owner declares a new holdout (after a promotion decision has used this one).
"""

from __future__ import annotations

import os
import tomllib
from datetime import date, datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FILE = REPO / "research" / "holdout.toml"


class Sealed(ValueError):
    pass


def path() -> Path:
    return Path(os.getenv("JARVIS_HOLDOUT_FILE") or FILE)


def load(p: Path | None = None) -> date | None:
    p = Path(p) if p else path()
    if not p.exists():
        return None
    with p.open("rb") as fh:
        start = tomllib.load(fh).get("holdout", {}).get("start")
    if start is None:
        return None
    return start if isinstance(start, date) else date.fromisoformat(str(start))


def check(d0: date, d1: date, final: bool = False, p: Path | None = None) -> date | None:
    """The holdout start, after making sure [d0, d1] may be read."""
    start = load(p)
    if start is not None and d1 >= start and not final:
        raise Sealed(f"{d0}..{d1} reaches the sealed holdout (every day from {start}, declared in {p or path()}): end the range on "
                     f"{start.fromordinal(start.toordinal() - 1)} or earlier.  Looking at the holdout is a promotion decision: --final, and it is logged.")
    return start


def record_use(log: Path, command: str, strategy: str, d0: date, d1: date, start: date | None) -> None:
    from backtester.sweep import log_trial
    log_trial(log, {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": "holdout", "command": command, "strategy": strategy,
                    "from": str(d0), "to": str(d1), "holdout_start": str(start) if start else None})
