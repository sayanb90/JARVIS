"""A market holiday leaves nothing behind: the feeds and the live jobs do not run, and what an earlier version stored on 10 Nov, 24 Nov and
25 Dec 2026 (the last prices, sent again at every connection) is never read as a session."""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from data_layer import market_calendar as mc
from data_layer.upstox import feed

XMAS = date(2026, 12, 25)                                                          # a Friday
THU, MON = date(2026, 12, 24), date(2026, 12, 28)
HOLIDAYS = [{"date": "2026-11-08", "description": "Diwali Laxmi Pujan", "holiday_type": "SPECIAL_TIMING", "closed_exchanges": [], "open_exchanges": ["NSE", "NFO"]},
            {"date": "2026-08-26", "description": "Id-E-Milad", "holiday_type": "SETTLEMENT_HOLIDAY", "closed_exchanges": ["CDS"], "open_exchanges": ["NSE", "NFO"]},
            {"date": "2026-12-25", "description": "Christmas", "holiday_type": "TRADING_HOLIDAY", "closed_exchanges": ["NSE", "NFO"], "open_exchanges": []}]


@pytest.fixture()
def lake(tmp_path, monkeypatch):
    """A lake whose calendar lists Christmas; also the default lake of the modules under test."""
    import data_layer.lake as lake_mod
    root = tmp_path / "lake"
    mc.save(HOLIDAYS, root, now=datetime(2026, 12, 25, 3, 0))
    monkeypatch.setattr(lake_mod, "LAKE_DIR", root)
    return root


def at(monkeypatch, *when):
    """The clock of the feed and of every `today` the jobs ask for."""
    now = datetime(*when)
    monkeypatch.setattr(feed, "utcnow", lambda: now)
    monkeypatch.setattr(mc, "utc_today", lambda: now.date())


# -- the calendar --------------------------------------------------------------------------------------------------
def test_only_listed_trading_holidays_count(lake, tmp_path):
    assert mc.holidays(lake) == {XMAS}                                              # not the Muhurat session, nor a settlement holiday
    assert mc.holidays() == {XMAS}                                                  # the default lake
    assert mc.holidays(tmp_path / "no-calendar") == frozenset()                     # no calendar: nothing is skipped
    assert "Christmas" in mc.closed_today_line(XMAS, lake) and mc.closed_today_line(THU, lake) is None


# -- the feeds -----------------------------------------------------------------------------------------------------
def test_next_window_goes_past_a_holiday():
    now = datetime(2026, 12, 24, 10, 6)                                             # Thursday, after the session
    assert feed.next_window(now)[0].date() == XMAS
    assert feed.next_window(now, {XMAS})[0] == datetime(2026, 12, 28, 3, 40)
    assert feed.next_window(datetime(2026, 12, 25, 5, 0), {XMAS})[0].date() == MON    # started in the middle of the holiday


def test_the_daemon_waits_over_the_holiday(lake, monkeypatch, caplog):
    at(monkeypatch, 2026, 12, 25, 5, 0)

    async def main():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(feed.run_forever(lambda: pytest.fail("a session on a holiday")), timeout=0.2)
    with caplog.at_level("INFO"):
        asyncio.run(main())
    assert "waiting for 2026-12-28 03:40:00" in caplog.text


def test_the_daemon_reads_the_calendar_again_after_waiting(lake, monkeypatch):
    """The feed starts waiting on Thursday evening; a holiday added to the calendar meanwhile must still count."""
    mc.save([], lake)
    clock = iter([datetime(2026, 12, 25, 3, 39, 59, 990000)] + [datetime(2026, 12, 25, 3, 40)] * 50)
    monkeypatch.setattr(feed, "utcnow", lambda: next(clock))

    async def main():
        task = asyncio.create_task(feed.run_forever(lambda: pytest.fail("a session on a holiday")))
        await asyncio.sleep(0)
        mc.save(HOLIDAYS, lake)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(task, timeout=0.3)
    asyncio.run(main())


