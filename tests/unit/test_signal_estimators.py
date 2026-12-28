"""residual_iv v3 (its 5-minute mean, SCRUM-345) and v4 (the median beta of 20 sessions, from the store where the history is short, SCRUM-413),
and volume_burst v3 (no zero baseline, SCRUM-345).  Each: what changed, the live engine against the whole-day batch (ADR-8), no look-ahead."""

import numpy as np
import pandas as pd
import pytest

from signals import catalogue  # noqa: F401
from signals.engine.core import replay as engine_replay
from signals.framework import REGISTRY, Context, check_prefix_invariance, join_days, write_output
from signals.live_runner import LiveRunner, daily_inputs
from signals.synthetic import make_raw
from tests.unit.test_live_runner import split_day, trim

IDS = ["residual_iv", "volume_burst"]
NEW = {"residual_iv": ["beta_prev", "residual", "d_iv_s", "residual_s"], "volume_burst": ["ratio"]}


@pytest.fixture(scope="module")
def raw():
    return make_raw()                             # ends on a Tuesday, an expiry: contracts near expiry on enough earlier days for a volume baseline


def betas(days, values) -> pd.DataFrame:
    d = [pd.Timestamp(x) for x in days]
    return pd.DataFrame({"underlying": "NIFTY", "date": [x.date() for x in d], "known_at": [x + pd.Timedelta(hours=10) for x in d],
                         "beta": np.asarray(values, float)})


@pytest.fixture(scope="module")
def older(raw):
    """Stored betas of 20 sessions before the option minutes start, so that every day has the ten residual_iv needs."""
    first = pd.to_datetime(raw["opt_1m"]["ts"]).min().normalize()
    return {"spot_vol_beta": betas(pd.bdate_range(end=first, periods=21)[:-1], np.linspace(-2, 3, 20))}


@pytest.fixture(scope="module")
def every_bar(raw, older):
    return Context("NIFTY", raw, snaps="all", stored=older)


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
    assert {s: REGISTRY[s][0].version for s in IDS} == {"residual_iv": 4, "volume_burst": 3}


# ---------------------------------------------------------------------------------------------- residual_iv
def test_smoothed_residual_iv_is_the_mean_of_the_last_five_one_minute_values(raw, older, every_bar):
    s = every_bar.compute("residual_iv")
    s = s[s["date"] == s["date"].max()].sort_values("known_at").set_index("known_at")
    for at in s.index[[0, 1, 2, 7, 60, 200]]:
        w = s[(s.index > at - pd.Timedelta(minutes=5)) & (s.index <= at)]
        for c in ("d_iv", "residual"):
            want = w[c].mean() if len(w) >= 3 else np.nan
            np.testing.assert_allclose(s.loc[at, f"{c}_s"], want, rtol=1e-9, equal_nan=True)
    # at the fixed times the mean still reads the minutes before, not the earlier fixed times
    f = Context("NIFTY", raw, stored=older).compute("residual_iv").merge(every_bar.compute("residual_iv"), on="known_at", suffixes=("", "_all"))
    assert len(f) > 5 and f["d_iv_s"].notna().any()
    np.testing.assert_allclose(f["d_iv_s"], f["d_iv_s_all"], rtol=1e-9, equal_nan=True)


# ---------------------------------------------------------------------------------------------- volume_burst
def test_no_burst_against_a_zero_baseline(raw, low_baseline):
    v = Context("NIFTY", raw, cache={"volume_slot_daily": low_baseline}).compute("volume_burst")
    assert len(v) > 200 and np.isfinite(v["ratio"]).all() and (v["pace"] > 0).all()


def test_a_day_with_only_zero_baselines_has_no_burst(raw, low_baseline):
    v = Context("NIFTY", raw, cache={"volume_slot_daily": low_baseline.assign(v5_mean=0.0)}).compute("volume_burst")
    assert v.empty


