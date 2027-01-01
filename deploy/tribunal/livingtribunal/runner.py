"""Runs one merged task script on production, inside limits that no agent can change.

A task script is ops/tasks/<name>.py with plan(), apply() and check() (the contract is in ops/tasks/__init__.py).  The order is fixed:

  1. the script must be in the released master, unchanged, and the same as when tradestone said yes; one yes is for one run.  The release
     folder may hold no code that was never merged, because Python would load that too (the packages in .venv are not checked)
  2. plan() runs with nothing writable and lists what would change; anything but computed data is refused (raw data waits for the owner)
  3. never in market hours, never into them, never two at once; a heavy one also waits for memory and for tradestone's own heavy jobs
  4. a backup of what will change
  5. apply() runs as the service user and can write the listed paths only: no network, no keys, no admin rights
  6. check() decides.  If apply() or check() fails, the backup goes back; if even that fails, the message has the steps to do by hand

The limits of step 5 hold even if the script does something its plan() did not say: the operating system refuses it.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import box, messages
from .rules import (KEEP_FREE_GB, MARKET_MARGIN_MIN, MAX_TASK_MIN, MAX_WRITES, RUNNER, TASK_MEMORY, TRADESTONE, WRITABLE, in_market, ist,
                    next_heavy_job, next_market)
from .turns import Paths

try:
    from . import curfew                        # the installed copy
except ImportError:
    from ops import curfew                      # a checkout (tests)

PLAN_MIN, CHECK_MIN = 10, 20
CODE = (".py", ".pyc", ".pth", ".so")            # what Python loads
WAIT_MIN = 30                                   # a heavy task waits this long for memory or for a job that is about to end


class Refused(Exception):
    """The runner will not do this; the text says why and goes to the agents and the summary."""


class NotRestored(Exception):
    """A backup did not go back.  The text names the folders and has the commands that finish it."""


@dataclass(frozen=True)
class Plan:
    writes: tuple                               # paths under the shared data folder, e.g. store/reports
    minutes: int
    heavy: bool
    text: str


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ------------------------------------------------------------------------------------------------------------- 1. the script
def _git(paths: Paths, run: Callable, *args: str) -> box.Result:
    # As the service user, who owns the repository, with nothing writable: root never runs git there, since a repository's own settings can
    # name programs for git to start.
    return run(box.Spec(user=paths.service_user, argv=("/usr/bin/git", *args), minutes=2, cwd=str(paths.release), network=False,
                        hide=box.secret_files(paths.shared), env={"HOME": "/tmp", "GIT_OPTIONAL_LOCKS": "0", "PATH": "/usr/bin:/bin"}))


def never_merged(paths: Paths, run: Callable) -> list:
    """Code in the release folder that git does not know, ignored files included.  Python would load it: a json.py, a package, a .pth file.
    The links to the shared data and the caches are fine: a cache is never read (spec), and a folder without __init__.py replaces no package."""
    r = _git(paths, run, "ls-files", "--others", "-z")
    if not r.ok:
        raise Refused("git could not list the files in production")
    # Git names a repository inside this one as "folder/", and a link to a folder by its name only.
    return [p for p in r.out.split("\0") if p and "__pycache__" not in Path(p).parts
            and (p.endswith(("/", *CODE)) or (paths.release / p / "__init__.py").exists())]


def script_facts(paths: Paths, name: str, run: Callable = box.run) -> dict:
    """The released script's commit and hash.  Refuses a script that is not merged, or code that is not what was merged."""
    if not messages.TASK_SCRIPT.match(name):
        raise Refused(f"{name!r} is not a task name")
    rel = f"ops/tasks/{name}.py"
    head = _git(paths, run, "rev-parse", "HEAD")
    if not head.ok:
        raise Refused("the release folder is not a git checkout")
    if _git(paths, run, "merge-base", "--is-ancestor", "HEAD", "origin/master").code != 0:
        raise Refused("the code in production is not a commit of master")
    if _git(paths, run, "cat-file", "-e", f"HEAD:{rel}").code != 0:
        raise Refused(f"{rel} is not in the released master: it must be merged and live first")
    changed = _git(paths, run, "diff", "--name-only", "HEAD")
    if not changed.ok or changed.out.strip():
        raise Refused(f"files in production differ from the merged code: {', '.join(changed.out.split()[:5]) or 'git diff failed'}")
    extra = never_merged(paths, run)
    if extra:
        raise Refused(f"production holds code that was never merged: {', '.join(extra[:5])}")
    return {"commit": head.out.strip(), "script_sha": hashlib.sha256((paths.release / rel).read_bytes()).hexdigest()}


