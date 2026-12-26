"""The option history may only use strikes that could have been chosen by that minute (SCRUM-400).

The expired-options backfill stores the strikes around the index's range up to expiry, so before the fix an early day's rows depended on
where the index went later."""

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from data_layer.upstox.backfill import strike_band
from signals import catalogue                                              # noqa: F401 -- registers the signals
from signals.framework import Context
from signals.lakeio import load_raw
from signals.options.core import INDEX_SYMBOL
from signals.options.knowable import STEPS, knowable_strikes, range_from

EXPIRY = date(2026, 3, 24)
DAYS = [d.date() for d in pd.bdate_range("2026-03-03", "2026-03-24")]
JUMP = DAYS[8]                                             # the index leaves its range here and never comes back


def minutes(d, n=30):
    return pd.date_range(pd.Timestamp(d) + pd.Timedelta(hours=3, minutes=45), periods=n, freq="min")


def index_minutes(after: float) -> pd.DataFrame:
    """24000 to 24010 each day; from JUMP on, around `after`."""
    out = []
    for d in DAYS:
        ts = minutes(d)
        close = (24000.0 if d < JUMP else after) + np.arange(len(ts)) % 11
        out.append(pd.DataFrame({"ts": ts, "symbol": INDEX_SYMBOL["NIFTY"], "open": close, "high": close, "low": close, "close": close, "volume": 0, "oi": None}))
    return pd.concat(out, ignore_index=True)


def stored_options(index: pd.DataFrame) -> pd.DataFrame:
    """What the backfill stores after expiry: every day has every strike of the band around the whole window's range."""
    lo, hi = strike_band(np.arange(20000, 28001, 50.0), index["low"].min(), index["high"].max(), STEPS["NIFTY"])
    rows = []
    for d in DAYS:
        for k in np.arange(lo, hi + 1, 50.0):
            for cp in ("CE", "PE"):
                ts = minutes(d)
                px = max(5.0, 200.0 - abs(k - 24000.0) / 5)
                rows.append(pd.DataFrame({"ts": ts, "symbol": f"NIFTY_{k:.0f}_{cp}_24_MAR_26", "open": px, "high": px, "low": px, "close": px,
                                          "volume": int(k) % 97 + (7 if cp == "CE" else 11), "oi": 1000.0 + k % 313}))
    return pd.concat(rows, ignore_index=True)


def strikes_of(df: pd.DataFrame) -> set:
    return set(df["symbol"].str.split("_").str[1].astype(float))


def before(df: pd.DataFrame, day) -> pd.DataFrame:
    return df[df["ts"] < pd.Timestamp(day)].reset_index(drop=True)


def write_lake(lake, index, options):
    bars = pd.concat([index, options], ignore_index=True).assign(market="IN")
    bars["oi"] = pd.to_numeric(bars["oi"])
    for d, g in bars.groupby(bars["ts"].dt.date):
        folder = lake / "bars" / "interval=1m" / f"date={d}"
        folder.mkdir(parents=True)
        g.to_parquet(folder / "bars.parquet", index=False)
    return lake


def test_a_strike_enters_only_when_the_index_has_come_near_it():
    index = index_minutes(24600.0)
    out = knowable_strikes(stored_options(index), index, "NIFTY")
    assert strikes_of(before(out, JUMP)) == set(np.arange(23750.0, 24301.0, 50.0))              # 24000 - 5 x 50 to 24050 + 5 x 50
    assert strikes_of(out[out["ts"] >= pd.Timestamp(JUMP)]) == set(np.arange(23750.0, 24901.0, 50.0))   # the range only widens


def test_the_range_grows_minute_by_minute_with_the_bar_itself():
    index = index_minutes(24000.0)
    t = index["ts"].iloc[-10]
    index.loc[index["ts"] >= t, ["high", "close"]] = 24480.0
    opt = stored_options(index)
    out = knowable_strikes(opt, index, "NIFTY")
    far = out[out["symbol"] == "NIFTY_24700_CE_24_MAR_26"]
    assert len(opt[opt["symbol"] == "NIFTY_24700_CE_24_MAR_26"]) > 10 and far["ts"].min() == t and len(far) == 10


