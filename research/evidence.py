"""
Evidence weights (SCRUM-236): how much each signal column has earned the right to count, from its own history, recomputed every night and read
point-in-time.  A signal with 20 sessions is mostly noise however good it looks; one with 400 sessions and a steady edge is not.  The weight rises
by itself as sessions accumulate, falls when the edge decays, and stays near zero for noise.  Nobody sets it by hand.

The edge of a column at a horizon, on one session, is its score against the index's forward return that session, each minute compared with the
same clock minute of earlier sessions (research/clock.py, SCRUM-354).  Over its
sessions: the mean m and its error s (the larger of Newey-West and plain).  Across the whole catalogue, per horizon, an empirical-Bayes prior is fitted
by EM (nothing hand-set):

    true edge = 0                with probability 1 - pi1      (most signals: no edge)
    true edge ~ N(0, tau^2)      with probability pi1

  p_nonnull   = pi1 N(m; 0, tau^2 + s^2) / [pi1 N(m; 0, tau^2 + s^2) + (1 - pi1) N(m; 0, s^2)]     (1 - the local false discovery rate)
  shrinkage   = tau^2 / (tau^2 + s^2)                                                             (-> 1 as sessions grow)
  posterior   = p_nonnull * shrinkage * m                                                          (the posterior mean edge)
  weight      = min(p_nonnull, p_nonnull over the last RECENT sessions, same sign) * shrinkage * regime_coverage

A young column has a large s, so its shrinkage is small and so is its weight, whatever it shows (with a few sessions per column the catalogue cannot
tell edge from noise and p_nonnull alone says little: every column looks alike).  As s shrinks, the shrinkage goes to 1, a real edge separates from
zero and p_nonnull -> 1; noise, with m near zero and s small, goes to 0.  The recent window makes a decayed edge lose
its weight even while its long average is still positive.  regime_coverage is the share of the REGIME_CELLS market regimes (VIX low/mid/high, expiry
day or not, trend or range day) in which the column has at least MIN_PER_REGIME sessions: a column seen only in calm, trending weeks is capped.

Sessions are cached per signal under <research dir>/evidence/<method>/sessions/ (each session's IC uses only that session's data and earlier values, so a cached
session never changes); the nightly table goes to <research dir>/evidence/<method>/date=D/<underlying>.parquet and uses sessions up to D only.  The sealed test
set is never read.

  update(lake, store, underlying, asof)      adds every missing session up to asof to the cache
  compute(underlying, asof)                  the table from the cache, sessions <= asof
  write(underlying, asof) / history(...)     the dated table(s)
  as_of(key, d) / table_as_of(d)             the newest table dated d or earlier (a decision on day X reads as_of(..., X - 1 day))
  shrink(m, s)                               the prior fitted on any set of (mean, error) pairs; the screen ranks by its posterior edge
"""

from __future__ import annotations

import json
import math
import os
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from backtester import testset
from research.clock import LOOKBACK

RECENT = 60                     # sessions in the recent window
MIN_SESSIONS = 5                # a column with fewer sessions gets no weight
MIN_PER_REGIME = 5
REGIME_CELLS = ("vix=low", "vix=mid", "vix=high", "expiry=yes", "expiry=no", "day=trend", "day=range")
TREND_DAY = 0.5                 # |close - open| / (high - low) of the index at or above this: a trend day
GATE_WEIGHT = 0.5               # the promotion gate marks a strategy whose entry signals weigh less than this as paper-only
PI1_BOUNDS = (0.02, 0.98)
TAU2_FLOOR = 1e-6
START = date(2024, 1, 1)


def folder() -> Path:
    """One folder per scoring method: sessions and tables made another way are left on disk and never mixed in (SCRUM-354)."""
    from research.screen import METHOD
    from research.tools import research_dir
    return research_dir() / "evidence" / METHOD


def _horizon_name(h) -> str:
    return "close" if h == "close" else f"{h}m"


