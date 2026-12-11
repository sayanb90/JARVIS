"""deploy/loop_watcher.py (SCRUM-289) with a fake shell: blackout, CI, coalescing, rollback, halt, kill switch, dry run, environment."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("loop_watcher", REPO / "deploy" / "loop_watcher.py")
lw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lw)

CFG = lw.loop_config.load(REPO / ".devkit" / "loop.toml", REPO / ".devkit" / "loop" / "base.toml")
A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
FRI = date(2026, 12, 11)                     # a Friday
HOLIDAY = date(2026, 12, 25)                 # closed in the fake calendar


class Box:
    """The prod checkout, as seen through subprocess.run."""

    def __init__(self):
        self.head, self.live = A, A
        self.ci = {}                          # sha -> (exit code, line)
        self.release_rc, self.check_rc = 0, 0
        self.bad = set()                      # commits whose post-release check fails
        self.changed = ["signals/engine/state.py"]
        self.calls, self.envs, self.cwds = [], [], []

    def run(self, argv, cwd=None, capture_output=True, text=True, timeout=None, env=None):
        self.cwds.append(cwd)
        self.calls.append(list(argv))
        self.envs.append(env or {})
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")    # noqa: E731
        if argv[:2] == ["git", "fetch"]:
            return ok()
        if argv[:2] == ["git", "rev-parse"]:
            return ok(self.head if argv[2].startswith("origin/") else self.live)
        if argv[:2] == ["git", "checkout"]:
            return ok()
        if argv[:2] == ["git", "merge"]:
            self.live = argv[-1]
            return ok()
        if argv[:2] == ["git", "reset"]:
            self.live = argv[-1]
            return ok()
        if argv[:3] == ["git", "diff", "--name-only"]:
            return ok("\n".join(self.changed))
        if len(argv) > 1 and argv[1] == "deploy/ci_gate.py":
            code, line = self.ci.get(argv[2], (0, f"CI is green for {argv[2]}"))
            return subprocess.CompletedProcess(argv, code, line, "")
        if argv[:2] == ["bash", "deploy/release.sh"]:
            return subprocess.CompletedProcess(argv, self.release_rc, "=== done ===\nfinished", "")
        if argv[0] == "bash" and argv[1].endswith("deploy/postrelease_check.sh"):
            rc = self.check_rc if (not self.bad or self.live in self.bad) else 0
            return subprocess.CompletedProcess(argv, rc, "post-release check: done", "")
        if argv[:2] == ["bash", "-c"]:
            return ok()
        raise AssertionError(f"unexpected command {argv}")

    def releases(self):
        return [c for c in self.calls if c[:2] == ["bash", "deploy/release.sh"]]


@pytest.fixture()
def box():
    return Box()


@pytest.fixture(autouse=True)
def no_report_token(monkeypatch):
    """No test reaches GitHub, even where the release's shell has the real token in its environment."""
    monkeypatch.delenv(lw.REPORT_TOKEN, raising=False)


def watcher(box, tmp_path, at, jobs=(), alerts=None):
    clock = {"t": at}
    w = lw.JarvisDeployWatcher(root=tmp_path, cfg=CFG, run=box.run, now=lambda: clock["t"],
                               day_state=lambda d: "closed" if d == HOLIDAY or d.weekday() >= 5 else "open",
                               jobs=lambda: list(jobs), alert=lambda *a: (alerts if alerts is not None else []).append(a))
    w.clock = clock
    return w


def utc(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=timezone.utc)


@pytest.mark.parametrize("hh,mm,held", [(3, 34, False), (3, 35, True), (10, 9, True), (10, 10, False), (12, 0, False)])
def test_session_window_on_a_trading_day(box, tmp_path, hh, mm, held):
    box.head = B
    d = watcher(box, tmp_path, utc(FRI, hh, mm)).tick()
    assert (d.action == "hold") == held
    assert (len(box.releases()) == 0) == held


def test_holiday_and_weekend_are_open_and_unknown_days_count_as_trading(box, tmp_path):
    box.head = B
    assert watcher(box, tmp_path, utc(HOLIDAY, 4, 0)).tick().action == "deployed"
    assert lw.in_session(utc(date(2026, 12, 12), 5, 0), lambda d: "closed") is False
    assert lw.in_session(utc(FRI, 5, 0), lambda d: "unknown") is True
    assert lw.in_session(utc(FRI, 5, 0), lambda d: "special") is True


