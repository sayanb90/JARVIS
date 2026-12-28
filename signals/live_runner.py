"""
The live signal runner (SCRUM-197): every signal that can be computed during the session, every bucket (1 minute by default, 10 s with
JARVIS_SIGNAL_CADENCE=10s), from today's ticks, written to <store>/live/date=D/ for the viewer and the paper trader.

  python -m signals live [--underlying NIFTY,BANKNIFTY] [--cadence 1m|10s] [--until 10:05]   # in cron at 03:44 UTC

How it stays cheap (measured 2026-11-13: recomputing a whole live day each cycle would take about 40 s and 3-4 GB):
  - ticks are read once: only tick files not seen before, only this underlying's options, futures, index and VIX;
  - ticks become bars (open, high, low, close, volume, OI, last quote, vendor Greeks per bucket and contract) as they arrive, and raw
    ticks are kept only for the last TICK_WINDOW minutes (the tick-level signals look no further back);
  - the option chain is built only for buckets that just closed (the chain at a bucket depends on that bucket and the STALE_MAX before
    it) and appended to a cache, so the IV solve per cycle is one bucket of the chain (about 20 ms for 2,000 options);
  - history (index minutes for the realised-vol forecast, previous sessions' chain for the day-over-day signals) is loaded once at start.

Point in time by construction: a bucket is closed once the newest event time seen in any tick file is past its end, and every signal is
prefix-invariant (tests), so the value written for a bucket is the value the batch would compute with data up to that bucket.  The
after-close job calls replay() on the same day's ticks, so history for the live era is computed by exactly this code.

Guardrails: each cycle's wall time is measured; when 10 s cycles overrun the cadence three times in a row the runner falls back to 1 m
for the rest of the session and logs it.  The process runs at low priority (nice, from cron) and caps its own address space
(JARVIS_SIGNAL_LIVE_MAX_MB, default 2048): a cycle that hits the cap fails with MemoryError, is logged and skipped, and the collectors
are never starved.  Cycle time, rows and peak memory go to logs/signals-live.log.
"""

from __future__ import annotations

import logging
import os
import resource
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

import numpy as np
import pandas as pd

from signals import catalogue  # noqa: F401  (registers every signal)
from signals import lookbacks, normalise
from signals.framework import REGISTRY, Context, specs
from signals.options.core import INDEX_SYMBOL, STALE_MAX, VIX_SYMBOL, build_chain, rate_table

log = logging.getLogger("signals.live")

TICK_WINDOW = pd.Timedelta(minutes=30)
OVERRUNS_BEFORE_FALLBACK = 3
CADENCES = {"1m": "1min", "1min": "1min", "10s": "10s", "1s": "1s"}
# Signals that read only the book and the tape (ticks), never the option chain: a cadence group made only of these skips building
# the chain, the smile and the tick chain (at 1 s those builds alone take about 1.6 s on 2,000 contracts; feasibility, 14 Nov 2026).
CHAIN_FREE = {"fut_ofi", "mlofi_future", "book_pressure", "depth_features", "illiquidity", "trade_size_flow", "block_prints",
              "opening_flow", "noise_band"}
# Inputs the runner cannot provide during the session (published after the close, or needing the constituents' feed).
NOT_LIVE = {"basket_fair_value", "constituent_flow", "option_positioning_hourly", "implied_corr_proxy", "expiry_inverted_v",
            "manipulation_flag", "cost_log"}


def live_signal_ids() -> list[str]:
    """Signals computed during the session: per-minute and snapshot signals (taken at every bucket), not labels or studies."""
    return [s.id for s in specs() if s.kind == "signal" and s.grid in ("1m", "snap") and s.id not in NOT_LIVE]


# ---------------------------------------------------------------------------------------------- ticks to bars
def ticks_to_bars(t: pd.DataFrame, bucket: str) -> pd.DataFrame:
    """Bars per (bucket, symbol) from ticks: OHLC of the last trade (the quote mid when there is none), the last cumulative volume
    (vol_last; volume itself comes from bar_volume), last OI, last quote and vendor Greeks.  Deterministic: the same ticks give the same
    bars whether they arrive in one batch or in many."""
    if t is None or not len(t):
        return pd.DataFrame()
    t = t.copy()
    t["t_evt"] = pd.to_datetime(t["fts"] if "fts" in t.columns else t["ts"])
    t = t.sort_values(["symbol", "t_evt"], kind="stable")
    px = t["ltp"].astype(float)
    if "bid" in t.columns:
        px = px.fillna((t["bid"].astype(float) + t["ask"].astype(float)) / 2)
    t["px"] = px
    t["bucket"] = t["t_evt"].dt.floor(bucket)
    agg = {"open": ("px", "first"), "high": ("px", "max"), "low": ("px", "min"), "close": ("px", "last")}
    for c, src in (("vol_last", "vol_today"), ("vol_first", "vol_today"), ("oi", "oi"), ("bid", "bid"), ("ask", "ask"), ("bid_qty", "bid_qty"),
                   ("ask_qty", "ask_qty"), ("iv_vendor", "iv"), ("delta_vendor", "delta"), ("gamma_vendor", "gamma")):
        if src in t.columns:
            agg[c] = (src, "first" if c == "vol_first" else "last")
    b = t.groupby(["bucket", "symbol"], sort=True).agg(**agg).reset_index().rename(columns={"bucket": "ts"})
    return b


