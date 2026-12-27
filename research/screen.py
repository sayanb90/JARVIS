"""
The data audit and the signal screen (SCRUM-235): the deterministic, token-free survey the research agent reasons over.  Both read the lake and the
signal store over training and validation data only (never the test set) and write under <research dir>/survey/.

  audit(lake, store, underlying, d0, d1)    per signal and day: rows, coverage of the session's minutes, empty and unchanged shares, the delay
                                            between a value's time and when it was known (known_at), the track; per signal: gap days; and every
                                            dataset in the lake with its first day, last day and day count.
  screen(lake, store, underlying, d0, d1)   per signal column and horizon (5 to 180 minutes and to the close; and, SCRUM-337, the size of the move
                                            over 60, 120 and 180 minutes against what the ATM implied volatility priced): the score (IC) of the
                                            value against the index's forward return, one per SESSION (sessions, not minutes, are the sample: the
                                            minutes of one day move together), each minute compared with the same clock minute of earlier sessions
                                            (research/clock.py, SCRUM-354: ranking within a session rewarded plain price levels), its mean and standard error (the larger of Newey-West and plain, p from Student's t), the top-minus-bottom
                                            quintile spread after a round-trip cost, month-to-month sign stability, turnover; the IC by regime
                                            (expiry day, VIX tercile, time of day); Benjamini-Hochberg q-values over every test of the run;
                                            redundancy clusters (|correlation| > 0.8); and a capture-sensitivity table (the value sampled every 1,
                                            5, 15 minutes, and smoothed over 1, 5, 15 minutes), which says whether a signal is captured too coarsely
                                            or too noisily.

The full tables go to Parquet; summary() keeps what the agent needs under 200 KB.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from backtester import testset
from research.clock import MIN_HISTORY, MIN_SAMPLES, Clock
from signals.framework import merge_asof

HORIZONS = (5, 15, 30, 60, 120, 180, "close")   # 120 and 180: the owner's holding time (SCRUM-354)
METHOD = "same-clock-1"          # how a session is scored; a cached screen made another way is recomputed
COST_BPS = 2.5                  # a round trip on the front future: 1 bp half-spread each side (the spec's default) and about 0.5 bp of charges
MIN_SESSION_SAMPLES = MIN_SAMPLES   # minutes with a value and a forward return before a session's IC counts
MIN_SESSIONS = 5
QUANTILES = 5
REDUNDANT = 0.8
CADENCES = (1, 5, 15)           # minutes between refreshes of the value (forward-filled in between)
SMOOTHING = (1, 5, 15)          # minutes of trailing mean
TOD = (("open", 9 * 60 + 15, 10 * 60 + 30), ("mid", 10 * 60 + 30, 13 * 60 + 30), ("late", 13 * 60 + 30, 15 * 60 + 30))   # IST
SESSION_MINUTES = 375
META = {"ts", "known_at", "date", "symbol", "underlying", "expiry", "strike", "right", "bucket", "source"}
UNCHANGED_RUN = 15              # a value unchanged for this many rows in a row counts as stale
SUMMARY_TOP = 40
FLAG_T = 3.0                    # capture flags only for a column whose IC as captured is this many errors from zero


# ---------------------------------------------------------------------------------------------- statistics
def newey_west_se(x, lags: int | None = None) -> float:
    """Standard error of the mean of a series with autocorrelation (Bartlett weights).  lags default: floor(4 (n/100)^(2/9))."""
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 2:
        return float("nan")
    lags = int(math.floor(4 * (n / 100) ** (2 / 9))) if lags is None else lags
    e = x - x.mean()
    s = float(e @ e) / n
    for k in range(1, min(lags, n - 1) + 1):
        s += 2 * (1 - k / (lags + 1)) * float(e[k:] @ e[:-k]) / n
    return math.sqrt(max(s, 0.0) / n)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the regularised incomplete beta function (Lentz's method)."""
    tiny, qab, qap, qam = 1e-300, a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    d = 1 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        for aa in (m * (b - m) * x / ((qam + m2) * (a + m2)), -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):
            d = 1 + aa * d
            d = 1 / (d if abs(d) > tiny else tiny)
            c = 1 + aa / c
            c = c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1) < 1e-14:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    if x <= 0 or x >= 1:
        return 0.0 if x <= 0 else 1.0
    lb = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    if x < (a + 1) / (a + b + 2):
        return math.exp(lb) * _betacf(a, b, x) / a
    return 1 - math.exp(lb) * _betacf(b, a, 1 - x) / b


