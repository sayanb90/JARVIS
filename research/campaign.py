"""
Research campaigns (SCRUM-239): `python -m research campaign`, from cron on Saturdays.  The weekly single run becomes a loop of iterations:

  propose -> optimise and walk-forward -> review -> reformulate

Each iteration is a separate headless `claude -p` session (research.agent, mode "campaign": the same allow-list, lock, redaction and curfew cap as
the weekly run, at most 40 turns).  Nothing carries over between sessions except the campaign's state, which the harness keeps and puts in the
next brief:

  <research dir>/campaigns/<campaign id>/campaign.json
      status (running | paused | done), stop_reason, resume_after, iterations (one line each: outcome, turns, tokens, cost, best walk-forward),
      backlog (the hypotheses with their status: open, testing, promising, rejected; the trials behind them), rejected ideas, open questions,
      best (the best walk-forward any iteration cited, read from the trial log, never from the agent), no_improvement (iterations in a row)
  <research dir>/usage.jsonl
      one line per iteration: turns, tokens, the CLI's cost figure, duration, outcome.  The weekly cap (6 iterations and 240 turns a week, Monday
      to Sunday UTC) refuses a new iteration once it is reached.

Stop rules, checked after every iteration and before the next:
  - `patience` iterations in a row without a better walk-forward (default 2): done, "no-improvement";
  - a cited walk-forward passes the promotion gate: done, "candidate" (a person decides on promotion);
  - every iteration has run: done, "iterations";
  - the CLI stops on a usage or rate limit: paused, "usage-limit", until its reset time (or 5 hours);
  - less than 15 minutes before the next market session: paused, "curfew", until 10:05 UTC that day;
  - the weekly cap: paused, "weekly-cap", until Monday.
A paused campaign resumes on the next call after its resume_after (the next cron line); `--new` starts another one instead, and `--resume-only`
(the Sunday line) never starts one.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from research import agent, tools

ITERATIONS = 6
MAX_TURNS = 40
ITERATION_MINUTES = 75
PATIENCE = 2
WEEK_ITERATIONS = 6
WEEK_TURNS = 240
STATE_MAX = 30_000                                  # bytes of campaign state in a brief
MIN_MINUTES = 15
LIMIT_PAUSE = timedelta(hours=5)                    # a usage limit with no reset time printed: the plan's window
SESSION_CLOSE = (10, 5)                             # UTC: heavy work may resume after the market session and the compaction


# ---------------------------------------------------------------------------------------------- where things are
def campaigns_dir() -> Path:
    return tools.research_dir() / "campaigns"


def ledger_path() -> Path:
    return tools.research_dir() / "usage.jsonl"


def state_path(cid: str) -> Path:
    return campaigns_dir() / cid / "campaign.json"


def save(st: dict) -> None:
    p = state_path(st["campaign_id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, default=str))
    tmp.replace(p)


def load(cid: str) -> dict:
    return json.loads(state_path(cid).read_text())


def all_campaigns() -> list:
    d = campaigns_dir()
    out = []
    for p in sorted(d.glob("*/campaign.json")) if d.exists() else []:
        try:
            out.append(json.loads(p.read_text()))
        except ValueError:
            continue
    return sorted(out, key=lambda s: s.get("started") or "", reverse=True)


def new_id(now: datetime) -> str:
    base = f"{now.date().isoformat()}-campaign"
    if not (campaigns_dir() / base).exists():
        return base
    n = 2
    while (campaigns_dir() / f"{base}-{n}").exists():
        n += 1
    return f"{base}-{n}"


def new_state(cid: str, now: datetime, iterations: int) -> dict:
    return {"campaign_id": cid, "started": now.isoformat(timespec="seconds"), "status": "running", "stop_reason": None, "resume_after": None,
            "planned_iterations": iterations, "iterations": [], "backlog": [], "rejected": [], "open_questions": [], "best": None,
            "no_improvement": 0, "candidate": None}


# ---------------------------------------------------------------------------------------------- the weekly budget
def week_start(now: datetime) -> datetime:
    d = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return d - timedelta(days=d.weekday())


def ledger() -> list:
    p = ledger_path()
    out = []
    for line in p.read_text().splitlines() if p.exists() else []:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def usage(now: datetime, week_iterations: int = WEEK_ITERATIONS, week_turns: int = WEEK_TURNS) -> dict:
    """What this week (Monday 00:00 UTC on) has spent, against the cap."""
    since = week_start(now)
    rows = [r for r in ledger() if datetime.fromisoformat(r["at"]) >= since]
    tok = lambda k: sum(((r.get("tokens") or {}).get(k) or 0) for r in rows)          # noqa: E731
    return {"since": since.isoformat(timespec="seconds"), "iterations": len(rows), "turns": sum(r.get("turns") or 0 for r in rows),
            "cost_usd": round(sum(r.get("cost_usd") or 0 for r in rows), 4), "input_tokens": tok("input_tokens"),
            "output_tokens": tok("output_tokens"), "duration_s": round(sum(r.get("duration_s") or 0 for r in rows), 1),
            "cap_iterations": week_iterations, "cap_turns": week_turns}


def _record_usage(st: dict, meta: dict, now: datetime) -> dict:
    row = {"at": now.isoformat(timespec="seconds"), "campaign": st["campaign_id"], "iteration": len(st["iterations"]) + 1,
           "run_id": meta["run_id"], "outcome": meta.get("outcome"), "turns": meta.get("num_turns") or 0, "max_turns": meta.get("max_turns"),
           "tokens": meta.get("tokens") or {}, "cost_usd": meta.get("total_cost_usd"), "duration_s": meta.get("duration_s"),
           "model": meta.get("model")}
    p = ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as fh:
        fh.write(json.dumps(row, default=str) + "\n")
    return row


# ---------------------------------------------------------------------------------------------- the state in a brief
def _short(x, n: int = 300):
    return x[:n] + "…" if isinstance(x, str) and len(x) > n else x


def compact(st: dict, limit: int = STATE_MAX) -> str:
    """The state as the next brief shows it, under `limit` bytes: the oldest iterations, then rejected ideas and backlog notes go first."""
    view = {"campaign_id": st["campaign_id"], "iteration_next": len(st["iterations"]) + 1, "planned_iterations": st.get("planned_iterations"),
            "best": st.get("best"), "no_improvement": st.get("no_improvement", 0),
            "backlog": [{k: _short(v) for k, v in h.items() if v not in (None, [], "")} for h in st.get("backlog", [])],
            "tried": [{k: _short(v) for k, v in it.items() if k in ("i", "outcome", "summary", "best", "proposals", "errors")}
                      for it in st.get("iterations", [])],
            "rejected": [{k: _short(v, 200) for k, v in r.items()} for r in st.get("rejected", []) if isinstance(r, dict)],
            "open_questions": [_short(q, 300) for q in st.get("open_questions", [])]}
    text = json.dumps(view, indent=1, default=str)
    while len(text.encode()) > limit:
        if len(view["tried"]) > 2:
            view["tried"] = view["tried"][1:]
        elif len(view["rejected"]) > 5:
            view["rejected"] = view["rejected"][-max(5, len(view["rejected"]) // 2):]
        elif any("note" in h for h in view["backlog"]):
            for h in view["backlog"]:
                h.pop("note", None)
        elif len(view["backlog"]) > 10:
            view["backlog"] = [h for h in view["backlog"] if h.get("status") != "rejected"][:max(10, len(view["backlog"]) // 2)]
        elif len(view["open_questions"]) > 3:
            view["open_questions"] = view["open_questions"][-3:]
        else:
            view = {k: view[k] for k in ("campaign_id", "iteration_next", "best", "no_improvement")}
            view["note"] = "the full state did not fit: read the journal (python -m research trials)"
            text = json.dumps(view, indent=1, default=str)
            break
        text = json.dumps(view, indent=1, default=str)
    return text


def _merge(st: dict, rec: dict, verdict: dict) -> None:
    """The agent's backlog, rejected ideas and open questions replace the previous ones (it was shown them); the best walk-forward is the
    harness's, from the trial log."""
    if verdict.get("backlog") is not None:
        st["backlog"] = verdict["backlog"]
    seen = {r.get("idea") for r in st["rejected"] if isinstance(r, dict)}
    for r in rec.get("rejected") or []:
        if isinstance(r, dict) and r.get("idea") not in seen:
            st["rejected"].append({"idea": r.get("idea"), "why": r.get("why"), "iteration": len(st["iterations"]) + 1})
            seen.add(r.get("idea"))
    if isinstance(rec.get("open_questions"), list):
        st["open_questions"] = [q for q in rec["open_questions"] if isinstance(q, str)][:20]


