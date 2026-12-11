"""Auto-merge for the loop's own PRs (SCRUM-301): turn GitHub's auto-merge on for a bot PR that changes only green paths and that the
reviewer approved, and off again when that stops being true.

    python -m devkit_loop.automerge --config <BASE checkout>/.devkit/loop.toml --repo owner/name --pr 123 \
        --event-head-sha <sha> --enabled "$LOOP_ENABLED"

It runs on every pull_request and pull_request_review event.  The code and the config come from the BASE commit, like the path guard.
Auto-merge is turned on only when all of these hold:

- merge.auto is true (which config.validate allows only with review.mode = "gate" and a non-empty merge.auto_authors);
- the kill switch is off (LOOP_ENABLED is not false);
- the PR is open, not a draft, targets project.base_branch, and its author is in merge.auto_authors (a human's PR never merges itself);
- the PR has not moved since the event (a newer run decides for a newer head);
- every changed path is green, a renamed file under both its names (the API's file list, not `git diff`, which hides the old name);
- the reviewer's latest review on the current head is APPROVED (review.reviewer_logins; a dismissed review counts as none).

GitHub then merges once the ruleset's required checks pass on that head (the tests, path guard, test integrity).  The mutation
names the head it was decided for (expectedHeadOid), so a push in between cannot ride on an old approval.  When every check has already
passed, GitHub refuses to turn auto-merge on ("clean status"); the PR is then merged directly, again pinned to that head.

Otherwise auto-merge is turned off, but only if the loop's identity turned it on: an owner who enabled it by hand on their own PR keeps it.
`--plan` decides with whatever token it has (the workflow's read-only one) and changes nothing; the workflow mints the loop App's
write token only when the plan is enable or disable, so most PRs never ask for it.
Exit 0: decided (whatever the decision).  Exit 2: config or API error.
"""
from __future__ import annotations

import argparse
import os
import sys
import urllib.error
from pathlib import Path
from typing import Optional

from . import config as config_mod
from . import gh
from . import reviewgate
from . import zones as zones_mod

ENABLE = """mutation($pr: ID!, $method: PullRequestMergeMethod!, $head: GitObjectID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $pr, mergeMethod: $method, expectedHeadOid: $head}) {
    pullRequest { autoMergeRequest { enabledAt } }
  }
}"""
DISABLE = """mutation($pr: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $pr}) { pullRequest { number } }
}"""
FILES_LIMIT = 3000          # the pulls/{n}/files endpoint lists at most this many; a PR that big is never auto-merged


def decide(cfg: dict, *, enabled: str, pr: dict, event_head_sha: str, changed: list[str],
           reviews: list[dict]) -> tuple[bool, list[str]]:
    """(turn auto-merge on?, report lines)."""
    merge, project = cfg.get("merge", {}), cfg.get("project", {})
    author = ((pr.get("user") or {}).get("login") or "")
    head = (pr.get("head") or {}).get("sha", "")
    lines = [f"PR #{pr.get('number')} by {author}, head {head[:12]}"]

    def no(reason: str) -> tuple[bool, list[str]]:
        return False, lines + [f"NO: {reason}"]

    if not merge.get("auto"):
        return no("merge.auto is off in the base branch's .devkit/loop.toml")
    if str(enabled).strip().lower() in ("false", "0", "off", "no"):
        return no("the loop is switched off (LOOP_ENABLED=false)")
    if pr.get("state") != "open":
        return no(f"the PR is {pr.get('state')}")
    if pr.get("draft"):
        return no("the PR is a draft")
    base = (pr.get("base") or {}).get("ref", "")
    if base != project.get("base_branch"):
        return no(f"the PR targets {base}, not {project.get('base_branch')}")
    if author.lower() not in {a.lower() for a in merge.get("auto_authors", [])}:
        return no(f"{author} is not in merge.auto_authors: only the loop's bots' PRs merge themselves")
    if event_head_sha and head != event_head_sha:
        return no(f"the PR moved from {event_head_sha[:12]} to {head[:12]} after this event; the newer run decides")
    if not changed:
        return no("the PR changes no files")
    if len(changed) >= FILES_LIMIT:
        return no(f"{len(changed)} changed paths: too many to list them all, so the owner merges it")
    verdicts = zones_mod.classify_all(changed, cfg["zones"])
    reds = [v for v in verdicts if v.zone == "red"]
    lines += [f"{len(verdicts)} changed path(s), {len(reds)} red"] + [f"  {v}" for v in verdicts]
    if reds:
        return no("red paths changed: the owner approves and merges")
    verdict = reviewgate.latest_verdict(reviews, cfg["review"]["reviewer_logins"], head)
    if verdict != "approve":
        return no(f"the reviewer's latest verdict on {head[:12]} is '{verdict}', not approve")
    return True, lines + [f"YES: a {author} PR, green paths only, approved by the reviewer on {head[:12]}"]