# ---------------------------------------------------------------------------------------------- live against batch, and no look-ahead
@pytest.mark.parametrize("sid", IDS)
def test_the_live_engine_gives_the_batch_values(raw, low_baseline, sid, tmp_path):
    """Bucket by bucket through the engine, with the short windows it keeps, against the whole day at once.  Every column checked has values."""
    hist, ticks, day = split_day(raw)
    base = low_baseline[pd.to_datetime(low_baseline["date"]) < day]
    whole = LiveRunner("NIFTY", hist, tick_window=pd.Timedelta(days=1), option_sessions=100, index_sessions=1000, windowed=False, ids=[sid])
    whole.fixed = whole._fixed_providers(day, volume_slot_daily=base)
    whole.ingest(ticks)
    whole.watermark = whole.watermark.floor("1min") + pd.Timedelta("1min")
    write_output(tmp_path, REGISTRY["spot_vol_beta"][0], Context("NIFTY", hist).compute("spot_vol_beta"))
    live = engine_replay("NIFTY", trim(hist), ticks, {sid: "1min"}, step="5min", volume_slot_daily=base,
                         daily_signals=daily_inputs("NIFTY", trim(hist), [sid], tmp_path))
    keys = ["known_at", "expiry", "strike", "cp"] if sid == "volume_burst" else ["known_at"]
    a, b = (x.sort_values(keys).reset_index(drop=True) for x in (whole.cycle(), live))
    assert len(a) == len(b) > 100, (len(a), len(b))
    for c in NEW[sid]:
        assert a[c].notna().sum() > 100, c
        np.testing.assert_allclose(a[c].astype(float), b[c].astype(float), rtol=1e-9, atol=1e-12, equal_nan=True, err_msg=c)


def test_residual_iv_uses_the_median_beta_of_twenty_earlier_sessions(raw):
    day = pd.to_datetime(raw["opt_1m"]["ts"]).dt.normalize().max()
    before = pd.bdate_range(end=day, periods=31)[:-1]
    values = np.random.default_rng(1).normal(0, 3, 30)
    values[25] = np.nan                                          # a session without a beta is not one of the twenty
    beta = betas(list(before) + [day, day + pd.Timedelta(days=1)], list(values) + [1e6, 1e6])      # the day itself and a later one: never read
    r = Context("NIFTY", raw, snaps="all", signals={"spot_vol_beta": beta}).compute("residual_iv")
    r = r[r["date"] == day.date()]
    assert len(r) > 100
    np.testing.assert_allclose(r["beta_prev"], np.median(values[~np.isnan(values)][-20:]))
    np.testing.assert_allclose(r["residual"], r["d_iv"] - r["beta_prev"] * r["ret"], atol=1e-12)


@pytest.mark.parametrize("n, rows", [(9, False), (10, True)])
def test_residual_iv_needs_ten_betas(raw, n, rows):
    day = pd.to_datetime(raw["opt_1m"]["ts"]).dt.normalize().max()
    beta = betas(pd.bdate_range(end=day, periods=n + 1)[:-1], np.arange(n))
    r = Context("NIFTY", raw, snaps="all", signals={"spot_vol_beta": beta}).compute("residual_iv")
    assert bool((r["date"] == day.date()).any() if len(r) else False) == rows


def test_a_short_history_takes_the_older_betas_from_the_store(raw, tmp_path):
    """The live history holds a week of option minutes, and none of a monthly contract before its expiry: on 28 Dec 2026 BANKNIFTY had no beta."""
    whole = Context("NIFTY", raw).compute("spot_vol_beta")
    write_output(tmp_path, REGISTRY["spot_vol_beta"][0], whole)
    for hist in (trim(raw, 2), {**raw, "opt_1m": raw["opt_1m"].iloc[:0]}):
        got = daily_inputs("NIFTY", hist, ["residual_iv"], tmp_path)["spot_vol_beta"]
        assert list(got["date"]) == list(whole["date"])
        np.testing.assert_allclose(got["beta"], whole["beta"], rtol=1e-9)
        assert len(daily_inputs("NIFTY", hist, ["residual_iv"])["spot_vol_beta"]) < 3


def test_a_day_computed_now_wins_over_its_stored_row():
    own, old = betas(["2026-03-03", "2026-03-04"], [3, 4]), betas(["2026-03-02", "2026-03-03", "2026-03-05"], [20, 30, 50])
    assert list(join_days(own, old)["beta"]) == [20, 3, 4, 50]
    assert join_days(own, None) is own and list(join_days(own.iloc[:0], old)["beta"]) == [20, 30, 50]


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
