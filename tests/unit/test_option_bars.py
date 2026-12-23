"""SCRUM-363: 1-minute option bars from our own ticks, so a backtest can price a contract that has not expired."""

import json
import os
from datetime import date

import pandas as pd
import pytest

from data_layer import option_bars as ob
from signals.lakeio import read_bars

DAY = date(2026, 12, 17)
CE, PE, BN = "NIFTY_24000_CE_22_DEC_26", "NIFTY_24000_PE_22_DEC_26", "BANKNIFTY_52000_CE_29_DEC_26"
T0, T1, T2 = (pd.Timestamp(f"{DAY} 03:4{i}") for i in (5, 6, 7))


def ticks(symbol, rows, day=DAY):
    """rows: (HH:MM:SS, last price, day volume counter)."""
    return pd.DataFrame([{"symbol": symbol, "ts": pd.Timestamp(f"{day} {t}"), "fts": pd.Timestamp(f"{day} {t}"), "ltp": p, "vol_today": v,
                          "bid": (p or 1.0) - 0.5, "ask": (p or 1.0) + 0.5, "oi": 1000.0} for t, p, v in rows])


# yesterday's price and counter until the first trade at 03:45:10; the quote-only tick at 03:46:05 still shows the trade of 03:45
NIFTY_CE = [("03:40:02", 90.0, 5000.0), ("03:45:01", 90.0, 5000.0), ("03:45:10", 100.0, 75.0), ("03:45:30", 104.0, 150.0), ("03:45:50", 103.0, 300.0),
            ("03:46:05", 103.0, 300.0), ("03:46:20", 101.0, 375.0), ("03:46:40", 102.0, 450.0),
            ("03:47:10", 102.0, 450.0), ("09:59:59", 110.0, 525.0), ("10:00:01", 111.0, 600.0)]
NEVER_TRADED = [("03:40:02", 55.0, 800.0), ("03:45:20", 55.0, 800.0), ("09:00:00", 55.0, 800.0)]


def write(lake, day=DAY, frames=None):
    f = ob.tick_file(lake, day)
    f.parent.mkdir(parents=True, exist_ok=True)
    frames = [ticks(CE, NIFTY_CE), ticks(PE, NEVER_TRADED), ticks(BN, NIFTY_CE), ticks("NIFTY_FUT_29_DEC_26", NIFTY_CE)] if frames is None else frames
    pd.concat(frames, ignore_index=True).sample(frac=1, random_state=3).to_parquet(f, index=False)
    return f


@pytest.fixture
def lake(tmp_path):
    write(tmp_path)
    return tmp_path


def built(lake, symbol=CE, day=DAY):
    df = pd.read_parquet(ob.bars_file(lake, day))
    return df[df["symbol"] == symbol].set_index("ts")


# ------------------------------------------------------------------------------------------------------------------- the bars

def test_a_bar_holds_the_trades_of_its_minute(lake):
    assert ob.build_day(lake, DAY) == {"NIFTY": 4, "BANKNIFTY": 4}
    b = built(lake)
    assert list(b.index) == [T0, T1, T2, pd.Timestamp(f"{DAY} 09:59")]                          # nothing from 10:00 on
    cols = ["open", "high", "low", "close", "volume"]
    assert b.loc[T0, cols].tolist() == [100.0, 104.0, 100.0, 103.0, 300]                        # not yesterday's 90; the whole counter is today's
    assert b.loc[T1, cols].tolist() == [101.0, 102.0, 101.0, 102.0, 150]                        # opens at its own first trade, not at 103
    assert b.loc[T2, cols].tolist() == [102.0, 102.0, 102.0, 102.0, 0]                          # quotes only: flat, no volume
    assert set(b["src"]) == {"ticks"} and set(b["market"]) == {"IN"} and set(b["oi"]) == {1000.0}


def test_a_contract_that_did_not_trade_today_has_no_bars_and_futures_are_left_out(lake):
    ob.build_day(lake, DAY)
    assert set(pd.read_parquet(ob.bars_file(lake, DAY))["symbol"]) == {CE, BN}


def test_a_first_trade_larger_than_yesterdays_counter_counts_whole(tmp_path):
    rows = [("03:40:02", 90.0, 50.0), ("03:45:10", 100.0, 75.0), ("03:45:20", 101.0, 100.0)]
    write(tmp_path, frames=[ticks(CE, rows), ticks(BN, rows)])
    ob.build_day(tmp_path, DAY)
    assert built(tmp_path).loc[T0, ["open", "volume"]].tolist() == [100.0, 100]


