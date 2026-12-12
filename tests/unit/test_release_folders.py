"""deploy/release_folders.py (SCRUM-290): release folders with an atomic switch of ~/JARVIS, on real git repositories in a temp dir."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time as _time
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("release_folders", REPO / "deploy" / "release_folders.py")
rf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rf)

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
SAT_NOON = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)      # outside any session
# A release.sh of the release-folder era: it records how it was started, then switches the link the way the real one does (step 2b)
RELEASE_SH = """#!/usr/bin/env bash
echo "$(pwd -P) link=$RELEASE_LINK no_pull=$NO_PULL force=${FORCE:-} live=${JARVIS_LIVE_ORDERS:-}" >> logs/ran.txt
[ "${STUB_RC:-0}" = 0 ] || exit "$STUB_RC"
"$REAL_PY" "$RF" switch "$(pwd -P)" --link "$RELEASE_LINK"
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


def commit(root: Path, version: str, release_sh: str = RELEASE_SH) -> str:
    (root / "mod.py").write_text(f'VERSION = "{version}"\n')
    (root / "deploy").mkdir(exist_ok=True)
    (root / "deploy/release.sh").write_text(release_sh)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", version)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture()
def box(tmp_path):
    """~/JARVIS as it is on the VPS today: a checkout with its state inside, at commit A; B and C are newer commits."""
    home = tmp_path / "h"
    link = home / "JARVIS"
    link.mkdir(parents=True)
    git(link, "init", "-q", "-b", "master")
    (link / ".gitignore").write_text("logs/\nlake/\n.env\ndata/NSE.json*\n__pycache__/\n")
    (link / "data/ohlc").mkdir(parents=True)
    (link / "data/ohlc/.gitkeep").write_text("")
    a = commit(link, "A")
    b = commit(link, "B")
    c = commit(link, "C")
    git(link, "checkout", "-q", a)
    (link / "logs").mkdir()
    (link / "logs/old.log").write_text("old\n")
    (link / "lake/day=1").mkdir(parents=True)
    (link / "lake/day=1/x.parquet").write_text("ticks")
    (link / ".env").write_text("K=1\n")
    (link / "data/ohlc/ohlc_in.csv").write_text("o,h,l,c\n")
    (link / "data/NSE.json").write_text("{}")
    (link / "__pycache__").mkdir()
    proc = tmp_path / "proc"
    proc.mkdir()
    r = rf.Releases(home / "jarvis-releases", link, now=lambda: SAT_NOON, proc=proc)
    env = {**os.environ, "REAL_PY": sys.executable, "RF": str(REPO / "deploy/release_folders.py"),
           "JARVIS_RELEASES": str(r.base), "JARVIS_LINK": str(link)}
    return {"r": r, "link": link, "A": a, "B": b, "C": c, "proc": proc, "env": env}


def migrated(box):
    box["r"].migrate(apply=True, say=lambda s: None)
    return box["r"]


def fake_process_in(box, folder: Path, pid: str = "4242") -> None:
    (box["proc"] / pid).mkdir()
    os.symlink(folder, box["proc"] / pid / "cwd")


# ------------------------------------------------------------------------------------------------------------------ migrate

def test_migrate_dry_run_lists_the_state_and_changes_nothing(box):
    lines = []
    box["r"].migrate(apply=False, say=lines.append)
    assert "shared paths (5): .env, data/NSE.json, data/ohlc, lake, logs" in lines[0]
    assert lines[-1].startswith("dry run")
    assert box["link"].is_dir() and not box["link"].is_symlink() and not box["r"].base.exists()


