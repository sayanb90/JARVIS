"""vision-priv and setup.sh (SCRUM-262): the wrapper's verbs against stubbed jobrun, crontab, systemctl and py-spy; setup.sh's dry run against
a fake tree; release.sh's NO_PULL and its release record.  Nothing here touches a real crontab, systemd or sudo."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PRIV = REPO / "deploy/vision/priv.sh"
SETUP = REPO / "deploy/vision/setup.sh"
WEEKDAY_EVENING = "1 1100"
WEEKDAY_SESSION = "1 0500"
SATURDAY_SESSION = "6 0500"

STUB_PY = """#!/usr/bin/env bash
if [ "${1:-}" = "-" ]; then exec env PYTHONPATH="$REPO" JARVIS_ROOT="$PRIV_ROOT" "$REAL_PY" "$@"; fi
echo "py $*" >> "$CALLS"
if [ "${1:-} ${2:-}" = "-m data_layer.jobrun" ]; then
    case "${3:-}" in
        check) echo "check output"; exit "${STUB_CHECK:-0}";;
        wrap) cat "$5"; echo "# wrapped";;
        status) echo "status output"; exit 1;;
        start|stop) exit "${STUB_JOB:-0}";;
    esac
fi
exit 0
"""
STUB_CRONTAB = """#!/usr/bin/env bash
if [ "${1:-}" = "-l" ]; then [ -f "$STUB_TAB" ] && cat "$STUB_TAB" && exit 0; exit 1; fi
echo "crontab $*" >> "$CALLS"; cp "$1" "$STUB_TAB"
"""
STUB_SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $*" >> "$CALLS"
[ "${2:-}" = "is-active" ] && echo "${STUB_ACTIVE:-active}"
exit 0
"""
STUB_PYSPY = """#!/usr/bin/env bash
echo "py-spy $*" >> "$CALLS"; echo "Thread 1 (idle)"
"""
GOOD_TAB = "PATH={root}/.venv/bin:/usr/bin:/bin\nJARVIS={root}\nJARVIS_SIGNAL_STORE={root}/store\n0 1 * * * cd $JARVIS && python -m data_layer.jobrun run fx --shell 'x'\n"


def _exe(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


@pytest.fixture()
def prod(tmp_path):
    root = tmp_path / "prod"
    (root / "logs/jobs").mkdir(parents=True)
    (root / "deploy").mkdir()
    (root / "deploy/release.sh").write_text("echo released\n")
    _exe(root / ".venv/bin/python", STUB_PY)
    bins = tmp_path / "bin"
    _exe(bins / "crontab", STUB_CRONTAB)
    _exe(bins / "systemctl", STUB_SYSTEMCTL)
    pyspy = _exe(tmp_path / "py-spy", STUB_PYSPY)
    free = tmp_path / "free-jobs"
    free.write_text("# comment\ntick-stats\nfx  # inline\n")
    tab = tmp_path / "crontab.installed"
    tab.write_text(GOOD_TAB.format(root=root))
    env = {"PATH": f"{bins}:/usr/bin:/bin", "HOME": str(tmp_path), "PRIV_ROOT": str(root), "PRIV_FREE_JOBS": str(free),
           "PRIV_PYSPY": str(pyspy), "PRIV_NOW": WEEKDAY_EVENING, "PRIV_SLEEP": "0", "CALLS": str(tmp_path / "calls.log"),
           "STUB_TAB": str(tab), "REPO": str(REPO), "REAL_PY": sys.executable}
    return {"root": root, "env": env, "tmp": tmp_path, "tab": tab}


def priv(prod, *args, **env):
    r = subprocess.run(["bash", str(PRIV), *args], capture_output=True, text=True, env={**prod["env"], **env}, timeout=60)
    return r


def calls(prod) -> list[str]:
    p = Path(prod["env"]["CALLS"])
    return p.read_text().splitlines() if p.exists() else []


def actions(prod) -> list[dict]:
    return [json.loads(x) for x in (prod["root"] / "logs/vision/actions.jsonl").read_text().splitlines()]


# --- usage --------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("args", [
    [], ["shell"], ["status", "--all"], ["status", "x"], ["services", "now"], ["start"], ["start", "../etc"], ["start", "Tick"],
    ["start", "tick-stats", "--force"], ["stop", "tick-stats", "--yes"], ["restart", "engine", "--approved"], ["restart"],
    ["cron-apply", "abc", "--approved"], ["cron-plan", "--file", "/tmp/x"], ["release", "now"], ["stack", "a;b"],
    ["start", "tick-stats", "&&", "id"], ["start", "x$(id)"],
])
def test_unknown_verbs_and_arguments_exit_2(prod, args):
    r = priv(prod, *args)
    assert r.returncode == 2, (args, r.stderr)
    assert not [c for c in calls(prod) if "jobrun start" in c or "jobrun stop" in c]


