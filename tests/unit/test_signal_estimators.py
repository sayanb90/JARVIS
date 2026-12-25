"""The better estimates of three signals (SCRUM-345): residual_iv v3, volume_burst v3, vrp_intraday v2.  Each: what the new columns are, the
live engine against the whole-day batch (ADR-8), and no look-ahead."""

import numpy as np
import pandas as pd
import pytest

from analytics import realised
from signals import catalogue  # noqa: F401
from signals.engine.core import replay as engine_replay
from signals.framework import REGISTRY, Context, check_prefix_invariance
from signals.live_runner import LiveRunner
from signals.synthetic import make_raw
from tests.unit.test_live_runner import split_day, trim

IDS = ["residual_iv", "volume_burst", "vrp_intraday"]
NEW = {"residual_iv": ["d_iv_s", "residual_s"], "volume_burst": ["minute_ratio", "minute_ratio_s"], "vrp_intraday": ["rv_cum_bv", "rv_so_far_bv"]}


@pytest.fixture(scope="module")
def raw():
    return make_raw()                             # ends on a Tuesday, an expiry: contracts near expiry on enough earlier days for a volume baseline


@pytest.fixture(scope="module")
def monday():
    return make_raw(end="2026-03-30")             # not an expiry: it has a time-of-day profile (the data holds too few expiries for one)


@pytest.fixture(scope="module")
def every_bar(raw):
    return Context("NIFTY", raw, snaps="all")


@pytest.fixture(scope="module")
def low_baseline(raw):
    """The volume baseline at a sixth of its value, so that many contracts burst, and at zero for the puts of one band."""
    b = Context("NIFTY", raw).get("volume_slot_daily").copy()
    b["v5_mean"] /= 6
    zero = (b["cp"] == "P") & (b["band"] == b.loc[(b["cp"] == "P") & (b["band"] < -1), "band"].max())
    assert zero.any()
    b.loc[zero, "v5_mean"] = 0.0
    return b


def test_the_versions():
    assert {s: REGISTRY[s][0].version for s in IDS} == {"residual_iv": 3, "volume_burst": 3, "vrp_intraday": 2}


# ---------------------------------------------------------------------------------------------- residual_iv
def test_smoothed_residual_iv_is_the_mean_of_the_last_five_one_minute_values(raw, every_bar):
    s = every_bar.compute("residual_iv")
    s = s[s["date"] == s["date"].max()].sort_values("known_at").set_index("known_at")
    for at in s.index[[0, 1, 2, 7, 60, 200]]:
        w = s[(s.index > at - pd.Timedelta(minutes=5)) & (s.index <= at)]
        for c in ("d_iv", "residual"):
            want = w[c].mean() if len(w) >= 3 else np.nan
            np.testing.assert_allclose(s.loc[at, f"{c}_s"], want, rtol=1e-9, equal_nan=True)
    # at the fixed times the mean still reads the minutes before, not the earlier fixed times
    f = Context("NIFTY", raw).compute("residual_iv").merge(every_bar.compute("residual_iv"), on="known_at", suffixes=("", "_all"))
    assert len(f) > 5 and f["d_iv_s"].notna().any()
    np.testing.assert_allclose(f["d_iv_s"], f["d_iv_s_all"], rtol=1e-9, equal_nan=True)


# ---------------------------------------------------------------------------------------------- volume_burst
def test_no_burst_against_a_zero_baseline_and_one_value_for_the_minute(raw, low_baseline):
    v = Context("NIFTY", raw, cache={"volume_slot_daily": low_baseline}).compute("volume_burst")
    assert len(v) > 200 and np.isfinite(v["ratio"]).all() and (v["pace"] > 0).all()
    per = v.groupby("ts")
    assert (per.size() > 1).any() and (per["minute_ratio"].nunique() == 1).all() and (per["minute_ratio_s"].nunique() == 1).all()
    np.testing.assert_allclose(per["minute_ratio"].first(), per["ratio"].median())
    m = per["minute_ratio"].first()
    for at in m.index[[0, 5, 50, -1]]:
        w = m[(m.index > at - pd.Timedelta(minutes=5)) & (m.index <= at)]
        np.testing.assert_allclose(per["minute_ratio_s"].first()[at], w.mean())


def test_a_day_with_only_zero_baselines_has_no_burst(raw, low_baseline):
    v = Context("NIFTY", raw, cache={"volume_slot_daily": low_baseline.assign(v5_mean=0.0)}).compute("volume_burst")
    assert v.empty