def test_migrate_moves_the_state_once_and_links_it(box):
    r = migrated(box)
    link, a = box["link"], box["A"]
    assert link.is_symlink() and r.current() == (r.base / a[:12]).resolve()
    assert (link / "lake/day=1/x.parquet").read_text() == "ticks"                  # same path as before, through the links
    assert (r.shared / "lake/day=1/x.parquet").read_text() == "ticks"              # one copy, in shared/
    assert (link / "data/ohlc/ohlc_in.csv").read_text() == "o,h,l,c\n" and (link / ".env").read_text() == "K=1\n"
    assert (r.repo / ".git").is_dir() and not (r.repo / "lake").exists()
    assert git(link, "status", "--porcelain", "--untracked-files=no") == ""         # the tracked .gitkeep under a link is hidden
    assert r.strays() == []
    assert json.loads((r.base / "shared.json").read_text())["paths"] == [".env", "data/NSE.json", "data/ohlc", "lake", "logs"]


def test_migrate_refusals(box, tmp_path):
    r = box["r"]
    fake_process_in(box, box["link"])
    with pytest.raises(rf.ReleaseError, match="processes are running"):
        r.migrate(apply=True, say=lambda s: None)
    assert box["link"].is_dir() and not box["link"].is_symlink()
    shutil.rmtree(box["proc"] / "4242")
    open_market = rf.Releases(r.base, r.link, now=lambda: datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc), proc=box["proc"])
    with pytest.raises(rf.ReleaseError, match="market is open"):
        open_market.migrate(apply=True, say=lambda s: None)
    (box["link"] / "mod.py").write_text("edited")
    with pytest.raises(rf.ReleaseError, match="local changes"):
        r.migrate_plan()
    git(box["link"], "checkout", "--", "mod.py")
    r.base.mkdir()
    (r.base / "something").write_text("x")
    with pytest.raises(rf.ReleaseError, match="not empty"):
        r.migrate_plan()
    with pytest.raises(rf.ReleaseError, match="not a git checkout"):
        rf.Releases(tmp_path / "b2", tmp_path).migrate_plan()


def test_undo_gives_the_checkout_back(box):
    r = migrated(box)
    r.prepare(box["B"])
    r.undo(apply=True, say=lambda s: None)
    link = box["link"]
    assert link.is_dir() and not link.is_symlink() and (link / ".git").is_dir()
    assert (link / "lake/day=1/x.parquet").read_text() == "ticks" and (link / "data/ohlc/.gitkeep").exists()
    assert git(link, "rev-parse", "HEAD") == box["A"] and git(link, "worktree", "list").count("\n") == 0
    assert not r.base.exists()


# ------------------------------------------------------------------------------------------------------------------ switch

def test_switch_is_one_rename_of_a_symlink_and_rollback_restores_the_previous_target(box, monkeypatch):
    r = migrated(box)
    fa, fb = r.current(), r.prepare(box["B"])
    renames = []
    real_replace = os.replace
    monkeypatch.setattr(rf.os, "replace", lambda s, d: (renames.append((Path(s), Path(d), os.readlink(s))), real_replace(s, d)))
    rec = r.switch(fb)
    assert renames == [(r.link.with_name(".JARVIS.switch-%d" % os.getpid()), r.link, str(fb))]
    assert rec["from"] == fa.name and rec["to"] == fb.name and r.current() == fb
    assert (box["link"] / "mod.py").read_text() == 'VERSION = "B"\n'
    assert r.previous() == fa
    monkeypatch.setattr(rf.os, "replace", real_replace)
    assert r.rollback(env=box["env"]) == 0                                        # deploys A again: its release.sh switches back
    assert r.current() == fa and (box["link"] / "mod.py").read_text() == 'VERSION = "A"\n'


# A lookup that races the rename may fail; how many tries in a row a read gets before that counts as the link being missing
READ_TRIES = 3


def switch_while_reading(box, r, fa, fb, switches=200):
    """Switch the link back and forth while a thread reads mod.py through it: (contents seen, lookup races, failed reads)."""
    seen, races, errors, stop = set(), [], [], threading.Event()

    def read():
        while not stop.is_set():
            for attempt in range(READ_TRIES):
                try:
                    seen.add((box["link"] / "mod.py").read_text())
                    break
                except FileNotFoundError as e:
                    races.append(e)
                    if attempt == READ_TRIES - 1:
                        errors.append(e)
                except OSError as e:
                    errors.append(e)
                    break

    t = threading.Thread(target=read)
    t.start()
    try:
        for i in range(switches):
            to = fb if i % 2 == 0 else fa
            r.switch(to)
            assert r.current() == to
    finally:
        stop.set()
        t.join()
    return seen, races, errors


