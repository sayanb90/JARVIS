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
    assert out["not_written"] == ["sign_15_logit"]                      # an interaction: only the tree beats the best single feature
    assert set(day.columns) == {"ts", "decided_at", "known_at", "sign_15_tree"} and len(day) == 16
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


# ---------------------------------------------------------------------------------------------- SCRUM-349: HMM regimes and a small network
from research import regimes  # noqa: E402


def two_regimes(n=1200, seed=1):
    """Two persistent states (stay probability 0.97): calm (mean 0, sd 0.5) and volatile (mean 2, sd 1.5) in the first feature."""
    rng = np.random.default_rng(seed)
    s = np.zeros(n, dtype=int)
    for t in range(1, n):
        s[t] = s[t - 1] if rng.random() < 0.97 else 1 - s[t - 1]
    x = np.where(s == 0, rng.normal(0, 0.5, n), rng.normal(2, 1.5, n))
    return np.column_stack([x, rng.normal(size=n)]), s


def test_the_hmm_finds_persistent_regimes_and_numbers_them_calm_first():
    X, truth = two_regimes()
    hmm = regimes.GaussianHMM(2, seed=0).fit(X)
    p = hmm.filter(X)
    assert ((p.argmax(axis=1) == truth).mean()) > 0.9                                      # state 0 is the calm one (lower mean)
    assert hmm.mu[0, 0] < hmm.mu[1, 0] and np.diag(hmm.A).min() > 0.9
    assert np.allclose(p.sum(axis=1), 1)


def test_the_hmm_filter_uses_no_future_data():
    X, _ = two_regimes(600)
    hmm = regimes.GaussianHMM(2, seed=0).fit(X)
    p = hmm.filter(X)
    for t in (50, 300, 599):
        changed = X.copy()
        changed[t + 1:] = np.random.default_rng(t).normal(5, 3, changed[t + 1:].shape)    # rewrite everything after t
        assert np.allclose(hmm.filter(changed)[: t + 1], p[: t + 1])                       # nothing up to t moves
    with pytest.raises(regimes.BadRegimes, match="2 to 4"):
        regimes.GaussianHMM(5)


