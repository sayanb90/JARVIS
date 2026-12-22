"""
The limits an optimised strategy must stay inside, and the reward the optimiser maximises (SCRUM-238).

The defaults are the owner's, in research/constraints.toml (or the file named by $JARVIS_CONSTRAINTS_FILE).  A strategy's own [constraints] section
may tighten them, never loosen them.  They work in two steps:

  clamp(config, c)      a copy of the strategy settings with its own limits brought inside the constraints: risk.max_lots, the daily loss stop
                        (risk.daily_loss_budget: no new entry once the day has lost it), sizing in lots (risk.size_by = "lots": 1 to max_lots
                        by conviction, never a rupee cap from the daily stop, SCRUM-338), a bought option's premium (risk.max_premium), a rupee
                        cap per trade only when max_risk_per_trade is set, entry.max_trades_per_day, exit.max_hold_minutes (DEFAULT_HOLD_MINUTES
                        when the strategy sets none, so every strategy has a time stop), exit.flat_at and the end of the entry window.  The
                        engine then enforces them while it trades.
  breaches(result, c)   what the trades did anyway, read from the result: a gap through a stop can lose more than planned, and the drawdown is
                        only known afterwards.  Any breach makes the run infeasible, whatever it earned.
  reward(result, c)     {"feasible", "reasons", "reward", ...}: reward = net - cvar_lambda x CVaR, where net is the run's net P&L after costs
                        and CVaR the mean loss of the worst cvar_alpha of its days (0 when even those days made money).  Also exposed as
                        backtester.reward(result, constraints).

One minute of grace on the holding time and the flat time: the engine decides at a bar's close and fills at the next bar's open, so a position
told to leave at 15:15 is filled at 15:16.
"""

from __future__ import annotations

import copy
import math
import os
import tomllib
from dataclasses import dataclass, fields, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[1]
FILE = REPO / "research" / "constraints.toml"
FILL_GRACE = timedelta(minutes=1)
IST = timedelta(hours=5, minutes=30)
TIGHTER_IS_LOWER = ("max_drawdown", "max_risk_per_trade", "max_premium_per_trade", "max_premium_straddle", "max_lots", "max_total_lots", "max_hold_minutes", "flat_by",
                    "max_trades_per_day", "daily_loss_stop")
OPTIONAL = ("max_risk_per_trade",)                            # None: no such limit
DEFAULT_HOLD_MINUTES = 180                                    # the time stop of a strategy that sets none (owner: 2-3 hour holds, 15 Dec 2026)


@dataclass(frozen=True)
class Constraints:
    max_drawdown: float = 100_000.0
    max_risk_per_trade: Optional[float] = None               # rupees a trade may plan to lose; None: futures are sized in lots, not rupees
    max_premium_per_trade: float = 15_000.0                  # rupees a bought call or put may cost: its whole possible loss
    max_premium_straddle: float = 30_000.0                   # the same for a bought straddle (two options), one lot at most (owner, 22 Dec 2026)
    max_lots: int = 2
    max_total_lots: int = 4
    max_hold_minutes: int = 375
    flat_by: time = time(15, 15)
    max_trades_per_day: int = 5
    daily_loss_stop: float = 20_000.0
    cvar_alpha: float = 0.05
    cvar_lambda: float = 0.5

    def __post_init__(self):
        for f in TIGHTER_IS_LOWER:
            v = getattr(self, f)
            if v is None and f in OPTIONAL:
                continue
            if not isinstance(v, time) and not v > 0:
                raise ValueError(f"constraints.{f} must be positive")
        if not 0 < self.cvar_alpha <= 1:
            raise ValueError("constraints.cvar_alpha must be in (0, 1]")
        if self.cvar_lambda < 0:
            raise ValueError("constraints.cvar_lambda must be >= 0")

    def describe(self) -> dict:
        return {f.name: (getattr(self, f.name).strftime("%H:%M") if f.name == "flat_by" else getattr(self, f.name)) for f in fields(self)}


def _time(v) -> time:
    if isinstance(v, time):
        return v
    h, m = str(v).split(":")
    return time(int(h), int(m))


