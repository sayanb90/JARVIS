"""
Forward tests (SCRUM-240, SCRUM-244): the test set of a tick-era (Track 2) strategy is the market days after it was designed.  The tick era is
weeks long, too short to seal a historical test set, so a strategy that passed validation is run on a fixed number of sessions that did not exist
when it was registered, and judged on those sessions only.

  python -m research forward-test start --strategy ID [--sessions 20] [--min-trades 10]   a live strategy of the registry (trading/registry.py),
                                                       judged on the paper trader's own trades (source "paper", the default)
  python -m research forward-test start --source replay --config C [...]                  settings that are not in the registry, judged on a
                                                       backtester replay of each session (source "replay", SCRUM-240's path)
  python -m research forward-test record [--date D]    each evening (cron): every running test gets the sessions closed since its last record
  python -m research forward-test status               every test: source, sessions done of planned, missing sessions, parity failures, trades,
                                                       running net P&L, status, the verdict

The owner registers a test; the agent cannot (its settings deny every forward-test command).  Registration freezes the settings:
<research dir>/forward/<id>/test.json keeps the exact config and its hash, and every record checks the hash again (an edited file is refused, not
run).  Registering changed settings for a strategy that has a running test supersedes that test and starts a new clock: the sessions already run
never count for the new settings.  A registry strategy's changed settings are a new registry id and a new hash, so the same rule applies.  The
first session is the first one after the day of registration.

Source "paper": the strategy must be live in the registry when the test starts.  Each session's trades and P&L are read from the paper trader's
ledger (<research dir>/paper/<id>/date=D/ledger.jsonl, trading/live.py), with that day's parity result (trading/parity.py) stored beside them.
  * A market day after registration with no ledger (feed down, process not running), or a ledger of other settings, is recorded as MISSING: it is
    not a flat day and it does not count toward the planned sessions.  Market days are the exchange calendar's (data_layer/market_calendar.py;
    a weekday the calendar cannot place counts as a market day, so a gap is never hidden).
  * Archiving the strategy (or removing it from the registry) stops the test: status "stopped", no verdict.
Source "replay": each session is run, after the close, through the backtester (backtester/engine.py) on that session's data only.

Either way each session is judged inside the owner's constraints (backtester/constraints.py: the settings clamped to them, as the paper trader and
the optimiser do), and the random-entry baseline is computed through the backtester on the same session.  Per session it appends to <id>/:
  sessions.jsonl   day, source, trades, gross, costs, net, the constraint breaches, the net of RANDOM_RUNS random-entry runs of the same session,
                   and for paper the parity result; missing sessions are lines with "missing": true and the reason
  trades.csv       the session's trades
When the planned sessions are done, the gate is evaluated on them alone:
  net after costs > 0;  trades >= min_trades;  no constraint breach (per session, and the drawdown over the sessions);  better than random entries
  on the same sessions (p < 0.05: the share of random runs whose total net is at least the strategy's, +1 smoothed).
The verdict is written to the trial log as kind "test" (a look at a test set: never counted as a try by the deflated Sharpe).  A person decides
on real money; nothing here places an order.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import pandas as pd

from research import tools

SESSIONS = 20
MIN_SESSIONS, MAX_SESSIONS = 20, 30
MIN_TRADES = 10
RANDOM_RUNS = 100
P_MAX = 0.05


class Refused(tools.Refused):
    pass


def forward_dir() -> Path:
    return tools.research_dir() / "forward"


def _read(p: Path) -> dict:
    return json.loads(p.read_text())


def _write(p: Path, d: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, default=str))
    tmp.replace(p)


def tests() -> list:
    d = forward_dir()
    out = [_read(p) for p in sorted(d.glob("*/test.json"))] if d.exists() else []
    return sorted(out, key=lambda t: t["registered"])


def _new_id(name: str, now: datetime) -> str:
    base = f"{now.date().isoformat()}-{''.join(c if c.isalnum() or c in '-_' else '-' for c in name)[:40]}"
    if not (forward_dir() / base).exists():
        return base
    n = 2
    while (forward_dir() / f"{base}-{n}").exists():
        n += 1
    return f"{base}-{n}"


# ---------------------------------------------------------------------------------------------- registering
def start(config: dict, sessions: int = SESSIONS, min_trades: int = MIN_TRADES, now: datetime | None = None) -> dict:
    """Registers a replay forward test of `config` (settings that are not in the registry).  Refused for an invalid strategy (option selling
    included), a session count outside 20-30, settings that already have a running test, or settings the registry holds (those are tested on
    the paper trader: start_paper)."""
    from backtester import spec
    from trading import registry
    h = spec.config_hash(config) if isinstance(config, dict) else None
    known = next((e for e in registry.entries() if e.get("config_hash") == h), None)
    if known:
        raise Refused(f"these settings are in the registry as {known['id']}: test them on the paper trader (forward-test start --strategy "
                      f"{known['id']}), not on a replay")
    return _register(config, sessions, min_trades, now, {"source": "replay"})


def start_paper(strategy_id: str, sessions: int = SESSIONS, min_trades: int = MIN_TRADES, now: datetime | None = None) -> dict:
    """Registers a forward test of a registry strategy, judged on the paper trader's ledger.  The strategy must be live and check out."""
    from trading import registry
    try:
        e = registry.get(strategy_id)
    except registry.Refused as exc:
        raise Refused(str(exc)) from None
    if e["problem"]:
        raise Refused(f"{strategy_id}: {e['problem']}")
    if e["status"] != "live":
        raise Refused(f"{strategy_id} is {e['status']}: only a live strategy runs on the paper trader (python -m trading strategies set "
                      f"{strategy_id} live --note ...)")
    return _register(e["config"], sessions, min_trades, now, {"source": "paper", "strategy_id": strategy_id})