@pytest.mark.parametrize("when,runs", [((2026, 12, 25, 3, 40), 0), ((2026, 12, 28, 3, 40), 1)])
def test_a_once_feed_ends_well_on_a_holiday(lake, monkeypatch, caplog, when, runs):
    at(monkeypatch, *when)
    started = []

    async def session(make, once):
        started.append(once)
    monkeypatch.setattr(feed, "run_forever", session)
    monkeypatch.setattr(feed, "segment_key_map", lambda seg, fo_file=None: {"K": "X"})
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "T")
    monkeypatch.setattr(sys, "argv", ["feed", "--once"])
    with caplog.at_level("INFO"):
        feed.main()                                                                 # returns: exit 0, not a failed job
    assert len(started) == runs and ("Christmas" in caplog.text) == (runs == 0)


# -- the live jobs -------------------------------------------------------------------------------------------------
def test_engines_anchors_and_paper_do_not_start_on_a_holiday(lake, tmp_path, monkeypatch, capsys):
    import signals.__main__ as cli
    from signals import anchors, engine
    from signals.engine import core
    from trading import paper
    boom = lambda *a, **k: pytest.fail("started on a holiday")                      # noqa: E731
    for mod, name in ((core, "supervise"), (engine, "start"), (anchors, "build"), (paper, "run")):
        monkeypatch.setattr(mod, name, boom)
    at(monkeypatch, 2026, 12, 25, 3, 44)
    args = ["--lake", str(lake), "--root", str(tmp_path / "store")]
    assert cli.main(["live", "--underlying", "NIFTY", *args]) == 0
    assert anchors.main(["--underlying", "NIFTY", *args]) == 0                          # what `signals anchors` runs, under a memory cap
    assert paper.main(["paper", "--underlying", "NIFTY"]) == 0
    assert capsys.readouterr().out.count("Christmas") == 3


# -- what the lake returns -----------------------------------------------------------------------------------------
IDX = "NSE_INDEX:Nifty 50"


def _bars(folder, day, symbol, price):
    ts = pd.date_range(f"{day} 03:45", periods=5, freq="1min")
    p = folder / "interval=1m" / f"date={day}" / "bars.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"ts": ts, "symbol": symbol, "open": price, "high": price, "low": price, "close": price, "volume": 0, "oi": 0}).to_parquet(p)


def _ticks(lake, day, symbol="NIFTY_26000_CE_20261229"):
    ts = pd.date_range(f"{day} 03:45", periods=5, freq="1min")
    p = lake / "ticks" / "segment=fo" / f"date={day}" / "ticks.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"ts": ts, "fts": ts, "symbol": symbol, "ltp": 100.0, "vol_today": 1, "bid": 99.0, "ask": 101.0,
                  "bid_qty": 1, "ask_qty": 1, "oi": 1}).to_parquet(p)


def _days(df):
    return sorted(set(pd.to_datetime(df["ts"]).dt.date))


def test_stored_holiday_ticks_and_bars_are_not_read(lake):
    from backtester.spreads import tick_files
    from signals import lakeio
    for d in (THU, XMAS):
        _bars(lake / "bars_ticks", d, IDX, 26000.0)
        _bars(lake / "bars_ticks_opt", d, "NIFTY_26000_CE_20261229", 100.0)
        _bars(lake / "bars", d, "^VIX", 15.0)                                       # a world index trades on an Indian holiday: kept
        _ticks(lake, d)
    assert _days(lakeio.read_bars(lake, THU, XMAS, "symbol = ?", [IDX])) == [THU]
    assert _days(lakeio.read_bars(lake, THU, XMAS, "symbol LIKE 'NIFTY%'", option_ticks=True)) == [THU]
    assert _days(lakeio.read_bars(lake, THU, XMAS, "symbol = '^VIX'")) == [THU, XMAS]
    assert _days(lakeio.read_ticks(lake, THU, XMAS, "true")) == [THU]
    assert len(lakeio.read_option_minutes(lake, THU, ["NIFTY_26000_CE_20261229"])) == 5
    assert len(lakeio.read_option_minutes(lake, XMAS, ["NIFTY_26000_CE_20261229"])) == 0
    assert [f for f in tick_files(lake, THU, XMAS) if "2026-12-25" in f] == []


