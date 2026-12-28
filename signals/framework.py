"""
Signal framework (SCRUM-146): named, versioned signal functions with declared inputs and fixed parameters, a context that builds shared
inputs once, a store outside the collectors' lake, a trial log, and the prefix-invariance guard.

  @register(Spec(id="vrp", version=1, family="vol_gate", grid="snap", inputs=("atm",), params={...}, doc="..."))
  def vrp(ctx: Context, p: dict) -> pd.DataFrame: ...

Rules every signal follows
  * Output columns: `underlying`, either `ts` (naive UTC, for minute grids) or `date` (for daily and snapshot grids), `known_at` (naive
    UTC: the earliest moment the value could have been computed live), then value columns.
  * Parameters are fixed in the Spec before any data is looked at; a change is a new version.
  * A signal reads raw inputs and providers through `ctx`; it may read another signal with `ctx.signal(id)`, never a label
    (Spec.kind == "label": forward-looking outcomes kept for research, e.g. the realised move to expiry).  `ctx.signal` refuses a label.
  * `live_only` signals need the quote feed (from 2026-11-03) and carry `min_sample`: the number of sessions before a value is used.
  * Prefix invariance: computing on data cut at time t gives the same values, for every row known by t, as computing on the full data
    (`check_prefix_invariance`).  The test suite runs it for every registered signal.

Store layout (under the research root, never under lake/):
  signals/<id>/v<version>/underlying=<U>/date=<YYYY-MM-DD>/part.parquet
  trials.jsonl                                       one line per run: signal, version, params hash, range, rows, commit, data provenance
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np
import pandas as pd

GRIDS = ("1m", "snap", "daily", "expiry", "event")
KINDS = ("signal", "label", "study")


@dataclass(frozen=True)
class Spec:
    id: str
    version: int
    family: str
    grid: str
    inputs: tuple = ()
    params: dict = field(default_factory=dict)
    kind: str = "signal"
    warmup_days: int = 0
    live_only: bool = False
    min_sample: int = 0
    tickets: tuple = ()
    doc: str = ""

    def __post_init__(self):
        if self.grid not in GRIDS:
            raise ValueError(f"{self.id}: grid {self.grid!r} not in {GRIDS}")
        if self.kind not in KINDS:
            raise ValueError(f"{self.id}: kind {self.kind!r} not in {KINDS}")

    @property
    def params_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.params, sort_keys=True, default=str).encode()).hexdigest()[:12]


REGISTRY: dict[str, tuple[Spec, Callable]] = {}
PROVIDERS: dict[str, Callable] = {}


def register(spec: Spec):
    def deco(fn):
        if spec.id in REGISTRY:
            raise ValueError(f"signal {spec.id} registered twice")
        REGISTRY[spec.id] = (spec, fn)
        return fn
    return deco


def provider(name: str):
    """A shared input built from raw inputs (and other providers), cached per context: the option chain, daily realised measures ..."""
    def deco(fn):
        PROVIDERS[name] = fn
        return fn
    return deco


class LabelAccessError(RuntimeError):
    pass


class Context:
    """Raw inputs for one underlying (DataFrames keyed by name) plus cached providers and signal outputs.

    Raw input names: index_1m, vix_1m, fut_1m, opt_1m, contracts, ticks_fo, participant, events.  Each minute frame has a naive-UTC `ts`;
    daily frames have `date` and `known_at`.  `cut` (optional) is the moment the data was cut at, used by the prefix test."""

    def __init__(self, underlying: str, raw: dict[str, pd.DataFrame], cut: Optional[pd.Timestamp] = None, r: float = 0.065,
                 cache: Optional[dict] = None, signals: Optional[dict] = None, bucket: str = "1min", snaps: str = "fixed",
                 since: Optional[pd.Timestamp] = None, stored: Optional[dict] = None):
        """`cache` pre-sets providers (e.g. the ATM table read back from the store) and `signals` pre-sets signal outputs, so a long
        history can be computed in two passes without rebuilding the option chain.  `stored` holds daily signals read back from the store,
        for `sessions()`: the days the raw data of this context does not reach (SCRUM-413).

        `bucket` is the width tick-based signals are bucketed at ("1min" or "10s", SCRUM-196/197).  `snaps` chooses when the snapshot
        signals are taken: "fixed" (09:20, 12:00, 15:15 IST) or "all" (every minute of the session, SCRUM-198)."""
        self.underlying = underlying
        self.raw = raw
        self.cut = cut
        self.r = r
        self.bucket = bucket
        self.bucket_td = pd.Timedelta(bucket)
        if snaps not in ("fixed", "all"):
            raise ValueError(f"snaps must be 'fixed' or 'all', not {snaps!r}")
        self.snaps = snaps
        self.since = since
        self._cache: dict[str, object] = dict(cache or {})
        self._signals: dict[str, pd.DataFrame] = dict(signals or {})
        self._stored: dict[str, pd.DataFrame] = dict(stored or {})
        self._stack: list[str] = []

    def get(self, name: str):
        if name in self._cache:
            return self._cache[name]
        if name in self.raw:
            val = self.raw[name]
        elif name in PROVIDERS:
            val = PROVIDERS[name](self)
        else:
            raise KeyError(f"no raw input or provider named {name!r}")
        self._cache[name] = val
        return val

    def has(self, name: str) -> bool:
        df = self.raw.get(name)
        return df is not None and len(df) > 0

    def signal(self, sid: str) -> pd.DataFrame:
        spec, fn = REGISTRY[sid]
        if spec.kind != "signal":
            raise LabelAccessError(f"{sid} is a {spec.kind}: signals may not read forward-looking outputs")
        return self._run(sid)

    def sessions(self, sid: str) -> pd.DataFrame:
        """A daily signal over more sessions than this context's raw data holds: its own output, and the stored rows (`stored`) of the days it
        has none for.  A month of the backfill holds about 20 sessions and the live history a week, so a look-back over sessions needs both."""
        return join_days(self.signal(sid), self._stored.get(sid))

    def _run(self, sid: str) -> pd.DataFrame:
        if sid in self._signals:
            return self._signals[sid]
        if sid in self._stack:
            raise RuntimeError(f"signal cycle: {' -> '.join(self._stack + [sid])}")
        spec, fn = REGISTRY[sid]
        self._stack.append(sid)
        try:
            out = fn(self, dict(spec.params))
        finally:
            self._stack.pop()
        out = normalise_output(spec, out, self.underlying)
        self._signals[sid] = out
        return out

    def compute(self, sid: str) -> pd.DataFrame:
        """Any registered output, labels and studies included (for the runner and research)."""
        return self._run(sid)


def join_days(own: pd.DataFrame, stored: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Daily rows computed now, plus the stored rows of the days not among them, in date order."""
    if stored is None or not len(stored):
        return own
    if own is None or not len(own):
        return stored.sort_values("date", key=pd.to_datetime, ignore_index=True)
    more = stored[~pd.to_datetime(stored["date"]).isin(pd.to_datetime(own["date"]))]
    if not len(more):
        return own
    return pd.concat([more, own], ignore_index=True).sort_values("date", key=pd.to_datetime, ignore_index=True)