def test_the_link_always_names_a_whole_release_while_switching(box):
    """Every read through the link while it is switched gets one whole release, A or B: never a mix, an empty file or a gap.

    rename(2) makes the swap atomic for the name (test_switch_is_one_rename_of_a_symlink_... pins that the switch is one
    os.replace). It does not make every path lookup through the name atomic: Linux may fail a lookup that races the
    rename with ENOENT, and no Unix promises otherwise (SCRUM-329: the VPS's 7.0 kernel did it 2 times in 200 switches on
    12 Dec 2026 and stopped a release). So a FileNotFoundError is tolerated when the read straight after it works; any
    other error, a link missing for READ_TRIES reads in a row, or the wrong content fails.
    """
    r = migrated(box)
    seen, races, errors = switch_while_reading(box, r, r.current(), r.prepare(box["B"]))
    assert errors == [], f"{len(races)} lookup race(s); {len(errors)} read(s) failed for good: {errors[:3]}"
    assert seen and seen <= {'VERSION = "A"\n', 'VERSION = "B"\n'}


def test_a_lookup_that_races_the_rename_is_retried_not_failed(box, monkeypatch):
    """What the VPS kernel did on 12 Dec 2026, made to happen here: a read fails with ENOENT once now and then."""
    r = migrated(box)
    fa, fb = r.current(), r.prepare(box["B"])
    real, calls = Path.read_text, []

    def racy(self, *a, **k):
        calls.append(self)
        if self.name == "mod.py" and len(calls) % 7 == 0:
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", racy)
    seen, races, errors = switch_while_reading(box, r, fa, fb, switches=50)
    assert races and errors == [] and seen <= {'VERSION = "A"\n', 'VERSION = "B"\n'}


def test_the_switch_test_catches_a_link_that_goes_missing(box, monkeypatch):
    """The tolerance above covers a lookup race only: a switch that removes the link before putting the new one in fails."""
    r = migrated(box)
    fa, fb = r.current(), r.prepare(box["B"])

    def unlink_then_rename(src, dst):
        os.unlink(dst)
        _time.sleep(0.02)                            # far longer than READ_TRIES back-to-back reads take
        os.rename(src, dst)

    monkeypatch.setattr(rf.os, "replace", unlink_then_rename)
    seen, races, errors = switch_while_reading(box, r, fa, fb, switches=20)
    assert errors and all(isinstance(e, FileNotFoundError) for e in errors)


def test_a_process_started_in_the_old_folder_keeps_its_code(box, tmp_path):
    r = migrated(box)
    go, ready = tmp_path / "go", tmp_path / "ready"
    code = ("import os, sys, time\nsys.path.insert(0, os.getcwd())\nopen(sys.argv[1], 'w').close()\n"
            "while not os.path.exists(sys.argv[2]): time.sleep(0.02)\nimport mod\nprint(mod.VERSION)\n")
    p = subprocess.Popen([sys.executable, "-c", code, str(ready), str(go)], cwd=str(box["link"]), stdout=subprocess.PIPE, text=True)
    t0 = _time.monotonic()
    while not ready.exists():
        assert _time.monotonic() - t0 < 20 and p.poll() is None
        _time.sleep(0.02)
    r.switch(r.prepare(box["B"]))                                                 # the deploy lands while the job runs
    go.write_text("")
    assert p.communicate(timeout=20)[0].strip() == "A"                            # it imports from the folder it started in
    fresh = subprocess.run([sys.executable, "-c", "import mod; print(mod.VERSION)"], cwd=str(box["link"]), capture_output=True, text=True)
    assert fresh.stdout.strip() == "B"                                            # a job started after the switch gets the new code


# ------------------------------------------------------------------------------------------------------------------ deploy

