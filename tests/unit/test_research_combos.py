"""The pair screen (SCRUM-346) on synthetic lakes: when B predicts the next hour only while A is high, the screen finds the lift and the IC of B
in A's top tercile; on independent noise every q-value stays above 0.1; the preset, the column transforms, the sampling and the CLI."""

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from research.clock import MIN_HISTORY
from research import combos, tools
from research.__main__ import main
from signals.options.core import INDEX_SYMBOL
from tests.unit.test_backtester import minutes
from tests.unit.test_screen import put, weekdays

DAYS = weekdays(date(2026, 1, 5), 80)                       # Track 1, before the sealed test set
H = 60


@pytest.fixture(autouse=True)
def research_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")


def world(root, days=DAYS, seed=7, planted=True, extra=0):
    """Hour blocks from each session's first bar: A and B are drawn per block and held for its 60 minutes; the block's return is
    0.3 % x B when A is in its top third (else nothing), plus noise.  planted=False: the return is noise only.  `extra` noise columns."""
    lake, store = root / "lake", root / "store"
    rng = np.random.default_rng(seed)
    for d in days:
        ts = minutes(d)
        blocks = len(ts) // H + 1
        a, b = rng.normal(size=blocks), rng.normal(size=blocks)
        r = (0.003 * b * (a > 0.43) if planted else 0.0) + rng.normal(0, 0.0015, blocks)
        step = np.repeat(r / H, H)[: len(ts) - 1]
        logp = np.concatenate([[0.0], np.cumsum(step + rng.normal(0, 1e-6, len(step)))])
        px = 24000 * np.exp(logp)
        f = lake / "bars" / "interval=1m" / f"date={d}"
        f.mkdir(parents=True)
        pd.DataFrame({"ts": ts, "symbol": INDEX_SYMBOL["NIFTY"], "open": px, "high": px, "low": px, "close": px, "volume": 100, "oi": 0}
                     ).to_parquet(f / "bars.parquet", index=False)
        held = lambda v: np.repeat(v, H)[: len(ts)]                            # noqa: E731 -- block k's value on its minutes
        cols = {"a": held(a), "b": held(b), **{f"n{i}": rng.normal(size=len(ts)) for i in range(extra)}}
        put(store / "signals" / "pair" / "v1" / "underlying=NIFTY" / f"date={d}", pd.DataFrame({"ts": ts, "known_at": ts + pd.Timedelta(minutes=1), **cols}))
    return lake, store


def test_b_predicting_only_when_a_is_high_is_found_as_lift(tmp_path):
    lake, store = world(tmp_path)
    out = combos.combo_screen(lake, store, "NIFTY", "pair.a", "pair.b", DAYS[0], DAYS[-1], horizons=(H,))
    r = out["horizons"]["60m"]
    assert out["sampling"] == "every_horizon" and r["sessions"] == len(DAYS) - MIN_HISTORY and r["samples"] == r["sessions"] * 6     # 6 full hours a session
    low, mid, top = r["ic_b_by_a_tercile"]
    assert top > 0.5 and abs(low) < 0.25                                                   # B predicts only in A's top tercile
    assert r["lift"] > 0 and r["t"] > 1                                                     # B alone already carries part of a gated effect
    assert r["ic_gap"] > 0.5 and r["ic_gap_t"] > 4 and r["ic_gap_p"] < 1e-3                 # the direct test of the gate
    assert r["spread_both"] > r["spread_b"] > abs(r["spread_a"])
    assert "orient_a" not in r                                                             # A has no IC of its own: it is never flipped


def test_independent_noise_gives_no_significant_pair(tmp_path):
    lake, store = world(tmp_path, planted=False, extra=4)
    specs = ["pair.a", "pair.b", "pair.n0", "pair.n1", "pair.n2", "pair.n3"]
    s = combos.all_pairs(lake, store, "NIFTY", specs, DAYS[0], DAYS[-1], tmp_path / "out", horizons=(H, 120))
    t = pd.read_parquet(tmp_path / "out" / "pairs.parquet")
    assert s["pairs"] == 15 and len(t) == 30 and t["q"].min() > 0.1 and t["q_ic_gap"].min() > 0.1
    assert s["significant_q05"] == 0 and s["significant_ic_gap_q05"] == 0


