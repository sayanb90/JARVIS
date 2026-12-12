"""Author runs (SCRUM-292): whether the author may run now, and the record of what each run used.

    python -m devkit_loop.author gate   --config C --repo R --enabled E --mode start|restart|followup [--ticket K] [--pr N]
                                        [--ci success|failure] [--review changes_requested|approved|commented]
    python -m devkit_loop.author ticket --config C --ticket K --out FILE        # the ticket as text for the prompt (from Jira)
    python -m devkit_loop.author record --config C --repo R --ticket K --mode M [--execution-file F]

The gate writes to GITHUB_OUTPUT:
    go       true: run the author
    action   run | ready | none          (ready: CI passed on the author's draft PR, so mark it ready for review; no model run)
    ticket   the Jira key; pr: the PR number (follow-ups); branch: the PR's branch (follow-ups)
    reason   why
    allowed_bots  the loop's own bot logins, for claude-code-action's allowed_bots: github-actions[bot] (the dispatcher starts
             the author with the workflow token), review.reviewer_logins and dispatch.author_logins (they start follow-ups), each
             with and without "[bot]".  Never "*".

The ledger is one comment per PR by the author identity, marked <!-- devkit-loop:author -->, with each run's time, mode and tokens
(from claude-code-action's execution file).  dispatch.followups_per_pr counts its follow-up rounds; budget.tokens_per_pr and
tokens_per_day count its tokens together with the reviewer's.  A run that ends without a PR has nowhere to record its tokens: the
dispatcher still counts the run against budget.authors_per_day.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import config as config_mod
from . import gh, jira, reviewgate
from .dispatcher import HOLD_LABELS, KEY, is_off

MARKER = reviewgate.AUTHOR_MARKER
LABEL = "loop:author"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def decide(cfg: dict, *, enabled: str, mode: str, ticket: str, pr: Optional[dict], ledger: dict, ci: str = "", review: str = "",
           tokens_today: int = 0) -> tuple[str, str, list[str]]:
    """(action, reason, labels to add).  action: run, ready or none."""
    budget, d = cfg["budget"], cfg["dispatch"]
    if is_off(enabled):
        return "none", "the loop is switched off (LOOP_ENABLED=false)", []
    if mode not in ("start", "restart", "followup"):
        return "none", f"unknown mode {mode!r}", []
    if not ticket:
        return "none", "no ticket key (input ticket, or a PR title starting with the key)", []
    if budget["tokens_per_day"] and tokens_today >= budget["tokens_per_day"]:
        return "none", f"{tokens_today:,} tokens today reached budget.tokens_per_day ({budget['tokens_per_day']:,})", []
    if mode != "followup":
        if pr is not None and pr.get("state") == "open" and not pr.get("draft"):
            return "none", f"{ticket} already has PR #{pr['number']} ready for review", []
        return "run", f"{mode} {ticket}", []
    if pr is None or pr.get("state") != "open":
        return "none", "follow-up without an open PR", []
    login = ((pr.get("user") or {}).get("login") or "").lower()
    if login not in {x.lower() for x in d["author_logins"]}:
        return "none", f"PR #{pr['number']} is by {login}, not the author identity", []
    labels = {x.get("name") for x in pr.get("labels") or []}
    if HOLD_LABELS & labels:
        return "none", f"PR #{pr['number']} is labelled {', '.join(sorted(HOLD_LABELS & labels))}", []
    if ci == "success":
        return ("ready", f"CI passed on draft PR #{pr['number']}: mark it ready", []) if pr.get("draft") else \
               ("none", "CI passed; the PR is already ready", [])
    if ci not in ("", "failure") or review not in ("", "changes_requested"):
        return "none", f"nothing for the author to answer (ci={ci or '-'}, review={review or '-'})", []
    rounds = [r for r in ledger.get("rounds", []) if r.get("mode") == "followup"]
    if len(rounds) >= d["followups_per_pr"]:
        return "none", f"{len(rounds)} follow-up runs reached dispatch.followups_per_pr ({d['followups_per_pr']})", ["needs-owner"]
    pr_tokens = sum(int(r.get("tokens") or 0) for r in ledger.get("rounds", []))
    if budget["tokens_per_pr"] and pr_tokens >= budget["tokens_per_pr"]:
        return "none", f"{pr_tokens:,} author tokens reached budget.tokens_per_pr ({budget['tokens_per_pr']:,})", ["needs-owner"]
    return "run", f"follow-up {len(rounds) + 1} of {d['followups_per_pr']} on PR #{pr['number']} ({'CI failed' if ci else review})", []


def render_ledger(ledger: dict) -> str:
    rounds = ledger.get("rounds", [])
    tokens = sum(int(r.get("tokens") or 0) for r in rounds)
    lines = [MARKER, f"**Agent loop author:** {len(rounds)} run(s), {tokens:,} tokens so far.", "",
             "| # | When (UTC) | Mode | Tokens |", "|---|---|---|---|"]
    for i, r in enumerate(rounds, 1):
        lines.append(f"| {i} | {r.get('at', '')[:16]} | {r.get('mode', '')} | {int(r.get('tokens') or 0):,} |")
    lines += ["", "<details><summary>ledger</summary>", "", "```json", json.dumps(ledger, sort_keys=True), "```", "", "</details>"]
    return "\n".join(lines)


def find_pr(api: gh.Api, repo: str, ticket: str, author_logins: list[str], scan: int = 100) -> Optional[dict]:
    """The author identity's newest PR whose title starts with the ticket key."""
    logins = {x.lower() for x in author_logins}
    for x in api("GET", f"repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page={scan}", None) or []:
        m = KEY.search(str(x.get("title") or ""))
        if m and m.group(1) == ticket and ((x.get("user") or {}).get("login") or "").lower() in logins:
            return x
    return None


