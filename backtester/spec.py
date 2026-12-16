"""
A backtest strategy, written as a TOML file (SCRUM-217).  One file says what to trade, when to enter, when to leave, and how much risk to take:

  name = "fut_flow_long"
  underlying = "NIFTY"
  broker = "zerodha"                         # zerodha | upstox (brokerage schedule; statutory charges are the same)

  [instrument]
  kind = "future"                            # future | option
  side = "buy"                               # buy | sell (sell: futures only; options are bought, never sold, SCRUM-238)
  right = "CE"                               # option only: CE | PE | straddle (the call and the put of one strike, bought together, SCRUM-341)
  strike = "atm"                             # option only: atm, atm+1, atm-2 ... (strike steps from the money)
  expiry = "nearest"                         # nearest | next | monthly
  min_days_to_expiry = 0                     # skip contracts expiring sooner (0: same-day expiry allowed)

  [entry]                                    # every condition in `all`, and at least one in `any` when it is not empty
  all = [{ signal = "noise_band", column = "z", op = ">", value = 1.5, scale = 0.5 }]
  any = []
  window = ["09:30", "14:45"]                # IST: entries only between these times
  max_trades_per_day = 3

  [exit]                                     # whichever comes first
  any = [{ signal = "noise_band", column = "z", op = "<", value = 0.0 }]
  stop_loss_pct = 0.004                      # adverse move, fraction of the entry price (options: of the premium)
  take_profit_pct = 0.008
  # max_hold_minutes = 90                   # optional time stop, off by default: exits come from the signals, the stop and the target
  flat_at = "15:15"                          # IST

  [risk]
  daily_loss_budget = 100000                 # rupees: no new entry once the day's realised loss reaches it
  max_trade_fraction = 0.6                   # no trade may risk more than this share of the budget
  max_lots = 50

  [sizing]                                   # optional (SCRUM-236)
  evidence = false                           # true: lots x the point-in-time evidence weight of the entry signals (research/evidence.py,
                                             # the table as of the day before), and the conviction score blends the conditions by posterior edge
  # evidence_horizon = "15m"                 # the horizon whose weight counts (default: each column's best-weighted horizon)

  [constraints]                              # optional (SCRUM-238): tighten the owner's limits in research/constraints.toml for this
  max_lots = 1                               # strategy (backtester/constraints.py); a looser value is refused.  The optimiser applies them.

  [conviction]                               # score = mean over the entry conditions of how far past the threshold, in `scale` units
  tiers = [{ min_score = 0.0, scale = 0.5 }, { min_score = 1.0, scale = 0.75 }, { min_score = 2.0, scale = 1.0 }]

  [fills]
  half_spread_fut_bps = 1.0                  # paid on every market fill, against us: futures in basis points of price
  half_spread_opt_pct = 0.5                  # options in percent of the premium
  spread = "fixed"                           # or "measured": per fill from the tick era's quotes (python -m backtester spreads), these as fallback
  spread_quantile = 0.5
  entry = "market"                           # or "limit": limit_offset_pct better than the decision price, filled only when a bar trades through it
  limit_offset_pct = 0.1
  limit_ttl_minutes = 5
  target_as_limit = false

A condition reads one column of one signal, as known at the decision time (the signal's known_at), never later.
"""

from __future__ import annotations

import operator
import tomllib
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Optional

OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le, "==": operator.eq, "!=": operator.ne}


@dataclass(frozen=True)
class Condition:
    signal: str
    column: str
    op: str
    value: float
    scale: Optional[float] = None              # units for the conviction margin (default: |value|, or 1 when the value is 0)

    def __post_init__(self):
        if self.op not in OPS:
            raise ValueError(f"condition {self.signal}.{self.column}: op {self.op!r} not in {sorted(OPS)}")

    @property
    def key(self) -> str:
        return f"{self.signal}.{self.column}"

    def holds(self, x: float) -> bool:
        return x == x and bool(OPS[self.op](x, self.value))              # NaN never holds

    def margin(self, x: float) -> float:
        """How far past the threshold, in `scale` units (0 at the threshold, larger the further on the right side)."""
        s = abs(self.scale) if self.scale else (abs(self.value) or 1.0)
        d = (x - self.value) if self.op in (">", ">=") else (self.value - x) if self.op in ("<", "<=") else 0.0
        return d / s


