"""Which model answers a message: a fixed rule first, then a score, then two corrections (one step up after a failure, a cap on Opus).

The scorer is any function text -> (score 1-5, how sure 0-1).  Today it is one small Haiku call (turns.score); another one can take its
place without a change here.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from .rules import HAIKU, LADDER, OPUS, SONNET, TRIBUNAL, VISION

SURE = 0.6                                      # below this the model goes one step up


@dataclass(frozen=True)
class Choice:
    model: str
    why: str
    score: Optional[int] = None
    sure: Optional[float] = None


def fixed(role: str, kind: str, lane: str, failed: bool = False) -> tuple[str, bool, str]:
    """(model, may a score raise it, reason) from who answers and what came in."""
    if role == TRIBUNAL:
        return SONNET, False, "the orchestrator's choices and checks"
    if kind == "result":
        return (OPUS, False, "find the cause of a failure") if failed else (HAIKU, False, "pass on a result")
    if role == VISION and lane == "dev" and kind != "question":
        return OPUS, False, "write code"
    if kind in ("request", "assign", "settle"):
        return SONNET, True, "decide about production" if kind == "request" else "start or restart a task"
    return HAIKU, True, "a message between agents"


def choose(role: str, kind: str, lane: str, text: str, scorer: Callable, failed: bool = False) -> Choice:
    model, open_, why = fixed(role, kind, lane, failed)
    if not open_:
        return Choice(model, why)
    try:
        score, sure = scorer(text)
        if not (isinstance(score, int) and 1 <= score <= 5 and 0 <= float(sure) <= 1):
            raise ValueError(f"score {score!r}, sure {sure!r}")
    except Exception as e:                      # noqa: BLE001 -- no score: the middle model, never the cheapest
        return Choice(max(model, SONNET, key=LADDER.index), f"{why}; no score ({type(e).__name__})")
    step = {1: 0, 2: 0, 3: 1}.get(score, 2) + (1 if sure < SURE else 0)
    return Choice(max(model, LADDER[min(step, 2)], key=LADDER.index), why, score, float(sure))


def one_up(model: str) -> Optional[str]:
    i = LADDER.index(model) + 1
    return LADDER[i] if i < len(LADDER) else None