# ---------------------------------------------------------------------------------------------- the empirical-Bayes prior
def _norm_pdf(x, var):
    return np.exp(-0.5 * x * x / var) / np.sqrt(2 * np.pi * var)


def fit_prior(m, s, iters: int = 500) -> tuple:
    """(pi1, tau2) of the spike-and-slab prior by EM on column means m with errors s."""
    m, s = np.asarray(m, float), np.asarray(s, float)
    ok = np.isfinite(m) & np.isfinite(s) & (s > 0)
    m, v = m[ok], s[ok] ** 2
    if len(m) < 2:
        return 0.5, max(float(np.mean(m ** 2)) if len(m) else TAU2_FLOOR, TAU2_FLOOR)
    pi1, tau2 = 0.5, max(float(np.mean(m ** 2 - v)), float(np.median(v)), TAU2_FLOOR)
    for _ in range(iters):
        a, b = pi1 * _norm_pdf(m, tau2 + v), (1 - pi1) * _norm_pdf(m, v)
        r = a / np.maximum(a + b, 1e-300)
        new_pi = float(np.clip(r.mean(), *PI1_BOUNDS))
        new_tau = max(float((r * (m ** 2 - v)).sum() / max(r.sum(), 1e-12)), TAU2_FLOOR)
        if abs(new_pi - pi1) < 1e-8 and abs(new_tau - tau2) < 1e-12:
            pi1, tau2 = new_pi, new_tau
            break
        pi1, tau2 = new_pi, new_tau
    return pi1, tau2


def p_nonnull(m, s, pi1: float, tau2: float) -> np.ndarray:
    m, v = np.asarray(m, float), np.asarray(s, float) ** 2
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        a, b = pi1 * _norm_pdf(m, tau2 + v), (1 - pi1) * _norm_pdf(m, v)
        r = a / (a + b)
    return np.where(np.isfinite(m) & np.isfinite(v) & (v > 0), np.nan_to_num(r, nan=1.0), np.nan)


def shrink(m, s, prior: tuple | None = None) -> pd.DataFrame:
    """Posterior of each (mean, error) pair under the prior fitted on all of them (or the one given)."""
    m, s = np.asarray(m, float), np.asarray(s, float)
    pi1, tau2 = prior or fit_prior(m, s)
    r = p_nonnull(m, s, pi1, tau2)
    b = tau2 / (tau2 + s ** 2)
    return pd.DataFrame({"p_nonnull": r, "shrinkage": b, "posterior": r * b * m, "pi1": pi1, "tau2": tau2})


# ---------------------------------------------------------------------------------------------- the session cache
def _cache(underlying: str) -> Path:
    return folder() / "sessions" / f"underlying={underlying}"


def _signal_file(base: Path, sid: str) -> Path:
    """The sessions of one signal.  One that is read another way than before (backtester.data.READING) starts a new file; the old one stays on disk,
    unused, so scores of the old and the new reading are never averaged."""
    from backtester.data import READING
    return base / (f"signal={sid}@{READING[sid]}.parquet" if sid in READING else f"signal={sid}.parquet")


def _read(p: Path) -> pd.DataFrame:
    return pd.read_parquet(p) if p.exists() else pd.DataFrame()


def _open_days(days, ts) -> list:
    return [d for d in days if ts is None or not ts.contains(d)]