def test_no_bars_are_built_from_holiday_ticks(lake):
    from data_layer.bars_from_ticks import build_day
    for d in (THU, XMAS):
        _ticks(lake, d, IDX)
    assert build_day(lake, XMAS) == 0 and not (lake / "bars_ticks").exists()
    assert build_day(lake, THU) == 5                                                # the same ticks on a session give its bars


# -- the nightly history -------------------------------------------------------------------------------------------
def test_the_nightly_takes_the_last_session_not_the_holiday(lake, tmp_path):
    import signals.__main__ as cli
    from signals.health import latest_day
    from signals.nightly_proc import is_session_day
    for d in (THU, XMAS):
        _ticks(lake, d)
        _bars(lake / "bars", d, "^VIX", 15.0)
    assert cli.newest_tick_day(lake) == THU and latest_day(lake) == THU
    assert is_session_day(lake, THU) and not is_session_day(lake, XMAS)
    seen = []

    def job(lake, root, underlying, bars_day, tick_day, prov, log=print):
        seen.append((bars_day, tick_day))
        return {"rows": 1}
    res = cli.nightly(lake, tmp_path / "store", underlyings=("NIFTY",), isolate=False, job=job, log=lambda *a: None)
    assert seen == [(THU, THU)] and not res["failures"]
    with pytest.raises(SystemExit, match="Christmas"):
        cli.nightly(lake, tmp_path / "store", XMAS, underlyings=("NIFTY",), isolate=False, job=job, log=lambda *a: None)
    assert len(seen) == 1


def test_iv_gate_days_leave_the_holiday_out(lake):
    import signals.__main__ as cli
    for d in (THU, XMAS):
        _ticks(lake, d)
    assert cli.gate_days(lake, THU, XMAS, n=5) == [THU]


# -- the baselines of the next session ----------------------------------------------------------------------------
def test_stored_holiday_rows_are_no_session_of_a_baseline(lake, tmp_path):
    """Until 05:45 UTC the holiday's stale quotes took spread_gate's std to 7.6 times its real value, so z was far too small on the next days."""
    from signals.live_runner import load_baselines
    store, rng = tmp_path / "store", np.random.default_rng(1)

    def write(day, spread):
        ts = pd.date_range(f"{day} 03:45", periods=30, freq="1min")
        f = store / "signals" / "spread_gate" / "v1" / "intraday" / "bucket=1m" / "underlying=NIFTY" / f"date={day}" / "part.parquet"
        f.parent.mkdir(parents=True)
        pd.DataFrame({"ts": ts, "known_at": ts, "symbol": "C", "k": 0.0, "rel_spread": spread}).to_parquet(f)
    for i in range(1, 7):
        write(THU - timedelta(days=i - 1), 0.01 + rng.normal(0, 0.0005))
    want = load_baselines(store, "NIFTY", MON, ["spread_gate"], lake=lake)["spread_gate"]
    write(XMAS, 0.2)                                                                # the holiday's quotes: twenty times as wide
    pd.testing.assert_frame_equal(load_baselines(store, "NIFTY", MON, ["spread_gate"], lake=lake)["spread_gate"], want)
    pd.testing.assert_frame_equal(load_baselines(store, "NIFTY", MON, ["spread_gate"])["spread_gate"], want)      # the default lake's calendar
    (lake / "reference" / "market_calendar.json").write_text(json.dumps({"holidays": []}))
    assert load_baselines(store, "NIFTY", MON, ["spread_gate"], lake=lake)["spread_gate"]["base_std"].max() > 10 * want["base_std"].max()