@dataclass
class Instrument:
    kind: str = "future"
    side: str = "buy"
    right: str = "CE"
    strike: str = "atm"
    expiry: str = "nearest"
    min_days_to_expiry: int = 0

    @property
    def direction(self) -> int:
        return 1 if self.side == "buy" else -1

    @property
    def strike_offset(self) -> int:
        s = self.strike.replace(" ", "").lower()
        if s == "atm":
            return 0
        if s.startswith("atm"):
            return int(s[3:])
        raise ValueError(f"strike {self.strike!r}: use atm, atm+N or atm-N")


@dataclass
class Entry:
    all: list = field(default_factory=list)
    any: list = field(default_factory=list)
    window: tuple = (time(9, 20), time(15, 0))
    max_trades_per_day: int = 3


@dataclass
class Exit:
    any: list = field(default_factory=list)
    stop_loss_pct: Optional[float] = None
    take_profit_pct: Optional[float] = None
    max_hold_minutes: Optional[int] = None
    flat_at: time = time(15, 15)


@dataclass
class Risk:
    daily_loss_budget: float = 100_000.0
    max_trade_fraction: float = 0.6
    max_lots: int = 50
    size_by: str = "budget"                       # budget: lots from the rupee risk at the stop | lots: 1 to max_lots by conviction (SCRUM-338)
    max_premium: Optional[float] = None           # lots sizing, bought options: the most premium one trade may pay, rupees
    max_risk: Optional[float] = None              # lots sizing: the most one trade may plan to lose at its stop, rupees (None: no cap)

    def __post_init__(self):
        if self.size_by not in ("budget", "lots"):
            raise ValueError("risk.size_by must be budget or lots")


@dataclass
class Sizing:
    evidence: bool = False                        # scale lots by the evidence weight of the entry signals; blend the score by posterior edge
    evidence_horizon: Optional[str] = None        # "5m", "15m", "30m", "60m" or "close"; None: each column's best-weighted horizon


@dataclass
class Fills:
    half_spread_fut_bps: float = 1.0              # fixed half-spreads (and the fallback of a measured lookup with no bucket)
    half_spread_opt_pct: float = 0.5
    spread: str = "fixed"                         # fixed | measured (backtester/spreads.py table, built from the tick era's quotes)
    spread_quantile: float = 0.5                  # measured: 0.5 (median) or 0.75 (a cautious spread)
    spread_table: Optional[str] = None            # measured: default <store>/reports/spreads-<underlying>.parquet
    entry: str = "market"                         # market | limit
    limit_offset_pct: float = 0.0                 # limit: this much better than the price at the decision (0.1 = 0.1 %)
    limit_ttl_minutes: int = 5                    # limit: cancelled when no bar trades through it in this time
    target_as_limit: bool = False                 # the take-profit rests as a limit order: filled at the target only when a bar trades through it

    def __post_init__(self):
        if self.spread not in ("fixed", "measured"):
            raise ValueError("fills.spread must be fixed or measured")
        if self.entry not in ("market", "limit"):
            raise ValueError("fills.entry must be market or limit")