def p_two_sided(t: float, df: float | None = None) -> float:
    """Two-sided p of a t statistic: Student's t with `df` degrees of freedom (normal when df is None)."""
    if not math.isfinite(t):
        return float("nan")
    if df is None:
        return float(math.erfc(abs(t) / math.sqrt(2)))
    return float(_betainc(df / 2, 0.5, df / (df + t * t)))


def bh_qvalues(p) -> np.ndarray:
    """Benjamini-Hochberg q-values (NaN stays NaN and is not counted as a test)."""
    p = np.asarray(p, dtype=float)
    q = np.full(len(p), np.nan)
    ok = np.where(np.isfinite(p))[0]
    m = len(ok)
    if not m:
        return q
    order = ok[np.argsort(p[ok])]
    ranked = p[order] * m / np.arange(1, m + 1)
    q[order] = np.minimum(1.0, np.minimum.accumulate(ranked[::-1])[::-1])
    return q


def clusters(corr: pd.DataFrame, threshold: float = REDUNDANT) -> list:
    """Groups of columns joined by |correlation| above the threshold (union-find); only groups of two or more."""
    names = list(corr.columns)
    parent = {n: n for n in names}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    a = corr.to_numpy()
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            if np.isfinite(a[i, j]) and abs(a[i, j]) > threshold:
                parent[find(names[i])] = find(names[j])
    groups: dict = {}
    for n in names:
        groups.setdefault(find(n), []).append(n)
    return sorted((sorted(g) for g in groups.values() if len(g) > 1), key=lambda g: (-len(g), g))


# ---------------------------------------------------------------------------------------------- reading
def store_signals(store) -> list:
    base = Path(store) / "signals"
    return sorted(p.name for p in base.iterdir() if p.is_dir() and any(v.is_dir() and v.name[1:].isdigit() for v in p.glob("v*"))) \
        if base.is_dir() else []


def _files(store, sid: str, underlying: str, d0: date, d1: date) -> dict:
    """{day: file}, each day from its finest layer (as backtester.data.read_signal)."""
    from backtester.data import LAYERS, _layer_files, _version_dir
    vdir = _version_dir(Path(store), sid)
    out: dict = {}
    if vdir is None:
        return out
    for layer in LAYERS:
        for d, f in _layer_files(vdir, layer, underlying, d0, d1).items():
            out.setdefault(d, f)
    return out


def _frame(f: Path) -> pd.DataFrame:
    """One day of one signal, one row per known_at: per-contract signals keep the front future's row, else the median over contracts."""
    from backtester.data import read_day
    df = read_day(f)
    if "known_at" not in df.columns:
        df["known_at"] = (pd.to_datetime(df["ts"]) + pd.Timedelta(minutes=1)) if "ts" in df.columns else \
            pd.to_datetime(df["date"]) + pd.Timedelta(days=1, hours=3, minutes=45)
    num = [c for c in df.columns if c not in META and pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_bool_dtype(df[c])]
    if "symbol" in df.columns and df["symbol"].notna().any():
        fut = df[df["symbol"].astype(str).str.contains("_FUT_", regex=False)]
        if len(fut):
            order = "expiry" if "expiry" in fut.columns else "symbol"
            df = fut.sort_values(["known_at", order]).drop_duplicates("known_at", keep="first")
        else:
            keep = [c for c in ("ts",) if c in df.columns]
            g = df.groupby("known_at")                                # all columns at once: column by column, pandas warns on a wide signal
            df = pd.concat([g[num].median(), g[keep].first()], axis=1).reset_index()
    cols = ["known_at"] + (["ts"] if "ts" in df.columns else []) + num
    out = df[cols].copy()
    out["known_at"] = pd.to_datetime(out["known_at"]).astype("datetime64[ns]")
    if "ts" in out.columns:
        out["ts"] = pd.to_datetime(out["ts"]).astype("datetime64[ns]")
    return out


def read_all(store, sid: str, underlying: str, d0: date, d1: date) -> pd.DataFrame:
    """Every numeric column of one signal, one row per known_at, over [d0, d1] (each file read once)."""
    parts = [_frame(f) for _, f in sorted(_files(store, sid, underlying, d0, d1).items())]
    parts = [p for p in parts if len(p)]
    if not parts:
        return pd.DataFrame(columns=["known_at"])
    from backtester.data import carry_leg, leg_columns
    out = pd.concat(parts, ignore_index=True)
    out = out.sort_values("known_at").drop_duplicates("known_at", keep="last").reset_index(drop=True)
    legs = leg_columns(out.columns)
    return out.assign(**{c: carry_leg(out["known_at"], out[c]) for c in legs}) if legs else out


