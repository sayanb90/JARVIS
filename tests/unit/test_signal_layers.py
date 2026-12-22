"""What research and the backtester read of a signal's day (SCRUM-355): one column per participant instead of whichever row came last, and the
tick era's per-second signals at one value a minute, never one from after the decision."""

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from backtester.data import LAYERS, read_day, read_signal
from research import screen, tools
from research.__main__ import main
from signals import history_coverage
from tests.unit.test_backtester import minutes
from tests.unit.test_screen import DAYS, put, world  # noqa: F401  (the synthetic lake fixture)

D = date(2026, 12, 1)
WHO = ("Client", "DII", "FII", "Pro")


def participants(store, days, base=100.0):
    """One row per participant and day, all known at the same moment; FII's futures position is the day's number, the others constants."""
    for i, d in enumerate(days):
        rows = [{"date": pd.Timestamp(d), "known_at": pd.Timestamp(d) + pd.Timedelta(hours=3, minutes=50), "underlying": "NIFTY", "participant": w,
                 "net_futures": base + i if w == "FII" else -10.0 * k, "net_calls": float(k)} for k, w in enumerate(WHO)]
        put(store / "signals" / "participant_positioning" / "v1" / "underlying=NIFTY" / f"date={d}", pd.DataFrame(rows))


def test_each_participant_has_its_own_column_and_the_bare_one_is_gone(tmp_path):
    participants(tmp_path, [D])
    df = read_day(tmp_path / "signals" / "participant_positioning" / "v1" / "underlying=NIFTY" / f"date={D}" / "part.parquet")
    assert len(df) == 1 and df["net_futures_fii"].iloc[0] == 100.0 and df["net_futures_pro"].iloc[0] == -30.0
    assert not {"participant", "net_futures"} & set(df.columns)
    s = read_signal(tmp_path, "participant_positioning", "NIFTY", D, D, "net_futures_fii")
    assert s["value"].tolist() == [100.0]
    assert not len(read_signal(tmp_path, "participant_positioning", "NIFTY", D, D, "net_futures"))     # no guess at whose row is meant


def test_the_tools_offer_and_score_the_participants_columns(world, tmp_path, monkeypatch, capsys):  # noqa: F811
    lake, _ = world
    participants(tmp_path, DAYS)
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")
    common = ["--lake", str(lake), "--store", str(tmp_path), "--from", str(DAYS[0]), "--to", str(DAYS[-1])]
    assert main(["signals", *common, "--ids", "participant_positioning"]) == 0
    cols = json.loads(capsys.readouterr().out)["signals"][0]["columns"]
    assert "d_net_futures" not in cols and {f"net_futures_{w.lower()}" for w in WHO} <= set(cols)
    stats = ["signal-stats", *common, "--signal", "participant_positioning", "--horizons", "15"]
    assert main([*stats, "--column", "net_futures_fii"]) == 0
    assert json.loads(capsys.readouterr().out)["horizons"]["15m"]["samples"] == len(DAYS)
    assert main([*stats, "--column", "net_futures"]) == 2                    # the old name is refused, with the names to use instead
    assert "net_futures_fii" in json.loads(capsys.readouterr().out)["error"]
    v = screen.signal_values(tmp_path, "participant_positioning", "NIFTY", DAYS[0], DAYS[3], pd.Series([pd.Timestamp(DAYS[3]) + pd.Timedelta(hours=5)]))
    assert v["net_futures_fii"].tolist() == [103.0]


def seconds(store, bucket, d=D):
    """A per-second signal whose value is the second it was known at, for two contracts: the front future and an option."""
    ts = pd.date_range(pd.Timestamp(d) + pd.Timedelta(hours=3, minutes=45), periods=600, freq="1s")
    one = pd.DataFrame({"ts": ts, "known_at": ts + pd.Timedelta(seconds=1), "underlying": "NIFTY", "bucket": bucket, "v": np.arange(1.0, 601.0)})
    df = pd.concat([one.assign(symbol="NIFTY_FUT_2026-12-29", expiry="2026-12-29"),
                    one.assign(symbol="NIFTY_24000_CE_2026-12-29", expiry="2026-12-29", v=-1.0)])
    put(store / "signals" / "fut_ofi" / "v1" / "intraday" / f"bucket={bucket}" / "underlying=NIFTY" / f"date={d}", df)


@pytest.mark.parametrize("bucket", ["1s", "10s"])
def test_a_per_second_signal_is_read_at_the_last_value_known_by_each_minutes_end(tmp_path, bucket):
    seconds(tmp_path, bucket)
    s = read_signal(tmp_path, "fut_ofi", "NIFTY", D, D, "v")
    open_ = pd.Timestamp(D) + pd.Timedelta(hours=3, minutes=45)
    assert s["known_at"].tolist() == [open_ + pd.Timedelta(minutes=m) for m in range(1, 11)]
    assert s["value"].tolist() == [60.0 * m for m in range(1, 11)]            # the future's row, at 60, 120 ... seconds: nothing known later
    assert len(screen.read_all(tmp_path, "fut_ofi", "NIFTY", D, D)) == 10
    assert tools.signal_days(tmp_path, "fut_ofi", "NIFTY", D, D) == [str(D)]


def test_a_minute_with_no_value_at_its_end_keeps_its_last_one(tmp_path):
    ts = pd.Timestamp(D) + pd.Timedelta(hours=4)
    known = [ts + pd.Timedelta(seconds=s) for s in (10, 40, 61, 60)]
    put(tmp_path / "signals" / "fut_ofi" / "v1" / "intraday" / "bucket=1s" / "underlying=NIFTY" / f"date={D}",
        pd.DataFrame({"known_at": known, "v": [1.0, 2.0, 3.0, 4.0]}))
    s = read_signal(tmp_path, "fut_ofi", "NIFTY", D, D, "v")
    assert s["value"].tolist() == [4.0, 3.0]                                   # 04:01:00 ends the first minute; 04:01:01 is in the next


def test_the_live_layers_win_over_the_three_daily_snapshots_and_the_coverage_report_agrees(tmp_path):
    seconds(tmp_path, "1s")
    put(tmp_path / "signals" / "fut_ofi" / "v1" / "underlying=NIFTY" / f"date={D}",
        pd.DataFrame({"known_at": [pd.Timestamp(D) + pd.Timedelta(hours=6)], "v": [99.0]}))
    assert 99.0 not in read_signal(tmp_path, "fut_ofi", "NIFTY", D, D, "v")["value"].tolist()
    assert history_coverage.LAYERS == LAYERS


def test_the_per_minute_grid_matches_the_index_minutes(tmp_path):
    """Every decision of the session can use a value: the minute's end is the moment a decision is made."""
    seconds(tmp_path, "1s")
    grid = pd.Series(minutes(D)[:10]) + pd.Timedelta(minutes=1)
    assert screen.signal_values(tmp_path, "fut_ofi", "NIFTY", D, D, grid)["v"].tolist() == [60.0 * m for m in range(1, 11)]
