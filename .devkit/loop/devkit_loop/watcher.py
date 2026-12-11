"""Deploy watcher base class: deploy the newest green head after every merge, outside the repo's blackout, and roll back on failure.

A repo subclasses DeployWatcher and fills in the hooks (how to read the head, CI, the blackout, release, check, rollback, verify,
notify).  A timer calls tick() every minute.  The order of the questions, and what each answer does, is fixed here:

    stop file present                     -> stopped      (the kill switch; nothing happens until it is removed)
    N rollbacks in a row                  -> halted       (nothing happens until `resume`)
    head already deployed                 -> idle
    head failed before                    -> idle         (waits for the next merge)
    CI pending / red on the head          -> wait_ci / skip_red_ci
    inside the blackout                   -> hold         (merges coalesce: the newest green head goes out when it ends)
    a job that must not be disturbed runs -> busy
    otherwise                             -> release, check; pass: deployed + verify + report; fail: rollback, rolled_back
                                             (+ report of the commit rolled back to)

State lives in one JSON file; a lock file stops two ticks running at once.
"""
from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

HISTORY = 50


@dataclass
class Decision:
    action: str             # stopped, halted, idle, wait_ci, skip_red_ci, hold, busy, would_deploy, deployed, rolled_back
    sha: Optional[str] = None
    detail: str = ""
    verify: list = field(default_factory=list)

    def __str__(self) -> str:
        return f"{self.action}{' ' + self.sha[:12] if self.sha else ''}: {self.detail}"


