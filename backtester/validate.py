"""
Is a backtest's P&L more than luck and cheap fills? (SCRUM-221)

  random_baseline(bt, res, n)   the same strategy with its entry rule replaced by a coin: entries at random minutes, at the rate the real rule fired,
                                with the real rule's conviction scores drawn at random for sizing; exits, stops, targets, sizing, costs and fills unchanged.
                                Run n times (seeded), it gives the P&L a strategy earns with no information in its entries.  The real P&L's place in
                                that distribution (percentile, p-value) is the first check every strategy must pass: a signal that does not beat a coin
                                adds nothing, however good its P&L looks.
  cost_sensitivity(res)         P&L if the spread were 0.5x, 2x or 3x what was charged, the spread multiple and the extra rupees per trade that bring the
                                P&L to zero, and costs and spread against the gross.  First order: fills move by the spread, the stop and target levels
                                with them; a trade that would have exited differently is not re-simulated.
  breakdown(res, prices)        longest losing streaks, time in the market, and P&L by year, month, entry hour (IST), days to expiry and India VIX level.

Everything here reads a finished Result (and, for the baseline, the Backtest it came from); nothing is written.
"""

from __future__ import annotations

import math
from typing import Optional

import numpy as np
import pandas as pd

from backtester.engine import IST, Backtest, Result

SESSION_MINUTES = 375
DTE_BINS = [(-1, 0, "0 (expiry day)"), (0, 1, "1"), (1, 3, "2-3"), (3, 7, "4-7"), (7, 10_000, "8+")]
VIX_BINS = [(0, 12, "<12"), (12, 15, "12-15"), (15, 20, "15-20"), (20, 1_000, "20+")]


# ---------------------------------------------------------------------------------------------- 1. random entries
class _RandomEntries(Backtest):
    """A Backtest that shares everything with `base` (prices, signal table, spreads) but enters at random."""

    def __init__(self, base: Backtest, p: float, scores: list, seed: int):
        self.__dict__.update(base.__dict__)
        self.p, self.scores, self.rng = p, list(scores), np.random.default_rng(seed)
        self.entry_checks = self.entry_signals = 0
        self.explain = False                                          # its coin replaces the rule: nothing to explain, and no extra work

    def entry_ok(self, row: dict, day=None) -> tuple:
        if self.rng.random() < self.p:
            return True, float(self.rng.choice(self.scores)) if self.scores else 0.0
        return False, 0.0


def _net(res: Result) -> float:
    return float(sum(t.net for t in res.trades))


def _sharpe(res: Result) -> Optional[float]:
    from backtester.report import daily_frame
    dl = daily_frame(res)
    sd = float(dl["net"].std(ddof=1)) if len(dl) > 1 else 0.0
    return float(dl["net"].mean() / sd * math.sqrt(250)) if sd > 0 else None


def entry_rate(bt: Backtest) -> float:
    return bt.entry_signals / bt.entry_checks if bt.entry_checks else 0.0


def random_results(bt: Backtest, res: Result, n: int = 20, seed: int = 0, log=None) -> list:
    """`n` runs of `bt`'s strategy with its entry rule replaced by a coin at the rate the real rule fired (seeds seed .. seed+n-1)."""
    p = entry_rate(bt)
    scores = [t.score for t in res.trades] + [s["score"] for s in res.skipped if "score" in s]
    out = []
    for i in range(n):
        out.append(_RandomEntries(bt, p, scores, seed + i).run())
        if log:
            log(i + 1, n, _net(out[-1]))
    return out


def compare(res: Result, randoms: list, rate: float) -> dict:
    """The strategy's net P&L and Sharpe against the random runs: percentile, one-sided p-value, verdict."""
    n = len(randoms)
    nets = [_net(r) for r in randoms]
    sharpes = [_sharpe(r) for r in randoms]
    actual = _net(res)
    a = np.asarray(nets)
    below, equal = int((a < actual).sum()), int((a == actual).sum())
    out = {"runs": n, "entry_rate": round(rate, 6), "strategy_net": round(actual, 2),
           "random_net_mean": round(float(a.mean()), 2), "random_net_p05": round(float(np.percentile(a, 5)), 2),
           "random_net_p50": round(float(np.percentile(a, 50)), 2), "random_net_p95": round(float(np.percentile(a, 95)), 2),
           "random_trades_mean": round(float(np.mean([len(r.trades) for r in randoms])), 1), "strategy_trades": len(res.trades),
           "percentile": round((below + 0.5 * equal) / n, 4),
           "p_value": round((1 + int((a >= actual).sum())) / (n + 1), 4)}       # the chance a coin does at least as well (one-sided, +1 smoothed)
    s_act, s_rnd = _sharpe(res), [x for x in sharpes if x is not None]
    if s_act is not None and s_rnd:
        out["strategy_sharpe"] = round(s_act, 3)
        out["random_sharpe_p50"] = round(float(np.median(s_rnd)), 3)
        out["random_sharpe_p95"] = round(float(np.percentile(s_rnd, 95)), 3)
    out["verdict"] = ("beats random entries (p < 0.05)" if out["p_value"] < 0.05 else
                      "NOT distinguishable from random entries" + (f" (only {n} runs: p cannot go below {1 / (n + 1):.3f})" if n < 19 else ""))
    return out


