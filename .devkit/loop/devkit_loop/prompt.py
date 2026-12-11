"""The reviewer's prompt for one run: the base prompt, this run's facts, each changed path with its zone, and the repo checklist.

    python -m devkit_loop.prompt --config <BASE>/.devkit/loop.toml --repo R --pr N --head-sha S --changed changed.txt

Zones are computed here with zones.classify (SCRUM-301) and handed to the model path by path.  Before, the prompt gave the red
patterns and "any path no pattern names is red too", and the model misread which paths a glob such as `tests/**` covers.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

from . import config as config_mod
from . import zones as zones_mod

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
MAX_LISTED = 300            # paths listed one by one; a bigger PR gets the counts and its red paths only


def build(cfg: dict, *, repo: str, pr: int, head_sha: str, changed: list[str], base_prompt: str) -> str:
    review, merge = cfg["review"], cfg.get("merge", {})
    gate = review["mode"] == "gate"
    out = [base_prompt.rstrip(), "", "## This run", "",
           f"- Repository {repo}, pull request #{pr}, head commit {head_sha}.",
           f"- Mode: **{review['mode']}**. " + ("Use --approve or --request-changes." if gate
                                                else "Use `gh pr review --comment` only; do not approve or request changes.")]
    if gate and merge.get("auto"):
        out.append(f"- Auto-merge is on for PRs by {', '.join(merge.get('auto_authors', []))}: when such a PR changes only green "
                   "paths, your approval is what merges it (after the required checks pass). Approve only what you would merge.")
    verdicts = zones_mod.classify_all(changed, cfg["zones"])
    reds = [v for v in verdicts if v.zone == "red"]
    out += ["", "## Changed paths and their zones", "",
            f"{len(verdicts)} changed path(s), {len(reds)} red. The zone of each path was computed from the base branch's "
            "`.devkit/loop.toml` and is final; do not recompute it from the patterns."]
    if reds:
        out.append("The red paths need the owner's approval whatever you decide; say so in your summary.")
    out.append("")
    shown = verdicts if len(verdicts) <= MAX_LISTED else reds
    out += [f"- `{v.path}`: **{v.zone}**" + (f" (`{v.pattern}`)" if v.pattern else " (no pattern: red by default)") for v in shown]
    if shown is not verdicts:
        out.append(f"- ... and {len(verdicts) - len(reds)} green path(s) not listed")
    out += ["", "## Repo checklist", ""]
    out += [f"- {item}" for item in (review["checklist"] or ["(none)"])]
    return "\n".join(out) + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="devkit_loop.prompt")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--head-sha", required=True)
    p.add_argument("--changed", type=Path, required=True, help="file with one changed path per line")
    a = p.parse_args(argv)
    try:
        cfg = config_mod.load(a.config)
    except config_mod.ConfigError as e:
        print(f"prompt: config error: {e}", file=sys.stderr)
        return 2
    changed = [ln.strip() for ln in a.changed.read_text().splitlines() if ln.strip()]
    sys.stdout.write(build(cfg, repo=a.repo, pr=a.pr, head_sha=a.head_sha, changed=changed,
                           base_prompt=(PROMPTS / "reviewer.md").read_text()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