def signal_values(store, sid: str, underlying: str, d0: date, d1: date, grid: pd.Series) -> dict:
    """{column: values on the grid} of one signal: at each decision time the newest value known then (stale after 15 minutes for an intraday
    signal, 5 days for a daily one), as backtester.data.signal_panel."""
    from signals.framework import merge_asof
    raw = read_all(store, sid, underlying, d0 - timedelta(days=10), d1)
    cols = [c for c in raw.columns if c not in ("known_at", "ts")]
    if not cols:
        return {}
    gaps = raw["known_at"].diff().dropna()
    stale = pd.Timedelta(minutes=15) if len(gaps) and gaps.median() < pd.Timedelta(hours=1) else pd.Timedelta(days=5)
    # the grid's key must not share a name with any signal column (implied_move outputs `t`, its time to expiry): merge_asof would
    # suffix both and the signal's column would be lost
    key = "__grid_t"
    panel = merge_asof(pd.DataFrame({key: pd.to_datetime(grid).astype("datetime64[ns]")}), raw.drop(columns=[c for c in ("ts",) if c in raw.columns]),
                       left_on=key, right_on="known_at", direction="backward", tolerance=stale)
    return {c: panel[c].to_numpy(dtype=float) for c in cols}


def _index_minutes(lake, underlying: str, d0: date, d1: date) -> tuple:
    """(the index's minute bars with day and IST minute of day, the VIX's daily close)."""
    import duckdb
    from signals.lakeio import read_bars
    from signals.options.core import INDEX_SYMBOL, VIX_SYMBOL
    con = duckdb.connect()
    px = read_bars(Path(lake), d0, d1, "symbol = ?", [INDEX_SYMBOL[underlying]], con)[["ts", "close"]]
    vix = read_bars(Path(lake), d0, d1, "symbol = ?", [VIX_SYMBOL], con)[["ts", "close"]]
    con.close()
    px["ts"] = pd.to_datetime(px["ts"]).astype("datetime64[ns]")
    px = px.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    px["day"] = px["ts"].dt.date
    ist = px["ts"] + pd.Timedelta(minutes=330)
    px["tod_min"] = ist.dt.hour * 60 + ist.dt.minute
    vix["ts"] = pd.to_datetime(vix["ts"])
    vix_close = vix.sort_values("ts").groupby(vix["ts"].dt.date)["close"].last() if len(vix) else pd.Series(dtype=float)
    return px, vix_close


def _expiry_days(lake, underlying: str) -> set:
    try:
        from signals.lakeio import read_contracts
        c = read_contracts(Path(lake), underlying)
    except Exception:                                                        # no instrument table: no expiry regime
        return set()
    if c is None or not len(c) or "expiry" not in c.columns:
        return set()
    return set(pd.to_datetime(c["expiry"], errors="coerce").dropna().dt.date)


# ---------------------------------------------------------------------------------------------- the audit
def audit(lake, store, underlying: str, d0: date, d1: date, signals: list | None = None) -> dict:
    px, _ = _index_minutes(lake, underlying, d0, d1)
    days = sorted(set(px["day"])) if len(px) else []
    per_day, per_signal = [], []
    for sid in signals or store_signals(store):
        files = _files(store, sid, underlying, d0, d1)
        rows = []
        for d, f in sorted(files.items()):
            df = _frame(f)
            num = [c for c in df.columns if c not in ("known_at", "ts")]
            vals = df[num] if num else pd.DataFrame(index=df.index)
            lag = ((df["known_at"] - df["ts"]).dt.total_seconds() if "ts" in df.columns else pd.Series(dtype=float)).dropna()
            empty = float(vals.isna().all(axis=1).mean()) if len(vals.columns) and len(df) else 1.0
            same = vals.ffill().eq(vals.ffill().shift()).all(axis=1) if len(vals.columns) else pd.Series(False, index=df.index)
            run_id = (~same).cumsum()
            stale = float((same.groupby(run_id).transform("size") >= UNCHANGED_RUN).mean()) if len(df) else 0.0
            rows.append({"signal": sid, "date": d, "track": testset.track(d), "rows": len(df), "columns": len(num),
                         "coverage": round(min(1.0, df["known_at"].dt.floor("min").nunique() / SESSION_MINUTES), 4) if len(df) else 0.0,
                         "empty_share": round(empty, 4), "unchanged_share": round(stale, 4),
                         "lag_median_s": round(float(lag.median()), 1) if len(lag) else None,
                         "lag_p95_s": round(float(lag.quantile(0.95)), 1) if len(lag) else None})
        per_day += rows
        have = set(files)
        gaps = [d for d in days if d not in have]
        r = pd.DataFrame(rows)
        per_signal.append({"signal": sid, "days_with_data": len(have & set(days)), "trading_days": len(days), "gap_days": len(gaps),
                           "first_gaps": [str(d) for d in gaps[:10]],
                           "days_track1": int((r["track"] == 1).sum()) if len(r) else 0, "days_track2": int((r["track"] == 2).sum()) if len(r) else 0,
                           **({k: round(float(r[k].median()), 4) for k in ("coverage", "empty_share", "unchanged_share")} if len(r) else {}),
                           "lag_median_s": round(float(r["lag_median_s"].median()), 1) if len(r) and r["lag_median_s"].notna().any() else None,
                           "lag_p95_s": round(float(r["lag_p95_s"].max()), 1) if len(r) and r["lag_p95_s"].notna().any() else None})
    return {"underlying": underlying, "from": str(d0), "to": str(d1), "trading_days": len(days),
            "days_by_track": {"1": sum(testset.track(d) == 1 for d in days), "2": sum(testset.track(d) == 2 for d in days)},
            "datasets": datasets(lake), "signals": per_signal, "per_day": per_day}