@dataclass
class Strategy:
    name: str
    underlying: str
    instrument: Instrument
    entry: Entry
    exit: Exit
    risk: Risk = field(default_factory=Risk)
    tiers: list = field(default_factory=lambda: [(0.0, 1.0)])          # [(min_score, scale)], ascending
    fills: Fills = field(default_factory=Fills)
    broker: str = "zerodha"
    sizing: Sizing = field(default_factory=Sizing)

    def __post_init__(self):
        if self.instrument.kind not in ("future", "option"):
            raise ValueError("instrument.kind must be future or option")
        if self.instrument.side not in ("buy", "sell"):
            raise ValueError("instrument.side must be buy or sell")
        if self.instrument.kind == "option" and self.instrument.side == "sell":
            raise ValueError("option selling is not allowed: buy calls or puts (side = \"buy\"), or sell futures")
        if self.instrument.kind == "option":
            r = str(self.instrument.right).strip()
            if r.lower() == "straddle":
                self.instrument.right = "straddle"
                if self.fills.entry == "limit":
                    raise ValueError("a straddle enters at market: a limit on the sum of two premiums cannot be judged from minute bars")
            elif r.upper() in ("CE", "PE"):
                self.instrument.right = r.upper()
            else:
                raise ValueError(f"instrument.right {r!r}: CE, PE or straddle")
        if not (self.entry.all or self.entry.any):
            raise ValueError("entry needs at least one condition")
        if self.instrument.side == "sell" and not self.exit.stop_loss_pct:
            raise ValueError("a sold position needs exit.stop_loss_pct: without a stop its rupee risk is not bounded")
        if self.instrument.kind == "future" and not self.exit.stop_loss_pct:
            raise ValueError("a futures position needs exit.stop_loss_pct: the risk budget sizes it from the stop")
        if not 0 < self.risk.max_trade_fraction <= 1:
            raise ValueError("risk.max_trade_fraction must be in (0, 1]")

    def conditions(self) -> list:
        return [*self.entry.all, *self.entry.any, *self.exit.any]

    def entry_keys(self) -> list:
        """'signal.column' of every entry condition, each once."""
        return sorted({c.key for c in (*self.entry.all, *self.entry.any)})

    def needs(self) -> list:
        """(signal, column) pairs the rules read, each once."""
        return sorted({(c.signal, c.column) for c in self.conditions()})

    def tier_scale(self, score: float) -> float:
        s = 0.0
        for lo, scale in self.tiers:
            if score >= lo:
                s = scale
        return s


def _t(v) -> time:
    if isinstance(v, time):
        return v
    h, m = str(v).split(":")
    return time(int(h), int(m))


def _conds(xs) -> list:
    return [Condition(str(x["signal"]), str(x["column"]), str(x["op"]), float(x["value"]), x.get("scale")) for x in xs or []]


def from_dict(d: dict) -> Strategy:
    i, e, x, r, c, f, z = (d.get(k, {}) for k in ("instrument", "entry", "exit", "risk", "conviction", "fills", "sizing"))
    tiers = sorted((float(t["min_score"]), float(t["scale"])) for t in c.get("tiers", [{"min_score": 0.0, "scale": 1.0}]))
    st = Strategy(
        name=str(d["name"]), underlying=str(d.get("underlying", "NIFTY")), broker=str(d.get("broker", "zerodha")),
        instrument=Instrument(**{k: v for k, v in i.items() if k in Instrument.__dataclass_fields__}),
        entry=Entry(all=_conds(e.get("all")), any=_conds(e.get("any")), window=tuple(_t(v) for v in e.get("window", ["09:20", "15:00"])),
                    max_trades_per_day=int(e.get("max_trades_per_day", 3))),
        exit=Exit(any=_conds(x.get("any")), stop_loss_pct=x.get("stop_loss_pct"), take_profit_pct=x.get("take_profit_pct"),
                  max_hold_minutes=x.get("max_hold_minutes"), flat_at=_t(x.get("flat_at", "15:15"))),
        risk=Risk(**{k: v for k, v in r.items() if k in Risk.__dataclass_fields__}),
        tiers=tiers, fills=Fills(**{k: v for k, v in f.items() if k in Fills.__dataclass_fields__}),
        sizing=Sizing(**{k: v for k, v in z.items() if k in Sizing.__dataclass_fields__}))
    if d.get("constraints"):
        from backtester import constraints
        constraints.for_config(d)                                     # a looser or unknown limit is an error now, not at optimisation
    st.raw = d                                                        # the settings as written: hashed into the run's manifest
    return st


def load_dict(path) -> dict:
    with open(Path(path), "rb") as fh:
        return tomllib.load(fh)


def load(path) -> Strategy:
    return from_dict(load_dict(path))


def config_hash(d: dict) -> str:
    """A short, stable hash of a strategy's settings (the TOML as a dict): two runs with the same hash ran the same rules."""
    import hashlib
    import json
    return hashlib.sha256(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()[:12]
