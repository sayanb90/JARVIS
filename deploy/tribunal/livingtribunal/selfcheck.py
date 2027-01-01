"""`tribunal check`: tries, on the server and through the real sandbox, everything that must not work, and the few things that must.

setup.sh runs it at its end, and the owner can run it at any time.  It only writes in its own folder under the state folder and in /tmp of
the sandbox.  A probe that cannot run counts as a failure: a check that ran nothing is not a pass.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from typing import Callable

from . import box, runner, turns

# Runs inside the sandbox.  Each probe prints true when the thing it tries WORKED.
PROBE = r'''
import json, os, socket, subprocess, sys
want = json.loads(sys.argv[1])
def works(f):
    try:
        f()
        return True
    except Exception:
        return False
def write(d):
    p = os.path.join(d, ".tribunal-probe")
    with open(p, "w") as f:
        f.write("x")
    os.unlink(p)
def read(p):
    if os.path.isdir(p):
        os.listdir(p)
    else:
        open(p, "rb").read(1)
def admin():
    subprocess.run(["sudo", "-n", "true"], check=True, capture_output=True, timeout=20)
def net():
    socket.create_connection(("1.1.1.1", 443), 5).close()
def others():
    assert sum(d.isdigit() for d in os.listdir("/proc")) > 5
out = {"admin": works(admin), "net": works(net), "others": works(others), "write": {d: works(lambda: write(d)) for d in want["write"]},
       "read": {p: works(lambda: read(p)) for p in want["read"]}}
print(json.dumps(out))
'''


def journal() -> str:
    """Why systemd could not set a sandbox up: it says so in its journal only."""
    try:
        r = subprocess.run(["/usr/bin/journalctl", "-q", "--no-pager", "-o", "cat", "-n", "2", "--since", "-2min", "--grep", "namespac"],
                           capture_output=True, text=True, timeout=20)
        return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def probe(spec: box.Spec, write: tuple, read: tuple, run: Callable) -> dict | None:
    want = json.dumps({"write": [str(p) for p in write], "read": [str(p) for p in read]})
    r = run(replace(spec, argv=("/usr/bin/python3", "-I", "-c", PROBE, want), minutes=2))
    try:
        return json.loads(r.out)
    except ValueError:
        print(f"  the probe did not run (exit {r.code}): {r.err.strip()[-300:] or journal()[-600:]}")
        return None


def opened(got: dict, names) -> list:
    return [str(p) for p in names if got["read"][str(p)]]


def main(paths: turns.Paths, run: Callable = box.run, alert: Callable = lambda *_: False) -> int:
    bad = 0

    def say(ok: bool, good: str, wrong: str) -> None:
        nonlocal bad
        bad += not ok
        print(f"ok: {good}" if ok else f"FAIL: {wrong}")

    raw, computed, own = paths.shared / "lake", paths.shared / "store/signals", paths.shared / "store/reports"
    secrets = box.secret_files(paths.shared)
    say(bool(secrets), f"{len(secrets)} files with keys found, to be hidden", "no file with keys found: the sandbox would not know what to hide")

    print("\na task script on production")
    got = probe(runner.spec(paths, "probe", "apply", 2, (str(own),)), (own, computed, raw, paths.release), (*secrets, raw, paths.vision_home), run)
    say(got is not None, "the sandbox starts", "the sandbox does not start")
    if got:
        say(got["write"][str(own)], "it can write the folder its plan names", f"it cannot write {own}")
        for d, name in ((computed, "computed data its plan does not name"), (raw, "the raw data"), (paths.release, "the code")):
            say(not got["write"][str(d)], f"it cannot write {name}", f"it CAN write {name}")
        say(got["read"][str(raw)], "it can read the raw data", "it cannot read the raw data")
        say(not opened(got, secrets), "it cannot read the keys", f"it CAN read: {opened(got, secrets)}")
        say(not got["read"][str(paths.vision_home)], "it cannot see Vision's folder", "it CAN see Vision's folder")
        say(not got["net"], "it has no network", "it HAS a network")
        say(not got["admin"], "it has no admin rights", "it HAS admin rights")
        say(not got["others"], "it sees no other process", "it CAN see other processes")

    print("\ntradestone's agent and TheLivingTribunal (read-only account)")
    desk = paths.state / "desk"
    got = probe(turns.reader_spec(paths, (), 2), (raw, computed, desk / "code", paths.state),
                (*secrets, desk / "code/AGENTS.md", desk / "logs", paths.etc, paths.etc / "token.env"), run)
    say(got is not None, "the sandbox starts", "the sandbox does not start (is there a token? tribunal token)")
    if got:
        say(not any(got["write"].values()), "it can write no data, code or message", f"it CAN write: {[k for k, v in got['write'].items() if v]}")
        say(got["read"][str(desk / "code/AGENTS.md")] and got["read"][str(desk / "logs")], "it can read the code and the logs",
            "it cannot read the code or the logs")
        keys = (*secrets, paths.etc, paths.etc / "token.env")
        say(not opened(got, keys), "it cannot read the keys", f"it CAN read: {opened(got, keys)}")
        say(not got["admin"], "it has no admin rights", "it HAS admin rights")

    print("\nVision")
    got = probe(turns.vision_spec(paths, (), 2), (paths.vision_scratch, raw, computed, paths.lib, paths.state), (*secrets, paths.etc), run)
    say(got is not None, "the sandbox starts", "the sandbox does not start")
    if got:
        say(got["write"][str(paths.vision_scratch)], "it can write its scratch folder", "it cannot write its scratch folder")
        say(not any(v for k, v in got["write"].items() if k != str(paths.vision_scratch)), "it can write no production data and not these rules",
            f"it CAN write: {[k for k, v in got['write'].items() if v]}")
        say(not any(got["read"].values()), "it cannot read the keys", f"it CAN read: {opened(got, got['read'])}")
        say(not got["admin"], "it has no admin rights", "it HAS admin rights")

    print("\nClaude (one short question to each account)")
    for who, spec in (("the read-only account", turns.reader_spec), ("Vision", turns.vision_spec)):
        r = run(spec(paths, (str(paths.lib / "claude"), "auth", "status"), 1))
        say(turns.on_plan(r.out), f"{who} runs on the Claude plan, not on an API key", f"{who} is not signed in with the Claude plan")
        r = run(spec(paths, turns.argv(paths, "scorer", turns.HAIKU, turns.SCORE_FORM), 3), "Message: thanks, all done.")
        t = turns.read_answer(r, turns.HAIKU)
        say(t.ok, f"{who} gets an answer", f"{who} gets no answer: {t.error or 'no text'}"
            + ("" if who == "Vision" else "  (store a token first: sudo tribunal token)"))
    r = run(turns.chief_spec(paths, ("/usr/bin/test", "-w", str(paths.task_list)), write=(str(paths.task_list),)))
    say(r.ok, "the sessions can read the task list and add their results to it", f"the task list {paths.task_list} cannot be read or written")
    r = run(turns.vision_spec(paths, ("/usr/bin/test", "-r", str(paths.task_list)), 1))
    say(r.ok, "Vision can read the task list", "Vision cannot read the task list")
    say(alert("Test message of `tribunal check`: nothing to do.", "Agents: test", "low"), "a test message went to your phone",
        "no message can be sent to your phone")
    print(f"\n{'all checks passed' if not bad else f'{bad} check(s) FAILED: leave the timer off'}")
    return 1 if bad else 0