def datasets(lake) -> list:
    """Every dataset in the lake partitioned by date=: its path, first and last day, day count."""
    out = []
    root = Path(lake)
    found: dict = {}
    for d in root.rglob("date=*") if root.is_dir() else []:
        if not d.is_dir():
            continue
        try:
            day = date.fromisoformat(d.name.split("=", 1)[1][:10])
        except ValueError:
            continue
        found.setdefault(str(d.parent.relative_to(root)), set()).add(day)
    for k, ds in sorted(found.items()):
        out.append({"dataset": k, "first_day": str(min(ds)), "last_day": str(max(ds)), "days": len(ds),
                    "days_track2": sum(testset.track(d) == 2 for d in ds)})
    return out


# ---------------------------------------------------------------------------------------------- targets: direction, or the size of the move against the option price
TARGETS = ("return", "abs_move", "move_vs_implied")
DEFAULT_TARGETS = ("return", "move_vs_implied")
MOVE_HORIZONS = (60, 120, 180)        # move_vs_implied: the owner's 2-3 hour holds (SCRUM-337)
YEAR_MINUTES = 252 * SESSION_MINUTES  # trading minutes a year: an annual volatility scaled to a horizon of `m` session minutes is sigma*sqrt(m/this)


def implied_vol(store, underlying: str, d0: date, d1: date, grid: pd.Series) -> np.ndarray:
    """The front ATM implied volatility (annual, as a fraction) known at each decision time of `grid`, point in time: the derived ATM table
    (<store>/derived/atm, one row per minute bar, known at the bar's close) read as of each time.  iv7 (7-day constant maturity) when it is
    there, else the front expiry's atm_iv; NaN where no row is known."""
    base = Path(store) / "derived" / "atm" / f"underlying={underlying}"
    files = [f for f in sorted(base.glob("date=*/part.parquet")) if d0 - timedelta(days=1) <= date.fromisoformat(f.parent.name[5:]) <= d1]
    t = pd.DataFrame({"t": pd.to_datetime(grid).astype("datetime64[ns]").to_numpy()})
    if not files:
        return np.full(len(t), np.nan)
    a = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
    col = "iv7" if "iv7" in a.columns and a["iv7"].notna().any() else "atm_iv"
    a = pd.DataFrame({"known_at": pd.to_datetime(a["ts"]).astype("datetime64[ns]") + pd.Timedelta(minutes=1), "iv": a[col].astype(float)})
    a = a.dropna().sort_values("known_at")
    if len(a) and a["iv"].median() > 3:                       # stored in percent
        a["iv"] = a["iv"] / 100
    order = np.argsort(t["t"].to_numpy(), kind="stable")
    m = merge_asof(t.iloc[order], a, left_on="t", right_on="known_at", direction="backward", tolerance=pd.Timedelta(minutes=30))
    out = np.full(len(t), np.nan)
    out[order] = m["iv"].to_numpy()
    return out


def implied_move_bps(iv: np.ndarray, minutes: np.ndarray) -> np.ndarray:
    """The one-standard-deviation move, in bps, an annual implied volatility prices over `minutes` session minutes."""
    return np.asarray(iv, dtype=float) * np.sqrt(np.asarray(minutes, dtype=float) / YEAR_MINUTES) * 1e4


def horizon_minutes(px: pd.DataFrame, h) -> np.ndarray:
    if h == "close":
        return ((px.groupby("day")["ts"].transform("last") - px["ts"]) / pd.Timedelta(minutes=1)).to_numpy(dtype=float)
    return np.full(len(px), float(h))


