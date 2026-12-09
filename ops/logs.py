"""python -m ops logs <job> [--lines 200] [--log logs/x.log]: the redacted tail of a cron job's logs in the prod checkout (SCRUM-267).

Vision quotes logs from here, not from `tail`: data_layer.jobrun.tail hides `token=...` assignments, bearer tokens and long opaque strings,
so a secret that reached a log never goes into a PR, a Jira comment or chat.  The log files are the ones the job's line in deploy/crontab
redirects to: all of them, each under a "== logs/x.log ==" header when there is more than one (SCRUM-278: yf-pillars' second command
writes logs/yf-completeness.log, and its daily failure was invisible), or the one named with --log.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

PROD_ROOT = Path("/home/tradestone/JARVIS")


def job_logs(name: str, root: Path) -> list[str]:
    from data_layer import jobrun
    jobs = jobrun.load_crontab(root) or jobrun.load_crontab()
    job = next((j for j in jobs if j.name == name), None)
    if job is None:
        raise LookupError(f"no job {name!r} in deploy/crontab")
    logs = list(job.logs) or ([job.log] if job.log else [])
    if not logs:
        raise LookupError(f"{name}'s cron line writes no log under logs/")
    return logs


def job_log(name: str, root: Path) -> str:
    return job_logs(name, root)[0]


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ops logs", description="redacted tail of a cron job's logs")
    ap.add_argument("job")
    ap.add_argument("--lines", type=int, default=200)
    ap.add_argument("--log", default=None, help="only this one of the job's logs (logs/x.log)")
    ap.add_argument("--root", default=os.environ.get("JARVIS_PROD_ROOT") or str(PROD_ROOT))
    a = ap.parse_args(argv)
    from data_layer import jobrun
    root = Path(a.root)
    try:
        logs = job_logs(a.job, root)
        if a.log:
            if a.log not in logs:
                raise LookupError(f"{a.job} writes {', '.join(logs)}, not {a.log}")
            logs = [a.log]
    except LookupError as e:
        print(f"ops logs: {e}", file=sys.stderr)
        return 1
    rc = 0
    for log in logs:
        if len(logs) > 1:
            print(f"== {log} ==")
        try:
            print(jobrun.tail(log, a.lines, root=root))
        except (ValueError, OSError) as e:
            print(f"ops logs: {log}: {e}", file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