def test_a_feed_that_starts_in_the_session_does_not_put_the_mornings_volume_in_one_minute(tmp_path):
    rows = [("07:54:02", 90.0, 90000.0), ("07:54:10", 91.0, 90075.0)]
    write(tmp_path, frames=[ticks(CE, rows), ticks(BN, rows)])
    ob.build_day(tmp_path, DAY)
    assert built(tmp_path).iloc[0][["open", "volume"]].tolist() == [91.0, 75]


def test_the_first_days_without_an_event_time_column(tmp_path):
    write(tmp_path, frames=[ticks(CE, NIFTY_CE).drop(columns="fts"), ticks(BN, NIFTY_CE).drop(columns="fts")])
    assert ob.build_day(tmp_path, DAY)["NIFTY"] == 4


# ------------------------------------------------------------------------------------------------------------------- who sees them

def test_only_a_reader_that_asks_gets_them_and_the_vendor_wins(lake):
    ob.build_day(lake, DAY)
    assert not len(read_bars(lake, DAY, DAY, "symbol = ?", [CE]))                               # signals, live engines and the IV gate
    assert len(read_bars(lake, DAY, DAY, "symbol = ?", [CE], option_ticks=True)) == 4
    vendor = lake / "bars" / "interval=1m" / f"date={DAY}" / "bars.parquet"
    vendor.parent.mkdir(parents=True)
    pd.DataFrame({"ts": [T0], "symbol": [CE], "open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5], "volume": [7], "oi": [8], "market": ["IN"]}
                 ).to_parquet(vendor, index=False)
    got = read_bars(lake, DAY, DAY, "symbol = ?", [CE], option_ticks=True).set_index("ts")
    assert len(got) == 4 and got.loc[T0, "close"] == 1.5 and got.loc[T1, "close"] == 102.0


def test_the_backtester_prices_an_option_from_them(lake):
    from backtester.data import Prices
    ob.build_day(lake, DAY)
    prices = Prices(lake, "NIFTY", DAY, DAY)
    assert prices.bars(CE, DAY)["open"].tolist() == [100.0, 101.0, 102.0, 110.0]


# ------------------------------------------------------------------------------------------------------------------- the job

def test_the_job_builds_what_is_missing_once_and_again_when_the_ticks_change(lake, capsys):
    write(lake, date(2026, 12, 16), [ticks(s, NIFTY_CE, date(2026, 12, 16)) for s in (CE, BN)])
    (lake / "ticks" / "segment=fo" / "date=2026-12-18").mkdir()                                 # not closed yet
    span = ["--lake", str(lake), "--to", "2026-12-18"]
    assert ob.main(["status", *span]) == 0 and "2 day(s) to build: 2026-12-16, 2026-12-17" in capsys.readouterr().out
    assert not ob.bars_file(lake, DAY).exists()
    assert ob.main(["build", *span]) == 0 and "option bars: 2 day(s) written" in capsys.readouterr().out
    assert ob.main(["build", *span]) == 0 and "option bars: 0 day(s) written" in capsys.readouterr().out
    later = ob.bars_file(lake, DAY).stat().st_mtime + 60
    os.utime(ob.tick_file(lake, DAY), (later, later))
    assert ob.missing_days(lake, ob.FIRST_DAY, date(2026, 12, 18)) == [DAY]


def test_a_failed_day_does_not_stop_the_others_and_fails_the_job(lake, capsys):
    write(lake, date(2026, 12, 16), [ticks(CE, NIFTY_CE, date(2026, 12, 16))])                  # BANKNIFTY is missing: not a whole day
    assert ob.main(["build", "--lake", str(lake), "--to", str(DAY)]) == 1
    out = capsys.readouterr().out
    assert "no option trades of BANKNIFTY" in out and "1 day(s) written, FAILED: 2026-12-16" in out
    assert ob.bars_file(lake, DAY).exists() and not ob.bars_file(lake, date(2026, 12, 16)).exists()


def test_a_holiday_with_a_tick_file_is_not_a_missing_day(lake):
    cal = lake / "reference" / "market_calendar.json"
    cal.parent.mkdir()
    cal.write_text(json.dumps({"fetched_at": "2026-12-23T03:00:06", "holidays": [
        {"date": str(DAY), "description": "x", "holiday_type": "TRADING_HOLIDAY", "closed_exchanges": ["NSE", "NFO"], "open_exchanges": []}]}))
    assert ob.missing_days(lake, ob.FIRST_DAY, DAY) == []
