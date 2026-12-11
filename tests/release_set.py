"""The `release` smoke set (SCRUM-282): what deploy/release.sh runs on the VPS instead of the whole suite.

CI runs the whole suite on prod's interpreter and requirements.lock before merge (SCRUM-280), and the release refuses a commit whose CI
run is not green (SCRUM-281).  What only the VPS can show is its own environment, so the set is:
  - imports of every top-level package and `python -m <pkg> --help` (tests/unit/test_release_smoke.py);
  - tests that depend on the machine: ZeroMQ ipc socket paths, free disk, temp dirs, the crontab template, the lock;
  - the engine's operator parity against the batch code, on the numpy and pandas actually installed.

tests/conftest.py adds the marker from these lists, and test_release_smoke.py checks that they still name real tests and that a new
machine-dependent test file is not left out.
"""
from __future__ import annotations

import re

# whole files: every test in them depends on this machine
FILES = frozenset({
    "test_bus.py",                  # ZeroMQ ipc socket paths (107-character limit, short TMPDIR)
    "test_research_snapshot.py",    # free-disk check (MIN_FREE_GB) and hard links on the real filesystem
    "test_historical_run.py",       # free-disk guard of the history run
    "test_dependency_lock.py",      # requirements.lock against requirements*.txt
    "test_cronwrap.py",             # the deploy/crontab template
    "test_ci_gate.py",              # the CI check the release itself runs
    "test_release_smoke.py",        # imports and entry points
    "test_release_folders.py",      # hard links, rename(2) of a symlink and git worktrees on the real disk (SCRUM-290)
})

# single tests: the engine's operator parity against the batch code (numpy / pandas behaviour of the installed versions).  A name with
# [params] keeps one case of a parametrised test: the other bucket sizes run the same operators, and CI runs them all (budget: the
# whole set under 5 minutes on the VPS).  test_live_runner's replay (99 s of setup) is left to CI for the same reason.
TESTS = frozenset({
    ("test_engine_v2.py", "test_chain_state_equals_the_batch_chain"),
    ("test_engine_v2.py", "test_engine_v2_sub_minute_parity"),
    ("test_engine_v2.py", "test_native_operators_equal_the_whole_day_batch[1min-12]"),
    ("test_engine_v2.py", "test_native_chain_operators_equal_their_batch_functions[1min-20]"),
    ("test_live_stream.py", "test_stream_equals_batch"),
    ("test_black76.py", "test_put_call_parity"),
    # `python -m signals nightly` spawns a process per underlying (SCRUM-284): multiprocessing's spawn on this machine's interpreter
    ("test_nightly_split.py", "test_cli_exits_zero_on_a_normal_day_with_each_underlying_in_its_own_process"),
    # ... and through the real `python -m signals nightly` entry point (SCRUM-285: the children could not find their target there)
    ("test_nightly_split.py", "test_python_dash_m_signals_nightly_children_find_their_target"),
})

# any other test whose own source names one of these depends on the machine too
SOURCE = re.compile(r"ipc://|MIN_FREE_GB|deploy/crontab|requirements\.lock|TMPDIR")

# a test FILE whose text matches this must be in FILES (checked by test_release_smoke.py)
FILE_LEVEL = re.compile(r"ipc://|MIN_FREE_GB")


def wanted(filename: str, testname: str, source: str, item_name: str = "") -> bool:
    """`testname` is the function's name, `item_name` the collected name with its [params]."""
    return (filename in FILES or (filename, testname) in TESTS or (filename, item_name) in TESTS
            or bool(SOURCE.search(source)))
