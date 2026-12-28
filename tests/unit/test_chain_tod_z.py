"""Time-of-day scores of the chain signals (SCRUM-392): their rows have no bucket start, only `known_at`, the end of the bucket, so they were skipped
when the baseline was built and again when it was applied."""

import numpy as np
import pandas as pd
import pytest

from signals import normalise
from signals.engine import core
from signals.engine.core import OperatorEngine, _select
from signals.framework import REGISTRY, normalise_output
from signals.live_runner import load_baselines
from tests.unit.test_engine_v2 import _cut, day, dense_ticks, engine_replay, trim  # noqa: F401  (day is a fixture)

DAYS = pd.bdate_range("2026-03-02", periods=8)
TODAY = pd.Timestamp("2026-03-12")
LAYER = {"1s": "1s", "10s": "10s", "1min": "1m"}


def rows(day, bucket="1min", seed=0, n=30, ts=None):
    """A chain signal's stored rows of one session; `ts` None: the column holds no value (as stored), "none": no such column, "filled": the bucket start."""
    start = pd.Timestamp(day) + pd.Timedelta(hours=3, minutes=45) + pd.Timedelta(bucket) * np.arange(n)
    rng = np.random.default_rng(seed)
    df = pd.DataFrame({"known_at": start + pd.Timedelta(bucket), "date": pd.Timestamp(day).date(), "skew_25": 0.03 + 0.001 * rng.standard_normal(n),
                       "ofi": np.nan, "ofi_tod_z": np.nan})                           # a column of another signal: the live layers share one set
    if ts != "none":
        df["ts"] = start if ts == "filled" else pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
    return df


def write(store, sid, day, df, bucket="1min"):
    f = store / "signals" / sid / f"v{REGISTRY[sid][0].version}" / f"intraday/bucket={LAYER[bucket]}" / "underlying=NIFTY" / f"date={pd.Timestamp(day).date()}"
    f.mkdir(parents=True, exist_ok=True)
    df.to_parquet(f / "part.parquet", index=False)


@pytest.mark.parametrize("bucket", ["1s", "10s", "1min"])
def test_a_chain_signal_gets_the_baseline_of_its_bucket_starts(tmp_path, bucket):
    parts = [rows(d, bucket, i, n=700) for i, d in enumerate(DAYS)]
    for d, p in zip(DAYS, parts):
        write(tmp_path, "skew", d, p, bucket)
    got = load_baselines(tmp_path, "NIFTY", TODAY.date(), ["skew"], bucket)["skew"]
    full = pd.concat([rows(d, bucket, i, n=700, ts="filled") for i, d in enumerate(DAYS)], ignore_index=True)
    want = normalise.baseline(full, ["skew_25"])
    pd.testing.assert_frame_equal(got[want.columns], want)
    assert list(got.columns) == list(want.columns)                                   # nothing for the empty columns of other signals
    assert got.index[0] == pd.Timedelta(hours=3, minutes=45)                         # the first bucket belongs to the slot it starts in


def test_the_baseline_does_not_depend_on_how_the_bucket_start_was_stored(tmp_path):
    for kind in ("empty", "none", "filled", "mixed"):
        for i, d in enumerate(DAYS):
            write(tmp_path / kind, "skew", d, rows(d, seed=i, ts={"mixed": [None, "none", "filled"][i % 3], "empty": None}.get(kind, kind)))
    want = load_baselines(tmp_path / "filled", "NIFTY", TODAY.date(), ["skew"])["skew"]
    assert len(want)
    for kind in ("empty", "none", "mixed"):
        pd.testing.assert_frame_equal(load_baselines(tmp_path / kind, "NIFTY", TODAY.date(), ["skew"])["skew"], want)


