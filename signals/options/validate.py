"""
The IV gate (SCRUM-173, two checks since SCRUM-259): on the days where both exist, our IV backed out of 1-minute candle closes against our
IV from our own ticks and against the IV Upstox sends on the live feed.  Every history signal inherits the chain's error, so the history
signals are not trusted until this passes.

compare_iv(ctx) pairs, for each option minute present in both the candle chain (raw opt_1m) and the live chain (ticks), our candle IV with
our tick IV and the vendor IV at the end of that minute, over strikes within MAX_K of the forward.  gate() passes when both hold:

  data   our candle IV - our tick IV (same model, the candle against the ticks of the same minute): median |gap| <= 0.5 and p95 <= 2
         volatility points.  This is the error history inherits: the live engine computes the same IV from the ticks.
  model  our candle IV - Upstox IV, without the last day before expiry: median |gap| <= 1.5 points.  A gross-error check of our IV model
         (units, time to expiry, forward), which the data check cannot see because both of its sides use our model.  Upstox's model
         differs from ours by design (VPS, 6 Dec 2026: calls about +0.6 and puts -0.6 points against it on NIFTY, a different forward;
         the median gap 0.88 points and its p95 10 points, 24 on the last day before expiry), so it is not held to the data limits.

The 6 Dec 2026 measurement that set this (NIFTY, 5 sessions, 81,527 minutes): data median 0.03, p95 0.71; model without the last day
median 0.74.  BANKNIFTY (5 sessions, 92,631): data 0.02 / 0.48; model 0.17.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from signals.framework import Context

MAX_K = 0.02
GATE_MEDIAN = 0.005          # 0.5 volatility points: our candle IV against our tick IV
GATE_P95 = 0.02              # 2 volatility points
GATE_MODEL_MEDIAN = 0.015    # 1.5 volatility points: our candle IV against Upstox's, without the last day before expiry
MODEL_MIN_DTE = 1.0          # days to expiry; rows closer to expiry are left out of the model check


def compare_iv(ctx: Context, max_k: float = MAX_K) -> pd.DataFrame:
    return compare_chains(ctx.get("chain"), ctx.get("chain_live"), max_k)


def compare_chains(hist: pd.DataFrame, live: pd.DataFrame, max_k: float = MAX_K) -> pd.DataFrame:
    """Our candle-chain IV next to Upstox's IV from the tick chain, per (ts, expiry, strike, cp), for |k| <= max_k."""
    if hist is None or not len(hist) or live is None or not len(live):
        return pd.DataFrame()
    h = hist[(hist["k"].abs() <= max_k) & hist["iv"].notna()][["ts", "expiry", "strike", "cp", "k", "t", "iv", "fwd_src"]]
    lv = live[live["iv_vendor"].notna()][["ts", "expiry", "strike", "cp", "iv_vendor", "iv"]].rename(columns={"iv": "iv_ours_on_ticks"})
    m = h.merge(lv, on=["ts", "expiry", "strike", "cp"])
    m["gap"] = m["iv"] - m["iv_vendor"]
    m["gap_ticks"] = m["iv_ours_on_ticks"] - m["iv_vendor"]
    return m


def _summary(gap: pd.Series) -> dict:
    gap = gap.dropna()
    if not len(gap):
        return {"n": 0}
    a = gap.abs()
    return {"n": int(len(gap)), "median_abs": float(a.median()), "p95_abs": float(a.quantile(0.95)), "bias": float(gap.median())}


def gate(m: pd.DataFrame, median_max: float = GATE_MEDIAN, p95_max: float = GATE_P95, model_median_max: float = GATE_MODEL_MEDIAN) -> dict:
    """Pass or fail, and why (module docstring): the data check (candle IV against our tick IV) and the model check (candle IV against
    Upstox's IV, without the last day before expiry).  The top-level median_abs, p95_abs and bias are the data check's; the vendor
    comparison is under "model", with its by-days-to-expiry and per-side numbers."""
    if m is None or not len(m):
        return {"pass": False, "n": 0, "reason": "no overlap between candle IV and vendor IV"}
    dte = m["t"] * 365
    data = _summary(m["iv"] - m["iv_ours_on_ticks"] if "iv_ours_on_ticks" in m else pd.Series(dtype=float))
    data["pass"] = bool(data["n"] and data["median_abs"] <= median_max and data["p95_abs"] <= p95_max)
    model = _summary(m.loc[dte > MODEL_MIN_DTE, "gap"])
    model["pass"] = bool(model["n"] and model["median_abs"] <= model_median_max)
    allv = _summary(m["gap"])
    model.update(excludes=f"days to expiry <= {MODEL_MIN_DTE:g}", median_abs_all=allv["median_abs"], p95_abs_all=allv["p95_abs"],
                 bias_calls=float(m.loc[m["cp"] == "C", "gap"].median()), bias_puts=float(m.loc[m["cp"] == "P", "gap"].median()))
    bucket = pd.cut(dte, [0, 1, 3, 7, 40], labels=["0-1", "1-3", "3-7", "7+"])
    by = {}
    for k, g in m.groupby(bucket, observed=True):
        by[str(k)] = {"n": int(len(g)), "median_abs": float(g["gap"].abs().median()),
                      "median_abs_data": float((g["iv"] - g["iv_ours_on_ticks"]).abs().median()) if "iv_ours_on_ticks" in g else np.nan}
    out = {"n": data["n"], "median_abs": data.get("median_abs"), "p95_abs": data.get("p95_abs"), "bias": data.get("bias"),
           "median_abs_on_ticks": float(m["gap_ticks"].abs().median()) if "gap_ticks" in m else np.nan,
           "data": data, "model": model, "by_dte": by, "pass": data["pass"] and model["pass"]}
    why = []
    if not data["pass"]:
        why.append(f"data: candle IV against our tick IV, median {data.get('median_abs', float('nan')):.4f} (limit {median_max:g}), "
                   f"p95 {data.get('p95_abs', float('nan')):.4f} (limit {p95_max:g}), n {data['n']}")
    if not model["pass"]:
        why.append(f"model: candle IV against Upstox IV beyond {MODEL_MIN_DTE:g} day to expiry, median "
                   f"{model.get('median_abs', float('nan')):.4f} (limit {model_median_max:g}), n {model['n']}")
    if why:
        out["reason"] = "; ".join(why)
    return out