def _iteration_row(i: int, meta: dict, rec: dict | None, verdict: dict | None) -> dict:
    return {"i": i, "run_id": meta["run_id"], "outcome": meta.get("outcome"), "turns": meta.get("num_turns"), "max_turns": meta.get("max_turns"),
            "duration_s": meta.get("duration_s"), "cost_usd": meta.get("total_cost_usd"), "tokens": meta.get("tokens"),
            "summary": (rec or {}).get("summary"), "proposals": meta.get("proposals", 0), "promotable": meta.get("promotable", 0),
            "best": (verdict or {}).get("best"), "errors": ((verdict or {}).get("errors") or [])[:5], "detail": meta.get("detail"),
            "model": meta.get("model")}


# ---------------------------------------------------------------------------------------------- the loop
def _resume_after_curfew(now: datetime) -> datetime:
    opens = now + timedelta(minutes=agent.minutes_until_session(now))
    return opens.replace(hour=SESSION_CLOSE[0], minute=SESSION_CLOSE[1])


def _pick(new: bool, iterations: int, now: datetime, resume_only: bool = False) -> dict | None:
    if not new:
        for st in all_campaigns():
            if st.get("status") in ("running", "paused"):
                ra = st.get("resume_after")
                if st["status"] == "paused" and ra and datetime.fromisoformat(ra) > now:
                    raise agent.Refused(f"campaign {st['campaign_id']} is paused ({st['stop_reason']}) until {ra}")
                return st
    return None if resume_only else new_state(new_id(now), now, iterations)


