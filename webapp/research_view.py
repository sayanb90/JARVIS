"""
The viewer's Research tab (SCRUM-225): the weekly research agent's runs and the backtester's outputs, read from small files only.

  runs()            every agent run in <research dir>/runs/ (newest first): outcome, whether the harness accepted the answer, proposals,
                    promotable, turns, time and tokens (research/agent writes meta.json and recommendation.json there)
  run(run_id)       one run (a weekly run or the survey, SCRUM-237: then its report, with the harness's verdict): its meta, the recommendation with the harness's verdict, and per proposal the cited trials from the trial log;
                    for a cited walk-forward, its windows (the settings chosen on training, training and validation net)
  campaigns()       every research campaign (SCRUM-239, <research dir>/campaigns/<id>/campaign.json), newest first, and this week's usage from
                    usage.jsonl against the weekly cap
  campaign(id)      one campaign: its iterations, the hypothesis leaderboard (each with the best walk-forward it cites, from the trial log),
                    rejected ideas, open questions, and the usage spent against the cap
  backtests()       every output folder of `python -m backtester run | walkforward` (<backtest dir>/<name>/summary.json)
  backtest(name)    one of them: the summary, the manifest, daily P&L (with the running total and drawdown), the trades and the windows

The research dir is $JARVIS_RESEARCH_DIR (default logs/research), the backtest dir $JARVIS_BACKTEST_DIR (default logs/backtests).
Nothing here imports the backtester or reads market data.
"""

from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
RUN_ID = re.compile(r"^\d{4}-\d{2}-\d{2}(-survey|-campaign(-\d+)?-i\d+)?(-\d+)?$")
CAMPAIGN_ID = re.compile(r"^\d{4}-\d{2}-\d{2}-campaign(-\d+)?$")
WEEK_CAP = {"iterations": 6, "turns": 240}                    # research/campaign.py's defaults, when no campaign has recorded its own
STATUS_ORDER = {"promising": 0, "testing": 1, "open": 2, "rejected": 3}
NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
MAX_TRADES = 5000


class NotFound(LookupError):
    pass


def research_dir() -> Path:
    return Path(os.getenv("JARVIS_RESEARCH_DIR") or REPO / "logs" / "research")


def backtest_dir() -> Path:
    return Path(os.getenv("JARVIS_BACKTEST_DIR") or REPO / "logs" / "backtests")


def _json(p: Path):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def _clean(x):
    """NaN and infinities to None, recursively (JSON has neither)."""
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_clean(v) for v in x]
    return x


def _trials() -> list:
    p = research_dir() / "trials.jsonl"
    out = []
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


# ---------------------------------------------------------------------------------------------- agent runs
def _answer(folder: Path):
    return _json(folder / "recommendation.json") or _json(folder / "report.json") or _json(folder / "iteration.json")


def _row(folder: Path) -> dict:
    meta = _json(folder / "meta.json") or {}
    rec = _answer(folder)
    harness = (rec or {}).get("harness") or {}
    return {"run_id": folder.name, "started": meta.get("started"), "outcome": meta.get("outcome") or ("running" if not meta else "unknown"),
            "exit_code": meta.get("exit_code"), "answered": rec is not None, "valid": harness.get("valid") if rec is not None else None,
            "errors": len(harness.get("errors") or []), "proposals": meta.get("proposals", len(harness.get("proposals") or [])),
            "promotable": meta.get("promotable", sum(bool(p.get("promotable")) for p in harness.get("proposals") or [])),
            "num_turns": meta.get("num_turns"), "max_turns": meta.get("max_turns"), "duration_s": meta.get("duration_s"),
            "tokens": meta.get("tokens") or {}, "total_cost_usd": meta.get("total_cost_usd"), "detail": meta.get("detail"),
            "summary": (rec or {}).get("summary"), "mode": meta.get("mode") or ("survey" if "-survey" in folder.name else "campaign" if "-campaign" in folder.name else "weekly"),
            "hypotheses": meta.get("hypotheses"), "seed_strategies": meta.get("seed_strategies")}


# ---------------------------------------------------------------------------------------------- campaigns
def _campaign_states() -> list:
    base = research_dir() / "campaigns"
    out = []
    for f in base.iterdir() if base.is_dir() else []:
        st = _json(f / "campaign.json") if f.is_dir() and CAMPAIGN_ID.match(f.name) else None
        if isinstance(st, dict):
            out.append(st)
    return sorted(out, key=lambda s: (s.get("started") or "", s.get("campaign_id") or ""), reverse=True)


