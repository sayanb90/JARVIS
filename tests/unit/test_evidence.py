"""Evidence weights (SCRUM-236): a true signal's weight rises as its sessions accumulate, noise stays near zero, a decayed edge loses its weight,
regimes not yet seen cap it, the table is point-in-time (later data never changes an earlier table), and the screen, [sizing] evidence and the
promotion gate read it."""

import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from backtester import spec, walkforward
from backtester.engine import Backtest
from research import evidence as ev
from research import screen
from research.__main__ import main
from research.clock import MIN_HISTORY
from tests.unit.test_backtest_validation import CONFIG
from tests.unit.test_screen import DAYS as SCREEN_DAYS
from tests.unit.test_screen import world  # noqa: F401  (the synthetic lake fixture)
from tests.unit.test_walk_forward import DAYS as WF_DAYS
from tests.unit.test_walk_forward import market


@pytest.fixture(autouse=True)
def research_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")
    ev._TABLES.clear()


def weekdays(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


N = 300
DAYS = weekdays(date(2025, 1, 6), N)


def plant_sessions(underlying="NIFTY", seed=0, noise_columns=25):
    """A session cache written directly: 25 noise columns, a true edge, an edge that dies after session 200; varied regimes."""
    rng = np.random.default_rng(seed)
    base = ev._cache(underlying)
    base.mkdir(parents=True, exist_ok=True)
    rows = []
    for i, d in enumerate(DAYS):
        for k in range(noise_columns):
            rows.append({"key": f"noise.c{k}", "horizon": "15m", "day": d, "ic": rng.normal(0, 0.15)})
        rows.append({"key": "true.edge", "horizon": "15m", "day": d, "ic": rng.normal(0.08, 0.15)})
        rows.append({"key": "decay.edge", "horizon": "15m", "day": d, "ic": rng.normal(0.08 if i < 200 else 0.0, 0.15)})
    pd.DataFrame(rows).to_parquet(base / "signal=all.parquet", index=False)
    pd.DataFrame({"day": DAYS, "vix": rng.uniform(10, 25, N), "expiry": [i % 5 == 3 for i in range(N)],
                  "trend": [i % 3 == 0 for i in range(N)]}).to_parquet(base / "days.parquet", index=False)


def w(table, key):
    return float(table.set_index("key").loc[key, "weight"])


# ---------------------------------------------------------------------------------------------- the prior
def test_the_prior_is_fitted_across_the_catalogue_not_set_by_hand():
    rng = np.random.default_rng(2)
    s = np.full(200, 0.01)
    m = np.concatenate([rng.normal(0, 0.01, 160), rng.normal(0, 0.08, 40)])           # 20 % with real edges of about 0.08
    pi1, tau2 = ev.fit_prior(m, s)
    assert 0.12 < pi1 < 0.3 and 0.03 < np.sqrt(tau2) < 0.13
    post = ev.shrink(m, s)
    assert post["p_nonnull"][:160].median() < 0.1 and (post["p_nonnull"][160:] > 0.5).mean() > 0.6
    assert (post["posterior"].abs() <= np.abs(m) + 1e-12).all()                             # the posterior edge is shrunk toward zero
    big = ev.shrink([0.05, 0.05], [0.05, 0.005], (0.2, 0.05 ** 2))
    assert big["shrinkage"][0] < big["shrinkage"][1] and big["p_nonnull"][0] < big["p_nonnull"][1]   # more sessions, more weight


# ---------------------------------------------------------------------------------------------- weights over time
def test_a_true_signal_gains_weight_with_history_noise_stays_near_zero_and_a_decayed_edge_loses_it():
    plant_sessions()
    at = {n: ev.compute("NIFTY", DAYS[n - 1]) for n in (8, 30, 120, 200, 300)}
    true = [w(at[n], "true.edge") for n in (8, 30, 120, 200, 300)]
    assert true[0] < 0.2 and true[-1] > 0.8 and true[0] < true[1] <= true[2] + 0.1
    young = at[8][at[8]["key"].str.startswith("noise")]["weight"]
    assert young.max() < 0.2                                                                 # with 8 sessions nothing counts for much
    noise = at[300][at[300]["key"].str.startswith("noise")]["weight"]
    assert noise.median() < 0.05 and noise.max() < 0.5
    assert w(at[200], "decay.edge") > 0.7 and w(at[300], "decay.edge") < 0.3                # its last 60 sessions show nothing
    t = at[300].set_index("key")
    assert t.loc["decay.edge", "p_nonnull"] > 0.9 and t.loc["decay.edge", "recent_p_nonnull"] < 0.3   # long average still positive
    assert t.loc["true.edge", "posterior_edge"] == pytest.approx(t.loc["true.edge", "p_nonnull"] * t.loc["true.edge", "shrinkage"]
                                                                 * t.loc["true.edge", "edge_mean"])
    assert t.loc["true.edge", "regime_coverage"] == 1.0 and at[8].set_index("key").loc["true.edge", "regime_coverage"] < 0.5


def test_regimes_not_yet_seen_cap_the_weight():
    plant_sessions()
    base = ev._cache("NIFTY")
    days = pd.read_parquet(base / "days.parquet")
    days["vix"], days["expiry"] = 11.0, False                                               # one VIX level, never an expiry
    days.loc[:2, "vix"] = [10.0, 20.0, 30.0]                                                # (three values so terciles exist)
    days.to_parquet(base / "days.parquet", index=False)
    t = ev.compute("NIFTY", DAYS[-1]).set_index("key")
    assert t.loc["true.edge", "regime_coverage"] == pytest.approx(4 / 7)                    # vix=low (most days), expiry=no, trend, range
    assert t.loc["true.edge", "weight"] == pytest.approx(min(t.loc["true.edge", "p_nonnull"], t.loc["true.edge", "recent_p_nonnull"])
                                                     * t.loc["true.edge", "shrinkage"] * 4 / 7, abs=1e-4)


def test_tables_are_point_in_time_and_read_back_by_date():
    plant_sessions()
    d = DAYS[149]
    early = ev.write("NIFTY", d)
    first = pd.read_parquet(ev.path("NIFTY", d))
    ev.write("NIFTY", DAYS[-1])
    pd.testing.assert_frame_equal(first, ev.compute("NIFTY", d))                            # later sessions never change an earlier table
    assert early["asof"] == str(d) and early["rows"] == 27
    assert ev.table_as_of(d - timedelta(days=1)) is None
    assert ev.as_of("true.edge", DAYS[200])["asof"] == d                                     # the newest table dated on or before
    assert ev.as_of("true.edge", DAYS[-1])["asof"] == DAYS[-1] and ev.as_of("missing.col", DAYS[-1]) is None
    assert ev.weight(["true.edge", "missing.col"], DAYS[-1]) == pytest.approx(w(ev.compute("NIFTY", DAYS[-1]), "true.edge") / 2)
    b = ev.blend(["true.edge", "noise.c0"], DAYS[-1])
    assert b["true.edge"] > 0.8 and sum(b.values()) == pytest.approx(1.0)
    assert ev.history("NIFTY", DAYS[290], DAYS[-1]) == [str(x) for x in DAYS[290:-1]]      # every session without a table


# ---------------------------------------------------------------------------------------------- from the lake
def test_update_caches_each_session_once_and_never_reads_the_test_set(world, tmp_path, monkeypatch):  # noqa: F811
    lake, store = world
    ts = tmp_path / "testset.toml"
    ts.write_text(f"[test_set]\nstart = {SCREEN_DAYS[20]}\nend = {SCREEN_DAYS[24]}\n")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(ts))
    added = ev.update(lake, store, "NIFTY", SCREEN_DAYS[14], signals=["planted", "noise"])
    assert added == {"planted": 15, "noise": 15}
    t15 = ev.compute("NIFTY", SCREEN_DAYS[14])
    assert ev.update(lake, store, "NIFTY", SCREEN_DAYS[14], signals=["planted", "noise"]) == {}       # nothing new
    assert ev.update(lake, store, "NIFTY", SCREEN_DAYS[-1], signals=["planted", "noise"]) == {"planted": 10, "noise": 10}
    ics, labels = ev.sessions("NIFTY", SCREEN_DAYS[-1])
    assert not set(ics["day"]) & set(SCREEN_DAYS[20:25]) and len(labels) == 25               # the five sealed days never read
    pd.testing.assert_frame_equal(t15, ev.compute("NIFTY", SCREEN_DAYS[14]))
    t = ev.compute("NIFTY", SCREEN_DAYS[-1])
    p = t[(t["key"] == "planted.edge") & (t["horizon"] == "15m")].iloc[0]
    assert p["sessions"] == 25 - MIN_HISTORY and p["p_nonnull"] > 0.99 and p["posterior_edge"] > 0.2
    assert t[t["signal"] == "noise"]["p_nonnull"].max() < 0.5