def run(iterations: int = ITERATIONS, max_turns: int = MAX_TURNS, claude: str = "claude", patience: int = PATIENCE, new: bool = False,
        iteration_minutes: float = ITERATION_MINUTES, week_iterations: int = WEEK_ITERATIONS, week_turns: int = WEEK_TURNS,
        resume_only: bool = False, allow_thin_data: bool = False) -> dict | None:
    """Runs (or resumes) a campaign until a stop rule; returns its state (None: `resume_only` and nothing to resume).  Raises Refused before
    anything starts."""
    now = tools._now()
    tools.market_hours_guard()
    tok = agent.token()
    if not tok:
        raise agent.Refused(f"no {agent.TOKEN}: run `claude setup-token` on the box and put the token in .env (never in the crontab or a log)")
    if not allow_thin_data:
        chk = agent.data_check()                                      # nothing to research: refused before any iteration (SCRUM-250)
        if not chk["ok"]:
            raise agent.Refused(chk["detail"])
    with agent.locked():
        st = _pick(new, iterations, now, resume_only)
        if st is None:
            return None
        st.update({"status": "running", "stop_reason": None, "resume_after": None, "planned_iterations": iterations,
                   "caps": {"iterations": week_iterations, "turns": week_turns, "max_turns": max_turns, "patience": patience}})
        save(st)
        while True:
            now = tools._now()
            stop = _before(st, now, iterations, week_iterations, week_turns)
            if stop:
                break
            u = usage(now, week_iterations, week_turns)
            left = (agent.minutes_until_session(now) - 10) if os.getenv("JARVIS_RESEARCH_FORCE") != "1" else iteration_minutes
            i = len(st["iterations"]) + 1
            extra = {"campaign_state": compact(st), "iteration": str(i), "iterations": str(iterations), "patience": str(patience)}
            meta = agent._run(f"{st['campaign_id']}-i{i}", claude, min(max_turns, week_turns - u["turns"]), min(iteration_minutes, left), tok, now,
                              "campaign", extra)
            _record_usage(st, meta, now)
            rec, verdict = _answer(meta)
            st["iterations"].append(_iteration_row(i, meta, rec, verdict))
            if meta.get("outcome") == "limited":
                ra = datetime.fromisoformat(meta["reset_at"]) if meta.get("reset_at") else tools._now() + LIMIT_PAUSE
                _stop(st, "paused", "usage-limit", ra)
                break
            if verdict and verdict.get("valid"):
                _merge(st, rec, verdict)
            best = (verdict or {}).get("best") if (verdict or {}).get("valid") else None
            if best and (st["best"] is None or best["net"] > st["best"]["net"]):
                st["best"], st["no_improvement"] = {**best, "iteration": i}, 0
            else:
                st["no_improvement"] = st.get("no_improvement", 0) + 1
            promo = [p for p in (verdict or {}).get("proposals", []) if p.get("promotable")] if (verdict or {}).get("valid") else []
            if promo:
                st["candidate"] = {"iteration": i, "title": promo[0]["title"], "trial_id": promo[0]["oos_trial"], "config_hash": promo[0]["config_hash"]}
                _stop(st, "done", "candidate")
                break
            if st["no_improvement"] >= patience:
                _stop(st, "done", "no-improvement")
                break
            save(st)
        save(st)
        _journal(st)
        return st


