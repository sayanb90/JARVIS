"""The multi-signal model (SCRUM-347) on synthetic lakes: with a known interaction the tree beats the logistic model and both beat chance; no
feature value is used before its known_at; training always ends before its prediction window and no window crosses the sealed test set; the
predictions are written as the signal combo_score and read back point in time."""

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from research import models, tools
from research.__main__ import main
from signals.options.core import INDEX_SYMBOL
from tests.unit.test_backtester import minutes
from tests.unit.test_screen import put, weekdays

DAYS = weekdays(date(2025, 1, 6), 110)                     # Track 1, well before the sealed test set
H = 15                                                     # one decision every 15 minutes: a 15-minute horizon keeps the labels apart
FIRST = 14                                                 # the bar whose close is 09:30 IST


@pytest.fixture(autouse=True)
def research_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(tmp_path / "no-test-set.toml"))


def world(root, days=DAYS, seed=4, leak_lag=None):
    """Each 15-minute block from 09:30 has features a, b drawn at its start and a return 0.1 % x (0.8 a b + 0.4 a + noise): b matters only
    through a (an interaction) and a also on its own.  `leak`: the block's own return, written on the block's rows with known_at `leak_lag`
    minutes after each row's bar (16: only after the outcome; 1: as if known at the decision)."""
    lake, store = root / "lake", root / "store"
    rng = np.random.default_rng(seed)
    for d in days:
        ts = minutes(d)
        n = len(ts)
        a, b, leak = np.full(n, np.nan), np.full(n, np.nan), np.full(n, np.nan)
        step = rng.normal(0, 2e-5, n)
        for k in range(16):
            i = FIRST + H * k
            ak, bk = rng.normal(), rng.normal()
            r = 1e-3 * (0.8 * ak * bk + 0.4 * ak + 0.5 * rng.normal())
            a[i:i + H], b[i:i + H], leak[i:i + H] = ak, bk, r
            step[i + 1:i + H + 1] += r / H
        px = 24000 * np.exp(np.cumsum(step))
        f = lake / "bars" / "interval=1m" / f"date={d}"
        f.mkdir(parents=True)
        pd.DataFrame({"ts": ts, "symbol": INDEX_SYMBOL["NIFTY"], "open": px, "high": px, "low": px, "close": px, "volume": 100, "oi": 0}
                     ).to_parquet(f / "bars.parquet", index=False)
        put(store / "signals" / "ab" / "v1" / "underlying=NIFTY" / f"date={d}",
            pd.DataFrame({"ts": ts, "known_at": ts + pd.Timedelta(minutes=1), "a": a, "b": b}))
        if leak_lag is not None:
            put(store / "signals" / "leak" / "v1" / "underlying=NIFTY" / f"date={d}",
                pd.DataFrame({"ts": ts, "known_at": ts + pd.Timedelta(minutes=leak_lag), "r": leak}))
    return lake, store


def test_with_an_interaction_the_tree_beats_the_logit_and_both_beat_chance(tmp_path):
    lake, store = world(tmp_path)
    res = models.run(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[-1], horizons=(H,), train="2M", predict="1M")
    s = res["summary"]["15m"]
    assert s["tree"]["windows"] >= 2 and s["logit"]["windows"] == s["tree"]["windows"]
    assert s["logit"]["mean_auc"] > 0.55 and s["tree"]["mean_auc"] > s["logit"]["mean_auc"] + 0.05
    assert s["tree"]["mean_session_ic"] > s["logit"]["mean_session_ic"] > 0
    assert list(s["logit"]["importance"])[0] == "ab.a"                                      # the logit sees only a's own effect
    assert s["best_single_feature_mean_auc"] < s["tree"]["mean_auc"]
    assert res["decisions_ist"][0] == "09:30" and res["decisions_ist"][-1] == "13:15" and len(res["decisions_ist"]) == 16


