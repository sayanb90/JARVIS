"""
The simulation (SCRUM-217): a strategy (backtester/spec.py) replayed minute by minute over historical prices and signals.

Timing, so nothing is known early:
  * a decision is made at the close of a minute bar (bar start + 1 minute) from signal values whose known_at is at or before it;
  * it is filled at the open of the traded contract's next bar (within FILL_WINDOW minutes; no bar in that time: no trade), worse by the half-spread;
  * a stop or target is checked on every bar's high and low: when both are inside one bar the stop is taken (we cannot know which came first); a bar that
    opens past the stop fills at its open (the gap is a real loss, beyond the planned risk);
  * exit conditions, the time stop and the flat time are decided at a bar's close and filled at the next bar's open; the day's last bar closes anything open.

Risk and size:
  * planned rupee risk of one lot = entry price x stop_loss_pct x lot size (a bought option without a stop: the whole premium);
  * a trade may plan to lose at most  daily_loss_budget x max_trade_fraction x conviction scale,  and never more than what is left of the day's budget;
  * lots = that amount / risk of one lot, rounded down, at most max_lots; fewer than one lot: no trade (recorded as skipped);
  * once the day's realised loss reaches the budget, no new entry that day.
Conviction: the mean margin of the entry conditions past their thresholds (spec.Condition.margin), mapped to a size scale by the tiers.
No market impact: positions are assumed small against the book (owner, 25 Nov 2026: within 2-3 % of the book's volume).  One position at a time.

Bought options (SCRUM-341): a call or a put, or a long straddle (the call and the put of one strike, right = "straddle").  A straddle is traded as one
contract whose price is the sum of the two premiums: each minute's open and close are the sums; its low is the sum of the two lows and its high the
larger of its open and close (we cannot know when in the minute each leg made its low or high, so a stop is judged on the worst case and a target
on the safe one).  Each leg pays its own half-spread and its own costs (two orders a side).  Every fill records where its half-spread came from:
"measured" (backtester/spreads.py, the bucket of its premium, moneyness, days to expiry and time of day), "fixed" (half_spread_*), or "none" (a
limit fill).

Every decision (entry rule, conviction, size, the day's budget and trade count, the window, exits, time stop, flat time, stop and target levels) is
made by backtester/rules.py, the code the paper trader runs too (SCRUM-242).  What stays here is the simulation of the market: which contract, which
bar fills, a bar's high and low against the stop and target, gaps, the half-spread and costs.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from backtester import rules
from backtester.data import STRADDLE, Prices, signal_panel
from backtester.spec import Strategy
from trading.costs import fill_cost

IST = timedelta(hours=5, minutes=30)
FILL_WINDOW = 3                                   # minutes to find the next bar of the traded contract


def _ist(t: pd.Timestamp) -> time:
    return rules.ist(t)


@dataclass
class Trade:
    day: date
    symbol: str
    kind: str
    direction: int
    lots: int
    lot_size: int
    decided_at: pd.Timestamp
    entry_at: pd.Timestamp
    entry_price: float
    score: float
    size_scale: float
    planned_risk: float
    exit_at: Optional[pd.Timestamp] = None
    exit_price: float = math.nan
    exit_reason: str = ""
    costs: float = 0.0
    entry_type: str = "market"
    entry_half_spread: float = 0.0                 # fraction of the price paid to cross the spread on entry (0 for a limit fill)
    exit_half_spread: float = 0.0
    strike: Optional[float] = None
    right: Optional[str] = None
    expiry: Optional[date] = None
    entry_spread: str = ""                         # where the entry's half-spread came from: measured | fixed | none (a limit fill)
    exit_spread: str = ""

    @property
    def qty(self) -> int:
        return self.lots * self.lot_size

    @property
    def gross(self) -> float:
        return (self.exit_price - self.entry_price) * self.qty * self.direction

    @property
    def net(self) -> float:
        return self.gross - self.costs


class _Contract:
    """What the spread lookup needs of a contract before a Trade exists."""

    def __init__(self, c: dict, ins):
        self.strike, self.expiry = c.get("strike"), c.get("expiry")
        self.right = ins.right if ins.kind == "option" else None


# The code of each reason an entry was skipped (SCRUM-340), from the text the engine and rules.size give.
def skip_code(reason: str, kind: str) -> str:
    r = reason or ""
    if r in ("no contract", "no bar to fill"):
        return "no_option_price" if kind == "option" else r.replace(" ", "_")
    if r.startswith("one lot's premium"):
        return "premium_above_limit"
    if r.startswith("one lot risks"):
        return "risk_above_limit"
    if r in ("conviction below the lowest tier", "no conviction to size"):
        return "low_conviction"
    if r == "limit not filled":
        return "limit_not_filled"
    if "evidence" in r:
        return "no_evidence"
    return "other"


@dataclass
class Result:
    strategy: Strategy
    trades: list = field(default_factory=list)
    skipped: list = field(default_factory=list)          # entries the rules wanted but could not size or fill, with the reason
    blocked: dict = field(default_factory=dict)          # entry signals (onsets) the day's rules did not let through: outside_window, ...
    no_signal: int = 0                                   # decisions in the entry window (flat) where an entry condition had no value
    window_decisions: int = 0                            # decisions in the entry window while flat
    days: list = field(default_factory=list)
    notes: list = field(default_factory=list)


class Backtest:
    def __init__(self, strategy: Strategy, lake, store, d0: date, d1: date, prices: Optional[Prices] = None, panel: Optional[pd.DataFrame] = None):
        """`prices` and `panel` (the signal table, indexed by decision time) can be passed in, read once and shared by many runs (a sweep, the random
        baseline): they are only read, never changed, by a run."""
        self.s, self.d0, self.d1 = strategy, d0, d1
        self.store = store
        self.prices = prices or Prices(lake, strategy.underlying, d0, d1)
        grid = self.prices.index["ts"] + pd.Timedelta(minutes=1)                                  # decision times: each bar's close
        self.panel = panel if panel is not None else signal_panel(store, strategy.underlying, d0, d1, strategy.needs(), grid).set_index("t")
        self.explain = True                                           # count blocked entry signals (off in the random-baseline runs)
        self.entry_checks = 0                                         # times the entry rule was asked (flat, inside the window and the budget)
        self.entry_signals = 0                                        # ... and said yes: the random baseline enters at the same rate
        self.spot = self.prices.index.set_index("ts")["close"]
        self.notes: list = []
        self._evidence: dict = {}                                     # day -> (weight, blend), [sizing] evidence
        self.spreads = None
        self._shares: dict = {}                                       # a straddle's call share of the premium per minute (spread and costs per leg)
        if strategy.fills.spread == "measured":
            from backtester.spreads import SpreadTable, table_path
            path = Path(strategy.fills.spread_table) if strategy.fills.spread_table else table_path(store, strategy.underlying)
            if path.exists():
                self.spreads = SpreadTable.load(path, strategy.fills.spread_quantile)
                self.notes.append(f"half-spreads measured: {path} (quantile {strategy.fills.spread_quantile})")
            else:
                self.notes.append(f"half-spreads FIXED: no measured table at {path} (python -m backtester spreads)")

    # ------------------------------------------------------------------------------------------ rules
    def _row(self, t: pd.Timestamp) -> dict:
        """The signal values known at decision time `t` (a copy: the rules may not change the shared table)."""
        rows = self.__dict__.get("_rows")
        if rows is None:                              # built once and shared with the random-baseline runs, which copy this object's __dict__
            rows = self.panel.to_dict("index") if len(self.panel.columns) else {t: {} for t in self.panel.index}
            self._rows = rows
        r = rows.get(t)
        return dict(r) if r is not None else {}

    def _day_bars(self, day: date):
        """(bar start times, closes) of the index on `day`, split once for the whole range and shared like the row cache."""
        by_day = self.__dict__.get("_by_day")
        if by_day is None:
            ix = self.prices.index
            by_day = {d: (list(g["ts"]), g["close"].to_numpy(dtype=float)) for d, g in ix.groupby(ix["ts"].dt.date, sort=False)}
            self._by_day = by_day
        return by_day.get(day, ([], None))

    def evidence(self, day: date) -> tuple:
        """(weight, blend) of the entry signals from the evidence table as of the day before (research/evidence.py), or (None, None)."""
        if day not in self._evidence:
            from research import evidence as ev
            keys, d, z = self.s.entry_keys(), day - timedelta(days=1), self.s.sizing
            self._evidence[day] = (ev.weight(keys, d, self.s.underlying, z.evidence_horizon), ev.blend(keys, d, self.s.underlying, z.evidence_horizon))
        return self._evidence[day]

    def entry_ok(self, row: dict, day: Optional[date] = None) -> tuple:
        """(the entry rule holds, conviction score).  With [sizing] evidence the score blends the conditions by their posterior edge."""
        blend = self.evidence(day)[1] if self.s.sizing.evidence and day is not None else None
        return rules.entry_signal(self.s, row, blend)

    def exit_signal(self, row: dict) -> bool:
        return rules.exit_signal(self.s, row)

    def day_rules(self, day: date) -> rules.DayRules:
        """The day's decision state; the entry rule goes through entry_ok, so a subclass (the random baseline) can replace it."""
        ev = self.evidence(day) if self.s.sizing.evidence else (None, None)
        return rules.DayRules(self.s, day, evidence=ev, entry_fn=lambda row: self.entry_ok(row, day))

    # ------------------------------------------------------------------------------------------ prices
    def _hs1(self, kind: str, price: float, t: pd.Timestamp, strike=None, right=None, expiry=None) -> tuple:
        """(half-spread of one contract's market fill as a fraction of its price, "measured" | "fixed"): measured for its bucket when there is a
        table and the bucket has quotes, else the fixed one."""
        if self.spreads is not None:
            spot = self.spot.asof(t) if len(self.spot) else None
            v = self.spreads.lookup(kind, price, t, strike, right, spot, expiry)
            if v is not None:
                return v, "measured"
        f = self.s.fills
        return (f.half_spread_fut_bps / 1e4 if kind == "future" else f.half_spread_opt_pct / 100), "fixed"

    def _share(self, t: pd.Timestamp) -> float:
        """A straddle's call share of its premium at minute `t` (or the minute before: a fill decided at a bar's close)."""
        v = self._shares.get(t)
        if v is None:
            v = self._shares.get(t - pd.Timedelta(minutes=1), 0.5)
        return float(v) if v == v else 0.5

    def _hs(self, kind: str, price: float, t: pd.Timestamp, strike=None, right=None, expiry=None) -> tuple:
        """(half-spread, source) of a market fill.  A straddle: each leg's at its own premium, weighted by its share of the sum; "measured" only
        when both legs were."""
        if right != STRADDLE:
            return self._hs1(kind, price, t, strike, right, expiry)
        w = self._share(t)
        a, sa = self._hs1(kind, price * w, t, strike, "CE", expiry)
        b, sb = self._hs1(kind, price * (1 - w), t, strike, "PE", expiry)
        return w * a + (1 - w) * b, ("measured" if sa == sb == "measured" else "fixed")

    def _fill(self, raw: float, side: int, kind: str, t: pd.Timestamp, pos=None) -> tuple:
        """A market fill at `raw`, worse by the half-spread: a buy pays more, a sell gets less.  Returns (price, half-spread, its source)."""
        hs, src = self._hs(kind, raw, t, *((pos.strike, pos.right, pos.expiry) if pos is not None else (None, None, None)))
        return raw * (1 + side * hs), hs, src

    def _cost(self, kind: str, side: int, price: float, qty: int, day: date, right=None, t: Optional[pd.Timestamp] = None) -> float:
        """Brokerage, taxes and charges of one fill; a straddle is two orders, each on its own leg's premium."""
        k = "fut" if kind == "future" else "opt"
        if right == STRADDLE:
            w = self._share(t) if t is not None else 0.5
            return sum(fill_cost(k, side, price * x, qty, day, broker=self.s.broker).total for x in (w, 1 - w))
        return fill_cost(k, side, price, qty, day, broker=self.s.broker).total

    def _contract_bars(self, c: dict, day: date) -> pd.DataFrame:
        """The minutes of the contract a rule trades: one contract's, or a straddle's (the sum of its legs, on the minutes both traded)."""
        if "legs" not in c:
            return self.prices.bars(c["symbol"], day)
        ce, pe = (self.prices.bars(x, day) for x in c["legs"])
        m = ce[["ts", "open", "high", "low", "close"]].merge(pe[["ts", "open", "high", "low", "close"]], on="ts", suffixes=("_c", "_p"))
        o, cl = (m["open_c"] + m["open_p"]).astype(float), (m["close_c"] + m["close_p"]).astype(float)
        out = pd.DataFrame({"ts": m["ts"], "symbol": c["symbol"], "open": o, "high": np.maximum(o, cl), "low": (m["low_c"] + m["low_p"]).astype(float),
                            "close": cl})
        with np.errstate(invalid="ignore", divide="ignore"):
            self._shares = dict(zip(m["ts"], ((m["open_c"] + m["close_c"]) / (o + cl)).to_numpy(dtype=float)))
        return out.reset_index(drop=True)

    # ------------------------------------------------------------------------------------------ one day
    def run_day(self, day: date, res: Result) -> None:
        times, closes = self._day_bars(day)
        if not len(times):
            return
        dr = self.day_rules(day)
        pos = None
        bars = None                                                   # the traded contract's minutes, indexed by ts
        minute = pd.Timedelta(minutes=1)
        held_before = False                                           # explain: did the entry rule hold at the previous flat decision
        explain = getattr(self, "explain", True)
        keys = self.s.entry_keys() if explain else []
        for k, ts in enumerate(times):
            t_dec = ts + minute
            row = self._row(t_dec)
            if pos is not None:
                pos = self._manage(pos, bars, ts, t_dec, row, day, dr, res)
                held_before = False
                continue
            if not dr.may_enter(t_dec):
                if explain:                                           # an entry signal the day's rules stopped: counted once per onset
                    holds = rules.entry_signal(self.s, row)[0]
                    if holds and not held_before:
                        why = dr.blocked(t_dec)
                        res.blocked[why] = res.blocked.get(why, 0) + 1
                    held_before = holds
                continue
            if explain:
                res.window_decisions += 1
                if any(row.get(key) is None or row.get(key) != row.get(key) for key in keys):
                    res.no_signal += 1
            ok, score = dr.entry(row)
            held_before = bool(ok)
            self.entry_checks += 1
            self.entry_signals += int(ok)
            if ok:
                pos, bars = self._enter(day, t_dec, float(closes[k]), score, dr, res)
                if pos is not None:
                    dr.opened()
        if pos is not None:                                            # the index ended before the contract: close at its last bar
            last = bars.iloc[-1]
            px, hs, src = self._fill(float(last["close"]), -pos.direction, pos.kind, last["ts"], pos)
            self._close(pos, last["ts"] + pd.Timedelta(minutes=1), px, "day end", day, hs, src)
            dr.closed(pos.net)
            res.trades.append(pos)
        res.days.append(day)

    def _enter(self, day: date, t_dec: pd.Timestamp, spot: float, score: float, dr: rules.DayRules, res: Result):
        ins = self.s.instrument
        scale = dr.scale(score)
        why, extra = None, {}
        c = self.prices.choose(ins.kind, day, spot, ins.right, ins.strike_offset, ins.expiry, ins.min_days_to_expiry)
        if c is None:
            why = "no contract"
        else:
            bars = self._contract_bars(c, day)
            horizon = max(FILL_WINDOW, self.s.fills.limit_ttl_minutes if self.s.fills.entry == "limit" else 0)
            nxt = bars[(bars["ts"] >= t_dec) & (bars["ts"] < t_dec + pd.Timedelta(minutes=horizon))] if len(bars) else bars
            if not len(nxt):
                why = "no bar to fill"
            elif scale <= 0:
                why = "conviction below the lowest tier"
            else:
                fill = self._entry_fill(bars, t_dec, ins, c)
                if fill is None:
                    why = "limit not filled"
                else:
                    fill_ts, px, hs, kind_of_fill, src = fill
                    z = dr.size(px, c["lot_size"], scale)                        # sized at the fill price
                    if z.why:
                        why = z.why
                        extra = {"one_lot_rs": round((px if skip_code(why, ins.kind) == "premium_above_limit" else z.per_unit) * c["lot_size"], 2),
                                 "limit_rs": z.allowed if z.allowed != math.inf else None}
                    else:
                        t = Trade(day, c["symbol"], ins.kind, ins.direction, z.lots, c["lot_size"], t_dec, fill_ts, px, score, scale,
                                  z.planned_risk, entry_type=kind_of_fill, entry_half_spread=hs, strike=c.get("strike"),
                                  right=ins.right if ins.kind == "option" else None, expiry=c.get("expiry"), entry_spread=src)
                        t.costs = self._cost(ins.kind, ins.direction, px, t.qty, day, t.right, fill_ts)
                        return t, bars.set_index("ts", drop=False)
        res.skipped.append({"day": day, "decided_at": t_dec, "score": score, "reason": why, "code": skip_code(why, ins.kind), **extra})
        return None, None

    def _entry_fill(self, bars: pd.DataFrame, t_dec: pd.Timestamp, ins, c: dict):
        """(bar ts, price, half-spread paid, "market" | "limit") or None.  Market: the next bar's open, worse by the half-spread.  Limit:
        `limit_offset_pct` better than the contract's last close at the decision; filled at the limit only by a bar within `limit_ttl_minutes` that
        trades through it (a buy: low below the limit; a bar opening beyond it fills at its open), never on a touch, and no spread is paid."""
        f, d = self.s.fills, ins.direction
        if f.entry == "market":
            nxt = bars[(bars["ts"] >= t_dec) & (bars["ts"] < t_dec + pd.Timedelta(minutes=FILL_WINDOW))]
            b = nxt.iloc[0]
            px, hs, src = self._fill(float(b["open"]), d, ins.kind, b["ts"], _Contract(c, ins))
            return b["ts"], px, hs, "market", src
        before = bars[bars["ts"] < t_dec]
        ref = float(before["close"].iloc[-1]) if len(before) else float(bars[bars["ts"] >= t_dec]["open"].iloc[0])
        limit = ref * (1 - d * f.limit_offset_pct / 100)
        window = bars[(bars["ts"] >= t_dec) & (bars["ts"] < t_dec + pd.Timedelta(minutes=f.limit_ttl_minutes))]
        for b in window.itertuples(index=False):
            if d > 0 and b.open < limit:
                return b.ts, float(b.open), 0.0, "limit", "none"
            if d < 0 and b.open > limit:
                return b.ts, float(b.open), 0.0, "limit", "none"
            if (d > 0 and b.low < limit) or (d < 0 and b.high > limit):
                return b.ts, limit, 0.0, "limit", "none"
        return None

    def _levels(self, pos: Trade) -> tuple:
        return rules.levels(self.s, pos.entry_price, pos.direction)

    def _manage(self, pos: Trade, bars: pd.DataFrame, ts: pd.Timestamp, t_dec: pd.Timestamp, row: dict, day: date, dr: rules.DayRules, res: Result):
        """One minute of an open position: stop and target on the bar, then the close-of-bar exits.  Returns the position, or None once closed."""
        s = self.s
        if ts < pos.entry_at:
            return pos
        held = self.__dict__.get("_held")
        if held is None or held[0] is not bars:                       # the traded contract's bars as plain numbers, once per position
            held = self._held = (bars, dict(zip(bars.index, zip(bars["open"].astype(float), bars["high"].astype(float),
                                                                bars["low"].astype(float), bars["close"].astype(float)))))
        ohlc = held[1]
        b4 = ohlc.get(ts)
        if b4 is None:
            return pos
        stop, target = self._levels(pos)
        d = pos.direction
        o, h, l, c_ = b4
        hit = None
        as_limit = s.fills.target_as_limit
        if stop is not None and ((d > 0 and l <= stop) or (d < 0 and h >= stop)):
            gap = (d > 0 and o <= stop) or (d < 0 and o >= stop)
            hit = ("stop", o if gap else stop, False)
        elif target is not None and (((d > 0 and h > target) or (d < 0 and l < target)) if as_limit
                                     else ((d > 0 and h >= target) or (d < 0 and l <= target))):
            gap = (d > 0 and o >= target) or (d < 0 and o <= target)
            hit = ("target", o if gap else target, as_limit)           # a resting limit fills at its price (or a better open): no spread
        if hit:
            px, hs, src = (hit[1], 0.0, "none") if hit[2] else self._fill(hit[1], -d, pos.kind, ts, pos)
            self._close(pos, ts, px, hit[0], day, hs, src)
            res.trades.append(pos)
            dr.closed(pos.net)
            return None
        reason = dr.exit_reason(row, t_dec, pos.entry_at)
        if reason:
            later = bars[bars["ts"] >= t_dec]
            if len(later):
                nb = later.iloc[0]
                px, hs, src = self._fill(float(nb["open"]), -d, pos.kind, nb["ts"], pos)
                self._close(pos, nb["ts"], px, reason, day, hs, src)
            else:
                px, hs, src = self._fill(c_, -d, pos.kind, ts, pos)
                self._close(pos, ts + pd.Timedelta(minutes=1), px, reason + " (last bar)", day, hs, src)
            res.trades.append(pos)
            dr.closed(pos.net)
            return None
        return pos

    def _close(self, pos: Trade, at: pd.Timestamp, price: float, reason: str, day: date, hs: float = 0.0, src: str = "none") -> None:
        pos.exit_at, pos.exit_price, pos.exit_reason, pos.exit_half_spread, pos.exit_spread = at, price, reason, hs, src
        pos.costs += self._cost(pos.kind, -pos.direction, price, pos.qty, day, pos.right, at)

    # ------------------------------------------------------------------------------------------ the range
    def run(self, log=None) -> Result:
        res = Result(self.s, notes=list(self.notes))
        for day in self.prices.days():
            if self.d0 <= day <= self.d1:
                self.run_day(day, res)
                if log:
                    log(day, len(res.trades))
        return res