def target(px: pd.DataFrame, h, kind: str = "return", iv: np.ndarray | None = None) -> np.ndarray:
    """What a signal is scored against from each minute: the signed forward return (bps), its size, or its size over the move the option price
    implied at the decision (1 = the move the premium paid for; above 1, a bought straddle would have earned)."""
    if kind not in TARGETS:
        raise ValueError(f"target {kind!r}: one of {', '.join(TARGETS)}")
    r = _forward(px, h)
    if kind == "return":
        return r
    if kind == "abs_move":
        return np.abs(r)
    with np.errstate(invalid="ignore", divide="ignore"):
        imp = implied_move_bps(iv if iv is not None else np.full(len(px), np.nan), horizon_minutes(px, h))
        return np.where(imp > 0, np.abs(r) / imp, np.nan)


# ---------------------------------------------------------------------------------------------- the screen
def _forward(px: pd.DataFrame, h) -> np.ndarray:
    """Forward return in bps from each minute's close: h minutes ahead within the same day, or to the day's last close."""
    g = px.groupby("day")["close"]
    if h == "close":
        return (g.transform("last") / px["close"] - 1).to_numpy() * 1e4
    nxt_ts, nxt = px.groupby("day")["ts"].shift(-h), g.shift(-h)
    ok = (nxt_ts - px["ts"]) == pd.Timedelta(minutes=h)
    return np.where(ok, (nxt / px["close"] - 1) * 1e4, np.nan)


def session_clock(px: pd.DataFrame) -> Clock:
    return Clock(px["day"].to_numpy(), px["tod_min"].to_numpy())


def _row(ics: pd.Series) -> dict:
    n = len(ics)
    if n < MIN_SESSIONS:
        return {"sessions": n, "ic_mean": None, "ic_se": None, "t": None, "p": None}
    x = ics.to_numpy()
    m = float(x.mean())
    se = max(newey_west_se(x), float(x.std(ddof=1)) / math.sqrt(n))       # Newey-West alone is too small on a few dozen sessions
    t = m / se if se > 0 else float("nan")
    return {"sessions": n, "ic_mean": round(m, 5), "ic_se": round(se, 5), "t": round(t, 3) if math.isfinite(t) else None,
            "p": p_two_sided(t, n - 1) if math.isfinite(t) else None}


def _regime(ics: pd.Series) -> dict:
    """A regime's sessions and mean IC; its error and t when it has enough sessions."""
    r = _row(ics)
    return {"sessions": len(ics), "ic_mean": round(float(ics.mean()), 5), "ic_se": r["ic_se"], "t": r["t"]}


def _spread(z: np.ndarray, f: np.ndarray, cost_bps: float) -> dict:
    """The mean forward return (bps) while the value stands in the top fifth of its earlier values at that clock time, minus the bottom fifth;
    its error treats a session as one observation."""
    ok = np.isfinite(z) & np.isfinite(f)
    q = np.clip(np.floor((z / np.sqrt(3.0) + 1) / 2 * QUANTILES), 0, QUANTILES - 1)
    err, mean = np.zeros(z.shape[0]), {}
    for side, k in ((1, QUANTILES - 1), (-1, 0)):
        m = ok & (q == k)
        n = m.sum(axis=1)
        if (n > 0).sum() < MIN_SESSIONS:
            return {}
        s = np.where(m, f, 0.0).sum(axis=1)
        mean[k] = s.sum() / n.sum()
        err += side * (s - mean[k] * n) / n.sum()
    m = float(mean[QUANTILES - 1] - mean[0])
    both = ok[:, 1:] & ok[:, :-1]
    turn = float((q[:, 1:] != q[:, :-1])[both].mean()) if both.any() else None
    return {"spread_bps": round(m, 3), "spread_se_bps": round(float(np.sqrt((err ** 2).sum())), 3),
            "net_edge_bps": round(abs(m) - cost_bps, 3), "turnover": round(turn, 4) if turn is not None else None}


def _stability(ics: pd.Series) -> float | None:
    if len(ics) < MIN_SESSIONS:
        return None
    sign = np.sign(ics.mean())
    months = ics.groupby([pd.Timestamp(d).strftime("%Y-%m") for d in ics.index]).mean()
    return round(float((np.sign(months) == sign).mean()), 3) if len(months) else None


