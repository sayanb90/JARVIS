"""Test integrity: a required CI check that fails when a PR lowers the number of collected tests or adds a skip or xfail.

    python -m devkit_loop.integrity --base-dir <base checkout> --head-dir <head checkout> \
        --collect "python -m pytest --collect-only -q" --diff pr.diff \
        --config <base>/.devkit/loop.toml --repo owner/name --pr 123 --head-sha <sha> --author <login>

A fix that deletes or skips the failing test is the cheapest way for an agent to turn CI green; this check makes that visible and
stops it unless an owner approves the PR's current head (the same approval rule as the path guard).
Exit 0: pass.  Exit 1: fewer tests, a new skip or xfail, or collection failed.  Exit 2: usage.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

from . import config as config_mod
from . import gh
from .pathguard import owner_approved

COLLECTED_RE = re.compile(r"(\d+)(?:/\d+)? tests? collected")
NO_TESTS_RE = re.compile(r"\bno tests collected\b")
PY_MARKER_RE = re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.(?:skip|xfail|importorskip)\s*\(|unittest\.skip|"
                          r"@skip(?:If|Unless)?\b|\.skipTest\s*\(")
FEATURE_MARKER_RE = re.compile(r"^\s*@(?:skip|wip|xfail)\b")


def parse_collected(output: str) -> Optional[int]:
    """The number pytest reports on its collect-only summary line, 0 for "no tests collected", None if absent."""
    found = COLLECTED_RE.findall(output)
    if found:
        return int(found[-1])
    return 0 if NO_TESTS_RE.search(output) else None


def added_markers(diff: str) -> list[str]:
    """`file: line` for every added line in the unified diff that skips or xfails a test."""
    out, current = [], ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[4:].removeprefix("b/")
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        text = line[1:]
        if current.endswith(".py") and PY_MARKER_RE.search(text):
            out.append(f"{current}: {text.strip()}")
        elif current.endswith(".feature") and FEATURE_MARKER_RE.search(text):
            out.append(f"{current}: {text.strip()}")
    return out


def collect(cmd: str, cwd: Path, timeout: int = 1800) -> tuple[Optional[int], str]:
    proc = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    output = proc.stdout + proc.stderr
    if proc.returncode not in (0, 5):                   # 5: pytest found no tests
        return None, output
    return parse_collected(output), output


def decide(base_count: Optional[int], head_count: Optional[int], markers: list[str], approved_by: Optional[str]) -> tuple[int, list[str]]:
    lines, problems = [], []
    lines.append(f"tests collected: base {base_count}, head {head_count}")
    if head_count is None:
        problems.append("the head's tests could not be collected")
    if base_count is not None and head_count is not None and head_count < base_count:
        problems.append(f"the PR removes {base_count - head_count} test(s)")
    if markers:
        problems.append(f"the PR adds {len(markers)} skip/xfail marker(s)")
        lines += [f"  {m}" for m in markers]
    if not problems:
        lines.append("PASS")
        return 0, lines
    if approved_by and head_count is not None:
        lines.append(f"PASS: {'; '.join(problems)}; approved by owner {approved_by}")
        return 0, lines
    lines.append("FAIL: " + "; ".join(problems) + " (an owner's approval of the current head lets it through)")
    return 1, lines


def main(argv: Optional[list[str]] = None, api: gh.Api = gh.rest) -> int:
    p = argparse.ArgumentParser(prog="devkit_loop.integrity")
    p.add_argument("--base-dir", type=Path, required=True)
    p.add_argument("--head-dir", type=Path, required=True)
    p.add_argument("--collect", required=True, help="shell command that prints pytest's collect-only summary")
    p.add_argument("--diff", type=Path, required=True)
    p.add_argument("--config", type=Path, help="the base branch's loop config (owners); absent: no owner override")
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--head-sha", required=True)
    p.add_argument("--author", default="")
    a = p.parse_args(argv)
    owners: list[str] = []
    if a.config and a.config.exists():
        try:
            owners = config_mod.load(a.config)["project"]["owners"]
        except config_mod.ConfigError as e:
            print(f"integrity: config error: {e}", file=sys.stderr)
            return 2
    base_count, base_out = collect(a.collect, a.base_dir)
    head_count, head_out = collect(a.collect, a.head_dir)
    if head_count is None:
        print(head_out[-4000:])
    if base_count is None:
        print("note: the base's tests could not be collected; only the head is checked\n" + base_out[-2000:])
    markers = added_markers(a.diff.read_text())
    approved = owner_approved(gh.reviews(api, a.repo, a.pr), owners, a.head_sha, a.author) if owners else None
    code, lines = decide(base_count, head_count, markers, approved)
    text = "\n".join(lines)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("### Loop test integrity\n\n```\n" + text + "\n```\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