def bar_volume(bars: pd.DataFrame) -> pd.Series:
    """Volume per bar from the day's cumulative counter: the change in the last cumulative volume since the symbol's previous bar that
    day; the first bar of a day counts from its first tick (as the batch chain_live does)."""
    if "vol_last" not in bars.columns:
        return pd.Series(0.0, index=bars.index)
    b = bars.sort_values(["symbol", "ts"], kind="stable")
    day = b["ts"].dt.normalize()
    prev = b.groupby(["symbol", day])["vol_last"].shift(1)
    v = (b["vol_last"] - prev).where(prev.notna(), b["vol_last"] - b["vol_first"])
    return v.clip(lower=0).fillna(0).reindex(bars.index)


def _last_sessions(df: Optional[pd.DataFrame], n: int) -> Optional[pd.DataFrame]:
    if df is None or not len(df):
        return df
    d = pd.to_datetime(df["ts"]).dt.normalize()
    days = sorted(d.unique())[-n:]
    return df[d.isin(days)]


def daily_dependencies(ids: Iterable[str]) -> list[str]:
    """Daily signals that the live signals read through ctx.signal (their `inputs`), transitively."""
    seen, todo = set(), list(ids)
    while todo:
        sid = todo.pop()
        for name in REGISTRY[sid][0].inputs if sid in REGISTRY else ():
            if name in REGISTRY and name not in seen:
                seen.add(name)
                todo.append(name)
    return sorted(x for x in seen if REGISTRY[x][0].grid == "daily")


def daily_inputs(underlying: str, history: dict, ids: Iterable[str], store: Optional[Path] = None) -> dict:
    """The daily signals the live ones need, known at the last close: computed once on the history, plus the stored rows of the sessions
    the history does not hold (`store`).  The history has a week of option minutes, and of a monthly contract none before its expiry
    (SCRUM-413: BANKNIFTY had no beta, so no live residual_iv)."""
    from signals.framework import join_days, read_output
    need = daily_dependencies(ids)
    if not need:
        return {}
    ctx = Context(underlying, history)
    return {sid: join_days(ctx.compute(sid), read_output(store, sid, underlying) if store is not None else None) for sid in need}


# ---------------------------------------------------------------------------------------------- the runner
@dataclass
class CycleStats:
    at: datetime
    seconds: float
    buckets: int
    rows: int
    rss_mb: float