def allowed_bots(cfg: dict) -> str:
    """The bots that may start an author run: the action refuses any bot actor not named here (SCRUM-330)."""
    names: list[str] = []
    for login in ["github-actions[bot]", *cfg["review"]["reviewer_logins"], *cfg["dispatch"]["author_logins"]]:
        base = str(login).strip()
        base = base[:-5] if base.lower().endswith("[bot]") else base
        if not base or base == "*" or not base.replace("-", "").replace("_", "").isalnum():
            continue
        for n in (base, f"{base}[bot]"):
            if n not in names:
                names.append(n)
    return ",".join(names)


def _output(**kv: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    for k, v in kv.items():
        print(f"{k}={v}")
        if path:
            with open(path, "a") as f:
                f.write(f"{k}={v}\n")


def main(argv: Optional[list[str]] = None, api: gh.Api = gh.rest, jira_api: Optional[jira.Api] = None,
         now: Optional[datetime] = None) -> int:
    p = argparse.ArgumentParser(prog="devkit_loop.author")
    p.add_argument("command", choices=["gate", "ticket", "record"])
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--repo", default="")
    p.add_argument("--enabled", default="true")
    p.add_argument("--mode", default="start")
    p.add_argument("--ticket", default="")
    p.add_argument("--pr", type=int, default=0)
    p.add_argument("--ci", default="")
    p.add_argument("--review", default="")
    p.add_argument("--out", type=Path)
    p.add_argument("--execution-file", type=Path)
    a = p.parse_args(argv)
    now = now or utcnow()
    try:
        cfg = config_mod.load(a.config)
    except config_mod.ConfigError as e:
        print(f"author: config error: {e}", file=sys.stderr)
        if a.command == "gate":
            _output(go="false", action="none", reason="config error")
        return 2
    d, proj = cfg["dispatch"], cfg["project"]

    if a.command == "ticket":
        if not proj.get("jira_site"):
            print("author: project.jira_site is not set", file=sys.stderr)
            return 2
        text = jira.ticket_markdown(jira_api or jira.client(proj["jira_site"]), a.ticket)
        a.out.write_text(text)
        print(f"wrote {a.out} ({len(text)} characters)")
        return 0

    pr = api("GET", f"repos/{a.repo}/pulls/{a.pr}", None) if a.pr else None
    ticket = a.ticket
    if not ticket and pr is not None:
        m = KEY.search(str(pr.get("title") or ""))
        ticket = m.group(1) if m else ""
    if pr is None and ticket:
        pr = find_pr(api, a.repo, ticket, d["author_logins"])
    comment_id, ledger = (reviewgate.parse_status(gh.issue_comments(api, a.repo, pr["number"]), d["author_logins"], MARKER)
                          if pr else (None, {"rounds": []}))

    if a.command == "gate":
        _, tokens = reviewgate.spent_today(api, a.repo, cfg["review"]["reviewer_logins"], now.date().isoformat(),
                                           author_logins=d["author_logins"])
        action, reason, labels = decide(cfg, enabled=a.enabled, mode=a.mode, ticket=ticket, pr=pr, ledger=ledger, ci=a.ci,
                                        review=a.review, tokens_today=tokens)
        if labels and pr:
            gh.add_labels(api, a.repo, pr["number"], labels)
        _output(go="true" if action == "run" else "false", action=action, ticket=ticket, pr=str(pr["number"]) if pr else "",
                branch=(pr or {}).get("head", {}).get("ref", "") if pr and pr.get("state") == "open" else "",
                reason=reason.replace("\n", " "), allowed_bots=allowed_bots(cfg))
        return 0

    tokens = 0
    if a.execution_file and a.execution_file.exists():
        try:
            tokens = reviewgate.usage_tokens(json.loads(a.execution_file.read_text()))
        except ValueError:
            tokens = 0
    if pr is None:
        print(f"no PR for {ticket} yet: {tokens} tokens not recorded on a PR (the run still counts against budget.authors_per_day)")
        return 0
    if LABEL not in {x.get("name") for x in pr.get("labels") or []}:
        gh.add_labels(api, a.repo, pr["number"], [LABEL])
    ledger.setdefault("rounds", []).append({"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": a.mode, "tokens": tokens,
                                            "sha": (pr.get("head") or {}).get("sha", "")})
    body = render_ledger(ledger)
    if comment_id:
        api("PATCH", f"repos/{a.repo}/issues/comments/{comment_id}", {"body": body})
    else:
        api("POST", f"repos/{a.repo}/issues/{pr['number']}/comments", {"body": body})
    print(f"recorded {a.mode} run on PR #{pr['number']}: {tokens} tokens")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