def _usage(states: list, now: datetime | None = None) -> dict:
    """This week's (Monday 00:00 UTC on) iterations, turns, tokens and cost from usage.jsonl, against the cap the newest campaign ran with."""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = []
    p = research_dir() / "usage.jsonl"
    for line in p.read_text().splitlines() if p.exists() else []:
        try:
            r = json.loads(line)
            if datetime.fromisoformat(r["at"]) >= since:
                rows.append(r)
        except (ValueError, KeyError, TypeError):
            continue
    cap = (states[0].get("caps") if states else None) or WEEK_CAP
    return {"since": since.isoformat(timespec="seconds"), "iterations": len(rows), "turns": sum(r.get("turns") or 0 for r in rows),
            "cost_usd": round(sum(r.get("cost_usd") or 0 for r in rows), 2),
            "input_tokens": sum((r.get("tokens") or {}).get("input_tokens") or 0 for r in rows),
            "output_tokens": sum((r.get("tokens") or {}).get("output_tokens") or 0 for r in rows),
            "cap_iterations": cap.get("iterations"), "cap_turns": cap.get("turns")}


def _campaign_row(st: dict) -> dict:
    its = st.get("iterations") or []
    return {"campaign_id": st.get("campaign_id"), "started": st.get("started"), "status": st.get("status"), "stop_reason": st.get("stop_reason"),
            "resume_after": st.get("resume_after"), "iterations": len(its), "planned": st.get("planned_iterations"), "best": st.get("best"),
            "candidate": st.get("candidate"), "turns": sum(i.get("turns") or 0 for i in its),
            "cost_usd": round(sum(i.get("cost_usd") or 0 for i in its), 2)}


def campaigns() -> dict:
    states = _campaign_states()
    return _clean({"folder": str(research_dir() / "campaigns"), "campaigns": [_campaign_row(s) for s in states], "usage": _usage(states)})


def campaign(cid: str) -> dict:
    if not CAMPAIGN_ID.match(cid or ""):
        raise NotFound(f"no campaign {cid!r}")
    st = _json(research_dir() / "campaigns" / cid / "campaign.json")
    if not isinstance(st, dict):
        raise NotFound(f"no campaign {cid!r}")
    log = {t.get("trial_id"): t for t in _trials()}
    board = []
    for h in st.get("backlog") or []:
        cited = [log[t] for t in h.get("trial_ids") or [] if t in log]
        wfs = [t for t in cited if t.get("kind") == "walkforward" and t.get("net") is not None]
        best = max(wfs, key=lambda t: t["net"]) if wfs else None
        board.append({**h, "trials": len(h.get("trial_ids") or []), "missing": [t for t in h.get("trial_ids") or [] if t not in log],
                      "best_wf": None if best is None else {k: best.get(k) for k in ("trial_id", "net", "trades", "dsr", "p_value", "promotable")}})
    board.sort(key=lambda h: (STATUS_ORDER.get(h.get("status"), 9), -((h["best_wf"] or {}).get("net") or float("-inf"))))
    return _clean({**_campaign_row(st), "iterations": st.get("iterations") or [], "leaderboard": board, "rejected": st.get("rejected") or [],
                   "open_questions": st.get("open_questions") or [], "no_improvement": st.get("no_improvement"), "usage": _usage([st])})


def runs() -> dict:
    base = research_dir() / "runs"
    folders = sorted((p for p in base.iterdir() if p.is_dir() and RUN_ID.match(p.name)), key=lambda p: p.name, reverse=True) if base.is_dir() else []
    rows = [_row(f) for f in folders]
    trials = _trials()
    return _clean({"folder": str(base), "runs": rows, "trials_in_log": len(trials),
                   "walkforwards": sum(t.get("kind") == "walkforward" for t in trials)})


def _windows(wf: dict, trials: list) -> list:
    """The windows of a cited walk-forward: per window the settings chosen on training, their training net and the validation result.
    (The trial log keeps the names wf-train and wf-test: a walk-forward's test windows are validation windows, not the test set.)"""
    rid = wf.get("wf_run")
    if not rid:
        return []
    mine = [t for t in trials if t.get("sweep") == rid and t.get("kind") in ("wf-train", "wf-test")]
    out = []
    for t in sorted((t for t in mine if t["kind"] == "wf-test"), key=lambda t: t.get("window", 0)):
        tr = next((x for x in mine if x["kind"] == "wf-train" and x.get("window") == t.get("window") and x.get("params") == t.get("params")), {})
        out.append({"window": t.get("window"), "test_from": t.get("from"), "test_to": t.get("to"), "params": t.get("params"),
                    "train_from": tr.get("from"), "train_to": tr.get("to"), "train_net": tr.get("net"), "train_trades": tr.get("trades"),
                    "test_net": t.get("net"), "test_trades": t.get("trades")})
    return out