def test_every_call_is_recorded(prod):
    priv(prod, "status")
    priv(prod, 'bad"verb')
    priv(prod, "start", "signals-live-nifty")
    recs = actions(prod)
    assert [(r["verb"], r["job"], r["approved"], r["code"]) for r in recs] == [
        ("status", "", "no", 0), ("invalid", "", "no", 2), ("start", "signals-live-nifty", "no", 3)]


# --- read-only verbs ----------------------------------------------------------------------------------------------------------------

def test_status_and_services(prod):
    r = priv(prod, "status", "--json")
    assert r.returncode == 0 and "py -m data_layer.jobrun status --json" in calls(prod)
    assert priv(prod, "services").returncode == 0
    assert priv(prod, "services", STUB_ACTIVE="failed").returncode == 1


def test_cron_check_passes_on_a_good_crontab(prod):
    r = priv(prod, "cron-check")
    assert r.returncode == 0, r.stdout
    assert "ok: no /home/jarvis" in r.stdout and f"ok: JARVIS={prod['root']}" in r.stdout
    assert "JARVIS_SIGNAL_STORE" in r.stdout and str(prod["root"] / "store") not in r.stdout.split("names only")[1]   # names, never values


@pytest.mark.parametrize("tab, needle", [
    ("PATH=/usr/bin\nJARVIS={root}\n", "PATH= does not name"),
    ("PATH={root}/.venv/bin\nJARVIS=/home/jarvis/JARVIS\n0 1 * * * cd /home/jarvis/JARVIS && x\n", "name /home/jarvis"),
    ("PATH={root}/.venv/bin\n", "no JARVIS= line"),
])
def test_cron_check_fails_on_drift(prod, tab, needle):
    prod["tab"].write_text(tab.format(root=prod["root"]))
    r = priv(prod, "cron-check")
    assert r.returncode == 1 and needle in r.stdout
    assert priv(prod, "cron-check", STUB_CHECK="1", STUB_TAB=str(prod["tmp"] / "none")).returncode == 1


def test_stack_takes_the_pid_from_the_open_run_only(prod):
    runs = prod["root"] / "logs/jobs/runs.jsonl"
    me = os.getpid()
    runs.write_text(json.dumps({"ev": "start", "job": "signal-backfill", "id": "a", "at": "2026-11-16T10:00:00", "pid": 999999}) + "\n"
                    + json.dumps({"ev": "end", "job": "signal-backfill", "id": "a", "at": "2026-11-16T10:30:00", "code": 0}) + "\n")
    r = priv(prod, "stack", "signal-backfill")
    assert r.returncode == 1 and "no open run" in r.stderr
    with runs.open("a") as f:
        f.write(json.dumps({"ev": "start", "job": "signal-backfill", "id": "b", "at": "2026-11-16T11:00:00", "pid": me}) + "\n")
    r = priv(prod, "stack", "signal-backfill")
    assert r.returncode == 0, r.stderr
    assert f"py-spy dump --subprocesses --pid {me}" in calls(prod)
    with runs.open("a") as f:
        f.write(json.dumps({"ev": "start", "job": "tick-stats", "id": "c", "at": "2026-11-16T11:00:00", "pid": 2 ** 22 + 7}) + "\n")
    assert "is not running" in priv(prod, "stack", "tick-stats").stderr


# --- job control --------------------------------------------------------------------------------------------------------------------

