"""SCRUM-292: the daily health report's "agent loop" section, from the deploy watcher's state and GitHub (a fake: no network)."""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from data_layer import health
from data_layer.verify import Report

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 11, 12, 0)                                   # naive UTC, as the report uses
BOT = "jarvis-loop-author[bot]"


def pull(number, title, labels=(), draft=True, state="open"):
    return {"number": number, "title": title, "draft": draft, "state": state, "user": {"login": BOT},
            "labels": [{"name": x} for x in labels], "head": {"ref": f"loop/{title[:9]}", "sha": "f" * 40},
            "created_at": "2026-12-11T09:00:00Z", "updated_at": "2026-12-11T09:00:00Z", "merged_at": None}


class FakeGitHub:
    def __init__(self, runs=(), pulls=(), comments=None):
        self.runs, self.pulls, self.comments, self.calls = list(runs), list(pulls), comments or {}, []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        assert method == "GET", "the health report only reads"
        if "/actions/workflows/" in path:
            return {"workflow_runs": self.runs}
        if "/pulls?" in path:
            return self.pulls
        if "/comments" in path:
            n = int(path.split("/issues/")[1].split("/")[0])
            return self.comments.get(n, []) if "page=1" in path or "page=" not in path else []
        return {}


def box(tmp_path: Path, author_logins=(BOT,), watcher: dict | None = None, stop: str | None = None) -> Path:
    shutil.copytree(REPO / ".devkit" / "loop", tmp_path / ".devkit" / "loop")
    # the whole author_logins line, whatever the repository's own value is (SCRUM-313 set it), so each test chooses its own identity
    toml, n = re.subn(r"(?m)^author_logins = .*$", f"author_logins = {json.dumps(list(author_logins))}",
                      (REPO / ".devkit" / "loop.toml").read_text())
    assert n == 1, "loop.toml has no single author_logins line"
    (tmp_path / ".devkit" / "loop.toml").write_text(toml)
    state = tmp_path / "logs" / "loop"
    state.mkdir(parents=True)
    if watcher is not None:
        (state / "watcher.json").write_text(json.dumps(watcher))
    if stop is not None:
        (state / "STOP").write_text(stop)
    return tmp_path


WATCHER = {"deployed": "a" * 40, "consecutive_rollbacks": 0, "last": {"action": "idle", "at": "2026-12-11T11:58:00Z"},
           "history": [{"action": "deployed", "at": "2026-12-11T10:20:00Z"}]}


def section(capsys, root, api):
    r = Report()
    health.loop_section(r, root, NOW, api=api)
    out = capsys.readouterr().out.splitlines()
    return r, out


def test_the_jarvis_config_has_the_dispatch_table():
    import sys
    sys.path.insert(0, str(REPO / ".devkit" / "loop"))
    from devkit_loop import config
    cfg = config.load(REPO / ".devkit" / "loop.toml", REPO / ".devkit" / "loop" / "base.toml")
    assert cfg["project"]["jira_site"] == "https://tensort.atlassian.net"
    assert cfg["dispatch"]["author_workflow"] == "loop-author.yml"
    assert (REPO / ".github" / "workflows" / cfg["dispatch"]["author_workflow"]).exists()


def test_a_quiet_day_passes_and_shows_deploys_authors_and_budget(tmp_path, capsys):
    api = FakeGitHub(runs=[{"display_title": "loop author SCRUM-300 start", "status": "completed", "created_at": "2026-12-11T08:00:00Z",
                            "updated_at": "2026-12-11T08:40:00Z"}], pulls=[pull(140, "SCRUM-300: fix the thing")])
    r, out = section(capsys, box(tmp_path, watcher=WATCHER), api)
    assert r.fails == 0
    assert out[0].startswith("[PASS] agent loop: author runs: 1 new, 0 restart(s), 0 follow-up(s); 0 running now; 1 of 4 starts")
    text = "\n".join(out)
    assert "PRs: 1 opened, 0 merged; 1 open (1 draft)" in text
    assert "deploys: 1 deployed, 0 rolled back; live aaaaaaaaaaaa" in text
    assert "budget today: 0 of 30 reviewer runs" in text


def test_the_owners_queue_a_rollback_and_the_kill_switch_warn(tmp_path, capsys):
    w = dict(WATCHER, consecutive_rollbacks=2, history=[{"action": "rolled_back", "at": "2026-12-11T10:20:00Z"}])
    api = FakeGitHub(pulls=[pull(141, "SCRUM-301: x", labels=["needs-owner"]), pull(142, "SCRUM-302: y", labels=["loop:paused"])])
    r, out = section(capsys, box(tmp_path, watcher=w, stop="owner: away"), api)
    assert r.fails == 0                                               # the loop never FAILs the data report
    assert out[0].startswith("[WARN] agent loop: needs attention: 1 PR(s) need the owner; 1 rollback(s); deploys halted")
    text = "\n".join(out)
    assert "needs-owner: #141 SCRUM-301" in text and "loop:paused: #142 SCRUM-302" in text
    assert "kill switch on: owner: away" in text


def test_without_github_it_reports_what_the_box_knows(tmp_path, capsys):
    def no_github(method, path, body=None):
        raise RuntimeError("gh api: HTTP 403 Resource not accessible")
    r, out = section(capsys, box(tmp_path, watcher=WATCHER), no_github)
    assert out[0].startswith("[WARN] agent loop: deploys: 1 deployed") and "GitHub not readable" in out[0] and "403" in out[0]
    assert not any("budget today" in x or "author runs" in x for x in out)


def test_no_author_identity_yet_reads_no_author_data(tmp_path, capsys):
    api = FakeGitHub()
    r, out = section(capsys, box(tmp_path, author_logins=(), watcher=None), api)
    assert out[0].startswith("[PASS] agent loop: author runs: 0 new")
    assert "deploys: no watcher state on this box" in "\n".join(out)
    assert not any("/actions/workflows/" in p for _, p in api.calls)


def test_a_checkout_without_the_loop_prints_nothing(tmp_path, capsys):
    r, out = section(capsys, tmp_path, FakeGitHub())
    assert out == [] and r.fails == 0


def test_a_broken_loop_config_warns_and_the_report_goes_on(tmp_path, capsys):
    root = box(tmp_path)
    (root / ".devkit" / "loop.toml").write_text("this is not toml [")
    r, out = section(capsys, root, FakeGitHub())
    assert out[0].startswith("[WARN] agent loop: cannot read .devkit/loop.toml")


@pytest.mark.parametrize("rc,stdout,stderr,want", [(0, '{"a": 1}', "", {"a": 1}), (0, "", "", None)])
def test_gh_api_reads_through_the_gh_cli(monkeypatch, rc, stdout, stderr, want):
    seen = {}

    def run(args, **kw):
        seen["args"] = args
        return type("P", (), {"returncode": rc, "stdout": stdout, "stderr": stderr})()
    monkeypatch.setattr(health.subprocess, "run", run)
    assert health.gh_api("GET", "repos/o/r/pulls?state=all") == want
    assert seen["args"] == ["gh", "api", "-X", "GET", "repos/o/r/pulls?state=all"]


def test_gh_api_raises_on_failure(monkeypatch):
    monkeypatch.setattr(health.subprocess, "run", lambda args, **kw: type("P", (), {"returncode": 1, "stdout": "", "stderr": "HTTP 403"})())
    with pytest.raises(RuntimeError, match="403"):
        health.gh_api("GET", "repos/o/r/pulls?x=1")
