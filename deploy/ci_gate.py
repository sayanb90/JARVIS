"""Is CI green for this commit? deploy/release.sh asks before it changes anything on the server (SCRUM-281).

  python deploy/ci_gate.py <sha>      exit 0: the `tests` workflow passed on <sha>; exit 1: it failed, is still running or is
                                      missing; exit 2: GitHub could not be asked (no gh, no credential, network)

CI (.github/workflows/tests.yml) runs the whole suite on prod's interpreter with requirements.lock (SCRUM-280), so a green run on the
exact commit is what lets the release run only the `release`-marked smoke set (SCRUM-282).  It reads the run through the `gh` CLI of
the user running the release (a read-only token: Actions read, Contents read).  Standard library only: it runs before pip install.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Callable

WORKFLOW = "tests.yml"
REPO = os.environ.get("JARVIS_GH_REPO", "sayanb90/JARVIS")


def _gh(path: str) -> str:
    return subprocess.run(["gh", "api", path], capture_output=True, text=True, check=True, timeout=60).stdout


def verdict(sha: str, gh: Callable[[str], str] = _gh) -> tuple[int, str]:
    """(exit code, one line for the release log) for the newest `tests` run on `sha`."""
    try:
        data = json.loads(gh(f"repos/{REPO}/actions/workflows/{WORKFLOW}/runs?head_sha={sha}&per_page=20"))
    except FileNotFoundError:
        return 2, "gh is not installed for this user: cannot read CI"
    except subprocess.CalledProcessError as e:
        return 2, f"gh api failed (no credential or no network?): {(e.stderr or '').strip()[:200]}"
    except (subprocess.TimeoutExpired, ValueError) as e:
        return 2, f"could not read CI: {e}"
    runs = sorted(data.get("workflow_runs") or [], key=lambda r: r.get("run_started_at") or r.get("created_at") or "")
    if not runs:
        return 1, f"CI has no {WORKFLOW} run for {sha}"
    run = runs[-1]
    url = run.get("html_url", "")
    if run.get("status") != "completed":
        return 1, f"CI is still {run.get('status')} for {sha} {url}"
    if run.get("conclusion") != "success":
        return 1, f"CI is not green for {sha} ({run.get('conclusion')}) {url}"
    return 0, f"CI is green for {sha} {url}"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or not argv[0].strip():
        print("usage: python deploy/ci_gate.py <commit sha>", file=sys.stderr)
        return 2
    code, line = verdict(argv[0].strip())
    print(line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