@pytest.mark.parametrize("after", [24600.0, 23300.0])
def test_a_later_move_changes_no_earlier_row(after):
    """The heart of it: the same early days, stored after two different futures, must read the same."""
    moved, flat = index_minutes(after), index_minutes(24000.0)
    a, b = (before(knowable_strikes(stored_options(i), i, "NIFTY"), JUMP) for i in (moved, flat))
    assert len(before(stored_options(moved), JUMP)) > len(before(stored_options(flat), JUMP))   # what the lake holds does differ
    key = ["symbol", "ts"]
    pd.testing.assert_frame_equal(a.sort_values(key).reset_index(drop=True), b.sort_values(key).reset_index(drop=True))


def test_cutting_the_data_at_any_minute_changes_no_earlier_row():
    index = index_minutes(24600.0)
    opt = stored_options(index)
    whole = knowable_strikes(opt, index, "NIFTY")
    for cut in (pd.Timestamp(JUMP), pd.Timestamp(JUMP) + pd.Timedelta(hours=3, minutes=52), pd.Timestamp(DAYS[3])):
        part = knowable_strikes(opt[opt["ts"] < cut], index[index["ts"] < cut], "NIFTY")
        pd.testing.assert_frame_equal(part, before(whole, cut))


def test_the_loader_applies_it_with_the_range_from_the_start_of_the_window(tmp_path):
    """The index reached 24600 only on JUMP: a later day read alone still knows the strikes up there, an earlier one never does."""
    index = index_minutes(24600.0)
    index.loc[index["ts"].dt.date > JUMP, ["open", "high", "low", "close"]] = 24000.0
    lake = write_lake(tmp_path, index, stored_options(index))
    early = load_raw(lake, "NIFTY", DAYS[5], DAYS[5], option_from=DAYS[5], ticks=False, stocks=False)
    late = load_raw(lake, "NIFTY", DAYS[12], DAYS[12], option_from=DAYS[12], ticks=False, stocks=False)
    assert max(strikes_of(early["opt_1m"])) == 24300.0 and max(strikes_of(late["opt_1m"])) == 24900.0
    assert late["index_1m"]["ts"].min().date() == DAYS[12]                                      # the longer index read stays inside the reader


def test_a_put_call_ratio_of_an_early_day_does_not_know_the_later_price(tmp_path):
    values = []
    for name, after in (("up", 24600.0), ("flat", 24000.0)):
        index = index_minutes(after)
        lake = write_lake(tmp_path / name, index, stored_options(index))
        raw = load_raw(lake, "NIFTY", DAYS[0], DAYS[7], ticks=False, stocks=False)
        values.append(Context("NIFTY", raw, snaps="all").compute("pcr_near"))
    assert len(values[0]) > 100
    pd.testing.assert_frame_equal(*values)


def test_no_index_price_yet_and_other_edges(caplog):
    index = index_minutes(24000.0)
    opt = stored_options(index)
    late = index[index["ts"].dt.date > DAYS[0]]
    assert before(knowable_strikes(opt, late, "NIFTY"), DAYS[1]).empty and "no index price" in caplog.text
    assert knowable_strikes(opt.iloc[:0], index, "NIFTY").empty and knowable_strikes(None, index, "NIFTY") is None
    lone = opt[opt["symbol"] == "NIFTY_24000_CE_24_MAR_26"]
    assert len(knowable_strikes(lone, index, "NIFTY")) == len(lone)
    far = lone.assign(symbol="NIFTY_25000_CE_24_MAR_26")                                        # one strike, far away: not kept for lack of a step
    assert knowable_strikes(far, index, "NIFTY").empty
    assert range_from("BANKNIFTY", date(2026, 3, 24)) == date(2026, 3, 24) - timedelta(days=65)
