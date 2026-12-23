"""SCRUM-361: NIFTY's replay of 17 Dec 2026 ran out of memory while its staged rows were merged, and the nightly exited 0.

  1. the replay's process only stages the rows; the merge runs in a process of its own, started after the replay's has ended;
  2. a replay or a merge that fails, or whose process dies, makes `python -m signals nightly` exit non-zero, naming the underlying;
  3. a failed merge keeps the day's staging folder, and the reason DuckDB failed is in the log.

The stub jobs and merges are module-level functions: a spawned child imports this module to find them.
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
from signals import nightly_proc
from signals.engine import core
from signals.framework import REGISTRY

DAY = date(2026, 3, 31)
CAP_MB = 64 * 1024                       # a cap the children can live under: the test checks it is applied, not its size
SID = "book_pressure"


def stage_rows(root, underlying, frames, sid=SID, bucket="1min"):
    """Staged parts as the replay leaves them; returns the staging folder."""
    folder = core.staging_dir(root, underlying, DAY)
    for i, df in enumerate(frames):
        f = folder / f"{sid}--{bucket}" / f"part-{i:05d}.parquet"
        f.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(f, index=False)
    return folder


def rows(start, n, value=1.0):
    ts = pd.date_range(f"{DAY} 04:00", periods=start + n, freq="1min")[start:]
    return pd.DataFrame({"ts": ts, "known_at": ts + pd.Timedelta("1min"), "value": value, "underlying": "NIFTY"})


def merged_file(root, underlying="NIFTY", sid=SID):
    return (Path(root) / "signals" / sid / f"v{REGISTRY[sid][0].version}" / "intraday" / "bucket=1m" / f"underlying={underlying}"
            / f"date={DAY}" / "part.parquet")


# ------------------------------------------------------------------------------------------------------------------- 1. the merge

def test_merge_combines_the_staged_parts_in_order_and_clears_the_staging(tmp_path):
    parts = [rows(0, 3), rows(3, 2), rows(5, 4)]
    staging = stage_rows(tmp_path, "NIFTY", parts)
    lines = []
    assert core.merge_staged(tmp_path, "NIFTY", DAY, log=lambda *a: lines.append(" ".join(map(str, a)))) == 9
    got = pd.read_parquet(merged_file(tmp_path))
    pd.testing.assert_frame_equal(got, pd.concat(parts, ignore_index=True), check_dtype=False)
    assert not staging.exists() and not any("DuckDB" in x for x in lines)


def test_merge_without_a_staged_day_is_an_error_not_an_empty_success(tmp_path):
    with pytest.raises(FileNotFoundError):
        core.merge_staged(tmp_path, "NIFTY", DAY, log=lambda *a: None)


def test_the_log_says_why_duckdb_failed_before_the_pandas_fallback(tmp_path):
    mixed = [rows(0, 2).assign(value=[{"a": 1}, {"a": 2}]), rows(2, 2)]            # a struct and a number: DuckDB cannot union them
    stage_rows(tmp_path, "NIFTY", mixed)
    lines = []
    try:
        core.merge_staged(tmp_path, "NIFTY", DAY, log=lambda *a: lines.append(" ".join(map(str, a))))
    except Exception:                                                               # noqa: BLE001 -- pandas may refuse the mix too
        assert core.staging_dir(tmp_path, "NIFTY", DAY).exists()
    assert any(SID in x and "DuckDB" in x and "Error" in x for x in lines), lines


def test_a_failed_merge_keeps_the_staging_folder(tmp_path):
    staging = stage_rows(tmp_path, "NIFTY", [rows(0, 3)])
    (staging / f"{SID}--1min" / "part-00001.parquet").write_bytes(b"not parquet")
    with pytest.raises(Exception):
        core.merge_staged(tmp_path, "NIFTY", DAY, log=lambda *a: None)
    assert len(list(staging.rglob("part-*.parquet"))) == 2 and not merged_file(tmp_path).exists()


# ------------------------------------------------------------------------------------------------------- 2. the nightly's processes

def job_stages(lake, root, underlying, bars_day, tick_day, prov, log=print):
    stage_rows(root, underlying, [rows(0, 3), rows(3, 2)])
    Path(root, f"{underlying}.replay").write_text(str(os.getpid()))
    return {"rows": 5, "intraday_rows": 5, "error": None, "replay_error": None, "staged": True}


def job_nifty_replay_fails(lake, root, underlying, bars_day, tick_day, prov, log=print):
    if underlying == "NIFTY":
        return {"rows": 5, "intraday_rows": 0, "error": None, "replay_error": "ArrowMemoryError('stub')", "staged": False}
    return job_stages(lake, root, underlying, bars_day, tick_day, prov, log)


def merge_records(root, underlying, day, log=print):
    replay_pid = int(Path(root, f"{underlying}.replay").read_text())
    try:
        os.kill(replay_pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    Path(root, f"{underlying}.merge").write_text(f"{os.getpid()} {resource.getrlimit(resource.RLIMIT_AS)[0]} {alive}")
    return nightly_proc.merge_job(root, underlying, day, log)


def merge_nifty_raises(root, underlying, day, log=print):
    if underlying == "NIFTY":
        raise MemoryError("stub out of memory")
    return nightly_proc.merge_job(root, underlying, day, log)


def merge_nifty_dies(root, underlying, day, log=print):
    if underlying == "NIFTY":
        os._exit(3)
    return nightly_proc.merge_job(root, underlying, day, log)


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """main(["nightly", ...]) on a session day, with the cap and the parent's other steps stubbed; returns the exit code."""
    import data_layer.bars_from_ticks as bft
    import signals.live_runner as lr
    import signals.retention as ret
    lake, store = tmp_path / "lake", tmp_path / "store"
    (lake / "bars" / "interval=1m" / f"date={DAY}").mkdir(parents=True)
    (lake / "bars" / "interval=1m" / f"date={DAY}" / "bars.parquet").write_bytes(b"")
    store.mkdir()
    kept = []
    monkeypatch.setattr(ret, "nightly", lambda root, day, **k: kept.append(day) or {"kept": str(day)})
    monkeypatch.setattr(bft, "build_day", lambda *a, **k: 0)
    monkeypatch.setattr(lr, "cap_memory", lambda *a, **k: CAP_MB)

    def go(job, merge=nightly_proc.merge_job):
        monkeypatch.setattr(m, "underlying_job", job)
        monkeypatch.setattr(m, "merge_job", merge)
        return m.main(["nightly", "--lake", str(lake), "--root", str(store), "--date", str(DAY)])
    go.store, go.kept = store, kept
    return go


