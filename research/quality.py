"""
Is a signal column fit to be a model's input (SCRUM-356)?  `python -m research quality [--underlying NIFTY] [--signals a,b]`: every numeric column on
the index's minutes, with what is wrong with it and how much.  Training and validation data only; no forward return is read, so it cannot be tuned on.

  infinite     it has infinite values (a ratio over zero); they are read as missing
  gaps         no value on more than half of the session minutes between its first and last day
  constant     one value only
  spikes       its largest distance from the median is over SPIKE times its usual range (1st to 99th percentile)
  drifts       the median of its last third of sessions is more than one usual range (10th to 90th percentile) from that of its first third
  index_level  its daily median follows the index level (rank correlation above 0.95): a price, not a signal
  clock        more than 80 % of its variation is the time of day
  duplicate    its standing (research/clock.py) moves with another column's (|rank correlation| above 0.95): the pair counts once

`spikes`, `drifts` and `clock` are handled by the models' normalisation; the others need a decision: leave the column out, or repair the signal.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from research import screen as scr

SPIKE, DRIFT, LEVEL, CLOCK, SAME, GAP = 5.0, 1.0, 0.95, 0.8, 0.95, 0.5
FLAGS = ("infinite", "gaps", "constant", "spikes", "drifts", "index_level", "clock", "duplicate")
TOP = 40


def column_quality(g: np.ndarray, raw_infinite: int, level: np.ndarray) -> dict:
    """`g`: sessions x minutes of one column (NaN where missing); `level`: the index's median per session."""
    ok = np.isfinite(g)
    out: dict = {"infinite_values": int(raw_infinite), "values": int(ok.sum())}
    flags = ["infinite"] if raw_infinite else []
    if not ok.any():
        return {**out, "flags": [*flags, "gaps"]}
    seen = np.flatnonzero(ok.any(axis=1))
    out["missing_share"] = round(1 - float(ok[seen[0]:seen[-1] + 1].mean()), 4)
    x = g[ok]
    q01, q10, mid, q90, q99 = np.quantile(x, [0.01, 0.1, 0.5, 0.9, 0.99])
    out.update(median=float(mid), usual_range=float(q90 - q10), largest=float(x[np.argmax(np.abs(x - mid))]))
    if out["missing_share"] > GAP:
        flags.append("gaps")
    if x.min() == x.max():
        return {**out, "flags": [*flags, "constant"]}
    wide = q99 - q01
    out["spike_ratio"] = round(float(np.abs(x - mid).max() / wide), 2) if wide > 0 else None
    if out["spike_ratio"] is not None and out["spike_ratio"] > SPIKE:
        flags.append("spikes")
    med = np.array([np.median(r[k]) if k.any() else np.nan for r, k in zip(g, ok)])
    have = np.flatnonzero(np.isfinite(med))
    if len(have) >= 15:
        third = len(have) // 3
        first = g[have[:third]]
        f10, f90 = np.nanquantile(first, [0.1, 0.9])
        shift = abs(np.median(med[have[-third:]]) - np.median(med[have[:third]]))
        out["drift"] = round(float(shift / (f90 - f10)), 2) if f90 > f10 else None
        if out["drift"] is not None and out["drift"] > DRIFT:
            flags.append("drifts")
        r = pd.Series(med[have]).rank().corr(pd.Series(level[have]).rank())
        if np.isfinite(r) and abs(r) > LEVEL:
            flags.append("index_level")
    rk = np.full(g.shape, np.nan)
    rk[ok] = pd.Series(x).rank().to_numpy()
    n = ok.sum(axis=0)
    slot = np.where(n > 0, np.where(ok, rk, 0.0).sum(axis=0) / np.maximum(n, 1), 0.0)
    share = float((n * (slot - rk[ok].mean()) ** 2).sum() / ((rk[ok] - rk[ok].mean()) ** 2).sum())
    out["clock_share"] = round(share, 3)
    if share > CLOCK:
        flags.append("clock")
    return {**out, "flags": flags}


def run(lake, store, underlying: str, d0: date, d1: date, folder: Path, signals: list | None = None) -> dict:
    px, _ = scr._index_minutes(lake, underlying, d0, d1)
    if not len(px):
        raise ValueError(f"no index minutes for {underlying} in {d0}..{d1}")
    clock = scr.session_clock(px)
    level = np.nanmedian(clock.grid(px["close"]), axis=1)
    rows, standing = [], {}
    for sid in signals or scr.store_signals(store):
        for c, v in scr.signal_values(store, sid, underlying, d0, d1, px["ts"] + pd.Timedelta(minutes=1)).items():
            r = column_quality(clock.grid(v), int(np.isinf(v).sum()), level)
            rows.append({"key": f"{sid}.{c}", **r})
            if r["values"] and "constant" not in r["flags"]:
                standing[f"{sid}.{c}"] = clock.rank(v)[clock.di, clock.mi][::15]
    t = pd.DataFrame(rows)
    same = scr.clusters(pd.DataFrame(standing).corr(method="spearman", min_periods=100), SAME) if len(standing) > 1 else []
    twin = {k for g in same for k in g}
    if len(t):
        t["flags"] = [[*f, "duplicate"] if k in twin else f for k, f in zip(t["key"], t["flags"])]
    folder.mkdir(parents=True, exist_ok=True)
    if len(t):
        t.assign(flags=t["flags"].map(",".join)).to_parquet(folder / "quality.parquet", index=False)
    by = {f: [r["key"] for r in rows_with(t, f)] for f in FLAGS}
    out = {"underlying": underlying, "from": str(d0), "to": str(d1), "sessions": len(clock.days), "columns": len(t),
           "clean": int((t["flags"].map(len) == 0).sum()) if len(t) else 0, "counts": {f: len(k) for f, k in by.items()},
           "flagged": {f: k[:TOP] for f, k in by.items() if k and f != "duplicate"}, "duplicates": same[:TOP],
           "worst_spikes": _worst(t, "spike_ratio"), "worst_drift": _worst(t, "drift"), "folder": str(folder),
           "note": "spikes, drifts and clock are handled by the models' normalisation; the other flags need a decision (python -m research quality; "
                   "research/quality.py says what each means)"}
    (folder / "summary.json").write_text(json.dumps(out, indent=1, default=str))
    return out


def rows_with(t: pd.DataFrame, flag: str) -> list:
    return [r for r in t.to_dict("records") if flag in r["flags"]] if len(t) else []


def _worst(t: pd.DataFrame, col: str) -> dict:
    if not len(t) or col not in t.columns:
        return {}
    s = t.dropna(subset=[col]).sort_values(col, ascending=False).head(10)
    return dict(zip(s["key"], s[col].astype(float)))