@dataclass
class LiveRunner:
    underlying: str
    history: dict                                    # raw frames before today (load_raw ... ticks=False); contracts included
    bucket: str = "1min"
    ids: Optional[list[str]] = None
    tick_window: pd.Timedelta = TICK_WINDOW
    ticks: pd.DataFrame = field(default_factory=pd.DataFrame)    # option and future ticks of the last tick_window
    bars: pd.DataFrame = field(default_factory=pd.DataFrame)     # every bucket of today, every symbol (options, futures, index, VIX)
    chain: pd.DataFrame = field(default_factory=pd.DataFrame)    # today's chain, closed buckets only
    hist_chain: Optional[pd.DataFrame] = None
    hist_atm: pd.DataFrame = field(default_factory=pd.DataFrame)
    smile: pd.DataFrame = field(default_factory=pd.DataFrame)
    chain_live: pd.DataFrame = field(default_factory=pd.DataFrame)  # today's chain from the ticks at the runner's bucket, closed buckets
    atm: pd.DataFrame = field(default_factory=pd.DataFrame)
    watermark: Optional[pd.Timestamp] = None         # newest event time seen
    emitted_to: Optional[pd.Timestamp] = None        # rows with known_at up to here have been written
    overruns: int = 0
    stats: list = field(default_factory=list)
    baselines: dict = field(default_factory=dict)    # signal -> time-of-day baseline from earlier sessions (signals.normalise)
    fixed: Optional[dict] = None                     # providers that only depend on earlier sessions, computed once a session
    daily_signals: Optional[dict] = None             # daily signals the live ones read (e.g. spot_vol_beta), from the nightly store
    index_sessions: int = 30                         # index and VIX history per cycle (noise_band looks back 14 sessions)
    option_sessions: int = 1                         # option and future history per cycle (day-over-day changes)
    windowed: bool = True                            # False: every signal reads the whole day (the test's batch reference)
    _hist_trim: Optional[dict] = None
    timings: dict = field(default_factory=dict)      # seconds spent per signal and per shared build, summed over cycles
    cycles_run: int = 0
    _shared: dict = field(default_factory=dict)

    def __post_init__(self):
        self.ids = self.ids or live_signal_ids()
        self.td = pd.Timedelta(self.bucket)
        self.index_symbol = INDEX_SYMBOL[self.underlying]
        ct = self.history.get("contracts")
        self.contracts = ct if ct is not None else pd.DataFrame()
        self._prefix = f"{self.underlying}_"

    # ----------------------------------------------------------------------------------------- input
    def ingest(self, t: pd.DataFrame) -> None:
        """New ticks (any order, any symbols): this underlying's options and futures, its index and India VIX are kept."""
        if t is None or not len(t):
            return
        keep = t["symbol"].astype(str).str.startswith(self._prefix) | t["symbol"].isin([self.index_symbol, VIX_SYMBOL])
        t = t[keep]
        if t.empty:
            return
        t = t.copy()
        t["fts"] = pd.to_datetime(t["fts"] if "fts" in t.columns else t["ts"])
        newest = t["fts"].max()
        self.watermark = newest if self.watermark is None else max(self.watermark, newest)
        first_bucket = t["fts"].min().floor(self.bucket)
        self.ticks = pd.concat([self.ticks, t], ignore_index=True) if len(self.ticks) else t.reset_index(drop=True)
        # rebuild the bars of every bucket the new ticks touch, from the ticks held (they cover at least the open buckets)
        part = self.ticks[self.ticks["fts"] >= first_bucket]
        fresh = ticks_to_bars(part, self.bucket)
        if len(self.bars):
            old = self.bars[self.bars["ts"] < first_bucket]
            # a symbol's first tick of the day may have scrolled out of the window: keep vol_first from the stored bar
            self.bars = pd.concat([old, fresh], ignore_index=True)
        else:
            self.bars = fresh
        cutoff = self.watermark.floor(self.bucket) - self.tick_window
        old_t = self.ticks[self.ticks["fts"] < cutoff]
        if len(old_t):
            # keep each contract's last tick before the window as an anchor: per-tick volume and the tick rule difference against it
            anchors = old_t.sort_values("fts", kind="stable").groupby("symbol").tail(1)
            self.ticks = pd.concat([anchors, self.ticks[self.ticks["fts"] >= cutoff]], ignore_index=True)

    # ----------------------------------------------------------------------------------------- compute
    def advance(self, t: pd.Timestamp) -> None:
        """Move the event-time watermark forward to `t` (the engine's clock minus a grace), so a quiet market still closes buckets."""
        if self.watermark is None or t > self.watermark:
            self.watermark = t

    def closed_until(self) -> Optional[pd.Timestamp]:
        """Start of the first bucket that is not closed yet: buckets ending at or before the newest event time are closed."""
        if self.watermark is None:
            return None
        return self.watermark.floor(self.bucket)

    def _today_raw(self, upto: pd.Timestamp) -> dict:
        b = self.bars[self.bars["ts"] < upto].copy()
        b["volume"] = bar_volume(b)
        if "vol_last" in b.columns:
            b["vol_day"] = b["vol_last"]                     # the feed's day counter: session volume without reading the whole day
        sym = b["symbol"].astype(str)
        is_opt = sym.str.match(rf"^{self.underlying}_[0-9.]+_(CE|PE)_")
        is_fut = sym.str.startswith(f"{self.underlying}_FUT_")
        cols = ["ts", "symbol", "open", "high", "low", "close", "volume", "oi", "vol_day"]
        h = self.history

        def cat(name, today):
            prev = h.get(name)
            if not len(today):
                return prev if prev is not None else pd.DataFrame(columns=cols)
            today = today.reindex(columns=cols)
            out = pd.concat([prev, today], ignore_index=True) if prev is not None and len(prev) else today.reset_index(drop=True)
            for c in ("open", "high", "low", "close", "volume", "oi", "vol_day"):
                out[c] = pd.to_numeric(out[c], errors="coerce").astype(float)
            out["ts"] = pd.to_datetime(out["ts"])
            return out

        if self._hist_trim is None:                  # trimmed once: the history does not change during the session
            raw = dict(h)
            for name, keep in (("index_1m", self.index_sessions), ("vix_1m", self.index_sessions), ("opt_1m", self.option_sessions),
                               ("fut_1m", self.index_sessions)):             # futures: noise_band and the lead-lag look back 14 sessions
                raw[name] = _last_sessions(h.get(name), keep)
            self._hist_trim = raw
        h = self._hist_trim
        raw = dict(h)
        raw["index_1m"] = cat("index_1m", b[sym == self.index_symbol])
        raw["vix_1m"] = cat("vix_1m", b[sym == VIX_SYMBOL])
        raw["fut_1m"] = cat("fut_1m", b[is_fut])
        opt_today = b[is_opt]
        raw["opt_1m"] = cat("opt_1m", opt_today)
        raw["ticks_fo"] = self.ticks[self.ticks["fts"] < upto]
        return raw, opt_today

    def _extend_chain(self, ctx: Context, opt_today: pd.DataFrame, upto: pd.Timestamp) -> pd.DataFrame:
        """Append the chain of the buckets closed since the last cycle.  The chain at a bucket uses the option bars of that bucket and the
        STALE_MAX minutes before it (stale prints carried), the index and the front future at that bucket: so building it on that
        slice gives the same rows as building it on the whole day."""
        done = self.chain["ts"].max() + self.td if len(self.chain) else None
        start = done if done is not None else (opt_today["ts"].min() if len(opt_today) else upto)
        if start >= upto or not len(opt_today):
            return self.chain
        lo = start - pd.Timedelta(minutes=STALE_MAX) - self.td
        o = opt_today[(opt_today["ts"] >= lo) & (opt_today["ts"] < upto)]
        new = build_chain(o, ctx.get("contract_table"), ctx.get("spot"), ctx.get("fut_front"), ctx.r, rates=rate_table(ctx.raw.get("rates")),
                          from_ts=start, stale_max=max(1, int(pd.Timedelta(minutes=STALE_MAX) / self.td)), bucket=self.td, grid_to=upto)
        if len(new):
            new = new[(new["ts"] >= start) & (new["ts"] < upto)]
            self.chain = pd.concat([self.chain, new], ignore_index=True) if len(self.chain) else new.reset_index(drop=True)
        return self.chain

    def _fixed_providers(self, day: pd.Timestamp, volume_slot_daily: Optional[pd.DataFrame] = None) -> dict:
        """The daily realised measures with the HAR forecast, and the time-of-day variance profile, depend only on sessions before
        today (every row a signal reads from them was known at the last close), so they are computed once at the start instead of
        every cycle.  Today's profile row is built from earlier sessions; a two-minute placeholder makes today a session to profile."""
        h = dict(self.history)
        stub = pd.DataFrame({"ts": [day + pd.Timedelta(hours=3, minutes=45), day + pd.Timedelta(hours=3, minutes=46)],
                             "symbol": self.index_symbol, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 0, "oi": np.nan})
        idx = h.get("index_1m")
        h["index_1m"] = pd.concat([idx, stub], ignore_index=True) if idx is not None and len(idx) else stub
        c = Context(self.underlying, h)
        daily = c.get("daily")
        daily = daily[pd.to_datetime(daily["known_at"]) < day] if daily is not None and len(daily) else daily
        tod = c.get("tod")
        vsd = volume_slot_daily if volume_slot_daily is not None else Context(self.underlying, dict(self.history)).get("volume_slot_daily")
        return {"daily": daily, "tod": tod, "volume_slot_daily": vsd}

    def _extend_surface(self, raw: dict, new_chain: pd.DataFrame) -> None:
        """Smile and ATM rows of the buckets just added to the chain (each bucket's smile reads only that bucket's chain rows)."""
        if new_chain is None or not len(new_chain):
            return
        c = Context(self.underlying, raw, cache=dict(self.fixed, chain=new_chain))
        sm, at = c.get("smile"), c.get("atm")
        self.smile = pd.concat([self.smile, sm], ignore_index=True) if len(self.smile) else sm
        self.atm = pd.concat([self.atm, at], ignore_index=True) if len(self.atm) else at

    def _extend_chain_live(self, raw: dict, upto: pd.Timestamp) -> pd.DataFrame:
        """Append the tick chain (quotes, vendor IV and Greeks, our IV) of the buckets closed since the last cycle.  A bucket reads its
        own ticks and the STALE_MAX minutes before it, so building it on that slice gives the whole-day rows."""
        done = self.chain_live["ts"].max() + self.td if len(self.chain_live) else None
        t = self.ticks
        if not len(t):
            return self.chain_live
        start = done if done is not None else t["fts"].min().floor(self.bucket)
        if start >= upto:
            return self.chain_live
        lo = start - pd.Timedelta(minutes=STALE_MAX) - self.td
        keep = (t["fts"] >= lo) & (t["fts"] < upto)
        anchors = t[t["fts"] < lo].sort_values("fts", kind="stable").groupby("symbol").tail(1)
        w = dict(raw, ticks_fo=pd.concat([anchors, t[keep]], ignore_index=True))
        new = Context(self.underlying, w, bucket=self.bucket, since=start, cut=upto,       # cut: the grid runs to the closed range's end
                      cache=dict(self.fixed, **self._shared)).get("chain_live")
        if new is not None and len(new):
            new = new[(new["ts"] >= start) & (new["ts"] < upto)]
            self.chain_live = pd.concat([self.chain_live, new], ignore_index=True) if len(self.chain_live) else new.reset_index(drop=True)
        return self.chain_live

    def _windows(self) -> dict:
        """Signals grouped by their lookback into today's options data (every context runs at the runner's bucket)."""
        groups: dict = {}
        for sid in self.ids:
            groups.setdefault(lookbacks.lookback(sid, self.td), []).append(sid)
        return groups

    def cycle(self, now: Optional[datetime] = None) -> pd.DataFrame:
        """Compute every live signal for the buckets closed since the last cycle.  Each signal sees today's option chain and option
        ticks only as far back as its declared lookback (signals/lookbacks.py) before the first new bucket; the chain, smile and ATM
        rows are built once per bucket and kept.  Returns the new rows (signal, ts, known_at, ...)."""
        t0 = _time.perf_counter()
        upto = self.closed_until()
        if upto is None or (self.emitted_to is not None and upto <= self.emitted_to):
            return pd.DataFrame()
        raw, opt_today = self._today_raw(upto)
        if self.fixed is None:
            self.fixed = self._fixed_providers(upto.normalize())
        if self.hist_chain is None:
            hist_opt = _last_sessions(self.history.get("opt_1m"), self.option_sessions)
            hc = Context(self.underlying, dict(self.history, opt_1m=hist_opt), cache=dict(self.fixed))
            self.hist_chain = hc.get("chain") if hist_opt is not None and len(hist_opt) else pd.DataFrame()
            self.hist_atm = hc.get("atm") if len(self.hist_chain) else pd.DataFrame()      # the previous session, for day-over-day changes
            if self.daily_signals is None:
                self.daily_signals = daily_inputs(self.underlying, self.history, self.ids)
            self.smile, self.atm = pd.DataFrame(), pd.DataFrame()
        ctx = Context(self.underlying, raw, bucket=self.bucket, snaps="all", cache=dict(self.fixed))
        # inputs that read only index, VIX and futures minutes and the contract table: built once per cycle, shared by every window
        self._shared = {k: ctx.get(k) for k in ("contract_table", "spot", "vix", "futures", "fut_front", "expiries", "eras")}
        tb = _time.perf_counter()
        if set(self.ids) <= CHAIN_FREE:                    # book and tape only: no chain, smile or tick chain to build
            chain, chain_live, atm_all = pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
        else:
            before = len(self.chain)
            chain = self._extend_chain(ctx, opt_today, upto)
            self._extend_surface(raw, chain.iloc[before:] if len(chain) else chain)
            atm_all = pd.concat([self.hist_atm, self.atm], ignore_index=True) if len(self.hist_atm) else self.atm
            chain_live = self._extend_chain_live(raw, upto)
            self._time("_shared: chain, smile, tick chain", _time.perf_counter() - tb)
        first_new = self.emitted_to if self.emitted_to is not None else upto.normalize()
        since = self.emitted_to
        out = []
        for lb, sids in self._windows().items():
            td = self.td
            lo = first_new - lb - td if self.windowed else pd.Timestamp.min       # the declared lookback before the first new bucket
            t = self.ticks
            keep = (t["fts"] >= lo) & (t["fts"] < upto)
            anchors = t[t["fts"] < lo].sort_values("fts", kind="stable").groupby("symbol").tail(1)   # each contract's last earlier update
            w = dict(raw)
            w["ticks_fo"] = pd.concat([anchors, t[keep]], ignore_index=True)
            w["opt_1m"] = raw["opt_1m"][pd.to_datetime(raw["opt_1m"]["ts"]) >= lo] if len(raw["opt_1m"]) else raw["opt_1m"]
            cw = chain[chain["ts"] >= lo] if len(chain) else chain
            if not len(chain_live):
                chain_live = pd.DataFrame(columns=["ts"])
            cache = dict(self.fixed, **self._shared, chain=cw, atm=atm_all)
            cache["chain_live"] = chain_live[chain_live["ts"] >= lo] if len(chain_live) else chain_live
            c = Context(self.underlying, w, bucket=self.bucket, snaps="all", since=since, signals=dict(self.daily_signals), cache=cache)
            for sid in sids:
                ts0 = _time.perf_counter()
                try:
                    df = c.compute(sid)
                    self._time(sid, _time.perf_counter() - ts0)
                except Exception:                                      # noqa: BLE001 -- one signal must not stop the others
                    log.exception("live %s %s failed", self.underlying, sid)
                    continue
                if df is None or not len(df) or "known_at" not in df.columns:
                    continue
                ka = pd.to_datetime(df["known_at"])
                sel = (ka <= upto) & ((ka > since) if since is not None else (ka >= upto.normalize()))
                if not sel.any():
                    continue
                part = df[sel].copy()
                if "signal" in part.columns:                       # a signal's own column of that name (noise_band) keeps its value
                    part = part.rename(columns={"signal": "signal_value"})
                part.insert(0, "signal", sid)
                base = self.baselines.get(sid)
                if base is not None and len(base):
                    at = normalise.bucket_ts(part, c.bucket)
                    if normalise.one_row_per_bucket(at):
                        part = normalise.apply_tod_z(part, base, normalise.numeric_cols(part), ts=at)
                part["bucket"] = c.bucket
                part["underlying"] = self.underlying
                out.append(part)
        self.emitted_to = upto
        self.cycles_run += 1
        rows = pd.concat(out, ignore_index=True) if out else pd.DataFrame()
        secs = _time.perf_counter() - t0
        self.stats.append(CycleStats(datetime.utcnow(), secs, 1, len(rows), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))
        return rows

    def _time(self, key: str, secs: float) -> None:
        self.timings[key] = self.timings.get(key, 0.0) + secs

    # ----------------------------------------------------------------------------------------- guardrail
    def check_budget(self, seconds: float, cadence_s: float) -> bool:
        """True when the runner should fall back to 1-minute cycles: OVERRUNS_BEFORE_FALLBACK cycles in a row longer than the cadence."""
        self.overruns = self.overruns + 1 if seconds > cadence_s else 0
        return self.overruns >= OVERRUNS_BEFORE_FALLBACK


