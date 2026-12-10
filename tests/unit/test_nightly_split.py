"""SCRUM-284: the BANKNIFTY nightly failed out of memory every night from 17 Nov 2026, silently.

  1. pass 2 reads the constituents' minutes only STOCKS_LOOKBACK_DAYS back (the index keeps its history from 2022): parity on the
     synthetic lake, one day and one month, for every signal;
  2. each underlying runs in a spawned process of its own, under the same address-space cap; one that raises or dies stops neither the
     other nor the live-table cleanup;
  3. `python -m signals nightly` exits non-zero, naming the underlying, when one raised, died, or wrote 0 daily rows on a session day.

The stub jobs below are module-level functions: a spawned child imports this module to find them.
"""

import os
import re
import resource
import tomllib
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

import signals.__main__ as m
from signals.framework import read_output, specs
from tests.signals_helpers import write_fake_lake

DAY = date(2026, 3, 31)
CAP_MB = 64 * 1024                       # a cap the children can live under: the test checks it is applied, not its size
STOCK_SIGNALS = ("basket_fair_value", "constituent_flow", "expiry_inverted_v", "implied_corr_proxy", "manipulation_flag")


# ---------------------------------------------------------------------------------------------------------------- 1. the stocks window

@pytest.fixture(scope="module")
def lake(tmp_path_factory):
    d = tmp_path_factory.mktemp("lake")
    write_fake_lake(d)
    return d


def _run(lake, root, d0, d1, lookback, monkeypatch):
    monkeypatch.setattr(m, "STOCKS_LOOKBACK_DAYS", lookback)
    lines = []
    m.run(lake, root, "NIFTY", d0, d1, live=False, log=lambda *a: lines.append(" ".join(map(str, a))))
    n = [int(x.group(1).replace(",", "")) for x in map(re.compile(r"([\d,]+) constituent minutes").search, lines) if x]
    assert len(n) == 1
    return n[0]


@pytest.mark.parametrize("d0", [DAY, date(2026, 3, 2)], ids=["one-day", "one-month"])
def test_the_short_stocks_window_gives_the_rows_of_the_long_one(lake, tmp_path, monkeypatch, d0):
    short, long = tmp_path / "short", tmp_path / "long"
    n_short = _run(lake, short, d0, DAY, m.STOCKS_LOOKBACK_DAYS, monkeypatch)
    n_long = _run(lake, long, d0, DAY, (d0 - m.INDEX_HISTORY_FROM).days, monkeypatch)       # from 2022-01-03, as before SCRUM-284
    assert 0 < n_short < n_long / 3                                     # the synthetic lake has 300 sessions of constituent minutes
    for s in specs():
        if s.live_only:
            continue
        a, b = read_output(short, s.id, "NIFTY"), read_output(long, s.id, "NIFTY")
        assert len(a) == len(b), s.id
        if not len(a):
            continue
        key = [c for c in ("date", "ts", "hour", "symbol", "snap", "expiry", "strike", "cp") if c in a.columns]
        a = a.sort_values(key, kind="stable").reset_index(drop=True)
        b = b.sort_values(key, kind="stable").reset_index(drop=True)
        # exact, except the last bits of a float: pandas' rolling mean / std carry a running sum from the first row, so a 20-session
        # window over a shorter series differs by rounding only (measured: at most 2.2e-15 relative, in turnover_vs_norm, basket_vol and
        # implied_corr).  NaNs, non-float columns and every other value are identical.
        pd.testing.assert_frame_equal(a, b, check_exact=False, rtol=1e-12, atol=0, obj=s.id)
    # not a vacuous comparison: the readers of the constituents wrote rows, with their trailing windows filled
    for sid in STOCK_SIGNALS:
        assert len(read_output(short, sid, "NIFTY")), sid
    day = lambda df: df[pd.to_datetime(df["date"]).dt.date == DAY]       # noqa: E731
    assert day(read_output(short, "constituent_flow", "NIFTY"))["turnover_vs_norm"].notna().all()
    assert day(read_output(short, "expiry_inverted_v", "NIFTY"))["am_share_vs_norm"].notna().all()
    assert day(read_output(short, "implied_corr_proxy", "NIFTY"))["basket_vol"].notna().all()


def test_load_raw_starts_only_the_constituents_later(lake):
    from signals.lakeio import load_raw
    raw = load_raw(lake, "NIFTY", date(2025, 6, 2), DAY, option_from=DAY, ticks=False, stocks_from=date(2026, 3, 2))
    assert raw["stocks_1m"]["ts"].min().date() == date(2026, 3, 2)
    assert raw["index_1m"]["ts"].min().date() == date(2025, 6, 2)
    early = load_raw(lake, "NIFTY", date(2026, 3, 20), DAY, option_from=DAY, ticks=False, stocks_from=date(2025, 1, 1))
    assert early["stocks_1m"]["ts"].min().date() == date(2026, 3, 20)          # never before d0


# --------------------------------------------------------------------------------------------- 2. and 3. one process per underlying

