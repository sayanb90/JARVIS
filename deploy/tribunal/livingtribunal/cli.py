"""The `tribunal` command.  Only root can use it (the state folder and the sandbox are root's), so no agent can.

  tribunal status       is the timer on, what the last sessions did
  tribunal check        prove that the sandbox holds and that the accounts can work (changes nothing)
  tribunal token        store the Claude token of the read-only account (typed in, not shown)
  tribunal trial        one session now with one harmless task, to watch
  tribunal once         one full session now
  tribunal on | off     the timer; `off` also ends a running session after its current turn
  tribunal timer        for the schedule: starts a session when the timer is on and a slot has begun
  tribunal asked        for the schedule: starts the session that you asked for in a chat with TheLivingTribunal
  tribunal run ID       for the session: runs one approved request
"""
from __future__ import annotations

import fcntl
import getpass
import json
import os
import subprocess
import sys
from datetime import timedelta
from typing import Callable, Optional

from . import box, runner, selfcheck, turns
from .messages import TICKET, redact
from .rules import ASKED_A_DAY, ASKED_ROOM_MIN, FAILED_SESSIONS_OFF, in_market, load_config, next_slot, slot_now, week_start
from .session import TRIAL, Session, summary, tail_lines, week_cost, week_worth

COMMAND = "/usr/local/sbin/tribunal"
ORDER = "start-now.json"                        # in the login's home: {"tickets": ["SCRUM-1"], "text": "what the owner wants"}


def alerter(paths: turns.Paths, run: Callable = box.run) -> Callable:
    """Sends to the owner's phone through Vision's own notifier, as vision: this program never sees the address."""
    def alert(text: str, title: str = "Agents: session summary", priority: str = "default") -> bool:
        python = str(paths.vision_home / "JARVIS-dev/.venv/bin/python")
        r = run(turns.vision_spec(paths, (python, "-m", "ops", "notify", "send", "--title", title, "--priority", priority, "--", text), 2))
        if not r.ok:
            print(f"the phone message was not sent: {r.err.strip()[-200:]}")
        return r.ok
    return alert


