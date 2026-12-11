"""JARVIS's agent loop config (SCRUM-288): the zone list on the real tree, CODEOWNERS in step with it, the vendored copy intact."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LOOP = REPO / ".devkit" / "loop"
sys.path.insert(0, str(LOOP))

from devkit_loop import config, vendorcheck, zones  # noqa: E402


@pytest.fixture(scope="module")
def cfg():
    return config.load(REPO / ".devkit" / "loop.toml", LOOP / "base.toml")


@pytest.fixture(scope="module")
def tracked():
    out = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True)
    files = [f for f in out.stdout.splitlines() if f]
    assert out.returncode == 0 and files, "the zone tests run from a git checkout (CI and the VPS always do)"
    return files


def test_config_extends_the_vendored_base(cfg):
    assert cfg["extends"] == "dev-kit:loop/base.toml@v1"
    assert cfg["zones"]["default"] == "red"
    assert cfg["review"]["max_rounds"] == 10
    assert cfg["project"]["base_branch"] == "master"
    assert cfg["deploy"]["trigger"] == "on_merge"
    assert cfg["deploy"]["max_consecutive_rollbacks"] == 2


@pytest.mark.parametrize("path", [
    "data_layer/upstox/feed.py", "data_layer/upstox/backfill.py", "data_layer/lake.py", "data_layer/lake_cleanup.py",
    "data_layer/tick_store.py", "data/fo_watchlist.csv", "trading/execution.py", "trading/live.py", "trading/limits.toml",
    "deploy/release.sh", "deploy/ci_gate.py", "deploy/crontab", "deploy/loop_watcher.py", "deploy/vision/guard.py",
    ".github/workflows/tests.yml", ".github/workflows/loop.yml", ".github/CODEOWNERS", ".devkit/loop.toml",
    ".devkit/loop/devkit_loop/zones.py", "AGENTS.md", "CLAUDE.md", "requirements.lock", "pytest.ini", "tests/conftest.py",
    "tests/release_set.py", "scheduler.py", "some_new_folder/x.py",
])
def test_red(cfg, path):
    assert zones.classify(path, cfg["zones"]).zone == "red", path


@pytest.mark.parametrize("path", [
    "signals/engine/state.py", "research/agent/__init__.py", "backtester/engine.py", "analytics/x.py", "ops/doctor.py",
    "webapp/app.py", "paper/x.py", "trading/paper.py", "trading/strategy.py", "tests/unit/test_engine.py",
    "data_layer/jobrun.py", "data_layer/health.py", "data_layer/cron_check.py", "README.md",
])
def test_green(cfg, path):
    assert zones.classify(path, cfg["zones"]).zone == "green", path


def test_every_tracked_file_gets_a_zone(cfg, tracked):
    verdicts = zones.classify_all(tracked, cfg["zones"])
    assert len(verdicts) == len(tracked)
    assert {v.zone for v in verdicts} == {"red", "green"}
    # the whole of data_layer is red except the three readers
    green_dl = sorted(v.path for v in verdicts if v.path.startswith("data_layer/") and v.zone == "green")
    assert green_dl == ["data_layer/cron_check.py", "data_layer/health.py", "data_layer/jobrun.py"]


def _codeowners_owned(path: str, rules: list[tuple[str, list[str]]]) -> bool:
    owned = False
    for pattern, owners in rules:                     # the last matching line wins
        if pattern == "*":
            hit = True
        elif pattern.endswith("/"):
            hit = path.startswith(pattern.lstrip("/"))
        else:
            p = pattern.lstrip("/")
            hit = path == p or path.startswith(p + "/")
        if hit:
            owned = bool(owners)
    return owned


def test_codeowners_agrees_with_the_zones_on_every_tracked_file(cfg, tracked):
    rules = []
    for line in (REPO / ".github" / "CODEOWNERS").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            pattern, *owners = line.split()
            rules.append((pattern, owners))
            assert not owners or owners == ["@" + cfg["project"]["owners"][0]], line
    disagree = [f for f in tracked if _codeowners_owned(f, rules) != (zones.classify(f, cfg["zones"]).zone == "red")]
    assert disagree == []
    for path in ("some_new_folder/x.py", "deploy/loop_watcher.py", "tests/conftest.py"):
        assert _codeowners_owned(path, rules)
    for path in ("signals/x.py", "data_layer/jobrun.py", "trading/paper.py"):
        assert not _codeowners_owned(path, rules)


def test_vendored_loop_is_unchanged():
    assert vendorcheck.problems(LOOP) == []


def test_loop_workflow_pins_dev_kit_and_keeps_tests_untouched():
    text = (REPO / ".github" / "workflows" / "loop.yml").read_text()
    for name in ("loop-pathguard.yml", "loop-integrity.yml", "loop-review.yml"):
        line = next(ln for ln in text.splitlines() if name in ln)
        ref = line.rsplit("@", 1)[1].strip()
        assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), line     # a pinned commit, not a branch
    tests = (REPO / ".github" / "workflows" / "tests.yml").read_text()
    assert "--cov-fail-under=90" in tests


def test_dispatcher_and_author_workflows_are_pinned_and_dormant_until_the_owner_turns_them_on():
    """SCRUM-292: both pinned to one dev-kit commit; the schedule does nothing until LOOP_AUTHORS=on; the author only follows up on
    its own loop/ branches; the run-name keeps the form the dispatcher counts."""
    wf = REPO / ".github" / "workflows"
    refs = set()
    for name in ("loop-dispatch.yml", "loop-author.yml"):
        line = next(ln for ln in (wf / name).read_text().splitlines() if f"dev-kit/.github/workflows/{name}@" in ln)
        refs.add(line.rsplit("@", 1)[1].strip())
    assert len(refs) == 1 and all(len(r) == 40 and all(c in "0123456789abcdef" for c in r) for r in refs)
    dispatch = (wf / "loop-dispatch.yml").read_text()
    assert "vars.LOOP_AUTHORS == 'on'" in dispatch and "default: true" in dispatch          # manual runs default to a dry run
    author = (wf / "loop-author.yml").read_text()
    assert "run-name: loop author ${{ inputs.ticket ||" in author and "${{ inputs.mode || 'followup' }}" in author
    assert author.count("'loop/')") == 2 and "workflows: [tests]" in author