def test_free_job_outside_market_hours_needs_no_go(prod):
    r = priv(prod, "start", "tick-stats")
    assert r.returncode == 0, r.stderr
    assert "py -m data_layer.jobrun start tick-stats --by vision" in calls(prod)
    assert priv(prod, "stop", "fx", "--force").returncode == 0
    assert "py -m data_layer.jobrun stop fx --force" in calls(prod)
    assert priv(prod, "start", "tick-stats", PRIV_NOW=SATURDAY_SESSION).returncode == 0


def test_live_path_needs_the_go(prod):
    r = priv(prod, "start", "signals-live-nifty")
    assert r.returncode == 3 and "owner's go" in r.stderr
    assert not [c for c in calls(prod) if "jobrun" in c]
    assert priv(prod, "start", "signals-live-nifty", "--approved").returncode == 0
    assert "py -m data_layer.jobrun start signals-live-nifty --by vision" in calls(prod)


@pytest.mark.parametrize("verb", ["start", "stop"])
def test_any_job_control_in_market_hours_needs_the_go(prod, verb):
    assert priv(prod, verb, "tick-stats", PRIV_NOW=WEEKDAY_SESSION).returncode == 3
    assert priv(prod, verb, "tick-stats", "--approved", PRIV_NOW=WEEKDAY_SESSION).returncode == 0


@pytest.mark.parametrize("job", ["signal-backfill", "signal-repair", "signal-backfill-weekend", "signal-repair-weekend", "signals-nightly",
                                 "expired-backfill"])
def test_heavy_jobs_never_start_in_market_hours(prod, job):
    r = priv(prod, "start", job, "--approved", PRIV_NOW=WEEKDAY_SESSION)
    assert r.returncode == 3 and "never starts" in r.stderr
    assert not [c for c in calls(prod) if "jobrun start" in c]
    assert priv(prod, "stop", job, "--approved", PRIV_NOW=WEEKDAY_SESSION).returncode == 0     # stopping a runaway one is allowed
    assert priv(prod, "start", job, PRIV_NOW=WEEKDAY_EVENING).returncode == 3                   # not free: the go is still needed
    assert priv(prod, "start", job, "--approved", PRIV_NOW=WEEKDAY_EVENING).returncode == 0


def test_job_control_failure_is_passed_on(prod):
    assert priv(prod, "stop", "tick-stats", STUB_JOB="1").returncode == 1


def test_restart(prod):
    assert priv(prod, "restart", "feed").returncode == 3
    assert priv(prod, "restart", "feed", "--approved", PRIV_NOW="2 0400").returncode == 3
    assert priv(prod, "restart", "viewer", "--approved", "--market-hours", PRIV_NOW="2 0400").returncode == 0
    assert priv(prod, "restart", "feed", "--approved").returncode == 0
    assert "systemctl --user restart jarvis-feed" in calls(prod)
    assert priv(prod, "restart", "feed", "--approved", STUB_ACTIVE="failed").returncode == 1


# --- crontab ------------------------------------------------------------------------------------------------------------------------

def _plan(prod, *extra) -> tuple[str, str]:
    r = priv(prod, "cron-plan", "--approved", *extra)
    assert r.returncode == 0, r.stderr
    sha = re.search(r"sha256:\s+([0-9a-f]{64})", r.stdout).group(1)
    path = re.search(r"proposal: (\S+)", r.stdout).group(1)
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == sha
    return sha, path


def test_cron_plan_and_apply(prod):
    assert priv(prod, "cron-plan").returncode == 3
    sha, path = _plan(prod, "--template-schedules")
    assert any("jobrun wrap --file" in c and "--add-missing --template-schedules" in c for c in calls(prod))
    assert priv(prod, "cron-apply", sha).returncode == 3                              # still the owner's go
    r = priv(prod, "cron-apply", sha, "--approved")
    assert r.returncode == 0, r.stderr
    assert prod["tab"].read_text().endswith("# wrapped\n")
    assert "py -m data_layer.jobrun mark-installed --by vision-priv" in calls(prod)
    assert calls(prod)[-1] == "py -m data_layer.jobrun check"
    assert priv(prod, "cron-apply", sha, "--approved").returncode == 1                # used once


