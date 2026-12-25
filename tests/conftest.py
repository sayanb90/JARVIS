"""Fixtures shared by unit tests and BDD scenarios.  Nothing here touches the network or the real repo dirs."""
from __future__ import annotations

import importlib
import inspect
import resource as _resource
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from data_layer import lake as _lake, market_calendar as _calendar
from tests import release_set
from tests.helpers import UNI_HEADER, universe_rows, write_csv


def pytest_collection_modifyitems(config, items):
    """Mark the release smoke set (tests/release_set.py, SCRUM-282): deploy/release.sh runs `pytest -m release`."""
    for item in items:
        fn = getattr(item, "function", None)
        try:
            src = inspect.getsource(fn) if fn is not None else ""
        except (OSError, TypeError):
            src = ""
        name = getattr(item, "originalname", None) or item.name
        if release_set.wanted(item.path.name, name, src, item.name):
            item.add_marker(pytest.mark.release)


HOST_SETTINGS = ("UPSTOX_ACCESS_TOKEN", "UPSTOX_EXTENDED_TOKEN", "UPSTOX_ANALYTICS_TOKEN", "UPSTOX_FEED_TOKEN", "UPSTOX_API_KEY",
                 "UPSTOX_API_SECRET", "UPSTOX_REDIRECT_URI",
                 "JARVIS_ENV", "JARVIS_BACKUP_DIR", "JARVIS_GREEKS", "JARVIS_GREEKS_RATE", "JARVIS_GREEKS_CARRY",
                 "JARVIS_GREEKS_IV_SCALE", "JARVIS_GREEKS_THETA_BASIS", "JARVIS_SYSMON", "JARVIS_SYSMON_INTERVAL_S",
                 "JARVIS_EXT_FIELDS", "JARVIS_INDEX_KEYS", "JARVIS_COMPACT_MEMORY_GB", "JARVIS_VIEWER_MEMORY_GB", "JARVIS_TICK_STORE",
                 "WEBAPP_PASSWORD", "WEBAPP_USER", "ADMIN_PASSWORD", "ADMIN_USER", "JARVIS_JOB_CONTROL", "JARVIS_CRONTAB_FILE", "JARVIS_HOLDOUT_FILE", "JARVIS_TEST_SET_FILE",
                 "JARVIS_CONSTRAINTS_FILE",
                 "CLAUDE_CODE_OAUTH_TOKEN", "JARVIS_CLAUDE_BIN", "JARVIS_AGENT_RUN")


HOST_LAKE, _CALENDAR_PATH = Path(_lake.LAKE_DIR), _calendar.calendar_path          # the lake of the machine the tests run on
_GETRLIMIT, _SETRLIMIT = _resource.getrlimit, _resource.setrlimit       # the real ones: a test may patch resource (test_limits) until after a check