def replay(underlying: str, history: dict, ticks: pd.DataFrame, bucket: str = "1min", step: Optional[str] = None,
           ids: Optional[list[str]] = None, baselines: Optional[dict] = None, volume_slot_daily: Optional[pd.DataFrame] = None,
           daily_signals: Optional[dict] = None) -> pd.DataFrame:
    """Run the live runner over a day's recorded ticks, `step` at a time (default: one bucket), and return every row it would have
    written.  The after-close job uses this for the live era; the tests compare it with the batch."""
    r = LiveRunner(underlying, history, bucket=bucket, ids=ids, baselines=baselines or {}, daily_signals=daily_signals)
    t = ticks.copy()
    if volume_slot_daily is not None:
        day = pd.to_datetime(t["fts"] if "fts" in t.columns else t["ts"]).min().normalize()
        r.fixed = r._fixed_providers(day, volume_slot_daily=volume_slot_daily)
    t["fts"] = pd.to_datetime(t["fts"] if "fts" in t.columns else t["ts"])
    t = t.sort_values("fts", kind="stable")
    stp = pd.Timedelta(step or bucket)
    out = []
    for _, g in t.groupby(t["fts"].dt.floor(stp), sort=True):
        r.ingest(g)
        rows = r.cycle()
        if len(rows):
            out.append(rows)
    # the session's last bucket closes at the end of the day
    if r.watermark is not None:
        r.watermark = r.watermark.floor(r.bucket) + r.td
        rows = r.cycle()
        if len(rows):
            out.append(rows)
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