def test_deploy_runs_the_new_folders_release_sh_with_the_link(box):
    r = migrated(box)
    env = {**box["env"], "FORCE": "1", "JARVIS_LIVE_ORDERS": "1"}
    assert r.deploy(box["B"], env=env) == 0
    fb = r.base / box["B"][:12]
    line = (box["link"] / "logs/ran.txt").read_text().splitlines()[-1]
    assert line == f"{fb.resolve()} link={box['link']} no_pull=1 force= live="          # banned settings never reach release.sh
    assert r.current() == fb.resolve()
    assert (r.shared / "logs/ran.txt").exists()                                   # the log is the shared one


def test_a_failed_release_never_switches(box):
    r = migrated(box)
    fa = r.current()
    assert r.deploy(box["B"], env={**box["env"], "STUB_RC": "1"}) == 1
    assert r.current() == fa


def test_deploy_refuses_a_commit_from_before_release_folders(box):
    link = box["link"]
    git(link, "checkout", "-q", "master")
    old = commit(link, "OLD", release_sh="git pull --ff-only\n")
    git(link, "checkout", "-q", box["A"])
    r = migrated(box)
    with pytest.raises(rf.ReleaseError, match="predates release folders"):
        r.deploy(old, env=box["env"])
    assert r.current() == (r.base / box["A"][:12]).resolve()


def test_prepare_is_idempotent_and_checks_the_folder(box):
    r = migrated(box)
    fb = r.prepare(box["B"])
    assert r.prepare(box["B"][:7]) == fb
    os.unlink(fb / "lake")
    with pytest.raises(rf.ReleaseError, match="lake is not the link"):
        r.prepare(box["B"])


# ------------------------------------------------------------------------------------------------------------------ strays

def test_strays_are_moved_into_shared_and_linked_into_the_next_release(box):
    r = migrated(box)
    fa = r.current()
    (box["link"] / "data/NSE.json.2").write_text("new cache")
    (box["link"] / "newdir").mkdir()
    (box["link"] / "newdir/x").write_text("x")
    (box["link"] / "__pycache__").mkdir()                                         # caches are never shared
    (box["link"] / "__pycache__/m.pyc").write_bytes(b"")
    assert r.strays() == ["data/NSE.json.2", "newdir"]
    with open(box["link"] / "data/NSE.json.2", "a") as writer:                    # a job is writing it during the deploy
        fb = r.prepare(box["B"])
        writer.write(" more")
    assert (fa / "data/NSE.json.2").is_symlink() and (fb / "data/NSE.json.2").is_symlink()
    assert (r.shared / "data/NSE.json.2").read_text() == "new cache more"
    assert (fb / "newdir/x").read_text() == "x" and r.strays(fa) == [] and r.strays(fb) == []
    assert {"data/NSE.json.2", "newdir"} <= set(r.shared_paths())


def test_a_stray_never_overwrites_shared_data(box):
    r = migrated(box)
    (r.shared / "newdir").mkdir()
    (box["link"] / "newdir").mkdir()
    (box["link"] / "newdir/x").write_text("x")
    with pytest.raises(rf.ReleaseError, match="shared/newdir exists already"):
        r.prepare(box["B"])


# ------------------------------------------------------------------------------------------------------------------ prune

def test_prune_keeps_the_current_the_previous_and_busy_folders(box):
    r = migrated(box)
    fa = r.current()
    fb = r.prepare(box["B"])
    r.switch(fb)
    fc = r.prepare(box["C"])
    r.switch(fc)                                                                  # current C, previous B, A is old
    fake_process_in(box, fa / "data")
    assert r.prune(keep=0) == []                                                  # a job still runs in A
    shutil.rmtree(box["proc"] / "4242")
    assert r.prune(keep=0) == [fa.name]
    assert not fa.exists() and fb.exists() and fc.exists()
    assert (r.shared / "lake/day=1/x.parquet").read_text() == "ticks"             # removing a folder never touches shared/
    assert (box["link"] / "lake/day=1/x.parquet").read_text() == "ticks"