@pytest.fixture(autouse=True)
def _hermetic_settings(tmp_path, monkeypatch):
    """A test must not see the settings of the machine it runs on (SCRUM-124): a server has tokens in its environment and a real .env,
    and two tests failed there that pass in CI.  Clear them, and point the env-file paths at a file that does not exist; a test that
    needs a setting sets it itself, after this runs."""
    for name in HOST_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JARVIS_VIEWER_REDUCED", "0")                    # the Signals tab reads a day into the process unless a test turns the reduced copy on (SCRUM-216)
    monkeypatch.setenv("JARVIS_VIEWER_CHILD", "0")                      # ... and heavy requests run in the process, not in a child, unless a test says otherwise
    monkeypatch.setenv("JARVIS_YF_CHUNK_PAUSE_S", "0")                  # no waiting between Yahoo downloads in tests
    import data_layer.lake as lake
    from data_layer.upstox import auth
    absent = tmp_path / "no-such.env"
    monkeypatch.setattr(lake, "ENV_FILE", absent)
    from data_layer import market_calendar                              # nor its holiday calendar: a release on a holiday must pass its tests
    monkeypatch.setattr(market_calendar, "calendar_path", lambda lake_dir=None: tmp_path / "no-calendar.json"
                        if Path(lake_dir or lake.LAKE_DIR) == HOST_LAKE else _CALENDAR_PATH(lake_dir))
    monkeypatch.setattr(auth, "ENV_PATH", absent)
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(tmp_path / "no-test-set.toml"))   # the repo's sealed test set must not refuse a test's synthetic dates
    monkeypatch.setenv("JARVIS_CONSTRAINTS_FILE", str(tmp_path / "no-constraints.toml"))   # the built-in limits, whatever the owner's file says
    from data_layer import jobrun                                       # the Jobs tab must not read the crontab of the machine the tests run on
    real = jobrun.installed_crontab
    monkeypatch.setattr(jobrun, "installed_crontab", lambda run=None: None if run is None else real(run))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Legacy fixture used by the first tests: fresh lake module rooted at tmp_path."""
    monkeypatch.setenv("JARVIS_ROOT", str(tmp_path))
    import data_layer.lake as lake
    importlib.reload(lake)
    (tmp_path / "data/fundamentals").mkdir(parents=True)
    (tmp_path / "data/ohlc").mkdir(parents=True)
    return tmp_path, lake


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """
    Redirect every module-level path (lake, query, tick_store, universe_files, yf_client) into tmp_path
    and return handles.  Uses monkeypatch.setattr, so no module reloads and no leakage between tests.
    """
    import data_layer.universe_files as universe_files
    import data_layer.lake as lake
    import data_layer.query as query
    import data_layer.tick_store as tick_store
    import data_layer.yf_client as yf

    data, lakedir = tmp_path / "data", tmp_path / "lake"
    for d in (data / "fundamentals", data / "ohlc", data / "bars", tmp_path / "logs"):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JARVIS_ROOT", str(tmp_path))
    for mod, attrs in (
        (lake, {"ROOT": tmp_path, "DATA_DIR": data, "LAKE_DIR": lakedir}),
        (query, {"LAKE_DIR": lakedir}),
        (tick_store, {"LAKE_DIR": lakedir}),
        (universe_files, {"DATA_DIR": data, "UNIVERSE_CSV": data / "universe.csv"}),
        (yf, {"DATA_DIR": data, "OHLC_DIR": data / "ohlc", "BARS_DIR": data / "bars"}),
    ):
        for k, v in attrs.items():
            monkeypatch.setattr(mod, k, v)

    def set_universe(spec: dict[str, list[str]]):
        write_csv(data / "universe.csv", UNI_HEADER, universe_rows(spec))

    return SimpleNamespace(root=tmp_path, data=data, lakedir=lakedir, lake=lake, query=query,
                           tick_store=tick_store, universe_files=universe_files, yf=yf, set_universe=set_universe)


@pytest.fixture()
def no_sleep(monkeypatch):
    """Make time.sleep instant but record the requested delays."""
    calls: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: calls.append(s))
    return calls


@pytest.fixture()
def sched(world, monkeypatch):
    """scheduler imported fresh with its ROOT/LOCK/log paths inside tmp_path."""
    import sys
    monkeypatch.setenv("JARVIS_ROOT", str(world.root))
    sys.modules.pop("scheduler", None)
    s = importlib.import_module("scheduler")
    monkeypatch.setattr(s, "LOCK_FILE", world.root / "logs" / "scheduler.lock")
    yield s
    sys.modules.pop("scheduler", None)


@pytest.fixture(scope="session", autouse=True)
def _tests_never_touch_the_repo_data_dirs():
    """Fail the run if any test wrote a lake/ folder or CSVs into the real repository."""
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent
    watched = [repo / "lake", repo / "db", repo / "data" / "bars"]
    before = {p: p.exists() for p in watched}
    csvs = set((repo / "data" / "ohlc").glob("*.csv")) | set((repo / "data" / "fundamentals").glob("*.csv"))
    yield
    for p in watched:
        assert p.exists() == before[p], f"a test created or removed {p} in the real repo"
    after = set((repo / "data" / "ohlc").glob("*.csv")) | set((repo / "data" / "fundamentals").glob("*.csv"))
    assert after == csvs, f"a test wrote CSVs into the real repo: {sorted(after ^ csvs)}"


@pytest.fixture(scope="session")
def demo_lake(tmp_path_factory):
    """A synthetic 3-day, 10-stock 1-second lake (see webapp/demo.py), built once per test session."""
    from webapp.demo import write_demo
    out = tmp_path_factory.mktemp("demo_lake")
    write_demo(out, days=3)
    return out


@pytest.fixture(scope="session")
def demo_lake_fo(tmp_path_factory):
    """The synthetic lake plus futures and option chains for NIFTY and BANKNIFTY (for the real-browser test)."""
    from webapp.demo import write_demo
    out = tmp_path_factory.mktemp("demo_lake_fo")
    write_demo(out, days=3, derivatives=True)
    return out


@pytest.fixture(autouse=True)
def _isolated_env_file(tmp_path, monkeypatch):
    """No test may read or write a developer's real .env: point every ENV_FILE at a path that does not exist."""
    import data_layer.lake as lake
    import data_layer.upstox.auth as auth
    import data_layer.upstox.feed as feed
    nowhere = tmp_path / "no-such.env"
    for mod, attr in ((lake, "ENV_FILE"), (feed, "ENV_FILE"), (auth, "ENV_PATH")):
        monkeypatch.setattr(mod, attr, nowhere)


@pytest.fixture(autouse=True)
def _restore_pandas_string_option():
    """signals.engine.core.use_object_strings() sets a global pandas option (the engine processes want object strings); a test that starts the
    engine or replays a day must not change the string type of the tests after it."""
    import pandas as pd
    before = pd.options.future.infer_string
    yield
    pd.options.future.infer_string = before


@pytest.fixture(autouse=True)
def _no_leaked_address_space_cap():
    """The memory cap of a job (signals.live_runner.cap_memory: RLIMIT_AS) is for its own process.  A test that ran such a command in the pytest
    process left a 10 GB cap on every test after it, and on the VPS the run later failed with "can't start new thread" (SCRUM-247).  Restore the
    limit and fail the test that changed it."""
    before = _GETRLIMIT(_resource.RLIMIT_AS)
    yield
    after = _GETRLIMIT(_resource.RLIMIT_AS)
    if after != before:
        _SETRLIMIT(_resource.RLIMIT_AS, before)
        pytest.fail(f"this test changed the pytest process's address-space limit from {before} to {after}; spy on cap_memory instead",
                    pytrace=False)