def test_cron_apply_refuses_a_wrong_hash_or_a_changed_crontab(prod):
    sha, path = _plan(prod)
    r = priv(prod, "cron-apply", "0" * 64, "--approved")
    assert r.returncode == 1 and "mismatch" in r.stderr
    prod["tab"].write_text(prod["tab"].read_text() + "# edited by hand\n")
    r = priv(prod, "cron-apply", sha, "--approved")
    assert r.returncode == 1 and "changed since cron-plan" in r.stderr
    assert not [c for c in calls(prod) if c.startswith("crontab ")]


def test_cron_apply_restores_the_backup_when_check_fails(prod):
    before = prod["tab"].read_text()
    sha, _ = _plan(prod)
    r = priv(prod, "cron-apply", sha, "--approved", STUB_CHECK="1")
    assert r.returncode == 1 and "previous crontab" in r.stderr
    assert prod["tab"].read_text() == before


def test_cron_plan_refuses_home_jarvis(prod):
    prod["tab"].write_text("JARVIS=/home/jarvis/JARVIS\n")
    r = priv(prod, "cron-plan", "--approved")
    assert r.returncode == 1 and "/home/jarvis" in r.stderr


def test_cron_apply_without_plan(prod):
    assert "run cron-plan first" in priv(prod, "cron-apply", "a" * 64, "--approved").stderr


# --- release and rollback -----------------------------------------------------------------------------------------------------------

def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@x"}).stdout.strip()


def _repo(prod) -> list[str]:
    root = prod["root"]
    _git(root, "init", "-q", "-b", "master")
    (root / ".gitignore").write_text("logs/\n.venv/\n")
    shas = []
    for i in range(2):
        (root / "deploy/release.sh").write_text(f'echo "released v{i} NO_PULL=${{NO_PULL:-0}}" > logs/ran.txt\n')
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", f"v{i}")
        shas.append(_git(root, "rev-parse", "HEAD"))
    return shas


def _wait_for(path: Path, timeout=20.0) -> str:
    import time
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if path.exists() and path.read_text().strip():
            return path.read_text()
        time.sleep(0.1)
    raise AssertionError(f"{path} never written")


def test_release_is_detached_and_refused_in_market_hours(prod):
    _repo(prod)
    assert priv(prod, "release").returncode == 3
    assert priv(prod, "release", "--approved", PRIV_NOW="5 1009").returncode == 3
    r = priv(prod, "release", "--approved")
    assert r.returncode == 0, r.stderr
    assert "released v1 NO_PULL=0" in _wait_for(prod["root"] / "logs/ran.txt")


def test_release_refuses_a_dirty_checkout(prod):
    _repo(prod)
    (prod["root"] / "deploy/release.sh").write_text("echo changed\n")
    assert "local changes" in priv(prod, "release", "--approved").stderr


def test_rollback_goes_to_the_previous_release(prod):
    v0, v1 = _repo(prod)
    assert "no earlier release" in priv(prod, "rollback", "--approved").stderr
    rel = prod["root"] / "logs/releases.jsonl"
    rel.write_text("".join(json.dumps({"at": "x", "commit": c}) + "\n" for c in (v0, v1)) + "torn{\n")
    assert priv(prod, "rollback").returncode == 3
    r = priv(prod, "rollback", "--approved")
    assert r.returncode == 0, r.stderr
    assert _git(prod["root"], "rev-parse", "HEAD") == v0
    assert "released v0 NO_PULL=1" in _wait_for(prod["root"] / "logs/ran.txt")
    assert actions(prod)[-1]["job"] == v0[:12]


def test_rollback_refuses_an_unknown_commit(prod):
    _repo(prod)
    (prod["root"] / "logs/releases.jsonl").write_text(
        json.dumps({"commit": "1" * 40}) + "\n" + json.dumps({"commit": _git(prod["root"], "rev-parse", "HEAD")}) + "\n")
    assert "not in the prod checkout" in priv(prod, "rollback", "--approved").stderr