def test_all_pairs_ranks_the_planted_pair_first_with_q_values_and_a_small_summary(tmp_path):
    lake, store = world(tmp_path, extra=3)
    rc = main(["combo-screen", "--lake", str(lake), "--store", str(store), "--from", str(DAYS[0]), "--to", str(DAYS[-1]),
               "--all-pairs", "pair.a,pair.b,pair.n0,pair.n1,pair.n2", "--horizons", "60"])
    assert rc == 0
    folder = next((tmp_path / "research" / "combos").iterdir())
    s = json.loads((folder / "summary.json").read_text())
    best = s["top"][0]
    assert {best["a"], best["b"]} == {"pair.a", "pair.b"} and best["q_ic_gap"] < 0.01                # ranked first by lift; its gate is significant
    gap = s["top_by_ic_gap"][0]
    assert {gap["a"], gap["b"]} == {"pair.a", "pair.b"} and s["significant_ic_gap_q05"] == 1
    assert all(r["q_ic_gap"] > 0.1 for r in s["top"][1:])
    assert (folder / "summary.json").stat().st_size < 200_000 and (folder / "pairs.parquet").exists()


def test_a_preset_scores_its_direction_column_inside_the_event(tmp_path, monkeypatch):
    """The event is A and B both in their top tercile; C (the direction) earns only inside it."""
    lake, store = tmp_path / "lake", tmp_path / "store"
    days = weekdays(date(2026, 11, 3), 40)
    rng = np.random.default_rng(3)
    for d in days:
        ts = minutes(d)
        blocks = len(ts) // H + 1
        a, b, c = rng.normal(size=blocks), rng.normal(size=blocks), rng.normal(size=blocks)
        event = (a > 0.43) & (b > 0.43)
        r = np.where(event, 0.004 * np.sign(c), 0.0) + rng.normal(0, 0.001, blocks)
        logp = np.concatenate([[0.0], np.cumsum(np.repeat(r / H, H)[: len(ts) - 1])])
        px = 24000 * np.exp(logp)
        f = lake / "bars" / "interval=1m" / f"date={d}"
        f.mkdir(parents=True)
        pd.DataFrame({"ts": ts, "symbol": INDEX_SYMBOL["NIFTY"], "open": px, "high": px, "low": px, "close": px, "volume": 100, "oi": 0}
                     ).to_parquet(f / "bars.parquet", index=False)
        held = lambda v: np.repeat(v, H)[: len(ts)]                            # noqa: E731
        put(store / "signals" / "evt" / "v1" / "underlying=NIFTY" / f"date={d}",
            pd.DataFrame({"ts": ts, "known_at": ts + pd.Timedelta(minutes=1), "a": held(a), "b": held(b), "c": held(c)}))
    monkeypatch.setitem(combos.PRESETS, "test_burst", {"doc": "test", "a": "evt.a", "b": "evt.b", "c": "evt.c", "track": 2})
    out = combos.preset(lake, store, "NIFTY", "test_burst", date(2026, 10, 1), days[-1], horizons=(H,))
    r = out["horizons"]["60m"]
    assert out["from"] == "2026-11-03" and any("tick era only" in n for n in out["notes"])            # moved to the tick era
    assert r["mean_in_event"] > 0.002 * 1e4 / 2 and abs(r["mean_outside"]) < 5 and r["lift"] > 0 and r["t"] > 3
    assert out["sessions"] == 40 - MIN_HISTORY and out["low_confidence"] is True and any("low confidence" in n for n in out["notes"])


def test_the_liquidity_burst_preset_names_what_it_needs(tmp_path):
    lake, store = world(tmp_path, days=weekdays(date(2026, 11, 3), 5))
    p = combos.PRESETS["liquidity_burst"]
    assert [combos.parse(p[k])[0] for k in ("a", "b", "c")] == ["spread_gate", "@", "mlofi_future"]
    with pytest.raises(tools.Refused, match="no rows of spread_gate"):
        tools.combo_screen(lake, store, "NIFTY", date(2026, 11, 3), date(2026, 11, 9), preset="liquidity_burst")
    with pytest.raises(tools.Refused, match="one of liquidity_burst"):
        tools.combo_screen(lake, store, "NIFTY", date(2026, 11, 3), date(2026, 11, 9), preset="nope")


