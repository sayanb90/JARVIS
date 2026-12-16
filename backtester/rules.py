"""
A strategy's decisions, shared by the backtester and the paper trader (SCRUM-242).  Both call this code, so a difference between paper and backtest
comes from the market (prices, fills), never from two implementations of the same rules.

Pure functions of the strategy settings (backtester/spec.py):
  entry_signal(s, row, blend)       (the entry rule holds, conviction score): every `all` condition, at least one `any` one; the score is the mean
                                    margin of the conditions used past their thresholds, weighted by the evidence blend when one is given
  exit_signal(s, row)               any exit condition holds
  levels(s, entry_price, direction) (stop, target) prices, None when not set
  touched(s, entry_price, direction, price)   "stop", "target" or None for one live price (the paper trader's check on each quote; the backtester
                                    checks a bar's high and low itself, with its gap and same-bar rules)
  size(s, price, lot_size, scale, budget_left, evidence_weight)   lots, planned rupee risk, or why no trade

The day's state, stepped one decided minute at a time (DayRules):
  may_enter(t)       flat, under the day's trade count, budget left, inside the entry window and before the flat time
  exit_reason(...)   the close-of-minute exits: exit signal, time stop, flat time
  step(...)          one minute for a caller with a price: returns Decision(action="enter" with direction, lots and planned risk | "exit" with the
                     reason | "none", with `why` when an entry was wanted but could not be sized)
  opened(), closed(net)   the caller reports what was filled: the trade count and the realised loss feed the day's budget

No I/O and no pandas on the per-minute path: the evidence of the day (research/evidence.py) is read by the caller once and handed in.
`for_live(config)` builds the settings the paper trader runs: clamped inside the owner's constraints (backtester/constraints.py), as the optimiser and
the forward test run them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Callable, Optional

import numpy as np

IST = timedelta(hours=5, minutes=30)


def ist(t) -> time:
    """The IST clock time of a naive UTC timestamp (pandas or datetime)."""
    return (t + IST).time()


# ---------------------------------------------------------------------------------------------- pure rules
def entry_signal(s, row: dict, blend: Optional[dict] = None) -> tuple:
    """(the entry rule holds, conviction score).  With an evidence `blend` (column -> posterior edge) the score weighs the conditions by it."""
    e = s.entry
    vals = lambda c: row.get(c.key, math.nan)                         # noqa: E731
    if not all(c.holds(vals(c)) for c in e.all):
        return False, 0.0
    held_any = [c for c in e.any if c.holds(vals(c))]
    if e.any and not held_any:
        return False, 0.0
    used = [*e.all, *held_any]
    w = [blend.get(c.key, 0.0) for c in used] if blend else []
    if used and sum(w) > 0:
        score = float(np.average([c.margin(vals(c)) for c in used], weights=w))
    else:
        score = float(np.mean([c.margin(vals(c)) for c in used])) if used else 0.0
    return True, score


def exit_signal(s, row: dict) -> bool:
    return any(c.holds(row.get(c.key, math.nan)) for c in s.exit.any)


def levels(s, entry_price: float, direction: int) -> tuple:
    sl, tp = s.exit.stop_loss_pct, s.exit.take_profit_pct
    stop = entry_price * (1 - direction * sl) if sl else None
    target = entry_price * (1 + direction * tp) if tp else None
    return stop, target


def touched(s, entry_price: float, direction: int, price: float) -> Optional[str]:
    """For one live price: "stop" when it is at or through the stop, else "target" when at or through the target, else None."""
    stop, target = levels(s, entry_price, direction)
    if stop is not None and ((direction > 0 and price <= stop) or (direction < 0 and price >= stop)):
        return "stop"
    if target is not None and ((direction > 0 and price >= target) or (direction < 0 and price <= target)):
        return "target"
    return None


@dataclass
class Size:
    lots: int
    per_unit: float                       # rupees one unit risks at the stop (a bought option without a stop: its whole premium)
    allowed: float                        # rupees the trade may plan to lose
    planned_risk: float
    why: Optional[str] = None             # None: lots >= 1


def size(s, price: float, lot_size: int, scale: float, budget_left: float, evidence_weight: Optional[float] = 1.0,
         evidence_asof: Optional[date] = None) -> Size:
    """Lots for an entry at `price`: the day's budget x max_trade_fraction x the conviction scale, never more than what is left of the day's budget,
    times the evidence weight when [sizing] evidence is on, divided by one lot's risk at the stop, rounded down, at most max_lots."""
    per_unit = price * s.exit.stop_loss_pct if s.exit.stop_loss_pct else price
    ev_w = evidence_weight if s.sizing.evidence else 1.0
    if s.risk.size_by == "lots":
        return _size_in_lots(s, price, per_unit, lot_size, scale * (ev_w or 0.0), ev_w, evidence_asof)
    allowed = min(s.risk.daily_loss_budget * s.risk.max_trade_fraction * scale, budget_left)
    allowed = allowed * (ev_w or 0.0)
    lots = min(int(allowed // (per_unit * lot_size)) if per_unit > 0 else 0, s.risk.max_lots)
    why = _evidence_why(s, ev_w, evidence_asof)
    if why is None and lots < 1:
        why = f"one lot risks {per_unit * lot_size:,.0f}, more than the {allowed:,.0f} allowed"
    return Size(lots if why is None else 0, per_unit, allowed, per_unit * lot_size * lots if why is None else 0.0, why)


def _evidence_why(s, ev_w, evidence_asof) -> Optional[str]:
    if s.sizing.evidence and ev_w is None:
        return f"no evidence table as of {evidence_asof} (python -m research evidence --history-from ...)"
    if s.sizing.evidence and ev_w <= 0:
        return "evidence weight of the entry signals is 0"
    return None


def _size_in_lots(s, price: float, per_unit: float, lot_size: int, scale: float, ev_w, evidence_asof) -> Size:
    """The owner's sizing (SCRUM-338): 1 to max_lots lots by conviction, with no rupee cap from the day's budget (the daily loss stop only
    stops new entries).  A bought option pays at most risk.max_premium; a strategy that sets risk.max_risk keeps each trade's planned loss under it."""
    why = _evidence_why(s, ev_w, evidence_asof)
    lots = min(s.risk.max_lots, max(1, int(s.risk.max_lots * scale + 1e-9))) if scale > 0 else 0
    allowed = math.inf
    if why is None and s.instrument.kind == "option" and s.risk.max_premium:
        allowed = s.risk.max_premium
        fit = int(s.risk.max_premium // (price * lot_size)) if price > 0 else 0
        if fit < 1:
            why = f"one lot's premium is Rs {price * lot_size:,.0f}, above the Rs {s.risk.max_premium:,.0f} limit"
        lots = min(lots, fit)
    if why is None and s.risk.max_risk:
        allowed = min(allowed, s.risk.max_risk)
        fit = int(s.risk.max_risk // (per_unit * lot_size)) if per_unit > 0 else 0
        if fit < 1:
            why = f"one lot risks Rs {per_unit * lot_size:,.0f}, more than the Rs {s.risk.max_risk:,.0f} allowed"
        lots = min(lots, fit)
    if why is None and lots < 1:
        why = "no conviction to size"
    return Size(lots if why is None else 0, per_unit, allowed, per_unit * lot_size * lots if why is None else 0.0, why)


# ---------------------------------------------------------------------------------------------- one day
@dataclass
class Decision:
    action: str = "none"                  # "enter" | "exit" | "none"
    reason: str = ""                      # exit: "exit signal" | "time stop" | "flat time" | "stop" | "target"
    direction: int = 0
    lots: int = 0
    planned_risk: float = 0.0
    score: float = 0.0
    scale: float = 0.0
    why: Optional[str] = None             # an entry the rules wanted but could not size


@dataclass
class DayRules:
    """One strategy's decision state for one day.  `entry_fn(row) -> (ok, score)` replaces the entry rule (the random baseline does)."""
    s: object
    day: date
    evidence: tuple = (None, None)                                   # (weight, blend) of the entry signals as of the day before
    entry_fn: Optional[Callable] = None
    realised: float = 0.0
    trades: int = 0
    checks: int = 0                                                  # times the entry rule was asked (flat, in the window, budget left)
    signals: int = 0                                                 # ... and said yes
    log: list = field(default_factory=list)

    @property
    def budget_left(self) -> float:
        return self.s.risk.daily_loss_budget + min(self.realised, 0.0)

    def may_enter(self, t) -> bool:
        s, now = self.s, ist(t)
        win = s.entry.window
        return (self.trades < s.entry.max_trades_per_day and self.budget_left > 0 and win[0] <= now < win[1] and now < s.exit.flat_at)

    def blocked(self, t) -> Optional[str]:
        """Why may_enter says no at `t` (SCRUM-340): daily_stop_reached, max_trades_reached or outside_window; None when it says yes."""
        s, now = self.s, ist(t)
        if self.budget_left <= 0:
            return "daily_stop_reached"
        if self.trades >= s.entry.max_trades_per_day:
            return "max_trades_reached"
        win = s.entry.window
        if not (win[0] <= now < win[1] and now < s.exit.flat_at):
            return "outside_window"
        return None

    def entry(self, row: dict) -> tuple:
        if self.entry_fn is not None:
            ok, score = self.entry_fn(row)
        else:
            blend = self.evidence[1] if self.s.sizing.evidence else None
            ok, score = entry_signal(self.s, row, blend)
        self.checks += 1
        self.signals += int(ok)
        return ok, score

    def scale(self, score: float) -> float:
        return self.s.tier_scale(score)

    def size(self, price: float, lot_size: int, scale: float) -> Size:
        return size(self.s, price, lot_size, scale, self.budget_left, self.evidence[0], self.day - timedelta(days=1))

    def exit_reason(self, row: dict, t, entry_at) -> Optional[str]:
        """The close-of-minute exits of an open position, in order: the exit signal, the time stop, the flat time."""
        s = self.s
        if exit_signal(s, row):
            return "exit signal"
        if s.exit.max_hold_minutes and t - entry_at >= timedelta(minutes=s.exit.max_hold_minutes):
            return "time stop"
        if ist(t) >= s.exit.flat_at:
            return "flat time"
        return None

    def opened(self) -> None:
        self.trades += 1

    def closed(self, net: float) -> None:
        self.realised += net

    def step(self, t, row: dict, price: float, lot_size: int, position=None) -> Decision:
        """One decided minute for a caller that fills at `price` (the paper trader: the quote it would cross).  `position` is the open one or
        None; it needs `entry_at`."""
        if position is not None:
            why = self.exit_reason(row, t, position.entry_at)
            return Decision("exit", why) if why else Decision()
        if not self.may_enter(t):
            return Decision()
        ok, score = self.entry(row)
        if not ok:
            return Decision()
        sc = self.scale(score)
        if sc <= 0:
            return Decision(score=score, why="conviction below the lowest tier")
        z = self.size(price, lot_size, sc)
        if z.why:
            return Decision(score=score, scale=sc, why=z.why)
        return Decision("enter", direction=self.s.instrument.direction, lots=z.lots, planned_risk=z.planned_risk, score=score, scale=sc)


def for_live(config: dict, constraints=None):
    """The strategy as the paper trader runs it: the settings clamped inside the owner's constraints (tightened by the strategy's own)."""
    from backtester import constraints as cons, spec
    c = constraints or cons.for_config(config)
    return spec.from_dict(cons.clamp(config, c)), c


def as_naive_utc(t) -> datetime:
    """A timestamp as the rules compare it: naive UTC (the engine's timestamps are naive UTC)."""
    if getattr(t, "tzinfo", None) is not None:
        t = t.replace(tzinfo=None) - (t.utcoffset() or timedelta(0))
    return t
