"""SCRUM-362, the signal repair job: it finds the days missing from the live era's history and fills them, merges before replays, oldest first.

Everything here runs on empty tick files, stub tasks and a fake clock; the last test replays synthetic ticks in the format of early
November 2026 (event time in `ts`, no `fts`, `rts` or five-level book).
"""

import fcntl
import json
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from signals import nightly_proc, repair_job as rj
from signals.engine import core
from signals.framework import REGISTRY

SID = "book_pressure"
MON, TUE, WED = date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)
QUIET = lambda *a: None                                              # noqa: E731


def tick_day(lake, day):
    f = lake / "ticks" / "segment=fo" / f"date={day}" / "ticks.parquet"
    f.parent.mkdir(parents=True)
    f.touch()


def stored(store, underlying, day, layer="intraday"):
    f = (store / "signals" / SID / f"v{REGISTRY[SID][0].version}" / layer / "bucket=1m" / f"underlying={underlying}" / f"date={day}"
         / "part.parquet")
    f.parent.mkdir(parents=True)
    f.touch()


def staged(store, underlying, day, last="10:01", marker=False):
    folder = core.staging_dir(store, underlying, day)
    for i, t in enumerate(("04:00", last)):
        f = folder / f"{SID}--1min" / f"part-{i:05d}.parquet"
        f.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"ts": [pd.Timestamp(f"{day} {t}")], "value": [1.0]}).to_parquet(f, index=False)
    if marker:
        (folder / core.REPLAY_ENDED).write_text("1 ticks, 1 rows\n")
    return folder


class Harness:
    """A lake with three sessions, a store, and a task that leaves what the real one would; every task takes `minutes`."""

    def __init__(self, tmp_path, start="2026-11-19 16:30", minutes=55):
        self.lake, self.store = tmp_path / "lake", tmp_path / "store"
        for d in (MON, TUE, WED):
            tick_day(self.lake, d)
        self.t, self.minutes = datetime.fromisoformat(start), minutes
        self.ran, self.lines, self.fail, self.mem = [], [], set(), 10.0

    def task(self, t, lake, store, cap_mb):
        self.ran.append((t.kind, t.underlying, t.day))
        self.t += timedelta(minutes=self.minutes)
        if (t.underlying, t.day) in self.fail:
            return 0, "replay: MemoryError()"
        staging = core.staging_dir(store, t.underlying, t.day)
        if staging.exists():
            staging.rename(staging.with_name("done-" + staging.name))
        stored(store, t.underlying, t.day)
        return 10, None

    def run(self, underlyings=("NIFTY",), **k):
        k.setdefault("task", self.task)
        return rj.run_job(self.lake, self.store, underlyings, now=lambda: self.t, memory=lambda: self.mem, log=self.lines.append, **k)


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


# ------------------------------------------------------------------------------------------------------------------- what is missing

def test_find_merges_first_then_replays_oldest_first(h):
    stored(h.store, "NIFTY", MON)
    staged(h.store, "NIFTY", WED)
    got = [(t.kind, t.underlying, t.day) for t in rj.find(h.lake, h.store, MON, WED)]
    assert got == [("merge", "NIFTY", WED), ("replay", "BANKNIFTY", MON), ("replay", "NIFTY", TUE), ("replay", "BANKNIFTY", TUE),
                   ("replay", "BANKNIFTY", WED)]


def test_a_day_merged_only_in_part_is_still_a_merge(h):
    stored(h.store, "NIFTY", TUE)
    staged(h.store, "NIFTY", TUE)
    assert rj.find(h.lake, h.store, TUE, TUE, ["NIFTY"]) == [rj.Task("merge", "NIFTY", TUE)]


@pytest.mark.parametrize("last, marker, finished", [("10:01", False, True), ("09:59", False, False), ("09:59", True, True)])
def test_unfinished_staging_is_replayed_not_merged(h, last, marker, finished):
    folder = staged(h.store, "NIFTY", TUE, last=last, marker=marker)
    assert rj.replay_finished(folder, TUE) is finished
    assert [t.kind for t in rj.find(h.lake, h.store, TUE, TUE, ["NIFTY"])] == ["merge" if finished else "replay"]


def test_a_torn_or_empty_staging_folder_is_not_finished(h):
    folder = staged(h.store, "NIFTY", TUE)
    (folder / f"{SID}--1min" / "part-00002.parquet").write_bytes(b"torn")
    assert not rj.replay_finished(folder, TUE)
    empty = core.staging_dir(h.store, "NIFTY", WED)
    empty.mkdir(parents=True)
    assert not rj.replay_finished(empty, WED)


def test_holidays_weekends_and_days_without_a_closed_tick_file_are_left_out(h, monkeypatch):
    tick_day(h.lake, date(2026, 11, 21))                                           # a Saturday
    (h.lake / "ticks" / "segment=fo" / "date=2026-11-19").mkdir()                  # still being written: no ticks.parquet
    monkeypatch.setattr("signals.history_coverage._holidays", lambda lake: {TUE})
    assert rj.sessions(h.lake, MON, date(2026, 11, 30)) == [MON, WED]