def test_status_and_strays_cli(box, monkeypatch, capsys):
    migrated(box)
    monkeypatch.setenv("JARVIS_RELEASES", str(box["r"].base))
    monkeypatch.setenv("JARVIS_LINK", str(box["link"]))
    assert rf.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["current"] == box["A"][:12]
    assert rf.main(["strays"]) == 0
    (box["link"] / "stray.txt").write_text("x")
    assert rf.main(["strays"]) == 1 and "stray.txt" in capsys.readouterr().out
    assert rf.main(["switch", "/nonexistent"]) == 1


# ------------------------------------------------------------------------------------------------------------------ release.sh

STUB_CRONTAB = """#!/usr/bin/env bash
if [ "${1:-}" = "-l" ]; then [ -f "$STUB_TAB" ] && cat "$STUB_TAB" && exit 0; exit 1; fi
echo "crontab $*" >> "$CALLS"; cp "$1" "$STUB_TAB"
"""
STUB_SYSTEMCTL = '#!/usr/bin/env bash\necho "systemctl $*" >> "$CALLS"\n[ "${2:-}" = "is-active" ] && echo active\nexit 0\n'


def _exe(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def run_release_sh(tmp_path, marker=True, **extra):
    root = tmp_path / "rel"
    (root / "deploy").mkdir(parents=True)
    for f in ("release.sh", "cron-env.sh", "crontab"):
        shutil.copy(REPO / "deploy" / f, root / "deploy" / f)
    if marker:
        (root / ".release.json").write_text("{}")
    _exe(root / ".venv/bin/python", '#!/usr/bin/env bash\necho "py $*" >> "$CALLS"\nexit 0\n')
    bins = tmp_path / "bin"
    _exe(bins / "crontab", STUB_CRONTAB)
    _exe(bins / "systemctl", STUB_SYSTEMCTL)
    _exe(bins / "sleep", "#!/bin/sh\nexit 0\n")
    _exe(bins / "git", '#!/usr/bin/env bash\necho "git $*" >> "$CALLS"\n[ "$1" = rev-parse ] && echo ' + "e" * 40 + "\nexit 0\n")
    env = {"PATH": f"{bins}:/usr/bin:/bin", "HOME": str(tmp_path), "CALLS": str(tmp_path / "calls"), "STUB_TAB": str(tmp_path / "tab"),
           "FORCE": "1", **extra}
    r = subprocess.run(["bash", str(root / "deploy/release.sh")], capture_output=True, text=True, env=env, timeout=120)
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    return r, root, calls


def test_release_sh_switches_after_the_tests_and_renders_the_crontab_for_the_link(tmp_path):
    r, root, calls = run_release_sh(tmp_path, RELEASE_LINK="/home/tradestone/JARVIS", NO_PULL="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "git pull" not in calls
    order = [line for line in calls.splitlines() if "pytest" in line or "release_folders.py" in line or "envfile" in line]
    assert order[0].endswith("-m pytest -q -p no:cacheprovider -m release")
    assert order[1] == f"py deploy/release_folders.py switch {root.resolve()} --link /home/tradestone/JARVIS"
    assert "envfile" in order[2]
    tab = (tmp_path / "tab").read_text()
    assert "JARVIS=/home/tradestone/JARVIS\n" in tab and "PATH=/home/tradestone/JARVIS/.venv/bin" in tab
    assert tab.count("/home/jarvis") == 0 and str(root) not in tab
    rec = json.loads((root / "logs/releases.jsonl").read_text().splitlines()[-1])
    assert rec["commit"] == "e" * 40 and rec["dir"] == str(root.resolve())


def test_release_sh_stops_in_a_release_folder_without_the_link(tmp_path):
    r, root, calls = run_release_sh(tmp_path, NO_PULL="1")
    assert r.returncode == 1 and "STOPPED: this is a release folder" in r.stdout
    assert calls == ""


def test_release_sh_in_place_is_unchanged(tmp_path):
    r, root, calls = run_release_sh(tmp_path, marker=False, NO_PULL="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "release_folders.py" not in calls
    assert f"JARVIS={root}\n" in (tmp_path / "tab").read_text()
