"""Loop dispatcher (SCRUM-292): start one author run per ready ticket, within the kill switch, the budget and the concurrency cap.

    python -m devkit_loop.dispatcher --config .devkit/loop.toml --repo OWNER/NAME --enabled "$LOOP_ENABLED" [--dry-run]

A scheduled workflow (dev-kit's loop-dispatch.yml) runs it every 30 minutes.  Each tick, in this order:

  1. LOOP_ENABLED is false: nothing.
  2. budget.authors_per_day author runs started today (UTC; new tickets and restarts), or budget.tokens_per_day spent: nothing.
  3. budget.max_concurrent_authors author runs queued or running: nothing.
  4. Restarts first.  A ticket the loop took whose author has gone quiet for dispatch.restart_after_hours (no run in progress, no PR
     or only a draft one, nothing updated since) is started again, at most dispatch.max_restarts times; then it is held for the owner.
  5. Then new tickets from Jira: label dispatch.ready_label and project.label, status To Do, by priority then age; a ticket counts as
     taken once any author run is named after it or a PR of the author's carries its key.

Starting a ticket is a workflow_dispatch of the repo's dispatch.author_workflow with inputs `ticket` and `mode` (start or restart).
The caller workflow names each run "loop author <KEY> <mode>" (run-name), which is how a later tick knows what ran.  Follow-up runs
(answering CI or review on the PR) are named the same way with mode `followup`: they count as running, not against authors_per_day.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

from . import config as config_mod
from . import gh, jira, reviewgate

ACTIVE = {"queued", "in_progress", "waiting", "requested", "pending"}
MODES = ("start", "restart", "followup")
RUN_NAME = re.compile(r"^loop author (?P<key>[A-Z][A-Z0-9]+-\d+)\b.*\b(?P<mode>start|restart|followup)\s*$")
KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")
HOLD_LABELS = {"needs-owner", "loop:paused"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ts(s: Optional[str]) -> datetime:
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")) if s else datetime.min.replace(tzinfo=timezone.utc)


def is_off(enabled: str) -> bool:
    return str(enabled).strip().lower() in ("false", "0", "off", "no")


@dataclass
class Run:
    """One run of the author workflow."""
    key: str
    mode: str
    status: str
    created: datetime
    updated: datetime


@dataclass
class Pull:
    """One PR of the author identity (open, or closed recently)."""
    number: int
    key: str
    draft: bool
    state: str                          # open or closed
    merged: bool
    created: datetime
    updated: datetime
    labels: list[str] = field(default_factory=list)


@dataclass
class Plan:
    start: list[tuple[str, str]]        # (ticket, mode) to start now
    held: list[tuple[str, str]]         # (ticket, why it waits)
    reason: str


def parse_run(item: dict) -> Optional[Run]:
    m = RUN_NAME.match(str(item.get("display_title") or item.get("name") or ""))
    if not m:
        return None
    return Run(m["key"], m["mode"], str(item.get("status") or ""), ts(item.get("created_at")), ts(item.get("updated_at")))


def parse_pull(item: dict) -> Optional[Pull]:
    m = KEY.search(str(item.get("title") or ""))
    if not m:
        return None
    return Pull(int(item["number"]), m.group(1), bool(item.get("draft")), str(item.get("state") or ""), bool(item.get("merged_at")),
                ts(item.get("created_at")), ts(item.get("updated_at")), [str(x.get("name")) for x in item.get("labels") or []])


# ------------------------------------------------------------------------------------------------ the decision

def plan(cfg: dict, *, enabled: str, ready: Iterable[str], runs: list[Run], pulls: list[Pull], now: datetime,
         tokens_today: int = 0) -> Plan:
    budget, d = cfg["budget"], cfg["dispatch"]
    if is_off(enabled):
        return Plan([], [], "the loop is switched off (LOOP_ENABLED=false)")
    started = [r for r in runs if r.mode in ("start", "restart") and r.created.date() == now.date()]
    left = budget["authors_per_day"] - len(started)
    if left <= 0:
        return Plan([], [], f"{len(started)} author run(s) started today reached budget.authors_per_day ({budget['authors_per_day']})")
    if budget["tokens_per_day"] and tokens_today >= budget["tokens_per_day"]:
        return Plan([], [], f"{tokens_today:,} tokens today reached budget.tokens_per_day ({budget['tokens_per_day']:,})")
    active = [r for r in runs if r.status in ACTIVE]
    slots = budget["max_concurrent_authors"] - len(active)
    if slots <= 0:
        return Plan([], [], f"{len(active)} author run(s) in progress reached budget.max_concurrent_authors "
                            f"({budget['max_concurrent_authors']})")
    room = min(left, slots)
    by_key: dict[str, list[Run]] = {}
    for r in runs:
        by_key.setdefault(r.key, []).append(r)
    pulls_by_key: dict[str, list[Pull]] = {}
    for p in pulls:
        pulls_by_key.setdefault(p.key, []).append(p)
    start: list[tuple[str, str]] = []
    held: list[tuple[str, str]] = []
    quiet = timedelta(hours=d["restart_after_hours"])
    for key in sorted(by_key, key=lambda k: min(r.created for r in by_key[k])):
        rs, ps = by_key[key], pulls_by_key.get(key, [])
        if any(r.status in ACTIVE for r in rs):
            continue
        open_prs = [p for p in ps if p.state == "open"]
        if (ps and not open_prs) or any(not p.draft or HOLD_LABELS & set(p.labels) for p in open_prs):
            continue                    # done, closed, with the reviewer, or with the owner
        last = max([r.updated for r in rs] + [p.updated for p in open_prs])
        if now - last < quiet:
            continue
        restarts = sum(r.mode == "restart" for r in rs)
        hours = int((now - last).total_seconds() // 3600)
        if restarts >= d["max_restarts"]:
            held.append((key, f"quiet for {hours} h after {restarts} restart(s): needs the owner"))
        elif len(start) < room:
            start.append((key, "restart"))
        else:
            held.append((key, f"quiet for {hours} h: restart waits for a free slot"))
    taken = set(by_key) | set(pulls_by_key)
    for key in ready:
        if key in taken or any(k == key for k, _ in start):
            continue
        if len(start) < room:
            start.append((key, "start"))
        else:
            held.append((key, "waits: no free slot or no budget left today"))
    return Plan(start, held, f"{len(start)} to start; {left} start(s) left today, {slots} slot(s) free")


# ------------------------------------------------------------------------------------------------ GitHub and Jira

def author_runs(api: gh.Api, repo: str, workflow: str, since: datetime) -> list[Run]:
    q = urllib.parse.quote(f">={since:%Y-%m-%d}")
    res = api("GET", f"repos/{repo}/actions/workflows/{workflow}/runs?created={q}&per_page=100", None) or {}
    return [r for r in (parse_run(x) for x in res.get("workflow_runs", [])) if r is not None]


def author_pulls(api: gh.Api, repo: str, author_logins: Iterable[str], scan: int = 100) -> list[Pull]:
    """The author identity's PRs among the `scan` most recently updated (open and closed)."""
    logins = {x.lower() for x in author_logins}
    items = api("GET", f"repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page={scan}", None) or []
    out = []
    for x in items:
        if ((x.get("user") or {}).get("login") or "").lower() in logins:
            p = parse_pull(x)
            if p:
                out.append(p)
    return out