def update(lake, store, underlying: str, asof: date, signals: list | None = None, d0: date = START, log=None) -> dict:
    """Adds every session up to `asof` that the cache does not have yet (outside the test set), per signal; returns what was added."""
    from research import screen
    say = log or (lambda *a: None)
    ts = testset.load()
    base = _cache(underlying)
    base.mkdir(parents=True, exist_ok=True)
    labels = _read(base / "days.parquet")
    known_days = set(labels["day"]) if len(labels) else set()
    added: dict = {}
    for sid in signals or screen.store_signals(store):
        f = _signal_file(base, sid)
        have = _read(f)
        done = set(have["day"]) if len(have) else set()
        have_days = sorted(_open_days(screen._files(store, sid, underlying, d0, asof), ts))
        todo = [d for d in have_days if d not in done]
        if not todo:
            continue
        i = have_days.index(todo[0])
        use = have_days[max(0, i - LOOKBACK):]                       # the earlier sessions each new one is compared with (never a sealed day)
        px, vix = screen._index_minutes(lake, underlying, use[0], use[-1])
        px = px[px["day"].isin(set(use))].reset_index(drop=True)
        fresh = set(px["day"]) & set(todo)
        if not fresh:
            continue
        new_days = sorted(fresh - known_days)
        if new_days:
            labels = pd.concat([labels, _labels(lake, underlying, px[px["day"].isin(set(new_days))], vix)], ignore_index=True)
            known_days |= set(new_days)
        clock = screen.session_clock(px)
        outcome = {h: clock.outcome(screen._forward(px, h)) for h in screen.HORIZONS}
        rows = []
        for c, v in screen.signal_values(store, sid, underlying, use[0], use[-1], px["ts"] + pd.Timedelta(minutes=1)).items():
            z = clock.rank(v)
            for h in screen.HORIZONS:
                ics = clock.scores(z, outcome[h])
                rows += [{"key": f"{sid}.{c}", "horizon": _horizon_name(h), "day": d, "ic": float(x)} for d, x in ics.items() if d in fresh]
        rows += [{"key": "", "horizon": "", "day": d, "ic": float("nan")} for d in sorted(fresh)]    # done, even with no IC
        out = pd.concat([have, pd.DataFrame(rows)], ignore_index=True) if len(have) else pd.DataFrame(rows)
        out.to_parquet(f, index=False)
        added[sid] = len(fresh)
        say(f"{sid}: {added[sid]} sessions added")
    if len(labels):
        labels.sort_values("day").drop_duplicates("day", keep="last").to_parquet(base / "days.parquet", index=False)
    return added


def _labels(lake, underlying: str, px: pd.DataFrame, vix: pd.Series) -> pd.DataFrame:
    """Per session: the VIX close, expiry day or not, trend or range day (from the index's minutes)."""
    from research.screen import _expiry_days
    expiry = _expiry_days(lake, underlying)
    g = px.groupby("day")["close"]
    first, last, hi, lo = g.first(), g.last(), g.max(), g.min()
    rng = (hi - lo).replace(0, np.nan)
    return pd.DataFrame({"day": first.index, "vix": [float(vix.get(d, np.nan)) for d in first.index],
                         "expiry": [d in expiry for d in first.index],
                         "trend": ((last - first).abs() / rng >= TREND_DAY).fillna(False).to_numpy()})


def sessions(underlying: str, asof: date) -> tuple:
    """(session ICs, session labels), every session up to asof."""
    base = _cache(underlying)
    parts = [pd.read_parquet(p) for p in sorted(base.glob("signal=*.parquet"))
             if p == _signal_file(base, p.stem.split("=", 1)[1].split("@", 1)[0])]
    ics = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["key", "horizon", "day", "ic"])
    ics = ics[(ics["key"] != "") & (ics["day"] <= asof)]
    labels = _read(base / "days.parquet")
    labels = labels[labels["day"] <= asof] if len(labels) else pd.DataFrame(columns=["day", "vix", "expiry", "trend"])
    return ics, labels


# ---------------------------------------------------------------------------------------------- the table
def _stats(x: np.ndarray) -> tuple:
    from research.screen import newey_west_se
    n = len(x)
    if n < MIN_SESSIONS:
        return n, float("nan"), float("nan")
    return n, float(x.mean()), max(newey_west_se(x), float(x.std(ddof=1)) / math.sqrt(n))


