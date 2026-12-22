"""
The pair screen (SCRUM-346): does one signal predict better when another is extreme, and does "A and B together" beat either alone?

  python -m research combo-screen --a SIG.COL --b SIG.COL [--horizons 60,120,180] [--target return|abs_move|move_vs_implied] [--at HH:MM]
  python -m research combo-screen --all-pairs SIG.COL,SIG.COL,...      (2 to 20 columns: every pair, ranked by lift, q-values over all of them)
  python -m research combo-screen --preset liquidity_burst              (the owner's example; tick era only, low confidence while it is short)

A column is SIG.COL, optionally with transforms after colons: :chgN (the change over the last N minutes of the same session) and :neg (minus
it).  @rv15 is the index's own realised volatility over the last 15 minutes (bps per minute, from the bars closed by the decision); @ret60 its
log return over the last 60 minutes (bps).

Samples: with --at, one per session at that IST time; otherwise one every h minutes from the session's first decision for horizon h, so no
two samples of a horizon overlap.  Decisions are at a bar's close; a value is the newest one known then (research/screen.signal_values).

For a pair (A, B) and a horizon, each column is first put as its standing against the same clock time of the 60 sessions before (SCRUM-356),
then cut into terciles (pooled over the range; no column is flipped: a column that only
gates another has no IC of its own to orient it by).  Reported:
  ic_b_by_a_tercile    Spearman IC of B within A's bottom, middle and top tercile (and ic_a_by_b_tercile the other way round)
  spread_both          mean target when both are in their top tercile minus when both are in their bottom tercile
  spread_a, spread_b   the same for each alone (top tercile minus bottom tercile)
  lift                 |spread_both| - max(|spread_a|, |spread_b|): what the pair adds over the better of the two (for a pair that works
                       with opposite signs, screen B:neg)
  lift_se, t, p        the error of the lift from a bootstrap over sessions (BOOTSTRAP resamples), and its two-sided p
  ic_gap               IC of B in A's top tercile minus in its bottom tercile, or the same of A given B, whichever is larger in size: the
                       direct test of "B predicts only when A is extreme" (the lift is weaker there, since B alone already carries part of
                       it).  ic_gap_t, ic_gap_p from Fisher's z of the two ICs, the p doubled for picking the larger direction
--all-pairs adds q (on the lift) and q_ic_gap: Benjamini-Hochberg over every pair and horizon tested, each test on its own.  The table is written under <research dir>/combos/; the answer
carries the top TOP rows only (well under 200 KB).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from research import screen as scr

MAX_COLUMNS = 20
BOOTSTRAP = 200
TOP = 50
MIN_GROUP = 20                     # samples in a tercile (or a both-top / both-bottom cell) before its number is reported
LOW_CONFIDENCE_SESSIONS = 60       # a preset on fewer sessions than this is marked low_confidence
DEFAULT_HORIZONS = (60, 120, 180)

PRESETS = {
    "liquidity_burst": {
        "doc": ("The owner's example (15 Dec 2026): the spread tightening while short-term volatility rises marks a burst of liquidity, and the "
                "order-book imbalance then gives the direction.  Event: both of the first two in their top tercile; scored: the imbalance."),
        "a": "spread_gate.z:chg5:neg",          # the options' relative spread against its slot baseline, falling over 5 minutes
        "b": "@rv15:chg15",                     # the index's 15-minute realised volatility, rising over 15 minutes
        "c": "mlofi_future.mlofi",              # multi-level order-flow imbalance of the front future: the direction
        "track": 2,
    },
}


class BadColumn(ValueError):
    pass


# ---------------------------------------------------------------------------------------------- columns
def parse(spec: str) -> tuple:
    """'SIG.COL:chg5:neg' -> ('SIG', 'COL', [('chg', 5), ('neg', None)]); '@rv15' -> ('@', 'rv15', [])."""
    head, *tf = [x.strip() for x in spec.split(":")]
    if head.startswith("@"):
        sid, col = "@", head[1:]
    elif "." in head:
        sid, col = head.split(".", 1)
    else:
        raise BadColumn(f"{spec!r}: write SIG.COL (for example noise_band.signal), or @rv15")
    out = []
    for t in tf:
        if t == "neg":
            out.append(("neg", None))
        elif t.startswith("chg") and t[3:].isdigit():
            out.append(("chg", int(t[3:])))
        else:
            raise BadColumn(f"{spec!r}: transform {t!r} is not :chgN or :neg")
    return sid, col, out


def _by_day_shift(x: np.ndarray, day: np.ndarray, n: int) -> np.ndarray:
    s = pd.Series(x).groupby(day).shift(n)
    return s.to_numpy(dtype=float)


def _realised(px: pd.DataFrame, window: int) -> np.ndarray:
    """The index's realised volatility over the last `window` minutes of the same session, bps per minute, known at each bar's close."""
    r = np.log(px["close"]).groupby(px["day"]).diff() * 1e4
    return r.groupby(px["day"]).transform(lambda s: s.rolling(window, min_periods=window).std()).to_numpy(dtype=float)


def _trend(px: pd.DataFrame, window: int) -> np.ndarray:
    """The index's log return over the last `window` minutes of the same session, bps, known at each bar's close (SCRUM-349)."""
    lp = np.log(px["close"].astype(float))
    return ((lp - lp.groupby(px["day"]).shift(window)) * 1e4).to_numpy(dtype=float)


def column(px: pd.DataFrame, store, underlying: str, d0: date, d1: date, spec: str, cache: dict) -> np.ndarray:
    """The values of one column spec at every decision (each index bar's close)."""
    sid, col, tf = parse(spec)
    day = px["day"].to_numpy()
    if sid == "@":
        if col.startswith("rv") and col[2:].isdigit():
            x = _realised(px, int(col[2:]))
        elif col.startswith("ret") and col[3:].isdigit():
            x = _trend(px, int(col[3:]))
        else:
            raise BadColumn(f"{spec!r}: the built-in columns are @rvN (the index's N-minute realised volatility) and @retN (its N-minute return)")
    else:
        if sid not in cache:
            cache[sid] = scr.signal_values(store, sid, underlying, d0, d1, px["ts"] + pd.Timedelta(minutes=1))
        vals = cache[sid]
        if not vals:
            raise BadColumn(f"{spec!r}: no rows of {sid} for {underlying} in {d0}..{d1}")
        if col not in vals:
            raise BadColumn(f"{spec!r}: {sid} has no column {col!r}; its columns are {', '.join(vals)}")
        x = vals[col].astype(float)
    for kind, n in tf:
        x = -x if kind == "neg" else x - _by_day_shift(x, day, n)
    return np.where(np.isfinite(x), x, np.nan)            # a ratio over zero (put/call with no call OI yet) is no value, not an infinite one


# ---------------------------------------------------------------------------------------------- samples
def sample_rows(px: pd.DataFrame, h, at: Optional[str] = None) -> np.ndarray:
    """Row numbers of the decisions sampled for horizon `h`: one per session at `at` (HH:MM IST, the first bar whose close is at or after it),
    else every h minutes from each session's first bar (horizon "close": one per session, at its first bar)."""
    pos = px.groupby("day").cumcount().to_numpy()
    if at:
        hh, mm = (int(v) for v in at.split(":"))
        close_min = px["tod_min"].to_numpy() + 1                                 # the bar's close, IST minute of the day
        ok = close_min >= hh * 60 + mm
        first = pd.Series(np.where(ok, np.arange(len(px)), -1)).groupby(px["day"].to_numpy()).transform(
            lambda s: s[s >= 0].iloc[0] if (s >= 0).any() else -1)
        return np.unique(first[first >= 0].to_numpy())
    step = 10 ** 9 if h == "close" else int(h)
    return np.flatnonzero(pos % step == 0)


# ---------------------------------------------------------------------------------------------- statistics
def _spearman(x: np.ndarray, y: np.ndarray) -> Optional[float]:
    if len(x) < MIN_GROUP:
        return None
    rx, ry = pd.Series(x).rank().to_numpy(), pd.Series(y).rank().to_numpy()
    if rx.std() == 0 or ry.std() == 0:
        return None
    return round(float(np.corrcoef(rx, ry)[0, 1]), 4)


def _terciles(x: np.ndarray) -> np.ndarray:
    lo, hi = np.nanquantile(x, [1 / 3, 2 / 3])
    return np.where(x <= lo, 0, np.where(x > hi, 2, 1))


def _gap(x: np.ndarray, y: np.ndarray, t: np.ndarray) -> Optional[tuple]:
    """(IC of x in t's top tercile - in its bottom tercile, its z statistic) from Fisher's z, or None with too few samples."""
    hi, lo = t == 2, t == 0
    r1, r0 = _spearman(x[hi], y[hi]), _spearman(x[lo], y[lo])
    if r1 is None or r0 is None:
        return None
    n1, n0 = int(hi.sum()), int(lo.sum())
    z = (np.arctanh(np.clip(r1, -0.999, 0.999)) - np.arctanh(np.clip(r0, -0.999, 0.999))) / np.sqrt(1 / (n1 - 3) + 1 / (n0 - 3))
    return r1 - r0, float(z)


def _ic_gap(a: np.ndarray, b: np.ndarray, y: np.ndarray, ta: np.ndarray, tb: np.ndarray) -> dict:
    found = [g for g in (_gap(b, y, ta), _gap(a, y, tb)) if g is not None]
    if not found:
        return {}
    gap, z = max(found, key=lambda g: abs(g[1]))
    return {"ic_gap": round(float(gap), 4), "ic_gap_t": round(z, 3), "ic_gap_p": round(min(1.0, 2 * float(scr.p_two_sided(abs(z)))), 6)}


def pair_stats(a: np.ndarray, b: np.ndarray, y: np.ndarray, day: np.ndarray, seed: int = 0) -> dict:
    """The pair's numbers on aligned samples (module docstring)."""
    ok = np.isfinite(a) & np.isfinite(b) & np.isfinite(y)
    a, b, y, day = a[ok], b[ok], y[ok], day[ok]
    out: dict = {"samples": int(len(y)), "sessions": int(len(set(day)))}
    if len(y) < 3 * MIN_GROUP:
        return {**out, "note": f"too few samples ({len(y)})"}
    ta, tb = _terciles(a), _terciles(b)
    out["ic_b_by_a_tercile"] = [_spearman(b[ta == k], y[ta == k]) for k in range(3)]
    out["ic_a_by_b_tercile"] = [_spearman(a[tb == k], y[tb == k]) for k in range(3)]
    out.update(_ic_gap(a, b, y, ta, tb))
    masks = [(ta == 2) & (tb == 2), (ta == 0) & (tb == 0), ta == 2, ta == 0, tb == 2, tb == 0]
    out["n_both_top"], out["n_both_bottom"] = int(masks[0].sum()), int(masks[1].sum())
    if min(out["n_both_top"], out["n_both_bottom"]) < MIN_GROUP:
        return {**out, "note": f"too few samples with both in the same tercile ({out['n_both_top']} top, {out['n_both_bottom']} bottom)"}
    days, inv = np.unique(day, return_inverse=True)
    S = np.stack([np.bincount(inv, weights=np.where(m, y, 0.0), minlength=len(days)) for m in masks], axis=1)
    N = np.stack([np.bincount(inv, weights=m.astype(float), minlength=len(days)) for m in masks], axis=1)

    def numbers(w: np.ndarray) -> np.ndarray:
        """[spread_both, spread_a, spread_b, lift] for session weights w (shape (..., days))."""
        with np.errstate(invalid="ignore", divide="ignore"):
            mean = (w @ S) / (w @ N)
        both, sa_, sb_ = mean[..., 0] - mean[..., 1], mean[..., 2] - mean[..., 3], mean[..., 4] - mean[..., 5]
        return np.stack([both, sa_, sb_, np.abs(both) - np.maximum(np.abs(sa_), np.abs(sb_))], axis=-1)

    point = numbers(np.ones(len(days)))
    rng = np.random.default_rng(seed)
    boot = numbers(rng.multinomial(len(days), np.full(len(days), 1 / len(days)), size=BOOTSTRAP).astype(float))
    se = np.nanstd(boot, axis=0, ddof=1)
    out["mean_both_top"] = round(float(S[:, 0].sum() / N[:, 0].sum()), 4)
    out["mean_both_bottom"] = round(float(S[:, 1].sum() / N[:, 1].sum()), 4)
    for i, k in enumerate(("spread_both", "spread_a", "spread_b", "lift")):
        out[k] = round(float(point[i]), 4)
    out["spread_both_se"], out["lift_se"] = round(float(se[0]), 4), round(float(se[3]), 4)
    t = point[3] / se[3] if se[3] > 0 else None
    out["t"] = round(float(t), 3) if t is not None and np.isfinite(t) else None
    out["p"] = round(float(scr.p_two_sided(abs(t))), 6) if out["t"] is not None else None
    return out


# ---------------------------------------------------------------------------------------------- the commands
def _market(lake, store, underlying: str, d0: date, d1: date, target: str):
    if target not in scr.TARGETS:
        raise BadColumn(f"--target {target!r}: one of {', '.join(scr.TARGETS)}")
    px, _ = scr._index_minutes(lake, underlying, d0, d1)
    if not len(px):
        raise BadColumn(f"no index minutes for {underlying} in {d0}..{d1}")
    iv = scr.implied_vol(store, underlying, d0, d1, px["ts"] + pd.Timedelta(minutes=1)) if target == "move_vs_implied" else None
    return px, iv


def _standing(clock, v: np.ndarray) -> np.ndarray:
    """A column as its standing among the same clock time of the 60 sessions before (SCRUM-356): terciles of the plain values of a column that
    drifts, or that follows the clock, compared months or times of day, not states of the signal."""
    return clock.rank(v)[clock.di, clock.mi]


def _horizon_label(h) -> str:
    return "close" if h == "close" else f"{int(h)}m"


def _pair(px, iv, cols: dict, a: str, b: str, horizons, target: str, at: Optional[str]) -> dict:
    day = px["day"].to_numpy()
    out = {}
    for h in horizons:
        rows = sample_rows(px, h, at)
        y = scr.target(px, h, target, iv)[rows]
        out[_horizon_label(h)] = pair_stats(cols[a][rows], cols[b][rows], y, day[rows])
    return out


def combo_screen(lake, store, underlying: str, a: str, b: str, d0: date, d1: date, horizons=DEFAULT_HORIZONS, target: str = "return",
                 at: Optional[str] = None) -> dict:
    px, iv = _market(lake, store, underlying, d0, d1, target)
    cache: dict = {}
    clock = scr.session_clock(px)
    cols = {s: _standing(clock, column(px, store, underlying, d0, d1, s, cache)) for s in (a, b)}
    return {"a": a, "b": b, "underlying": underlying, "from": str(d0), "to": str(d1), "target": target, "at": at,
            "sampling": "per_session" if at else "every_horizon", "horizons": _pair(px, iv, cols, a, b, horizons, target, at)}


def _clean(df: pd.DataFrame) -> list:
    return [{k: (None if isinstance(v, float) and not np.isfinite(v) else v) for k, v in r.items()} for r in df.to_dict("records")]


def all_pairs(lake, store, underlying: str, specs: list, d0: date, d1: date, folder: Path, horizons=DEFAULT_HORIZONS, target: str = "return",
              at: Optional[str] = None) -> dict:
    specs = list(dict.fromkeys(s.strip() for s in specs if s.strip()))
    if not 2 <= len(specs) <= MAX_COLUMNS:
        raise BadColumn(f"--all-pairs takes 2 to {MAX_COLUMNS} columns, not {len(specs)}")
    px, iv = _market(lake, store, underlying, d0, d1, target)
    cache: dict = {}
    clock = scr.session_clock(px)
    cols = {s: _standing(clock, column(px, store, underlying, d0, d1, s, cache)) for s in specs}
    rows = []
    for a, b in combinations(specs, 2):
        for hz, r in _pair(px, iv, cols, a, b, horizons, target, at).items():
            rows.append({"a": a, "b": b, "horizon": hz, **{k: v for k, v in r.items() if not isinstance(v, list)},
                         "ic_b_by_a_tercile": json.dumps(r.get("ic_b_by_a_tercile")), "ic_a_by_b_tercile": json.dumps(r.get("ic_a_by_b_tercile"))})
    t = pd.DataFrame(rows)
    t["q"] = scr.bh_qvalues(t["p"].astype(float).to_numpy()) if "p" in t.columns else np.nan
    t["q_ic_gap"] = scr.bh_qvalues(t["ic_gap_p"].astype(float).to_numpy()) if "ic_gap_p" in t.columns else np.nan
    t = t.sort_values("lift", ascending=False, na_position="last").reset_index(drop=True) if "lift" in t.columns else t
    folder.mkdir(parents=True, exist_ok=True)
    t.to_parquet(folder / "pairs.parquet", index=False)
    top = _clean(t.head(TOP))
    summary = {"underlying": underlying, "from": str(d0), "to": str(d1), "target": target, "at": at, "columns": specs,
               "pairs": len(specs) * (len(specs) - 1) // 2, "tests": int(t["p"].notna().sum()) if "p" in t.columns else 0,
               "significant_q05": int((t["q"] < 0.05).sum()) if "q" in t.columns else 0,
               "significant_ic_gap_q05": int((t["q_ic_gap"] < 0.05).sum()) if "q_ic_gap" in t.columns else 0, "top": top,
               "top_by_ic_gap": _clean(t.assign(_k=t.get("ic_gap_t", pd.Series(np.nan, index=t.index)).abs())
                                       .sort_values("_k", ascending=False).drop(columns="_k").head(20)) if "ic_gap_t" in t.columns else [],
               "folder": str(folder),
               "note": ("ranked by lift (|spread_both| - the better single |spread|); q: Benjamini-Hochberg over every pair and horizon tested; "
                        "top_by_ic_gap: the pairs where one column's IC changes most across the other's terciles, with q_ic_gap")}
    (folder / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    (folder / "written.txt").write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return summary


def preset(lake, store, underlying: str, name: str, d0: date, d1: date, horizons=DEFAULT_HORIZONS, target: str = "return") -> dict:
    """A named three-column rule: the event is A and B both in their top tercile; C is scored inside the event against outside it.
    lift = mean(sign(C) x target) inside - outside, with a bootstrap error over sessions."""
    if name not in PRESETS:
        raise BadColumn(f"--preset {name!r}: one of {', '.join(PRESETS)}")
    p = PRESETS[name]
    notes = []
    if p.get("track") == 2:
        from backtester.testset import TRACK2_FROM
        if d0 < TRACK2_FROM:
            notes.append(f"{name} reads the tick era only: from {TRACK2_FROM}, not {d0}")
            d0 = TRACK2_FROM
    px, iv = _market(lake, store, underlying, d0, d1, target)
    cache: dict = {}
    a, b, c = (column(px, store, underlying, d0, d1, p[k], cache) for k in ("a", "b", "c"))
    clock = scr.session_clock(px)
    a, b = _standing(clock, a), _standing(clock, b)                         # c keeps its sign: the direction of the trade
    day = px["day"].to_numpy()
    out = {"preset": name, "doc": p["doc"], "a": p["a"], "b": p["b"], "c": p["c"], "underlying": underlying, "from": str(d0), "to": str(d1),
           "target": target, "horizons": {}}
    sessions = 0
    for h in horizons:
        rows = sample_rows(px, h)
        y = scr.target(px, h, target, iv)[rows]
        ar, br, cr, dr = a[rows], b[rows], c[rows], day[rows]
        ok = np.isfinite(ar) & np.isfinite(br) & np.isfinite(cr) & np.isfinite(y)
        ar, br, cr, y, dr = ar[ok], br[ok], cr[ok], y[ok], dr[ok]
        sessions = max(sessions, len(set(dr)))
        r: dict = {"samples": int(len(y)), "sessions": int(len(set(dr)))}
        if len(y) < 3 * MIN_GROUP:
            out["horizons"][_horizon_label(h)] = {**r, "note": f"too few samples ({len(y)})"}
            continue
        event = (_terciles(ar) == 2) & (_terciles(br) == 2)
        signed = np.sign(cr) * y if target == "return" else y
        r.update({"events": int(event.sum()), "ic_c_in_event": _spearman(cr[event], y[event]), "ic_c_outside": _spearman(cr[~event], y[~event])})
        if event.sum() < MIN_GROUP or (~event).sum() < MIN_GROUP:
            out["horizons"][_horizon_label(h)] = {**r, "note": f"too few events ({int(event.sum())})"}
            continue
        days, inv = np.unique(dr, return_inverse=True)
        S = np.stack([np.bincount(inv, weights=np.where(m, signed, 0.0), minlength=len(days)) for m in (event, ~event)], axis=1)
        N = np.stack([np.bincount(inv, weights=m.astype(float), minlength=len(days)) for m in (event, ~event)], axis=1)
        w = np.random.default_rng(0).multinomial(len(days), np.full(len(days), 1 / len(days)), size=BOOTSTRAP).astype(float)
        with np.errstate(invalid="ignore", divide="ignore"):
            boot = (w @ S) / (w @ N)
        inside, outside = S[:, 0].sum() / N[:, 0].sum(), S[:, 1].sum() / N[:, 1].sum()
        se = float(np.nanstd(boot[:, 0] - boot[:, 1], ddof=1))
        t = (inside - outside) / se if se > 0 else None
        r.update({"mean_in_event": round(float(inside), 4), "mean_outside": round(float(outside), 4), "lift": round(float(inside - outside), 4),
                  "lift_se": round(se, 4), "t": round(float(t), 3) if t is not None else None,
                  "p": round(float(scr.p_two_sided(abs(t))), 6) if t is not None else None})
        out["horizons"][_horizon_label(h)] = r
    out["sessions"] = sessions
    out["low_confidence"] = sessions < LOW_CONFIDENCE_SESSIONS
    if out["low_confidence"]:
        notes.append(f"low confidence: {sessions} sessions of tick-era data (fewer than {LOW_CONFIDENCE_SESSIONS})")
    out["notes"] = notes
    return out
