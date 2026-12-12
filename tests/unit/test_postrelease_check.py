"""deploy/postrelease_check.sh (SCRUM-265) with stubbed vision-priv and python: the exit code is the number of failed checks."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy/postrelease_check.sh"
GOOD_LOG = "=== 5. restart ===\nok\n=== done ===\nfinished\n"


def _exe(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


@pytest.fixture()
def box(tmp_path):
    prod = tmp_path / "prod"
    (prod / "logs/jobs").mkdir(parents=True)
    (prod / "logs/release-20261207.log").write_text(GOOD_LOG)
    (prod / "logs/release-20261201.log").write_text("STOPPED: old\n")
    (prod / "logs/release-launch-20261207-1.log").write_text("STOPPED: not a release log\n")
    (prod / "logs/jobs/installed.json").write_text(json.dumps({"at": "2026-12-07T11:02:03", "by": "release.sh"}))
    priv = _exe(tmp_path / "priv", '#!/usr/bin/env bash\necho "priv $1 output"\nexit "${STUB_PRIV_CODE:-0}"\n')
    py = _exe(tmp_path / "py", '#!/usr/bin/env bash\nif [ "$1" = -m ]; then echo "FAIL  live      engines"; echo "            eng: lost";'
                               ' exit "${STUB_DOCTOR:-0}"; fi\nexec "$REAL_PY" "$@"\n')
    env = {"PATH": "/usr/bin:/bin", "PROD_ROOT": str(prod), "PRIV": str(priv), "PY": str(py), "TODAY": "2026-12-07",
           "REAL_PY": sys.executable}
    return {"prod": prod, "env": env}


def check(box, *args, **env):
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env={**box["env"], **env}, timeout=60)


def test_all_pass(box):
    r = check(box)
    assert r.returncode == 0, r.stdout
    assert "release-20261207.log: reached '=== done ==='" in r.stdout
    assert "priv cron-check output" in r.stdout and r.stdout.rstrip().endswith("all passed")


def test_each_failure_counts_once(box):
    assert check(box, STUB_PRIV_CODE="1").returncode == 2                          # cron-check and services
    r = check(box, STUB_DOCTOR="1")
    assert r.returncode == 1 and "eng: lost" in r.stdout
    assert check(box, STUB_DOCTOR="2").returncode == 0                              # warnings are shown, not counted
    assert check(box, TODAY="2026-12-08").returncode == 1
    (box["prod"] / "logs/jobs/installed.json").unlink()
    r = check(box, STUB_PRIV_CODE="3", STUB_DOCTOR="1")
    assert r.returncode == 4 and "4 check(s) failed" in r.stdout


@pytest.mark.parametrize("log, needle", [
    ("=== 2. tests ===\nSTOPPED: tests failed: nothing was changed on the server\n", "STOPPED: tests failed"),
    ("=== 2. tests ===\n....\n", "last step is '=== 2. tests ==='"),
])
def test_unfinished_release(box, log, needle):
    p = box["prod"] / "logs/release-20261207.log"
    p.write_text(log)
    r = check(box, str(p))
    assert r.returncode == 1 and needle in r.stdout


STARTED = "release started 2026-12-07 {}:00:00 UTC\nserver: 4 CPUs\n"
STOPPED_RUN = STARTED.format("17") + "\n=== 0b. CI on this commit ===\n\n=== 2. tests ===\n\nSTOPPED: tests failed: nothing was changed on the server\n"
DONE_RUN = STARTED.format("18") + "\n=== 5. restart ===\nok\n\n=== done ===\nfinished\n"
REFUSED = "\nSTOPPED: the market is open (04:00 UTC); restarting the feed now would lose ticks.\n"


@pytest.mark.parametrize("log, code, needle", [
    (STOPPED_RUN + DONE_RUN, 0, "reached '=== done ==='"),                     # 12 Dec 2026: the rollback after a stopped release
    (DONE_RUN + STOPPED_RUN, 1, "STOPPED: tests failed"),
    (DONE_RUN + REFUSED, 1, "STOPPED: the market is open"),                   # refused before "release started": still the latest
    (DONE_RUN + STARTED.format("19") + "\n=== 2. tests ===\n", 1, "last step is '=== 2. tests ==='"),
    ("STOPPED: old attempt\n" + GOOD_LOG, 1, "STOPPED: old attempt"),          # no "release started" line: the whole file, as before
])
def test_only_the_latest_attempt_of_the_day_counts(box, log, code, needle):
    p = box["prod"] / "logs/release-20261207.log"
    p.write_text(log)
    r = check(box, str(p))
    assert r.returncode == code, r.stdout
    assert needle in r.stdout


def test_no_release_log(box, tmp_path):
    for p in (box["prod"] / "logs").glob("release-*.log"):
        p.unlink()
    r = check(box)
    assert r.returncode == 1 and "none found" in r.stdout
    assert check(box, str(tmp_path / "absent.log")).returncode == 1


def test_prod_root_may_be_the_release_folder_link(box, tmp_path):
    """SCRUM-290: ~/JARVIS is a link to the current release folder; the check reads the same logs through it."""
    link = tmp_path / "JARVIS"
    link.symlink_to(box["prod"])
    r = check(box, PROD_ROOT=str(link))
    assert r.returncode == 0, r.stdout
    assert f"release log {link}/logs/release-20261207.log: reached '=== done ==='" in r.stdout