def test_only_earlier_sessions_count_and_five_are_needed(tmp_path):
    for i, d in enumerate(DAYS):
        write(tmp_path, "skew", d, rows(d, seed=i))
    want = load_baselines(tmp_path, "NIFTY", TODAY.date(), ["skew"])["skew"]
    write(tmp_path, "skew", TODAY, rows(TODAY).assign(skew_25=9.0))                   # the day itself, and a later one
    write(tmp_path, "skew", TODAY + pd.Timedelta(days=1), rows(TODAY + pd.Timedelta(days=1)).assign(skew_25=9.0))
    pd.testing.assert_frame_equal(load_baselines(tmp_path, "NIFTY", TODAY.date(), ["skew"])["skew"], want)
    assert "skew" in load_baselines(tmp_path, "NIFTY", DAYS[5].date(), ["skew"]) and not len(
        load_baselines(tmp_path, "NIFTY", DAYS[4].date(), ["skew"]).get("skew", ()))


def test_a_signal_with_several_rows_a_moment_still_has_no_baseline(tmp_path):
    for i, d in enumerate(DAYS):
        write(tmp_path, "rr25", d, pd.concat([rows(d, seed=i), rows(d, seed=i + 50)], ignore_index=True))      # one row per expiry
    assert "rr25" not in load_baselines(tmp_path, "NIFTY", TODAY.date(), ["rr25"])


CHAIN = ["skew", "vrp", "gex", "pcr_near", "term_slope", "implied_move", "curvature"]


@pytest.fixture(scope="module")
def scored(day):                                                                     # noqa: F811
    """A replay without baselines, baselines made from its own rows on six earlier days, and the replay with them."""
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, 6)
    cad = {s: "10s" for s in CHAIN + ["fut_ofi"]}
    plain = engine_replay("NIFTY", trim(hist), t, cad, step="1min")
    base = {}
    for sid, g in plain.groupby("signal"):
        g = g.dropna(axis=1, how="all")
        cols = normalise.numeric_cols(g)
        at = pd.to_datetime(g["known_at"]) - pd.Timedelta("10s")
        h = [g[cols].mul(f).assign(ts=at - pd.Timedelta(days=i + 1)) for i, f in enumerate((1.0, 1.2, 0.7, 1.1, 0.9, 1.4))]
        base[sid] = normalise.baseline(pd.concat(h, ignore_index=True), cols)
    return hist, t, d, cad, plain, base, engine_replay("NIFTY", trim(hist), t, cad, step="1min", baselines={"10s": base})


def test_the_engine_scores_chain_signals_by_the_slot_the_bucket_starts_in(scored):
    hist, t, d, cad, plain, base, got = scored
    seen = 0
    for sid in sorted(set(plain["signal"])):
        a = plain[plain["signal"] == sid].dropna(axis=1, how="all").reset_index(drop=True)
        b = got[got["signal"] == sid].reset_index(drop=True)
        slot = (pd.to_datetime(a["known_at"]) - pd.Timedelta("10s")).dt.floor("5min") - d
        for c in normalise.numeric_cols(a):
            want = (a[c] - slot.map(base[sid][f"{c}__mean"])) / slot.map(base[sid][f"{c}__std"]).replace(0, np.nan)
            np.testing.assert_allclose(b[f"{c}_tod_z"].astype(float), want.astype(float), rtol=1e-9, atol=1e-12, err_msg=f"{sid} {c}")
            seen += int(want.notna().sum())
        pd.testing.assert_frame_equal(b[a.columns], a, check_dtype=False)            # every other column is as without a baseline
    assert seen > 100 and {"skew", "gex", "pcr_near", "fut_ofi"} <= set(plain["signal"])


