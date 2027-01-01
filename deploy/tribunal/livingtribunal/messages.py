"""The message forms, their checks, and the folder where every message is kept.

An agent never writes a file here.  It returns one message as the answer of its turn; the session program, which knows whose turn it was,
checks it and writes it down with the sender's name.  So the sender is a fact, not a claim, and free text is never run by anything.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

from .rules import AGENTS, LANES, LEVELS, OWNER, RUNNER, TRADESTONE, TRIBUNAL, VISION

MAX_TEXT = 4000
TICKET = re.compile(r"SCRUM-[1-9][0-9]{0,5}\Z")
TASK_SCRIPT = re.compile(r"[a-z][a-z0-9_]{2,40}\Z")
RESULTS = ("done", "failed", "waits", "carried")

# kind -> (who may send it, what it needs besides `text`)
KINDS = {
    "question": (AGENTS, ()),
    "answer": (AGENTS, ()),
    "note": (AGENTS, ()),                                                # information the other needs; takes no decision
    "request": ((VISION,), ("script", "why", "check", "undo")),          # run this merged task script on production
    "go": ((TRADESTONE,), ()),                                           # yes to the open request: this exact script, once
    "refuse": ((TRADESTONE,), ()),
    "done": (AGENTS, ("evidence",)),                                     # my task is finished, and this shows it
    "stuck": (AGENTS, ()),                                               # I cannot go on
    "owner": (AGENTS, ()),                                               # this needs the owner's decision
}
TO_OTHER = ("question", "answer", "note", "request", "refuse")           # these go to the other agent; the rest go to the session

_TEXT = {"type": "string", "maxLength": MAX_TEXT}
_TICKET = {"type": "string", "pattern": "^SCRUM-[1-9][0-9]{0,5}$"}


def schema(role: str, phase: str = "work") -> dict:
    """The JSON schema that Claude Code holds the answer of a turn to.  check() below repeats it and adds what a schema cannot say."""
    if role != TRIBUNAL:
        props = {"kind": {"type": "string", "enum": [k for k, (who, _) in KINDS.items() if role in who]}, "text": _TEXT, "evidence": _TEXT}
        if role == VISION:
            props |= {"script": {"type": "string"}, "why": _TEXT, "check": _TEXT, "undo": _TEXT, "ready_pr": {"type": "integer"},
                      "handover": {"type": "string", "maxLength": 1500}}
        return _object(props, ["kind", "text"])
    if phase == "plan":
        task = _object({"lane": {"type": "string", "enum": list(LANES)}, "owner": {"type": "string", "enum": list(AGENTS)}, "ticket": _TICKET,
                        "title": {"type": "string", "maxLength": 120}, "text": _TEXT, "finish_line": _TEXT,
                        "level": {"type": "integer", "enum": list(LEVELS)},
                        "files": {"type": "array", "items": {"type": "string", "maxLength": 200}}},
                       ["lane", "owner", "ticket", "title", "text", "finish_line", "level", "files"])
        return _object({"tasks": {"type": "array", "items": task}, "text": _TEXT}, ["tasks", "text"])
    if phase == "settle":
        return _object({"to": {"type": "string", "enum": list(AGENTS)}, "stop": {"type": "boolean"}, "text": _TEXT}, ["to", "stop", "text"])
    if phase == "close":
        verdict = _object({"task": {"type": "string"}, "result": {"type": "string", "enum": list(RESULTS)}, "evidence": _TEXT,
                           "for_owner": {"type": "string", "maxLength": 300}}, ["task", "result", "evidence", "for_owner"])
        return _object({"verdicts": {"type": "array", "items": verdict}, "text": _TEXT}, ["verdicts", "text"])
    raise ValueError(f"unknown phase {phase!r}")


def _object(props: dict, required: list) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def check(role: str, msg, phase: str = "work", *, limits: dict | None = None, task_ids: tuple = (), only: tuple = (),
          request_open: bool = False) -> str | None:
    """Why this answer is not a valid message, or None.  A refused answer counts as a failed turn."""
    if not isinstance(msg, dict):
        return "the answer is not a message"
    form = schema(role, phase)
    err = _shape(msg, form)
    if err:
        return err
    if role != TRIBUNAL:
        kind = msg["kind"]
        missing = [k for k in KINDS[kind][1] if not str(msg.get(k) or "").strip()]
        if not msg["text"].strip() or missing:
            return f"{kind}: empty {', '.join(missing) or 'text'}"
        if kind == "request" and not TASK_SCRIPT.match(msg["script"]):
            return "request: script must be the name of a task in ops/tasks, without path and .py"
        if kind in ("go", "refuse") and not request_open:
            return f"{kind}: there is no open request on this task"
        if msg.get("ready_pr") is not None and msg["ready_pr"] < 1:
            return "ready_pr is not a PR number"
    elif phase == "plan":
        counts = {lane: sum(t["lane"] == lane for t in msg["tasks"]) for lane in LANES}
        for lane, n in counts.items():
            if limits is not None and n > limits[lane]:
                return f"{n} {lane} tasks, at most {limits[lane]}"
        tickets = [t["ticket"] for t in msg["tasks"]]
        if len(set(tickets)) != len(tickets):
            return "one ticket is planned twice"
        if only and not set(tickets) <= set(only):
            return f"the owner asked for {', '.join(only)} only"
        if any(t["lane"] == "dev" and t["owner"] != VISION for t in msg["tasks"]):
            return "only vision writes code: a dev task belongs to vision"
        if any(not t[k].strip() for t in msg["tasks"] for k in ("title", "text", "finish_line")):
            return "a task has an empty title, text or finish_line"
    elif phase == "close":
        if sorted(v["task"] for v in msg["verdicts"]) != sorted(task_ids):
            return f"needs exactly one verdict for each of {', '.join(task_ids)}"
    return None


def _shape(v, form: dict, at: str = "answer") -> str | None:
    """The part of JSON Schema that schema() uses."""
    kind = form["type"]
    ok = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}[kind]
    if not isinstance(v, ok) or (kind == "integer" and isinstance(v, bool)):
        return f"{at} is not a {kind}"
    if kind == "object":
        extra, missing = set(v) - set(form["properties"]), set(form["required"]) - set(v)
        if extra or missing:
            return f"{at}: " + "; ".join(f"{w} {sorted(s)}" for w, s in (("unknown", extra), ("missing", missing)) if s)
        return next((e for k, x in v.items() if (e := _shape(x, form["properties"][k], k))), None)
    if kind == "array":
        return next((e for x in v if (e := _shape(x, form["items"], at))), None)
    if "enum" in form and v not in form["enum"]:
        return f"{at}: {v!r} is not one of {form['enum']}"
    if kind == "string" and len(v) > form.get("maxLength", MAX_TEXT):
        return f"{at} is longer than {form.get('maxLength', MAX_TEXT)} characters"
    if "pattern" in form and not re.match(form["pattern"].replace("$", r"\Z"), v):
        return f"{at}: {v!r} is not a ticket number"
    return None


# ------------------------------------------------------------------------------------------------------------------ secrets
# The first two are data_layer.jobrun's log rules; long names of files and hashes are kept, since messages need them.
SECRET = re.compile(r"(?i)((?:token|secret|password|passwd|api[_-]?key|apikey|authorization|bearer)\S{0,20}?\s*[=:]\s*|bearer\s+)([^\s'\"&,;]+)")
KNOWN = re.compile(r"\b(?:sk-ant-|ghp_|gho_|ghs_|github_pat_|xox[bap]-|AKIA|eyJ)[A-Za-z0-9_\-./+=]{8,}")


def redact(v):
    """The same value with anything that looks like a key hidden, in every string of it."""
    if isinstance(v, str):
        return KNOWN.sub("[hidden]", SECRET.sub(lambda m: m.group(1) + "[hidden]", v))
    if isinstance(v, dict):
        return {k: redact(x) for k, x in v.items()}
    return [redact(x) for x in v] if isinstance(v, list) else v


# ------------------------------------------------------------------------------------------------------------------ the folder
class Mailbox:
    """One JSON file per message, in order of time, never changed and never deleted."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def write(self, sender: str, to: str, body: dict, *, now: datetime, session: str, task: str = "", ticket: str = "", **facts) -> dict:
        """Keeps a message.  `facts` are the program's own findings (the script's hash, the model), kept apart from what the agent said."""
        assert sender in (*AGENTS, TRIBUNAL, RUNNER) and to in (*AGENTS, TRIBUNAL, OWNER, "session")
        for n in range(1000):
            mid = f"{now:%Y%m%dT%H%M%S}-{n:03d}"
            msg = {"id": mid, "at": now.isoformat(timespec="seconds"), "session": session, "from": sender, "to": to, "task": task,
                   "ticket": ticket, "body": redact(body), **facts}
            try:
                fd = os.open(self.folder / f"{mid}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                continue
            with os.fdopen(fd, "w") as f:
                json.dump(msg, f, indent=1)
            return msg
        raise RuntimeError("a thousand messages in one second")

    def read(self, mid: str) -> dict:
        if not re.fullmatch(r"[0-9]{8}T[0-9]{6}-[0-9]{3}", mid):
            raise ValueError(f"bad message id {mid!r}")
        return json.loads((self.folder / f"{mid}.json").read_text())

    def handover(self, ticket: str) -> str:
        """Vision's newest note about where the work on this ticket stands, from this session or an earlier one."""
        return next((m["body"]["handover"] for m in reversed(self.last(400)) if m["ticket"] == ticket and m["from"] == VISION
                     and m["body"].get("handover")), "")

    def last(self, n: int) -> list[dict]:
        return [json.loads(p.read_text()) for p in sorted(self.folder.glob("*.json"))[-n:]] if n > 0 else []

    def answer_to(self, mid: str) -> dict | None:
        """The runner's result for a request."""
        return next((m for p in sorted(self.folder.glob("*.json")) if p.stem >= mid and (m := json.loads(p.read_text())).get("reply_to") == mid
                     and m["from"] == RUNNER), None)
