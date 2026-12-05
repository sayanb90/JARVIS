"""
Paper monitoring (SCRUM-155): every live strategy's paper days since it went live, against the backtest's expected range.

  python -m trading status [--strategy ID] [--date D]   the summary in the terminal (the same as python -m paper status)
  python -m trading digest [--date D]                   the end-of-day digest (cron 21:40 UTC, after the parity check): per strategy the day and
                                                        the days since it went live against the backtest's range, the parity result; written to
                                                        logs/paper-digest-D.json and logs/paper-digest-D.txt, and a line of the daily health report

Per strategy and market day since it went live (the registry's history: the last time it was set live):
  ok          a ledger with a start and a close: the day's trades, wins, gross, costs, net, a breach of a paper risk limit, the parity result
  unclosed    a ledger without a close: the process stopped mid-session (or is still running, on the current day: "running")
  missing     no ledger on a market day: a GAP, never a flat day.  It is not counted as a session, and the equity curve has no point there.
  pending     the current day before any ledger: not counted, not a gap yet
Market days are the exchange calendar's (data_layer/market_calendar.py); a weekday the calendar cannot place counts, so a gap is never hidden.

The expected range comes from the backtester: the strategy's settings (clamped inside the owner's constraints, as the paper trader runs them) over
the EXPECT_DAYS calendar days before it went live.  From those daily results, for n sessions (a 90 % range, normal approximation):
  net, trades and costs   n x the daily mean, +/- 1.645 x the daily standard deviation x sqrt(n)
  win ratio               the backtest's win rate, +/- 1.645 x sqrt(p (1 - p) / trades on paper)
  drawdown                up to the 95th percentile of the worst drawdown over any n consecutive backtest days
It is computed once per strategy and settings and kept in <research dir>/paper/<id>/expected.json.  Fewer than MIN_EXPECT_DAYS backtest days
give no range ("not enough history"), never a made-up one.

The review minimum is the strategy's running forward test (research/forward.py: its planned sessions and minimum trades), else the forward
test's defaults.  The alert channel of the data-health digest (SCRUM-143, phone push) does not exist yet: the digest goes to logs/ and to the
daily health report (data_layer/health.py), which is where the data-health results are read today.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from trading import live

EXPECT_DAYS = 90
MIN_EXPECT_DAYS = 10
Z = 1.645


# ---------------------------------------------------------------------------------------------- days
def live_since(e: dict) -> Optional[date]:
    """The day the strategy was last set live (None: never)."""
    at = None
    for h in e.get("history") or []:
        if h.get("to") == "live":
            at = h.get("at")
    return datetime.fromisoformat(at).date() if at else None


def live_until(e: dict) -> Optional[date]:
    """The day it was archived after its last live stint (None: still live)."""
    if e.get("status") == "live":
        return None
    hist = e.get("history") or []
    return datetime.fromisoformat(hist[-1]["at"]).date() if hist else None


def market_days(d0: date, d1: date, lake=None) -> list:
    from data_layer import market_calendar
    cal = market_calendar.load(Path(lake)) if lake is not None else market_calendar.load()
    out, d = [], d0
    while d <= d1:
        if market_calendar.status(d, "NSE", cal, today=d1).state != "closed":
            out.append(d)
        d += timedelta(days=1)
    return out


def _parity(sid: str, day: date) -> Optional[dict]:
    p = live.Ledger(sid, day).path.parent / "parity.json"
    if not p.exists():
        return None
    try:
        r = json.loads(p.read_text())
    except ValueError:
        return {"match": False, "error": "unreadable parity.json"}
    return {"match": bool(r.get("match")), "error": r.get("error"), "explained": r.get("explained", 0)}


def day_row(sid: str, day: date, today: date) -> dict:
    events = live.Ledger(sid, day).read()
    start = next((e for e in events if e["event"] == "start"), None)
    if start is None:
        return {"day": str(day), "state": "pending" if day >= today else "missing"}
    closed = any(e["event"] == "close" for e in events)
    trades = [e for e in events if e["event"] == "trade"]
    breach = next((e for e in events if e["event"] == "breach"), None)
    return {"day": str(day), "state": "ok" if closed else ("running" if day >= today else "unclosed"), "trades": len(trades),
            "wins": sum(1 for t in trades if t["net"] > 0), "gross": round(sum(t["gross"] for t in trades), 2),
            "costs": round(sum(t["costs"] for t in trades), 2), "net": round(sum(t["net"] for t in trades), 2),
            "breach": breach["why"] if breach else None, "parity": _parity(sid, day), "config_hash": start.get("config_hash")}


# ---------------------------------------------------------------------------------------------- the backtest's range
def expected(e: dict, lake, store, since: date, refresh: bool = False, compute: bool = True) -> dict:
    """The backtest of the EXPECT_DAYS before `since`, as daily rows (cached per settings and window).  compute=False only reads the cache (the
    viewer never runs a backtest)."""
    from backtester import report, rules
    from backtester.engine import Backtest
    d0, d1 = since - timedelta(days=EXPECT_DAYS), since - timedelta(days=1)
    p = live.paper_dir() / e["id"] / "expected.json"
    if p.exists() and not refresh:
        try:
            c = json.loads(p.read_text())
            if c.get("config_hash") == e["config_hash"] and c.get("from") == str(d0) and c.get("to") == str(d1):
                return c
        except ValueError:
            pass
    if not compute:
        return {"error": "not computed yet: the evening digest computes it (python -m trading digest)"}
    out = {"config_hash": e["config_hash"], "from": str(d0), "to": str(d1), "computed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        res = Backtest(rules.for_live(e["config"])[0], Path(lake), Path(store), d0, d1).run()
        daily = report.daily_frame(res)
        tr = report.trades_frame(res)
        wins = tr.groupby("day")["net"].apply(lambda x: int((x > 0).sum())) if len(tr) else {}
        out["daily"] = [[str(r.day), int(r.trades), int(wins.get(r.day, 0)) if len(tr) else 0, round(float(r.net), 2), round(float(r.costs), 2)]
                        for r in daily.itertuples()]
        if len(out["daily"]) < MIN_EXPECT_DAYS:
            out["error"] = f"not enough history: {len(out['daily'])} backtest days before {since}, needs {MIN_EXPECT_DAYS}"
    except (FileNotFoundError, ValueError, KeyError) as exc:
        out["error"] = f"the backtest of {d0}..{d1} could not run: {exc}"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1))
    return out


def _mean_sd(xs: list) -> tuple:
    if not xs:
        return 0.0, 0.0
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) if len(xs) > 1 else 0.0
    return m, sd


def _drawdown(nets: list) -> float:
    """The worst peak-to-trough fall of the cumulative net, from 0 (a positive number)."""
    cum = peak = worst = 0.0
    for x in nets:
        cum += x
        peak = max(peak, cum)
        worst = max(worst, peak - cum)
    return worst


def _pct(xs: list, q: float) -> float:
    xs = sorted(xs)
    if not xs:
        return 0.0
    k = (len(xs) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def ranges(exp: dict, n: int, paper_trades: int) -> Optional[dict]:
    """The expected range of each metric after n sessions (None without a usable backtest)."""
    if exp.get("error") or not exp.get("daily") or n < 1:
        return None
    rows = exp["daily"]
    out = {}
    for k, i in (("trades", 1), ("net", 3), ("costs", 4)):
        m, sd = _mean_sd([r[i] for r in rows])
        out[k] = [round(n * m - Z * sd * math.sqrt(n), 2), round(n * m + Z * sd * math.sqrt(n), 2)]
    out["trades"][0] = max(0.0, out["trades"][0])
    out["costs"][0] = max(0.0, out["costs"][0])
    t, w = sum(r[1] for r in rows), sum(r[2] for r in rows)
    if t:
        p = w / t
        half = Z * math.sqrt(p * (1 - p) / max(paper_trades, 1))
        out["win_ratio"] = [round(max(0.0, p - half), 4), round(min(1.0, p + half), 4)]
    nets = [r[3] for r in rows]
    k = min(n, len(nets))
    out["drawdown"] = [0.0, round(_pct([_drawdown(nets[i:i + k]) for i in range(len(nets) - k + 1)], 0.95), 2)]
    return out


def band(exp: dict, n: int) -> Optional[list]:
    """The expected cumulative net after n sessions: [low, high] (90 %)."""
    r = ranges(exp, n, 1)
    return r["net"] if r else None


MONEY = ("net", "costs", "drawdown")


def _where(x, rng, tol: float = 1e-9) -> Optional[str]:
    """inside | below | above the range; `tol` absorbs rounding (the ledger keeps each trade's costs to the paisa: a rupee for money)."""
    if rng is None or x is None:
        return None
    return "below" if x < rng[0] - tol else "above" if x > rng[1] + tol else "inside"


# ---------------------------------------------------------------------------------------------- one strategy
def _review(e: dict) -> dict:
    from research import forward
    t = next((t for t in reversed(forward.tests()) if t.get("strategy_id") == e["id"] and t["status"] == "running"), None)
    return {"sessions": t["sessions"] if t else forward.SESSIONS, "trades": t["min_trades"] if t else forward.MIN_TRADES,
            "forward_test": t["id"] if t else None}


def summary(e: dict, upto: date, lake, store, today: Optional[date] = None, compute: bool = True) -> dict:
    """Every market day since the strategy went live, up to `upto`, and the totals against the backtest's range."""
    today = today or datetime.now(timezone.utc).date()
    since = live_since(e)
    out = {"id": e["id"], "name": e.get("name"), "underlying": e.get("underlying"), "status": e.get("status"), "config_hash": e["config_hash"],
           "since": str(since) if since else None, "days": [], "review": _review(e)}
    if since is None:
        out["note"] = "never set live"
        return out
    end = min(upto, live_until(e) or upto)
    rows = [day_row(e["id"], d, today) for d in market_days(since, end, lake)]
    exp = expected(e, lake, store, since, compute=compute)
    cum, n, nets = 0.0, 0, []
    for r in rows:
        if r["state"] in ("ok", "unclosed", "running"):
            n += 1
            cum += r["net"]
            nets.append(r["net"])
            r["equity"] = round(cum, 2)
            r["band"] = band(exp, n)
        else:
            r["equity"], r["band"] = None, None                       # a gap: no point on the curve
    sessions = [r for r in rows if r["state"] in ("ok", "unclosed", "running")]
    trades = sum(r["trades"] for r in sessions)
    wins = sum(r["wins"] for r in sessions)
    tot = {"sessions": n, "missing": [r["day"] for r in rows if r["state"] == "missing"],
           "unclosed": [r["day"] for r in rows if r["state"] == "unclosed"], "trades": trades,
           "win_ratio": round(wins / trades, 4) if trades else None, "net": round(cum, 2), "costs": round(sum(r["costs"] for r in sessions), 2),
           "drawdown": round(_drawdown(nets), 2), "breaches": [f"{r['day']}: {r['breach']}" for r in rows if r.get("breach")],
           "parity_failures": [r["day"] for r in rows if (r.get("parity") or {}).get("match") is False]}
    rng = ranges(exp, n, trades)
    tot["range"] = rng
    tot["vs_range"] = {k: _where(tot[k], rng.get(k), 1.0 if k in MONEY else 1e-9)
                       for k in ("trades", "win_ratio", "net", "costs", "drawdown")} if rng else None
    out.update({"days": rows, "totals": tot, "expected": {k: exp.get(k) for k in ("from", "to", "error")} | {"days": len(exp.get("daily") or [])}})
    return out


# ---------------------------------------------------------------------------------------------- the digest
def _strategies(day: date) -> list:
    """Live strategies, and any other entry with a ledger on `day` (archived during the day)."""
    from trading import registry
    out = []
    for e in registry.entries():
        if e.get("status") == "live" or live.Ledger(e["id"], day).path.exists():
            out.append(e)
    return out


def digest(day: date, lake, store, logs: Path = Path("logs"), today: Optional[date] = None) -> dict:
    out = {"day": str(day), "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "strategies": []}
    for e in _strategies(day):
        try:
            s = summary(e, day, lake, store, today=today or day + timedelta(days=1))
        except Exception as exc:                                       # noqa: BLE001 -- one strategy must not stop the digest
            out["strategies"].append({"id": e["id"], "error": repr(exc)})
            continue
        d = next((r for r in s["days"] if r["day"] == str(day)), {"day": str(day), "state": "not a market day"})
        exp_day = ranges(expected(e, lake, store, live_since(e)), 1, d.get("trades") or 0) if live_since(e) else None
        out["strategies"].append({"id": e["id"], "status": e["status"], "since": s["since"], "today": d,
                                  "today_vs_range": {"net": _where(d.get("net"), (exp_day or {}).get("net"), 1.0),
                                                     "trades": _where(d.get("trades"), (exp_day or {}).get("trades"))} if exp_day else None,
                                  "today_range": exp_day, "totals": s.get("totals"), "expected": s.get("expected"), "review": s["review"]})
    out["text"] = digest_text(out)
    Path(logs).mkdir(parents=True, exist_ok=True)
    (Path(logs) / f"paper-digest-{day}.json").write_text(json.dumps(out, indent=1, default=str))
    (Path(logs) / f"paper-digest-{day}.txt").write_text(out["text"] + "\n")
    return out


def _rs(x) -> str:
    return "–" if x is None else f"Rs {x:,.0f}"


def _rng(r, money=True) -> str:
    if not r:
        return ""
    f = (lambda v: f"{v:,.0f}") if money else (lambda v: f"{v:.0%}")
    return f" (expected {f(r[0])} to {f(r[1])})"


def digest_text(d: dict) -> str:
    lines = [f"Paper trading {d['day']}"]
    if not d["strategies"]:
        return lines[0] + ": no live strategies."
    for s in d["strategies"]:
        if s.get("error"):
            lines.append(f"\n{s['id']}: the summary failed: {s['error']}")
            continue
        t, tot, rv = s["today"], s.get("totals") or {}, s["review"]
        rng = tot.get("range") or {}
        lines.append(f"\n{s['id']} ({s['status']}, live since {s['since']})")
        if t["state"] in ("ok", "unclosed", "running"):
            par = t.get("parity")
            lines.append(f"  today: {t['trades']} trades, {t['wins']} won, net {_rs(t['net'])}, costs {_rs(t['costs'])}"
                         f"{_rng((s.get('today_range') or {}).get('net'))}" + ("" if t["state"] == "ok" else f" [{t['state']}]"))
            lines.append("  parity: " + ("not run yet" if par is None else "matches the backtest" if par["match"]
                                         else f"DIFFERS from the backtest{': ' + par['error'] if par.get('error') else ''}"))
            if t.get("breach"):
                lines.append(f"  RISK LIMIT: {t['breach']}")
        else:
            lines.append(f"  today: {t['state'].upper()} (no paper ledger)" if t["state"] == "missing" else f"  today: {t['state']}")
        if tot:
            wr = tot.get("win_ratio")
            lines.append(f"  since start: {tot['sessions']} sessions, {tot['trades']} trades, win ratio {'–' if wr is None else f'{wr:.0%}'}"
                         f"{_rng(rng.get('win_ratio'), money=False)}")
            lines.append(f"  net {_rs(tot['net'])}{_rng(rng.get('net'))}, costs {_rs(tot['costs'])}{_rng(rng.get('costs'))}, "
                         f"drawdown {_rs(tot['drawdown'])}{_rng(rng.get('drawdown'))}")
            out_of = [f"{k} {v}" for k, v in (tot.get("vs_range") or {}).items() if v in ("below", "above")]
            if out_of:
                lines.append("  OUTSIDE the backtest's range: " + ", ".join(out_of))
            if not rng:
                lines.append(f"  no backtest range: {(s.get('expected') or {}).get('error') or 'not available'}")
            if tot.get("missing"):
                lines.append(f"  missing days (gaps, not counted): {', '.join(tot['missing'])}")
            lines.append(f"  review: {tot['sessions']}/{rv['sessions']} sessions, {tot['trades']}/{rv['trades']} trades")
    return "\n".join(lines)


def health_line(logs: Path, day: date) -> tuple:
    """(PASS | WARN, text): the digest of `day`."""
    from trading import registry
    ok_live, _ = registry.live()
    p = Path(logs) / f"paper-digest-{day}.json"
    if not p.exists():
        return ("PASS", "paper digest: no live strategies") if not ok_live else \
            ("WARN", f"paper digest: none for {day} (python -m trading digest --date {day})")
    d = json.loads(p.read_text())
    warn = []
    for s in d["strategies"]:
        t, tot = s.get("today") or {}, s.get("totals") or {}
        if s.get("error"):
            warn.append(f"{s['id']} failed")
        if t.get("state") in ("missing", "unclosed"):
            warn.append(f"{s['id']} {t['state']}")
        if t.get("breach"):
            warn.append(f"{s['id']} hit a risk limit")
        if [k for k, v in (tot.get("vs_range") or {}).items() if v in ("below", "above")]:
            warn.append(f"{s['id']} outside the backtest's range")
    net = sum((s.get("today") or {}).get("net") or 0 for s in d["strategies"])
    text = f"paper digest {day}: {len(d['strategies'])} strategies, net {_rs(net)}"
    return ("WARN", text + ": " + "; ".join(warn)) if warn else ("PASS", text)


# ---------------------------------------------------------------------------------------------- the command
def status_text(summaries: list) -> str:
    if not summaries:
        return "no live strategies (python -m trading strategies list)"
    out = []
    for s in summaries:
        tot, rv = s.get("totals") or {}, s["review"]
        out.append(f"{s['id']}  {s['status']}  since {s['since'] or '–'}")
        if not tot:
            out.append(f"  {s.get('note', '')}")
            continue
        rng = tot.get("range") or {}
        wr = tot.get("win_ratio")
        out.append(f"  sessions {tot['sessions']}/{rv['sessions']}  trades {tot['trades']}/{rv['trades']}  "
                   f"win ratio {'–' if wr is None else f'{wr:.0%}'}{_rng(rng.get('win_ratio'), money=False)}")
        out.append(f"  net {_rs(tot['net'])}{_rng(rng.get('net'))}  costs {_rs(tot['costs'])}  drawdown {_rs(tot['drawdown'])}"
                   f"{_rng(rng.get('drawdown'))}")
        for k, v in (tot.get("vs_range") or {}).items():
            if v in ("below", "above"):
                out.append(f"  ! {k} is {v} the backtest's range")
        if not rng:
            out.append(f"  no backtest range: {s['expected'].get('error') or 'not available'}")
        if tot["missing"]:
            out.append(f"  gaps (no ledger): {', '.join(tot['missing'])}")
        if tot["breaches"]:
            out.append(f"  risk limits: {'; '.join(tot['breaches'])}")
        if tot["parity_failures"]:
            out.append(f"  parity differs: {', '.join(tot['parity_failures'])}")
        for r in s["days"][-10:]:
            if r["state"] in ("missing", "pending"):
                out.append(f"    {r['day']}  {r['state'].upper() if r['state'] == 'missing' else r['state']}")
            else:
                par = r.get("parity")
                out.append(f"    {r['day']}  {r['trades']:>2} trades  net {r['net']:>10,.0f}  equity {r['equity']:>10,.0f}  "
                           f"parity {'–' if par is None else 'ok' if par['match'] else 'DIFFERS'}" + (f"  [{r['state']}]" if r["state"] != "ok" else "")
                           + ("  BREACH" if r.get("breach") else ""))
    return "\n".join(out)


def _paths(a):
    if a.lake is None:
        from data_layer.lake import LAKE_DIR
        a.lake = LAKE_DIR
    if a.store is None:
        from signals.__main__ import default_store
        a.store = default_store()
    return Path(a.lake), Path(a.store)


def main(argv: Optional[list] = None, prog: str = "python -m trading") -> int:
    ap = argparse.ArgumentParser(prog=prog, description="paper trading: status and the end-of-day digest")
    ap.add_argument("action", choices=("status", "digest"))
    ap.add_argument("--date", type=date.fromisoformat, default=None, help="default today (UTC)")
    ap.add_argument("--strategy", default=None, help="status: one strategy")
    ap.add_argument("--lake", default=None)
    ap.add_argument("--store", default=None)
    ap.add_argument("--logs", default="logs")
    ap.add_argument("--json", action="store_true", help="status: JSON instead of text")
    a = ap.parse_args(argv)
    lake, store = _paths(a)
    day = a.date or datetime.now(timezone.utc).date()
    if a.action == "digest":
        d = digest(day, lake, store, Path(a.logs))
        print(d["text"])
        print(json.dumps({"day": d["day"], "strategies": len(d["strategies"]), "written": str(Path(a.logs) / f"paper-digest-{day}.json")}))
        return 0
    from trading import registry
    es = [e for e in registry.entries() if (e["id"] == a.strategy if a.strategy else e.get("status") == "live")]
    if a.strategy and not es:
        print(f"no strategy {a.strategy!r} in the registry")
        return 2
    sums = [summary(e, day, lake, store) for e in es]
    print(json.dumps(sums, indent=1, default=str) if a.json else status_text(sums))
    return 0
