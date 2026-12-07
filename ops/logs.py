"""python -m ops logs <job> [--lines 200]: the redacted tail of a cron job's log in the prod checkout (SCRUM-267).

Vision quotes logs from here, not from `tail`: data_layer.jobrun.tail hides `token=...` assignments, bearer tokens and long opaque strings,
so a secret that reached a log never goes into a PR, a Jira comment or chat.  The log file is the one the job's line in deploy/crontab
redirects to.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

PROD_ROOT = Path("/home/tradestone/JARVIS")


def job_log(name: str, root: Path) -> str:
    from data_layer import jobrun
    jobs = jobrun.load_crontab(root) or jobrun.load_crontab()
    job = next((j for j in jobs if j.name == name), None)
    if job is None:
        raise LookupError(f"no job {name!r} in deploy/crontab")
    if not job.log:
        raise LookupError(f"{name}'s cron line writes no log under logs/")
    return job.log


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ops logs", description="redacted tail of a cron job's log")
    ap.add_argument("job")
    ap.add_argument("--lines", type=int, default=200)
    ap.add_argument("--root", default=os.environ.get("JARVIS_PROD_ROOT") or str(PROD_ROOT))
    a = ap.parse_args(argv)
    from data_layer import jobrun
    root = Path(a.root)
    try:
        log = job_log(a.job, root)
        print(jobrun.tail(log, a.lines, root=root))
    except (LookupError, ValueError, OSError) as e:
        print(f"ops logs: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
