"""
Registry strategies on the paper trader (SCRUM-243).

`python -m trading paper --underlying NIFTY` loads every `live` strategy of the underlying from the registry (trading/registry.py) at the open and
runs each through backtester/rules.py, the code the backtester decides with:

  bus "signals-<U>", topic "signal" ──► SignalBook: per column a strategy reads, its final values with their known_at (provisional rows are
                                        never read: the process does not subscribe to them, and a message on another topic is dropped)
  every minute close t, DECIDE_GRACE_MS later ──► the values known at t ──► DayRules (the entry rule, conviction, size, the day's budget and
                                        trade count, the window, the exit signal, time stop and flat time), as the backtester at the bar's close
  bus "ticks-*" ──► quotes (fills); the index (the strike at the money); the traded contract's last price against the stop and target
  orders ──► one RiskGate for every strategy of the process (the owner's constraints: lots per contract, lots open in total, the day's loss
             stop; the kill switch; option selling refused) ──► PaperExecution: market orders at the opposite quote, buy at the ask and sell at
             the bid, after the fill delay; costs from trading/costs.py; no impact model (size stays inside the visible depth, owner 5 Dec 2026)

The contract is chosen as the backtester chooses it (backtester/data.choose_contract on the lake's contract table).  Size is computed at the
quote the order would cross; the backtester sizes at its fill (the next bar's open), so lots can differ by one at a lot boundary.

Per strategy and day, <research dir>/paper/<id>/date=D/ledger.jsonl is append-only, each line flushed and synced: start, decisions, skips,
orders, refusals, fills, closed trades, the close.  A restart reads it back: the day's trades and realised P&L count toward its budget, an
open position is managed on, an exit order that had not filled is sent again, an entry order that had not filled is recorded as cancelled
(its minute has passed).  No trade is counted twice and none is lost.

Per-strategy risk limits (SCRUM-155, trading/limits.toml, PaperLimits): the day's loss (closed trades plus the open position marked at its last
trade price), positions open, and trades per day.  A breach flattens the strategy at market (exit reason "risk limit: ..."), stops its entries
for the rest of the day and writes a "breach" line to the ledger; a restart reads it back and stays halted.

Real orders are never sent from here: this module only knows PaperExecution, and nothing here reads JARVIS_LIVE_ORDERS.
"""

from __future__ import annotations

import bisect
import json
import logging
import os
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from backtester import rules
from trading import latency
from trading.execution import Fill, Order, PaperExecution

log = logging.getLogger("trading.live")

MINUTE_NS = 60 * 10**9
DECIDE_GRACE_MS = int(os.getenv("JARVIS_PAPER_DECIDE_GRACE_MS", "2000"))   # a final row of the closing minute may still be on the bus
STALE_INTRADAY_NS = 15 * MINUTE_NS                                     # as backtester/data.py: no value older than this drives a decision
STALE_DAILY_NS = 5 * 24 * 60 * MINUTE_NS
KEEP = 256                                                            # values kept per column
ENTRY_RESEND_MINUTES = 3                                              # backtester/engine.py FILL_WINDOW: an entry no bar fills in this time is dropped


def paper_dir() -> Path:
    from research.tools import research_dir
    return research_dir() / "paper"


def _ts(ns: int) -> pd.Timestamp:
    return pd.Timestamp(int(ns))