def compute(underlying: str, asof: date) -> pd.DataFrame:
    """One row per (column, horizon): the evidence as of `asof` (sessions up to asof only)."""
    ics, labels = sessions(underlying, asof)
    if not len(ics):
        return pd.DataFrame()
    cells = pd.DataFrame({"day": labels["day"]})
    if labels["vix"].notna().sum() >= 3:
        lo, hi = labels["vix"].quantile([1 / 3, 2 / 3])                    # terciles of the VIX seen up to asof
        cells["vix"] = np.where(labels["vix"] <= lo, "vix=low", np.where(labels["vix"] > hi, "vix=high", "vix=mid"))
        cells.loc[labels["vix"].isna().to_numpy(), "vix"] = None
    else:
        cells["vix"] = None
    cells["expiry"] = np.where(labels["expiry"].astype(bool), "expiry=yes", "expiry=no")
    cells["trend"] = np.where(labels["trend"].astype(bool), "day=trend", "day=range")
    cells = cells.set_index("day")
    rows = []
    for (key, h), g in ics.sort_values("day").groupby(["key", "horizon"], sort=True):
        x = g["ic"].to_numpy(dtype=float)
        x = x[np.isfinite(x)]
        n, m, s = _stats(x)
        nr, mr, sr = _stats(x[-RECENT:]) if len(x) > RECENT else (n, m, s)
        seen = cells.reindex(g["day"])
        counts = pd.concat([seen[c].value_counts() for c in ("vix", "expiry", "trend")]) if len(seen) else pd.Series(dtype=int)
        covered = sorted(c for c in REGIME_CELLS if counts.get(c, 0) >= MIN_PER_REGIME)
        rows.append({"key": key, "signal": key.split(".", 1)[0], "column": key.split(".", 1)[1], "horizon": h, "sessions": n,
                     "first_day": g["day"].min(), "last_day": g["day"].max(), "edge_mean": m, "edge_se": s,
                     "t": m / s if s and s > 0 else float("nan"), "recent_sessions": nr, "recent_mean": mr, "recent_se": sr,
                     "regime_coverage": len(covered) / len(REGIME_CELLS), "regimes_seen": ",".join(covered)})
    t = pd.DataFrame(rows)
    out = []
    for h, g in t.groupby("horizon", sort=False):
        g = g.copy()
        prior = fit_prior(g["edge_mean"], g["edge_se"])
        post = shrink(g["edge_mean"], g["edge_se"], prior)
        rec = p_nonnull(g["recent_mean"], g["recent_se"], *prior)
        same = np.sign(g["recent_mean"].to_numpy()) == np.sign(g["edge_mean"].to_numpy())
        g["pi1"], g["tau2"] = prior
        g["p_nonnull"], g["shrinkage"], g["posterior_edge"] = post["p_nonnull"].to_numpy(), post["shrinkage"].to_numpy(), post["posterior"].to_numpy()
        g["recent_p_nonnull"] = np.where(same, rec, 0.0)
        w = np.fmin(g["p_nonnull"].to_numpy(), g["recent_p_nonnull"].to_numpy()) * g["shrinkage"].to_numpy() * g["regime_coverage"].to_numpy()
        g["weight"] = np.where(g["sessions"] >= MIN_SESSIONS, np.nan_to_num(w), 0.0).round(4)
        out.append(g)
    res = pd.concat(out, ignore_index=True)
    res.insert(0, "asof", asof)
    res.insert(1, "underlying", underlying)
    return res.sort_values(["horizon", "weight", "key"], ascending=[True, False, True]).reset_index(drop=True)


def path(underlying: str, d: date) -> Path:
    return folder() / f"date={d}" / f"{underlying}.parquet"


