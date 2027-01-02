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
    # the tick feed and the raw lake
    "data_layer/upstox/feed.py", "data_layer/upstox/backfill.py", "data_layer/upstox/auth.py", "data_layer/upstox/proto/__init__.py",
    "data_layer/bus.py", "data_layer/live_book.py", "data_layer/ticks.py", "data_layer/tick_store.py", "data_layer/tick_policy.py",
    "data_layer/lake.py", "data_layer/lake_cleanup.py", "data_layer/staging_cleanup.py", "data_layer/storage.py", "data_layer/backup.py",
    "data/fo_watchlist.csv",
    "data_layer/jobrun.py", "data_layer/cronwrap.py", "data_layer/market_calendar.py", "data_layer/envfile.py",
    # live orders
    "trading/execution.py", "trading/live.py", "trading/risk.py", "trading/limits.toml",
    # the rails
    "deploy/release.sh", "deploy/ci_gate.py", "deploy/crontab", "deploy/loop_watcher.py", "deploy/vision/guard.py",
    ".github/workflows/tests.yml", ".github/workflows/loop.yml", ".github/CODEOWNERS", ".devkit/loop.toml",
    ".devkit/loop/devkit_loop/zones.py", "AGENTS.md", "CLAUDE.md", "requirements.lock", ".env.example", ".gitignore",
    # what pytest collects, in any folder
    "pytest.ini", "tests/conftest.py", "tests/unit/conftest.py", "conftest.py", "signals/conftest.py", "pyproject.toml",
    "research/setup.cfg", "sitecustomize.py", "tests/release_set.py", "tests/unit/test_devkit_loop.py",
])
def test_red(cfg, path):
    assert zones.classify(path, cfg["zones"]).zone == "red", path


@pytest.mark.parametrize("path", [
    "signals/engine/state.py", "research/agent/__init__.py", "backtester/engine.py", "analytics/x.py", "ops/doctor.py",
    "webapp/app.py", "paper/x.py", "trading/paper.py", "trading/strategy.py", "tests/unit/test_engine.py", "README.md",
    # the downloaders and the readers (SCRUM-301: owner's call, "downloaders green")
    "scheduler.py", "data_layer/nse_archive.py", "data_layer/eod_fo.py", "data_layer/participant_oi.py", "data_layer/fx.py",
    "data_layer/yf_client.py", "data_layer/universe.py", "data_layer/health.py", "data_layer/cron_check.py",
    "some_new_folder/x.py",
])
def test_green(cfg, path):
    assert zones.classify(path, cfg["zones"]).zone == "green", path


def test_every_tracked_file_gets_a_zone(cfg, tracked):
    verdicts = zones.classify_all(tracked, cfg["zones"])
    assert len(verdicts) == len(tracked)
    assert all(v.pattern for v in verdicts)                 # green = ["**"]: nothing falls to the default
    # data_layer: the tick feed, the raw lake and the scheduling rails are red; the downloaders and readers are green
    red_dl = sorted(v.path for v in verdicts if v.path.startswith("data_layer/") and v.zone == "red"
                    and not v.path.startswith("data_layer/upstox/"))
    assert red_dl == sorted(f"data_layer/{m}.py" for m in (
        "__init__", "backup", "bus", "cronwrap", "envfile", "jobrun", "lake", "lake_cleanup", "live_book", "market_calendar",
        "staging_cleanup", "storage", "sysmon", "tick_policy", "tick_store", "ticks"))
    assert all(v.zone == "red" for v in verdicts if v.path.startswith(("data_layer/upstox/", "deploy/", ".github/", "data/")))


def test_the_tick_feeds_own_data_layer_imports_are_red(cfg):
    """Whatever the feed imports from data_layer is red: a green PR must not be able to change what the feed runs."""
    import re
    feed = (REPO / "data_layer" / "upstox" / "feed.py").read_text()
    modules = set(re.findall(r"from \.\. import ([\w, ]+)", feed))
    names = {m.strip() for group in modules for m in group.split(",")}
    names |= set(re.findall(r"from \.\.(\w+) import", feed)) | set(re.findall(r"from data_layer import (\w+)", feed))
    assert names >= {"tick_policy", "tick_store", "lake", "live_book", "ticks", "sysmon", "bus"}
    for name in names:
        assert zones.classify(f"data_layer/{name}.py", cfg["zones"]).zone == "red", name


def test_auto_merge_is_on_for_the_two_bots_only_and_needs_gate_mode(cfg):
    """Vision and the author App (SCRUM-313) may auto-merge green PRs; never an owner, whose PRs are merged by hand."""
    assert cfg["review"]["mode"] == "gate"
    assert cfg["merge"] == {"method": "merge", "auto": True, "auto_authors": ["sayanb90-vision", "jarvis-loop-author[bot]"]}
    assert not set(a.lower() for a in cfg["merge"]["auto_authors"]) & set(o.lower() for o in cfg["project"]["owners"])


def test_the_author_app_is_the_only_dispatched_author_and_auto_merges(cfg):
    """SCRUM-313: the dispatcher starts only the author GitHub App, and its green PRs may merge themselves."""
    assert cfg["dispatch"]["author_logins"] == ["jarvis-loop-author[bot]"]
    assert set(cfg["dispatch"]["author_logins"]) <= set(cfg["merge"]["auto_authors"])
    assert all(a.endswith("[bot]") for a in cfg["dispatch"]["author_logins"])     # an App, never a person's account


