"""
The strategy registry (SCRUM-241): one list of the strategies research produced, each `live` (the paper trader runs it every session) or
`archived` (kept for the record, not run).  Only the owner sets a status; the research agent may propose a strategy but its settings deny every
`python -m trading strategies` command.

  python -m trading strategies add --config C --note N [--trials ID,ID]   a new entry, status archived (refused: invalid settings, option
                                                                          selling, settings already registered, a cited trial not in the log)
  python -m trading strategies set <id> live|archived --note N           changes the status; the change is appended to the entry's history
  python -m trading strategies list [--status live|archived]
  python -m trading strategies show <id>

The file is <research dir>/strategies/registry.json ($JARVIS_RESEARCH_DIR, default logs/research).  Each entry keeps the exact settings and their
hash (backtester/spec.config_hash); every read hashes the settings again, and an entry whose stored settings no longer match its hash is reported
and never treated as live.  The history of status changes is append-only: a change adds a line, nothing rewrites an earlier one.

Live means paper: nothing here reads or sets JARVIS_LIVE_ORDERS.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

STATUSES = ("live", "archived")


class Refused(ValueError):
    pass


def path() -> Path:
    from research.tools import research_dir
    return research_dir() / "strategies" / "registry.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read() -> list:
    p = path()
    return json.loads(p.read_text()).get("strategies", []) if p.exists() else []


def _write(entries: list) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps({"strategies": entries}, indent=1, default=str))
    tmp.replace(p)                                       # atomic: a reader sees the old file or the new one, never half of one


def check(e: dict) -> Optional[str]:
    """None when the entry's stored settings still hash to its config_hash and are still a valid strategy, else what is wrong."""
    from backtester import spec
    from research.tools import sells_options
    try:
        if spec.config_hash(e["config"]) != e["config_hash"]:
            return f"settings edited after registration: hash {spec.config_hash(e['config'])} != {e['config_hash']}"
        if sells_options(e["config"]):
            return "the settings sell options"
        spec.from_dict(e["config"])
    except (KeyError, TypeError, ValueError) as exc:
        return f"invalid entry: {exc}"
    return None


def entries() -> list:
    """Every entry, each with `problem` (None when its hash and settings check out)."""
    return [{**e, "problem": check(e)} for e in _read()]


def live(underlying: Optional[str] = None) -> tuple:
    """(live entries that check out, [(id, problem)] for live entries that do not).  Only the first list may ever be run."""
    ok, bad = [], []
    for e in entries():
        if e.get("status") != "live" or (underlying and e.get("underlying") != underlying):
            continue
        (bad.append((e["id"], e["problem"])) if e["problem"] else ok.append(e))
    return ok, bad


def get(sid: str) -> dict:
    for e in entries():
        if e["id"] == sid:
            return e
    raise Refused(f"no strategy {sid!r} in the registry ({path()})")


def _trial_ids(trials: list) -> None:
    from research import tools
    known = {t.get("trial_id") for t in tools.read_trials(tools.trials_path())}
    missing = [t for t in trials if t not in known]
    if missing:
        raise Refused(f"trial(s) not in the trial log: {', '.join(missing)}")


def add(config: dict, note: str, trials: Optional[list] = None) -> dict:
    """A new entry with status archived.  Refused for invalid settings, option selling, settings already registered, or a cited trial that is
    not in the trial log."""
    from backtester import spec
    from research.tools import sells_options
    if not note or not note.strip():
        raise Refused("--note is required: why this strategy is in the registry")
    if sells_options(config):
        raise Refused("option selling is not allowed")
    try:
        st = spec.from_dict(config)
    except (KeyError, TypeError, ValueError) as exc:
        raise Refused(f"invalid strategy settings: {exc}") from None
    h = spec.config_hash(config)
    rows = _read()
    for e in rows:
        if e.get("config_hash") == h:
            raise Refused(f"these settings are already registered as {e['id']} ({e['status']})")
    trials = [t for t in (trials or []) if t]
    _trial_ids(trials)
    base = "".join(c if c.isalnum() or c in "-_" else "-" for c in st.name)[:40]
    sid = f"{base}-{h[:6]}"
    at = _now()
    e = {"id": sid, "name": st.name, "underlying": st.underlying, "config": config, "config_hash": h, "status": "archived", "added": at,
         "trials": trials, "history": [{"at": at, "from": None, "to": "archived", "note": note.strip()}]}
    _write(rows + [e])
    return {**e, "problem": None}


def set_status(sid: str, status: str, note: str) -> dict:
    if status not in STATUSES:
        raise Refused(f"status {status!r}: one of {', '.join(STATUSES)}")
    if not note or not note.strip():
        raise Refused("--note is required: why the status changes")
    rows = _read()
    for e in rows:
        if e["id"] != sid:
            continue
        if e["status"] == status:
            raise Refused(f"{sid} is already {status}")
        problem = check(e)
        if status == "live" and problem:
            raise Refused(f"{sid} cannot go live: {problem}")
        e["history"] = [*e["history"], {"at": _now(), "from": e["status"], "to": status, "note": note.strip()}]
        e["status"] = status
        _write(rows)
        return {**e, "problem": problem}
    raise Refused(f"no strategy {sid!r} in the registry ({path()})")


def summary(e: dict) -> dict:
    return {k: e.get(k) for k in ("id", "name", "underlying", "status", "config_hash", "added", "trials")} | {
        "since": e["history"][-1]["at"] if e.get("history") else None, "problem": e.get("problem")}


# ---------------------------------------------------------------------------------------------- the command
def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m trading strategies", description="the strategy registry: live or archived, set by the owner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a_ = sub.add_parser("add", help="register settings (status archived)")
    a_.add_argument("--config", required=True, help="a TOML or JSON file, or the JSON object itself")
    a_.add_argument("--note", required=True)
    a_.add_argument("--trials", default="", help="trial ids it came from (walk-forward, forward test), comma separated")
    s_ = sub.add_parser("set", help="change a status")
    s_.add_argument("id")
    s_.add_argument("status", choices=STATUSES)
    s_.add_argument("--note", required=True)
    l_ = sub.add_parser("list")
    l_.add_argument("--status", choices=STATUSES)
    w_ = sub.add_parser("show")
    w_.add_argument("id")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "add":
            from research.tools import _load_config
            out = add(_load_config(a.config), a.note, a.trials.split(","))
        elif a.cmd == "set":
            out = set_status(a.id, a.status, a.note)
        elif a.cmd == "list":
            rows = [summary(e) for e in entries() if not a.status or e["status"] == a.status]
            out = {"registry": str(path()), "strategies": rows, "problems": [r["id"] for r in rows if r["problem"]]}
        else:
            out = get(a.id)
    except Refused as exc:
        print(json.dumps({"refused": str(exc)}))
        return 2
    print(json.dumps(out, indent=1, default=str))
    if a.cmd == "list" and out["problems"]:
        print(f"WARNING: {len(out['problems'])} entr(ies) fail the hash or settings check and are never run: {', '.join(out['problems'])}",
              file=sys.stderr)
    return 0