# ---------------------------------------------------------------------------------------------- signal values
class SignalBook:
    """The final values of the columns a strategy reads, each with the time it became known, and the row as known at a decision time."""

    def __init__(self, needs: list, front_future: Optional[str] = None):
        self.cols: dict = defaultdict(set)
        for sid, col in needs:
            self.cols[sid].add(col)
        self.front_future = front_future
        self.known: dict = {}                                          # key -> [known_at ns] ascending
        self.vals: dict = {}                                           # key -> [value]
        self.stale: dict = {}                                          # key -> ns
        self.rows_in = 0

    def put(self, key: str, known_ns: int, value, stale_ns: int = STALE_INTRADAY_NS) -> None:
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        ks, vs = self.known.setdefault(key, []), self.vals.setdefault(key, [])
        i = bisect.bisect_right(ks, known_ns)
        ks.insert(i, known_ns)
        vs.insert(i, v)
        if len(ks) > KEEP:
            del ks[: len(ks) - KEEP], vs[: len(vs) - KEEP]
        self.stale.setdefault(key, stale_ns)
        if stale_ns == STALE_INTRADAY_NS:
            self.stale[key] = stale_ns                                 # a value from the bus is intraday, whatever the seed said

    def on_message(self, cols: list, rows: list, recv_ns: int) -> int:
        """Final rows from the bus.  A per-contract signal is read at the front future's row, as the backtester reads it; option rows of one
        signal and time are reduced to their median."""
        ix = {c: i for i, c in enumerate(cols)}
        if "signal" not in ix:
            return 0
        med: dict = defaultdict(list)
        n = 0
        for r in rows:
            sid = r[ix["signal"]]
            want = self.cols.get(sid)
            if not want:
                continue
            known = None
            for c in ("known_at", "t_emit"):
                if c in ix and r[ix[c]] is not None:
                    known = int(r[ix[c]])
                    break
            known = recv_ns if known is None else known
            sym = r[ix["symbol"]] if "symbol" in ix else None
            for col in want:
                if col not in ix or r[ix[col]] is None:
                    continue
                if sym and "_FUT_" not in str(sym):
                    med[(f"{sid}.{col}", known)].append(r[ix[col]])
                    continue
                if sym and self.front_future and sym != self.front_future:
                    continue
                self.put(f"{sid}.{col}", known, r[ix[col]])
                n += 1
        for (key, known), xs in med.items():
            if key not in self.known or not self.front_future:
                self.put(key, known, float(pd.Series(xs, dtype=float).median()))
                n += 1
        self.rows_in += len(rows)
        return n

    def seed(self, store, underlying: str, day: date, now_ns: int) -> None:
        """Values already known before the process started (a daily signal, the session so far after a restart), from the signal store."""
        from backtester.data import read_signal
        for sid, cols in self.cols.items():
            for col in cols:
                try:
                    s = read_signal(store, sid, underlying, day - timedelta(days=10), day, col)
                except Exception:                                      # noqa: BLE001 -- a missing or unreadable signal: nothing to seed
                    continue
                if not len(s):
                    continue
                gaps = s["known_at"].diff().dropna()
                stale = STALE_INTRADAY_NS if len(gaps) and gaps.median() < pd.Timedelta(hours=1) else STALE_DAILY_NS
                s = s[s["known_at"].astype("int64") <= now_ns].tail(KEEP)
                for k, v in zip(s["known_at"].astype("int64"), s["value"]):
                    if v == v:
                        self.put(f"{sid}.{col}", int(k), v, stale)

    def row(self, t_ns: int) -> dict:
        """Each column's newest value known at or before t, unless it is older than the column's staleness limit."""
        out = {}
        for key, ks in self.known.items():
            i = bisect.bisect_right(ks, t_ns) - 1
            if i >= 0 and t_ns - ks[i] <= self.stale[key]:
                out[key] = self.vals[key][i]
        return out


