"""
Market regimes from a hidden-Markov model (SCRUM-349): the market moves between a few states (calm, trending, volatile); a Gaussian HMM on
volatility and trend features estimates them, walk-forward, and its FILTERED state probability (what is known up to each decision, never
smoothed with later data) becomes the signal `regime_state`, which a strategy or research/models.py can read like any other.

  python -m research regimes [--features @rv30,@rv120,@ret60] [--states 3] [--train 12M] [--predict 3M] [--write]

Rows are research/models.py's decisions (every 15 minutes, 09:30-13:15 IST), features as known then (research/combos.column).  The model:
K states (2-4), each a Gaussian with a diagonal covariance over the standardised features (standardised with the training window's mean
and spread); a transition matrix; fitted by Baum-Welch (EM) on the training window, several starts, the best likelihood kept.  States are
numbered by their mean of the first feature, low to high (with @rv first: state 0 is the calmest), so a number means the same thing in every
window.  Prediction: the forward filter, carried from the end of the training window through the prediction window, one decision at a time:
P(state | features up to now).  Written columns: p_state0 .. p_state{K-1} and state (the most likely), known_at = the decision + 1 minute.

Written in numpy on purpose: a few dozen lines, no new dependency.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

SIGNAL_ID = "regime_state"
DEFAULT_FEATURES = ("@rv30", "@rv120", "@ret60")
MIN_STATES, MAX_STATES = 2, 4
VAR_FLOOR = 1e-3


class BadRegimes(ValueError):
    pass


class GaussianHMM:
    """K hidden states, Gaussian emissions with diagonal covariance.  Missing values (NaN) in a row are left out of that row's likelihood."""

    def __init__(self, k: int, iters: int = 100, tol: float = 1e-4, starts: int = 4, seed: int = 0):
        if not MIN_STATES <= k <= MAX_STATES:
            raise BadRegimes(f"--states {k}: 2 to 4")
        self.k, self.iters, self.tol, self.starts, self.seed = k, iters, tol, starts, seed

    # ------------------------------------------------------------------------------------------ the pieces
    def _loglik_rows(self, X: np.ndarray) -> np.ndarray:
        """log N(x_t | state) for every row and state, shape (T, K); a missing feature contributes nothing."""
        ok = np.isfinite(X)
        Xz = np.where(ok, X, 0.0)
        out = np.zeros((len(X), self.k))
        for s in range(self.k):
            d = (Xz - self.mu[s]) ** 2 / self.var[s] + np.log(2 * np.pi * self.var[s])
            out[:, s] = -0.5 * np.where(ok, d, 0.0).sum(axis=1)
        return out

    def _forward(self, L: np.ndarray, p0: np.ndarray) -> tuple:
        """Scaled forward pass: (filtered P(state_t | x_1..t), log-likelihood).  Row t uses rows up to t only."""
        T = len(L)
        alpha = np.zeros((T, self.k))
        ll = 0.0
        prev = p0
        for t in range(T):
            m = L[t].max()
            a = (prev @ self.A if t else prev) * np.exp(L[t] - m)
            c = a.sum()
            alpha[t] = a / c
            ll += np.log(c) + m
            prev = alpha[t]
        return alpha, ll

    def _backward(self, L: np.ndarray) -> np.ndarray:
        T = len(L)
        beta = np.ones((T, self.k))
        for t in range(T - 2, -1, -1):
            m = L[t + 1].max()
            b = self.A @ (np.exp(L[t + 1] - m) * beta[t + 1])
            beta[t] = b / b.sum()
        return beta

    # ------------------------------------------------------------------------------------------ fitting
    def fit(self, X: np.ndarray) -> "GaussianHMM":
        rng = np.random.default_rng(self.seed)
        best = None
        for _ in range(self.starts):
            self._init(X, rng)
            prev_ll = -np.inf
            for _ in range(self.iters):
                L = self._loglik_rows(X)
                alpha, ll = self._forward(L, self.pi)
                beta = self._backward(L)
                gamma = alpha * beta
                gamma /= gamma.sum(axis=1, keepdims=True)
                xi = np.zeros((self.k, self.k))
                for t in range(len(X) - 1):
                    m = L[t + 1].max()
                    x = alpha[t][:, None] * self.A * (np.exp(L[t + 1] - m) * beta[t + 1])[None, :]
                    xi += x / x.sum()
                self.pi = gamma[0] + 1e-6
                self.pi /= self.pi.sum()
                self.A = xi + 1e-6
                self.A /= self.A.sum(axis=1, keepdims=True)
                ok = np.isfinite(X)
                for s in range(self.k):
                    w = gamma[:, s][:, None] * ok
                    tot = w.sum(axis=0) + 1e-9
                    self.mu[s] = (w * np.where(ok, X, 0.0)).sum(axis=0) / tot
                    self.var[s] = np.maximum((w * np.where(ok, (X - self.mu[s]) ** 2, 0.0)).sum(axis=0) / tot, VAR_FLOOR)
                if ll - prev_ll < self.tol:
                    break
                prev_ll = ll
            if best is None or ll > best[0]:
                best = (ll, self.pi.copy(), self.A.copy(), self.mu.copy(), self.var.copy())
        self.loglik, self.pi, self.A, self.mu, self.var = best
        order = np.argsort(self.mu[:, 0])                                   # state 0: the lowest mean of the first feature
        self.pi, self.A, self.mu, self.var = self.pi[order], self.A[np.ix_(order, order)], self.mu[order], self.var[order]
        return self

    def _init(self, X: np.ndarray, rng) -> None:
        rows = X[np.isfinite(X).all(axis=1)]
        if len(rows) < self.k * 5:
            raise BadRegimes(f"{len(rows)} complete rows: too few to fit {self.k} states")
        self.mu = rows[rng.choice(len(rows), self.k, replace=False)].copy()
        self.var = np.tile(np.maximum(rows.var(axis=0), VAR_FLOOR), (self.k, 1))
        self.A = np.full((self.k, self.k), 0.1 / max(self.k - 1, 1)) + np.eye(self.k) * (0.9 - 0.1 / max(self.k - 1, 1))
        self.A /= self.A.sum(axis=1, keepdims=True)
        self.pi = np.full(self.k, 1 / self.k)

    # ------------------------------------------------------------------------------------------ filtering
    def filter(self, X: np.ndarray, p0: np.ndarray | None = None) -> np.ndarray:
        """P(state_t | x_1..t) for every row: the forward filter only, never smoothed with later rows."""
        alpha, _ = self._forward(self._loglik_rows(X), self.pi if p0 is None else p0)
        return alpha