# ---------------------------------------------------------------------------------------------- reading the day's tick files
class TickFiles:
    """New tick files of one day: the F&O segment (options, futures) and the equity segment (index, VIX).  Each file is read once; a
    file still being written is skipped until it is complete (the feed writes a temporary name and renames it)."""

    def __init__(self, lake: Path, day: date):
        from data_layer import tick_store
        self.folders = [tick_store.segment_folder(Path(lake), day, "fo"), tick_store.segment_folder(Path(lake), day, "eq"),
                        tick_store.legacy_folder(Path(lake), day)]
        self.seen: set[str] = set()

    def new(self) -> pd.DataFrame:
        parts = []
        for f in self.folders:
            if not f.is_dir():
                continue
            for p in sorted(f.glob("*.parquet")):
                if p.name in self.seen or p.name == "ticks.parquet":       # the compacted day file is written after the session
                    continue
                try:
                    parts.append(pd.read_parquet(p))
                except Exception:                                          # noqa: BLE001 -- half-written: try again next cycle
                    continue
                self.seen.add(p.name)
        return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def spread_baseline(files: list, window: int) -> pd.DataFrame:
    """spread_gate's baseline for the session after the stored ones in `files` (its per-contract rows, one file per session, oldest first):
    one row per 15-minute slot and moneyness band with the mean and std of the sessions' mean relative spread, as the batch computes them
    (signals.options.live.spread_z).  One session is read at a time and three columns of it: a second and 200 MB for 6.7 million rows."""
    import duckdb
    from signals.lakeio import load_threads
    from signals.options.live import MIN_BASE
    parts = []
    with duckdb.connect() as con:
        con.execute(f"SET threads={load_threads()}")
        con.execute("SET memory_limit='1GB'")
        for f in files[-window:]:
            try:
                parts.append(con.execute(
                    """SELECT (epoch_ns(ts) % 86400000000000) // 900000000000 AS q, least(8.0, round_even(abs(k) / 0.005, 0)) AS band, avg(rel_spread) AS m
                       FROM read_parquet(?) WHERE NOT isnan(k) AND NOT isnan(rel_spread) GROUP BY ALL""", [str(f)]).df())
            except duckdb.Error as exc:                     # one unreadable session must not keep an engine from starting
                log.warning("spread baseline: %s left out: %r", f, exc)
    if not parts:
        return pd.DataFrame()
    g = pd.concat(parts, ignore_index=True).groupby(["q", "band"])["m"].agg(["mean", "std", "count"]).reset_index()
    g = g[g["count"] >= MIN_BASE]
    return pd.DataFrame({"slot": pd.to_timedelta(g["q"].astype("int64") * 15, unit="min"), "band": g["band"].astype(float),
                         "base_mean": g["mean"], "base_std": g["std"]}).reset_index(drop=True)