def write(underlying: str, asof: date) -> dict:
    t = compute(underlying, asof)
    p = path(underlying, asof)
    p.parent.mkdir(parents=True, exist_ok=True)
    t.to_parquet(p, index=False)
    summary = {"underlying": underlying, "asof": str(asof), "columns": int(t["key"].nunique()) if len(t) else 0, "rows": len(t),
               "prior": ({h: {"pi1": round(float(g["pi1"].iloc[0]), 4), "tau2": float(g["tau2"].iloc[0])} for h, g in t.groupby("horizon")}
                         if len(t) else {}),
               "weight_above_half": int((t["weight"] >= GATE_WEIGHT).sum()) if len(t) else 0, "file": str(p)}
    if len(t):
        top = t.sort_values("weight", ascending=False).head(20)
        summary["top"] = [{k: (round(v, 5) if isinstance(v, float) else str(v) if isinstance(v, date) else v) for k, v in r.items()
                           if k in ("key", "horizon", "sessions", "edge_mean", "posterior_edge", "p_nonnull", "regime_coverage", "weight")}
                          for r in top.to_dict("records")]
    p.with_suffix(".json").write_text(json.dumps(summary, indent=1, default=str))
    return summary


def history(underlying: str, d0: date, d1: date, refresh: bool = False) -> list:
    """A dated table for every cached session day in [d0, d1] that has none (so a backtest over the past reads weights as they were)."""
    _, labels = sessions(underlying, d1)
    done = []
    for d in sorted(x for x in (labels["day"] if len(labels) else []) if d0 <= x <= d1):
        if refresh or not path(underlying, d).exists():
            write(underlying, d)
            done.append(str(d))
    return done


# ---------------------------------------------------------------------------------------------- reading, point-in-time
_TABLES: dict = {}


def table_as_of(d: date, underlying: str = "NIFTY") -> pd.DataFrame | None:
    """The newest table dated d or earlier (None when there is none): only data up to d."""
    base = folder()
    best = None
    for p in base.glob(f"date=*/{underlying}.parquet") if base.is_dir() else []:
        try:
            pd_ = date.fromisoformat(p.parent.name.split("=", 1)[1])
        except ValueError:
            continue
        if pd_ <= d and (best is None or pd_ > best[0]):
            best = (pd_, p)
    if best is None:
        return None
    k = (str(best[1]), best[1].stat().st_mtime)
    if k not in _TABLES:
        _TABLES.clear() if len(_TABLES) > 64 else None
        _TABLES[k] = pd.read_parquet(best[1])
    return _TABLES[k]


def as_of(key: str, d: date, underlying: str = "NIFTY", horizon: str | None = None) -> dict | None:
    """The evidence of one column ('signal.column') as of d: at `horizon`, or at its best-weighted horizon.  None when no table or no row."""
    t = table_as_of(d, underlying)
    if t is None or not len(t):
        return None
    rows = t[(t["key"] == key) & ((t["horizon"] == horizon) if horizon else True)]
    if not len(rows):
        return None
    return rows.sort_values("weight", ascending=False).iloc[0].to_dict()


def weight(keys: list, d: date, underlying: str = "NIFTY", horizon: str | None = None) -> float | None:
    """The mean weight of the columns as of d (a column with no row counts as 0); None when no table exists as of d."""
    if table_as_of(d, underlying) is None:
        return None
    ws = [(as_of(k, d, underlying, horizon) or {}).get("weight", 0.0) for k in keys]
    return float(np.mean(ws)) if ws else 0.0


def blend(keys: list, d: date, underlying: str = "NIFTY", horizon: str | None = None) -> dict | None:
    """Blend weights of several columns: |posterior edge|, normalised to sum to 1 (None when no table, or every posterior is 0)."""
    if table_as_of(d, underlying) is None:
        return None
    e = {k: abs((as_of(k, d, underlying, horizon) or {}).get("posterior_edge", 0.0) or 0.0) for k in keys}
    tot = sum(e.values())
    return {k: v / tot for k, v in e.items()} if tot > 0 else None


def nightly(lake, store, underlying: str, asof: date | None = None) -> dict:
    asof = asof or (date.today() - timedelta(days=1))
    added = update(lake, store, underlying, asof)
    return {"added": added, **write(underlying, asof)}


def env_underlyings() -> list:
    return [u.strip() for u in os.getenv("JARVIS_EVIDENCE_UNDERLYINGS", "NIFTY,BANKNIFTY").split(",") if u.strip()]