def test_merges_during_the_session_coalesce_into_one_deploy(box, tmp_path):
    w = watcher(box, tmp_path, utc(FRI, 6, 0))
    box.head = B
    assert w.tick().action == "hold"
    box.head = C
    assert w.tick().action == "hold"
    w.clock["t"] = utc(FRI, 10, 10)
    d = w.tick()
    assert (d.action, d.sha) == ("deployed", C)
    assert ["git", "merge", "-q", "--ff-only", C] in box.calls
    assert len(box.releases()) == 1
    assert ["git", "diff", "--name-only", A, C] in box.calls            # verify covers both merges
    assert d.verify == [[".venv/bin/python -m signals watch --once", True]]
    assert w.tick().action == "idle"


def test_only_a_green_head_deploys(box, tmp_path):
    w = watcher(box, tmp_path, utc(FRI, 11, 0))
    box.head = B
    box.ci[B] = (1, f"CI is still in_progress for {B}")
    assert w.tick().action == "wait_ci"
    box.ci[B] = (1, f"CI has no tests.yml run for {B}")
    assert w.tick().action == "wait_ci"
    box.ci[B] = (1, f"CI is not green for {B} (failure)")
    assert w.tick().action == "skip_red_ci"
    box.ci[B] = (2, "gh api failed (no credential or no network?)")
    assert w.tick().action == "wait_ci"                                 # cannot ask GitHub: never deploy blind
    assert box.releases() == []


def test_failed_check_rolls_back_to_the_last_good_commit(box, tmp_path):
    alerts = []
    w = watcher(box, tmp_path, utc(FRI, 11, 0), alerts=alerts)
    box.head, box.check_rc, box.bad = B, 3, {B}
    d = w.tick()
    assert d.action == "rolled_back"
    assert ["git", "reset", "-q", "--keep", A] in box.calls
    assert box.live == A
    assert len(box.releases()) == 2                                     # the bad release, then the rollback's release
    assert alerts and alerts[-1][0] == "JARVIS deploy: Rolled back" and alerts[-1][2] == "high"
    assert w.tick().action == "idle"                                    # B is not tried again


def test_two_rollbacks_in_a_row_halt_until_resume(box, tmp_path):
    w = watcher(box, tmp_path, utc(FRI, 11, 0))
    box.head, box.check_rc, box.bad = B, 1, {B, C}
    w.tick()
    box.head = C
    assert "halted" in w.tick().detail
    box.head = D
    assert w.tick().action == "halted"
    assert box.live == A                                                # the box is back on the last good commit
    w.resume()
    box.check_rc = 0
    assert w.tick().action == "deployed"


def test_kill_switch_dry_run_and_running_jobs(box, tmp_path):
    box.head = B
    w = watcher(box, tmp_path, utc(FRI, 11, 0))
    assert w.tick(dry_run=True).action == "would_deploy"
    assert box.releases() == [] and not w.state_path.exists()
    w.state_dir.mkdir(parents=True, exist_ok=True)
    w.stop_path.write_text("owner says stop\n")
    assert w.tick().action == "stopped"
    w.stop_path.unlink()
    busy = watcher(box, tmp_path, utc(FRI, 11, 0), jobs=["signals-nightly (pid 123)"])
    d = busy.tick()
    assert d.action == "busy" and "signals-nightly" in d.detail
    assert box.releases() == []


def test_never_passes_live_orders_force_or_allow_no_ci(box, tmp_path, monkeypatch):
    for k in ("JARVIS_LIVE_ORDERS", "FORCE", "ALLOW_NO_CI", "FULL_TESTS"):
        monkeypatch.setenv(k, "1")
    box.head = B
    watcher(box, tmp_path, utc(FRI, 11, 0)).tick()
    for env in box.envs:
        assert not {"JARVIS_LIVE_ORDERS", "FORCE", "ALLOW_NO_CI", "FULL_TESTS"} & set(env)
    release_envs = [e for c, e in zip(box.calls, box.envs) if c[:2] == ["bash", "deploy/release.sh"]]
    assert release_envs and all(e["NO_PULL"] == "1" and e["TMPDIR"] for e in release_envs)
    src = (REPO / "deploy" / "loop_watcher.py").read_text()
    assert "JARVIS_LIVE_ORDERS=1" not in src and "FORCE=1" not in src


def test_verify_runs_only_the_commands_for_changed_paths(box, tmp_path):
    box.head = B
    box.changed = ["webapp/app.py", "webapp/static/x.js", "README.md"]
    d = watcher(box, tmp_path, utc(FRI, 11, 0)).tick()
    assert d.verify == [["systemctl --user is-active jarvis-viewer", True]]
    cmds = [c[2] for c in box.calls if c[:2] == ["bash", "-c"]]
    assert len(cmds) == 1 and cmds[0].startswith("source deploy/cron-env.sh")