def test_candle_history_does_not_count_as_live_history(h):
    stored(h.store, "NIFTY", TUE, layer="intraday/source=candles")
    assert not rj.has_history(h.store, "NIFTY", TUE)


# ------------------------------------------------------------------------------------------------------------------- the run

def test_a_run_fills_everything_and_the_next_one_is_a_no_op(h):
    res = h.run()
    assert (res.code, res.done) == (0, 3) and [d for _, _, d in h.ran] == [MON, TUE, WED]
    h.ran.clear()
    h.t = datetime(2026, 11, 20, 16, 30)
    res = h.run()
    assert (res.code, res.done, h.ran) == (0, 0, []) and "0 left" in res.message


def test_today_is_left_to_the_nightly(h):
    h.t = datetime(2026, 11, 18, 16, 30)
    h.run()
    assert [d for _, _, d in h.ran] == [MON, TUE]


def test_it_starts_nothing_that_would_not_end_before_the_deadline_and_resumes(h):
    res = h.run(until="19:00")                                                      # 16:30 and 17:25 fit in; 18:20 + 75 min does not
    assert (res.code, res.done) == (0, 2) and "1 left" in res.message and "19:00" in res.message
    h.t = datetime(2026, 11, 20, 16, 30)
    assert h.run().done == 1 and [d for _, _, d in h.ran] == [MON, TUE, WED]


@pytest.mark.parametrize("now, minutes, ok", [
    ("2026-11-19 03:39", 0, True), ("2026-11-19 03:00", 75, False), ("2026-11-19 03:40", 0, False), ("2026-11-19 10:05", 0, False),
    ("2026-11-19 14:20", 0, False), ("2026-11-19 16:15", 75, True), ("2026-11-21 05:00", 75, True),                    # a Saturday
])
def test_never_in_the_session_or_the_nightlys_hours(now, minutes, ok):
    t = datetime.fromisoformat(now)
    assert (rj.no_time(t, minutes, t.replace(hour=20, minute=0)) is None) is ok


def test_a_run_in_market_hours_is_refused(h):
    h.t = datetime(2026, 11, 19, 6, 0)
    assert h.run().code == 3 and not h.ran


def test_the_busy_hours_cover_the_heavy_job_curfew():
    from signals.backfill_job import SESSION_UTC
    assert rj.BUSY_UTC[0] <= SESSION_UTC[0] and rj.BUSY_UTC[1] >= SESSION_UTC[1]


def test_low_memory_stops_it(h):
    h.mem = 5.9
    res = h.run()
    assert res.code == 0 and not h.ran and "memory" in res.message


def test_refused_while_the_backfill_runs_and_the_backfill_is_refused_while_it_runs(h):
    from signals import backfill_job
    with rj.backfill_lock(h.store) as ours:
        slept = []
        assert ours and h.run(sleep=slept.append).code == 3 and not h.ran and sum(slept) == 120 * 60
        res = backfill_job.run_job(h.lake, h.store, now=lambda: h.t, log=QUIET)
        assert res.code == 3 and "lock" in res.message


def test_waits_for_a_running_backfill_and_then_repairs(h):
    lock = rj.backfill_lock(h.store)
    assert lock.__enter__()
    slept = []

    def sleep(s):
        slept.append(s)
        h.t += timedelta(seconds=s)
        if len(slept) == 60:                                              # the backfill ends after 30 minutes
            lock.__exit__(None, None, None)

    res = h.run(sleep=sleep, until="21:00")
    assert res.code == 0 and len(h.ran) == 3 and len(slept) == 60
    assert sum("backfill is running" in str(x) for x in h.lines) == 1


def test_the_end_time_still_holds_after_a_wait(tmp_path):
    h = Harness(tmp_path, start="2026-11-19 18:20")
    lock = rj.backfill_lock(h.store)
    assert lock.__enter__()

    def sleep(s):
        h.t += timedelta(seconds=s)
        if h.t >= datetime(2026, 11, 19, 19, 40):
            lock.__exit__(None, None, None)

    h.run(sleep=sleep)
    assert h.t >= datetime(2026, 11, 19, 19, 40) and not h.ran            # no task fits before 20:00


def test_stops_while_the_nightly_runs(h):
    with nightly_proc.nightly_lock(h.store) as ours:
        assert ours
        res = h.run()
    assert not h.ran and "nightly" in res.message and "3 left" in res.message