def _coerce(d: dict) -> dict:
    out = {}
    names = {f.name: f.type for f in fields(Constraints)}
    for k, v in (d or {}).items():
        if k not in names:
            raise ValueError(f"constraints: unknown setting {k!r} (known: {', '.join(names)})")
        out[k] = _time(v) if k == "flat_by" else (None if v is None else int(v) if names[k] == "int" else float(v))
    return out


def path() -> Path:
    return Path(os.getenv("JARVIS_CONSTRAINTS_FILE") or FILE)


def load(p: Path | None = None) -> Constraints:
    """The owner's limits (research/constraints.toml); the built-in defaults when the file does not exist."""
    p = Path(p) if p else path()
    if not p.exists():
        return Constraints()
    with p.open("rb") as fh:
        return Constraints(**_coerce(tomllib.load(fh).get("constraints", {})))


def tighten(c: Constraints, over: dict | None) -> Constraints:
    """`c` with a strategy's [constraints] applied: a limit may only move tighter (a larger value is refused, not ignored, so nobody believes it
    took effect).  The reward's cvar settings are not limits and may be set either way."""
    o = _coerce(over or {})
    for k, v in o.items():
        if k in TIGHTER_IS_LOWER and v is not None and getattr(c, k) is not None and v > getattr(c, k):
            raise ValueError(f"constraints.{k} = {v} is looser than the owner's limit {getattr(c, k)} (research/constraints.toml): "
                             "a strategy may only tighten the limits")
    if o.get("max_premium_per_trade") is not None and "max_premium_straddle" not in o:       # a strategy's own premium cap holds for its straddles too
        o["max_premium_straddle"] = min(o["max_premium_per_trade"], c.max_premium_straddle)
    return replace(c, **o)


def premium_limit(c: Constraints, right) -> float:
    return c.max_premium_straddle if str(right or "").lower() == "straddle" else c.max_premium_per_trade


def for_config(config: dict, base: Constraints | None = None) -> Constraints:
    return tighten(base or load(), config.get("constraints"))


def clamp(config: dict, c: Constraints) -> dict:
    """A copy of the strategy settings with every limit the engine enforces brought inside the constraints."""
    out = copy.deepcopy(config)
    r, e, x = (out.setdefault(k, {}) for k in ("risk", "entry", "exit"))
    r["max_lots"] = min(int(r.get("max_lots", 50)), c.max_lots)
    r["daily_loss_budget"] = min(float(r.get("daily_loss_budget", 100_000.0)), c.daily_loss_stop)    # the daily stop: no new entry past it
    r["size_by"] = "lots"                                     # 1 to max_lots by conviction; the daily stop no longer caps a trade's risk
    prem, right = r.get("max_premium"), out.get("instrument", {}).get("right")
    cap = premium_limit(c, right)
    r["max_premium"] = min(float(prem), cap) if prem else cap
    if str(right or "").lower() == "straddle":
        r["max_lots"] = min(r["max_lots"], 1)                 # the larger premium is for one lot of two options, not for more lots
    if c.max_risk_per_trade is not None:
        mr = r.get("max_risk")
        r["max_risk"] = min(float(mr), c.max_risk_per_trade) if mr else c.max_risk_per_trade
    e["max_trades_per_day"] = min(int(e.get("max_trades_per_day", 3)), c.max_trades_per_day)
    hold = x.get("max_hold_minutes")
    x["max_hold_minutes"] = min(int(hold), c.max_hold_minutes) if hold else min(DEFAULT_HOLD_MINUTES, c.max_hold_minutes)
    flat = min(_time(x.get("flat_at", "15:15")), c.flat_by)
    x["flat_at"] = flat.strftime("%H:%M")
    win = e.get("window")
    if win:
        e["window"] = [win[0], min(_time(win[1]), flat).strftime("%H:%M")]
    return out


def _ist_time(ts) -> time:
    t = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    if getattr(t, "tzinfo", None) is not None:
        t = t.replace(tzinfo=None) - (t.utcoffset() or timedelta(0))
    return (t + IST).time()