def _before(st: dict, now: datetime, iterations: int, week_iterations: int, week_turns: int) -> bool:
    """The rules checked before an iteration starts; True (and the state updated) when the campaign must stop or pause."""
    if len(st["iterations"]) >= iterations:
        _stop(st, "done", "iterations")
        return True
    u = usage(now, week_iterations, week_turns)
    if u["iterations"] >= week_iterations or u["turns"] >= week_turns:
        _stop(st, "paused", "weekly-cap", week_start(now) + timedelta(days=7))
        return True
    if os.getenv("JARVIS_RESEARCH_FORCE") != "1" and agent.minutes_until_session(now) - 10 < MIN_MINUTES:
        _stop(st, "paused", "curfew", _resume_after_curfew(now))
        return True
    return False


def _stop(st: dict, status: str, reason: str, resume_after: datetime | None = None) -> None:
    st.update({"status": status, "stop_reason": reason, "resume_after": resume_after.isoformat(timespec="seconds") if resume_after else None,
               ("ended" if status == "done" else "paused_at"): tools._now().isoformat(timespec="seconds")})


def _answer(meta: dict) -> tuple:
    p = tools.research_dir() / "runs" / meta["run_id"] / "iteration.json"
    if not p.exists():
        return None, None
    d = json.loads(p.read_text())
    return d, d.get("harness")


def _journal(st: dict) -> None:
    best = st.get("best") or {}
    lines = [f"\n## Campaign {st['campaign_id']}: {st['status']} ({st['stop_reason']})\n",
             f"- iterations: {len(st['iterations'])}; best walk-forward: " + (f"{best.get('title')} net {best.get('net')} ({best.get('trial_id')})"
                                                                              if best else "none"),
             f"- backlog: " + (", ".join(f"{h['id']} {h['status']}" for h in st["backlog"]) or "empty")]
    if st.get("candidate"):
        lines.append(f"- candidate for a person's promotion decision: {st['candidate']['title']} ({st['candidate']['trial_id']})")
    if st.get("resume_after"):
        lines.append(f"- resumes after {st['resume_after']}")
    with tools.journal_path().open("a") as fh:
        fh.write("\n".join(lines) + "\n")