def job_ok(lake, root, underlying, bars_day, tick_day, prov, log=print):
    Path(root, f"{underlying}.child").write_text(f"{os.getpid()} {resource.getrlimit(resource.RLIMIT_AS)[0]}")
    log(f"stub {underlying} done")
    return {"rows": 5, "intraday_rows": 2, "error": None, "replay_error": None}


def job_nifty_raises(lake, root, underlying, bars_day, tick_day, prov, log=print):
    if underlying == "NIFTY":
        raise MemoryError("stub out of memory")
    return job_ok(lake, root, underlying, bars_day, tick_day, prov, log)


def job_banknifty_dies(lake, root, underlying, bars_day, tick_day, prov, log=print):
    if underlying == "BANKNIFTY":
        os._exit(3)                                                     # a death without a word: no message on the pipe
    return job_ok(lake, root, underlying, bars_day, tick_day, prov, log)


def job_banknifty_empty(lake, root, underlying, bars_day, tick_day, prov, log=print):
    res = job_ok(lake, root, underlying, bars_day, tick_day, prov, log)
    return {**res, "rows": 0} if underlying == "BANKNIFTY" else res


def job_banknifty_batch_failed(lake, root, underlying, bars_day, tick_day, prov, log=print):
    res = job_ok(lake, root, underlying, bars_day, tick_day, prov, log)
    return {**res, "rows": 0, "error": "batch signals raised MemoryError()"} if underlying == "BANKNIFTY" else res


@pytest.fixture
def session(tmp_path, monkeypatch):
    """A lake with the day's 1-minute bar folder (a session day), a store, and the parent's other steps stubbed: the live-table cleanup is
    recorded, the bars-from-ticks step does nothing."""
    import data_layer.bars_from_ticks as bft
    import signals.retention as ret
    lake, store = tmp_path / "lake", tmp_path / "store"
    (lake / "bars" / "interval=1m" / f"date={DAY}").mkdir(parents=True)
    (lake / "bars" / "interval=1m" / f"date={DAY}" / "bars.parquet").write_bytes(b"")
    store.mkdir()
    kept = []
    monkeypatch.setattr(ret, "nightly", lambda root, day, **k: kept.append(day) or {"kept": str(day)})
    monkeypatch.setattr(bft, "build_day", lambda *a, **k: 0)
    return lake, store, kept


def test_each_underlying_runs_in_a_spawned_process_under_the_same_cap(session):
    lake, store, kept = session
    res = m.nightly(lake, store, DAY, log=lambda *a: None, cap_mb=CAP_MB, job=job_ok)
    assert res["failures"] == {} and res["rows"] == {"NIFTY": 5, "BANKNIFTY": 5} and kept == [DAY]
    pids = {}
    for u in m.UNDERLYINGS:
        pid, cap = (store / f"{u}.child").read_text().split()
        pids[u] = int(pid)
        assert int(cap) == CAP_MB * 1024 * 1024, u
    assert os.getpid() not in pids.values() and pids["NIFTY"] != pids["BANKNIFTY"]


@pytest.mark.parametrize("job, bad, why", [
    (job_nifty_raises, "NIFTY", "MemoryError('stub out of memory')"),
    (job_banknifty_dies, "BANKNIFTY", "child exited with code 3"),
    (job_banknifty_empty, "BANKNIFTY", f"wrote 0 daily rows for the session {DAY}"),
    (job_banknifty_batch_failed, "BANKNIFTY", "batch signals raised MemoryError()"),
], ids=["raises", "dies", "empty", "batch-failed"])
def test_a_failed_underlying_stops_neither_the_other_nor_the_cleanup_and_is_reported(session, job, bad, why):
    lake, store, kept = session
    res = m.nightly(lake, store, DAY, log=lambda *a: None, cap_mb=CAP_MB, job=job)
    assert list(res["failures"]) == [bad] and why in res["failures"][bad]
    good = next(u for u in m.UNDERLYINGS if u != bad)
    assert res["rows"][good] == 5 and (store / f"{good}.child").exists()
    assert kept == [DAY]                                                # retention.nightly still ran


def test_in_process_a_raising_underlying_is_reported_too(session):
    lake, store, kept = session
    res = m.nightly(lake, store, DAY, log=lambda *a: None, isolate=False, job=job_nifty_raises)
    assert list(res["failures"]) == ["NIFTY"] and res["rows"]["BANKNIFTY"] == 5 and kept == [DAY]


def test_no_rows_on_a_day_without_bars_is_not_a_failure(session):
    lake, store, kept = session
    holiday = date(2026, 3, 30)                                         # no 1-minute bar folder: not a session
    res = m.nightly(lake, store, holiday, log=lambda *a: None, isolate=False, job=job_banknifty_empty)
    assert res["failures"] == {}