def test_rollback_falls_back_to_releases_jsonl(box, tmp_path):
    w = watcher(box, tmp_path, utc(FRI, 11, 0))
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "releases.jsonl").write_text("\n".join(json.dumps({"commit": c}) for c in (A, C)) + "\nnot json\n")
    assert w.last_good_from_releases() == A
    assert w.rollback(None) is True
    assert ["git", "reset", "-q", "--keep", A] in box.calls


def test_running_jobs_reads_jobrun(tmp_path):
    from data_layer import jobrun
    path = jobrun.runs_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    recs = [{"ev": "start", "job": "nightly", "id": "1", "at": "2026-12-11T12:15:00Z", "pid": __import__("os").getpid()},
            {"ev": "start", "job": "done-job", "id": "2", "at": "2026-12-11T11:00:00Z", "pid": 1},
            {"ev": "end", "job": "done-job", "id": "2", "at": "2026-12-11T11:05:00Z", "code": 0},
            {"ev": "start", "job": "ignored", "id": "3", "at": "2026-12-11T12:00:00Z", "pid": __import__("os").getpid()}]
    path.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    found = lw.running_jobs(tmp_path, ["ignored"])
    assert len(found) == 1 and found[0].startswith("nightly (pid ")


def test_cli_stop_start_status(tmp_path, monkeypatch, capsys):
    w = lw.JarvisDeployWatcher.__new__(lw.JarvisDeployWatcher)
    lw.DeployWatcher.__init__(w, tmp_path / "loop")
    monkeypatch.setattr(lw, "JarvisDeployWatcher", lambda: w)
    assert lw.main(["stop", "maintenance"]) == 0
    assert w.stop_path.read_text().strip() == "maintenance"
    assert lw.main(["status"]) == 0
    assert '"stopped": "maintenance"' in capsys.readouterr().out
    assert lw.main(["start"]) == 0 and not w.stop_path.exists()
    assert lw.main(["resume"]) == 0


def test_a_rollback_that_does_not_heal_the_box_is_urgent(box, tmp_path):
    alerts = []
    box.head, box.check_rc = B, 2                                       # the check fails on every commit
    d = watcher(box, tmp_path, utc(FRI, 11, 0), alerts=alerts).tick()
    assert d.action == "rolled_back" and "FAILED" in d.detail
    assert alerts[-1][2] == "urgent"


# --- release folders (SCRUM-290) -----------------------------------------------------------------------------------------------------

class FakeReleases:
    """deploy/release_folders.Releases as the watcher sees it: deploy puts a commit live through its folder's release.sh."""

    def __init__(self, box, link):
        self.box, self.link = box, link
        self.deployed, self.envs, self.pruned, self.error = [], [], 0, None

    def current(self):
        return self.link / ".." / self.box.live[:12]

    def sha_of(self, folder):
        return self.box.live

    def deploy(self, sha, env=None):
        if self.error:
            raise lw.release_folders.ReleaseError(self.error)
        self.deployed.append(sha)
        self.envs.append(env)
        if self.box.release_rc == 0:
            self.box.live = sha
        return self.box.release_rc

    def prune(self, keep=5):
        self.pruned += 1
        return ["0123456789ab"]


def folder_watcher(box, tmp_path, at, jobs=()):
    link = tmp_path / "JARVIS"
    fr = FakeReleases(box, link)
    w = lw.JarvisDeployWatcher(root=tmp_path, cfg=CFG, run=box.run, now=lambda: at, day_state=lambda d: "open",
                               jobs=lambda: list(jobs), alert=lambda *a: None, releases=fr)
    return w, fr


def test_folders_deploy_while_a_job_runs_and_check_the_link(box, tmp_path, monkeypatch):
    monkeypatch.setenv("FORCE", "1")
    box.head = B
    w, fr = folder_watcher(box, tmp_path, utc(FRI, 12, 0), jobs=("signals-backfill (pid 7)",))
    d = w.tick()
    assert d.action == "deployed" and fr.deployed == [B] and fr.pruned == 1
    assert "FORCE" not in fr.envs[0] and "NO_PULL" not in fr.envs[0]
    assert box.releases() == []                                                    # never release.sh in place
    i = next(i for i, c in enumerate(box.calls) if c[0] == "bash" and c[1].endswith("postrelease_check.sh"))
    assert box.calls[i][1] == str(fr.link / "deploy" / "postrelease_check.sh") and box.envs[i]["PROD_ROOT"] == str(fr.link)
    j = next(j for j, c in enumerate(box.calls) if c[:2] == ["bash", "-c"])
    assert box.cwds[j] == fr.link                                                  # verify runs in the new release
    assert "pruned release folders: 0123456789ab" in (tmp_path / "logs/loop/watcher.log").read_text()