def random_baseline(bt: Backtest, res: Result, n: int = 20, seed: int = 0, log=None) -> dict:
    """The strategy's net P&L and Sharpe against `n` runs with random entries.  `bt` must be the Backtest that produced `res` (its entry counters say how
    often the real rule fired)."""
    if n <= 0:
        return {}
    return compare(res, random_results(bt, res, n, seed, log), entry_rate(bt))


# ---------------------------------------------------------------------------------------------- 2. costs and spread
def spread_rupees(t) -> float:
    """Rupees one round trip paid in half-spreads (already inside its fill prices)."""
    e = t.entry_price * t.entry_half_spread / (1 + t.direction * t.entry_half_spread)
    x = t.exit_price * t.exit_half_spread / (1 - t.direction * t.exit_half_spread)
    return float((e + x) * t.qty)


def cost_sensitivity(res: Result, multiples=(0.5, 2.0, 3.0)) -> dict:
    if not res.trades:
        return {}
    net = _net(res)
    spread = sum(spread_rupees(t) for t in res.trades)
    costs = float(sum(t.costs for t in res.trades))
    gross_before = net + costs + spread                               # what the trades made before any cost or spread
    n = len(res.trades)
    out = {"net": round(net, 2), "costs": round(costs, 2), "spread": round(spread, 2), "gross_before_costs_and_spread": round(gross_before, 2),
           "net_at_spread_x": {f"{m:g}": round(net - (m - 1) * spread, 2) for m in multiples},
           "breakeven_extra_cost_per_trade": round(net / n, 2),       # rupees per round trip that would take the P&L to zero
           "breakeven_spread_multiple": round(1 + net / spread, 3) if spread > 0 else None,
           "friction_share_of_gross": round((costs + spread) / gross_before, 4) if gross_before > 0 else None}
    return out


# ---------------------------------------------------------------------------------------------- 3. where the P&L came from
def _streak(xs) -> int:
    best = cur = 0
    for x in xs:
        cur = cur + 1 if x else 0
        best = max(best, cur)
    return best


def _bin(v: float, bins) -> Optional[str]:
    if v != v:
        return None
    for lo, hi, name in bins:
        if lo < v <= hi:
            return name
    return None


def _group(tr: pd.DataFrame, key: str) -> dict:
    out = {}
    for k, g in tr.dropna(subset=[key]).groupby(key, sort=True):
        out[str(k)] = {"trades": int(len(g)), "net": round(float(g["net"].sum()), 2), "win_rate": round(float((g["net"] > 0).mean()), 4),
                       "avg_net": round(float(g["net"].mean()), 2)}
    return out


def vix_by_day(prices) -> dict:
    """{day: India VIX at the first bar of the day} from the lake's index minutes (empty when the lake has none)."""
    try:
        from signals.options.core import VIX_SYMBOL
        days = prices.days()
        if not days:
            return {}
        v = prices._read_bars(prices.lake, days[0], days[-1], "symbol = ?", [VIX_SYMBOL])
    except Exception:                                                   # noqa: BLE001 -- the breakdown is optional
        return {}
    if v is None or not len(v):
        return {}
    v["ts"] = pd.to_datetime(v["ts"])
    first = v.sort_values("ts").groupby(v["ts"].dt.date)["open"].first()
    return {d: float(x) for d, x in first.items()}


def breakdown(res: Result, prices=None) -> dict:
    from backtester.report import daily_frame, trades_frame
    tr, dl = trades_frame(res), daily_frame(res)
    if not len(tr):
        return {}
    tr["day"] = pd.to_datetime(tr["day"])
    tr["year"] = tr["day"].dt.year
    tr["month"] = tr["day"].dt.strftime("%Y-%m")
    tr["entry_hour_ist"] = (pd.to_datetime(tr["entry_at"]) + IST).dt.hour
    tr["dte"] = [((pd.Timestamp(t.expiry).date() - t.day).days if t.expiry is not None else math.nan) for t in res.trades]
    tr["dte_bin"] = [(_bin(x, DTE_BINS) if x == x else None) for x in tr["dte"]]
    held = (pd.to_datetime(tr["exit_at"]) - pd.to_datetime(tr["entry_at"])).dt.total_seconds() / 60
    out = {"losing_streak_trades": _streak(tr["net"] <= 0), "losing_streak_days": _streak(dl["net"] < 0),
           "time_in_market": round(float(held.sum() / (SESSION_MINUTES * max(1, len(dl)))), 4),
           "avg_minutes_held": round(float(held.mean()), 1),
           "by_year": _group(tr, "year"), "by_month": _group(tr, "month"), "by_entry_hour_ist": _group(tr, "entry_hour_ist"),
           "by_days_to_expiry": _group(tr, "dte_bin")}
    if prices is not None:
        vix = vix_by_day(prices)
        if vix:
            tr["vix_bin"] = [_bin(vix.get(d.date(), math.nan), VIX_BINS) for d in tr["day"]]
            out["by_vix"] = _group(tr, "vix_bin")
    return out