# ---------------------------------------------------------------------------------------------- the ledger
class Ledger:
    def __init__(self, sid: str, day: date, root: Optional[Path] = None):
        self.path = (root or paper_dir()) / sid / f"date={day}" / "ledger.jsonl"

    def append(self, event: str, **fields) -> dict:
        e = {"event": event, "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **fields}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as fh:
            fh.write(json.dumps(e, default=str) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return e

    def read(self) -> list:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:                                         # a line cut by a crash mid-write: everything before it stands
                log.warning("%s: unreadable line skipped", self.path)
        return out


def trades(sid: str, day: date, root: Optional[Path] = None) -> list:
    """The closed trades of one strategy and day, from its ledger."""
    return [e for e in Ledger(sid, day, root).read() if e["event"] == "trade"]


# ---------------------------------------------------------------------------------------------- per-strategy limits
LIMITS_FILE = Path(__file__).with_name("limits.toml")
RISK_REASON = "risk limit: "


@dataclass(frozen=True)
class PaperLimits:
    max_daily_loss: float
    max_open_positions: int
    max_trades_per_day: int


def paper_limits(sid: str, constraints, path: Optional[Path] = None) -> PaperLimits:
    """The limits of one strategy: trading/limits.toml's [default], then its own section, each no looser than the owner's constraints (a
    looser value raises ValueError: the strategy is not run, so nobody believes a limit took effect that did not)."""
    import tomllib
    p = Path(path or os.getenv("JARVIS_PAPER_LIMITS_FILE") or LIMITS_FILE)
    raw: dict = {}
    if p.exists():
        with p.open("rb") as fh:
            raw = tomllib.load(fh)
    d = {"max_daily_loss": float(constraints.daily_loss_stop), "max_open_positions": 1, "max_trades_per_day": int(constraints.max_trades_per_day)}
    for part in (raw.get("default", {}), raw.get(sid, {})):
        for k, v in part.items():
            if k not in d:
                raise ValueError(f"{p}: unknown limit {k!r} (one of {', '.join(d)})")
            d[k] = type(d[k])(v)
    if d["max_daily_loss"] > constraints.daily_loss_stop:
        raise ValueError(f"{p}: max_daily_loss {d['max_daily_loss']:.0f} for {sid} is looser than the owner's daily_loss_stop {constraints.daily_loss_stop:.0f}")
    if d["max_trades_per_day"] > constraints.max_trades_per_day:
        raise ValueError(f"{p}: max_trades_per_day {d['max_trades_per_day']} for {sid} is looser than the owner's {constraints.max_trades_per_day}")
    if d["max_open_positions"] < 0 or d["max_open_positions"] > 1:
        raise ValueError(f"{p}: max_open_positions {d['max_open_positions']} for {sid}: a strategy holds at most one position (0 or 1)")
    return PaperLimits(**d)


# ---------------------------------------------------------------------------------------------- one strategy
@dataclass
class Open:
    symbol: str
    kind: str                                                          # "future" | "option"
    direction: int
    lots: int
    lot_size: int
    decided_at: int                                                    # ns
    entry_id: str
    entry_fill_ns: int = 0
    entry_price: float = 0.0
    entry_cost: float = 0.0
    score: float = 0.0
    planned_risk: float = 0.0
    filled: bool = False
    exit_id: Optional[str] = None
    exit_reason: str = ""
    exit_decided_at: Optional[int] = None

    @property
    def entry_at(self) -> pd.Timestamp:
        """The minute the entry filled in: the backtester's entry_at is its fill bar, and its time stop counts from there."""
        return _ts(self.entry_fill_ns).floor("min")

    @property
    def qty(self) -> int:
        return self.lots * self.lot_size


class LiveStrategy:
    """One registry entry, running for one day."""

    def __init__(self, entry: dict, day: date, contracts: pd.DataFrame, ledger: Optional[Ledger] = None, evidence: tuple = (None, None),
                 limits: Optional[PaperLimits] = None):
        self.id, self.entry, self.day = entry["id"], entry, day
        self.st, self.constraints = rules.for_live(entry["config"])
        self.limits = limits or paper_limits(entry["id"], self.constraints)
        self.halted: Optional[str] = None                              # the breach that stopped the day, once one has
        self.dr = rules.DayRules(self.st, day, evidence=evidence)
        self.contracts = contracts
        fut = None
        try:
            from backtester.data import choose_contract
            f = choose_contract(contracts, "future", day, 0.0)
            fut = f["symbol"] if f else None
        except Exception:                                              # noqa: BLE001
            pass
        self.book = SignalBook(self.st.needs(), fut)
        self.ledger = ledger or Ledger(self.id, day)
        self.pos: Optional[Open] = None
        self.seq = 0
        self.skips = 0

    # ------------------------------------------------------------------------------------------ bookkeeping
    def _next_id(self) -> str:
        self.seq += 1
        return f"{self.id}:{self.day:%Y%m%d}:{self.seq}"

    def start(self, now_ns: Optional[int] = None) -> list:
        """Reads the day's ledger back (a restart) and writes the start line.  Returns orders to send again: an exit that had not filled, and an
        entry that had not filled when its decision is less than ENTRY_RESEND_MINUTES old (the backtester's fill window); an older one is
        cancelled."""
        events = self.ledger.read()
        again: list = []
        orders: dict = {}
        for e in events:
            if e["event"] == "order":
                orders[e["id"]] = e
                self.seq = max(self.seq, int(str(e["id"]).rsplit(":", 1)[-1]))
            elif e["event"] == "fill":
                o = orders.get(e["id"], {})
                if o.get("purpose") == "entry":
                    self.pos = Open(o["symbol"], o["kind"], o["direction"], o["lots"], o["lot_size"], o["decided_at"], e["id"], int(e["t"]),
                                    float(e["price"]), float(e["cost"]), o.get("score", 0.0), o.get("planned_risk", 0.0), filled=True)
                    self.dr.opened()
            elif e["event"] == "trade":
                self.dr.closed(float(e["net"]))
                self.pos = None
            elif e["event"] in ("refused", "cancelled") and orders.get(e["id"], {}).get("purpose") == "exit" and self.pos is not None:
                self.pos.exit_id = None
            elif e["event"] == "breach":
                self.halted = e["why"]
        filled = {e["id"] for e in events if e["event"] == "fill"}
        closed = {e["id"] for e in events if e["event"] in ("refused", "cancelled")}
        for oid, o in orders.items():
            if oid in filled or oid in closed:
                continue
            if o["purpose"] == "entry":
                fresh = now_ns is not None and now_ns - int(o["decided_at"]) < ENTRY_RESEND_MINUTES * MINUTE_NS and self.pos is None
                self.ledger.append("cancelled", id=oid, why="the process restarted before the entry filled; " +
                                   ("sent again" if fresh else f"its decision is more than {ENTRY_RESEND_MINUTES} minutes old"))
                if fresh:
                    self.pos = Open(o["symbol"], o["kind"], o["direction"], o["lots"], o["lot_size"], int(o["decided_at"]), "",
                                    score=o.get("score", 0.0), planned_risk=o.get("planned_risk", 0.0))
                    extra = {k: o[k] for k in ("direction", "score", "scale", "planned_risk", "strike", "expiry") if k in o}
                    eo = self._order("entry", o["symbol"], o["direction"], o["lots"], o["lot_size"], o["kind"], int(o["decided_at"]),
                                     resent_of=oid, **extra)
                    self.pos.entry_id = eo.id
                    again.append(eo)
            elif self.pos is not None:
                self.ledger.append("cancelled", id=oid, why="the process restarted before the exit filled; sent again")
                again.append(self._exit_order(o.get("reason", "restart"), int(o.get("decided_at") or 0)))
        self.ledger.append("start", strategy=self.id, config_hash=self.entry["config_hash"], pid=os.getpid(), resumed=bool(events),
                           trades=self.dr.trades, realised=round(self.dr.realised, 2), open=asdict(self.pos) if self.pos else None,
                           limits=asdict(self.limits), halted=self.halted)
        if self.halted and self.pos is not None and self.pos.filled and not self.pos.exit_id and not again:
            again.append(self._exit_order(RISK_REASON + self.halted.split(":")[0], now_ns or self.pos.entry_fill_ns))
        return again

    # ------------------------------------------------------------------------------------------ limits
    def unrealised(self, price: float) -> float:
        """The open position marked at `price`, net of its entry cost (0 when flat or not filled)."""
        p = self.pos
        if p is None or not p.filled:
            return 0.0
        return (price - p.entry_price) * p.qty * p.direction - p.entry_cost

    def breach(self, limit: str, why: str, t_ns: int, mark: Optional[float] = None) -> list:
        """Stops the day: the ledger gets the reason, entries stop, and an open position is closed at market."""
        if self.halted:
            return []
        self.halted = f"{limit}: {why}"
        self.ledger.append("breach", limit=limit, why=self.halted, t=int(t_ns), at_time=str(_ts(t_ns)), realised=round(self.dr.realised, 2),
                           unrealised=round(self.unrealised(mark), 2) if mark is not None else None, trades=self.dr.trades)
        log.warning("%s: risk limit breached, flattening and stopping for the day: %s", self.id, self.halted)
        p = self.pos
        if p is not None and p.filled and not p.exit_id:
            return [self._exit_order(RISK_REASON + limit, t_ns)]
        return []

    def _loss_check(self, price: float, t_ns: int) -> list:
        total = self.dr.realised + self.unrealised(price)
        if total <= -self.limits.max_daily_loss:
            return self.breach("max_daily_loss", f"the day stands at Rs {total:,.0f} (closed {self.dr.realised:,.0f}, open marked at {price}), "
                               f"the limit is Rs {self.limits.max_daily_loss:,.0f}", t_ns, price)
        return []

    def _order(self, purpose: str, symbol: str, side: int, lots: int, lot_size: int, kind: str, decided_at: int, **extra) -> Order:
        o = Order(symbol, side, lots, lot_size, kind="fut" if kind == "future" else "opt", tag=self.id, t_decide=decided_at, id=self._next_id())
        self.ledger.append("order", id=o.id, purpose=purpose, symbol=symbol, side=side, lots=lots, lot_size=lot_size, kind=kind,
                           decided_at=decided_at, decided=str(_ts(decided_at)), **extra)
        return o

    def _exit_order(self, reason: str, decided_at: int) -> Order:
        p = self.pos
        p.exit_reason, p.exit_decided_at = reason, decided_at
        o = self._order("exit", p.symbol, -p.direction, p.lots, p.lot_size, p.kind, decided_at, reason=reason, direction=p.direction)
        p.exit_id = o.id
        return o

    # ------------------------------------------------------------------------------------------ decisions
    def decide(self, t_dec: pd.Timestamp, spot: Optional[float], quotes: dict) -> list:
        """The close of one minute: an exit of the open position, or an entry when flat."""
        row = self.book.row(t_dec.value)
        p = self.pos
        if p is not None:
            if not p.filled or p.exit_id:
                return []                                              # an order is on its way
            if self.halted:                                            # a refused risk exit: sent again each minute until it fills
                return [self._exit_order(RISK_REASON + self.halted.split(":")[0], t_dec.value)]
            why = self.dr.exit_reason(row, t_dec, p.entry_at)
            return [self._exit_order(why, t_dec.value)] if why else []
        if self.halted or not self.dr.may_enter(t_dec):
            return []
        ok, score = self.dr.entry(row)
        if not ok:
            return []
        if self.dr.trades >= self.limits.max_trades_per_day:
            return self.breach("max_trades_per_day", f"an entry was wanted after {self.dr.trades} trades, the limit is "
                               f"{self.limits.max_trades_per_day}", t_dec.value)
        if self.limits.max_open_positions < 1:
            return self.breach("max_open_positions", "an entry was wanted, the limit is 0 positions", t_dec.value)
        from backtester.data import choose_contract
        ins = self.st.instrument
        sc = self.dr.scale(score)
        why, q, c = None, None, None
        if ins.kind == "option" and spot is None:
            why = "no index price for the strike"
        else:
            c = choose_contract(self.contracts, ins.kind, self.day, spot or 0.0, ins.right, ins.strike_offset, ins.expiry, ins.min_days_to_expiry)
            why = None if c is not None else "no contract"
        if c is not None:
            q = quotes.get(c["symbol"])
            if q is None:
                why = f"no quote for {c['symbol']}"
            elif sc <= 0:
                why = "conviction below the lowest tier"
        if why is None:
            price = q[1] if ins.direction > 0 else q[0]                # the quote the order would cross
            z = self.dr.size(price, c["lot_size"], sc)
            why = z.why
        if why:
            self.skips += 1
            self.ledger.append("skip", decided_at=t_dec.value, decided=str(t_dec), score=score, why=why)
            return []
        o = self._order("entry", c["symbol"], ins.direction, z.lots, c["lot_size"], ins.kind, t_dec.value, direction=ins.direction, score=score,
                        scale=sc, planned_risk=z.planned_risk, quote=list(q[:2]), strike=c.get("strike"), expiry=c.get("expiry"))
        self.pos = Open(c["symbol"], ins.kind, ins.direction, z.lots, c["lot_size"], t_dec.value, o.id, score=score, planned_risk=z.planned_risk)
        return [o]

    def on_price(self, symbol: str, price: float, t_ns: int) -> list:
        """A trade price of the open contract against the stop and the target."""
        p = self.pos
        if p is None or not p.filled or p.exit_id or symbol != p.symbol or t_ns < p.entry_fill_ns:
            return []
        hit = rules.touched(self.st, p.entry_price, p.direction, price)
        if hit:
            return [self._exit_order(hit, t_ns)]
        return self._loss_check(price, t_ns)

    # ------------------------------------------------------------------------------------------ fills
    def on_fill(self, f: Fill) -> list:
        """Books a fill; returns orders it calls for (the exit of an entry that filled after a breach)."""
        p = self.pos
        self.ledger.append("fill", id=f.order_id, symbol=f.symbol, side=f.side, qty=f.qty, price=f.price, cost=round(f.cost, 4), t=f.t,
                           filled=str(_ts(f.t)))
        if p is None:
            return []
        if f.order_id == p.entry_id:
            p.filled, p.entry_fill_ns, p.entry_price, p.entry_cost = True, f.t, f.price, f.cost
            self.dr.opened()
            if self.halted:
                return [self._exit_order(RISK_REASON + self.halted.split(":")[0], f.t)]
            return self._loss_check(f.price, f.t)
        elif f.order_id == p.exit_id:
            gross = (f.price - p.entry_price) * p.qty * p.direction
            costs = p.entry_cost + f.cost
            net = gross - costs
            self.ledger.append("trade", symbol=p.symbol, kind=p.kind, direction=p.direction, lots=p.lots, lot_size=p.lot_size,
                               decided_at=p.decided_at, entry_at=str(_ts(p.entry_fill_ns)), entry_price=p.entry_price,
                               exit_decided_at=p.exit_decided_at, exit_at=str(_ts(f.t)), exit_price=f.price, exit_reason=p.exit_reason,
                               score=p.score, planned_risk=p.planned_risk, gross=round(gross, 2), costs=round(costs, 2), net=round(net, 2))
            self.dr.closed(net)
            self.pos = None
            if self.dr.realised <= -self.limits.max_daily_loss:
                self.breach("max_daily_loss", f"the day's closed trades stand at Rs {self.dr.realised:,.0f}, the limit is "
                            f"Rs {self.limits.max_daily_loss:,.0f}", f.t)
        return []

    def on_refused(self, order: Order, why: str) -> None:
        self.ledger.append("refused", id=order.id, why=why)
        p = self.pos
        if p is None:
            return
        if order.id == p.entry_id:
            self.pos = None                                            # no position; the minute has passed
        elif order.id == p.exit_id:
            p.exit_id = None                                           # still open: the exit is decided again at the next minute


# ---------------------------------------------------------------------------------------------- every strategy of a process
class Desk:
    """Every live strategy of the process, of one or more underlyings, behind one RiskGate and one PaperExecution: the owner's limits (lots
    open, the day's loss stop, the kill switch) count every strategy together."""

    def __init__(self, underlyings, day: date, strategies: list, execution: PaperExecution, logs: Path, skipped: Optional[list] = None,
                 clock=None):
        from signals.options.core import INDEX_SYMBOL
        self.underlyings = [underlyings] if isinstance(underlyings, str) else list(underlyings)
        self.day, self.strats, self.ex = day, list(strategies), execution
        self.logs = Path(logs)
        self.index_of = {INDEX_SYMBOL[u]: u for u in self.underlyings if u in INDEX_SYMBOL}
        self.spot: dict = {u: deque(maxlen=4096) for u in self.underlyings}   # underlying -> (t ns, index price)
        self.next_dec: Optional[int] = None                            # ns of the next minute close to decide
        self.by_order: dict = {}                                       # order id -> strategy
        self.pending_lat: dict = {}
        self.skipped = list(skipped or [])                             # [(id, why)] live entries that were not loaded
        self.signal_rows = 0
        import time
        self.clock = clock or time.time_ns                             # the send time of an order (a test replays a day on its own clock)

    def start(self, now_ns: int) -> None:
        """Reads each strategy's ledger back (a restart): open positions and the day's realised P&L go back into the execution, so the risk
        limits (lots open, the day's loss stop, closing a bought option) see them; then the exits that had not filled are sent again."""
        from trading.execution import Position
        self.next_dec = (now_ns // MINUTE_NS + 1) * MINUTE_NS
        again = {}
        for s in self.strats:
            again[s.id] = s.start(now_ns)
            if s.dr.realised:
                self.ex.positions[f"carried:{s.id}"] = Position(realised=s.dr.realised)    # the day's closed trades, net of their costs
            p = s.pos
            if p is not None and p.filled:
                self.ex._book(Fill(p.entry_id, p.symbol, p.direction, p.qty, p.entry_price, p.entry_fill_ns, p.entry_cost), p.direction * p.lots)
        for s in self.strats:
            self._submit(s, again[s.id], now_ns)

    def spot_at(self, underlying: str, t_ns: int) -> Optional[float]:
        """The index's last price at or before t: the backtester's spot is the index bar's close at the decision."""
        q = self.spot.get(underlying) or ()
        ts = [x[0] for x in q]
        i = bisect.bisect_right(ts, t_ns) - 1
        return q[i][1] if i >= 0 else None

    def on_tick_rows(self, cols: list, rows: list, now_ns: int) -> None:
        ix = {c: i for i, c in enumerate(cols)}
        for r in rows:
            sym = r[ix["symbol"]]
            t = r[ix["fts"]] if "fts" in ix and r[ix["fts"]] is not None else now_ns
            t = int(t)
            if "bid" in ix and "ask" in ix and r[ix["bid"]] is not None and r[ix["ask"]] is not None:
                self.ex.on_quote(sym, float(r[ix["bid"]]), float(r[ix["ask"]]), t)
            px = r[ix["ltp"]] if "ltp" in ix else None
            if px is None:
                continue
            px = float(px)
            u = self.index_of.get(sym)
            if u is not None:
                self.spot[u].append((t, px))
            for s in self.strats:
                self._submit(s, s.on_price(sym, px, t), now_ns)

    def on_signal_rows(self, msg: dict, now_ns: int, topic: str = "signal") -> None:
        """Final rows from an engine's bus ("signals-<U>"): to the strategies of that underlying."""
        if topic != "signal":                                          # a provisional row never reaches a decision
            return
        self.signal_rows += len(msg.get("rows", []))
        pub = str(msg.get("pub") or "")
        u = pub.split("-", 1)[1] if pub.startswith("signals-") else None
        for s in self.strats:
            if u is None or s.st.underlying == u:
                s.book.on_message(msg["cols"], msg["rows"], now_ns)

    def on_clock(self, now_ns: int) -> None:
        """Decides every minute close whose grace has passed, in order."""
        if self.next_dec is None:
            self.next_dec = (now_ns // MINUTE_NS + 1) * MINUTE_NS
        while now_ns >= self.next_dec + DECIDE_GRACE_MS * 10**6:
            t = _ts(self.next_dec)
            for s in self.strats:
                try:
                    self._submit(s, s.decide(t, self.spot_at(s.st.underlying, self.next_dec), self.ex.quotes), now_ns)
                except Exception:                                      # noqa: BLE001 -- one strategy's error must not stop the others
                    log.exception("%s: the decision at %s failed; continuing", s.id, t)
            self.next_dec += MINUTE_NS

    def _submit(self, s: LiveStrategy, orders: list, now_ns: int) -> None:
        for o in orders:
            rec = latency.LatencyRecord(decision=s.id, symbol=o.symbol, t_decide=o.t_decide or now_ns)
            sent = self.clock()
            try:
                oid = self.ex.submit(o, sent)
            except RuntimeError as err:
                s.on_refused(o, str(err))
                continue
            rec.t_sent = sent
            self.by_order[oid] = s
            self.pending_lat[oid] = rec

    def poll(self, now_ns: int) -> list:
        fills = self.ex.poll(now_ns)
        done = []
        for f in fills:
            s = self.by_order.pop(f.order_id, None)
            if s is not None:
                self._submit(s, s.on_fill(f), now_ns)
            rec = self.pending_lat.pop(f.order_id, None)
            if rec is not None:
                rec.t_ack = f.t
                done.append(rec)
        if done:
            latency.append(done, self.logs, self.day)
        return fills

    def close(self) -> dict:
        out = {"event": "close", "strategies": {}, "pnl": round(self.ex.pnl(), 2), "costs": round(self.ex.costs, 2), "fills": len(self.ex.fills),
               "refused": len(self.ex.refused), "not_loaded": self.skipped}
        for s in self.strats:
            done = [e for e in s.ledger.read() if e["event"] == "trade"]
            row = {"trades": len(done), "net": round(sum(e["net"] for e in done), 2), "open": asdict(s.pos) if s.pos else None,
                   "skips": s.skips, "halted": s.halted}
            s.ledger.append("close", **row)
            out["strategies"][s.id] = row
        return out

    def status_line(self, missed: int = 0) -> str:
        ex = self.ex
        if not self.strats:
            return (f"status paper: signal_rows={self.signal_rows} missed_on_bus={missed} no live strategies"
                    + (f" (not loaded: {', '.join(i for i, _ in self.skipped)})" if self.skipped else ""))
        pos = {s.id: (s.pos.symbol, s.pos.direction * s.pos.lots) for s in self.strats if s.pos and s.pos.filled}
        trades_ = {s.id: s.dr.trades for s in self.strats}
        halted = {s.id: s.halted for s in self.strats if s.halted}
        return (f"status paper: signal_rows={self.signal_rows} missed_on_bus={missed} strategies={len(self.strats)} trades={trades_} "
                f"open_orders={len(ex.open)} fills={len(ex.fills)} refused={len(ex.refused)} positions={pos} pnl={ex.pnl():.0f} "
                f"costs={ex.costs:.0f} kill={ex.risk.killed or 'off'}" + (f" halted={halted}" if halted else ""))


def limits_from_constraints(env=None):
    """The process's RiskGate limits: the owner's constraints (research/constraints.toml), tightened further by any JARVIS_RISK_* setting."""
    from backtester import constraints
    from trading.risk import Limits
    c = constraints.load()
    e = Limits.from_env(env)
    d = Limits()
    pick = lambda env_v, default_v, owner: min(env_v, owner) if env_v != default_v else owner   # noqa: E731
    return Limits(max_orders_per_second=e.max_orders_per_second, max_orders_per_minute=e.max_orders_per_minute,
                  max_lots=pick(e.max_lots, d.max_lots, c.max_lots), max_total_lots=pick(e.max_total_lots, d.max_total_lots, c.max_total_lots),
                  daily_loss_stop=pick(e.daily_loss_stop, d.daily_loss_stop, c.daily_loss_stop))


def load(underlying: str, day: date, lake, store=None, now_ns: Optional[int] = None) -> tuple:
    """(LiveStrategy per loadable live registry entry of one underlying, [(id, why)] of live entries that were not loaded)."""
    from signals.lakeio import read_contracts
    from trading import registry
    ok, bad = registry.live(underlying)
    for sid, why in bad:
        log.error("%s: live in the registry but not run: %s", sid, why)
    contracts = read_contracts(Path(lake), underlying)
    out = []
    for e in ok:
        ev = (None, None)
        try:
            st, _ = rules.for_live(e["config"])
            if st.sizing.evidence:
                from research import evidence
                keys, d1, z = st.entry_keys(), day - timedelta(days=1), st.sizing
                ev = (evidence.weight(keys, d1, underlying, z.evidence_horizon), evidence.blend(keys, d1, underlying, z.evidence_horizon))
            s = LiveStrategy(e, day, contracts, evidence=ev)
            if store is not None:
                s.book.seed(store, underlying, day, now_ns or pd.Timestamp.utcnow().value)
            out.append(s)
        except Exception as exc:                                       # noqa: BLE001 -- one bad entry must not stop the others
            log.exception("%s: could not be loaded", e["id"])
            bad.append((e["id"], f"load failed: {exc}"))
    return out, bad
