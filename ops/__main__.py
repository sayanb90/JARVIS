"""python -m ops <command>: Vision's helpers.

  doctor    read-only health check of the box (ops/doctor.py)
  repro     re-run a job's code against prod data, writing to scratch only (ops/repro.py)
  logs      the redacted tail of a cron job's log (ops/logs.py)
  journal   Vision's incident journal: add, list (ops/journal.py)
  notify    phone alerts (ntfy) and the dead-man ping (Healthchecks) (ops/notify.py)
  routine   scheduled doctor, alerts and unattended triage, run by cron (ops/routine.py)
"""
from __future__ import annotations

import importlib
import sys

COMMANDS = ("doctor", "repro", "logs", "journal", "notify", "routine")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    if cmd in COMMANDS:
        return importlib.import_module(f"ops.{cmd}").main(rest)
    print(f"unknown command {cmd!r}\n\n{__doc__.strip()}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