def _variant(px: pd.DataFrame, v: np.ndarray, cadence: int, smooth: int) -> np.ndarray:
    s = pd.Series(v)
    g = px["day"]
    if smooth > 1:
        s = s.groupby(g.to_numpy()).rolling(smooth, min_periods=1).mean().reset_index(level=0, drop=True).sort_index()
    if cadence > 1:
        keep = (px.groupby("day").cumcount() % cadence) == 0
        s = s.where(keep).groupby(g).ffill()
    return s.to_numpy(dtype=float)


def screen(lake, store, underlying: str, d0: date, d1: date, signals: list | None = None, horizons=HORIZONS, cost_bps: float = COST_BPS,
           log=None, targets=DEFAULT_TARGETS) -> dict:
    """The full screen: {'tests': DataFrame (one row per column, target and horizon), 'regimes': DataFrame, 'sensitivity': DataFrame,
    'clusters': [...]}.  `targets` (SCRUM-337): the signed return at `horizons` (with its regimes and capture sensitivity), the size of the
    move at `horizons` (abs_move), and the move over the implied move at MOVE_HORIZONS (move_vs_implied, when an ATM table is there)."""
    targets = tuple(targets)
    bad = [x for x in targets if x not in TARGETS]
    if bad or not targets:
        raise ValueError(f"target {','.join(bad) or '(none)'}: one or more of {', '.join(TARGETS)}")
    say = log or (lambda *a: None)
    px, vix = _index_minutes(lake, underlying, d0, d1)
    if not len(px):
        raise ValueError(f"no index minutes for {underlying} in {d0}..{d1}")
    expiry = _expiry_days(lake, underlying)
    day = px["day"].to_numpy()
    clock = session_clock(px)
    fwd = {h: _forward(px, h) for h in horizons}
    fgrid = {h: clock.grid(f) for h, f in fwd.items()}
    out_ret = {h: clock.outcome(f) for h, f in fwd.items()}
    part_of_day = {n: (clock.minutes >= a) & (clock.minutes < b) for n, a, b in TOD}
    vix_t = vix.reindex(sorted(set(day))) if len(vix) else pd.Series(dtype=float)
    terc = {}
    if vix_t.notna().sum() >= 3:
        lo, hi = vix_t.quantile([1 / 3, 2 / 3])
        terc = {d: ("low" if x <= lo else "high" if x > hi else "mid") for d, x in vix_t.dropna().items()}
    grid = pd.DataFrame({"t": px["ts"] + pd.Timedelta(minutes=1)})                # decided at the bar's close
    iv = implied_vol(store, underlying, d0, d1, grid["t"])
    mvi = {h: target(px, h, "move_vs_implied", iv) for h in MOVE_HORIZONS} if "move_vs_implied" in targets and np.isfinite(iv).any() else {}
    size = {h: np.abs(f) for h, f in fwd.items()} if "abs_move" in targets else {}
    sizes = [(f"{h} |move|" if h == "close" else f"{h}m |move|", "abs_move", y) for h, y in size.items()]
    sizes += [(f"{h}m vs implied", "move_vs_implied", y) for h, y in mvi.items()]       # the move against the option price: what a bought option pays on
    sizes = [(label, kind, clock.grid(y), clock.outcome(y, centre=True)) for label, kind, y in sizes]
    tests, regimes, sens, sample = [], [], [], {}
    for sid in signals or store_signals(store):
        values = signal_values(store, sid, underlying, d0, d1, grid["t"])
        say(f"{sid}: {len(values)} columns")
        for c, v in values.items():
            if np.isfinite(v).sum() < MIN_SESSION_SAMPLES * MIN_SESSIONS:
                continue
            key = f"{sid}.{c}"
            z = clock.rank(v)
            sample[key] = v[::5]
            best = None
            for h in (horizons if "return" in targets else ()):
                ics = clock.scores(z, out_ret[h])
                row = {"signal": sid, "column": c, "key": key, "horizon": str(h) if h == "close" else f"{h}m", "target": "return", **_row(ics),
                       "month_sign_stability": _stability(ics), **_spread(z, fgrid[h], cost_bps),
                       "tracks": "+".join(sorted({str(testset.track(d)) for d in ics.index}))}
                tests.append(row)
                if row["t"] is not None and (best is None or abs(row["t"]) > abs(best[1]["t"])):
                    best = (h, row)
                for name, groups in (("expiry", {d: ("expiry" if d in expiry else "other") for d in ics.index}),
                                     ("vix_tercile", {d: terc.get(d) for d in ics.index})):
                    lab = pd.Series(groups)
                    for g, part in ics.groupby(lab.reindex(ics.index)):
                        if g is not None and len(part):
                            regimes.append({"key": key, "horizon": row["horizon"], "regime": name, "value": g, **_regime(part)})
                for tname, mask in part_of_day.items():
                    part = clock.scores(z, out_ret[h], mask)
                    if len(part):
                        regimes.append({"key": key, "horizon": row["horizon"], "regime": "time_of_day", "value": tname, **_regime(part)})
            for label, kind, y, scaled in sizes:
                ics = clock.scores(z, scaled)
                tests.append({"signal": sid, "column": c, "key": key, "horizon": label, "target": kind, **_row(ics),
                              "month_sign_stability": _stability(ics), **_spread(z, y, 0.0),
                              "tracks": "+".join(sorted({str(testset.track(d)) for d in ics.index}))})
            if best is not None:
                h = best[0]
                for cad in CADENCES:
                    for sm in SMOOTHING:
                        ics = clock.scores(z if cad == sm == 1 else clock.rank(_variant(px, v, cad, sm)), out_ret[h])
                        r = _row(ics)
                        sens.append({"key": key, "horizon": best[1]["horizon"], "cadence_min": cad, "smoothing_min": sm,
                                     "sessions": r["sessions"], "ic_mean": r["ic_mean"], "ic_se": r["ic_se"]})
    t = pd.DataFrame(tests)
    if len(t):
        t["q"] = bh_qvalues(t["p"].astype(float).to_numpy())
    corr = pd.DataFrame(sample).corr(method="spearman", min_periods=MIN_SESSION_SAMPLES) if len(sample) > 1 else pd.DataFrame()
    return {"underlying": underlying, "from": str(d0), "to": str(d1), "sessions": int(len(set(day))), "cost_bps": cost_bps,
            "targets": list(targets), "iv_sessions": int(len({d for d, x in zip(day, iv) if np.isfinite(x)})),
            "tests": t, "regimes": pd.DataFrame(regimes), "sensitivity": pd.DataFrame(sens),
            "clusters": clusters(corr) if len(corr) else []}


