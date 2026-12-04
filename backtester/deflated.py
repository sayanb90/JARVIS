"""
Is a Sharpe ratio real, given how many tries it took? (SCRUM-153)  The probabilistic and the deflated Sharpe ratio of Bailey and Lopez de Prado
("The Deflated Sharpe Ratio", 2014), on daily net P&L.

  psr(sr, T, skew, kurt, sr_star)   the probability that the true Sharpe is above sr_star, given an observed per-day Sharpe `sr` over T days whose
                                    returns have this skew and (non-excess) kurtosis: fat tails and negative skew make a high Sharpe less certain
  expected_max_sharpe(var, n)       the best per-day Sharpe to expect from n tries of a strategy with no edge, when the tries' Sharpes vary by `var`
  deflated_sharpe(daily, trials)    PSR against that bar: the chance the result is better than the luckiest of the tries that were made

Sharpe here is per day and NOT annualised (the formulas need the per-observation figure); the backtester's summary reports Sharpe x sqrt(250).
"""

from __future__ import annotations

import math
from statistics import NormalDist

import numpy as np

EULER_GAMMA = 0.5772156649015329
ANNUAL = math.sqrt(250)
_N = NormalDist()


def moments(x) -> tuple:
    """(per-day Sharpe, skew, kurtosis (normal = 3), T) of a series; Sharpe None when it has no spread."""
    a = np.asarray(x, dtype=float)
    T = len(a)
    if T < 2:
        return None, 0.0, 3.0, T
    m, sd = a.mean(), a.std(ddof=1)
    c = a - m
    m2 = (c ** 2).mean()
    skew = float((c ** 3).mean() / m2 ** 1.5) if m2 > 0 else 0.0
    kurt = float((c ** 4).mean() / m2 ** 2) if m2 > 0 else 3.0
    return (float(m / sd) if sd > 0 else None), skew, kurt, T


def psr(sr: float, T: int, skew: float = 0.0, kurt: float = 3.0, sr_star: float = 0.0) -> float:
    var = 1 - skew * sr + (kurt - 1) / 4 * sr ** 2
    if T < 2 or var <= 0:
        return float("nan")
    return _N.cdf((sr - sr_star) * math.sqrt(T - 1) / math.sqrt(var))


def expected_max_sharpe(var: float, n: int) -> float:
    if n <= 1 or var <= 0:
        return 0.0
    return math.sqrt(var) * ((1 - EULER_GAMMA) * _N.inv_cdf(1 - 1 / n) + EULER_GAMMA * _N.inv_cdf(1 - 1 / (n * math.e)))


def deflated_sharpe(daily_net, trial_sharpes) -> dict:
    """`daily_net`: the result's net P&L per trading day (days without a trade at 0).  `trial_sharpes`: the per-day Sharpe of every try in the
    strategy's family (the trial log), the result's own included; None for a try whose Sharpe is undefined (it still counts as a try, but adds
    nothing to the variance).  Returns the inputs and both probabilities."""
    trial_sharpes = list(trial_sharpes)
    sr, skew, kurt, T = moments(daily_net)
    ts = [s for s in trial_sharpes if s is not None and math.isfinite(s)]
    n = max(len(list(trial_sharpes)), 1)                              # every setting tried counts, even one without a Sharpe (no spread)
    var = float(np.var(ts, ddof=1)) if len(ts) > 1 else 0.0
    bar = expected_max_sharpe(var, n)
    out = {"sharpe_daily": None if sr is None else round(sr, 5), "sharpe_annualised": None if sr is None else round(sr * ANNUAL, 3),
           "days": T, "skew": round(skew, 4), "kurtosis": round(kurt, 4), "trials": n, "trial_sharpe_var": round(var, 8),
           "sr_star_daily": round(bar, 5), "psr_vs_zero": None, "dsr": None}
    if sr is not None:
        p0, d = psr(sr, T, skew, kurt, 0.0), psr(sr, T, skew, kurt, bar)
        out["psr_vs_zero"] = None if math.isnan(p0) else round(p0, 4)
        out["dsr"] = None if math.isnan(d) else round(d, 4)
    return out