def test_column_transforms_and_the_built_in_realised_volatility(tmp_path):
    lake, store = world(tmp_path, days=DAYS[:2])
    from research import screen as scr
    px, _ = scr._index_minutes(lake, "NIFTY", DAYS[0], DAYS[1])
    cache: dict = {}
    a = combos.column(px, store, "NIFTY", DAYS[0], DAYS[1], "pair.a", cache)
    chg = combos.column(px, store, "NIFTY", DAYS[0], DAYS[1], "pair.a:chg5:neg", cache)
    day0 = px["day"].to_numpy() == DAYS[0]
    assert np.isnan(chg[day0][:5]).all()                                                    # no change before 5 minutes of the session
    assert chg[day0][5:] == pytest.approx(-(a[day0][5:] - a[day0][:-5]))
    rv = combos.column(px, store, "NIFTY", DAYS[0], DAYS[1], "@rv15", cache)
    r = np.diff(np.log(px["close"].to_numpy()[day0])) * 1e4
    assert np.isnan(rv[day0][:15]).all() and rv[day0][15] == pytest.approx(np.std(r[:15], ddof=1))
    with pytest.raises(combos.BadColumn, match="its columns are a, b"):
        combos.column(px, store, "NIFTY", DAYS[0], DAYS[1], "pair.zz", cache)
    with pytest.raises(combos.BadColumn, match="is not :chgN or :neg"):
        combos.parse("pair.a:lag3")


def test_samples_do_not_overlap_and_at_takes_one_per_session(tmp_path):
    lake, _ = world(tmp_path, days=DAYS[:3])
    from research import screen as scr
    px, _ = scr._index_minutes(lake, "NIFTY", DAYS[0], DAYS[2])
    rows = combos.sample_rows(px, 60)
    assert len(rows) == 3 * 7 and set(np.diff(rows[:7])) == {60}                             # bars 0, 60, ..., 360 of each session
    at = combos.sample_rows(px, 60, at="10:00")
    assert len(at) == 3 and set(px["tod_min"].to_numpy()[at] + 1) == {600}                  # the bar whose close is 10:00 IST


def test_the_cli_answers_one_pair_and_refuses_the_test_set(tmp_path, capsys, monkeypatch):
    lake, store = world(tmp_path, days=DAYS[:20])
    common = ["--lake", str(lake), "--store", str(store), "--from", str(DAYS[0]), "--to", str(DAYS[19])]
    assert main(["combo-screen", *common, "--a", "pair.a", "--b", "pair.b", "--horizons", "60,120", "--target", "abs_move"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["target"] == "abs_move" and list(out["horizons"]) == ["60m", "120m"]
    assert main(["combo-screen", *common]) == 2 and "needs --a and --b" in json.loads(capsys.readouterr().out)["error"]
    ts = tmp_path / "testset.toml"
    ts.write_text(f"[test_set]\nstart = {DAYS[5]}\nend = {DAYS[8]}\n")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(ts))
    assert main(["combo-screen", *common, "--a", "pair.a", "--b", "pair.b"]) == 2
    assert "sealed test set" in json.loads(capsys.readouterr().out)["error"]


def test_a_drifting_column_is_compared_with_its_recent_past(tmp_path):
    """Terciles of a drifting column's plain values are the early, middle and late months; its standing keeps the pair's real pattern (SCRUM-356)."""
    lake, store = world(tmp_path)
    plain = combos.combo_screen(lake, store, "NIFTY", "pair.a", "pair.b", DAYS[0], DAYS[-1], horizons=(H,))["horizons"]["60m"]
    for i, f in enumerate(sorted((store / "signals" / "pair").rglob("part.parquet"))):
        x = pd.read_parquet(f)
        x["a"], x["b"] = x["a"] * 1000, x["b"] + 0.02 * i                 # another scale, and a slow drift of 1.6 spreads over the range
        x.to_parquet(f, index=False)
    moved = combos.combo_screen(lake, store, "NIFTY", "pair.a", "pair.b", DAYS[0], DAYS[-1], horizons=(H,))["horizons"]["60m"]
    assert moved["ic_b_by_a_tercile"][2] > 0.4 and abs(moved["ic_b_by_a_tercile"][2] - plain["ic_b_by_a_tercile"][2]) < 0.15
    assert moved["lift"] > 0