class DeployWatcher:
    """Subclass and override the hooks marked `hook`."""

    def __init__(self, state_dir: Path, max_consecutive_rollbacks: int = 2, now=None):
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / "watcher.json"
        self.stop_path = self.state_dir / "STOP"
        self.max_consecutive_rollbacks = max_consecutive_rollbacks
        self._now = now

    # ------------------------------------------------------------------ hooks
    def now(self) -> datetime:
        return self._now() if self._now else datetime.now(timezone.utc)

    def head(self) -> str:                                       # hook: the newest commit on the base branch
        raise NotImplementedError

    def current(self) -> Optional[str]:                          # hook: what is deployed now, when the state does not know yet
        return None

    def ci(self, sha: str) -> str:                               # hook: "green", "red" or "pending"
        raise NotImplementedError

    def in_blackout(self, now: datetime) -> bool:                # hook: True while deploying is not allowed
        return False

    def busy(self) -> str:                                       # hook: a reason not to deploy right now, or ""
        return ""

    def release(self, sha: str) -> bool:                         # hook: put `sha` live
        raise NotImplementedError

    def check(self) -> bool:                                     # hook: is the box healthy after the release?
        raise NotImplementedError

    def rollback(self, to_sha: Optional[str]) -> bool:           # hook: put the previous release back
        raise NotImplementedError

    def verify(self, from_sha: Optional[str], to_sha: str) -> list[tuple[str, bool]]:   # hook: real jobs for changed paths
        return []

    def notify(self, title: str, message: str, priority: str = "default") -> None:      # hook: tell the owner
        pass

    def report(self, sha: str, description: str) -> None:       # hook: record what is live (SCRUM-302: a GitHub deployment,
        pass                                                     # devkit_loop.deps.report_deployment), so the planner sees it

    # ------------------------------------------------------------------ state
    def load_state(self) -> dict:
        try:
            state = json.loads(self.state_path.read_text())
        except (FileNotFoundError, ValueError):
            state = {}
        state.setdefault("deployed", None)
        state.setdefault("consecutive_rollbacks", 0)
        state.setdefault("failed", [])
        state.setdefault("history", [])
        return state

    def save_state(self, state: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
        os.replace(tmp, self.state_path)

    @contextmanager
    def locked(self) -> Iterator[bool]:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self.state_dir / "watcher.lock", "w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def _remember(self, state: dict, d: Decision) -> Decision:
        repeat = d.action == "halted" and (state.get("last") or {}).get("action") == "halted"   # once per halt, not per tick
        state["last"] = {"at": self.now().strftime("%Y-%m-%dT%H:%M:%SZ"), **asdict(d)}
        if d.action in ("deployed", "rolled_back", "halted") and not repeat:
            state["history"] = (state["history"] + [state["last"]])[-HISTORY:]
        return d

    def resume(self) -> None:
        """The owner's go after a halt: clears the rollback count (the failed commits stay skipped)."""
        state = self.load_state()
        state["consecutive_rollbacks"] = 0
        self.save_state(state)

    # ------------------------------------------------------------------ the tick
    def tick(self, dry_run: bool = False) -> Decision:
        with self.locked() as got:
            if not got:
                return Decision("busy", detail="another tick is running")
            state = self.load_state()
            d = self._decide(state, dry_run)
            if not dry_run:
                self._remember(state, d)
                self.save_state(state)
            return d

    def _decide(self, state: dict, dry_run: bool) -> Decision:
        if self.stop_path.exists():
            return Decision("stopped", detail=f"kill switch: {self.stop_path} exists")
        if state["consecutive_rollbacks"] >= self.max_consecutive_rollbacks:
            return Decision("halted", detail=f"{state['consecutive_rollbacks']} rollbacks in a row; the owner resumes")
        if state["deployed"] is None:
            state["deployed"] = self.current()
        head = self.head()
        if head == state["deployed"]:
            return Decision("idle", head, "already deployed")
        if head in state["failed"]:
            return Decision("idle", head, "this commit failed its release before; waiting for the next merge")
        ci = self.ci(head)
        if ci == "pending":
            return Decision("wait_ci", head, "CI has not finished on this commit")
        if ci != "green":
            return Decision("skip_red_ci", head, "CI is not green on this commit; waiting for the next merge")
        if self.in_blackout(self.now()):
            return Decision("hold", head, "inside the deploy blackout; the newest green head goes out when it ends")
        why = self.busy()
        if why:
            return Decision("busy", head, why)
        if dry_run:
            return Decision("would_deploy", head, f"would release {head[:12]} (deployed now: {str(state['deployed'])[:12]})")
        prev = state["deployed"]
        ok = self.release(head) and self.check()
        if ok:
            state["deployed"], state["consecutive_rollbacks"] = head, 0
            results = self.verify(prev, head)
            bad = [cmd for cmd, passed in results if not passed]
            detail = f"released {head[:12]}; verify: {len(results) - len(bad)}/{len(results)} passed" + (f"; failed: {', '.join(bad)}" if bad else "")
            self.notify("Deployed" if not bad else "Deployed, verify failed", detail, "default" if not bad else "high")
            self._report(head, detail)
            return Decision("deployed", head, detail, [list(r) for r in results])
        rolled = self.rollback(prev)
        state["consecutive_rollbacks"] += 1
        state["failed"] = (state["failed"] + [head])[-HISTORY:]
        detail = (f"release or check failed for {head[:12]}; rollback to {str(prev)[:12]} {'done' if rolled else 'FAILED'}; "
                  f"{state['consecutive_rollbacks']} in a row")
        if state["consecutive_rollbacks"] >= self.max_consecutive_rollbacks:
            detail += "; deploys halted until the owner resumes"
        self.notify("Rolled back", detail, "high" if rolled else "urgent")
        if rolled and prev:
            self._report(prev, f"rolled back to {prev[:12]} after {head[:12]} failed")
        return Decision("rolled_back", head, detail)

    def _report(self, sha: str, description: str) -> None:
        """report() must never turn a good deploy into a failure: errors are only notified."""
        try:
            self.report(sha, description)
        except Exception as e:  # noqa: BLE001 - any failure to report is the same to the watcher
            self.notify("Deploy not reported", f"{sha[:12]}: {e}", "default")
