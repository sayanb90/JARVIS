"""The live runner (SCRUM-197): replaying a day bucket by bucket gives the batch values for every live signal, stays bounded in memory,
and falls back from 10 s to 1 m when cycles overrun."""

import numpy as np
import pandas as pd
import pytest

from signals import catalogue  # noqa: F401
from signals.framework import REGISTRY, Context, write_output
from signals.live_runner import LiveRunner, bar_volume, daily_inputs, live_signal_ids, replay, ticks_to_bars
from signals.options.core import INDEX_SYMBOL, VIX_SYMBOL
from signals.synthetic import make_raw


def split_day(raw: dict):
    """(history before the last tick day, that day's ticks with the index and VIX as one tick a minute, the day)."""
    t = raw["ticks_fo"].copy()
    day = pd.to_datetime(t["fts"]).dt.normalize().max()
    hist = {}
    for k, df in raw.items():
        if df is None or not len(df) or k == "ticks_fo":
            continue
        if "ts" in df.columns:
            hist[k] = df[pd.to_datetime(df["ts"]) < day].reset_index(drop=True)
        elif "known_at" in df.columns:
            hist[k] = df[pd.to_datetime(df["known_at"]) < day].reset_index(drop=True)
        else:
            hist[k] = df
    today = t[pd.to_datetime(t["fts"]).dt.normalize() == day]
    idx = []
    for name, sym in (("index_1m", INDEX_SYMBOL["NIFTY"]), ("vix_1m", VIX_SYMBOL)):
        b = raw[name]
        b = b[pd.to_datetime(b["ts"]).dt.normalize() == day]
        idx.append(pd.DataFrame({"fts": pd.to_datetime(b["ts"]) + pd.Timedelta(seconds=59), "symbol": sym, "ltp": b["close"].to_numpy()}))
    ticks = pd.concat([today] + idx, ignore_index=True)
    ticks["ts"] = ticks["fts"]
    return hist, ticks, day


def batch_reference(hist, ticks, sid, bucket="1min"):
    """What the batch computes for the day with all of the day's ticks at once, the bars built the same way."""
    r = LiveRunner("NIFTY", hist, bucket=bucket, ids=[sid])
    r.ingest(ticks)
    r.watermark = r.watermark.floor(bucket) + pd.Timedelta(bucket)
    return r.cycle()


@pytest.fixture(scope="module")
def day():
    return split_day(make_raw())


def trim(hist: dict, days: int = 3) -> dict:
    """Option and future minutes of the last `days` sessions only, as history_for loads them (index minutes stay whole)."""
    out = dict(hist)
    for k in ("opt_1m",):                                    # history_for trims options only; futures keep 400 days
        df = hist.get(k)
        if df is not None and len(df):
            d = pd.to_datetime(df["ts"]).dt.normalize()
            out[k] = df[d >= sorted(d.unique())[-days]]
    return out


@pytest.fixture(scope="module")
def replayed(day, tmp_path_factory):
    hist, ticks, _ = day
    # live loads the 20-session volume baseline at the open (slot_volume_history) and the daily betas from the store: give the replay the same
    store, whole = tmp_path_factory.mktemp("store"), Context("NIFTY", hist)
    write_output(store, REGISTRY["spot_vol_beta"][0], whole.compute("spot_vol_beta"))
    return replay("NIFTY", trim(hist), ticks, step="5min", volume_slot_daily=whole.get("volume_slot_daily"),
                  daily_signals=daily_inputs("NIFTY", trim(hist), live_signal_ids(), store))


@pytest.fixture(scope="module")
def batch(day):
    """The batch for the day: every live signal, all the day's ticks at once."""
    hist, ticks, _ = day
    r = LiveRunner("NIFTY", hist, tick_window=pd.Timedelta(days=1), option_sessions=100, index_sessions=1000,
                   windowed=False)   # nothing trimmed
    r.ingest(ticks)
    r.watermark = r.watermark.floor("1min") + pd.Timedelta("1min")
    return r.cycle()


