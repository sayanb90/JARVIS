"""Phone alerts (ntfy) and the dead-man ping (Healthchecks) for Vision (SCRUM-268).

    python -m ops notify test                 send a test alert and a ping, and say which worked
    python -m ops notify send [--title T] [--priority P] [--tags a,b] MESSAGE
    python -m ops notify ping [start|fail|<exit code>]
    python -m ops notify hook                 Claude Code's Notification hook: the hook JSON on stdin becomes an alert

Config: ~/.vision/notify.json (VISION_HOME moves ~/.vision), written by the owner at bootstrap, mode 0600:
    {"ntfy": "https://ntfy.sh/<long random topic>", "ntfy_token": "<optional access token>",
     "healthchecks": "https://hc-ping.com/<uuid>", "budget": {"runs_per_day": 4, "minutes_per_day": 60}}
The topic and the ping URL are secrets of a kind (anyone holding them can post or silence the alarm): they are never printed, only their
host. Every text is redacted (data_layer.jobrun.redact) and cut to MAX_BODY before it leaves the box.

Sending never raises: an alert that cannot be sent is reported (False, and a line on stderr) and the caller carries on. These run from
cron (ops routine) and from the hook, outside Claude Code's sandbox; a Bash call inside the sandbox cannot reach the ntfy host.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

MAX_BODY = 3500                 # ntfy turns a longer message into an attachment; keep alerts readable on a phone
MAX_PING_BODY = 10_000          # Healthchecks keeps up to 100 kB of a ping's body; the routine's report is far smaller
TIMEOUT_S = 10
PRIORITIES = ("min", "low", "default", "high", "urgent")


def vision_home() -> Path:
    return Path(os.environ.get("VISION_HOME") or Path.home() / ".vision")


def load_config(path: Optional[Path] = None) -> dict:
    """The notify config, or {} when there is none or it cannot be read (alerts are then off, and `test` says so)."""
    p = path or vision_home() / "notify.json"
    try:
        cfg = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _host(url: str) -> str:
    return urlsplit(url).hostname or "?"


def _redact(text: str) -> str:
    from data_layer.jobrun import redact
    return redact(text)


def _post(url: str, data: bytes, headers: dict, opener: Callable) -> bool:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with opener(req, timeout=TIMEOUT_S) as r:
            ok = 200 <= getattr(r, "status", 200) < 300
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"notify: {_host(url)}: {type(e).__name__}: {e}", file=sys.stderr)
        return False
    if not ok:
        print(f"notify: {_host(url)} answered {getattr(r, 'status', '?')}", file=sys.stderr)
    return ok


def send(message: str, title: str = "Vision", priority: str = "default", tags: tuple = (), cfg: Optional[dict] = None,
         opener: Callable = urllib.request.urlopen) -> bool:
    """Post an alert to the ntfy topic. False when alerts are not configured or the post failed."""
    cfg = load_config() if cfg is None else cfg
    url = cfg.get("ntfy")
    if not url:
        print("notify: no ntfy URL in notify.json; alert not sent", file=sys.stderr)
        return False
    body = _redact(message)
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY - 20] + "\n[... cut]"
    headers = {"Title": _redact(title)[:200].encode("ascii", "replace").decode(), "Priority": priority if priority in PRIORITIES else "default"}
    if tags:
        headers["Tags"] = ",".join(t for t in tags if t)
    if cfg.get("ntfy_token"):
        headers["Authorization"] = f"Bearer {cfg['ntfy_token']}"
    return _post(url, body.encode(), headers, opener)


def ping(kind: str = "", body: str = "", cfg: Optional[dict] = None, opener: Callable = urllib.request.urlopen) -> bool:
    """Ping the Healthchecks check: "" (success), "start", "fail" or an exit code. False when not configured or the ping failed."""
    cfg = load_config() if cfg is None else cfg
    url = cfg.get("healthchecks")
    if not url:
        return False
    kind = str(kind)
    if kind not in ("", "start", "fail") and not kind.isdigit():
        raise ValueError(f"ping kind {kind!r}: use start, fail or an exit code")
    target = url.rstrip("/") + (f"/{kind}" if kind else "")
    return _post(target, _redact(body)[-MAX_PING_BODY:].encode(), {}, opener)


HOOK_PRIORITY = {"permission_prompt": "high", "idle_prompt": "default"}


def from_hook(payload: dict) -> tuple[str, str, str]:
    """(title, message, priority) of an alert for Claude Code's Notification hook input."""
    kind = str(payload.get("notification_type") or "")
    message = str(payload.get("message") or "Vision needs you")
    title = str(payload.get("title") or ("Vision: your go is needed" if kind == "permission_prompt" else "Vision is waiting"))
    return title, message, HOOK_PRIORITY.get(kind, "default")


def main(argv: Optional[list[str]] = None, stdin=None, opener: Callable = urllib.request.urlopen) -> int:
    ap = argparse.ArgumentParser(prog="python -m ops notify", description="phone alerts (ntfy) and the dead-man ping (Healthchecks)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("test")
    s = sub.add_parser("send")
    s.add_argument("message")
    s.add_argument("--title", default="Vision")
    s.add_argument("--priority", choices=PRIORITIES, default="default")
    s.add_argument("--tags", default="")
    p = sub.add_parser("ping")
    p.add_argument("kind", nargs="?", default="")
    sub.add_parser("hook")
    a = ap.parse_args(argv)
    cfg = load_config()
    if a.cmd == "send":
        return 0 if send(a.message, a.title, a.priority, tuple(t.strip() for t in a.tags.split(",")), cfg, opener) else 1
    if a.cmd == "ping":
        try:
            return 0 if ping(a.kind, "", cfg, opener) else 1
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
    if a.cmd == "hook":
        try:
            payload = json.loads((stdin or sys.stdin).read() or "{}")
        except ValueError:
            payload = {}
        title, message, prio = from_hook(payload if isinstance(payload, dict) else {})
        send(message, title, prio, ("robot",), cfg, opener)
        return 0                                    # a failed alert never blocks Claude Code
    rc = 0
    for name, key, fn in (("alert", "ntfy", lambda: send("test alert from ops notify", "Vision: test", "low", ("test_tube",), cfg, opener)),
                          ("ping", "healthchecks", lambda: ping("", "ops notify test", cfg, opener))):
        if not cfg.get(key):
            print(f"{name}: not configured ({key} missing from {vision_home() / 'notify.json'})")
            rc = 1
            continue
        ok = fn()
        print(f"{name}: {'sent' if ok else 'FAILED'} to {_host(cfg[key])}")
        rc |= 0 if ok else 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