def _standardise(train: np.ndarray, *others: np.ndarray) -> tuple:
    mean = np.nanmean(train, axis=0)
    sd = np.nanstd(train, axis=0)
    sd = np.where(sd > 0, sd, 1.0)
    return tuple((x - mean) / sd for x in (train, *others))


def run(lake, store, underlying: str, d0: date, d1: date, features=DEFAULT_FEATURES, states: int = 3, train: str = "12M",
        predict: str = "3M") -> dict:
    """Walk-forward regimes: fit on each training window, filter through it and on through the prediction window."""
    from research import models
    feats = list(dict.fromkeys(f.strip() for f in features if f.strip()))
    pan = models.panel(lake, store, underlying, feats, d0, d1, horizons=(), target="sign")
    days = sorted(set(pan["day"]))
    wins = models.windows_for(days, d0, d1, train, predict)
    if not wins:
        raise BadRegimes(f"{len(days)} sessions in {d0}..{d1}: too few for a {train} training window and a {predict} prediction window")
    X_all = pan[feats].to_numpy(dtype=float)
    day_all = pan["day"].to_numpy()
    preds, report = [], []
    for i, (tr_days, te_days) in enumerate(wins):
        tr, te = np.isin(day_all, tr_days), np.isin(day_all, te_days)
        assert max(tr_days) < min(te_days)
        Xtr, Xte = _standardise(X_all[tr], X_all[te])
        hmm = GaussianHMM(states, seed=i).fit(Xtr)
        last = hmm.filter(Xtr)[-1]                                          # the state as of the end of training
        p = hmm.filter(Xte, p0=last @ hmm.A)
        out = pan.loc[te, ["ts", "t", "day"]].copy()
        for s in range(states):
            out[f"p_state{s}"] = p[:, s]
        out["state"] = p.argmax(axis=1)
        preds.append(out)
        report.append({"window": i, "train_from": str(min(tr_days)), "train_to": str(max(tr_days)), "predict_from": str(min(te_days)),
                       "predict_to": str(max(te_days)), "loglik": round(float(hmm.loglik), 2),
                       "means": {f"state{s}": dict(zip(feats, np.round(hmm.mu[s], 3).tolist())) for s in range(states)},
                       "stay_probability": np.round(np.diag(hmm.A), 3).tolist(),
                       "share_of_predicted_rows": np.round(np.bincount(out["state"], minlength=states) / max(len(out), 1), 3).tolist()})
    predictions = pd.concat(preds, ignore_index=True)
    return {"underlying": underlying, "from": str(d0), "to": str(d1), "features": feats, "states": states, "train": train, "predict": predict,
            "windows": report, "predicted_sessions": int(predictions["day"].nunique()), "predictions": predictions,
            "note": ("filtered probabilities only (no smoothing): a decision's state uses the features up to it; means are in units of the "
                     "training window's spread; state 0 has the lowest mean of the first feature")}


def write(store, underlying: str, res: dict) -> Path:
    base = Path(store) / "signals" / SIGNAL_ID / "v1"
    under = base / f"underlying={underlying}"
    if under.exists():
        for f in under.glob("date=*/part.parquet"):
            f.unlink()
    for d, g in res["predictions"].groupby("day"):
        folder = under / f"date={d}"
        folder.mkdir(parents=True, exist_ok=True)
        g = g.drop(columns=["day"]).rename(columns={"t": "decided_at"})
        g["known_at"] = g["decided_at"] + pd.Timedelta(minutes=1)
        g.to_parquet(folder / "part.parquet", index=False)
    (base / "model.json").write_text(json.dumps({k: v for k, v in res.items() if k != "predictions"} |
                                                {"written": datetime.now(timezone.utc).isoformat(timespec="seconds")}, indent=1, default=str))
    return base