def _register(config: dict, sessions: int, min_trades: int, now: datetime | None, extra: dict) -> dict:
    from backtester import constraints, spec
    now = now or tools._now()
    if not MIN_SESSIONS <= sessions <= MAX_SESSIONS:
        raise Refused(f"--sessions {sessions}: a forward test runs {MIN_SESSIONS} to {MAX_SESSIONS} sessions")
    if tools.sells_options(config):
        raise Refused("option selling is not allowed")
    st = spec.from_dict(config)                                        # raises on an invalid strategy
    c = constraints.for_config(config)
    h = spec.config_hash(config)
    superseded = []
    for t in tests():
        if t["status"] != "running":
            continue
        if t["config_hash"] == h:
            raise Refused(f"these settings already have a running forward test: {t['id']} ({t['sessions_done']} of {t['sessions']} sessions)")
        if t["strategy"] == st.name:
            t.update({"status": "superseded", "superseded_at": now.isoformat(timespec="seconds"), "superseded_by_hash": h})
            _write(forward_dir() / t["id"] / "test.json", t)
            superseded.append(t["id"])
    tid = _new_id(st.name, now)
    rec = {"id": tid, "strategy": st.name, "underlying": st.underlying, "config": config, "config_hash": h, "registered": now.isoformat(timespec="seconds"),
           "first_session_after": now.date().isoformat(), "sessions": sessions, "min_trades": min_trades, "constraints": c.describe(),
           "random_runs": RANDOM_RUNS, "status": "running", "sessions_done": 0, "net": 0.0, "trades": 0, "last_session": None,
           "missing": [], "parity_failures": [], "supersedes": superseded, "result": None, **extra}
    _write(forward_dir() / tid / "test.json", rec)
    return rec


# ---------------------------------------------------------------------------------------------- each evening
@dataclass
class Session:
    day: date
    trades: int
    gross: float
    costs: float
    net: float
    breaches: list
    random_nets: list
    source: str = "replay"
    parity: Optional[dict] = None