def summary(res: dict, top: int = SUMMARY_TOP) -> dict:
    """What the agent reads: counts, the strongest tests with their regimes and capture sensitivity, redundancy, capture flags."""
    t, reg, sens = res["tests"], res["regimes"], res["sensitivity"]
    out = {k: res[k] for k in ("underlying", "from", "to", "sessions", "cost_bps")}
    out["tests"] = int(t["p"].notna().sum()) if len(t) else 0
    out["significant_q05"] = int((t["q"] < 0.05).sum()) if len(t) else 0
    out["note"] = ("move_vs_implied: per horizon, the columns whose session IC against |move| / the move the ATM implied volatility priced is largest (above 1: a bought straddle earned).  "
                   "strongest: ranked by the posterior IC (research/evidence.py: empirical-Bayes shrinkage, prior fitted on this run's tests per horizon; p_nonnull: probability of a real edge); ic: one score per session, each minute's value ranked against the same clock minute of the 60 sessions before (random prices score 0); t from the larger of the Newey-West and the plain error of the session ICs, p from Student's t (n - 1); q: Benjamini-Hochberg over every test of this run. "
                   "regimes: [mean IC, t, sessions] per regime; net_edge_bps: |top - bottom fifth, of the value's earlier values at that clock time| minus a round-trip cost; turnover: share of minutes whose quintile changes")
    rows = []
    if len(t):
        from research.evidence import shrink
        parts = []
        for _, g in t.dropna(subset=["ic_mean", "ic_se"]).groupby("horizon"):                # the prior of each horizon, fitted on this run's tests
            post = shrink(g["ic_mean"].to_numpy(float), g["ic_se"].to_numpy(float))
            parts.append(g.assign(posterior_ic=post["posterior"].round(5).to_numpy(), p_nonnull=post["p_nonnull"].round(4).to_numpy()))
        best = pd.concat(parts) if parts else t.iloc[:0].assign(posterior_ic=[], p_nonnull=[])
        best = best.assign(abs_t=best["posterior_ic"].abs()).sort_values("abs_t", ascending=False)
        for _, r in best.head(top).iterrows():
            d = {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in r.drop(labels=["abs_t", "signal", "column"]).items()}
            d["q"] = round(float(r["q"]), 5) if pd.notna(r["q"]) else None
            d["p"] = round(float(r["p"]), 6) if pd.notna(r["p"]) else None
            if len(reg):
                rg = reg[(reg["key"] == r["key"]) & (reg["horizon"] == r["horizon"])]
                d["regimes"] = {f"{x.regime}={x.value}": [x.ic_mean, x.t, x.sessions] for x in rg.itertuples()}
            rows.append(d)
    out["strongest"] = rows
    out["targets"], out["method"], out["reading"] = res.get("targets", ["return"]), METHOD, _reading()
    out["iv_sessions"] = res.get("iv_sessions", 0)
    mv = {}
    if len(t) and "target" in t.columns:                      # SCRUM-337: per horizon, the columns that best predict a move bigger than implied
        m = t[(t["target"] == "move_vs_implied") & t["t"].notna()]
        for hz, g in m.assign(abs_t=m["t"].abs()).sort_values("abs_t", ascending=False).groupby("horizon", sort=False):
            mv[hz] = [{"key": r.key, "ic_mean": r.ic_mean, "t": round(float(r.t), 3), "sessions": int(r.sessions),
                       "q": round(float(r.q), 5) if pd.notna(r.q) else None} for r in g.head(10).itertuples()]
    out["move_vs_implied"] = mv
    flags = []
    if len(sens):
        for key, g in sens.dropna(subset=["ic_mean", "ic_se"]).groupby("key"):
            ic = {(int(r.cadence_min), int(r.smoothing_min)): (abs(r.ic_mean), r.ic_se) for r in g.itertuples()}
            if (1, 1) not in ic:
                continue
            base, se = ic[(1, 1)]
            if not se or base / se < FLAG_T:                                     # only a signal with an edge as captured is read
                continue
            readings = []
            coarse = {c: ic[(c, 1)][0] for c in CADENCES if c > 1 and (c, 1) in ic}
            if coarse and base - min(coarse.values()) > 2 * se:
                c = min(coarse, key=coarse.get)
                readings.append(f"fades when refreshed every {c} min ({base:.3f} -> {coarse[c]:.3f}): capture it at least as often as now")
            elif coarse and max(coarse.values()) - base > 2 * se:
                c = max(coarse, key=coarse.get)
                readings.append(f"as good or better refreshed every {c} min ({base:.3f} -> {coarse[c]:.3f}): a slower capture is enough")
            smooth = {w: ic[(1, w)][0] for w in SMOOTHING if w > 1 and (1, w) in ic}
            if smooth and max(smooth.values()) - base > 2 * se:
                w = max(smooth, key=smooth.get)
                readings.append(f"smoothing over {w} min raises the IC ({base:.3f} -> {smooth[w]:.3f}): the value is noisier than its edge")
            if readings:
                flags.append({"key": key, "horizon": g["horizon"].iloc[0], "as_captured_ic": round(base, 5), "readings": readings})
    out["capture_flags"] = flags[:top]
    out["redundant_clusters"] = res["clusters"][:30]
    return out