def test_release_and_rollback_use_release_folders_when_the_checkout_is_a_link(prod):
    """SCRUM-290: with ~/JARVIS a link into ~/jarvis-releases, release deploys a new folder and rollback switches back; no reset in place."""
    _repo(prod)
    link = prod["tmp"] / "JARVIS"
    link.symlink_to(prod["root"])
    head = _git(prod["root"], "rev-parse", "HEAD")
    assert priv(prod, "release", "--approved", PRIV_ROOT=str(link), PRIV_NOW=WEEKDAY_SESSION).returncode == 3
    r = priv(prod, "release", "--approved", PRIV_ROOT=str(link))
    assert r.returncode == 0, r.stderr
    assert "release_folders.py deploy --latest started" in r.stdout
    r = priv(prod, "rollback", "--approved", PRIV_ROOT=str(link))
    assert r.returncode == 0, r.stderr
    import time
    t0 = time.monotonic()
    while time.monotonic() - t0 < 20 and sum("release_folders.py" in c for c in calls(prod)) < 2:
        time.sleep(0.1)
    assert "py deploy/release_folders.py deploy --latest" in calls(prod)
    assert "py deploy/release_folders.py rollback" in calls(prod)
    assert _git(prod["root"], "rev-parse", "HEAD") == head and not (prod["root"] / "logs/ran.txt").exists()


def test_missing_checkout_or_python(prod, tmp_path):
    assert priv(prod, "status", PRIV_ROOT=str(tmp_path / "nope")).returncode == 1
    assert priv(prod, "status", PRIV_PY=str(tmp_path / "nope")).returncode == 1


def test_sudo_drops_the_test_hooks():
    text = PRIV.read_text()
    assert 'if [ -n "${SUDO_USER:-}" ]; then\n    unset PRIV_ROOT PRIV_PY PRIV_PYSPY PRIV_FREE_JOBS PRIV_NOW' in text


# --- free jobs ----------------------------------------------------------------------------------------------------------------------

def test_free_jobs_are_crontab_jobs_and_never_the_live_path():
    import tomllib
    names = [x.split("#")[0].strip() for x in (REPO / "deploy/vision/free-jobs").read_text().splitlines()]
    names = [n for n in names if n]
    known = set(tomllib.loads((REPO / "deploy/jobs.toml").read_text())) - {"defaults"}
    assert set(names) <= known
    live = {"fo-select", "fo-feed-1", "fo-feed-2", "signals-anchors", "paper-nifty", "signal-backfill", "signal-repair", "signals-nightly",
            "expired-backfill", "research-agent", "research-campaign", "research-campaign-resume"}
    live |= {n for n in known if n.startswith("signals-live")}
    assert not set(names) & live


# --- release.sh ---------------------------------------------------------------------------------------------------------------------

def test_release_sh_no_pull_and_record():
    text = (REPO / "deploy/release.sh").read_text()
    assert 'if [ "${NO_PULL:-0}" = "1" ]; then' in text and "git pull --ff-only" in text
    assert ">> logs/releases.jsonl" in text and "$(git rev-parse HEAD)" in text


