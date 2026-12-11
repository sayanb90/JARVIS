"""The loop's daily digest (SCRUM-292): a "Loop" section for a repo's health report, from the deploy watcher's state and GitHub.

    level, lines = digest.render(cfg, now=..., watcher=state, pulls=..., runs=..., reviews_today=..., tokens_today=...)
    level, lines = digest.collect(cfg, repo, watcher_state_path, now=...)      # the same, reading GitHub (a read-only token is enough)

What it reports, over the last 24 hours unless it says "now": author runs started (new, restarts, follow-ups) and running now; the
author's PRs opened and merged; PRs labelled needs-owner or loop:paused (the owner's queue); deploys and rollbacks, what is
deployed and whether the watcher is halted or stopped; the budget used today; tickets ready in Jira when the caller can read Jira.
level is "warn" when the owner has something to do: a needs-owner PR, a halt or stop, a rollback, or a budget spent.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from . import gh, reviewgate
from .dispatcher import ACTIVE, Pull, Run, author_pulls, author_runs, ts


def render(cfg: dict, *, now: datetime, watcher: Optional[dict], pulls: list[Pull], runs: list[Run], reviews_today: int,
           tokens_today: int, stopped: Optional[str] = None, ready: Optional[list[str]] = None) -> tuple[str, list[str]]:
    budget, deploy = cfg["budget"], cfg["deploy"]
    since = now - timedelta(hours=24)
    warn = []
    recent = [r for r in runs if r.created >= since]
    new = sum(r.mode == "start" for r in recent)
    restarts = sum(r.mode == "restart" for r in recent)
    followups = sum(r.mode == "followup" for r in recent)
    running = sum(r.status in ACTIVE for r in runs)
    started_today = sum(r.mode in ("start", "restart") and r.created.date() == now.date() for r in runs)
    lines = [f"author runs: {new} new, {restarts} restart(s), {followups} follow-up(s); {running} running now; "
             f"{started_today} of {budget['authors_per_day']} starts used today"]
    if budget["authors_per_day"] and started_today >= budget["authors_per_day"]:
        warn.append("author budget spent")
    opened = [p for p in pulls if p.created >= since]
    merged = [p for p in pulls if p.merged and p.updated >= since]
    open_now = [p for p in pulls if p.state == "open"]
    lines.append(f"PRs: {len(opened)} opened, {len(merged)} merged; {len(open_now)} open "
                 f"({sum(p.draft for p in open_now)} draft)")
    for label in ("needs-owner", "loop:paused"):
        hits = [p for p in open_now if label in p.labels]
        lines.append(f"{label}: " + (", ".join(f"#{p.number} {p.key}" for p in hits) if hits else "none"))
        if hits and label == "needs-owner":
            warn.append(f"{len(hits)} PR(s) need the owner")
    if ready is not None:
        lines.append(f"tickets ready in Jira: {len(ready)}" + (f" ({', '.join(ready[:5])}{', ...' if len(ready) > 5 else ''})" if ready else ""))
    if watcher is None:
        lines.append("deploys: no watcher state on this box")
    else:
        hist = [h for h in watcher.get("history", []) if ts(h.get("at")) >= since]
        n_dep = sum(h.get("action") == "deployed" for h in hist)
        n_rb = sum(h.get("action") == "rolled_back" for h in hist)
        last = watcher.get("last") or {}
        lines.append(f"deploys: {n_dep} deployed, {n_rb} rolled back; live {str(watcher.get('deployed') or '?')[:12]}; "
                     f"rollbacks in a row {watcher.get('consecutive_rollbacks', 0)} of {deploy['max_consecutive_rollbacks']}; "
                     f"last tick {last.get('action', '?')} at {str(last.get('at', '?'))[:16]}")
        if n_rb:
            warn.append(f"{n_rb} rollback(s)")
        if watcher.get("consecutive_rollbacks", 0) >= deploy["max_consecutive_rollbacks"]:
            warn.append("deploys halted until the owner resumes")
    if stopped:
        lines.append(f"kill switch on: {stopped}")
        warn.append("deploy kill switch on")
    tok_cap = f"of {budget['tokens_per_day']:,}" if budget["tokens_per_day"] else "(not limited)"
    lines.append(f"budget today: {reviews_today} of {budget['reviews_per_day']} reviewer runs; {tokens_today:,} tokens {tok_cap}")
    if budget["tokens_per_day"] and tokens_today >= budget["tokens_per_day"]:
        warn.append("token budget spent")
    if reviews_today >= budget["reviews_per_day"]:
        warn.append("reviewer budget spent")
    if warn:
        lines.insert(0, "needs attention: " + "; ".join(warn))
    return ("warn" if warn else "ok"), lines


def collect(cfg: dict, repo: str, state_dir: Optional[Path], *, now: datetime, api: gh.Api = gh.rest,
            ready: Optional[list[str]] = None) -> tuple[str, list[str]]:
    d = cfg["dispatch"]
    watcher, stopped = None, None
    if state_dir is not None:
        try:
            watcher = json.loads((state_dir / "watcher.json").read_text())
        except (FileNotFoundError, ValueError):
            watcher = None
        stop = state_dir / "STOP"
        stopped = (stop.read_text().strip() or "stopped") if stop.exists() else None
    runs = author_runs(api, repo, d["author_workflow"], now - timedelta(days=7)) if d["author_logins"] else []
    pulls = author_pulls(api, repo, d["author_logins"]) if d["author_logins"] else []
    reviews, tokens = reviewgate.spent_today(api, repo, cfg["review"]["reviewer_logins"], now.date().isoformat(),
                                             author_logins=d["author_logins"])
    return render(cfg, now=now, watcher=watcher, pulls=pulls, runs=runs, reviews_today=reviews, tokens_today=tokens,
                  stopped=stopped, ready=ready)