# --------------------------------------------------------------------------------------------------------------- 2. the plan
def spec(paths: Paths, name: str, step: str, minutes: float, write: tuple = ()) -> box.Spec:
    home = paths.shared.parent.parent
    env = {"HOME": "/tmp", "USER": paths.service_user, "LANG": "C.UTF-8", "PATH": f"{paths.prod}/.venv/bin:/usr/bin:/bin",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": "/dev/null",      # no cache is written or read: the source runs
           "JARVIS_LAKE": str(paths.shared / "lake"), "JARVIS_SIGNAL_STORE": str(paths.shared / "store"), "JARVIS_ENV": "/dev/null",
           "OMP_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "2"}
    private = (".ssh", ".claude", ".claude.json", ".config", ".aws", ".gnupg", ".git-credentials")
    hide = (*box.secret_files(paths.shared), *(str(home / d) for d in private),
            str(paths.vision_home), str(paths.etc), str(paths.state))
    return box.Spec(user=paths.service_user, argv=(str(paths.prod / ".venv/bin/python"), "-m", "ops.tasks", name, step), minutes=minutes,
                    cwd=str(paths.release), memory=TASK_MEMORY, write=write, hide=hide, network=False, env=env)


def targets(paths: Paths, writes) -> tuple[Path, ...]:
    """The real folders behind a plan's list.  Refuses anything outside the computed data, links that lead out of it, and missing folders."""
    allowed = [Path(os.path.realpath(paths.shared / w)) for w in WRITABLE]
    out = []
    for w in writes:
        parts = Path(w).parts
        if not isinstance(w, str) or w.startswith("/") or ".." in parts or not any(w == a or w.startswith(a + "/") for a in WRITABLE):
            raise Refused(f"it would change {w}: only computed data ({', '.join(WRITABLE)}) can be changed without the owner")
        real = Path(os.path.realpath(paths.shared / w))
        if not any(real == a or real.is_relative_to(a) for a in allowed) or real != Path(os.path.realpath(paths.shared)) / w:
            raise Refused(f"{w} is a link to somewhere else")
        if not real.exists():
            raise Refused(f"{w} does not exist: name the existing folder that will hold the new files")
        out.append(real)
    if any(a != b and a.is_relative_to(b) for a in out for b in out) or len(set(out)) != len(out):
        raise Refused("the plan names a folder twice, or a folder inside another one")
    return tuple(out)


def make_plan(paths: Paths, name: str, run: Callable = box.run) -> Plan:
    r = run(spec(paths, name, "plan", PLAN_MIN))
    if not r.ok:
        raise Refused(f"plan() failed (exit {r.code}): {tail(r)}")
    try:
        d = json.loads(r.out.strip().splitlines()[-1])
        p = Plan(tuple(d["writes"]), d["minutes"], d["heavy"], str(d.get("text", ""))[:1000])
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise Refused(f"plan() did not print its plan ({type(e).__name__})") from None
    if type(p.minutes) is not int or not 1 <= p.minutes <= MAX_TASK_MIN or type(p.heavy) is not bool or not 1 <= len(p.writes) <= MAX_WRITES:
        raise Refused(f"the plan needs minutes 1-{MAX_TASK_MIN}, heavy true/false and 1-{MAX_WRITES} paths")
    targets(paths, p.writes)
    return p


# --------------------------------------------------------------------------------------------------------------- 3. the time
def time_refusal(plan: Plan, now: datetime) -> str | None:
    if in_market(now):
        return "market hours (09:05 to 15:40 IST): nothing runs"
    end = now + timedelta(minutes=plan.minutes)
    market = next_market(now)
    if end + timedelta(minutes=MARKET_MARGIN_MIN) > market:
        return f"it needs {plan.minutes} minutes and would run into market hours ({ist(market)})"
    if plan.heavy:
        at, job = next_heavy_job(now)
        if end > at:
            return f"it is heavy, needs {plan.minutes} minutes and would overlap the {job} job ({ist(at)})"
    return None


# ------------------------------------------------------------------------------------------------------------- 4. the backup
def size(paths_: tuple) -> int:
    r = subprocess.run(["/usr/bin/du", "-scB1", "--", *map(str, paths_)], capture_output=True, text=True, timeout=1800)
    return int(r.stdout.split("\n")[-2].split()[0])


def copy(src: Path, dst: Path) -> None:
    subprocess.run(["/usr/bin/cp", "-a", "--reflink=auto", "-T", "--", str(src), str(dst)], check=True, capture_output=True, timeout=7200)


def back_up(dirs: tuple, folder: Path, free: Callable = shutil.disk_usage) -> int:
    need = size(dirs)
    folder.mkdir(parents=True, mode=0o700)
    left = free(folder).free - need
    if left < KEEP_FREE_GB * 1024 ** 3:
        raise Refused(f"its backup needs {need / 1024 ** 3:.1f} GB and would leave less than {KEEP_FREE_GB} GB free on the disk")
    for i, d in enumerate(dirs):
        copy(d, folder / f"{i:02d}")
    (folder / "paths.json").write_text(json.dumps([str(d) for d in dirs]))
    return need


def put_back(folder: Path, dirs: tuple) -> None:
    """The backup in its old place.  What the failed run left is kept next to the backup, never deleted.  One folder that cannot be restored
    does not stop the others; then NotRestored has the commands for what is left."""
    stuck, steps = [], []
    for i, old in enumerate(dirs):
        kept, aside = folder / f"{i:02d}", folder / f"{i:02d}-failed"
        try:
            if old.exists():
                shutil.move(str(old), str(aside))
            copy(kept, old)
        except Exception as e:                  # noqa: BLE001 -- whatever it was, the others go back and this one is told
            stuck.append(f"{old} ({(getattr(e, 'stderr', None) or str(e).encode()).decode('utf-8', 'replace').strip()[-200:] or type(e).__name__})")
            if old.exists():                    # never moved, or half copied back: out of the way under a name that is free
                free = next(p for p in (aside, *(folder / f"{i:02d}-half{n}" for n in range(1, 100))) if not p.exists())
                steps.append(shlex.join(["sudo", "mv", "-T", "--", str(old), str(free)]))
            steps.append(shlex.join(["sudo", "cp", "-a", "-T", "--", str(kept), str(old)]))
    if stuck:
        raise NotRestored(f"the old data is NOT in place: {'; '.join(stuck)}. To restore it, in this order, once the cause is gone:\n"
                          + "\n".join(f"  {s}" for s in steps))


# ---------------------------------------------------------------------------------------------------------------- the whole run
def tail(r: box.Result, n: int = 1200) -> str:
    return messages.redact("\n".join((r.out + "\n" + r.err).strip().splitlines()[-25:]))[-n:]


def execute(paths: Paths, request: dict, *, run: Callable = box.run, clock: Callable = utcnow, sleep: Callable = time.sleep,
            heavy_refusal: Callable = curfew.heavy_refusal, free: Callable = shutil.disk_usage) -> tuple[str, str]:
    """(ok | failed | refused, what happened).  `request` is the kept message of an approved request."""
    name, mid = request["body"]["script"], request["id"]
    jobs = paths.state / "jobs"
    jobs.mkdir(exist_ok=True)
    log = jobs / f"{mid}.log"
    with open(paths.state / "runner.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "refused", "another task script is running"
        try:
            with open(jobs / f"{mid}.used", "x"):    # one yes, one run: also after a crash
                pass
        except FileExistsError:
            return "refused", "this go-ahead was used already"
        try:
            now = script_facts(paths, name, run)
            if any(now[k] != request.get(k) for k in ("commit", "script_sha")):
                raise Refused("the code changed after the go-ahead: it needs a new request")
            plan = make_plan(paths, name, run)
            if list(plan.writes) != request["plan"]["writes"] or plan.heavy != request["plan"]["heavy"] or plan.minutes > request["plan"]["minutes"]:
                raise Refused("the plan is not the one that was approved: it needs a new request")
            waited = 0
            while True:
                why = time_refusal(plan, clock())
                if why:
                    raise Refused(why)
                busy = heavy_refusal(clock()) if plan.heavy else None
                if not busy:
                    break
                if waited >= WAIT_MIN:
                    raise Refused(busy)
                sleep(60)
                waited += 1
            dirs = targets(paths, plan.writes)
            backup = paths.state / "backup" / mid
            back_up(dirs, backup, free)
        except Refused as e:
            return "refused", str(e)
        try:
            done = run(spec(paths, name, "apply", plan.minutes, tuple(str(d) for d in dirs)))
            log.write_text(messages.redact(done.out + "\n" + done.err))
            verdict = run(spec(paths, name, "check", CHECK_MIN)) if done.ok else done
            if done.ok and verdict.ok:
                return "ok", f"{name} ran in {done.seconds / 60:.0f} min and its check passed: {tail(verdict)}"
            step = "check()" if done.ok else "apply()" if done.seconds < plan.minutes * 60 - 5 else "apply() (out of time)"
            what, said = f"{step} of {name} failed (exit {verdict.code})", tail(verdict)
        except Exception as e:                  # noqa: BLE001 -- the runner's own fault must not leave a half-done change either
            what, said = f"the runner itself failed while {name} ran", f"{type(e).__name__}: {e}"
        try:
            put_back(backup, dirs)
        except NotRestored as e:
            return "failed", f"{what} and {e}\nWhat the run said: {said}"
        return "failed", f"{what}; the old data is back in place. {said}"


def main(paths: Paths, mid: str, alert: Callable, **tools) -> int:
    """`tribunal run <request id>`: started by the session after tradestone's yes, and left alone; its result is a message."""
    box_ = messages.Mailbox(paths.state / "messages")
    request = box_.read(mid)
    go = next((m for m in reversed(box_.last(500)) if m.get("reply_to") == mid and m["from"] == TRADESTONE and m["body"].get("kind") == "go"), None)
    if request["body"].get("kind") != "request" or go is None:
        print(f"{mid} is not a request that tradestone approved")
        return 2
    try:
        result, text = execute(paths, request, **tools)
    except Exception as e:                      # noqa: BLE001 -- the agents and the owner must hear about it
        result, text = "failed", f"the runner itself failed: {type(e).__name__}: {e}. The backup, if made, is in {paths.state}/backup/{mid}"
    box_.write(RUNNER, TRADESTONE, {"kind": "result", "result": result, "text": text[:messages.MAX_TEXT]}, now=tools.get("clock", utcnow)(),
               session=request["session"], task=request["task"], ticket=request["ticket"], reply_to=mid)
    if result == "failed":
        alert(f"{request['ticket']}: {text[:600]}", "Agents: a job failed", "high")
    print(f"{mid} {result}: {text}")
    return 0 if result == "ok" else 1