def test_release_sh_runs_with_stubs(tmp_path):
    """The whole of release.sh with stubbed python, crontab and systemctl: NO_PULL skips the pull, and the commit is recorded."""
    root = tmp_path / "r"
    (root / "deploy").mkdir(parents=True)
    for f in ("release.sh", "cron-env.sh", "crontab"):
        shutil.copy(REPO / "deploy" / f, root / "deploy" / f)
    _exe(root / ".venv/bin/python", "#!/usr/bin/env bash\necho \"py $*\" >> \"$CALLS\"\n")
    bins = tmp_path / "bin"
    tab = tmp_path / "tab"
    _exe(bins / "crontab", STUB_CRONTAB)
    _exe(bins / "systemctl", STUB_SYSTEMCTL)
    _exe(bins / "sleep", "#!/bin/sh\nexit 0\n")
    _exe(bins / "git", "#!/usr/bin/env bash\necho \"git $*\" >> \"$CALLS\"\n[ \"$1\" = rev-parse ] && echo " + "a" * 40 + "\nexit 0\n")
    env = {"PATH": f"{bins}:/usr/bin:/bin", "HOME": str(tmp_path), "CALLS": str(tmp_path / "calls"), "STUB_TAB": str(tab), "FORCE": "1",
           "NO_PULL": "1"}
    r = subprocess.run(["bash", str(root / "deploy/release.sh")], capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "NO_PULL=1: releasing the checked-out commit" in r.stdout
    assert "git pull --ff-only" not in (tmp_path / "calls").read_text()
    rec = json.loads((root / "logs/releases.jsonl").read_text().splitlines()[-1])
    assert rec["commit"] == "a" * 40 and rec["no_pull"] is True
    calls = (tmp_path / "calls").read_text()
    assert "py deploy/ci_gate.py " + "a" * 40 in calls
    assert "-m pytest -q -p no:cacheprovider -m release" in calls and rec["full_tests"] is False and rec["allow_no_ci"] is None


def _stub_release(tmp_path, python_body, **extra):
    root = tmp_path / "r"
    (root / "deploy").mkdir(parents=True)
    for f in ("release.sh", "cron-env.sh", "crontab"):
        shutil.copy(REPO / "deploy" / f, root / "deploy" / f)
    _exe(root / ".venv/bin/python", "#!/usr/bin/env bash\necho \"py $*\" >> \"$CALLS\"\n" + python_body)
    bins = tmp_path / "bin"
    _exe(bins / "crontab", STUB_CRONTAB)
    _exe(bins / "systemctl", STUB_SYSTEMCTL)
    _exe(bins / "sleep", "#!/bin/sh\nexit 0\n")
    _exe(bins / "git", "#!/usr/bin/env bash\necho \"git $*\" >> \"$CALLS\"\n[ \"$1\" = rev-parse ] && echo " + "b" * 40 + "\nexit 0\n")
    env = {"PATH": f"{bins}:/usr/bin:/bin", "HOME": str(tmp_path), "CALLS": str(tmp_path / "calls"), "STUB_TAB": str(tmp_path / "tab"),
           "FORCE": "1", "NO_PULL": "1", **extra}
    r = subprocess.run(["bash", str(root / "deploy/release.sh")], capture_output=True, text=True, env=env, timeout=120)
    return r, root, (tmp_path / "calls").read_text()


_RED_CI = 'case "$1" in deploy/ci_gate.py) echo "CI is not green"; exit 1;; esac\nexit 0\n'


def test_release_stops_before_any_change_when_ci_is_not_green(tmp_path):
    r, root, calls = _stub_release(tmp_path, _RED_CI)
    assert r.returncode == 1
    assert "STOPPED: CI is not green for " + "b" * 40 in r.stdout
    assert "pip install" not in calls and "pytest" not in calls and "envfile" not in calls
    assert not (root / "logs/releases.jsonl").exists()


def test_allow_no_ci_releases_and_records_the_reason(tmp_path):
    body = _RED_CI.replace("exit 0\n", "") + 'case "$1" in -c) exec /usr/bin/python3 "$@";; esac\nexit 0\n'
    r, root, calls = _stub_release(tmp_path, body, ALLOW_NO_CI='hotfix "quoted", CI down')
    assert r.returncode == 0, r.stdout + r.stderr
    assert "deploy/ci_gate.py" not in calls
    assert "ALLOW_NO_CI: releasing " + "b" * 40 + " without checking CI" in r.stdout
    rec = json.loads((root / "logs/releases.jsonl").read_text().splitlines()[-1])
    assert rec["allow_no_ci"] == 'hotfix "quoted", CI down'


def test_full_tests_runs_the_whole_suite(tmp_path):
    r, root, calls = _stub_release(tmp_path, "exit 0\n", FULL_TESTS="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "-m pytest -q -p no:cacheprovider\n" in calls and "-m release" not in calls
    assert "the whole suite (FULL_TESTS=1)" in r.stdout
    assert json.loads((root / "logs/releases.jsonl").read_text().splitlines()[-1])["full_tests"] is True


# --- setup.sh -----------------------------------------------------------------------------------------------------------------------

@pytest.fixture()
def tree(tmp_path):
    home = tmp_path / "home/svc"
    prod = home / "JARVIS"
    for d in ("lake/ticks/date=2026-12-01", "store/backfill", "logs/jobs"):
        (prod / d).mkdir(parents=True)
    (prod / "lake/ticks/date=2026-12-01/a.parquet").write_text("x")
    for p in prod.rglob("*"):                   # explicit modes: the count below must not depend on the runner's umask
        p.chmod(0o755 if p.is_dir() else 0o644)
    prod.chmod(0o755)
    secret = prod / "lake/ticks/date=2026-12-01/b.parquet"
    secret.write_text("x")
    secret.chmod(0o600)
    (prod / ".env").write_text("TOKEN=x")
    (prod / ".env").chmod(0o600)
    home.chmod(0o750)
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(tmp_path), "PROD": str(prod), "SVC_USER": "root", "STORE": str(prod / "store"),
           "ETC": str(tmp_path / "sys")}
    return {"prod": prod, "env": env, "tmp": tmp_path}


def setup(tree, *args, **env):
    return subprocess.run(["bash", str(SETUP), *args], capture_output=True, text=True, env={**tree["env"], **env}, timeout=120)


def test_setup_dry_run_changes_nothing_and_prints_every_command(tree):
    before = sorted(str(p) for p in tree["tmp"].rglob("*"))
    r = setup(tree)
    assert r.returncode == 0, r.stdout + r.stderr
    out, prod, sysroot = r.stdout, tree["prod"], tree["env"]["ETC"]
    assert sorted(str(p) for p in tree["tmp"].rglob("*")) == before
    assert "DRY RUN" in out and not re.search(r"^\+ ", out, re.M)
    for want in (
        f"would run: setfacl -m u:vision:--x '{prod.parent}'",
        f"find -H '{prod}/lake' -type d -exec setfacl -m u:vision:rx -m d:u:vision:rX {{}} +",
        f"setfacl -m u:vision:--- '{prod}/.env'",
        "  lake: 1 not readable by others",
        
        "loginctl enable-linger vision",
        "'MemoryMax=6G' 'MemorySwapMax=0'",
        f"'{sysroot}/usr/local/sbin/vision-priv'",
        f"sed 's#@SIGNAL_STORE@#{prod}/store#'",
        f"install -m 0644 -o root -g root '{REPO}/deploy/vision/managed-settings.json' '{sysroot}/etc/claude-code/managed-settings.json'",
        f"'{sysroot}/home/vision/.claude/settings.json.new'",       # vision's rules live in its own settings, not the box-wide file
        "vision ALL=(root) NOPASSWD: /usr/local/sbin/vision-priv",
        "visudo -cf",
        f"install -m 0644 -o root -g root '{REPO}/ops/curfew.py' '{sysroot}/usr/local/lib/vision/curfew.py'",
        "would check as vision",
    ):
        assert want in out, want
    assert f"ok: {prod}/.env is mode 600" in out
    assert "-exec setfacl -m u:vision:r " not in out                     # files other users cannot read are never granted
    assert ("apt not run" in out) or re.search(r"NEEDRESTART_SUSPEND=1 timeout 900 apt-get install -y -q .*</dev/null", out)   # 7 Dec: hung after apt


def test_setup_lists_private_and_secret_named_files_and_grants_neither(tree):
    """7 Dec 2026: two hand-made .env backups (mode 600) sat in logs/; the old step 3 would have granted vision read access to them."""
    prod = tree["prod"]
    bak = prod / "logs/env-before-1118.bak"
    bak.write_text("TOKEN=x")
    bak.chmod(0o600)
    open_secret = prod / "store/api_token.txt"
    open_secret.write_text("x")
    open_secret.chmod(0o644)
    (prod / "store/backfill/state.json").write_text("{}")
    (prod / "store/backfill/state.json").chmod(0o644)
    out = setup(tree).stdout
    assert f"WARNING: not granted (other users cannot read it; move it out of logs or chmod o+r if it holds no secret): 600 " in out
    assert str(bak) in out and str(prod / "lake/ticks/date=2026-12-01/b.parquet") in out
    assert f"WARNING: readable by every user and named like a secret, check it: 644 " in out and str(open_secret) in out
    assert "state.json" not in "".join(l for l in out.splitlines() if l.startswith("WARNING"))
    assert "  logs: 1 not readable by others" in out
    assert "-exec setfacl -m u:vision:r " not in out


def test_setup_finds_follow_the_lake_store_and_logs_links(tree):
    """SCRUM-427: with release folders lake/, store/ and logs/ are links into shared/; a find that stops at the link sees nothing."""
    prod = tree["prod"]
    shared = prod.parent / "shared"
    shared.mkdir()
    for d in ("lake", "store", "logs"):
        (prod / d).rename(shared / d)
        (prod / d).symlink_to(shared / d)
    open_secret = prod / "store/api_token.txt"
    open_secret.write_text("x")
    open_secret.chmod(0o644)

    out = setup(tree).stdout
    assert "  lake: 1 not readable by others, 3 directories" in out
    assert str(prod / "lake/ticks/date=2026-12-01/b.parquet") in out                      # listed as private
    assert f"check it: 644 " in out and str(open_secret) in out

    # the access step, run as printed, with a setfacl that only records what it is given
    calls_file = tree["tmp"] / "setfacl.calls"
    _exe(tree["tmp"] / "bin/setfacl", f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" >> '{calls_file}'\n")
    path = f"{tree['tmp'] / 'bin'}:{tree['env']['PATH']}"
    steps = [l.removeprefix("would run: ") for l in out.splitlines() if l.startswith("would run: ") and " -type d -exec setfacl " in l]
    assert len(steps) == 3
    for step in steps:
        subprocess.run(["bash", "-c", step], check=True, env={**tree["env"], "PATH": path}, timeout=60)
    granted = calls_file.read_text().splitlines()
    for d in ("lake", "lake/ticks/date=2026-12-01", "store/backfill", "logs/jobs"):
        assert str(prod / d) in granted, d

    # the parquet self-check runs only with --apply (root), so its line is run on its own
    line = next(l.strip() for l in SETUP.read_text().splitlines() if l.strip().startswith("SAMPLE=$("))
    r = subprocess.run(["bash", "-c", f'{line}\nprintf %s "$SAMPLE"'], capture_output=True, text=True, env=tree["env"], timeout=60)
    assert r.stdout.endswith(".parquet"), r.stdout


def test_setup_never_changes_owner_or_mode_of_prod_files():
    for line in SETUP.read_text().splitlines():
        code = line.lstrip()
        if code.startswith("#") or re.search(r'\b(say|warn) "', code):          # comments and advice printed to the owner
            continue
        for m in re.finditer(r"\b(chown|chmod|chgrp)\s+(-\w+\s+)*\S+\s+'?([^'\s]+)", code):
            assert not re.match(r"\$\{?(PROD|SVC_HOME|ENVF|STORE)\b", m.group(3)), line


def test_setup_remove_prints_the_acl_rollback(tree):
    r = setup(tree, "--remove")
    assert r.returncode == 0
    prod = tree["prod"]
    for d in ("lake", "store", "logs"):
        assert f"setfacl -R -x u:vision '{prod}/{d}'" in r.stdout
        assert f"setfacl -R -k '{prod}/{d}'" in r.stdout
    assert "userdel" in r.stdout and not re.search(r"^\+ ", r.stdout, re.M)


def test_setup_refusals(tree, tmp_path):
    assert setup(tree, "--bogus").returncode == 2
    if os.geteuid() == 0:
        r = setup(tree, "--apply", SETUP_NOW=WEEKDAY_SESSION)
        assert r.returncode == 1 and "market session" in r.stdout
    else:
        assert "needs root" in setup(tree, "--apply").stdout
    assert "no checkout" in setup(tree, PROD=str(tmp_path / "nope")).stdout


def test_setup_warns_on_an_open_env_and_home(tree):
    (tree["prod"] / ".env").chmod(0o644)
    tree["prod"].parent.chmod(0o755)
    out = setup(tree).stdout
    assert "chmod 600" in out and "lets every user in" in out


def test_shellcheck_clean():
    sc = shutil.which("shellcheck")
    if sc is None:
        pytest.skip("shellcheck not installed (CI installs it)")
    r = subprocess.run([sc, "-S", "warning", str(PRIV), str(SETUP), str(REPO / "deploy/release.sh"), str(REPO / "deploy/postrelease_check.sh")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
