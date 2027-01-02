"""The Yahoo day files go once the lake holds them, and only then (SCRUM-432)."""

import os
from datetime import date, timedelta

import duckdb
import pytest

from data_layer import staging_cleanup as sc

TODAY = date(2026, 12, 31)
HEAD = "ts,symbol,market,open,high,low,close,volume\n"


def day_file(world, day, rows=(("AAPL", "14:30"), ("MSFT", "14:31")), market="us"):
    p = world.data / "bars" / "1m" / market / f"{day}.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(HEAD + "".join(f"{day:%Y.%m.%d}D{t}:00.000000000,{s},{market.upper()},1,2,0.5,1.5,\n" for s, t in rows))
    return p


def load(world, since=date(2026, 1, 1)):
    world.lake.load_bars("1m", since, ("US", "UK"))


def run(world, **kw):
    return sc.clean(world.data / "bars", world.lakedir, today=TODAY, **kw)


def test_an_old_day_that_is_in_the_lake_goes_and_a_recent_one_stays(world):
    old, edge = day_file(world, TODAY - timedelta(days=15)), day_file(world, TODAY - timedelta(days=14))
    uk = day_file(world, TODAY - timedelta(days=15), (("VOD.L", "09:00"),), "uk")
    load(world)
    assert [r.safe for r in run(world)] == [True, True] and old.exists() and uk.exists()            # a dry run removes nothing
    res = run(world, apply=True)
    assert [r.removed for r in res] == [True, True] and sc.summary(res, True).startswith("2 old day file(s)")
    assert not old.exists() and not uk.exists() and edge.exists()
    lake = world.lakedir / "bars/interval=1m" / f"date={TODAY - timedelta(days=15)}" / "bars.parquet"
    assert duckdb.sql(f"SELECT count(*) FROM read_parquet('{lake}')").fetchall() == [(3,)]              # the lake keeps all of it


def test_a_file_with_a_row_the_lake_does_not_hold_stays(world, caplog):
    p = day_file(world, TODAY - timedelta(days=20))
    load(world)
    day_file(world, TODAY - timedelta(days=20), (("AAPL", "14:30"), ("MSFT", "14:31"), ("MSFT", "14:32")))
    (r,) = run(world, apply=True)
    assert p.exists() and not r.removed and r.missing == 1 and "1 row(s) are not in the lake" in r.why
    sc.after_load(world.data / "bars", world.lakedir)
    assert p.exists() and "kept" in caplog.text


def test_a_day_without_a_lake_file_or_that_cannot_be_read_stays(world):
    a, b, good = (day_file(world, TODAY - timedelta(days=d)) for d in (22, 21, 20))
    load(world)
    os.remove(world.lakedir / "bars/interval=1m" / f"date={a.stem}" / "bars.parquet")
    (world.lakedir / "bars/interval=1m" / f"date={b.stem}" / "bars.parquet").write_bytes(b"not parquet")
    res = run(world, apply=True)
    assert [r.removed for r in res] == [False, False, True] and a.exists() and b.exists() and not good.exists()
    assert res[0].why == "the lake has no file for this day" and res[1].missing is None


def test_a_file_that_changes_during_the_check_stays(world, monkeypatch):
    p = day_file(world, TODAY - timedelta(days=20))
    load(world)
    real = sc.missing_rows

    def slow(con, csv_path, parquet):
        n = real(con, csv_path, parquet)
        with csv_path.open("a") as f:
            f.write("2026.12.11D15:00:00.000000000,NEW,US,1,1,1,1,1\n")
        return n
    monkeypatch.setattr(sc, "missing_rows", slow)
    (r,) = run(world, apply=True)
    assert p.exists() and not r.removed and "changed" in r.why


def test_only_day_files_two_folders_down_are_looked_at(world):
    bars = world.data / "bars"
    others = [bars / "2026-01-01.csv", bars / "1m/2026-01-01.csv", bars / "1m/us/notes.csv", bars / "1m/us/2026-13-45.csv",
              bars / "1m/us/2026-01-01.csv.tmp"]
    (bars / "1m/us").mkdir(parents=True)
    for p in others:
        p.write_text("x")
    (bars / "1m/us/2026-01-02.csv").symlink_to(others[0])
    assert run(world, apply=True) == [] and all(p.exists() for p in others)


def test_the_days_the_daily_load_reads_again_cannot_be_removed(world, capsys):
    with pytest.raises(ValueError):
        run(world, keep_days=7)
    with pytest.raises(SystemExit):
        sc.main(["--days", "3"])


def test_command_line_is_a_dry_run_unless_told(world, capsys):
    p = day_file(world, date(2026, 1, 5))
    load(world)
    args = ["--bars", str(world.data / "bars"), "--lake", str(world.lakedir)]
    assert sc.main(args) == 0 and p.exists() and "DRY RUN" in capsys.readouterr().out
    assert sc.main(args + ["--apply"]) == 0 and not p.exists() and "1 old day file(s)" in capsys.readouterr().out
    assert sc.main(args) == 0 and "no old day files" in capsys.readouterr().out


@pytest.mark.parametrize("loads, gone", [(True, True), (False, False)])
def test_the_bars_job_clears_only_after_a_load_that_worked(sched, world, monkeypatch, loads, gone):
    p = day_file(world, date(2026, 1, 5))
    load(world)
    monkeypatch.setattr(sched, "run_bars", lambda **kw: None)
    if not loads:
        monkeypatch.setattr(sched.lake, "load_bars", lambda *a, **k: 1 / 0)
    assert sched.job_bars("US", "1m") is loads
    assert p.exists() is not gone


def test_a_clean_up_that_breaks_does_not_fail_the_job(world, monkeypatch, caplog):
    monkeypatch.setattr(sc, "clean", lambda *a, **k: 1 / 0)
    sc.after_load(world.data / "bars", world.lakedir)
    assert "clean-up of the bars day files failed" in caplog.text
