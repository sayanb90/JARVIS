"""
Paper against backtest, each evening (SCRUM-243): python -m trading parity [--date D] [--lake L] [--store S] [--logs logs]

For every strategy with a paper ledger on the day, the day is replayed through the backtester (backtester/engine.py) with the same settings the
paper trader ran (the registry's settings clamped inside the owner's constraints, backtester/rules.for_live), on that day's recorded bars and
signals.  The two must agree on every trade:
  * the entry: the same decision minute and the same direction;
  * the exit: the same minute (the decision minute of a close-of-minute exit, the minute of the price that touched a stop or target) and reason.
Fill prices may differ (the backtester fills at the next bar's open, the paper trader at the live quote); the difference is reported per trade,
in rupees and in basis points, with the lots of each (they can differ by one at a lot boundary: the paper trader sizes at the quote).

A paper risk limit (SCRUM-155, trading/limits.toml) is not the backtester's: a trade the paper trader closed on a breach is checked on its entry
only, and the backtester's trades decided after the breach are listed as explained ("after the paper risk-limit halt"), not as mismatches.

Writes <research dir>/paper/<id>/date=D/parity.json per strategy and logs/paper-parity-<D>.json for all of them; the daily health report reads
the latter.  Exit code 0 when every strategy matches (or none traded on paper), 1 when one does not.
"""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from trading import live

REASONS = {"day end": "flat time"}


def _minute(x) -> Optional[pd.Timestamp]:
    if x is None or (isinstance(x, float) and x != x):
        return None
    t = pd.Timestamp(int(x)) if isinstance(x, (int, float)) else pd.Timestamp(x)
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t.floor("min")


def _reason(r: str) -> str:
    r = str(r or "").replace(" (last bar)", "")
    return REASONS.get(r, r)


def _bps(a: float, b: float) -> Optional[float]:
    return round((a - b) / b * 1e4, 2) if b else None


def compare(paper: list, backtest: list, halted_at=None) -> dict:
    """paper: the ledger's trade events; backtest: engine Trades.  Pairs them in order and checks entries and exits.  `halted_at`: the time of
    a paper risk-limit breach, if one stopped the day."""
    rows, ok = [], True
    halt = _minute(halted_at)
    explained = 0
    for i in range(max(len(paper), len(backtest))):
        p = paper[i] if i < len(paper) else None
        b = backtest[i] if i < len(backtest) else None
        row = {"n": i + 1}
        if p is None and b is not None and halt is not None and _minute(b.decided_at) >= halt:
            explained += 1
            row.update({"match": True, "explained": "after the paper risk-limit halt",
                        "backtest": {"decided_at": str(b.decided_at), "direction": b.direction, "exit_reason": b.exit_reason, "net": round(b.net, 2)}})
            rows.append(row)
            continue
        if p is None or b is None:
            ok = False
            row.update({"match": False, "why": "only on paper" if b is None else "only in the backtest",
                        "paper": {k: p.get(k) for k in ("decided_at", "direction", "exit_reason", "net")} if p else None,
                        "backtest": {"decided_at": str(b.decided_at), "direction": b.direction, "exit_reason": b.exit_reason,
                                     "net": round(b.net, 2)} if b else None})
            rows.append(row)
            continue
        p_entry, b_entry = _minute(p["decided_at"]), _minute(b.decided_at)
        p_exit = _minute(p.get("exit_decided_at"))
        b_exit = _minute(b.exit_at)
        checks = {"entry_minute": p_entry == b_entry, "direction": int(p["direction"]) == int(b.direction),
                  "exit_minute": p_exit == b_exit, "exit_reason": _reason(p.get("exit_reason")) == _reason(b.exit_reason)}
        if str(p.get("exit_reason") or "").startswith(live.RISK_REASON):           # closed by a paper limit: only the entry can match
            checks = {k: v for k, v in checks.items() if k in ("entry_minute", "direction")}
            row["explained"] = "closed by a paper risk limit"
            explained += 1
        match = all(checks.values())
        ok &= match
        row.update({"match": match, "checks": checks, "symbol": p["symbol"], "symbol_backtest": b.symbol,
                    "entry": {"paper_minute": str(p_entry), "backtest_minute": str(b_entry), "paper_price": p["entry_price"],
                              "backtest_price": round(b.entry_price, 4), "diff": round(p["entry_price"] - b.entry_price, 4),
                              "diff_bps": _bps(p["entry_price"], b.entry_price)},
                    "exit": {"paper_minute": str(p_exit), "backtest_minute": str(b_exit), "paper_reason": p.get("exit_reason"),
                             "backtest_reason": b.exit_reason, "paper_price": p["exit_price"], "backtest_price": round(b.exit_price, 4),
                             "diff": round(p["exit_price"] - b.exit_price, 4), "diff_bps": _bps(p["exit_price"], b.exit_price)},
                    "lots": {"paper": p["lots"], "backtest": b.lots}, "net": {"paper": p["net"], "backtest": round(b.net, 2)}})
        rows.append(row)
    return {"match": ok, "paper_trades": len(paper), "backtest_trades": len(backtest), "trades": rows, "explained": explained,
            "net": {"paper": round(sum(t["net"] for t in paper), 2), "backtest": round(sum(t.net for t in backtest), 2)}}