def _own_columns(f: Path) -> list:
    """The columns of a stored day that hold a value, from the file's statistics: the live layers share one set of about 190 columns, of which a signal
    fills about ten."""
    import pyarrow.parquet as pq
    m = pq.read_metadata(f)
    groups = [m.row_group(i) for i in range(m.num_row_groups)]
    out = []
    for i, name in enumerate(m.schema.names):
        st = [(g.column(i).statistics, g.num_rows) for g in groups]
        if any(s is None or not s.has_null_count or s.null_count < n for s, n in st):
            out.append(name)
    return out


def load_baselines(store: Path, underlying: str, day: date, ids: Iterable[str], bucket: str = "1min",
                   window: int = normalise.WINDOW, lake: Optional[Path] = None) -> dict:
    """Time-of-day baselines per signal from the per-bucket history in the store (the last `window` sessions before `day`; a day the calendar
    of `lake`, default this machine's lake, lists as a holiday is no session).  spread_gate, a
    signal with a row per contract, has a baseline of its own kind (spread_baseline), which its operator reads."""
    from data_layer.market_calendar import holidays
    out, closed = {}, {str(d) for d in holidays(lake)}
    layer = f"intraday/bucket={ {'1s': '1s', '10s': '10s'}.get(bucket, '1m') }"
    for sid in ids:
        spec = REGISTRY[sid][0]
        base = Path(store) / "signals" / sid / f"v{spec.version}" / layer / f"underlying={underlying}"
        dated = ((f.parent.name.split("=", 1)[1], f) for f in base.glob("date=*/part.parquet"))
        files = sorted(f for d, f in dated if d < str(day) and d not in closed)[-window:]
        if sid == "spread_gate":
            b = spread_baseline(files, spec.params["window"])
            if len(b):
                out[sid] = b
            continue
        if len(files) < normalise.MIN_SESSIONS:
            continue
        # a signal with several rows per bucket (the per-contract ones, 285 MB a day at 1 s) has no baseline: its newest session's bucket starts say
        # so, and the full files of twenty sessions are not read for it (they would take gigabytes at every engine start)
        own = {f: _own_columns(f) for f in files}
        times = [c for c in ("ts", "known_at") if c in own[files[-1]]]
        if not times or not normalise.one_row_per_bucket(normalise.bucket_ts(pd.read_parquet(files[-1], columns=times), bucket)):
            continue
        h = pd.concat([pd.read_parquet(f, columns=[c for c in own[f] if not c.endswith("_tod_z")]) for f in files], ignore_index=True)
        h["ts"] = normalise.bucket_ts(h, bucket)
        out[sid] = normalise.baseline(h, normalise.numeric_cols(h), window)
    return out


