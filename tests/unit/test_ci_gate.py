"""deploy/ci_gate.py (SCRUM-281): the release asks GitHub whether CI passed on the exact commit; gh is stubbed, no network."""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("ci_gate", REPO / "deploy/ci_gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

SHA = "c" * 40


def _gh(*runs):
    def call(path):
        assert path.startswith(f"repos/{gate.REPO}/actions/workflows/tests.yml/runs?head_sha={SHA}")
        return json.dumps({"workflow_runs": list(runs)})
    return call


def _run(status="completed", conclusion="success", at="2026-12-09T10:00:00Z"):
    return {"status": status, "conclusion": conclusion, "run_started_at": at, "html_url": f"https://ci/{at}"}


def test_green():
    code, line = gate.verdict(SHA, _gh(_run()))
    assert code == 0 and line.startswith("CI is green for " + SHA)


def test_failed():
    code, line = gate.verdict(SHA, _gh(_run(conclusion="failure")))
    assert code == 1 and "not green" in line and "failure" in line and "https://ci/" in line


def test_missing():
    code, line = gate.verdict(SHA, _gh())
    assert code == 1 and "no tests.yml run" in line


def test_in_progress():
    code, line = gate.verdict(SHA, _gh(_run(status="in_progress", conclusion=None)))
    assert code == 1 and "still in_progress" in line


def test_the_newest_run_decides():
    old_red = _run(conclusion="failure", at="2026-12-09T09:00:00Z")
    new_green = _run(at="2026-12-09T11:00:00Z")
    assert gate.verdict(SHA, _gh(new_green, old_red))[0] == 0
    assert gate.verdict(SHA, _gh(_run(at="2026-12-09T08:00:00Z"), old_red))[0] == 1


@pytest.mark.parametrize("exc", [
    FileNotFoundError("gh"),
    subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 401: Bad credentials"),
    subprocess.TimeoutExpired(["gh"], 60),
])
def test_github_unreachable_is_exit_2(exc):
    def boom(path):
        raise exc
    assert gate.verdict(SHA, boom)[0] == 2


def test_bad_json_is_exit_2():
    assert gate.verdict(SHA, lambda p: "not json")[0] == 2


def test_main(monkeypatch, capsys):
    assert gate.main([]) == 2
    monkeypatch.setattr(gate, "_gh", _gh(_run()))
    monkeypatch.setattr(gate, "verdict", lambda sha, gh=gate._gh: (0, f"CI is green for {sha}"))
    assert gate.main([SHA]) == 0 and SHA in capsys.readouterr().out