def test_the_nightly_goes_on_beside_a_repair(tmp_path, monkeypatch, capsys):
    import signals.__main__ as m
    monkeypatch.setattr("signals.live_runner.cap_memory", lambda *a, **k: 0)
    monkeypatch.setattr(m, "nightly", lambda *a, **k: {"failures": {}, "replay_errors": {}})
    with open(tmp_path / "nightly.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert m.main(["nightly", "--lake", str(tmp_path), "--root", str(tmp_path)]) == 0
    assert "going on beside it" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------------------------- failures

def test_a_failing_day_does_not_stop_the_others_and_is_given_up_after_two_tries(h):
    h.fail = {("NIFTY", TUE)}
    res = h.run()
    assert (res.code, res.done) == (1, 2) and "NIFTY 2026-11-17" in res.message
    h.t = datetime(2026, 11, 20, 16, 30)
    assert h.run().code == 1
    h.ran.clear()
    h.t = datetime(2026, 11, 23, 16, 30)
    assert h.run().code == 1 and not h.ran                                          # reported every day, tried no more
    assert "needs --retry" in rj.status_text(h.lake, h.store, today=date(2026, 11, 23))
    h.fail = set()
    assert h.run(retry=True).code == 0 and h.ran and json.loads(rj.state_path(h.store).read_text()) == {}


def test_a_task_that_raises_is_a_failure_of_that_day_only(h):
    def boom(t, *a):
        if t.day == MON:
            raise RuntimeError("boom")
        return h.task(t, *a)
    res = h.run(task=boom)
    assert (res.code, res.done) == (1, 2) and "boom" in rj.load_state(h.store)[f"NIFTY {MON}"]["error"]


def test_do_task_replays_and_merges_in_two_children_and_never_merges_a_failed_replay(tmp_path):
    calls = []

    def child(job, kwargs, cap_mb, name, **res):
        calls.append((job, kwargs.get("bars_day"), kwargs.get("tick_day") or kwargs.get("day"), cap_mb))
        return replies.pop(0)
    t = rj.Task("replay", "NIFTY", TUE)
    replies = [{"staged": True, "error": None, "replay_error": None}, {"intraday_rows": 7}]
    assert rj.do_task(t, tmp_path, tmp_path, 99, child) == (7, None)
    assert calls == [(rj.underlying_job, None, TUE, 99), (rj.merge_job, None, TUE, 99)]
    for bad in ({"error": "child died of signal SIGKILL"}, {"error": None, "replay_error": "MemoryError()"}, {"staged": False}):
        calls.clear()
        replies = [bad]
        assert rj.do_task(t, tmp_path, tmp_path, 99, child)[1].startswith("replay: ") and len(calls) == 1
    replies = [{"error": "raised OutOfMemory"}]
    assert rj.do_task(rj.Task("merge", "NIFTY", TUE), tmp_path, tmp_path, 99, child) == (0, "merge: raised OutOfMemory")


def test_a_real_merge_through_the_job(h):
    folder = staged(h.store, "NIFTY", TUE)
    res = rj.run_job(h.lake, h.store, ("NIFTY",), TUE, TUE, now=lambda: h.t, memory=lambda: 10.0, log=QUIET)
    assert (res.code, res.done) == (0, 1) and not folder.exists() and rj.has_history(h.store, "NIFTY", TUE)


# ------------------------------------------------------------------------------------------------------------------- command line

def test_status_changes_nothing_and_run_reports(h, capsys, monkeypatch):
    import signals.__main__ as m
    args = ["--lake", str(h.lake), "--root", str(h.store)]
    assert m.main(["repair", "status", *args]) == 0
    out = capsys.readouterr().out
    assert "to replay" in out and str(MON) in out and not h.store.exists()
    monkeypatch.setattr(rj, "run_job", lambda *a, **k: rj.Result(1, "x"))
    assert m.main(["repair", "run", *args]) == 1 and "signal repair: x" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------------------------- old tick files

def test_a_day_in_the_early_november_tick_format_is_replayed_and_marked(tmp_path):
    from tests.signals_helpers import write_fake_lake
    lake, store, day = tmp_path / "lake", tmp_path / "store", date(2026, 3, 31)
    lake.mkdir()
    write_fake_lake(lake)
    files = sorted(lake.glob(f"ticks/**/date={day}/*.parquet"))
    assert files
    for f in files:
        df = pd.read_parquet(f)
        if "fts" in df.columns:
            df["ts"] = df["fts"]
        df = df.drop(columns=[c for c in df.columns if c in ("fts", "rts") or (c[:3] in ("bid", "ask") and c[3:4] in tuple("2345"))])
        assert "ts" in df.columns
        df.to_parquet(f, index=False)
    n = core.replay_day(lake, store, "NIFTY", day, {"book_pressure": "1min", "pcr_full": "1min"}, log=QUIET, merge=False)
    folder = core.staging_dir(store, "NIFTY", day)
    assert n > 0 and (folder / core.REPLAY_ENDED).exists() and rj.replay_finished(folder, day)
    assert core.merge_staged(store, "NIFTY", day, log=QUIET) == n and not folder.exists()