def test_one_row_with_a_baseline_takes_the_fast_path_and_equals_the_general_one(day):   # noqa: F811
    """At 1 s about 20 signals a second have a baseline; the general path costs several times the fast one."""
    hist, _, d = day
    at = d + pd.Timedelta(hours=3, minutes=49, seconds=59)
    slots = pd.TimedeltaIndex([pd.Timedelta(hours=3, minutes=45), pd.Timedelta(hours=3, minutes=50)], name="_slot")
    b = pd.DataFrame({"a__mean": [1.0, 5.0], "a__std": [0.5, 0.1], "flat__mean": [2.0, 2.0], "flat__std": [0.0, 0.0], "gone__mean": [1.0, 1.0],
                      "gone__std": [1.0, 1.0]}, index=slots)
    for sid, key in (("skew", "date"), ("book_pressure", "ts")):
        eng = OperatorEngine("NIFTY", trim(hist), {sid: "1s"}, d, baselines={"1s": {sid: b}})
        g, upto = eng.groups["1s"], at + pd.Timedelta("1s")
        one = pd.DataFrame({key: [d.date() if key == "date" else at], "known_at": [upto], "a": [1.5], "flat": [2.5], "n": [3]})
        slow = eng._finish_rows(g, sid, _select(normalise_output(REGISTRY[sid][0], one, "NIFTY"), g.since, upto, eng.day, own=True))
        assert slow["a_tod_z"].iat[0] == 1.0 and np.isnan(slow["flat_tod_z"].iat[0]) and "gone_tod_z" not in slow
        eng._finish_rows = None                                                      # the general path would fail here
        pd.testing.assert_frame_equal(eng._emit(g, sid, one, upto), slow)
        pd.testing.assert_frame_equal(pd.DataFrame([eng._emit(g, sid, one, upto, as_row=True)]), slow, check_dtype=False)
        late = eng._emit(g, sid, one.assign(known_at=upto + pd.Timedelta(hours=9)), upto + pd.Timedelta(hours=9))
        assert np.isnan(late["a_tod_z"].iat[0]) if key == "date" else late["a_tod_z"].iat[0] == 1.0      # a slot the baseline does not have


def test_staged_rows_leave_out_the_empty_scores_of_other_signals():
    """The nightly's files share one set of columns: without this, every score of a chain signal adds an empty column to the per-contract files
    of 6.7 million rows."""
    g = pd.DataFrame({"known_at": [1, 2], "rel_spread": [0.1, 0.2], "ofi": [np.nan, np.nan], "skew_25_tod_z": [np.nan, np.nan], "z_tod_z": [np.nan, 1.0]})
    assert list(core.without_empty_scores(g).columns) == ["known_at", "rel_spread", "ofi", "z_tod_z"]
    same = g[["known_at", "rel_spread"]]
    assert core.without_empty_scores(same) is same


def test_the_scores_survive_the_saved_anchors(scored, tmp_path):
    """SCRUM-412: the pre-open job saved the baselines without their slots (the index), so an engine started from them scored nothing: every
    live `_tod_z` was empty.  A saved and loaded baseline must be the same table and give the same rows."""
    import json
    from signals import anchors as an
    from signals.engine.core import Anchors
    hist, t, d, cad, _, base, want = scored
    ids, h = sorted(cad), trim(hist)
    an.save(Anchors("NIFTY", h, d, ids), {"10s": base}, tmp_path, d, ids, ["10s"], log=lambda *a: None)
    anc, loaded = an.load(tmp_path, d, "NIFTY", ids, ["10s"])
    assert set(loaded["10s"]) == set(base)
    for sid, b in base.items():
        pd.testing.assert_frame_equal(loaded["10s"][sid], b, check_index_type=False)
        assert (pd.TimedeltaIndex(loaded["10s"][sid].index) == pd.TimedeltaIndex(b.index)).all()
    got = engine_replay("NIFTY", anc.hist, t, cad, step="1min", anchors=anc, baselines=loaded)
    z = [c for c in want.columns if c.endswith("_tod_z")]
    assert want[z].notna().sum().sum() > 100
    pd.testing.assert_frame_equal(got[want.columns], want)
    # a folder saved before the fix has no slots: it is refused, and the engine computes the baselines from the history
    mp = an.folder(tmp_path, d, "NIFTY") / "manifest.json"
    mp.write_text(json.dumps({**json.loads(mp.read_text()), "schema": 1}))
    assert an.load(tmp_path, d, "NIFTY", ids, ["10s"]) is None