def _codeowners_owned(path: str, rules: list[tuple[str, list[str]]]) -> bool:
    owned = False
    for pattern, owners in rules:                     # the last matching line wins
        if pattern == "*":
            hit = True
        elif "/" not in pattern:                      # a bare name matches in any folder
            hit = path.rsplit("/", 1)[-1] == pattern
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
    for path in ("deploy/loop_watcher.py", "tests/conftest.py", "signals/conftest.py", "data_layer/upstox/feed.py"):
        assert _codeowners_owned(path, rules)
    for path in ("signals/x.py", "data_layer/health.py", "trading/paper.py", "some_new_folder/x.py"):
        assert not _codeowners_owned(path, rules)


def test_vendored_loop_is_unchanged():
    assert vendorcheck.problems(LOOP) == []


def test_loop_workflow_pins_dev_kit_and_keeps_tests_untouched():
    text = (REPO / ".github" / "workflows" / "loop.yml").read_text()
    for name in ("loop-pathguard.yml", "loop-integrity.yml", "loop-review.yml", "loop-automerge.yml"):
        line = next(ln for ln in text.splitlines() if name in ln)
        ref = line.rsplit("@", 1)[1].strip()
        assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), line     # a pinned commit, not a branch
    tests = (REPO / ".github" / "workflows" / "tests.yml").read_text()
    assert "--cov-fail-under=90" in tests


def test_integrity_collect_command_keeps_pytests_count_line():
    """Two -q flags (pytest.ini's addopts plus the command's) make pytest print "file: N" per file and drop the
    "N tests collected" line that the integrity check reads, so it saw no count on any PR (SCRUM-299)."""
    import configparser
    import re

    collect = next(ln for ln in (REPO / ".github" / "workflows" / "loop.yml").read_text().splitlines()
                   if ln.strip().startswith("collect:"))
    command = collect.split(":", 1)[1].split("#", 1)[0].split()
    ini = configparser.ConfigParser()
    ini.read(REPO / "pytest.ini")
    addopts = ini.get("pytest", "addopts", fallback="").split()

    def quiet(args):
        return sum(a.count("q") for a in args if re.fullmatch(r"-q+", a)) + args.count("--quiet")

    assert quiet(command) + quiet(addopts) <= 1, f"collect: {' '.join(command)} with addopts {' '.join(addopts)}"
    sys.path.insert(0, str(LOOP))
    from devkit_loop import integrity
    assert integrity.parse_collected("2045 tests collected in 1.74s") == 2045
def test_tests_run_once_per_pr_push_and_on_every_master_commit():
    """SCRUM-298: push only on master (ci_gate needs a run on each merge commit), pull_request for PR branches; not both."""
    import yaml
    on = yaml.safe_load((REPO / ".github" / "workflows" / "tests.yml").read_text())[True]      # YAML 1.1 reads the key `on` as True
    assert on["push"] == {"branches": ["master"]}
    assert "pull_request" in on
def test_dispatcher_and_author_workflows_are_pinned_and_dormant_until_the_owner_turns_them_on():
    """SCRUM-292: both pinned to one dev-kit commit; the schedule does nothing until LOOP_AUTHORS=on; the author only follows up on
    its own loop/ branches; the run-name keeps the form the dispatcher counts."""
    wf = REPO / ".github" / "workflows"
    refs = set()
    for name in ("loop-dispatch.yml", "loop-author.yml", "loop-plan.yml"):              # SCRUM-302: the planner on the same commit
        line = next(ln for ln in (wf / name).read_text().splitlines() if f"dev-kit/.github/workflows/{name}@" in ln)
        refs.add(line.rsplit("@", 1)[1].strip())
    assert len(refs) == 1 and all(len(r) == 40 and all(c in "0123456789abcdef" for c in r) for r in refs)
    dispatch = (wf / "loop-dispatch.yml").read_text()
    assert "vars.LOOP_AUTHORS == 'on'" in dispatch and "default: true" in dispatch          # manual runs default to a dry run
    author = (wf / "loop-author.yml").read_text()
    assert "run-name: loop author ${{ inputs.ticket ||" in author and "${{ inputs.mode || 'followup' }}" in author
    assert author.count("'loop/')") == 2 and "workflows: [tests]" in author


def test_planner_is_dormant_until_the_owner_turns_it_on_and_only_the_owner_approves_goals(cfg):
    """SCRUM-302: the schedule does nothing until LOOP_PLANNER=on, a manual run defaults to a dry run, the scan restarts this file,
    and a goal is approved, planned and checked only by the owner's Jira account until a planner Jira user is added."""
    import yaml
    wf = REPO / ".github" / "workflows"
    text = (wf / "loop-plan.yml").read_text()
    data = yaml.safe_load(text)
    job = data["jobs"]["plan"]
    assert job["if"] == "github.event_name == 'workflow_dispatch' || vars.LOOP_PLANNER == 'on'"
    assert data[True]["workflow_dispatch"]["inputs"]["dry-run"]["default"] is True
    assert job["with"]["dry-run"] == "${{ github.event_name == 'workflow_dispatch' && inputs.dry-run }}"
    assert job["with"]["workflow"] == "loop-plan.yml"
    assert job["permissions"]["deployments"] == "read" and "write" not in {v for k, v in job["permissions"].items() if k != "actions"}
    dispatch = yaml.safe_load((wf / "loop-dispatch.yml").read_text())
    assert dispatch["jobs"]["dispatch"]["permissions"]["deployments"] == "read"     # blockers must be live before a ticket starts
    plan = cfg["plan"]
    owner = "70121:a458d29f-f4a6-498a-be4b-7335b9e51cae"
    assert plan["approvers"] == [owner] and owner in plan["writers"] and plan["assignee"] == owner
    assert plan["require_deployed"] is True and plan["approved_label"] != plan["vision_ready_label"]