def history_for(lake: Path, underlying: str, day: date) -> dict:
    """Everything before `day` the live signals look back at: index and VIX minutes for 400 days (realised-vol forecast, VIX regime),
    the last 5 sessions of option and future minutes (day-over-day changes), contracts, participant file, events, rates."""
    from signals.lakeio import load_raw, load_threads
    # no constituent minutes (the basket signals are research signals) and at most JARVIS_LOAD_THREADS cores for the read
    raw = load_raw(lake, underlying, day - timedelta(days=400), day - timedelta(days=1), option_from=day - timedelta(days=7), ticks=False,
                   stocks=False, threads=load_threads())
    return raw


def slot_volume_history(lake: Path, underlying: str, day: date, sessions: int = 20) -> pd.DataFrame:
    """volume_slot_daily for the `sessions` sessions before `day`, one session at a time, keeping only the aggregate (a session of
    option minutes is about 750,000 rows; twenty of them at once would not fit next to the collectors)."""
    from signals.lakeio import load_raw
    out, d, tried = [], day - timedelta(days=1), 0
    while len(out) < sessions and tried < sessions * 2:
        tried += 1
        if d.weekday() < 5:
            raw = load_raw(lake, underlying, d, d, option_from=d, ticks=False)
            if raw["opt_1m"] is not None and len(raw["opt_1m"]):
                v = Context(underlying, raw).get("volume_slot_daily")
                if len(v):
                    out.append(v)
            del raw
        d -= timedelta(days=1)
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame(columns=["date", "cp", "dteb", "band", "slot", "v5_mean"])


