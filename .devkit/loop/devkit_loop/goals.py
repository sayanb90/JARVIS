"""Goal epics (SCRUM-302, SCRUM-303): the done check in the epic, the plan comment, and the checks on a plan.

The format is dev-kit's shared/goal-epics.md: change it there first.  Pure functions only; planner.py and dispatcher.py do the I/O.

    done_check(description)          {"condition", "command", "runs_on"} from the epic's "## Done check" section, or None
    statement(description)           the "## Goal" section
    blocks(text)                     every JSON object in fenced ```json blocks or Jira {code} blocks of a comment
    validate(plan, max_tickets=...)  a list of problems; empty means the plan can be used
    diff(old, new)                   what a re-plan changes: added, cancelled, goal_changed
    order(plan)                      ticket ids, blockers first
    overlaps(a, b)                   do two lists of paths or globs share anything
"""
from __future__ import annotations

import json
import re
from typing import Iterable, Optional

PLAN = "devkit-loop:plan"
STATE = "devkit-loop:state"
CHECK = "devkit-loop:check"
VERSION = 1
ZONES = ("green", "red")
OWNERS = ("author", "vision")
TICKET_STATUS = ("planned", "cancelled")
PLAN_STATUS = ("proposed", "applied")
RUNS_ON = ("ci", "vps")
ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.S)
_CODE = re.compile(r"\{code(?::[^}]*)?\}(.*?)\{code\}", re.S)
_SECTION = re.compile(r"^\s*(?:#{1,6}|h[1-6]\.)\s*(.+?)\s*$")
_FIELD = re.compile(r"^\s*[-*]?\s*\**(condition|command|runs on)\**\s*:\s*(.*?)\s*$", re.I)
_WILD = set("*?[")


# ------------------------------------------------------------------------------------------------ the epic's description

def _sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    current = None
    for line in (text or "").splitlines():
        m = _SECTION.match(line)
        if m:
            current = m.group(1).strip().strip("*").strip().lower()
            out.setdefault(current, [])
        elif current is not None:
            out[current].append(line)
    return out


def _unquote(v: str) -> str:
    v = v.strip()
    for a, b in (("`", "`"), ("{{", "}}"), ('"', '"')):
        if v.startswith(a) and v.endswith(b) and len(v) >= len(a) + len(b):
            return v[len(a):len(v) - len(b)].strip()
    return v


def done_check(description: str) -> Optional[dict]:
    """The "## Done check" section (Markdown or Jira wiki "h2."), or None when it is missing or has no command."""
    lines = _sections(description).get("done check")
    if lines is None:
        return None
    found: dict[str, str] = {}
    for line in lines:
        m = _FIELD.match(line)
        if m:
            found[m.group(1).lower()] = _unquote(m.group(2))
    runs_on = (found.get("runs on") or "ci").split()[0].lower() if found.get("runs on") else "ci"
    if not found.get("command") or runs_on not in RUNS_ON:
        return None
    return {"condition": found.get("condition", ""), "command": found["command"], "runs_on": runs_on}


def statement(description: str) -> str:
    return "\n".join(_sections(description).get("goal", [])).strip()


# ------------------------------------------------------------------------------------------------ comments

def blocks(text: str) -> list[dict]:
    out = []
    for rx in (_FENCE, _CODE):
        for m in rx.finditer(text or ""):
            try:
                obj = json.loads(m.group(1))
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def of_kind(text: str, kind: str) -> Optional[dict]:
    """The last JSON block of `kind` in a comment, or None."""
    found = [b for b in blocks(text) if b.get("kind") == kind]
    return found[-1] if found else None


def render(obj: dict) -> str:
    """A JSON block as Jira wiki text (the loop writes comments through Jira's API v2)."""
    return "{code:json}\n" + json.dumps(obj, indent=1, sort_keys=True) + "\n{code}"


# ------------------------------------------------------------------------------------------------ the plan

def _str_list(v, allow_empty: bool = True) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v) and (allow_empty or bool(v))


def order(plan: dict) -> list[str]:
    """Ticket ids with every blocker before what it blocks (stable: plan order otherwise).  Raises ValueError on a cycle."""
    tickets = {t["id"]: t for t in plan.get("tickets", [])}
    seen: dict[str, int] = {}
    out: list[str] = []

    def visit(i: str, path: tuple) -> None:
        if seen.get(i) == 2:
            return
        if seen.get(i) == 1:
            raise ValueError(f"the tickets block each other in a cycle: {' -> '.join(path + (i,))}")
        seen[i] = 1
        for b in tickets[i].get("blocked_by", []):
            if b in tickets:
                visit(b, path + (i,))
        seen[i] = 2
        out.append(i)

    for i in tickets:
        visit(i, ())
    return out


