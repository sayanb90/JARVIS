"""
Was the data there? (SCRUM-221)  Before a backtest's P&L is read, each signal it uses is checked day by day: a day where a signal had no value is a gap in
the data, not a day the rule chose not to trade, and a strategy that "never traded in 2023" because a signal was missing must not look careful.

  check(bt)   per (day, signal column): the share of the day's decision minutes with a usable value (known, and not older than the staleness limit:
              backtester/data.py).  0 means no data that day; under 0.5, sparse.  Returns (per-day frame, summary per signal).
"""

from __future__ import annotations

import pandas as pd

SPARSE = 0.5


def check(bt) -> tuple:
    panel = bt.panel
    if not len(panel) or not len(panel.columns):
        return pd.DataFrame(columns=["day", "signal", "coverage"]), {}
    days = pd.Series(pd.to_datetime(panel.index).date, index=panel.index)
    rows = []
    for col in panel.columns:
        cov = panel[col].notna().groupby(days).mean()
        rows += [{"day": d, "signal": col, "coverage": round(float(c), 4)} for d, c in cov.items()]
    per_day = pd.DataFrame(rows)
    summary = {}
    for col, g in per_day.groupby("signal"):
        missing = sorted(g.loc[g["coverage"] == 0, "day"])
        sparse = g[(g["coverage"] > 0) & (g["coverage"] < SPARSE)]
        summary[col] = {"days": int(len(g)), "days_without_data": len(missing), "missing_days": [str(d) for d in missing[:20]],
                        "sparse_days": int(len(sparse)), "median_coverage": round(float(g["coverage"].median()), 4)}
    return per_day, summary


def notes(summary: dict) -> list:
    out = []
    for col, s in summary.items():
        if s["days_without_data"] or s["sparse_days"]:
            out.append(f"DATA GAP {col}: {s['days_without_data']} of {s['days']} days without a value, {s['sparse_days']} sparse "
                       f"(under {SPARSE:.0%} of minutes); first missing: {', '.join(s['missing_days'][:5]) or '-'}")
    return out
