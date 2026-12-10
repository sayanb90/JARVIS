"""The release smoke set (SCRUM-282): imports and entry points on the installed interpreter, and the set's own bookkeeping."""
from __future__ import annotations

import ast
import importlib
import os
import pkgutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import release_set

REPO = Path(__file__).resolve().parents[2]
PACKAGES = sorted(p.parent.name for p in REPO.glob("*/__init__.py") if p.parent.name != "tests")
ENTRY_POINTS = sorted(p.parent.name for p in REPO.glob("*/__main__.py"))


def test_the_packages_are_found():
    assert {"data_layer", "signals", "trading", "ops"} <= set(PACKAGES)
    assert {"signals", "trading", "ops"} <= set(ENTRY_POINTS)


@pytest.mark.parametrize("pkg", PACKAGES)
def test_every_module_of_the_package_imports(pkg):
    """Every module imports on the installed interpreter and packages (catches a wheel or a stdlib change CI's run would share,
    but also a package missing from this box's venv)."""
    root = importlib.import_module(pkg)
    for mod in pkgutil.walk_packages(root.__path__, prefix=f"{pkg}."):
        if mod.name.endswith("__main__"):
            continue
        importlib.import_module(mod.name)


@pytest.mark.parametrize("pkg", ENTRY_POINTS)
def test_the_entry_point_answers_help(pkg, tmp_path):
    env = {**os.environ, "JARVIS_ROOT": str(tmp_path), "JARVIS_ENV": str(tmp_path / "no.env"), "JARVIS_LAKE": str(tmp_path / "lake"),
           "JARVIS_SIGNAL_STORE": str(tmp_path / "store")}
    r = subprocess.run([sys.executable, "-m", pkg, "--help"], cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]


def _functions(path: Path) -> set[str]:
    return {n.name for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.FunctionDef)}


def test_the_set_names_real_files_and_tests():
    unit = REPO / "tests/unit"
    for name in release_set.FILES:
        assert (unit / name).exists(), f"tests/release_set.py FILES names {name}, which no longer exists"
    for name, test in release_set.TESTS:
        assert test.split("[")[0] in _functions(unit / name), f"tests/release_set.py TESTS names {name}::{test}, which no longer exists"


def test_a_machine_dependent_test_file_is_in_the_set():
    """A new bus or free-disk test file is not silently left out of the release's smoke set."""
    missing = [p.name for p in sorted((REPO / "tests/unit").glob("test_*.py"))
               if p.name != "test_release_smoke.py" and release_set.FILE_LEVEL.search(p.read_text()) and p.name not in release_set.FILES]
    assert not missing, f"add these to tests/release_set.py FILES: {missing}"


def test_wanted():
    assert release_set.wanted("test_bus.py", "anything", "")
    assert release_set.wanted("test_engine_v2.py", "test_engine_v2_sub_minute_parity", "")
    assert release_set.wanted("test_x.py", "t", "p = REPO / 'deploy/crontab'")
    assert not release_set.wanted("test_x.py", "t", "assert 1 + 1 == 2")
    f, case = "test_engine_v2.py", "test_native_operators_equal_the_whole_day_batch"
    assert release_set.wanted(f, case, "", case + "[1min-12]") and not release_set.wanted(f, case, "", case + "[1s-2]")