def normalise_output(spec: Spec, out: Optional[pd.DataFrame], underlying: str) -> pd.DataFrame:
    key = "ts" if spec.grid == "1m" else "date"
    if out is None or len(out) == 0:
        return pd.DataFrame(columns=["underlying", key, "known_at"])
    if key not in out.columns or "known_at" not in out.columns:
        raise ValueError(f"{spec.id}: output needs columns {key!r} and 'known_at', has {list(out.columns)}")
    if not pd.api.types.is_datetime64_any_dtype(out["known_at"]):            # already datetimes in every engine output: no conversion
        out = out.assign(known_at=pd.to_datetime(out["known_at"]))
    # one new frame built from the columns (underlying, key, known_at first): the caller's is not touched, and the assign / select / reset_index
    # chain it replaces copied the frame three times (about 0.4 ms of 1 per signal and bucket, at 27 signals a second)
    rest = [c for c in out.columns if c not in ("underlying", key, "known_at")]
    data = {"underlying": underlying, key: out[key].array, "known_at": out["known_at"].array}
    for c in rest:
        data[c] = out[c].array
    out = pd.DataFrame(data, index=pd.RangeIndex(len(out)))
    if len(out) > 1:                                                         # one row has nothing to sort (a signal row per bucket: most)
        order = [key, "known_at"] + [c for c in ("snap", "expiry", "strike", "cp", "symbol", "bucket", "group", "participant", "hour", "leg") if c in out.columns]
        out = _sorted(out, order)
    return out


def _sorted(df: pd.DataFrame, order: list) -> pd.DataFrame:
    """df.sort_values(order) (stable) without its overhead (about 1.5 ms a sort at 300 rows, 13 per-contract signals a second): the key columns as
    numpy arrays, constant ones left out, text to sorted integer codes, one stable lexsort; the frame is returned as it is when already in order."""
    keys = []
    for c in order:
        x = df[c].to_numpy()
        kind = x.dtype.kind
        if kind == "f":
            if len(x) and (x[0] == x).all() and not np.isnan(x[0]):
                continue                                                      # constant; NaN sorts last in numpy as in pandas, so it stays a key
        elif kind == "M":
            if (x[0] == x).all() and not np.isnat(x[0]):
                continue
            if np.isnat(x).any():
                return df.sort_values(order).reset_index(drop=True)
        else:
            try:
                if (x[0] == x).all():
                    continue
                x = pd.factorize(x, sort=True)[0]
                if (x < 0).any():                                             # missing values in text: pandas decides
                    return df.sort_values(order).reset_index(drop=True)
            except TypeError:
                return df.sort_values(order).reset_index(drop=True)
        keys.append(x)
    if not keys:
        return df
    idx = np.lexsort(keys[::-1])                                              # the last key is the primary one; the sort is stable
    if (idx == np.arange(len(idx))).all():
        return df
    return df.take(idx).reset_index(drop=True)