def regime_world(root, days, seed=8):
    """Index minutes whose volatility switches between calm and volatile every 8 sessions."""
    lake = root / "lake"
    rng = np.random.default_rng(seed)
    for i, d in enumerate(days):
        sd = 3e-4 if (i // 8) % 2 else 4e-5
        px = 24000 * np.exp(np.cumsum(rng.normal(0, sd, 375)))
        f = lake / "bars" / "interval=1m" / f"date={d}"
        f.mkdir(parents=True)
        pd.DataFrame({"ts": minutes(d), "symbol": INDEX_SYMBOL["NIFTY"], "open": px, "high": px, "low": px, "close": px, "volume": 100,
                      "oi": 0}).to_parquet(f / "bars.parquet", index=False)
    return lake, root / "store"


def test_regimes_are_fitted_walk_forward_written_and_usable_as_a_feature(tmp_path, capsys):
    days = DAYS[:90]
    lake, store = regime_world(tmp_path, days)
    res = regimes.run(lake, store, "NIFTY", days[0], days[-1], features=("@rv30", "@ret60"), states=2, train="2M", predict="1M")
    assert len(res["windows"]) >= 2 and all(w["train_to"] < w["predict_from"] for w in res["windows"])
    pred = res["predictions"]
    truth = np.array([(days.index(d) // 8) % 2 for d in pred["day"]])
    assert (pred["state"].to_numpy() == truth).mean() > 0.85                                 # state 1 (higher volatility) = the volatile spells
    rc = main(["regimes", "--lake", str(lake), "--store", str(store), "--from", str(days[0]), "--to", str(days[-1]), "--features",
               "@rv30,@ret60", "--states", "2", "--train", "2M", "--predict", "1M", "--write"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["written"].endswith("regime_state/v1") and "predictions" not in out
    pan = models.panel(lake, store, "NIFTY", ["regime_state.p_state1"], days[0], days[-1], horizons=(H,))
    # read back as a feature, point in time: a regime is known a minute after its decision, so each decision sees the previous one's (15
    # minutes old); the session's first decision has none that fresh
    assert pan["regime_state.p_state1"].notna().sum() == 15 * out["predicted_sessions"]


def test_the_network_trains_walk_forward_and_is_judged_against_v1(tmp_path):
    lake, store = world(tmp_path, days=DAYS[:90])
    res = models.run(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[89], horizons=(H,), train="2M", predict="1M", models=("mlp",))
    s = res["summary"]["15m"]
    assert set(s) >= {"logit", "tree", "mlp", "adoption"}                                    # v1 always runs beside it
    assert s["mlp"]["windows"] == s["tree"]["windows"] >= 2 and s["mlp"]["mean_auc"] > 0.6
    assert set(s["adoption"]["mlp"]) == {"recent_windows", "beat_both", "adopted"}
    assert any("sign_15_mlp" in c for c in res["predictions"].columns)
    with pytest.raises(models.BadModel, match="any of logit, tree, mlp"):
        models.run(lake, store, "NIFTY", ["ab.a"], DAYS[0], DAYS[89], horizons=(H,), models=("svm",))


def test_a_new_model_is_adopted_only_when_it_beats_both_in_two_of_the_last_three_windows():
    def w(logit, tree, mlp):
        return {"horizons": {"15m": {"logit": {"auc": logit}, "tree": {"auc": tree}, "mlp": {"auc": mlp}}}}
    old = w(0.5, 0.5, 0.9)                                                                  # an early win that is not recent
    assert models.adoption([old, w(0.6, 0.62, 0.63), w(0.6, 0.62, 0.61), w(0.6, 0.6, 0.65)], "15m", ["mlp"])["mlp"] == \
        {"recent_windows": 3, "beat_both": 2, "adopted": True}
    assert models.adoption([old, old, w(0.6, 0.62, 0.61), w(0.6, 0.62, 0.62), w(0.6, 0.6, 0.65)], "15m", ["mlp"])["mlp"]["adopted"] is False
    assert models.adoption([w(0.6, 0.6, 0.7), w(0.6, 0.6, 0.7)], "15m", ["mlp"])["mlp"]["adopted"] is False   # fewer than 3 windows


def test_a_failed_write_leaves_the_previous_signal_whole(tmp_path, monkeypatch):
    """Loop review of #172: --write replaces the signal all at once; a crash part way leaves the previous files as they were."""
    under = tmp_path / "signals" / "combo_score" / "v1" / "underlying=NIFTY"
    t0 = pd.Timestamp(DAYS[0]) + pd.Timedelta(hours=4)
    first = pd.DataFrame({"ts": [t0, t0 + pd.Timedelta(days=1)], "t": [t0, t0 + pd.Timedelta(days=1)], "day": [DAYS[0], DAYS[1]], "x": [1.0, 2.0]})
    models.replace_signal(under, first)
    before = sorted(p.relative_to(under) for p in under.rglob("*.parquet"))
    second = first.assign(x=[3.0, 4.0], day=[DAYS[2], DAYS[3]])
    calls = {"n": 0}
    real = pd.DataFrame.to_parquet

    def flaky(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real(self, *a, **k)

    monkeypatch.setattr(pd.DataFrame, "to_parquet", flaky)
    with pytest.raises(OSError):
        models.replace_signal(under, second)
    monkeypatch.setattr(pd.DataFrame, "to_parquet", real)
    assert sorted(p.relative_to(under) for p in under.rglob("*.parquet")) == before          # untouched
    assert pd.read_parquet(under / f"date={DAYS[0]}" / "part.parquet")["x"].tolist() == [1.0]
    models.replace_signal(under, second)                                                      # a later write still replaces it whole
    assert sorted(p.name for p in under.iterdir()) == [f"date={DAYS[2]}", f"date={DAYS[3]}"]
    assert not under.with_name(under.name + ".new").exists() and not under.with_name(under.name + ".old").exists()


def test_an_infinite_signal_value_is_missing_not_a_crash(tmp_path):
    """BANKNIFTY's put/call ratio is infinite before the first call trades; on 22 Dec 2026 that stopped both models (SCRUM-354)."""
    lake, store = world(tmp_path, days=DAYS[:70])
    for f in sorted((store / "signals" / "ab").rglob("part.parquet"))[::5]:
        x = pd.read_parquet(f)
        x.loc[:60, "b"] = np.inf
        x.to_parquet(f, index=False)
    res = models.run(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[69], horizons=(H,), train="2M", predict="1M")
    assert res["summary"]["15m"]["logit"]["mean_auc"] > 0.5


def test_the_best_single_feature_is_chosen_on_the_training_window(tmp_path):
    """Picking the feature with the best AUC of the prediction window compared the models with hindsight."""
    lake, store = world(tmp_path)
    res = models.run(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[-1], horizons=(H,), train="2M", predict="1M")
    best = [w["horizons"]["15m"]["best_single_feature"] for w in res["windows"]]
    assert {b["feature"] for b in best} == {"ab.a"} and all(b["train_auc"] > 0.55 and b["orientation"] == 1 for b in best)


def test_a_second_write_keeps_the_other_targets_columns(tmp_path):
    lake, store = world(tmp_path)
    kw = dict(horizons=(H,), train="2M", predict="1M")
    sign = models.run(lake, store, "NIFTY", ["ab.a"], DAYS[0], DAYS[-1], **kw)
    models.write(store, "NIFTY", sign)
    size = {**sign, "target": "move_vs_implied",
            "predictions": sign["predictions"].rename(columns=lambda c: c.replace("sign_", "move_vs_implied_"))}
    models.write(store, "NIFTY", size)
    models.write(store, "NIFTY", sign)
    f = sorted((store / "signals" / "combo_score" / "v1" / "underlying=NIFTY").glob("date=*/part.parquet"))
    day = pd.read_parquet(f[0])
    assert {"sign_15_logit", "sign_15_tree", "move_vs_implied_15_logit", "move_vs_implied_15_tree"} <= set(day.columns)
    assert len(day) == 16 and len(f) == sign["predicted_sessions"] and day.notna().all().all()
    assert set(json.loads((store / "signals" / "combo_score" / "v1" / "model.json").read_text())["by_target"]) == {"NIFTY:sign", "NIFTY:move_vs_implied"}


# ---------------------------------------------------------------------------------------------- SCRUM-356: inputs normalised, penalties chosen
def dressed(root, change):
    """The world of `world`, with the signal files changed by `change(day number, frame)`."""
    lake, store = world(root, days=DAYS[:90])
    for i, f in enumerate(sorted((store / "signals" / "ab").rglob("part.parquet"))):
        change(i, x := pd.read_parquet(f))
        x.to_parquet(f, index=False)
    return lake, store


def fitted(lake, store, **kw):
    res = models.run(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[89], horizons=(H,), train="2M", predict="1M", **kw)
    return res, res["summary"]["15m"]


def test_scale_and_spikes_do_not_change_what_the_models_see(tmp_path):
    plain, s0 = fitted(*dressed(tmp_path / "plain", lambda i, x: None))

    def scaled(i, x):
        x["a"], x["b"] = x["a"] * 1e6, x["b"] * 1e-6
    big, s1 = fitted(*dressed(tmp_path / "scaled", scaled))
    pd.testing.assert_frame_equal(plain["predictions"], big["predictions"])

    def spiked(i, x):                                                  # one block in 40 holds a wild value in a
        if i % 5 == 2:
            x.loc[FIRST + H * (i % 16): FIRST + H * (i % 16) + H - 1, "a"] = 1e5
    lake, store = dressed(tmp_path / "spiked", spiked)
    _, s2 = fitted(lake, store)
    _, raw = fitted(lake, store, how="raw")
    assert s2["logit"]["mean_auc"] > s0["logit"]["mean_auc"] - 0.03
    assert raw["logit"]["mean_auc"] < s2["logit"]["mean_auc"] - 0.03  # what the models did before


def test_the_preparation_reads_no_later_day_and_no_sealed_day(tmp_path, monkeypatch):
    lake, store = world(tmp_path, days=DAYS[:60])
    pan = models.panel(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[59], horizons=(H,))
    early = pan[pan["day"] <= DAYS[39]].reset_index(drop=True)
    x = models.prepare(pan, ["ab.a", "ab.b"])
    np.testing.assert_array_equal(x[:len(early)], models.prepare(early, ["ab.a", "ab.b"]))
    assert np.nanmax(np.abs(x)) <= np.sqrt(3) and np.isnan(x[pan["day"] <= DAYS[9]]).all()
    seen = []
    real = models.prepare
    monkeypatch.setattr(models, "prepare", lambda p, f, how: seen.extend(p["day"]) or real(p, f, how))
    ts = tmp_path / "testset.toml"
    ts.write_text(f"[test_set]\nstart = {DAYS[50]}\nend = {DAYS[53]}\n")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(ts))
    models.run(lake, store, "NIFTY", ["ab.a"], DAYS[0], DAYS[59], horizons=(H,), train="1M", predict="1M")
    assert seen and not set(seen) & set(DAYS[50:54])
    with pytest.raises(models.BadModel, match="one of clock, raw"):
        models.prepare(pan, ["ab.a"], "zscore")


def test_the_penalty_is_chosen_on_the_end_of_the_training_window():
    rng = np.random.default_rng(5)
    day = np.repeat(np.arange(200), 16)
    X = np.clip(rng.normal(size=(len(day), 20)), -1.7, 1.7)
    y = (0.5 * X[:, 0] - 0.4 * X[:, 1] + rng.normal(size=len(day)) > 0).astype(float)
    make = models._models()["logit"]
    s = models.choose(make, models.GRID["logit"], X, y, day)
    coef = make(**s).fit(X, y).steps[-1][1].coef_[0]
    assert s["l1_ratio"] > 0 and (coef[2:] == 0).sum() >= 5               # two of twenty columns matter: some of the noise is dropped
    assert np.abs(coef[2:]).max() < np.abs(coef[:2]).min() / 5             # and what is left of it hardly counts
    read = []

    class Spy:
        def fit(self, a, b):
            read.append(("fit", len(a)))
            return self

        def predict_proba(self, a):
            read.append(("score", len(a)))
            return np.tile([0.5, 0.5], (len(a), 1))
    first = models.choose(lambda **k: Spy(), [{"k": 1}, {"k": 2}], X, y, day)
    assert first == {"k": 1}                                              # a tie goes to the stronger penalty, listed first
    assert read[:2] == [("fit", 148 * 16), ("score", 50 * 16)]            # the last quarter, with the embargo's two sessions between


# ---------------------------------------------------------------------------------------------- which columns go in, and what a model must beat
def crowded(root, days=DAYS[:70]):
    """The world of `world` plus, in the signal `more`: a near-copy of a with a few values missing, minus b, and the index level itself."""
    lake, store = world(root, days=days)
    rng = np.random.default_rng(8)
    for d in days:
        x = pd.read_parquet(store / "signals" / "ab" / "v1" / "underlying=NIFTY" / f"date={d}" / "part.parquet")
        px = pd.read_parquet(lake / "bars" / "interval=1m" / f"date={d}" / "bars.parquet")["close"].to_numpy()
        copy = 3 * x["a"] + rng.normal(0, 0.05, len(x))
        copy[FIRST + H * 15:] = np.nan
        put(store / "signals" / "more" / "v1" / "underlying=NIFTY" / f"date={d}",
            pd.DataFrame({"ts": x["ts"], "known_at": x["known_at"], "copy": copy, "minus_b": -x["b"], "level": 2 * px + 5}))
    return lake, store


def test_near_copies_and_price_levels_are_left_out_of_every_window(tmp_path):
    lake, store = crowded(tmp_path)
    kw = dict(horizons=(H,), train="2M", predict="1M")
    res = models.run(lake, store, "NIFTY", ["more.copy", "ab.a", "ab.b", "more.minus_b", "more.level"], DAYS[0], DAYS[69], **kw)
    n = len(res["windows"])
    assert n >= 2 and all(w["features"] == ["ab.a", "ab.b"] for w in res["windows"])           # the fuller of a pair, then the one named first
    assert res["left_out"] == {"more.level": {"index_level": n}, "more.copy": {"duplicate of ab.a": n}, "more.minus_b": {"duplicate of ab.b": n}}
    plain = models.run(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[69], **kw)
    pd.testing.assert_frame_equal(res["predictions"], plain["predictions"])                    # as if they had never been given
    everything = models.run(lake, store, "NIFTY", ["more.copy", "ab.a"], DAYS[0], DAYS[69], keep_all=True, **kw)
    assert everything["left_out"] == {} and all(w["features"] == ["more.copy", "ab.a"] for w in everything["windows"])
    with pytest.raises(models.BadModel, match="nothing to train on"):
        models.run(lake, store, "NIFTY", ["more.level"], DAYS[0], DAYS[69], **kw)


def test_the_choice_of_columns_reads_the_training_window_only(tmp_path, monkeypatch):
    lake, store = crowded(tmp_path)
    seen, real = [], models.trim
    monkeypatch.setattr(models, "trim", lambda train, X, feats: seen.append((min(train["day"]), max(train["day"]), len(train) == len(X))) or real(train, X, feats))
    res = models.run(lake, store, "NIFTY", ["ab.a", "more.copy"], DAYS[0], DAYS[69], horizons=(H,), train="2M", predict="1M")
    assert [(str(a), str(b), same) for a, b, same in seen] == [(w["train_from"], w["train_to"], True) for w in res["windows"]]


def test_a_model_must_beat_the_best_single_feature_in_two_of_the_last_three_windows():
    def w(tree, single):
        return {"horizons": {"15m": {"tree": {"auc": tree}, "best_single_feature": {"auc": single} if single else None}}}
    got = models.beats_best_single([w(0.9, 0.5), w(0.6, 0.55), w(0.5, 0.55), w(0.6, 0.55)], "15m", ["tree", "logit"])
    assert got == {"tree": {"recent_windows": 3, "wins": 2, "passed": True}, "logit": {"recent_windows": 0, "wins": 0, "passed": False}}
    assert not models.beats_best_single([w(0.9, 0.5), w(0.9, 0.5), w(0.5, 0.55), w(0.55, 0.55), w(0.6, 0.55)], "15m", ["tree"])["tree"]["passed"]   # old wins, a tie
    assert not models.beats_best_single([w(0.6, 0.5), w(0.6, None), w(0.6, 0.5)], "15m", ["tree"])["tree"]["passed"]                                # two windows


def test_only_the_models_that_beat_the_best_single_feature_are_written(tmp_path, monkeypatch):
    lake, store = world(tmp_path)
    verdict = {"logit": False, "tree": True}
    monkeypatch.setattr(models, "beats_best_single", lambda windows, horizon, names: {n: {"recent_windows": 3, "wins": 2 * verdict[n], "passed": verdict[n]} for n in names})
    ask = dict(horizons=(H,), train="2M", predict="1M", write=True)
    out = tools.model(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[-1], **ask)
    files = sorted((store / "signals" / "combo_score" / "v1" / "underlying=NIFTY").glob("date=*/part.parquet"))
    assert out["not_written"] == ["sign_15_logit"] and set(pd.read_parquet(files[0]).columns) == {"ts", "decided_at", "known_at", "sign_15_tree"}
    before = [f.read_bytes() for f in files]
    verdict["tree"] = False
    out = tools.model(lake, store, "NIFTY", ["ab.a", "ab.b"], DAYS[0], DAYS[-1], **ask)
    assert "written" not in out and "no model beat the best single feature" in out["write_note"] and out["not_written"] == ["sign_15_logit", "sign_15_tree"]
    assert [f.read_bytes() for f in files] == before                                           # the earlier signal is left as it was


def test_a_column_with_no_value_in_a_window_keeps_the_others_in_place(tmp_path):
    def no_a(i, x):
        x["a"] = np.nan
    _, s = fitted(*dressed(tmp_path, no_a))
    assert set(s["logit"]["importance"]) == {"ab.a", "ab.b"} and s["logit"]["importance"]["ab.a"] == 0