@pytest.fixture
def cli(session, monkeypatch):
    """main(["nightly", ...]) with the cap spied on (never set in the pytest process)."""
    import signals.live_runner as lr
    caps = []
    monkeypatch.setattr(lr, "cap_memory", lambda var=None, default=None, **k: caps.append((var, default)) or CAP_MB)
    lake, store, kept = session

    def go(job):
        monkeypatch.setattr(m, "underlying_job", job)
        return m.main(["nightly", "--lake", str(lake), "--root", str(store), "--date", str(DAY)])
    go.caps, go.kept, go.store = caps, kept, store
    return go


@pytest.mark.parametrize("job, line", [
    (job_banknifty_empty, f"nightly: failed BANKNIFTY: wrote 0 daily rows for the session {DAY}"),
    (job_nifty_raises, "nightly: failed NIFTY: raised MemoryError('stub out of memory')"),
    (job_banknifty_dies, "nightly: failed BANKNIFTY: child exited with code 3"),
], ids=["zero-rows", "raises", "dies"])
def test_cli_exits_non_zero_naming_the_underlying_and_the_reason(cli, capsys, job, line):
    assert cli(job) == 1
    out = capsys.readouterr().out.strip().splitlines()
    assert out[-1] == line and cli.kept == [DAY]
    assert cli.caps == [("JARVIS_SIGNAL_NIGHTLY_MAX_MB", 10240)]        # the cap is unchanged
    # the Jobs tab's `written` line for signals-nightly is the newest match in the log: the failure line, last
    rule = tomllib.loads(Path(m.__file__).resolve().parents[1].joinpath("deploy/jobs.toml").read_text())["signals-nightly"]["written"]
    assert re.search(rule, out[-1])


def test_cli_exits_zero_on_a_normal_day_with_each_underlying_in_its_own_process(cli, capsys):
    """Release smoke (tests/release_set.py): the process split of `python -m signals nightly` on this machine's interpreter."""
    assert cli(job_ok) == 0
    out = capsys.readouterr().out
    assert "nightly: NIFTY in a process of its own" in out and "nightly: BANKNIFTY in a process of its own" in out
    assert "nightly: failed" not in out and '"failures": {}' in out
    pids = {int((cli.store / f"{u}.child").read_text().split()[0]) for u in m.UNDERLYINGS}
    assert len(pids) == 2 and os.getpid() not in pids
    assert cli.kept == [DAY]


def test_a_failed_nightly_shows_in_the_health_report_and_in_doctor(tmp_path, capsys, monkeypatch):
    """The non-zero exit above is recorded by jobrun as a failed run; the daily health report and `ops doctor` name the job."""
    import shutil
    import sys
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from data_layer import health, jobrun
    from ops import doctor
    monkeypatch.setattr(health.shutil, "disk_usage", lambda p: SimpleNamespace(total=500e9, used=300e9, free=200e9))   # not this machine's disk
    repo = Path(m.__file__).resolve().parents[1]
    (tmp_path / "deploy").mkdir()
    for f in ("crontab", "jobs.toml"):
        shutil.copy(repo / "deploy" / f, tmp_path / "deploy" / f)
    (tmp_path / "lake").mkdir()
    code = jobrun.run_job("signals-nightly", argv=[sys.executable, "-c", "print('nightly: failed BANKNIFTY: stub'); raise SystemExit(1)"],
                          root=tmp_path)
    assert code == 1
    now = datetime.now(timezone.utc)
    health.check(now.replace(tzinfo=None), lake_dir=tmp_path / "lake", root=tmp_path, backup_path=tmp_path / "bk")
    line = next(x for x in capsys.readouterr().out.splitlines() if "cron jobs:" in x)
    assert "WARN" in line and "signals-nightly (exit 1" in line
    c = doctor.check_jobs(doctor.Ctx(root=tmp_path, lake=tmp_path / "lake", store=tmp_path / "store", now=now))
    assert c.status == "WARN" and any(x.startswith("signals-nightly: failed") and "exit 1" in x for x in c.items)


def test_python_dash_m_signals_nightly_children_find_their_target(tmp_path):
    """SCRUM-285: the real cron entry point, `python -m signals nightly`, in a subprocess.  There signals/__main__.py is the module
    `__main__`, which spawn does not re-run in a child; with the target defined there, every child died at unpickling
    ("module '__main__' has no attribute '_child_main'", "child exited with code 1") on the first nightly after the SCRUM-284 deploy.
    The tests above call main() from an imported module and could not see it.  Here the lake is empty: each child must start, run
    the job (its pass 2 logs a line), and report the job's own error, never a child that could not start."""
    import subprocess
    import sys
    repo = Path(m.__file__).resolve().parents[1]
    lake, store = tmp_path / "lake", tmp_path / "store"
    lake.mkdir()
    store.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_")}
    p = subprocess.run([sys.executable, "-m", "signals", "nightly", "--lake", str(lake), "--root", str(store), "--date", str(DAY)],
                       cwd=repo, env=env, capture_output=True, text=True, timeout=300)
    out = p.stdout + p.stderr
    assert "has no attribute" not in out and "child exited" not in out and "child died" not in out, out[-3000:]
    for u in m.UNDERLYINGS:
        assert f"nightly: {u} in a process of its own" in out and f"pass 2 {u}: " in out, out[-3000:]