def _ns_cols(df: pd.DataFrame, cols) -> pd.DataFrame:
    bad = [c for c in cols if c in df.columns and getattr(df[c].dtype, "kind", "") == "M" and str(df[c].dtype) != "datetime64[ns]"
           and "tz" not in str(df[c].dtype)]
    if not bad:
        return df
    df = df.copy()
    for c in bad:
        df[c] = df[c].astype("datetime64[ns]")
    return df


def merge_asof(left: pd.DataFrame, right: pd.DataFrame, **kw) -> pd.DataFrame:
    """pd.merge_asof with datetime keys brought to nanoseconds on both sides.  pandas 3 infers microseconds for some constructions
    (dates plus a time delta, parsed text) and nanoseconds for others (the bus, integer epochs), and refuses to merge keys of different
    resolution: without this a signal works on one input path and fails on another."""
    keys = []
    for k in ("on", "left_on", "right_on", "by", "left_by", "right_by"):
        v = kw.get(k)
        if v is not None:
            keys += [v] if isinstance(v, str) else list(v)
    return pd.merge_asof(_ns_cols(left, keys), _ns_cols(right, keys), **kw)


# ---------------------------------------------------------------------------------------------- prefix invariance
def cut_raw(raw: dict[str, pd.DataFrame], cut: pd.Timestamp) -> dict[str, pd.DataFrame]:
    """Every raw frame restricted to what was known at `cut`: tick frames (with an `fts` event time) by that time, minute frames by ts
    (a 1-minute bar stamped at its start is complete one minute later), daily frames by known_at, reference frames (contracts, events)
    unchanged."""
    out = {}
    for k, df in raw.items():
        if df is None or not len(df):
            out[k] = df
        elif "fts" in df.columns:
            out[k] = df[pd.to_datetime(df["fts"]) <= cut]
        elif "known_at" in df.columns:
            out[k] = df[pd.to_datetime(df["known_at"]) <= cut]
        elif "ts" in df.columns:
            out[k] = df[pd.to_datetime(df["ts"]) + pd.Timedelta(minutes=1) <= cut]
        else:
            out[k] = df
    return out


def check_prefix_invariance(sid: str, underlying: str, raw: dict[str, pd.DataFrame], cut: pd.Timestamp, rtol: float = 1e-9,
                            atol: float = 1e-9, **ctx_kw) -> tuple[bool, str]:
    """Compute `sid` on all of `raw` and on `raw` cut at `cut`; every row known by `cut` must be identical.  `ctx_kw` (bucket, snaps)
    goes to both contexts."""
    full = Context(underlying, raw, **ctx_kw).compute(sid)
    part = Context(underlying, cut_raw(raw, cut), cut=cut, **ctx_kw).compute(sid)
    full = full[pd.to_datetime(full["known_at"]) <= cut].reset_index(drop=True)
    part = part[pd.to_datetime(part["known_at"]) <= cut].reset_index(drop=True)
    if len(full) != len(part):
        return False, f"{sid}: {len(full)} rows known by the cut on full data, {len(part)} on cut data"
    if not len(full):
        return True, f"{sid}: no rows known by the cut"
    for c in full.columns:
        a, b = full[c], part[c]
        if pd.api.types.is_numeric_dtype(a) and pd.api.types.is_numeric_dtype(b) and not pd.api.types.is_bool_dtype(a):
            aa, bb = a.to_numpy(dtype=float), b.to_numpy(dtype=float)
            same = np.isclose(aa, bb, rtol=rtol, atol=atol, equal_nan=True)
            if not same.all():
                i = int(np.argmin(same))
                return False, f"{sid}.{c} row {i}: {aa[i]} on full data, {bb[i]} on cut data"
        elif not a.astype(str).equals(b.astype(str)):
            return False, f"{sid}.{c} differs"
    return True, f"{sid}: {len(full)} rows identical"


# ---------------------------------------------------------------------------------------------- store and trial log
def output_dir(root: Path, spec: Spec, underlying: str, day: date, layer: Optional[str] = None) -> Path:
    base = Path(root) / "signals" / spec.id / f"v{spec.version}"
    if layer:                                    # e.g. intraday/bucket=1m: the per-bucket history from the live runner (SCRUM-197)
        base = base / layer
    return base / f"underlying={underlying}" / f"date={day}"