def test_the_merge_runs_in_its_own_process_after_the_replays_has_ended(cli, capsys):
    assert cli(job_stages, merge_records) == 0
    for u in m.UNDERLYINGS:
        pid, cap, replay_alive = (cli.store / f"{u}.merge").read_text().split()
        assert int(pid) not in (os.getpid(), int((cli.store / f"{u}.replay").read_text())), u
        assert int(cap) == CAP_MB * 1024 * 1024 and replay_alive == "False", u
        assert len(pd.read_parquet(merged_file(cli.store, u))) == 5
        assert not core.staging_dir(cli.store, u, DAY).exists()
    out = capsys.readouterr().out
    assert f"nightly: replay NIFTY {DAY} done, 5 rows" in out and '"intraday_rows": {"NIFTY": 5, "BANKNIFTY": 5}' in out
    assert '"replay_errors": {}' in out and "nightly: failed" not in out


@pytest.mark.parametrize("job, merge, why", [
    (job_nifty_replay_fails, nightly_proc.merge_job, "ArrowMemoryError('stub')"),
    (job_stages, merge_nifty_raises, "MemoryError('stub out of memory')"),
    (job_stages, merge_nifty_dies, "child exited with code 3"),
], ids=["replay-fails", "merge-raises", "merge-dies"])
def test_a_failed_replay_or_merge_fails_the_nightly_and_stops_nothing_else(cli, capsys, job, merge, why):
    assert cli(job, merge) == 1
    out = capsys.readouterr().out.strip().splitlines()
    assert out[-1].startswith("nightly: failed NIFTY: ") and why in out[-1] and str(DAY) in out[-1]
    rule = tomllib.loads(Path(m.__file__).resolve().parents[1].joinpath("deploy/jobs.toml").read_text())["signals-nightly"]["written"]
    assert re.search(rule, out[-1])                                     # the Jobs tab's `written` line
    assert len(pd.read_parquet(merged_file(cli.store, "BANKNIFTY"))) == 5 and cli.kept == [DAY]
    assert not merged_file(cli.store, "NIFTY").exists()
    if job is job_stages:
        assert core.staging_dir(cli.store, "NIFTY", DAY).exists()       # it can still be merged, without a new replay


def test_underlying_job_stages_and_leaves_the_merge_to_the_nightly(tmp_path, monkeypatch):
    seen = []

    def replay(lake, store, u, day, cad, **k):
        seen.append(k.get("merge"))
        stage_rows(store, u, [rows(0, 4)])
        return 4
    monkeypatch.setattr(core, "replay_day", replay)
    monkeypatch.setattr(core, "engine_kind", lambda *a, **k: "operators")
    res = nightly_proc.underlying_job(tmp_path, tmp_path, "NIFTY", None, DAY, {}, log=lambda *a: None)
    assert seen == [False] and res["staged"] is True and res["replay_error"] is None
    assert core.staging_dir(tmp_path, "NIFTY", DAY).exists() and not merged_file(tmp_path).exists()
