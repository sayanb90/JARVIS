"""Path guard: a required CI check that fails when a PR changes a red (or unlisted) path without an owner's approval.

    python -m devkit_loop.pathguard --config <BASE checkout>/.devkit/loop.toml --changed changed.txt \
        --repo owner/name --pr 123 --head-sha <sha> --author <login>

It is the second lock behind CODEOWNERS.  The workflow runs this code and reads the zones from the BASE branch, so a PR cannot relax
the rules that judge it.  `--no-config` (the base has no loop config yet, i.e. the PR that installs the loop) makes every path red.

An approval counts when an owner's latest non-comment review is APPROVED on the PR's current head commit.  GitHub never lets a PR's
author approve it, so an owner who is also the author cannot approve their own PR: the check then fails and says so.
Exit 0: pass.  Exit 1: red paths without approval.  Exit 2: usage or config error.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Iterable, Optional

from . import config as config_mod
from . import gh
from . import zones as zones_mod


def owner_approved(reviews: Iterable[dict], owners: Iterable[str], head_sha: str, author: str = "") -> Optional[str]:
    """The owner login whose latest deciding review approves `head_sha`, or None."""
    owners_l = {o.lower() for o in owners}
    latest: dict[str, dict] = {}
    for r in reviews:                                   # the API lists reviews oldest first
        login = ((r.get("user") or {}).get("login") or "").lower()
        if login in owners_l and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login] = r
    for login, r in latest.items():
        if login != author.lower() and r.get("state") == "APPROVED" and r.get("commit_id") == head_sha:
            return login
    return None


def decide(changed: list[str], zones: dict, owners: list[str], reviews: list[dict], head_sha: str,
           author: str = "") -> tuple[int, list[str]]:
    """(exit code, report lines)."""
    verdicts = zones_mod.classify_all(changed, zones)
    reds = [v for v in verdicts if v.zone == "red"]
    lines = [f"{len(verdicts)} changed path(s), {len(reds)} red"]
    lines += [f"  {v}" for v in verdicts]
    if not reds:
        lines.append("PASS: only green paths changed")
        return 0, lines
    who = owner_approved(reviews, owners, head_sha, author)
    if who:
        lines.append(f"PASS: red paths approved by owner {who} on {head_sha[:12]}")
        return 0, lines
    if not owners:
        lines.append("FAIL: red paths changed and project.owners is empty, so nobody can approve them")
    elif author.lower() in {o.lower() for o in owners} and len(owners) == 1:
        lines.append(f"FAIL: red paths changed; the PR's author {author} is the only owner and GitHub does not let an author "
                     "approve their own PR. The owner merges it by hand, or a second owner account approves it.")
    else:
        lines.append(f"FAIL: red paths changed; needs an approval from {', '.join(owners)} on the current head {head_sha[:12]}")
    return 1, lines


def main(argv: Optional[list[str]] = None, api: gh.Api = gh.rest) -> int:
    p = argparse.ArgumentParser(prog="devkit_loop.pathguard")
    p.add_argument("--config", type=Path)
    p.add_argument("--no-config", action="store_true", help="the base branch has no loop config: every path is red")
    p.add_argument("--changed", type=Path, required=True, help="file with one changed path per line")
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--head-sha", required=True)
    p.add_argument("--author", default="")
    p.add_argument("--owners", default="", help="comma-separated; only with --no-config")
    a = p.parse_args(argv)
    try:
        if a.no_config:
            zones, owners = {"default": "red", "red": [], "green": []}, [o for o in a.owners.split(",") if o]
        else:
            if not a.config:
                p.error("--config or --no-config")
            cfg = config_mod.load(a.config)
            zones, owners = cfg["zones"], cfg["project"]["owners"]
        changed = [ln.strip() for ln in a.changed.read_text().splitlines() if ln.strip()]
        reviews = gh.reviews(api, a.repo, a.pr)
    except config_mod.ConfigError as e:
        print(f"path guard: config error: {e}", file=sys.stderr)
        return 2
    code, lines = decide(changed, zones, owners, reviews, a.head_sha, a.author)
    text = "\n".join(lines)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("### Loop path guard\n\n```\n" + text + "\n```\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
