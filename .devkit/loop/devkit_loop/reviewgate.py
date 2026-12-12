"""Reviewer gate and ledger: whether the reviewer may run on a PR now, and the record of each round.

    python -m devkit_loop.reviewgate gate   --config C --repo R --pr N --enabled "$LOOP_ENABLED"   # writes go=true|false, reason=..., allowed_bots=... (SCRUM-330)
    python -m devkit_loop.reviewgate record --config C --repo R --pr N --head-sha S --execution-file F

The ledger is one status comment per PR, written by the reviewer's identity and found by its marker.  Each round records the time,
the head commit, the verdict (approve, changes, comment, none) and the tokens the run used (from claude-code-action's execution
file).  The gate sums those rounds for the per-PR and per-day limits, so the budget is counted from real usage, not estimated.
Only comments by review.reviewer_logins are read, so another identity cannot reset the count by posting its own status comment.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from . import config as config_mod
from . import gh

MARKER = "<!-- devkit-loop:status -->"
JSON_RE = re.compile(r"```json\n(.*?)\n```", re.S)
VERDICTS = {"APPROVED": "approve", "CHANGES_REQUESTED": "changes", "COMMENTED": "comment", "DISMISSED": "none"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------------------------------------ the ledger
def parse_status(comments: Iterable[dict], reviewer_logins: Iterable[str], marker: str = MARKER) -> tuple[Optional[int], dict]:
    """(comment id, status) from the newest status comment by a reviewer identity; (None, empty status) if there is none.
    `marker` picks the ledger: the reviewer's (default) or the author's (devkit_loop.author.MARKER)."""
    logins = {x.lower() for x in reviewer_logins}
    found: tuple[Optional[int], dict] = (None, {"rounds": []})
    for c in comments:
        body = c.get("body") or ""
        if marker not in body or ((c.get("user") or {}).get("login") or "").lower() not in logins:
            continue
        m = JSON_RE.search(body)
        try:
            status = json.loads(m.group(1)) if m else None
        except ValueError:
            status = None
        if isinstance(status, dict) and isinstance(status.get("rounds"), list):
            found = (c.get("id"), status)
    return found


def render_status(status: dict, max_rounds: int) -> str:
    rounds = status.get("rounds", [])
    not_approved = sum(1 for r in rounds if r.get("verdict") != "approve")
    tokens = sum(int(r.get("tokens") or 0) for r in rounds)
    lines = [MARKER, f"**Agent loop:** review round {not_approved} of {max_rounds}, {len(rounds)} run(s), {tokens:,} tokens so far.", ""]
    if status.get("stopped"):
        lines += [f"Stopped: {status['stopped']}", ""]
    lines += ["| # | When (UTC) | Commit | Verdict | Tokens |", "|---|---|---|---|---|"]
    for i, r in enumerate(rounds, 1):
        lines.append(f"| {i} | {r.get('at', '')[:16]} | {str(r.get('sha', ''))[:12]} | {r.get('verdict', '')} | {int(r.get('tokens') or 0):,} |")
    lines += ["", "<details><summary>ledger</summary>", "", "```json", json.dumps(status, sort_keys=True), "```", "", "</details>"]
    return "\n".join(lines)


def usage_tokens(execution: Any) -> int:
    """Tokens a run used, from claude-code-action's execution file (a list of SDK messages): the `result` message's usage.
    Input, output and cache-creation tokens count; cache reads do not.  0 when the file has no usage."""
    messages = execution if isinstance(execution, list) else [execution]
    total = 0
    for m in messages:
        if isinstance(m, dict) and m.get("type") == "result" and isinstance(m.get("usage"), dict):
            u = m["usage"]
            total = sum(int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens"))
    return total


def latest_verdict(reviews: Iterable[dict], reviewer_logins: Iterable[str], head_sha: str) -> str:
    logins = {x.lower() for x in reviewer_logins}
    verdict = "none"
    for r in reviews:
        if ((r.get("user") or {}).get("login") or "").lower() in logins and r.get("commit_id") == head_sha:
            verdict = VERDICTS.get(r.get("state", ""), verdict)
    return verdict


# ------------------------------------------------------------------------------------------------ the decision
def decide(cfg: dict, *, enabled: str, status: dict, head_sha: str, draft: bool, author: str,
           rounds_today: int, tokens_today: int) -> tuple[bool, str, list[str]]:
    """(go, reason, labels to add)."""
    review, budget = cfg["review"], cfg["budget"]
    rounds = status.get("rounds", [])
    if str(enabled).strip().lower() in ("false", "0", "off", "no"):
        return False, "the loop is switched off (LOOP_ENABLED=false)", []
    if draft:
        return False, "the PR is a draft", []
    if review.get("only_authors") and author.lower() not in {a.lower() for a in review["only_authors"]}:
        return False, f"{author} is not in review.only_authors", []
    if rounds and rounds[-1].get("sha") == head_sha:
        return False, f"this commit {head_sha[:12]} was already reviewed", []
    not_approved = sum(1 for r in rounds if r.get("verdict") != "approve")
    if not_approved >= review["max_rounds"]:
        return False, f"{not_approved} rounds without approval reached review.max_rounds ({review['max_rounds']})", ["needs-owner"]
    if len(rounds) >= budget["reviews_per_pr"]:
        return False, f"{len(rounds)} reviewer runs reached budget.reviews_per_pr ({budget['reviews_per_pr']})", ["needs-owner"]
    pr_tokens = sum(int(r.get("tokens") or 0) for r in rounds)
    if budget["tokens_per_pr"] and pr_tokens >= budget["tokens_per_pr"]:
        return False, f"{pr_tokens:,} tokens reached budget.tokens_per_pr ({budget['tokens_per_pr']:,})", ["needs-owner"]
    if rounds_today >= budget["reviews_per_day"]:
        return False, f"{rounds_today} reviewer runs today reached budget.reviews_per_day ({budget['reviews_per_day']})", ["loop:paused"]
    if budget["tokens_per_day"] and tokens_today >= budget["tokens_per_day"]:
        return False, f"{tokens_today:,} tokens today reached budget.tokens_per_day ({budget['tokens_per_day']:,})", ["loop:paused"]
    return True, f"round {not_approved + 1} of {review['max_rounds']}", []


AUTHOR_MARKER = "<!-- devkit-loop:author -->"


def spent_today(api: gh.Api, repo: str, reviewer_logins: list[str], today: str, scan: int = 100,
                author_logins: Iterable[str] = ()) -> tuple[int, int]:
    """(reviewer runs, tokens) recorded today across the PRs updated today.  Tokens include the author runs' ledger when
    author_logins is given, so budget.tokens_per_day covers both roles."""
    runs = tokens = 0
    author_logins = list(author_logins)
    pulls = api("GET", f"repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page={scan}", None) or []
    for pr in pulls:
        if str(pr.get("updated_at", ""))[:10] < today:
            break
        comments = gh.issue_comments(api, repo, pr["number"])
        _, status = parse_status(comments, reviewer_logins)
        for r in status.get("rounds", []):
            if str(r.get("at", ""))[:10] == today:
                runs += 1
                tokens += int(r.get("tokens") or 0)
        if author_logins:
            _, authored = parse_status(comments, author_logins, AUTHOR_MARKER)
            tokens += sum(int(r.get("tokens") or 0) for r in authored.get("rounds", []) if str(r.get("at", ""))[:10] == today)
    return runs, tokens


def _output(**kv: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    for k, v in kv.items():
        print(f"{k}={v}")
        if path:
            with open(path, "a") as f:
                f.write(f"{k}={v}\n")


def main(argv: Optional[list[str]] = None, api: gh.Api = gh.rest, now: Optional[datetime] = None) -> int:
    p = argparse.ArgumentParser(prog="devkit_loop.reviewgate")
    p.add_argument("command", choices=["gate", "record"])
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--enabled", default="true")
    p.add_argument("--head-sha", default="")
    p.add_argument("--execution-file", type=Path)
    a = p.parse_args(argv)
    now = now or utcnow()
    try:
        cfg = config_mod.load(a.config)
    except config_mod.ConfigError as e:
        print(f"reviewgate: config error: {e}", file=sys.stderr)
        _output(go="false", reason="config error")
        return 2
    logins = cfg["review"]["reviewer_logins"]
    pr = api("GET", f"repos/{a.repo}/pulls/{a.pr}", None)
    head = a.head_sha or pr["head"]["sha"]
    comment_id, status = parse_status(gh.issue_comments(api, a.repo, a.pr), logins)
    if a.command == "gate":
        runs, tokens = spent_today(api, a.repo, logins, now.date().isoformat(),
                                   author_logins=cfg.get("dispatch", {}).get("author_logins", []))
        go, reason, labels = decide(cfg, enabled=a.enabled, status=status, head_sha=head, draft=bool(pr.get("draft")),
                                    author=(pr.get("user") or {}).get("login", ""), rounds_today=runs, tokens_today=tokens)
        if labels:
            gh.add_labels(api, a.repo, a.pr, labels)
        _output(go="true" if go else "false", reason=reason.replace("\n", " "), allowed_bots=config_mod.allowed_bots(cfg))
        return 0
    tokens = 0
    if a.execution_file and a.execution_file.exists():
        try:
            tokens = usage_tokens(json.loads(a.execution_file.read_text()))
        except ValueError:
            tokens = 0
    verdict = latest_verdict(gh.reviews(api, a.repo, a.pr), logins, head)
    status.setdefault("rounds", []).append({"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "sha": head, "verdict": verdict, "tokens": tokens})
    body = render_status(status, cfg["review"]["max_rounds"])
    if comment_id:
        api("PATCH", f"repos/{a.repo}/issues/comments/{comment_id}", {"body": body})
    else:
        api("POST", f"repos/{a.repo}/issues/{a.pr}/comments", {"body": body})
    print(f"recorded round: {verdict}, {tokens} tokens")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