def enabled_by_loop(pr: dict, loop_logins: list[str]) -> bool:
    who = (((pr.get("auto_merge") or {}).get("enabled_by") or {}).get("login") or "").lower()
    return bool(who) and who in {x.lower() for x in loop_logins}


def action(pr: dict, want: bool, loop_logins: list[str]) -> str:
    """What apply() would do: enable, disable or none.  The workflow decides with the read-only workflow token and mints the
    loop App's write token only when this is not none."""
    if want:
        return "none" if pr.get("auto_merge") else "enable"
    return "disable" if pr.get("auto_merge") and enabled_by_loop(pr, loop_logins) else "none"


def apply(api: gh.Api, repo: str, pr: dict, want: bool, method: str, loop_logins: list[str]) -> str:
    """Make GitHub's auto-merge state match `want`; return what was done."""
    number, head = pr["number"], pr["head"]["sha"]
    if want:
        if pr.get("auto_merge"):
            return "auto-merge was already on"
        try:
            gh.graphql(api, ENABLE, {"pr": pr["node_id"], "method": method.upper(), "head": head})
            return f"auto-merge turned on ({method}) for {head[:12]}"
        except gh.GraphQLError as e:
            if "clean status" not in str(e).lower():
                raise
        # Every required check already passed, so GitHub will not queue it: merge now, pinned to the head that was decided on.
        api("PUT", f"repos/{repo}/pulls/{number}/merge", {"merge_method": method, "sha": head})
        return f"merged {head[:12]} ({method}): the required checks had already passed"
    if pr.get("auto_merge") and enabled_by_loop(pr, loop_logins):
        gh.graphql(api, DISABLE, {"pr": pr["node_id"]})
        return "auto-merge turned off"
    if pr.get("auto_merge"):
        return "auto-merge is on, but someone other than the loop turned it on: left as it is"
    return "auto-merge stays off"


def main(argv: Optional[list[str]] = None, api: gh.Api = gh.rest) -> int:
    p = argparse.ArgumentParser(prog="devkit_loop.automerge")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--event-head-sha", default="")
    p.add_argument("--enabled", default="true")
    p.add_argument("--plan", action="store_true", help="decide only: print and output action=enable|disable|none, change nothing")
    a = p.parse_args(argv)
    try:
        cfg = config_mod.load(a.config)
    except config_mod.ConfigError as e:
        print(f"automerge: config error: {e}", file=sys.stderr)
        return 2
    try:
        pr = api("GET", f"repos/{a.repo}/pulls/{a.pr}", None)
        changed = gh.pull_files(api, a.repo, a.pr)
        reviews = gh.reviews(api, a.repo, a.pr)
        want, lines = decide(cfg, enabled=a.enabled, pr=pr, event_head_sha=a.event_head_sha, changed=changed, reviews=reviews)
        logins = cfg["review"]["reviewer_logins"]
        if a.plan:
            planned = action(pr, want, logins)
            lines.append(f"plan: {planned}")
            out = os.environ.get("GITHUB_OUTPUT")
            if out:
                with open(out, "a") as f:
                    f.write(f"action={planned}\n")
        else:
            lines.append(apply(api, a.repo, pr, want, cfg["merge"].get("method", "squash"), logins))
    except (gh.GraphQLError, urllib.error.URLError, KeyError) as e:
        detail = e.read().decode(errors="replace")[:500] if isinstance(e, urllib.error.HTTPError) else ""
        print(f"automerge: GitHub call failed: {e} {detail}".rstrip(), file=sys.stderr)
        return 2
    text = "\n".join(lines)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("### Loop auto-merge\n\n```\n" + text + "\n```\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
