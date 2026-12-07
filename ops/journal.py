"""python -m ops journal: Vision's incident journal (SCRUM-267).  One JSON line per incident Vision handled, read at the start of each triage.

  python -m ops journal add --symptom "..." --cause "..." [--fix "..."] [--check "..."] [--ticket SCRUM-n] [--pr URL] [--tags a,b]
  python -m ops journal list [--last 20] [--grep word]

Kept in ~/.vision/incidents.jsonl (VISION_HOME overrides ~/.vision): Vision's own home, outside its clone and outside prod.  Text is passed
through data_layer.jobrun.redact first, so a token that was in a log line never lands in the journal.  A lesson worth keeping for good is
proposed as a line under AGENTS.md "Project rules learned the hard way", by PR.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

FIELDS = ("symptom", "cause", "fix", "check", "ticket", "pr", "tags")


def journal_path() -> Path:
    return Path(os.environ.get("VISION_HOME") or Path.home() / ".vision") / "incidents.jsonl"


def _clean(text: str) -> str:
    from data_layer.jobrun import redact
    return redact(text).strip()


def add(path: Path, now: Optional[datetime] = None, **fields) -> dict:
    rec = {"at": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    for k in FIELDS:
        v = fields.get(k)
        if v:
            rec[k] = [t.strip() for t in v.split(",") if t.strip()] if k == "tags" else _clean(str(v))
    if not rec.get("symptom") or not rec.get("cause"):
        raise ValueError("an entry needs at least --symptom and --cause")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


def entries(path: Path) -> list[dict]:
    out = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def render(rec: dict) -> str:
    head = f"{rec.get('at', '?')}  {rec.get('symptom', '')}"
    rest = [f"    {k}: {', '.join(rec[k]) if isinstance(rec[k], list) else rec[k]}" for k in FIELDS[1:] if rec.get(k)]
    return "\n".join([head, *rest])


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ops journal", description="Vision's incident journal")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a_ = sub.add_parser("add")
    for k in FIELDS:
        a_.add_argument(f"--{k}", default=None)
    l_ = sub.add_parser("list")
    l_.add_argument("--last", type=int, default=20)
    l_.add_argument("--grep", default=None)
    a = ap.parse_args(argv)
    path = journal_path()
    if a.cmd == "add":
        try:
            rec = add(path, **{k: getattr(a, k) for k in FIELDS})
        except ValueError as e:
            print(f"ops journal: {e}", file=sys.stderr)
            return 2
        print(f"added to {path}:\n{render(rec)}")
        return 0
    recs = entries(path)
    if a.grep:
        g = a.grep.lower()
        recs = [r for r in recs if g in json.dumps(r).lower()]
    if not recs:
        print(f"no entries in {path}" + (f" matching {a.grep!r}" if a.grep else ""))
        return 0
    print("\n".join(render(r) for r in recs[-a.last:]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