# ---------------------------------------------------------------------------------------------- vrp_intraday
def test_bipower_variance_ignores_one_jump_minute_and_is_empty_at_the_open(monday):
    idx = monday["index_1m"].copy()
    day = pd.to_datetime(idx["ts"]).dt.normalize().max()
    jump = pd.to_datetime(idx["ts"]) >= day + pd.Timedelta(hours=6)
    idx.loc[jump, ["open", "high", "low", "close"]] *= 1.01                       # up 1 % in one minute, on the last day
    a = Context("NIFTY", monday, snaps="all").compute("vrp_intraday").set_index("known_at")
    b = Context("NIFTY", {**monday, "index_1m": idx}, snaps="all").compute("vrp_intraday").set_index("known_at")
    at = day + pd.Timedelta(hours=7)
    assert b.loc[at, "rv_so_far_ratio"] > 2 * a.loc[at, "rv_so_far_ratio"]
    assert b.loc[at, "rv_so_far_bv"] < 1.35 * a.loc[at, "rv_so_far_bv"]
    today = a[a["date"] == day.date()].sort_index()
    first = day + pd.Timedelta(hours=3, minutes=45 + 5)
    assert today.loc[today.index <= first, "rv_so_far_bv"].isna().all()
    assert today.loc[today.index > first + pd.Timedelta(minutes=1), "rv_so_far_bv"].notna().all()


def test_bipower_variance_at_the_close_is_the_daily_measure(monday):
    v = Context("NIFTY", monday, snaps="all").compute("vrp_intraday").sort_values("known_at").groupby("date").tail(1).set_index("date")
    d = realised.daily_measures(monday["index_1m"]).set_index("date")["bv"]
    assert len(v) > 5
    np.testing.assert_allclose(v["rv_cum_bv"], d.loc[v.index], rtol=1e-9)


# ---------------------------------------------------------------------------------------------- live against batch, and no look-ahead
@pytest.mark.parametrize("sid", IDS)
def test_the_live_engine_gives_the_batch_values(raw, monday, low_baseline, sid):
    """Bucket by bucket through the engine, with the short windows it keeps, against the whole day at once.  Every new column has values."""
    hist, ticks, day = split_day(monday if sid == "vrp_intraday" else raw)
    base = low_baseline[pd.to_datetime(low_baseline["date"]) < day]
    whole = LiveRunner("NIFTY", hist, tick_window=pd.Timedelta(days=1), option_sessions=100, index_sessions=1000, windowed=False, ids=[sid])
    whole.fixed = whole._fixed_providers(day, volume_slot_daily=base)
    whole.ingest(ticks)
    whole.watermark = whole.watermark.floor("1min") + pd.Timedelta("1min")
    live = engine_replay("NIFTY", trim(hist), ticks, {sid: "1min"}, step="5min", volume_slot_daily=base)
    keys = ["known_at", "expiry", "strike", "cp"] if sid == "volume_burst" else ["known_at"]
    a, b = (x.sort_values(keys).reset_index(drop=True) for x in (whole.cycle(), live))
    assert len(a) == len(b) > 100, (len(a), len(b))
    for c in NEW[sid]:
        assert a[c].notna().sum() > 100, c
        np.testing.assert_allclose(a[c].astype(float), b[c].astype(float), rtol=1e-9, atol=1e-12, equal_nan=True, err_msg=c)


def test_residual_iv_uses_the_newest_beta_before_the_day_when_the_day_has_none_yet(raw):
    """v2 looked for a beta row of the day itself.  A live session has none, so residual_iv had no live value from 3 Nov 2026 on."""
    whole = Context("NIFTY", raw, snaps="all")
    beta = whole.compute("spot_vol_beta")
    day = beta["date"].max()
    live = Context("NIFTY", raw, snaps="all", signals={"spot_vol_beta": beta[beta["date"] < day]}).compute("residual_iv")
    a, b = (x[x["date"] == day].reset_index(drop=True) for x in (whole.compute("residual_iv"), live))
    assert len(a) > 100
    pd.testing.assert_frame_equal(a, b)
    assert (b["beta_prev"] == beta[beta["date"] < day].sort_values("date")["beta"].iloc[-1]).all()


@pytest.mark.parametrize("sid", IDS)
def test_no_look_ahead(raw, sid):
    day = pd.to_datetime(raw["opt_1m"]["ts"]).dt.normalize().max()
    if sid == "volume_burst":                                    # ten times the volume on the last day: many bursts, the baseline as computed
        o = raw["opt_1m"].copy()
        o.loc[pd.to_datetime(o["ts"]) >= day, "volume"] *= 10
        raw = {**raw, "opt_1m": o}
        assert (Context("NIFTY", raw).compute(sid)["ts"] >= day).sum() > 100
    for cut in (day + pd.Timedelta(hours=4, minutes=3), day + pd.Timedelta(hours=7, minutes=31)):
        ok, msg = check_prefix_invariance(sid, "NIFTY", raw, cut, snaps="all")
        assert ok, msg