def check_strategy(sid: str, day: date, lake, store, root: Optional[Path] = None) -> dict:
    from backtester import rules
    from backtester.engine import Backtest
    from trading import registry
    events = live.Ledger(sid, day, root).read()
    start = next((e for e in events if e["event"] == "start"), None)
    e = next((x for x in registry.entries() if x["id"] == sid), None)
    if e is None:
        return {"id": sid, "match": False, "error": "not in the registry"}
    if start and start.get("config_hash") != e["config_hash"]:
        return {"id": sid, "match": False, "error": f"the ledger ran settings {start.get('config_hash')}, the registry has {e['config_hash']}"}
    st, _ = rules.for_live(e["config"])
    try:
        res = Backtest(st, lake, store, day, day).run()
    except (FileNotFoundError, ValueError) as exc:
        return {"id": sid, "match": False, "error": f"the backtest of {day} could not run: {exc}"}
    paper = [x for x in events if x["event"] == "trade"]
    breach = next((x for x in events if x["event"] == "breach"), None)
    out = {"id": sid, "day": str(day), "config_hash": e["config_hash"], **compare(paper, res.trades, breach["t"] if breach else None),
           "breach": breach["why"] if breach else None,
           "open_at_close": next((x.get("open") for x in reversed(events) if x["event"] == "close"), None)}
    p = live.Ledger(sid, day, root).path.parent / "parity.json"
    p.write_text(json.dumps(out, indent=1, default=str))
    return out


def run(day: date, lake, store, logs: Path = Path("logs"), root: Optional[Path] = None) -> dict:
    base = root or live.paper_dir()
    ids = sorted(p.parent.parent.name for p in base.glob(f"*/date={day}/ledger.jsonl")) if base.exists() else []
    results = [check_strategy(sid, day, lake, store, root) for sid in ids]
    out = {"day": str(day), "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "strategies": len(results),
           "mismatched": [r["id"] for r in results if not r["match"]], "results": results}
    Path(logs).mkdir(parents=True, exist_ok=True)
    (Path(logs) / f"paper-parity-{day}.json").write_text(json.dumps(out, indent=1, default=str))
    return out


def health_line(logs: Path, day: date) -> tuple:
    """(PASS | WARN, text) for the health report: the parity of `day`, if any strategy is live."""
    from trading import registry
    ok_live, _ = registry.live()
    p = Path(logs) / f"paper-parity-{day}.json"
    if not ok_live and not p.exists():
        return "PASS", "paper parity: no live strategies"
    if not p.exists():
        return "WARN", f"paper parity: no report for {day} (python -m trading parity --date {day})"
    r = json.loads(p.read_text())
    if r["mismatched"]:
        return "WARN", f"paper parity {day}: {len(r['mismatched'])} of {r['strategies']} strategies differ from the backtest: {', '.join(r['mismatched'])}"
    return "PASS", f"paper parity {day}: {r['strategies']} strateg{'y' if r['strategies'] == 1 else 'ies'}, every trade matches the backtest"


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m trading parity", description="paper ledgers against the backtester, one day")
    ap.add_argument("--date", type=date.fromisoformat, default=None, help="default today (UTC)")
    ap.add_argument("--lake", default=None)
    ap.add_argument("--store", default=None)
    ap.add_argument("--logs", default="logs")
    a = ap.parse_args(argv)
    if a.lake is None:
        from data_layer.lake import LAKE_DIR
        a.lake = LAKE_DIR
    if a.store is None:
        from signals.__main__ import default_store
        a.store = default_store()
    out = run(a.date or datetime.now(timezone.utc).date(), Path(a.lake), Path(a.store), Path(a.logs))
    print(json.dumps({k: out[k] for k in ("day", "strategies", "mismatched")} | {"report": str(Path(a.logs) / f"paper-parity-{out['day']}.json")}))
    return 1 if out["mismatched"] else 0