def plain_numbers(df: pd.DataFrame) -> pd.DataFrame:
    """Nullable numeric and boolean columns (pandas' Int64, Float64, boolean) as plain numpy ones: without a missing value as int64,
    float64 or bool, with one as float64 (NaN), which is what every signal is written and tested against.  DuckDB returns Int64 for a
    BIGINT column with NULLs: the Upstox option candles have minutes without OI, and from 2024-09 (the first month with option candles)
    the backfill failed in manipulation_flag on `int(NA)` (SCRUM-269).  A boolean column with a missing value is left as it is."""
    if df is None or not len(df.columns):
        return df
    fix = {}
    for c, t in df.dtypes.items():
        if not isinstance(t, pd.api.extensions.ExtensionDtype) or getattr(t, "kind", "") not in "iufb":
            continue
        has_na = bool(df[c].isna().any())
        if t.kind == "b":
            if not has_na:
                fix[c] = df[c].to_numpy(dtype=bool)
        else:
            fix[c] = df[c].to_numpy(dtype="float64", na_value=np.nan) if has_na else df[c].to_numpy(dtype=t.numpy_dtype)
    return df.assign(**fix) if fix else df


def write_output(root: Path, spec: Spec, df: pd.DataFrame, layer: Optional[str] = None) -> int:
    """Write one output, one folder per (underlying, day), replacing what was there for those days.  Returns rows written."""
    if df is None or not len(df):
        return 0
    key = "ts" if (spec.grid == "1m" or layer) and "ts" in df.columns else "date"
    days = pd.to_datetime(df[key]).dt.date
    n = 0
    for (u, d), part in df.groupby([df["underlying"], days]):
        folder = output_dir(root, spec, u, d, layer)
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / "part.parquet.tmp"
        part.to_parquet(tmp, index=False)
        tmp.replace(folder / "part.parquet")
        n += len(part)
    return n


def read_output(root: Path, sid: str, underlying: str, version: Optional[int] = None) -> pd.DataFrame:
    spec = REGISTRY[sid][0]
    v = version or spec.version
    base = Path(root) / "signals" / sid / f"v{v}" / f"underlying={underlying}"
    files = sorted(base.glob("date=*/part.parquet"))
    return plain_numbers(pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)) if files else pd.DataFrame()


def git_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5,
                              cwd=Path(__file__).resolve().parents[1]).stdout.strip()
    except Exception:                                               # noqa: BLE001
        return ""


def log_trial(root: Path, spec: Spec, underlying: str, first: object, last: object, rows: int, provenance: Optional[dict] = None,
              note: str = "") -> dict:
    """Append one run to the trial log; the deflated Sharpe ratio later counts these."""
    rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "signal": spec.id, "version": spec.version, "kind": spec.kind,
           "params": spec.params, "params_hash": spec.params_hash, "underlying": underlying, "first": str(first), "last": str(last),
           "rows": int(rows), "commit": git_commit(), "provenance": provenance or {}, "note": note}
    p = Path(root) / "trials.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps(rec, default=str) + "\n")
    return rec


def read_trials(root: Path) -> list[dict]:
    p = Path(root) / "trials.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def specs(kind: Optional[str] = None, family: Optional[str] = None) -> list[Spec]:
    return sorted((s for s, _ in REGISTRY.values() if (kind is None or s.kind == kind) and (family is None or s.family == family)),
                  key=lambda s: (s.family, s.id))


# ---------------------------------------------------------------------------------------------- small helpers shared by signals
def trailing_z(x: pd.Series, n: int, min_periods: Optional[int] = None) -> pd.Series:
    """(x - mean of the previous n values) / std of the previous n values: the current value is not in its own baseline."""
    prev = x.shift(1)
    mp = min_periods or max(5, n // 2)
    m = prev.rolling(n, min_periods=mp).mean()
    s = prev.rolling(n, min_periods=mp).std()
    return (x - m) / s.replace(0, np.nan)


def trailing_pct(x: pd.Series, n: int, min_periods: Optional[int] = None) -> pd.Series:
    """Share of the previous n values below the current one (0 to 1)."""
    mp = min_periods or max(5, n // 2)
    vals = x.to_numpy(dtype=float)
    out = np.full(len(vals), np.nan)
    for i in range(len(vals)):
        hist = vals[max(0, i - n):i]
        hist = hist[~np.isnan(hist)]
        if len(hist) >= mp and not np.isnan(vals[i]):
            out[i] = float((hist < vals[i]).mean())
    return pd.Series(out, index=x.index)


def iter_unique(xs: Iterable) -> list:
    seen, out = set(), []
    for x in xs:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out
