"""deploy/lock.py and requirements.lock (SCRUM-280): CI and the VPS install the same pinned packages, and the lock covers the inputs."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from packaging.requirements import Requirement

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("deploy_lock", REPO / "deploy/lock.py")
lock = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lock)


def test_the_repository_lock_pins_every_requirement_inside_its_bounds():
    assert lock.problems(lock.requirements(), lock.read_pins(lock.LOCK)) == []


def test_every_lock_line_is_an_exact_pin():
    lines = [ln for ln in lock.LOCK.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    assert lines and all("==" in ln and not any(c in ln for c in "<>~!;") for ln in lines)


def test_a_missing_requirement_is_reported():
    assert lock.problems([Requirement("pandas>=2.1")], {}) == ["pandas: required by the inputs but not in the lock"]


def test_a_pin_outside_a_bound_is_reported():
    bad = lock.problems([Requirement("opentelemetry-api<1.46")], {"opentelemetry-api": "1.46.0"})
    assert bad == ["opentelemetry-api: the lock pins 1.46.0, outside <1.46"]


def test_names_are_compared_canonically(tmp_path):
    f = tmp_path / "freeze.txt"
    f.write_text("# a comment\n-e git+https://example/x#egg=x\nPython_Dotenv==1.2.0\nzope.interface==7.0 ; python_version >= '3'\n")
    pins = lock.read_pins(f)
    assert pins == {"python-dotenv": "1.2.0", "zope-interface": "7.0"}
    assert lock.problems([Requirement("python-dotenv>=1.0.0")], pins) == []


def test_requirements_skips_includes_and_comments(tmp_path):
    a = tmp_path / "a.txt"
    a.write_text("-r b.txt\n# only a comment\npytest>=8.0.0,<9.2   # trailing comment\n\n")
    assert [str(r) for r in lock.requirements([a])] == ["pytest<9.2,>=8.0.0"]


def test_render_round_trips(tmp_path):
    p = tmp_path / "requirements.lock"
    p.write_text(lock.render({"b-pkg": "2.0", "a-pkg": "1.0"}, "test"))
    assert lock.read_pins(p) == {"a-pkg": "1.0", "b-pkg": "2.0"}
    assert p.read_text().index("a-pkg") < p.read_text().index("b-pkg")


def test_check_exits_1_on_a_bad_lock(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "requirements.lock"
    bad.write_text("pandas==1.0\n")
    monkeypatch.setattr(lock, "LOCK", bad)
    assert lock.main(["--check"]) == 1
    assert "outside" in capsys.readouterr().out


@pytest.mark.parametrize("path, needle", [
    (".github/workflows/tests.yml", 'python-version: ["3.14"]'),
    (".github/workflows/tests.yml", "pip install -r requirements.lock"),
    (".github/workflows/tests.yml", "python deploy/lock.py --check"),
    ("deploy/release.sh", "pip install -q -r requirements.lock"),
    ("deploy/release.sh", "deploy/lock.py --check"),
])
def test_ci_and_the_release_install_the_lock(path, needle):
    assert needle in (REPO / path).read_text()