def test_the_cli_writes_the_nightly_table_and_its_history(world, capsys):  # noqa: F811
    lake, store = world
    common = ["--lake", str(lake), "--store", str(store), "--underlying", "NIFTY"]
    assert main(["evidence", *common, "--asof", str(SCREEN_DAYS[-1]), "--history-from", str(SCREEN_DAYS[25])]) == 0
    out = json.loads(capsys.readouterr().out)["NIFTY"]
    assert out["asof"] == str(SCREEN_DAYS[-1]) and out["rows"] > 0 and out["history_written"] == 4 and set(out["added"]) == {"planted", "twin",
                                                                                                                              "noise", "gappy"}
    assert ev.path("NIFTY", SCREEN_DAYS[-1]).exists() and ev.path("NIFTY", SCREEN_DAYS[26]).exists()
    assert out["top"][0]["key"] in ("planted.edge", "twin.edge2")


# ---------------------------------------------------------------------------------------------- uses
def put_table(asof, rows, underlying="NIFTY"):
    p = ev.path(underlying, asof)
    p.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{"asof": asof, "underlying": underlying, "horizon": "15m", **r} for r in rows]).to_parquet(p, index=False)


def test_sizing_by_evidence_scales_lots_and_skips_without_evidence(tmp_path):
    lake, store = market(tmp_path)
    cfg = {**CONFIG, "sizing": {"evidence": True}}
    plain = Backtest(spec.from_dict(CONFIG), lake, store, WF_DAYS[0], WF_DAYS[3]).run()
    none = Backtest(spec.from_dict(cfg), lake, store, WF_DAYS[0], WF_DAYS[3]).run()
    assert not none.trades and all("no evidence table" in s["reason"] for s in none.skipped)
    put_table(WF_DAYS[0] - timedelta(days=3), [{"key": "trend.z", "weight": 1.0, "posterior_edge": 0.1}])
    full = Backtest(spec.from_dict(cfg), lake, store, WF_DAYS[0], WF_DAYS[3]).run()
    put_table(WF_DAYS[0] - timedelta(days=2), [{"key": "trend.z", "weight": 0.5, "posterior_edge": 0.1}])
    ev._TABLES.clear()
    half = Backtest(spec.from_dict(cfg), lake, store, WF_DAYS[0], WF_DAYS[3]).run()
    assert [t.lots for t in full.trades] == [t.lots for t in plain.trades] and plain.trades
    assert all(h.lots == f.lots // 2 for h, f in zip(half.trades, full.trades)) and len(half.trades) == len(full.trades)
    put_table(WF_DAYS[0] - timedelta(days=1), [{"key": "trend.z", "weight": 0.0, "posterior_edge": 0.0}])
    ev._TABLES.clear()
    zero = Backtest(spec.from_dict(cfg), lake, store, WF_DAYS[0], WF_DAYS[0]).run()
    assert not zero.trades and "evidence weight" in zero.skipped[0]["reason"]


def test_blending_weights_the_conditions_by_posterior_edge(tmp_path):
    lake, store = market(tmp_path)
    cfg = {**CONFIG, "sizing": {"evidence": True},
           "entry": {**CONFIG["entry"], "all": [{"signal": "trend", "column": "z", "op": ">", "value": 1.0},
                                               {"signal": "trend", "column": "z", "op": ">", "value": -3.0, "scale": 1.0}]}}
    bt = Backtest(spec.from_dict(cfg), lake, store, WF_DAYS[0], WF_DAYS[0])
    row = {"trend.z": 2.0}
    assert bt.entry_ok(row) == (True, pytest.approx((1.0 + 5.0) / 2))                       # no day: the plain mean of the margins
    put_table(WF_DAYS[0] - timedelta(days=1), [{"key": "trend.z", "weight": 0.9, "posterior_edge": 0.05}])
    assert bt.entry_ok(row, WF_DAYS[0]) == (True, pytest.approx(3.0))                         # one column: equal weights, the same mean
    assert ev.blend(["a.x", "b.y"], WF_DAYS[0]) is None
    put_table(WF_DAYS[0], [{"key": "a.x", "weight": 0.9, "posterior_edge": 0.03}, {"key": "b.y", "weight": 0.5, "posterior_edge": -0.01}])
    assert ev.blend(["a.x", "b.y"], WF_DAYS[0]) == pytest.approx({"a.x": 0.75, "b.y": 0.25})


def test_the_gate_marks_a_strategy_with_little_evidence_paper_only():
    st = spec.from_dict(CONFIG)
    mark = walkforward.evidence_mark(st, date(2026, 10, 30))
    assert mark["paper_only"] and "no evidence table" in mark["reason"]
    put_table(date(2026, 10, 1), [{"key": "trend.z", "weight": 0.3, "posterior_edge": 0.01}])
    mark = walkforward.evidence_mark(st, date(2026, 10, 30))
    assert mark["paper_only"] and mark["weight"] == 0.3 and "below 0.5" in mark["reason"]
    put_table(date(2026, 10, 29), [{"key": "trend.z", "weight": 0.8, "posterior_edge": 0.05}])
    ev._TABLES.clear()
    assert walkforward.evidence_mark(st, date(2026, 10, 30)) == {"weight": 0.8, "threshold": 0.5, "asof": "2026-10-30", "paper_only": False,
                                                                 "reason": "enough evidence"}
    assert walkforward.evidence_mark(st, date(2026, 10, 28))["paper_only"]                    # read as of the day, never later


def test_the_screen_ranks_by_posterior_edge(world):  # noqa: F811
    lake, store = world
    s = screen.summary(screen.screen(lake, store, "NIFTY", SCREEN_DAYS[0], SCREEN_DAYS[-1], signals=["planted", "noise"]))
    top = s["strongest"]
    assert top[0]["key"] == "planted.edge" and top[0]["p_nonnull"] > 0.99 and "posterior_ic" in top[0]
    post = [abs(r["posterior_ic"]) for r in top]
    assert post == sorted(post, reverse=True)


def test_adding_sessions_one_night_at_a_time_gives_the_scores_of_one_pass(world):  # noqa: F811
    """A session is compared with earlier sessions (SCRUM-354), so the nightly run must read them back, not only the new day."""
    lake, store = world
    ev.update(lake, store, "NIFTY", SCREEN_DAYS[-1], signals=["planted"])
    once = ev.sessions("NIFTY", SCREEN_DAYS[-1])[0].sort_values(["key", "horizon", "day"]).reset_index(drop=True)
    for p in ev._cache("NIFTY").glob("*.parquet"):
        p.unlink()
    for d in SCREEN_DAYS[13:]:
        ev.update(lake, store, "NIFTY", d, signals=["planted"])
    nightly = ev.sessions("NIFTY", SCREEN_DAYS[-1])[0].sort_values(["key", "horizon", "day"]).reset_index(drop=True)
    assert len(once) > 100
    pd.testing.assert_frame_equal(once, nightly)
    assert screen.METHOD in ev.folder().parts                              # sessions scored the old way are never mixed in
