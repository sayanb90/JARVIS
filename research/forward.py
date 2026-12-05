"""
Forward tests (SCRUM-240): the test set of a tick-era (Track 2) strategy is the market days after it was designed.  The tick era is weeks long, too
short to seal a historical test set, so a strategy that passed validation is run on a fixed number of sessions that did not exist when it was
registered, and judged on those sessions only.

  python -m research forward-test start --config C [--sessions 20] [--min-trades 10]   the owner registers a test (the agent cannot: its settings
                                                                                         deny every forward-test command)
  python -m research forward-test record [--date D]    each evening (cron): every running test gets the sessions closed since its last record
  python -m research forward-test status               every test: sessions done of planned, trades, running net P&L, status, the verdict

Registration freezes the settings: <research dir>/forward/<id>/test.json keeps the exact config and its hash, and every record checks the hash
again (an edited file is refused, not run).  Registering changed settings for a strategy that has a running test supersedes that test and starts a
new clock: the sessions already run never count for the new settings.  The first session is the first one after the day of registration.

Each session is run, after the close, through the backtester (backtester/engine.py, the engine the strategy was validated with) on that session's
data only: its signals as known at each minute (known_at) and its bars, with the strategy's own costs and fills, inside the owner's constraints
(backtester/constraints.py: the settings are clamped to them, as the optimiser does).  Per session it appends to <id>/:
  sessions.jsonl   day, trades, gross, costs, net, the constraint breaches, and the net of RANDOM_RUNS random-entry runs of the same session
  trades.csv       the session's trades
When the planned sessions are done, the gate is evaluated on them alone:
  net after costs > 0;  trades >= min_trades;  no constraint breach (per session, and the drawdown over the sessions);  better than random entries
  on the same sessions (p < 0.05: the share of random runs whose total net is at least the strategy's, +1 smoothed).
The verdict is written to the trial log as kind "test" (a look at a test set: never counted as a try by the deflated Sharpe).  A person decides
on real money; nothing here places an order.

The paper trader (trading/) runs strategies written to its own interface on the live bus; running a backtester strategy there needs the shared
rule evaluator the backtester's notes mention.  Until then the session is replayed here after the close, with the backtester's fill model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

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
    """Registers a forward test of `config` (the owner's command).  Refused for an invalid strategy (option selling included), a session count
    outside 20-30, or settings that already have a running test.  Changed settings for a strategy with a running test supersede it."""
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
           "supersedes": superseded, "result": None}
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


def _sessions(tid: str) -> list:
    p = forward_dir() / tid / "sessions.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def run_session(t: dict, lake, store, day: date, prices=None) -> tuple:
    """One session of a registered test through the backtester: (Session, trades frame).  Uses only that day's bars and signals."""
    from backtester import constraints, report, spec, validate
    from backtester.engine import Backtest
    c = constraints.Constraints(**{k: (constraints._time(v) if k == "flat_by" else v) for k, v in t["constraints"].items()})
    cfg = constraints.clamp(t["config"], c)
    st = spec.from_dict(cfg)
    bt = Backtest(st, lake, store, day, day, prices=prices)
    res = bt.run()
    seed = int(day.strftime("%Y%m%d"))
    randoms = validate.random_results(bt, res, t.get("random_runs", RANDOM_RUNS), seed)
    tr = report.trades_frame(res)
    s = Session(day, len(res.trades), round(float(sum(x.gross for x in res.trades)), 2), round(float(sum(x.costs for x in res.trades)), 2),
                round(float(sum(x.net for x in res.trades)), 2), constraints.breaches(res, c),
                [round(float(sum(x.net for x in r.trades)), 2) for r in randoms])
    return s, tr


def record(lake, store, upto: date | None = None, log=None) -> list:
    """For every running test: runs each session closed after its registration (and after its last recorded session) up to `upto` (default
    today, so run it after the close), and evaluates the gate once the planned sessions are done.  Returns what each test did."""
    from backtester import spec
    from backtester.data import Prices
    upto = upto or tools._now().date()
    out = []
    for t in tests():
        if t["status"] != "running":
            continue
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
            days = [d for d in prices.days() if after < d <= upto]
        except (FileNotFoundError, ValueError):
            days, prices = [], None
        done = []
        for d in days[: t["sessions"] - t["sessions_done"]]:
            s, tr = run_session(t, lake, store, d, prices)
            folder = forward_dir() / t["id"]
            with (folder / "sessions.jsonl").open("a") as fh:
                fh.write(json.dumps(s.__dict__, default=str) + "\n")
            if len(tr):
                tr.to_csv(folder / "trades.csv", mode="a", header=not (folder / "trades.csv").exists(), index=False)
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
        out.append({"id": t["id"], "recorded": len(done), "sessions": done, "status": t["status"]})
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
    rows = []
    for t in reversed(tests()):
        rows.append({k: t.get(k) for k in ("id", "strategy", "underlying", "config_hash", "registered", "status", "sessions_done", "sessions",
                                            "trades", "net", "last_session", "min_trades", "supersedes", "error")}
                    | {"verdict": (t.get("result") or {}).get("reasons") if t.get("result") else None,
                       "trial_id": (t.get("result") or {}).get("trial_id")})
    return {"folder": str(forward_dir()), "tests": rows}
