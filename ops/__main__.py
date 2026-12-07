"""python -m ops <command>: Vision's helpers.

  doctor    read-only health check of the box (ops/doctor.py)
  repro     re-run a job's code against prod data, writing to scratch only (ops/repro.py)
"""
from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "doctor":
        from ops import doctor
        return doctor.main(rest)
    if cmd == "repro":
        from ops import repro
        return repro.main(rest)
    print(f"unknown command {cmd!r}\n\n{__doc__.strip()}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
