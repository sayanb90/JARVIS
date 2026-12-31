"""Which model answers a message, and how hard it thinks: a step of rules.STEPS.

Code starts at the level that the orchestrator gave the task when it planned (1 easy to 3 hard), never below what the files need
(rules.HARD_FILES).  Everything else has a fixed rule and, where a message can be easy or hard, a score.  A step only goes up: after a failed
turn, when Vision is stuck, or when the same ticket failed before.

The scorer is any function text -> (score 1-5, how sure 0-1).  Today it is one small Haiku call (turns.score); another one can take its
place without a change here.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from .rules import CODE_STEP, STEPS, TRIBUNAL, VISION

LOW, MIDDLE, HIGH, TOP = range(len(STEPS))
SURE = 0.6                                      # below this the message goes one step up


@dataclass(frozen=True)
class Choice:
    step: int
    why: str
    score: Optional[int] = None
    sure: Optional[float] = None

    @property
    def model(self) -> str:
        return STEPS[self.step][0]

    @property
    def effort(self) -> str:
        return STEPS[self.step][1]


def fixed(role: str, kind: str, lane: str, failed: bool = False) -> tuple[int, bool, str]:
    """(step, may a score raise it, reason) from who answers and what came in."""
    if role == TRIBUNAL:
        return MIDDLE, False, "the orchestrator's choices and checks"
    if role == VISION and lane == "dev":
        return CODE_STEP, False, "write code"
    if kind == "result":
        return (TOP, False, "find the cause of a failure") if failed else (LOW, False, "pass on a result")
    if kind in ("request", "assign", "settle"):
        return MIDDLE, True, "decide about production" if kind == "request" else "start or restart a task"
    return LOW, True, "a message between agents"


def choose(role: str, kind: str, lane: str, text: str, scorer: Callable, failed: bool = False, floor: int = 0) -> Choice:
    """`floor` is the step that Vision's work on this task has reached: one task keeps its model, or gets a stronger one."""
    step, open_, why = fixed(role, kind, lane, failed)
    if not open_:
        return Choice(max(step, floor), why)
    try:
        score, sure = scorer(text)
        if not (isinstance(score, int) and 1 <= score <= 5 and 0 <= float(sure) <= 1):
            raise ValueError(f"score {score!r}, sure {sure!r}")
    except Exception as e:                      # noqa: BLE001 -- no score: the middle model, never the cheapest
        return Choice(max(step, floor, MIDDLE), f"{why}; no score ({type(e).__name__})")
    said = min({1: LOW, 2: LOW, 3: MIDDLE}.get(score, HIGH) + (1 if sure < SURE else 0), HIGH)
    return Choice(max(step, floor, said), why, score, float(sure))


def one_up(step: int) -> Optional[int]:
    return step + 1 if step < TOP else None