def _sessions(tid: str) -> list:
    """The recorded sessions, missing ones left out (they never count)."""
    p = forward_dir() / tid / "sessions.jsonl"
    rows = [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []
    return [r for r in rows if not r.get("missing")]


def _constraints(t: dict):
    from backtester import constraints
    return constraints.Constraints(**{k: (constraints._time(v) if k == "flat_by" else v) for k, v in t["constraints"].items()})


def _backtest(t: dict, lake, store, day: date, prices=None):
    """The backtester on one session, with the test's settings clamped inside its constraints: (Backtest, Result, random results)."""
    from backtester import constraints, spec, validate
    from backtester.engine import Backtest
    st = spec.from_dict(constraints.clamp(t["config"], _constraints(t)))
    bt = Backtest(st, lake, store, day, day, prices=prices)
    res = bt.run()
    randoms = validate.random_results(bt, res, t.get("random_runs", RANDOM_RUNS), int(day.strftime("%Y%m%d")))
    return bt, res, randoms


def _totals(trades) -> tuple:
    return (round(float(sum(x.gross for x in trades)), 2), round(float(sum(x.costs for x in trades)), 2), round(float(sum(x.net for x in trades)), 2))


def run_session(t: dict, lake, store, day: date, prices=None) -> tuple:
    """One session of a replay test through the backtester: (Session, trades frame).  Uses only that day's bars and signals."""
    from backtester import constraints, report
    _, res, randoms = _backtest(t, lake, store, day, prices)
    s = Session(day, len(res.trades), *_totals(res.trades), constraints.breaches(res, _constraints(t)),
                [round(float(sum(x.net for x in r.trades)), 2) for r in randoms])
    return s, report.trades_frame(res)


# ---------------------------------------------------------------------------------------------- sessions from the paper ledger
def paper_trades(events: list, day: date) -> list:
    """The ledger's closed trades as backtester Trades (so the constraint checks and the trades frame are the backtester's own)."""
    from backtester.engine import Trade
    out = []
    for e in events:
        if e.get("event") != "trade":
            continue
        out.append(Trade(day=day, symbol=e["symbol"], kind=e.get("kind", ""), direction=int(e["direction"]), lots=int(e["lots"]),
                         lot_size=int(e["lot_size"]), decided_at=pd.Timestamp(int(e["decided_at"])), entry_at=pd.Timestamp(e["entry_at"]),
                         entry_price=float(e["entry_price"]), score=float(e.get("score") or 0.0), size_scale=1.0,
                         planned_risk=float(e.get("planned_risk") or 0.0), exit_at=pd.Timestamp(e["exit_at"]), exit_price=float(e["exit_price"]),
                         exit_reason=e.get("exit_reason", ""), costs=float(e["costs"])))
    return out


def _parity(sid: str, day: date) -> dict:
    from trading import live
    p = live.Ledger(sid, day).path.parent / "parity.json"
    if not p.exists():
        return {"match": None, "why": f"no parity report (python -m trading parity --date {day})"}
    r = json.loads(p.read_text())
    bad = [x["n"] for x in r.get("trades", []) if not x.get("match")]
    return {"match": bool(r.get("match")), "error": r.get("error"), "trades_differing": bad,
            "paper_trades": r.get("paper_trades"), "backtest_trades": r.get("backtest_trades")}


def paper_session(t: dict, lake, store, day: date, prices=None) -> tuple:
    """One session of a paper test: (Session, trades frame) from the ledger, or (None, why) when the session is missing."""
    from backtester import constraints, report
    from backtester.engine import Result
    from trading import live
    events = live.Ledger(t["strategy_id"], day).read()
    start = next((e for e in events if e.get("event") == "start"), None)
    if start is None:
        return None, "no paper ledger for the day (feed down or the paper trader not running)"
    if start.get("config_hash") not in (None, t["config_hash"]):
        return None, f"the ledger ran settings {start.get('config_hash')}, the test is of {t['config_hash']}"
    trades = paper_trades(events, day)
    try:
        _, _, randoms = _backtest(t, lake, store, day, prices)
        random_nets = [round(float(sum(x.net for x in r.trades)), 2) for r in randoms]
    except (FileNotFoundError, ValueError):
        random_nets = []                                              # no backtest of the day: the gate's random check cannot pass
    from backtester import spec
    res = Result(strategy=spec.from_dict(constraints.clamp(t["config"], _constraints(t))), trades=trades, days=[day])
    breaches = constraints.breaches(res, _constraints(t))
    if not any(e.get("event") == "close" for e in events):
        breaches = breaches + ["the paper trader did not close the day (no close event in the ledger)"]
    s = Session(day, len(trades), *_totals(trades), breaches, random_nets, "paper", _parity(t["strategy_id"], day))
    return s, report.trades_frame(res)


def _market_days(lake, after: date, upto: date) -> list:
    """The exchange's market days in (after, upto]: every day the calendar does not mark closed (an unknown weekday counts)."""
    from data_layer import market_calendar
    try:
        cal = market_calendar.load(Path(lake))
    except (OSError, ValueError):
        cal = None
    out, d = [], after + timedelta(days=1)
    while d <= upto:
        if market_calendar.status(d, "NSE", cal, today=upto).state != "closed":
            out.append(d)
        d += timedelta(days=1)
    return out


def _registry_state(t: dict) -> Optional[str]:
    """Why a paper test can no longer run (its strategy archived, removed, or edited), else None."""
    from trading import registry
    e = next((x for x in registry.entries() if x["id"] == t["strategy_id"]), None)
    if e is None:
        return f"{t['strategy_id']} is no longer in the registry"
    if e["status"] != "live":
        return f"{t['strategy_id']} was set {e['status']} ({(e.get('history') or [{}])[-1].get('note', '')})"
    if e["problem"]:
        return f"{t['strategy_id']}: {e['problem']}"
    return None


def sync_registry() -> list:
    """Stops every running paper test whose strategy is no longer live; returns their ids."""
    out = []
    for t in tests():
        if t["status"] == "running" and t.get("source") == "paper":
            why = _registry_state(t)
            if why:
                t.update({"status": "stopped", "stopped_at": tools._now().isoformat(timespec="seconds"), "stopped_reason": why})
                _write(forward_dir() / t["id"] / "test.json", t)
                out.append(t["id"])
    return out


def record(lake, store, upto: date | None = None, log=None) -> list:
    """For every running test: runs each session closed after its registration (and after its last recorded session) up to `upto` (default
    today, so run it after the close), and evaluates the gate once the planned sessions are done.  Returns what each test did."""
    from backtester import spec
    from backtester.data import Prices
    upto = upto or tools._now().date()
    out = [{"id": tid, "status": "stopped"} for tid in sync_registry()]
    for t in tests():
        if t["status"] != "running":
            continue
        source = t.get("source", "replay")
        if spec.config_hash(t["config"]) != t["config_hash"]:
            t["status"] = "invalid"
            t["error"] = "the registered settings were edited after registration: the hash no longer matches; register them again"
            _write(forward_dir() / t["id"] / "test.json", t)
            out.append({"id": t["id"], "error": t["error"]})
            continue
        after = date.fromisoformat(t["last_session"] or t["first_session_after"])
        if after >= upto:
            out.append({"id": t["id"], "recorded": 0})
            continue
        d0 = after + timedelta(days=1)
        try:
            prices = Prices(lake, t["underlying"], d0, upto)
            lake_days = [d for d in prices.days() if after < d <= upto]
        except (FileNotFoundError, ValueError):
            lake_days, prices = [], None
        days = sorted(set(lake_days) | set(_market_days(lake, after, upto))) if source == "paper" else lake_days
        done, missing = [], []
        folder = forward_dir() / t["id"]
        for d in days:
            if t["sessions_done"] >= t["sessions"]:
                break
            if source == "paper":
                s, tr = paper_session(t, lake, store, d, prices if d in lake_days else None)
            else:
                s, tr = run_session(t, lake, store, d, prices)
            if s is None:                                                         # a missing paper session: a gap, never a flat day
                with (folder / "sessions.jsonl").open("a") as fh:
                    fh.write(json.dumps({"day": str(d), "source": source, "missing": True, "why": tr}) + "\n")
                t.setdefault("missing", []).append(str(d))
                t["last_session"] = d.isoformat()
                missing.append(str(d))
                if log:
                    log(f"{t['id']}: {d} missing: {tr}")
                continue
            with (folder / "sessions.jsonl").open("a") as fh:
                fh.write(json.dumps(s.__dict__, default=str) + "\n")
            if len(tr):
                tr.to_csv(folder / "trades.csv", mode="a", header=not (folder / "trades.csv").exists(), index=False)
            if s.parity is not None and s.parity.get("match") is False:
                t.setdefault("parity_failures", []).append(str(d))
            t["sessions_done"] += 1
            t["trades"] += s.trades
            t["net"] = round(t["net"] + s.net, 2)
            t["last_session"] = d.isoformat()
            done.append(d.isoformat())
            if log:
                log(f"{t['id']}: session {t['sessions_done']}/{t['sessions']} {d}: {s.trades} trades, net {s.net}")
        if t["sessions_done"] >= t["sessions"]:
            t["result"] = evaluate(t)
            t["status"] = "passed" if t["result"]["passed"] else "failed"
            t["result"]["trial_id"] = _log_result(t)
        _write(forward_dir() / t["id"] / "test.json", t)
        out.append({"id": t["id"], "source": source, "recorded": len(done), "sessions": done, "missing": missing, "status": t["status"]})
    return out


# ---------------------------------------------------------------------------------------------- the gate on the forward sessions
def evaluate(t: dict) -> dict:
    ss = _sessions(t["id"])[: t["sessions"]]
    nets = [s["net"] for s in ss]
    total = round(sum(nets), 2)
    trades = sum(s["trades"] for s in ss)
    cum = pd.Series(nets).cumsum()
    drawdown = float(-(cum - cum.cummax().clip(lower=0)).min()) if nets else 0.0
    breaches = [f"{s['day']}: {b}" for s in ss for b in s["breaches"]]
    if drawdown > t["constraints"]["max_drawdown"] + 1e-6:
        breaches.append(f"max_drawdown: Rs {drawdown:,.0f} over the sessions, more than Rs {t['constraints']['max_drawdown']:,.0f}")
    n = min((len(s["random_nets"]) for s in ss), default=0)
    totals = [sum(s["random_nets"][i] for s in ss) for i in range(n)]
    p = round((1 + sum(x >= total for x in totals)) / (n + 1), 4) if n else 1.0
    checks = {"net_positive": total > 0, "enough_trades": trades >= t["min_trades"], "inside_constraints": not breaches,
              "beats_random": n > 0 and p < P_MAX}
    why = {"net_positive": f"net {total} after costs is not above 0", "enough_trades": f"{trades} trades, needs {t['min_trades']}",
           "inside_constraints": "constraints breached: " + "; ".join(breaches[:5]),
           "beats_random": f"random entries on the same sessions do as well (p = {p}, needs < {P_MAX})"}
    return {"passed": all(checks.values()), "checks": checks, "reasons": [why[k] for k, ok in checks.items() if not ok], "sessions": len(ss),
            "first": ss[0]["day"] if ss else None, "last": ss[-1]["day"] if ss else None, "net": total, "trades": trades,
            "max_drawdown": round(drawdown, 2), "breaches": breaches, "random_runs": n, "p_value": p,
            "random_net_p50": round(float(pd.Series(totals).median()), 2) if totals else None}


def _log_result(t: dict) -> str:
    from backtester import testset
    r = t["result"]
    return tools.log_trial(tools.trials_path(), {"at": tools._now().isoformat(timespec="seconds"), "kind": testset.KIND, "test": "forward",
                                                 "forward_id": t["id"], "strategy": t["strategy"], "family_hash": t["config_hash"],
                                                 "config_hash": t["config_hash"], "from": r["first"], "to": r["last"], "net": r["net"],
                                                 "trades": r["trades"], "max_drawdown": r["max_drawdown"], "p_value": r["p_value"],
                                                 "promotable": r["passed"], "reasons": r["reasons"], "sessions": r["sessions"]})


def status() -> dict:
    sync_registry()
    rows = []
    for t in reversed(tests()):
        rows.append({k: t.get(k) for k in ("id", "strategy", "strategy_id", "underlying", "config_hash", "registered", "status", "sessions_done",
                                            "sessions", "trades", "net", "last_session", "min_trades", "supersedes", "error", "stopped_reason")}
                    | {"source": t.get("source", "replay"), "missing": t.get("missing", []), "parity_failures": t.get("parity_failures", []),
                       "flags": ([f"parity differs from the backtest on {', '.join(t['parity_failures'])}"] if t.get("parity_failures") else [])
                       + ([f"{len(t['missing'])} missing session(s): {', '.join(t['missing'])}"] if t.get("missing") else []),
                       "verdict": (t.get("result") or {}).get("reasons") if t.get("result") else None,
                       "trial_id": (t.get("result") or {}).get("trial_id")})
    return {"folder": str(forward_dir()), "tests": rows}
