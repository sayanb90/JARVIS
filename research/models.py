"""
The multi-signal model, v1 (SCRUM-347): many signal columns weighed at once, trained walk-forward, its out-of-sample predictions stored as a
signal (`combo_score`) that a backtest and the research agent use like any other.

  python -m research model --features SIG.COL,SIG.COL,... [--target sign|move_vs_implied] [--horizons 120,180] [--from D] [--to D]
                           [--train 12M] [--predict 3M] [--keep-all] [--write]

Rows: one per session at each decision time, every 15 minutes from 09:30 to 13:15 IST (a bar's close), so a 2-3 hour hold ends before the
flat time.  Features: the newest value of each column known at the decision (research/combos.column: the same point-in-time read as the
screens, with the :chgN / :neg transforms and @rvN).  Targets, per horizon: `sign`, the forward index return above 0; `move_vs_implied`, the
size of the move over the move the ATM implied volatility priced, above 1 (what a bought straddle needs).

Models, both kept small on purpose (easy to read, hard to overfit; regime models and neural networks are SCRUM-349):
  logit   logistic regression with an L1, L2 or mixed penalty
  tree    gradient-boosted trees of depth at most 3 (150 trees, learning rate 0.05, 80 % row subsampling, at least 50 rows a leaf)
  mlp     (SCRUM-349, with --models logit,tree,mlp) a small network, two hidden layers of 16 and 8, L2 penalty; it is adopted
          only when its AUC beats both the logit and the tree in at least 2 of the last 3 windows (`adoption` in the summary)
Inputs are normalised first (`prepare`, SCRUM-356): each value against the same clock time of the 60 sessions before; --prepare raw keeps the
values and only standardises them.  The kind and strength of the penalty, the depth of the trees and the network's penalty are chosen per training
window, on its last quarter.
Which columns go in (`trim`): decided again on every training window, from its rows only and without reading the target.  A column that only
follows the index level is left out, and of a group of near-copies the one with the most values stays (research/quality.py's limits).  The
report says per window what was left out; --keep-all turns this off, to compare.
A feature can be the HMM regime (research/regimes.py), once written: regime_state.p_state2, regime_state.state.
Walk-forward: train on `train` (12 months), predict the next `predict` (3 months), roll by `predict`; a few sessions of embargo between them;
windows are built on each side of the sealed test set, never across it (backtester/walkforward.windows on testset.open_spans), so every
prediction is out of sample and none falls in the test set.

The report: per window and model, out-of-sample AUC and the mean per-session score (research/clock.py) of the predicted probability against the
forward return (or move), next to the best single feature (chosen and oriented on the training window); feature importances (the logit's standardised coefficients,
the tree's impurity importances), averaged over windows.  `beats_best_single` says whether a model earned its place: a higher AUC than the
best single feature in at least 2 of the last 3 windows.  With --write the predictions of the models that did (only those) go to
<store>/signals/combo_score/v1/ (columns <target>_<horizon>_<model>, known_at = the decision + 1 minute, only for predicted sessions) with
the model's settings in model.json; a later --write replaces the columns of the same target and keeps the other target's.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from research import combos, quality
from research.clock import Clock
from research import screen as scr

SIGNAL_ID = "combo_score"
DECISIONS_IST = tuple(range(9 * 60 + 30, 13 * 60 + 15 + 1, 15))     # minutes of the day: 09:30, 09:45, ... 13:15
TARGETS = ("sign", "move_vs_implied")
DEFAULT_HORIZONS = (120, 180)
EMBARGO_SESSIONS = 2
MIN_TRAIN_ROWS = 200
MAX_FEATURES = 30


class BadModel(ValueError):
    pass


def decision_rows(px: pd.DataFrame) -> np.ndarray:
    """Row numbers of the bars whose close (tod_min + 1) is a decision time."""
    return np.flatnonzero(np.isin(px["tod_min"].to_numpy() + 1, DECISIONS_IST))


def label(px: pd.DataFrame, h: int, target: str, iv) -> np.ndarray:
    """1.0 / 0.0 per minute, NaN where the horizon leaves the session or (move_vs_implied) no implied volatility is known."""
    if target == "sign":
        r = scr.target(px, h, "return")
        return np.where(np.isfinite(r), (r > 0).astype(float), np.nan)
    m = scr.target(px, h, "move_vs_implied", iv)
    return np.where(np.isfinite(m), (m > 1).astype(float), np.nan)


def panel(lake, store, underlying: str, features: list, d0: date, d1: date, horizons=DEFAULT_HORIZONS, target: str = "sign") -> pd.DataFrame:
    """One row per decision: ts (the bar), t (the decision, the bar's close), day, each feature as known at t, and per horizon the label
    (`y_<h>`) and the forward return or move used for the IC (`r_<h>`)."""
    if target not in TARGETS:
        raise BadModel(f"--target {target!r}: one of {', '.join(TARGETS)}")
    feats = list(dict.fromkeys(f.strip() for f in features if f.strip()))
    if not 1 <= len(feats) <= MAX_FEATURES:
        raise BadModel(f"--features takes 1 to {MAX_FEATURES} columns, not {len(feats)}")
    px, _ = scr._index_minutes(lake, underlying, d0, d1)
    if not len(px):
        raise BadModel(f"no index minutes for {underlying} in {d0}..{d1}")
    iv = scr.implied_vol(store, underlying, d0, d1, px["ts"] + pd.Timedelta(minutes=1)) if target == "move_vs_implied" else None
    cache: dict = {}
    cols = {f: combos.column(px, store, underlying, d0, d1, f, cache) for f in feats}
    rows = decision_rows(px)
    out = pd.DataFrame({"ts": px["ts"].to_numpy()[rows], "day": px["day"].to_numpy()[rows]})
    out["t"] = out["ts"] + pd.Timedelta(minutes=1)
    out["index"] = px["close"].to_numpy(dtype=float)[rows]
    for f in feats:
        out[f] = cols[f][rows]
    for h in horizons:
        out[f"y_{h}"] = label(px, h, target, iv)[rows]
        kind = "return" if target == "sign" else "move_vs_implied"
        out[f"r_{h}"] = scr.target(px, h, kind, iv)[rows]
    return out


BASELINE_MODELS = ("logit", "tree")                                  # v1: what a new model must beat
ALL_MODELS = ("logit", "tree", "mlp")
ADOPT_RECENT, ADOPT_WINS = 3, 2                                       # a new model is adopted when it beats both in 2 of the last 3 windows


PREPARE = ("clock", "raw")
INNER_SHARE = 0.25                                                    # the last quarter of a training window's sessions picks the settings
GRID = {                                                              # strongest regularisation first: a tie goes to the simpler model
    "logit": [{"C": c, "l1_ratio": r} for c in (0.001, 0.01, 0.03, 0.1, 1.0) for r in (1.0, 0.5, 0.0)],      # l1_ratio 1 = L1, 0 = L2, between = both
    "tree": [{"max_depth": d, "min_samples_leaf": n} for d, n in ((1, 100), (2, 100), (3, 50))],
    "mlp": [{"alpha": a} for a in (10.0, 1.0, 0.1)],
}


def prepare(pan: pd.DataFrame, feats: list, how: str = "clock") -> np.ndarray:
    """The model's inputs, normalised point in time (SCRUM-356).  "clock": each value's standing among the same clock time of the 60 sessions
    before (research/clock.py): every column has the same range, a spike is only "the highest seen", a drifting level is compared with its own
    recent past, and the time of day is taken out.  "raw": the values as they are (standardised inside each training window)."""
    if how not in PREPARE:
        raise BadModel(f"--prepare {how!r}: one of {', '.join(PREPARE)}")
    X = pan[feats].to_numpy(dtype=float)
    if how == "raw" or not len(pan):
        return X
    t = pd.to_datetime(pan["t"])
    c = Clock(pan["day"].to_numpy(), (t.dt.hour * 60 + t.dt.minute).to_numpy())
    return np.column_stack([c.rank(X[:, j])[c.di, c.mi] for j in range(len(feats))])


MIN_LEVEL_SESSIONS = 15                                               # sessions before a column can be called a price level (as research/quality.py)


def trim(train: pd.DataFrame, X: np.ndarray, feats: list) -> tuple[list, dict]:
    """(the columns that stay, what was left out and why), from one training window: `train` its raw rows, `X` the same rows prepared.  The
    target is not read, so nothing is picked for having worked."""
    by_day = train.groupby("day")
    level = by_day["index"].median()
    out: dict = {"index_level": [], "duplicate_of": {}}
    for f in feats:
        m = pd.DataFrame({"m": by_day[f].median(), "level": level}).replace([np.inf, -np.inf], np.nan).dropna()
        r = m["m"].rank().corr(m["level"].rank()) if len(m) >= MIN_LEVEL_SESSIONS and m["m"].nunique() > 1 else np.nan
        if np.isfinite(r) and abs(r) > quality.LEVEL:
            out["index_level"].append(f)
    P = pd.DataFrame(X, columns=feats).drop(columns=out["index_level"]).replace([np.inf, -np.inf], np.nan)
    if P.shape[1] > 1:
        n = P.notna().sum()
        for group in scr.clusters(P.corr(method="spearman", min_periods=100), quality.SAME):
            stays = min(group, key=lambda f: (-n[f], feats.index(f)))
            out["duplicate_of"].update({f: stays for f in group if f != stays})
    return [f for f in P.columns if f not in out["duplicate_of"]], out


def _logistic(C: float, l1_ratio: float):
    """C: a smaller one is a stronger penalty.  scikit-learn renamed it (alpha = 1 / C) in 1.10 and dropped `penalty` for l1_ratio in 1.8."""
    import sklearn
    from sklearn.linear_model import LogisticRegression
    v = tuple(int(x) for x in sklearn.__version__.split(".")[:2])
    kw = {"alpha": 1 / C} if v >= (1, 10) else {"C": C} if v >= (1, 8) else {"C": C, "penalty": "elasticnet"}
    return LogisticRegression(solver="saga", l1_ratio=l1_ratio, max_iter=2000, tol=1e-3, random_state=0, **kw)


def _models(how: str = "clock"):
    """{name: settings -> an unfitted pipeline}.  A normalised input's missing value is 0, its middle; a raw one's is the training median."""
    from sklearn.ensemble import GradientBoostingClassifier
    from sklearn.impute import SimpleImputer
    from sklearn.neural_network import MLPClassifier
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    def fill():                                                       # a column with no value in a window is kept, so the features stay in order
        kw = {"strategy": "constant", "fill_value": 0.0} if how == "clock" else {"strategy": "median"}
        return SimpleImputer(keep_empty_features=True, **kw)
    return {
        "logit": lambda **s: make_pipeline(fill(), StandardScaler(), _logistic(**s)),
        "tree": lambda **s: make_pipeline(fill(), StandardScaler(),    # trees need no scaling, but split poorly on values near 1e-6
                                          GradientBoostingClassifier(n_estimators=150, learning_rate=0.05, subsample=0.8, random_state=0, **s)),
        # SCRUM-349: a small feed-forward network, two hidden layers.  No early stopping: it held out random rows, whose neighbours in time it trained on
        "mlp": lambda **s: make_pipeline(fill(), StandardScaler(), MLPClassifier(hidden_layer_sizes=(16, 8), max_iter=300, random_state=0, **s)),
    }


def choose(make, grid: list, X: np.ndarray, y: np.ndarray, day: np.ndarray) -> dict:
    """The settings with the lowest log loss on the last INNER_SHARE of the training sessions, fitted on the sessions before them (with the
    embargo between).  Only the training window is read.  Too few rows to split: the first, most regularised, setting."""
    days = np.unique(day)
    cut = int(round(len(days) * (1 - INNER_SHARE)))
    a, b = np.isin(day, days[:max(cut - EMBARGO_SESSIONS, 0)]), np.isin(day, days[cut:])
    if a.sum() < MIN_TRAIN_ROWS // 2 or b.sum() < 20 or len(set(y[a])) < 2:
        return grid[0]
    best = None
    for s in grid:
        p = np.clip(make(**s).fit(X[a], y[a]).predict_proba(X[b])[:, 1], 1e-6, 1 - 1e-6)
        loss = float(-np.mean(y[b] * np.log(p) + (1 - y[b]) * np.log(1 - p)))
        if best is None or loss < best[0] - 1e-6:
            best = (loss, s)
    return best[1]


def _auc(y: np.ndarray, p: np.ndarray):
    from sklearn.metrics import roc_auc_score
    ok = np.isfinite(y) & np.isfinite(p)
    if ok.sum() < 20 or len(set(y[ok])) < 2:
        return None
    return round(float(roc_auc_score(y[ok], p[ok])), 4)


MIN_SESSION_ROWS = 8                                                   # decisions in a session before its score counts (16 a day at most)


def _session_ic(rows: pd.DataFrame, p: np.ndarray, r: np.ndarray, target: str):
    """(mean score over sessions, sessions counted): each decision's prediction against the predictions at the same clock time on earlier
    sessions of the window, as the screen scores a signal (research/clock.py)."""
    t = pd.to_datetime(rows["t"])
    c = Clock(rows["day"].to_numpy(), (t.dt.hour * 60 + t.dt.minute).to_numpy(), min_samples=MIN_SESSION_ROWS)
    s = c.score(p, r, centre=target != "sign")
    return (round(float(s.mean()), 4), len(s)) if len(s) else (None, 0)


def _importances(fitted, feats: list) -> dict:
    est = fitted.steps[-1][1]
    if not hasattr(est, "coef_") and not hasattr(est, "feature_importances_"):
        return {}                                                     # the network: no simple importance
    if hasattr(est, "coef_"):
        return {f: round(float(c), 4) for f, c in zip(feats, est.coef_[0])}
    return {f: round(float(c), 4) for f, c in zip(feats, est.feature_importances_)}


def windows_for(days: list, d0: date, d1: date, train: str, predict: str) -> list:
    """Walk-forward windows on each side of the sealed test set, never across it: [(train days, predict days)]."""
    from backtester import testset
    from backtester import walkforward as wf
    out = []
    for a, b in testset.open_spans(d0, d1, testset.load()):
        span = [d for d in days if a <= d <= b]
        for w in wf.windows(span, train, predict, embargo=EMBARGO_SESSIONS):
            out.append((list(w.train), list(w.test)))
    return out


def adoption(windows: list, horizon: str, candidates) -> dict:
    """SCRUM-349: a model beyond v1 is adopted for a horizon only when its out-of-sample AUC beats both the logit's and the tree's in at least
    ADOPT_WINS of the last ADOPT_RECENT windows that scored all three."""
    out = {}
    for name in candidates:
        scored = [w["horizons"].get(horizon, {}) for w in windows]
        scored = [h for h in scored if all((h.get(m) or {}).get("auc") is not None for m in (*BASELINE_MODELS, name))]
        recent = scored[-ADOPT_RECENT:]
        wins = sum(h[name]["auc"] > max(h[m]["auc"] for m in BASELINE_MODELS) for h in recent)
        out[name] = {"recent_windows": len(recent), "beat_both": wins,
                     "adopted": len(recent) >= ADOPT_RECENT and wins >= ADOPT_WINS}
    return out


def beats_best_single(windows: list, horizon: str, names) -> dict:
    """A model must beat the best single feature: a higher out-of-sample AUC in at least ADOPT_WINS of the last ADOPT_RECENT windows that
    scored both."""
    out = {}
    for name in names:
        both = [((h.get(name) or {}).get("auc"), (h.get("best_single_feature") or {}).get("auc")) for h in (w["horizons"].get(horizon, {}) for w in windows)]
        recent = [(m, b) for m, b in both if m is not None and b is not None][-ADOPT_RECENT:]
        wins = sum(m > b for m, b in recent)
        out[name] = {"recent_windows": len(recent), "wins": wins, "passed": len(recent) >= ADOPT_RECENT and wins >= ADOPT_WINS}
    return out


def only_better(res: dict) -> tuple[dict, list]:
    """(the result with only the predictions of models that beat the best single feature, the columns left out)."""
    bad = [f"{res['target']}_{h[:-1]}_{name}" for h, s in res["summary"].items() for name, v in s["beats_best_single"].items() if not v["passed"]]
    p = res["predictions"]
    bad = [c for c in bad if c in p.columns]
    return {**res, "predictions": p.drop(columns=bad)}, bad


def run(lake, store, underlying: str, features: list, d0: date, d1: date, horizons=DEFAULT_HORIZONS, target: str = "sign",
        train: str = "12M", predict: str = "3M", models: tuple = BASELINE_MODELS,
        how: str = "clock", keep_all: bool = False) -> dict:
    """Train and predict walk-forward; returns the report and the out-of-sample predictions (`predictions`, a DataFrame).  `models`: any of
    ALL_MODELS (the v1 pair by default); a model beyond v1 gets an adoption verdict against it."""
    bad = [m for m in models if m not in ALL_MODELS]
    if bad or not models:
        raise BadModel(f"--models {','.join(bad) or '(none)'}: any of {', '.join(ALL_MODELS)}")
    models = tuple(dict.fromkeys((*BASELINE_MODELS, *models)))        # v1 always runs: it is what a new model is judged against
    feats = list(dict.fromkeys(f.strip() for f in features if f.strip()))
    pan = panel(lake, store, underlying, feats, d0, d1, horizons, target)
    days = sorted(set(pan["day"]))
    wins = windows_for(days, d0, d1, train, predict)
    if not wins:
        raise BadModel(f"{len(days)} sessions in {d0}..{d1}: too few for a {train} training window and a {predict} prediction window")
    makers = {k: v for k, v in _models(how).items() if k in models}
    from backtester import testset
    ts = testset.load()
    if ts is not None:                                                # a sealed day is not even compared with
        pan = pan[[not ts.contains(d) for d in pan["day"]]].reset_index(drop=True)
    preds, report_windows = [], []
    imp: dict = {(h, m): [] for h in horizons for m in makers}
    X_all = prepare(pan, feats, how)
    day_all = pan["day"].to_numpy()
    for i, (tr_days, te_days) in enumerate(wins):
        tr, te = np.isin(day_all, tr_days), np.isin(day_all, te_days)
        assert max(tr_days) < min(te_days)                                   # training ends before its prediction window starts
        w = {"window": i, "train_from": str(min(tr_days)), "train_to": str(max(tr_days)), "predict_from": str(min(te_days)),
             "predict_to": str(max(te_days)), "horizons": {}}
        kept, w["left_out"] = (feats, {}) if keep_all else trim(pan[tr], X_all[tr], feats)
        if not kept:
            raise BadModel(f"every column only follows the index level in {w['train_from']}..{w['train_to']}: nothing to train on (--keep-all to use them)")
        w["features"] = kept
        X = X_all[:, [feats.index(f) for f in kept]]
        out = pan.loc[te, ["ts", "t", "day"]].copy()
        for h in horizons:
            y, r = pan[f"y_{h}"].to_numpy(dtype=float), pan[f"r_{h}"].to_numpy(dtype=float)
            fit_rows = tr & np.isfinite(y)
            hz: dict = {"train_rows": int(fit_rows.sum()), "predict_rows": int((te & np.isfinite(y)).sum())}
            if fit_rows.sum() < MIN_TRAIN_ROWS or len(set(y[fit_rows])) < 2:
                hz["note"] = f"too few training rows ({int(fit_rows.sum())})"
                w["horizons"][f"{h}m"] = hz
                continue
            for name, make in makers.items():
                picked = choose(make, GRID[name], X[fit_rows], y[fit_rows], day_all[fit_rows])
                m = make(**picked).fit(X[fit_rows], y[fit_rows])
                p = m.predict_proba(X[te])[:, 1]
                out[f"{target}_{h}_{name}"] = p
                ic, n = _session_ic(pan[te], p, r[te], target)
                hz[name] = {"auc": _auc(y[te], p), "session_ic": ic, "sessions": n, "settings": picked}
                if name == "logit":
                    hz[name]["dropped"] = [f for f, c in zip(kept, m.steps[-1][1].coef_[0]) if c == 0]      # what L1 left out
                got = _importances(m, kept)
                if got:
                    imp[(h, name)].append(got)
            best = None                                                     # the best single feature, chosen and oriented on the training window
            for j, f in enumerate(kept):
                x = X[:, j]
                sign = np.sign(pd.Series(x[fit_rows]).corr(pd.Series(y[fit_rows]), method="spearman") or 0) or 1.0
                known = _auc(y[fit_rows], sign * x[fit_rows])
                if known is not None and (best is None or known > best["train_auc"]):
                    best = {"feature": f, "train_auc": known, "orientation": int(sign)}
            if best is not None:                                            # then scored once, on the prediction window
                x = best["orientation"] * X[te, kept.index(best["feature"])]
                ic, n = _session_ic(pan[te], x, r[te], target)
                best = {**best, "auc": _auc(y[te], x), "session_ic": ic}
            hz["best_single_feature"] = best
            w["horizons"][f"{h}m"] = hz
        report_windows.append(w)
        preds.append(out)
    predictions = pd.concat(preds, ignore_index=True) if preds else pd.DataFrame()
    summary = {}
    for h in horizons:
        hk = f"{h}m"
        rows = [w["horizons"].get(hk, {}) for w in report_windows]
        s = {}
        for name in makers:
            aucs = [x[name]["auc"] for x in rows if name in x and x[name]["auc"] is not None]
            ics = [x[name]["session_ic"] for x in rows if name in x and x[name]["session_ic"] is not None]
            s[name] = {"mean_auc": round(float(np.mean(aucs)), 4) if aucs else None,
                       "mean_session_ic": round(float(np.mean(ics)), 4) if ics else None, "windows": len(aucs)}
            if imp[(h, name)]:
                s[name]["importance"] = dict(sorted({f: round(float(np.mean([d.get(f, 0.0) for d in imp[(h, name)]])), 4) for f in feats}.items(),
                                                    key=lambda kv: -abs(kv[1])))
        best_aucs = [x["best_single_feature"]["auc"] for x in rows if (x.get("best_single_feature") or {}).get("auc") is not None]
        s["best_single_feature_mean_auc"] = round(float(np.mean(best_aucs)), 4) if best_aucs else None
        s["beats_best_single"] = beats_best_single(report_windows, hk, makers)
        extra = [m for m in makers if m not in BASELINE_MODELS]
        if extra:
            s["adoption"] = adoption(report_windows, hk, extra)
        summary[hk] = s
    return {"underlying": underlying, "from": str(d0), "to": str(d1), "target": target, "features": feats, "train": train, "predict": predict,
            "prepare": how, "left_out": _left_out(report_windows), "decisions_ist": [f"{m // 60:02d}:{m % 60:02d}" for m in DECISIONS_IST], "windows": report_windows, "summary": summary,
            "predicted_sessions": int(predictions["day"].nunique()) if len(predictions) else 0, "predictions": predictions,
            "note": ("out of sample only: every prediction comes from a model trained on earlier sessions; AUC 0.5 and IC 0 are chance. "
                     "importance: logit = standardised coefficient, tree = impurity importance; averaged over windows")}


def _left_out(windows: list) -> dict:
    """{column: {reason: windows}} over the whole run."""
    out: dict = {}
    for w in windows:
        lo = w["left_out"]
        for f, why in [*((f, "index_level") for f in lo.get("index_level", [])), *((f, f"duplicate of {k}") for f, k in lo.get("duplicate_of", {}).items())]:
            out.setdefault(f, {}).setdefault(why, 0)
            out[f][why] += 1
    return out


def replace_signal(under: Path, pred: pd.DataFrame) -> None:
    """Write one file per session of `pred` (ts, t, day, values) as <under>/date=D/part.parquet, known_at = the decision + 1 minute, replacing
    what was there all at once: the new set is written beside it and swapped in only when complete, so a crash mid-write leaves the previous
    signal whole (loop review of #172)."""
    import shutil
    new, old = under.with_name(under.name + ".new"), under.with_name(under.name + ".old")
    for p in (new, old):
        if p.exists():
            shutil.rmtree(p)
    for d, g in pred.groupby("day"):
        folder = new / f"date={d}"
        folder.mkdir(parents=True, exist_ok=True)
        g = g.drop(columns=["day"]).rename(columns={"t": "decided_at"})
        g["known_at"] = g["decided_at"] + pd.Timedelta(minutes=1)
        g.to_parquet(folder / "part.parquet", index=False)
    new.mkdir(parents=True, exist_ok=True)
    if under.exists():
        under.rename(old)
    new.rename(under)
    if old.exists():
        shutil.rmtree(old)


def write(store, underlying: str, res: dict) -> Path:
    """The predictions as the signal combo_score (v1): one file per predicted session, known_at = the decision + 1 minute; a later --write
    replaces the columns of its own target and keeps the other target's (SCRUM-354: the agent's second model erased its first)."""
    base = Path(store) / "signals" / SIGNAL_ID / "v1"
    under, pred = base / f"underlying={underlying}", res["predictions"]
    old = [pd.read_parquet(f) for f in sorted(under.glob("date=*/part.parquet"))]
    if old:
        prev = pd.concat(old, ignore_index=True).rename(columns={"decided_at": "t"})
        other = [c for c in prev.columns if c not in ("ts", "t", "known_at") and not c.startswith(f"{res['target']}_")]
        if other:
            pred = pred.merge(prev[["ts", "t", *other]].dropna(subset=other, how="all"), on=["ts", "t"], how="outer")
            pred = pred.assign(day=pd.to_datetime(pred["ts"]).dt.date).sort_values("ts").reset_index(drop=True)
    replace_signal(under, pred)
    note = {k: v for k, v in res.items() if k != "predictions"} | {"written": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    f = base / "model.json"
    kept = json.loads(f.read_text()).get("by_target", {}) if f.exists() else {}
    f.write_text(json.dumps(note | {"by_target": {**kept, f"{underlying}:{res['target']}": note}}, indent=1, default=str))
    return base