@pytest.mark.parametrize("lag,expect", [(1, "perfect"), (16, "chance")])
def test_no_feature_value_is_used_before_its_known_at(tmp_path, lag, expect):
    """The block's own return as a feature: known at the decision it is a perfect predictor; known only after the outcome (16 minutes
    after its bar) the model sees the previous block's return instead, and is at chance."""
    lake, store = world(tmp_path, days=DAYS[:70], leak_lag=lag)
    pan = models.panel(lake, store, "NIFTY", ["leak.r"], DAYS[0], DAYS[69], horizons=(H,))
    assert pan["leak.r"].notna().mean() > 0.9                                               # a value is there; only its timing differs
    res = models.run(lake, store, "NIFTY", ["leak.r"], DAYS[0], DAYS[69], horizons=(H,), train="2M", predict="1M")
    auc = res["summary"]["15m"]["logit"]["mean_auc"]
    assert (auc > 0.95) if expect == "perfect" else (abs(auc - 0.5) < 0.08), auc


def test_training_ends_before_each_prediction_window_and_no_window_crosses_the_test_set(tmp_path, monkeypatch):
    lake, store = world(tmp_path)
    ts = tmp_path / "testset.toml"
    ts.write_text(f"[test_set]\nstart = {DAYS[60]}\nend = {DAYS[64]}\n")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(ts))
    res = models.run(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[-1], horizons=(H,), train="1M", predict="1M")
    sealed = set(DAYS[60:65])
    for w in res["windows"]:
        assert w["train_to"] < w["predict_from"]
        lo, hi = date.fromisoformat(w["train_from"]), date.fromisoformat(w["predict_to"])
        assert not any(lo <= d <= hi for d in sealed)                                     # a window lies wholly on one side
    assert not set(res["predictions"]["day"]) & sealed and len(res["windows"]) >= 2


def test_the_predictions_are_written_as_combo_score_and_read_back_point_in_time(tmp_path, capsys):
    lake, store = world(tmp_path)
    rc = main(["model", "--lake", str(lake), "--store", str(store), "--from", str(DAYS[0]), "--to", str(DAYS[-1]),
               "--features", "ab.a,ab.b", "--horizons", "15", "--train", "2M", "--predict", "1M", "--write"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and "predictions" not in out and out["written"].endswith("combo_score/v1")
    files = sorted((store / "signals" / "combo_score" / "v1" / "underlying=NIFTY").glob("date=*/part.parquet"))
    assert len(files) == out["predicted_sessions"] > 0
    day = pd.read_parquet(files[0])
    assert {"sign_15_logit", "sign_15_tree"} <= set(day.columns) and len(day) == 16
    assert (day["known_at"] - day["decided_at"] == pd.Timedelta(minutes=1)).all()
    assert json.loads((store / "signals" / "combo_score" / "v1" / "model.json").read_text())["features"] == ["ab.a", "ab.b"]
    from backtester.data import read_signal
    s = read_signal(store, "combo_score", "NIFTY", DAYS[0], DAYS[-1], "sign_15_tree")
    assert len(s) == 16 * len(files) and s["value"].between(0, 1).all()


def test_bad_requests_are_refused(tmp_path, capsys):
    lake, store = world(tmp_path, days=DAYS[:5])
    with pytest.raises(tools.Refused, match="too few"):
        tools.model(lake, store, "NIFTY", ["ab.a"], DAYS[0], DAYS[4], horizons=(H,))
    with pytest.raises(tools.Refused, match="has no column 'zz'"):
        tools.model(lake, store, "NIFTY", ["ab.zz"], DAYS[0], DAYS[4], horizons=(H,))
    with pytest.raises(tools.Refused, match="1 to 30 columns"):
        tools.model(lake, store, "NIFTY", [f"ab.c{i}" for i in range(31)], DAYS[0], DAYS[4])
    assert main(["model", "--lake", str(lake), "--store", str(store), "--features", "ab.a", "--target", "move_vs_implied",
                 "--from", str(DAYS[0]), "--to", str(DAYS[4]), "--horizons", "15"]) == 2
    assert "too few" in json.loads(capsys.readouterr().out)["error"]