def run(run_id: str) -> dict:
    if not RUN_ID.match(run_id or ""):
        raise NotFound(f"no run {run_id!r}")
    folder = research_dir() / "runs" / run_id
    if not folder.is_dir():
        raise NotFound(f"no run {run_id!r}")
    rec = _json(folder / "recommendation.json")
    report = _json(folder / "report.json")
    trials = _trials()
    log = {t["trial_id"]: t for t in trials if "trial_id" in t}
    proposals = []
    if rec is not None:
        verdicts = (rec.get("harness") or {}).get("proposals") or []
        for i, p in enumerate(x for x in rec.get("proposals") or [] if isinstance(x, dict)):
            v = next((x for x in verdicts if x.get("title") == p.get("title")), verdicts[i] if i < len(verdicts) else {})
            cited = []
            for ev in p.get("evidence") or []:
                tid = ev.get("trial_id") if isinstance(ev, dict) else None
                t = log.get(tid)
                cited.append({"trial_id": tid, "quoted": (ev or {}).get("metrics") if isinstance(ev, dict) else None, "in_log": t is not None,
                              "trial": t, "windows": _windows(t, trials) if t and t.get("kind") == "walkforward" else []})
            proposals.append({"title": p.get("title"), "hypothesis": p.get("hypothesis"), "risks": p.get("risks"), "config": p.get("config"),
                              "promotable": bool(v.get("promotable")), "gate_reasons": v.get("gate_reasons") or [], "config_hash": v.get("config_hash"),
                              "oos_trial": v.get("oos_trial"), "evidence": cited})
    ans = rec if rec is not None else report
    md = folder / ("recommendation.md" if rec is not None or report is None else "report.md")
    return _clean({"run": _row(folder), "meta": _json(folder / "meta.json"), "answered": ans is not None,
                   "valid": ((ans or {}).get("harness") or {}).get("valid"), "errors": ((ans or {}).get("harness") or {}).get("errors") or [],
                   "summary": (ans or {}).get("summary"), "rejected_ideas": (ans or {}).get("rejected") or [], "next": (ans or {}).get("next"),
                   "proposals": proposals, "report": _report(report, log) if report is not None else None,
                   "markdown": md.read_text()[:100_000] if md.exists() else None})


def _report(rep: dict, log: dict) -> dict:
    """The survey's report for the tab: each section as the agent wrote it, with the harness's evidence weights and checked trials alongside."""
    h = rep.get("harness") or {}
    tw = {x.get("rank"): x.get("table_weight") for x in h.get("hypotheses") or []}
    seeds = {i: x for i, x in enumerate(h.get("seed_strategies") or [])}
    lst = lambda k: [x for x in rep.get(k) or [] if isinstance(x, dict)]          # noqa: E731
    hyps = sorted(lst("hypotheses"), key=lambda x: x.get("rank") if isinstance(x.get("rank"), int) else 99)
    return {"data_to_capture": lst("data_to_capture"), "signals_to_retune": lst("signals_to_retune"),
            "hypotheses": [{**x, "table_weight": tw.get(x.get("rank")),
                            "trials": [{"trial_id": t, "in_log": t in log} for t in x.get("trial_ids") or [] if isinstance(t, str)]} for x in hyps],
            "seed_strategies": [{**x, "harness": seeds.get(i) or {}} for i, x in enumerate(lst("seed_strategies"))]}


# ---------------------------------------------------------------------------------------------- backtester outputs
def _folder(name: str) -> Path:
    base = backtest_dir()
    f = base / name
    if not NAME.match(name or "") or name.startswith(".") or not (f / "summary.json").is_file() or f.resolve().parent != base.resolve():
        raise NotFound(f"no backtest {name!r}")
    return f


def backtests() -> dict:
    base = backtest_dir()
    rows = []
    if base.is_dir():
        for f in base.iterdir():
            s = _json(f / "summary.json") if f.is_dir() and NAME.match(f.name) else None
            if not isinstance(s, dict):
                continue
            wf = s.get("walk_forward") or {}
            rows.append({"name": f.name, "kind": "walkforward" if wf or f.name.startswith("wf-") else "backtest", "strategy": s.get("strategy"),
                         "first_day": s.get("first_day"), "last_day": s.get("last_day"), "trades": s.get("trades"), "net": s.get("net"),
                         "sharpe": s.get("sharpe_daily_annualised"), "max_drawdown": s.get("max_drawdown"),
                         "p_value": (s.get("random_baseline") or {}).get("p_value"), "dsr": (s.get("deflated_sharpe") or {}).get("dsr"),
                         "promotable": (s.get("gate") or {}).get("promotable"), "written": (f / "summary.json").stat().st_mtime})
    rows.sort(key=lambda r: r["written"], reverse=True)
    return _clean({"folder": str(base), "backtests": rows})


def _csv(p: Path, limit: int | None = None) -> tuple:
    if not p.exists() or p.stat().st_size == 0:
        return [], 0
    try:
        df = pd.read_csv(p)
    except (pd.errors.EmptyDataError, ValueError):
        return [], 0
    n = len(df)
    if limit is not None:
        df = df.tail(limit)
    return df.astype(object).where(df.notna(), None).to_dict("records"), n


def backtest(name: str) -> dict:
    f = _folder(name)
    daily, _ = _csv(f / "daily.csv")
    trades, n = _csv(f / "trades.csv", MAX_TRADES)
    windows, _ = _csv(f / "windows.csv")
    return _clean({"name": name, "summary": _json(f / "summary.json"), "manifest": _json(f / "manifest.json"), "daily": daily, "trades": trades,
                   "trades_total": n, "trades_shown": len(trades), "windows": windows})
