"""
Transaction costs of NSE index options and futures, per fill, in rupees, at TODAY's rates only (owner, 30 Nov 2026: a backtest is judged on the cost
structure a strategy would trade under now, never on the rates of the trade's own day; an edge that disappears at today's costs is no edge).

  brokerage   per executed order, by broker (BROKERS): Zerodha futures 0.03 % or Rs 20 whichever is lower, options flat Rs 20;
              Upstox futures 0.05 % or Rs 20 whichever is lower, options flat Rs 20
  STT         options 0.15 % of the premium, sell side; futures 0.05 % of the value, sell side
  exchange    NSE transaction charge: options 0.03553 % of the premium, futures 0.00183 % of the value (IPFT included since 1 March 2026)
  SEBI        turnover fee, Rs 10 per crore
  stamp       buy side only: options 0.003 %, futures 0.002 %
  GST         18 % on brokerage + exchange charge + SEBI fee

Sources, read 25 Nov 2026: zerodha.com/charges and upstox.com/brokerage-charges.  When a rate changes, change it here; every backtest then reprices.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Optional

STT = {"opt_sell": 0.0015, "fut_sell": 0.0005}
EXCHANGE = {"opt": 0.0003553, "fut": 0.0000183}
SEBI_FEE = 10 / 1e7
STAMP = {"opt": 0.00003, "fut": 0.00002}
GST = 0.18
BROKERAGE = 20.0
# broker -> kind -> (flat rupees per order, percentage cap of the order value or None): the lower of the two is charged
BROKERS = {"upstox": {"opt": (20.0, None), "fut": (20.0, 0.0005)},
           "zerodha": {"opt": (20.0, None), "fut": (20.0, 0.0003)}}


@dataclass
class Cost:
    brokerage: float
    stt: float
    exchange: float
    sebi: float
    stamp: float
    gst: float
    ipft: float = 0.0

    @property
    def total(self) -> float:
        return self.brokerage + self.stt + self.exchange + self.sebi + self.stamp + self.gst + self.ipft


def brokerage_of(kind: str, value: float, broker: str = "upstox") -> float:
    flat, pct = BROKERS[broker][kind]
    return min(flat, value * pct) if pct is not None else flat


def fill_cost(kind: str, side: int, price: float, qty: int, day: Optional[date] = None, brokerage: Optional[float] = None,
              broker: str = "upstox") -> Cost:
    """Costs of one fill at today's rates: kind "opt" or "fut", side +1 buy / -1 sell, price per unit, qty in units (lots x lot size).  `brokerage`
    overrides the broker's schedule (rupees per order).  `day` is accepted for the callers' convenience and ignored: rates are never historical."""
    value = abs(price * qty)
    brk = brokerage if brokerage is not None else brokerage_of(kind, value, broker)
    stt = value * STT[f"{kind}_sell"] if side < 0 else 0.0
    exch = value * EXCHANGE[kind]
    ipft = 0.0                                              # inside the exchange charge since 1 March 2026; the field stays for reports
    sebi = value * SEBI_FEE
    stamp = value * STAMP[kind] if side > 0 else 0.0
    gst = GST * (brk + exch + ipft + sebi)
    return Cost(brk, stt, exch, sebi, stamp, gst, ipft)