def validate(plan: dict, *, goal: str = "", max_tickets: int = 0) -> list[str]:
    """Every problem with a plan, in plain words.  max_tickets counts every ticket the goal ever had (cancelled ones too)."""
    if not isinstance(plan, dict):
        return ["the plan is not a JSON object"]
    errs: list[str] = []
    if plan.get("kind") != PLAN:
        errs.append(f'kind must be "{PLAN}"')
    if plan.get("version") != VERSION:
        errs.append(f"version must be {VERSION}")
    if goal and plan.get("goal") != goal:
        errs.append(f"goal must be {goal}, not {plan.get('goal')!r}")
    if plan.get("status") not in PLAN_STATUS:
        errs.append(f"status must be one of {', '.join(PLAN_STATUS)}")
    if not isinstance(plan.get("revision"), int) or isinstance(plan.get("revision"), bool) or plan["revision"] < 1:
        errs.append("revision must be a whole number from 1")
    if not (isinstance(plan.get("statement"), str) and plan["statement"].strip()):
        errs.append("statement is empty")
    dc = plan.get("done_check")
    if not (isinstance(dc, dict) and isinstance(dc.get("command"), str) and dc["command"].strip() and dc.get("runs_on") in RUNS_ON):
        errs.append(f"done_check needs a command and runs_on ({' or '.join(RUNS_ON)}): a goal without a done check is never planned")
    tickets = plan.get("tickets")
    if not isinstance(tickets, list) or not tickets:
        return errs + ["tickets must be a non-empty list"]
    ids: list[str] = []
    for n, t in enumerate(tickets, 1):
        if not isinstance(t, dict):
            errs.append(f"ticket {n} is not an object")
            continue
        tid = t.get("id")
        name = f"ticket {tid!r}" if isinstance(tid, str) else f"ticket {n}"
        if not (isinstance(tid, str) and ID.match(tid)):
            errs.append(f"{name}: id must be 1-32 letters, digits, - or _")
        elif tid in ids:
            errs.append(f"{name}: duplicate id")
        else:
            ids.append(tid)
        if not (isinstance(t.get("summary"), str) and t["summary"].strip()):
            errs.append(f"{name}: summary is empty")
        if not _str_list(t.get("acceptance"), allow_empty=False):
            errs.append(f"{name}: needs at least one acceptance criterion")
        if t.get("zone") not in ZONES:
            errs.append(f"{name}: zone must be green or red")
        if t.get("owner") not in OWNERS:
            errs.append(f"{name}: owner must be author or vision")
        if t.get("status", "planned") not in TICKET_STATUS:
            errs.append(f"{name}: status must be planned or cancelled")
        if not _str_list(t.get("files", [])):
            errs.append(f"{name}: files must be a list of paths or globs")
        if not _str_list(t.get("blocked_by", [])):
            errs.append(f"{name}: blocked_by must be a list of ticket ids")
        key = t.get("key")
        if key is not None and not (isinstance(key, str) and re.match(r"^[A-Z][A-Z0-9]+-\d+$", key)):
            errs.append(f"{name}: key must be a Jira key or null")
    known = set(ids)
    for t in tickets:
        if isinstance(t, dict):
            for b in t.get("blocked_by", []) if isinstance(t.get("blocked_by"), list) else []:
                if b not in known:
                    errs.append(f"ticket {t.get('id')!r}: blocked_by names unknown ticket {b!r}")
                elif b == t.get("id"):
                    errs.append(f"ticket {t.get('id')!r}: blocks itself")
    if errs:
        return errs
    try:
        order(plan)
    except ValueError as e:
        errs.append(str(e))
    if max_tickets and len(tickets) > max_tickets:
        errs.append(f"{len(tickets)} tickets is more than plan.max_tickets ({max_tickets})")
    return errs


def planned(plan: dict) -> list[dict]:
    return [t for t in plan.get("tickets", []) if t.get("status", "planned") == "planned"]


def diff(old: dict, new: dict) -> dict:
    """What a re-plan changes.  `dropped`: ids of the old plan missing from the new one (not allowed: cancel them instead)."""
    o = {t["id"]: t for t in old.get("tickets", [])}
    n = {t["id"]: t for t in new.get("tickets", [])}
    return {
        "added": [i for i, t in n.items() if i not in o and t.get("status", "planned") == "planned"],
        "cancelled": [i for i, t in n.items() if i in o and o[i].get("status", "planned") == "planned"
                      and t.get("status") == "cancelled"],
        "dropped": [i for i in o if i not in n],
        "goal_changed": (old.get("statement", "").strip() != new.get("statement", "").strip()
                         or (old.get("done_check") or {}).get("command") != (new.get("done_check") or {}).get("command")
                         or (old.get("done_check") or {}).get("runs_on") != (new.get("done_check") or {}).get("runs_on")),
    }


# ------------------------------------------------------------------------------------------------ files

def _prefix(pattern: str) -> str:
    """The literal part of a path pattern up to its first wildcard ("signals/**" -> "signals/")."""
    for i, ch in enumerate(pattern):
        if ch in _WILD:
            return pattern[:i]
    return pattern


def overlaps(a: Iterable[str], b: Iterable[str]) -> bool:
    """True when some path in `a` and some path in `b` could be the same file.  Conservative: compares literal prefixes, so
    "signals/**" overlaps "signals/coverage.py" and "signals/" but not "webapp/app.py".  A pattern that starts with a wildcard
    (literal prefix "") overlaps everything."""
    def exact(p: str) -> bool:                  # a file, not a glob or a folder ("signals/")
        return _prefix(p) == p and not p.endswith("/")

    for x in a:
        for y in b:
            if exact(x) and exact(y):
                if x == y:
                    return True
                continue
            px, py = _prefix(x), _prefix(y)
            if (exact(x) and x.startswith(py)) or (exact(y) and y.startswith(px)) or \
               (not exact(x) and not exact(y) and (px.startswith(py) or py.startswith(px))):
                return True
    return False