def dispatch(api: gh.Api, repo: str, workflow: str, ref: str, key: str, mode: str) -> None:
    api("POST", f"repos/{repo}/actions/workflows/{workflow}/dispatches", {"ref": ref, "inputs": {"ticket": key, "mode": mode}})


def _summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write("\n".join(lines) + "\n")


def main(argv: Optional[list[str]] = None, api: gh.Api = gh.rest, jira_api: Optional[jira.Api] = None,
         now: Optional[datetime] = None) -> int:
    p = argparse.ArgumentParser(prog="devkit_loop.dispatcher")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--enabled", default="true")
    p.add_argument("--dry-run", action="store_true", help="print the plan; start nothing")
    a = p.parse_args(argv)
    now = now or utcnow()
    try:
        cfg = config_mod.load(a.config)
    except config_mod.ConfigError as e:
        print(f"dispatcher: config error: {e}", file=sys.stderr)
        return 2
    proj, d = cfg["project"], cfg["dispatch"]
    if not d["author_logins"]:
        print("dispatcher: dispatch.author_logins is empty: the author needs its own identity (see loop/README.md)", file=sys.stderr)
        return 2
    try:
        runs = author_runs(api, a.repo, d["author_workflow"], now - timedelta(days=14))
        pulls = author_pulls(api, a.repo, d["author_logins"])
        _, tokens = reviewgate.spent_today(api, a.repo, cfg["review"]["reviewer_logins"], now.date().isoformat(),
                                           author_logins=d["author_logins"])
        ready: list[str] = []
        if not is_off(a.enabled):
            if not (proj.get("jira_site") and proj.get("jira") and proj.get("label")):
                print("dispatcher: project.jira_site, project.jira and project.label are needed to read tickets", file=sys.stderr)
                return 2
            ready = jira.search_keys(jira_api or jira.client(proj["jira_site"]),
                                     jira.ready_jql(proj["jira"], proj["label"], d["ready_label"]))
    except (urllib.error.URLError, KeyError, ValueError) as e:
        print(f"dispatcher: cannot read GitHub or Jira: {e}", file=sys.stderr)
        return 2
    pl = plan(cfg, enabled=a.enabled, ready=ready, runs=runs, pulls=pulls, now=now, tokens_today=tokens)
    print(json.dumps({"dry_run": a.dry_run, "ready": ready, **asdict(pl)}, indent=1))
    lines = [f"### Loop dispatcher{' (dry run)' if a.dry_run else ''}", "", pl.reason, ""]
    lines += [f"- start {k} ({m})" for k, m in pl.start] + [f"- held {k}: {why}" for k, why in pl.held]
    _summary(lines)
    if a.dry_run:
        return 0
    for key, mode in pl.start:
        dispatch(api, a.repo, d["author_workflow"], proj["base_branch"], key, mode)
        print(f"started {key} ({mode})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