def _reading() -> dict:
    from backtester.data import READING
    return dict(READING)


def write(res: dict, kind: str, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    if kind == "screen":
        for k in ("tests", "regimes", "sensitivity"):
            res[k].to_parquet(folder / f"{k}.parquet", index=False)
        (folder / "summary.json").write_text(json.dumps(summary(res), indent=1, default=str))
    else:
        pd.DataFrame(res["per_day"]).to_parquet(folder / "per_day.parquet", index=False)
        (folder / "audit.json").write_text(json.dumps({k: v for k, v in res.items() if k != "per_day"}, indent=1, default=str))
    (folder / "written.txt").write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return folder


def run(kind: str, lake, store, underlying: str, d0: date, d1: date, folder: Path, signals: list | None = None, refresh: bool = False,
        log=None, targets=DEFAULT_TARGETS) -> dict:
    """The audit or the screen of [d0, d1], from its cache in `folder` unless `refresh`.  Returns what the agent reads (the audit without its
    per-day table; the screen's summary), with the folder holding the full tables.  A cached screen counts only when it was made for the same
    targets, scored the same way (METHOD) and read the same way (backtester.data.READING): an older one is recomputed."""
    name = "audit.json" if kind == "audit" else "summary.json"
    targets = list(targets)
    if signals:
        folder = folder.with_name(folder.name + "_" + "-".join(sorted(signals))[:60])
    if kind == "screen" and targets != list(DEFAULT_TARGETS):
        folder = folder.with_name(folder.name + "_" + "-".join(targets))
    if not refresh and (folder / name).exists() and (folder / "written.txt").exists():
        cached = json.loads((folder / name).read_text())
        if kind == "audit" or (cached.get("targets") == targets and cached.get("method") == METHOD and cached.get("reading") == _reading()):
            return {**cached, "cached": True, "folder": str(folder)}
    res = (audit(lake, store, underlying, d0, d1, signals) if kind == "audit" else
           screen(lake, store, underlying, d0, d1, signals, log=log, targets=targets))
    write(res, kind, folder)
    return {**json.loads((folder / name).read_text()), "cached": False, "folder": str(folder)}