MAX_MB_DEFAULT = 12288      # address space, not RAM: DuckDB's startup load of 400 days of bars failed under 2048 (17 Nov 2026)


def cap_memory(env=None, var: str = "JARVIS_SIGNAL_LIVE_MAX_MB", default: int = MAX_MB_DEFAULT) -> int:
    """Limit this process's address space to the variable `var` (default JARVIS_SIGNAL_LIVE_MAX_MB, 2048 MB); returns the cap in MB."""
    mb = int((os.environ if env is None else env).get(var, default))
    resource.setrlimit(resource.RLIMIT_AS, (mb * 1024 * 1024, resource.getrlimit(resource.RLIMIT_AS)[1]))
    return mb


def day_ticks(lake: Path, day: date) -> Optional[pd.DataFrame]:
    """Every recorded tick of a day (both segments, the compacted day files included), or None."""
    files = TickFiles(lake, day)
    files.folders = [f.parent / f"date={day}" for f in files.folders]                  # all files, including the compacted day file
    parts = []
    for f in files.folders:
        if f.is_dir():
            parts += [pd.read_parquet(p) for p in sorted(f.glob("*.parquet"))]
    return pd.concat(parts, ignore_index=True) if parts else None


def replay_day(lake: Path, store: Path, underlying: str, day: date, bucket: str = "1min", ids: Optional[list[str]] = None) -> int:
    """After the close: replay the day's recorded ticks through the runner and write the per-bucket rows to the signal store, so the
    history of the live era is exactly what the runner computed (or would have).  Returns rows written."""
    from signals.framework import write_output
    ticks = day_ticks(lake, day)
    if ticks is None:
        return 0
    ids = ids or live_signal_ids()
    hist = history_for(lake, underlying, day)
    rows = replay(underlying, hist, ticks, bucket=bucket, step="5min", ids=ids, daily_signals=daily_inputs(underlying, hist, ids, store),
                  baselines=load_baselines(store, underlying, day, ids, bucket, lake=lake),
                  volume_slot_daily=slot_volume_history(lake, underlying, day))
    if rows.empty:
        return 0
    n = 0
    for sid, g in rows.groupby("signal"):
        spec = REGISTRY[sid][0]
        g = g.drop(columns=["signal"]).assign(underlying=underlying)
        if "ts" not in g.columns and "date" in g.columns:
            g["ts"] = pd.to_datetime(g["known_at"]) - pd.Timedelta(bucket)
        n += write_output(store, spec, g, layer=f"intraday/bucket={ {'1s': '1s', '10s': '10s'}.get(bucket, '1m') }")
    return n
