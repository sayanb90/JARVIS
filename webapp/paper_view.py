"""
The viewer's Paper tab (SCRUM-155): every strategy that has been live, its paper days against the backtest's expected range (trading/monitor.py),
and one day's trades on the traded contract's minute bars.  Reads the ledgers, the cached expected range and the lake; never runs a backtest
(the evening digest computes and caches the range).
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

IST = timedelta(hours=5, minutes=30)
SID = re.compile(r"[A-Za-z0-9_-]{1,80}")


class NotFound(LookupError):
    pass


def _ist(t) -> str:
    return (pd.Timestamp(t) + IST).strftime("%Y-%m-%d %H:%M:%S")


def _clean(x):
    if isinstance(x, float) and (x != x or x in (float("inf"), float("-inf"))):
        return None
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_clean(v) for v in x]
    return x


def strategies(lake: Path, store: Path, today: date | None = None) -> dict:
    """Every registry strategy that has been live, newest first, with its totals since it went live."""
    from trading import live, monitor, registry
    today = today or datetime.now(timezone.utc).date()
    rows = []
    for e in registry.entries():
        if monitor.live_since(e) is None:
            continue
        s = monitor.summary(e, today, lake, store, today=today, compute=False)
        rows.append({k: s.get(k) for k in ("id", "name", "underlying", "status", "since")} | {"totals": s.get("totals"), "review": s["review"],
                                                                                              "expected": s.get("expected"), "problem": e.get("problem")})
    rows.sort(key=lambda r: (r["status"] != "live", r["since"] or ""), reverse=False)
    return _clean({"folder": str(live.paper_dir()), "today": str(today), "strategies": rows})


def strategy(sid: str, lake: Path, store: Path, day: str | None = None, today: date | None = None) -> dict:
    """One strategy: every day since it went live (gaps as gaps) with the equity curve and the backtest band, the metric table, and one day's
    trades with the minute bars of each contract traded that day."""
    from trading import live, monitor, registry
    if not SID.fullmatch(sid):
        raise NotFound("bad strategy id")
    e = next((x for x in registry.entries() if x["id"] == sid), None)
    if e is None:
        raise NotFound(f"no strategy {sid!r} in the registry")
    today = today or datetime.now(timezone.utc).date()
    s = monitor.summary(e, today, lake, store, today=today, compute=False)
    have = [r["day"] for r in s["days"] if r["state"] not in ("missing", "pending")]
    pick = day if day in [r["day"] for r in s["days"]] else (have[-1] if have else None)
    trades, bars, events = [], {}, []
    if pick:
        d = date.fromisoformat(pick)
        ev = live.Ledger(sid, d).read()
        for t in ev:
            if t["event"] == "trade":
                trades.append({k: t.get(k) for k in ("symbol", "direction", "lots", "entry_price", "exit_price", "exit_reason", "gross", "costs", "net")}
                              | {"entry_at": _ist(t["entry_at"]), "exit_at": _ist(t["exit_at"]), "decided_at": _ist(int(t["decided_at"]))})
            elif t["event"] in ("breach", "skip", "refused"):
                events.append({"event": t["event"], "why": t.get("why"), "at": _ist(int(t["t"])) if t.get("t") else
                               (_ist(int(t["decided_at"])) if t.get("decided_at") else None)})
        syms = sorted({t["symbol"] for t in trades})
        if syms:
            try:
                from backtester.data import Prices
                pr = Prices(lake, e["underlying"], d, d)
                for sym in syms:
                    b = pr.bars(sym, d)
                    bars[sym] = {"t": [_ist(x) for x in b["ts"]], "open": b["open"].round(2).tolist(), "high": b["high"].round(2).tolist(),
                                 "low": b["low"].round(2).tolist(), "close": b["close"].round(2).tolist()}
            except (FileNotFoundError, ValueError, KeyError) as exc:
                bars = {"error": f"no minute bars for {pick}: {exc}"}
    return _clean({**s, "day": pick, "trades": trades, "events": events[-50:], "bars": bars})