def test_folders_roll_back_by_deploying_the_last_good_folder(box, tmp_path):
    box.head, box.bad, box.check_rc = B, {B}, 1
    w, fr = folder_watcher(box, tmp_path, utc(FRI, 12, 0))
    d = w.tick()
    assert d.action == "rolled_back" and fr.deployed == [B, A] and box.live == A
    assert not any(c[:2] == ["git", "reset"] for c in box.calls)


def test_folders_a_refused_deploy_is_a_failed_release(box, tmp_path):
    box.head = B
    w, fr = folder_watcher(box, tmp_path, utc(FRI, 12, 0))
    fr.error = "b predates release folders"
    w.tick()
    assert "predates release folders" in (tmp_path / "logs/loop/watcher.log").read_text()
    assert box.live == A


def test_a_release_folder_is_detected_by_its_marker(tmp_path, monkeypatch):
    (tmp_path / ".release.json").write_text("{}")
    monkeypatch.setenv("JARVIS_LINK", str(tmp_path / "JARVIS"))
    monkeypatch.setenv("JARVIS_RELEASES", str(tmp_path))
    w = lw.JarvisDeployWatcher(root=tmp_path, cfg=CFG, run=Box().run, day_state=lambda d: "open", jobs=lambda: ["x"])
    assert w.releases is not None and w.releases.link == tmp_path / "JARVIS" and w.busy() == ""
    assert lw.JarvisDeployWatcher(root=tmp_path / "x", cfg=CFG, run=Box().run, jobs=lambda: ["x"]).releases is None


class FakeDeployments:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, method, path, body=None):
        if self.fail:
            raise OSError("HTTP 403")
        self.calls.append((method, path, body))
        return {"id": 9} if path.endswith("/deployments") else {}

    def live(self):
        return [(b["ref"], b["environment"]) for m, p, b in self.calls if p.endswith("/deployments")]


def test_a_deploy_and_a_rollback_are_reported_to_github_as_the_live_commit(box, tmp_path):
    """SCRUM-302: the planner reads what is live from GitHub deployments; a rollback reports the commit it went back to."""
    api = FakeDeployments()
    box.head = B
    w = lw.JarvisDeployWatcher(root=tmp_path, cfg=CFG, run=box.run, now=lambda: utc(FRI, 12, 0), day_state=lambda d: "open",
                               jobs=lambda: [], alert=lambda *a: None, deploy_api=api)
    assert w.tick().action == "deployed"
    env = CFG["plan"]["deploy_environment"]
    assert api.live() == [(B, env)]
    assert ("POST", f"repos/{lw.REPO}/deployments/9/statuses",
            {"state": "success", "description": api.calls[1][2]["description"], "auto_inactive": True}) == api.calls[1]
    box.head, box.check_rc, box.bad = C, 1, {C}
    assert w.tick().action == "rolled_back"
    assert api.live() == [(B, env), (B, env)]                                 # C never reported; B again after the rollback


def test_a_report_that_fails_never_fails_the_deploy(box, tmp_path):
    alerts = []
    box.head = B
    w = lw.JarvisDeployWatcher(root=tmp_path, cfg=CFG, run=box.run, now=lambda: utc(FRI, 12, 0), day_state=lambda d: "open",
                               jobs=lambda: [], alert=lambda *a: alerts.append(a), deploy_api=FakeDeployments(fail=True))
    assert w.tick().action == "deployed"
    assert any("Deploy not reported" in a[0] for a in alerts)


def test_without_a_token_the_report_is_one_log_line(box, tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(lw.gh, "rest", lambda *a, **k: called.append(a))
    box.head = B
    alerts = []
    w = watcher(box, tmp_path, utc(FRI, 12, 0), alerts=alerts)
    assert w.tick().action == "deployed"
    assert called == [] and not any("not reported" in a[0] for a in alerts)
    assert f"not reported to GitHub: no {lw.REPORT_TOKEN}" in (tmp_path / "logs/loop/watcher.log").read_text()


def test_the_report_token_comes_from_the_environment_or_the_live_env_file(tmp_path, monkeypatch):
    w = lw.JarvisDeployWatcher(root=tmp_path, cfg=CFG, run=Box().run, jobs=lambda: [])
    assert w.report_token() == ""
    (tmp_path / ".env").write_text(f"OTHER=1\n{lw.REPORT_TOKEN}=from-file\n")
    assert w.report_token() == "from-file"
    monkeypatch.setenv(lw.REPORT_TOKEN, "from-env")
    assert w.report_token() == "from-env"
    seen = []
    monkeypatch.setattr(lw.gh, "rest", lambda method, path, body=None, token=None: seen.append((path, token)) or {"id": 1})
    w.report(B, "deployed")
    assert seen[0] == (f"repos/{lw.REPO}/deployments", "from-env") and len(seen) == 2
