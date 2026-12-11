"""JARVIS deploy watcher (SCRUM-289): release every green merge to master, outside the NSE session, and roll back on failure.

    .venv/bin/python deploy/loop_watcher.py tick [--dry-run]     one decision (the systemd timer runs this every minute)
    .venv/bin/python deploy/loop_watcher.py status               the state: deployed commit, rollbacks in a row, last decision
    .venv/bin/python deploy/loop_watcher.py stop "<reason>"      kill switch: no deploys until `start`
    .venv/bin/python deploy/loop_watcher.py start                remove the kill switch
    .venv/bin/python deploy/loop_watcher.py resume               the owner's go after 2 rollbacks in a row

It runs as tradestone in the prod checkout (deploy/jarvis-loop-watcher.service and .timer).  The order of decisions is dev-kit's
DeployWatcher (.devkit/loop/devkit_loop/watcher.py); this file fills in JARVIS's hooks:

    head      git fetch origin master; origin/master
    ci        deploy/ci_gate.py <sha> (the `tests` workflow on that commit); "cannot ask GitHub" counts as not green
    blackout  03:35-10:10 UTC on any day data_layer.market_calendar does not mark closed (unknown days count as trading days)
    busy      a jobrun job is running (its pid alive), unless named in deploy.ignore_running
    release   git checkout master; git merge --ff-only <sha>; NO_PULL=1 deploy/release.sh
    check     deploy/postrelease_check.sh (exit 0)
    rollback  git reset --keep to the last good commit; NO_PULL=1 deploy/release.sh; postrelease_check.sh
    verify    the commands in [verify.on_change] of .devkit/loop.toml whose patterns match the paths changed by the deploy
    notify    ops.notify (the phone alert), and always a line in logs/loop/watcher.log

It never sets JARVIS_LIVE_ORDERS, FORCE or ALLOW_NO_CI, and removes them from the environment it passes on.  Until release folders
exist (SCRUM-290) it releases in place, and holds while a tracked job runs so a job never has its code changed under it.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".devkit" / "loop"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from devkit_loop import config as loop_config  # noqa: E402
from devkit_loop import zones  # noqa: E402
from devkit_loop.watcher import Decision, DeployWatcher  # noqa: E402

SESSION = (time(3, 35), time(10, 10))           # the same window release.sh and vision-priv refuse
BANNED_ENV = ("JARVIS_LIVE_ORDERS", "FORCE", "ALLOW_NO_CI", "FULL_TESTS", "NO_PULL")
RELEASE_TIMEOUT_S = 3600
CHECK_TIMEOUT_S = 900
VERIFY_TIMEOUT_S = 900


def in_session(now: datetime, day_state: Callable[[object], str]) -> bool:
    """True from 03:35 to 10:10 UTC on a day the calendar does not mark closed."""
    if day_state(now.date()) == "closed":
        return False
    return SESSION[0] <= now.astimezone(timezone.utc).time() < SESSION[1]


def calendar_state(day) -> str:
    from data_layer import market_calendar
    return market_calendar.status(day, cal=market_calendar.load()).state


def running_jobs(root: Path, ignore: list[str]) -> list[str]:
    from data_layer import jobrun
    out = []
    for job, runs in jobrun._pair(jobrun.load_runs(root)).items():
        if job in ignore:
            continue
        for r in runs:
            if r["end"] is None and r["pid"] and jobrun._pid_alive(r["pid"]):
                out.append(f"{job} (pid {r['pid']})")
    return out


def clean_env(extra: Optional[dict] = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in BANNED_ENV}
    env.setdefault("TMPDIR", "/var/tmp/pt")
    env.update(extra or {})
    return env


class JarvisDeployWatcher(DeployWatcher):
    def __init__(self, root: Path = ROOT, cfg: Optional[dict] = None, run=subprocess.run, now=None,
                 day_state: Callable = calendar_state, jobs: Optional[Callable[[], list[str]]] = None,
                 alert: Optional[Callable[[str, str, str], object]] = None):
        self.root = Path(root)
        self.cfg = cfg or loop_config.load(self.root / ".devkit" / "loop.toml", self.root / ".devkit" / "loop" / "base.toml")
        deploy = self.cfg["deploy"]
        super().__init__(self.root / deploy.get("state_dir", "logs/loop"), deploy["max_consecutive_rollbacks"], now)
        self.branch = self.cfg["project"]["base_branch"]
        self._run, self._day_state = run, day_state
        self._jobs = jobs or (lambda: running_jobs(self.root, deploy.get("ignore_running", [])))
        self._alert = alert
        venv = self.root / ".venv" / "bin" / "python"
        self.py = str(venv) if venv.exists() else sys.executable

    # ---------------------------------------------------------------- plumbing
    def sh(self, argv: list[str], timeout: int = 120, env: Optional[dict] = None) -> subprocess.CompletedProcess:
        try:
            return self._run(argv, cwd=self.root, capture_output=True, text=True, timeout=timeout, env=clean_env(env))
        except subprocess.TimeoutExpired as e:
            return subprocess.CompletedProcess(argv, 124, e.stdout or "", f"timed out after {timeout}s")

    def git(self, *args: str) -> str:
        p = self.sh(["git", *args])
        if p.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {(p.stderr or '').strip()[:300]}")
        return p.stdout.strip()

    def log(self, line: str) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self.state_dir / "watcher.log", "a") as f:
            f.write(f"{self.now().strftime('%Y-%m-%dT%H:%M:%SZ')} {line}\n")

    # ---------------------------------------------------------------- hooks
    def head(self) -> str:
        self.git("fetch", "-q", "origin", self.branch)
        return self.git("rev-parse", f"origin/{self.branch}")

    def current(self) -> Optional[str]:
        return self.git("rev-parse", "HEAD")

    def ci(self, sha: str) -> str:
        p = self.sh([self.py, "deploy/ci_gate.py", sha], timeout=90)
        out = (p.stdout + p.stderr).strip()
        if p.returncode == 0:
            return "green"
        if p.returncode == 1 and ("still" in out or "has no" in out):
            return "pending"
        if p.returncode == 1:
            return "red"
        self.log(f"ci: cannot read CI ({out[:200]}); not deploying")
        return "pending"

    def in_blackout(self, now: datetime) -> bool:
        return in_session(now, self._day_state)

    def busy(self) -> str:
        running = self._jobs()
        return f"waiting for running job(s): {', '.join(running)}" if running else ""

    def _release_script(self) -> bool:
        p = self.sh(["bash", "deploy/release.sh"], timeout=RELEASE_TIMEOUT_S, env={"NO_PULL": "1"})
        last = (p.stdout.strip().splitlines() or [""])[-1]
        self.log(f"release.sh exit {p.returncode}: {last[:200]}")
        return p.returncode == 0

    def release(self, sha: str) -> bool:
        try:
            self.git("checkout", "-q", self.branch)
            self.git("merge", "-q", "--ff-only", sha)
        except RuntimeError as e:
            self.log(f"release {sha[:12]}: {e}")
            return False
        return self._release_script()

    def check(self) -> bool:
        p = self.sh(["bash", "deploy/postrelease_check.sh"], timeout=CHECK_TIMEOUT_S,
                    env={"PROD_ROOT": str(self.root), "PRIV": "/usr/local/sbin/vision-priv", "PY": self.py})
        self.log(f"postrelease_check exit {p.returncode}: {(p.stdout.strip().splitlines() or [''])[-1][:200]}")
        return p.returncode == 0

    def last_good_from_releases(self) -> Optional[str]:
        path = self.root / "logs" / "releases.jsonl"
        commits = []
        for line in path.read_text().splitlines() if path.exists() else []:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("commit"), str) and len(rec["commit"]) == 40:
                commits.append(rec["commit"])
        cur = commits[-1] if commits else None
        older = [c for c in commits if c != cur]
        return older[-1] if older else None

    def rollback(self, to_sha: Optional[str]) -> bool:
        target = to_sha or self.last_good_from_releases()
        if not target:
            self.log("rollback: no earlier release to go back to")
            return False
        try:
            self.git("checkout", "-q", self.branch)
            self.git("reset", "-q", "--keep", target)
        except RuntimeError as e:
            self.log(f"rollback to {target[:12]}: {e}")
            return False
        return self._release_script() and self.check()

    def verify(self, from_sha: Optional[str], to_sha: str) -> list[tuple[str, bool]]:
        if not from_sha:
            return []
        try:
            changed = self.git("diff", "--name-only", from_sha, to_sha).splitlines()
        except RuntimeError as e:
            self.log(f"verify: {e}")
            return []
        results, done = [], set()
        for pattern, cmd in self.cfg["verify"]["on_change"].items():
            if cmd in done or not any(zones.matches(pattern, path) for path in changed):
                continue
            done.add(cmd)
            p = self.sh(["bash", "-c", f"source deploy/cron-env.sh >/dev/null 2>&1; {cmd}"], timeout=VERIFY_TIMEOUT_S)
            self.log(f"verify `{cmd}` exit {p.returncode}")
            results.append((cmd, p.returncode == 0))
        return results

    def notify(self, title: str, message: str, priority: str = "default") -> None:
        self.log(f"{title}: {message}")
        try:
            if self._alert:
                self._alert(f"JARVIS deploy: {title}", message, priority)
            else:
                from ops import notify
                notify.send(message, title=f"JARVIS deploy: {title}", priority=priority, tags=("rocket",))
        except Exception as e:  # an alert that cannot be sent never stops the watcher
            self.log(f"notify failed: {e}")


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="deploy/loop_watcher.py")
    p.add_argument("command", choices=["tick", "status", "stop", "start", "resume"])
    p.add_argument("reason", nargs="?", default="")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    w = JarvisDeployWatcher()
    if a.command == "tick":
        d: Decision = w.tick(dry_run=a.dry_run)
        print(d)
        if d.action not in ("idle", "wait_ci", "hold", "busy"):
            w.log(str(d))
        return 1 if d.action == "rolled_back" else 0
    if a.command == "status":
        state = w.load_state()
        state["stopped"] = w.stop_path.read_text().strip() if w.stop_path.exists() else None
        print(json.dumps({k: state[k] for k in ("deployed", "consecutive_rollbacks", "stopped", "last") if k in state}, indent=1))
        return 0
    if a.command == "stop":
        w.state_dir.mkdir(parents=True, exist_ok=True)
        w.stop_path.write_text((a.reason or "stopped by hand") + "\n")
        print(f"kill switch on: {w.stop_path}")
        return 0
    if a.command == "start":
        w.stop_path.unlink(missing_ok=True)
        print("kill switch off")
        return 0
    w.resume()
    print("rollback count cleared; the next tick may deploy again")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