def breaches(result, c: Constraints) -> list:
    """Every limit the trades broke, in words (empty: feasible)."""
    from backtester import report
    out = []
    trades = list(result.trades)
    big = [t for t in trades if t.lots > c.max_lots]
    if big:
        out.append(f"max_lots: {len(big)} trade(s) with more than {c.max_lots} lots (up to {max(t.lots for t in big)})")
    dear = [t for t in trades if t.kind == "option" and t.entry_price * t.lot_size * t.lots > premium_limit(c, t.right) + 1e-6]
    if dear:
        out.append(f"max_premium_per_trade: {len(dear)} option trade(s) paid more than the limit (Rs {c.max_premium_per_trade:,.0f}, a straddle Rs {c.max_premium_straddle:,.0f}) "
                   f"(up to Rs {max(t.entry_price * t.lot_size * t.lots for t in dear):,.0f})")
    risky = [t for t in trades if c.max_risk_per_trade is not None and t.planned_risk > c.max_risk_per_trade + 1e-6]
    if risky:
        out.append(f"max_risk_per_trade: {len(risky)} trade(s) planned to risk more than Rs {c.max_risk_per_trade:,.0f} "
                   f"(up to Rs {max(t.planned_risk for t in risky):,.0f})")
    events = sorted([(t.entry_at, 1, t.lots) for t in trades] + [(t.exit_at, 0, -t.lots) for t in trades if t.exit_at is not None])
    held = peak = 0
    for _, _, d in events:                                   # exits sort before entries at the same minute
        held += d
        peak = max(peak, held)
    if peak > c.max_total_lots:
        out.append(f"max_total_lots: {peak} lots open at once, more than {c.max_total_lots}")
    limit = timedelta(minutes=c.max_hold_minutes) + FILL_GRACE
    long_ = [t for t in trades if t.exit_at is not None and t.exit_at - t.entry_at > limit]
    if long_:
        out.append(f"max_hold_minutes: {len(long_)} trade(s) held longer than {c.max_hold_minutes} minutes")
    flat = (datetime.combine(datetime.min, c.flat_by) + FILL_GRACE).time()
    late = [t for t in trades if t.exit_at is None or _ist_time(t.exit_at) > flat]
    if late:
        out.append(f"flat_by: {len(late)} trade(s) still open after {c.flat_by.strftime('%H:%M')} IST")
    days = report.daily_frame(result)
    if len(days):
        busy = days[days["trades"] > c.max_trades_per_day]
        if len(busy):
            out.append(f"max_trades_per_day: {len(busy)} day(s) with more than {c.max_trades_per_day} trades (up to {int(busy['trades'].max())})")
        bad = days[days["net"] < -c.daily_loss_stop - 1e-6]
        if len(bad):
            out.append(f"daily_loss_stop: {len(bad)} day(s) lost more than Rs {c.daily_loss_stop:,.0f} (worst Rs {-bad['net'].min():,.0f})")
        dd = -float(days["drawdown"].min())
        if dd > c.max_drawdown + 1e-6:
            out.append(f"max_drawdown: Rs {dd:,.0f}, more than Rs {c.max_drawdown:,.0f}")
    return out


def cvar(daily: list, alpha: float) -> float:
    """The mean loss of the worst `alpha` of days (at least one day), as a positive number; 0 when those days made money."""
    if not daily:
        return 0.0
    k = max(1, math.ceil(alpha * len(daily)))
    tail = sorted(daily)[:k]
    return max(0.0, -sum(tail) / k)


def reward(result, c: Constraints | None = None, min_trades: int = 1) -> dict:
    """The optimiser's score of one run: infeasible (with the reasons) on any breach, else net - lambda x CVaR(alpha) of daily net."""
    from backtester import report
    c = c or load()
    daily = [float(x) for x in report.daily_frame(result)["net"]] if result.days else []
    reasons = breaches(result, c)
    if len(result.trades) < min_trades:
        reasons.append(f"trades: {len(result.trades)}, fewer than {min_trades}")
    mean = sum(daily) / len(daily) if daily else 0.0
    tail = cvar(daily, c.cvar_alpha)
    return {"feasible": not reasons, "reasons": reasons, "reward": round(sum(daily) - c.cvar_lambda * tail, 4), "mean_daily_net": round(mean, 4),
            "cvar": round(tail, 4), "net": round(sum(daily), 2), "days": len(daily), "trades": len(result.trades)}