def _same(a: pd.DataFrame, b: pd.DataFrame, sid: str):
    keys = [c for c in ("ts", "known_at", "snap", "symbol", "expiry", "strike", "cp") if c in a.columns and c in b.columns]
    a = a.drop(columns=["signal", "bucket", "underlying"], errors="ignore").sort_values(keys, kind="stable").reset_index(drop=True)
    b = b.drop(columns=["signal", "bucket", "underlying"], errors="ignore").sort_values(keys, kind="stable").reset_index(drop=True)
    assert len(a) == len(b), f"{sid}: {len(a)} replayed rows, {len(b)} batch rows"
    for c in a.columns:
        if pd.api.types.is_numeric_dtype(a[c]) and not pd.api.types.is_bool_dtype(a[c]):
            np.testing.assert_allclose(a[c].to_numpy(float), b[c].to_numpy(float), rtol=1e-9, atol=1e-12, equal_nan=True, err_msg=f"{sid}.{c}")
        else:
            assert a[c].astype(str).tolist() == b[c].astype(str).tolist(), f"{sid}.{c}"


@pytest.mark.parametrize("sid", live_signal_ids())
def test_replay_equals_batch(replayed, batch, sid):
    """Bucket by bucket with three sessions of option history (as live loads it) against the whole day at once with the full history."""
    ref = batch[batch["signal"] == sid] if len(batch) else batch
    got = replayed[replayed["signal"] == sid] if len(replayed) else replayed
    if ref.empty:
        assert got.empty, f"{sid}: replay wrote rows the batch does not have"
        pytest.skip(f"{sid}: no rows on the synthetic day")
    _same(got, ref, sid)


def test_only_closed_buckets_are_written(day):
    hist, ticks, d = day
    r = LiveRunner("NIFTY", hist, ids=["vrp", "fut_ofi"])
    cut = d + pd.Timedelta(hours=5, minutes=0, seconds=30)
    r.ingest(ticks[pd.to_datetime(ticks["fts"]) <= cut])
    rows = r.cycle()
    assert len(rows) and (pd.to_datetime(rows["known_at"]) <= cut.floor("min")).all()


def test_ticks_are_kept_for_the_window_only(day):
    hist, ticks, d = day
    r = LiveRunner("NIFTY", hist, ids=["fut_ofi"])
    for _, g in ticks.groupby(pd.to_datetime(ticks["fts"]).dt.floor("10min")):
        r.ingest(g)
    span = pd.to_datetime(r.ticks["fts"]).max() - pd.to_datetime(r.ticks["fts"]).min()
    assert span <= pd.Timedelta(minutes=41)
    assert r.bars["ts"].dt.normalize().nunique() == 1 and len(r.bars)


def test_bars_do_not_depend_on_how_ticks_arrive(day):
    _, ticks, _ = day
    one = ticks_to_bars(ticks, "1min")
    r = LiveRunner("NIFTY", {"contracts": make_raw()["contracts"]}, ids=["fut_ofi"])
    for _, g in ticks.groupby(pd.to_datetime(ticks["fts"]).dt.floor("3min")):
        r.ingest(g)
    many = r.bars.sort_values(["ts", "symbol"]).reset_index(drop=True)
    one = one[one["symbol"].isin(many["symbol"])].sort_values(["ts", "symbol"]).reset_index(drop=True)
    pd.testing.assert_frame_equal(one[["ts", "symbol", "close", "vol_last"]], many[["ts", "symbol", "close", "vol_last"]])
    assert (bar_volume(many) >= 0).all()


def test_fallback_after_three_overruns():
    r = LiveRunner("NIFTY", {"contracts": pd.DataFrame()}, ids=["fut_ofi"])
    assert not r.check_budget(12.0, 10.0) and not r.check_budget(11.0, 10.0)
    assert not r.check_budget(3.0, 10.0)                       # a fast cycle resets the count
    assert [r.check_budget(12.0, 10.0) for _ in range(3)] == [False, False, True]


def test_every_live_signal_declares_a_short_lookback():
    """Owner rule of 14 Nov 2026: a few minutes of today's options data at most; anything over 5 minutes carries a written reason."""
    from signals.lookbacks import LONGER_THAN, LOOKBACK, lookback
    assert set(live_signal_ids()) <= set(LOOKBACK), set(live_signal_ids()) - set(LOOKBACK)
    for sid in live_signal_ids():
        lb, why = LOOKBACK[sid]
        assert lookback(sid) <= pd.Timedelta(minutes=10), sid
        if lookback(sid) > LONGER_THAN:
            assert len(why) > 120, f"{sid}: a lookback over 5 minutes needs its reason written out"
