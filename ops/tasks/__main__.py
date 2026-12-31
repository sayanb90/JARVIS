"""python -m ops.tasks <name> plan | apply | check: one step of a task script (the contract is in ops/tasks/__init__.py)."""
from __future__ import annotations

import importlib
import json
import re
import sys


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or not re.fullmatch(r"[a-z][a-z0-9_]{2,40}", argv[0]) or argv[1] not in ("plan", "apply", "check"):
        print(__doc__, file=sys.stderr)
        return 2
    result = getattr(importlib.import_module(f"ops.tasks.{argv[0]}"), argv[1])()
    print(json.dumps(result) if argv[1] == "plan" else result or "")         # the runner reads the last line of plan
    return 0


if __name__ == "__main__":
    sys.exit(main())