def start_job(paths: turns.Paths) -> Callable:
    """Starts the runner on its own, so that a job outlives the session."""
    def start(mid: str) -> None:
        with open(paths.state / "jobs.log", "a") as log:
            subprocess.Popen([COMMAND, "run", mid], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    return start


def _state(paths: turns.Paths, **new) -> dict:
    p = paths.state / "state.json"
    d = json.loads(p.read_text()) if p.exists() else {}
    if new:
        d |= new
        p.write_text(json.dumps(d))
    return d


def session(paths: turns.Paths, preset: Optional[dict] = None, *, clock: Callable = runner.utcnow, alert: Optional[Callable] = None,
            make: Callable = Session, claim: Optional[Callable] = None, **tools) -> int:
    """One session under the lock, its summary, and the count of failures that switches the timer off.  `claim` takes the owner's order, if any;
    it is called under the lock, so an order is used once."""
    alert = alert or alerter(paths)
    if in_market(clock()):
        print("refused: market hours (09:05 to 15:40 IST on weekdays)")
        return 3
    with open(paths.state / "session.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("refused: a session is running")
            return 3
        if claim:
            tools["asked"] = claim()
            if not tools["asked"]:
                return 0
        try:
            cfg = load_config(paths.etc / "config.json")
            rec = make(paths, cfg, start_job=start_job(paths), alert=alert, clock=clock, **tools).run(preset)
            text, failed = summary(rec), rec["failed"]
        except Exception as e:                  # noqa: BLE001 -- a session that breaks must reach the owner
            text, failed = f"The session broke: {type(e).__name__}: {e}", True
        n = _state(paths).get("failed", 0) + 1 if failed else 0
        _state(paths, failed=n)
        if n >= FAILED_SESSIONS_OFF and (paths.state / "ON").exists():
            (paths.state / "ON").unlink()
            text += f"\n\n{n} sessions in a row failed: the timer is now OFF. Switch it on again with: sudo tribunal on"
        print(text)
        alert(text, priority="high" if failed else "default")
        return 1 if failed else 0


def timer(paths: turns.Paths, clock: Callable = runner.utcnow, **tools) -> int:
    if not (paths.state / "ON").exists() or (paths.state / "STOP").exists():
        return 0
    slot = slot_now(clock(), load_config(paths.etc / "config.json").slots)
    if slot is None:
        return 0
    key = f"{clock():%Y-%m-%d} {slot}"
    if _state(paths).get("slot") == key:        # one session for each slot
        return 0
    _state(paths, slot=key)
    return session(paths, clock=clock, **tools)


def read_order(text: str) -> dict:
    """The order as {"tickets", "text"}.  Raises ValueError with the reason when it is not one."""
    d = json.loads(text)
    if not isinstance(d, dict) or set(d) != {"tickets", "text"} or not isinstance(d["tickets"], list) or not isinstance(d["text"], str):
        raise ValueError("it needs tickets (a list) and text")
    if not 1 <= len(d["tickets"]) <= 6 or not all(isinstance(t, str) and TICKET.match(t) for t in d["tickets"]):
        raise ValueError("it needs 1 to 6 ticket numbers")
    return {"tickets": tuple(dict.fromkeys(d["tickets"])), "text": d["text"][:4000]}


def asked(paths: turns.Paths, clock: Callable = runner.utcnow, *, run: Callable = box.run, alert: Optional[Callable] = None, **tools) -> int:
    """Starts the session that the owner asked for in a chat.  Until it may start, the order stays where it is."""
    f, now, alert = paths.chief_home / ORDER, clock(), alert or alerter(paths)
    if not os.path.lexists(f) or not (paths.state / "ON").exists() or (paths.state / "STOP").exists() or in_market(now):
        return 0
    slots = load_config(paths.etc / "config.json").slots
    slot = next_slot(now, slots)
    if slot_now(now, slots) or (slot and slot - now < timedelta(minutes=ASKED_ROOM_MIN)):      # the scheduled session goes first
        return 0

    def claim() -> Optional[dict]:
        said = run(turns.chief_spec(paths, ("/usr/bin/cat", str(f))))
        gone = run(turns.chief_spec(paths, ("/usr/bin/rm", "-f", str(f)), write=(str(paths.chief_home),)))
        if not gone.ok or os.path.lexists(f):   # it would start a session every few minutes
            print(f"the order cannot be removed, so nothing starts: {gone.err.strip()[-200:]}")
            return None
        day = f"{now:%Y-%m-%d}"
        before = _state(paths).get("asked", {})
        n = before.get("n", 0) if before.get("day") == day else 0
        try:
            order = read_order(said.out)
            if n >= ASKED_A_DAY:
                raise ValueError(f"{n} were started today already, the most for a day")
        except ValueError as e:
            alert(f"The session that you asked for could not be started: {redact(str(e))[:200]}", title="Agents: not started")
            return None
        _state(paths, asked={"day": day, "n": n + 1})
        alert(f"The session that you asked for starts now: {', '.join(order['tickets'])}", title="Agents: session started")
        return order
    return session(paths, clock=clock, alert=alert, claim=claim, **tools)


def status(paths: turns.Paths) -> int:
    cfg = load_config(paths.etc / "config.json")
    on, stop = (paths.state / "ON").exists(), (paths.state / "STOP").exists()
    print(f"timer: {'ON' if on and not stop else 'OFF'}   slots (UTC): {' '.join(cfg.slots)}   tasks: {cfg.tasks}   turns: {cfg.turns}   "
          f"minutes: {cfg.minutes}   Opus turns: {cfg.opus_turns}")
    used = week_cost(paths.state / "turns.jsonl", week_start(runner.utcnow(), cfg.week_resets))
    worth = week_worth(paths.state / "sessions.jsonl", runner.utcnow(), cfg.week_worth)
    print(f"this week the sessions used about {100 * used / worth:.0f}% of the plan, limit {cfg.week_share}% (resets {cfg.week_resets} UTC)")
    print(f"failed in a row: {_state(paths).get('failed', 0)}")
    for line in tail_lines(paths.state / "sessions.jsonl", 3):
        print("\n" + summary(json.loads(line)))
    kept = paths.state / "backup"
    n = sum(1 for _ in kept.iterdir()) if kept.exists() else 0
    print(f"\nbackups kept: {n} in {kept} (never deleted by this program)")
    return 0


def token(paths: turns.Paths, read: Callable = getpass.getpass) -> int:
    t = read("Token from `claude setup-token` (not shown): ").strip()
    if t.startswith("sk-ant-api"):
        print("that is an API key, which is billed apart from your plan; nothing stored. Use the token from `claude setup-token`")
        return 2
    if not t.startswith("sk-ant-oat") or not t.replace("-", "").replace("_", "").isalnum():
        print("that does not look like a token from `claude setup-token`; nothing stored")
        return 2
    p = paths.etc / "token.env"
    fd = os.open(p.with_suffix(".new"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"CLAUDE_CODE_OAUTH_TOKEN={t}\n")
    os.replace(p.with_suffix(".new"), p)
    print(f"stored in {p}, readable by root only")
    return 0


def main(argv: Optional[list] = None, paths: Optional[turns.Paths] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    paths = paths or turns.Paths()
    os.umask(0o022)
    cmd = argv[0] if argv else ""
    if cmd not in ("status", "check", "token", "trial", "once", "on", "off", "timer", "asked", "run") or len(argv) != (2 if cmd == "run" else 1):
        print(__doc__.strip())
        return 2
    if paths == turns.Paths() and os.geteuid() != 0:
        print("this command needs root: sudo tribunal " + " ".join(argv))
        return 2
    on, stop = paths.state / "ON", paths.state / "STOP"
    if cmd == "status":
        return status(paths)
    if cmd == "check":
        return selfcheck.main(paths, alert=alerter(paths))
    if cmd == "token":
        return token(paths)
    if cmd == "run":
        return runner.main(paths, argv[1], alerter(paths))
    if cmd == "timer":
        return timer(paths)
    if cmd == "asked":
        return asked(paths)
    if cmd == "off":
        stop.touch()
        on.unlink(missing_ok=True)
        print("the timer is OFF; a running session ends after its current turn")
        return 0
    stop.unlink(missing_ok=True)                # on, trial and once are the owner's own word
    if cmd == "on":
        _state(paths, failed=0)
        on.touch()
        return status(paths)
    return session(paths, TRIAL if cmd == "trial" else None)
