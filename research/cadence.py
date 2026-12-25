"""
Are 1-second signals worth it against 5, 10 and 60 seconds? (SCRUM-364; the design, agreed before any result was looked at, is the ticket.)

  python -m research cadence extract [--underlying NIFTY] [--days D,D]      ticks -> one file per session (research/cadence_tape.py)
  python -m research cadence check --what stored --underlying U --days D,D,D     the 1 s values against the signal store
  python -m research cadence check --what engine --underlying U --days D         the 10 s values against the engine run at 10 s (heavy)
  python -m research cadence check --what random                             random signals through the whole study: no cadence may win
  python -m research cadence check --what planted                            a signal with a known 1 s advantage: it must be found
  python -m research cadence status
  python -m research cadence run                                             once, and only after the four checks passed with this very code

Read-only on the lake and the store; it writes to <research dir>/cadence/ only.  Nothing here changes a cadence.

Per session one random moment in every 20 seconds, the same for every cadence.  At a moment each cadence offers the last value it had finished
computing.  Position: long above the top fifth of that signal's values at that cadence in the 5 to 20 sessions before, short below the bottom fifth,
else flat; an option is only ever bought.  Fill at the ask or the bid `delay` seconds after the decision, charges at today's rates for one lot.
Two delays decide, each on its own: 2 s (algorithmic) and 30 s (by hand); 1, 5 and 60 s are shown.

  same    net result per moment at eight horizons, faster less slower
  entry   per entry: both cadences take it -> the difference in entry price (same exit); only one takes it -> its whole net result at 120 minutes,
          for the faster one or against it.  A faster cadence enters more often and every entry pays charges, so a signal without an edge comes out
          below zero here: only a win counts for the rule, and the matched entries are also shown alone
  cost    how far the spread (or spread x thinness) shown at the moment is from the one met at the fill, slower less faster

One difference per session, the mean of the two indexes; intervals from resampling whole sessions, widened to hold for all 552 comparisons at once.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from research import cadence_tape as tape
from research.cadence_tape import NS, SessionData

UNDERLYINGS = ("NIFTY", "BANKNIFTY")
# frozen on 24 Dec 2026 with the owner's OK; 4 and 5 Nov (no index ticks) left out on 25 Dec with the owner's OK, before any result was opened.
# Also left out: 3 Nov (no message time), 10 and 24 Nov (holidays), 16 Nov (a gap of 250 minutes)
SESSIONS = tuple(date(2026, 11, d) for d in (6, 9, 11, 12, 13, 17, 18, 19, 20, 23, 25, 26, 27, 30)) + \
    tuple(date(2026, 12, d) for d in (1, 2, 3, 4, 7, 8, 9, 10, 11, 14, 15, 16, 17, 18, 21, 22, 23))
SEED = 364
CADENCES = tape.CADENCES
STEPS = ((1, 5), (5, 10), (10, 60))                          # faster against slower: these decide
EXTRA_STEPS = ((1, 10),)                                     # shown
MAIN_DELAYS = {2: "algorithmic", 30: "by hand"}
DELAYS = (1, 2, 5, 30, 60)
HORIZONS = (10, 30, 60, 300, 900, 3600, 7200, 10800)
FULL = 7200                                                  # the holding time of a trade only one cadence takes
MOMENT = 20                                                  # seconds
OPEN, FROM, LAST_ENTRY, CLOSE = (int(pd.Timedelta(x).value) for x in ("3h45min", "3h50min", "9h55min", "10h"))      # UTC
STALE = 300 * NS                                             # a value older than 5 minutes is no signal, at any cadence
QUOTE_STALE = 60 * NS                                        # no fill on a quote older than a minute
MIN_BEFORE, MAX_BEFORE = 5, 20                               # sessions the cut-offs come from
POOL = 8000                                                  # values a session gives to the cut-offs, evenly spread over its moments
DRAWS, LEVEL, POWER_Z = 4000, 0.95, 0.8416
CHECKS = ("stored", "engine", "random", "planted")

# (name, kind, column); the order fixes the comparisons
FUT = (("fut_ofi.ofi_norm", "ofi_norm"), ("mlofi_future.mlofi", "mlofi"), ("book_pressure.micro_rel (future)", "micro_rel"),
       ("depth_features.depth_imb (future)", "depth_imb"), ("signed_flow.delta_flow", "delta_flow"), ("trade_size_flow.fut_21_plus", "fut_21_plus"),
       ("opening_flow.net_open_buy_calls-puts", "net_open"))
OPT = (("book_pressure.micro_rel (option)", "micro_rel"), ("depth_features.depth_imb (option)", "depth_imb"), ("fair_value_gap.buy_edge", "buy_edge"))
COST = (("spread_gate.rel_spread", "rel_spread"), ("illiquidity.illiq", "illiq"))
NEEDS_BOOK = {"mlofi_future.mlofi", "depth_features.depth_imb (future)", "depth_features.depth_imb (option)"}
TRADED = tuple(n for n, _ in FUT + OPT)


class Refused(ValueError):
    pass


# ---------------------------------------------------------------------------------------------- values, prices, charges at a moment
def offered(t: np.ndarray, v: np.ndarray, at: np.ndarray) -> np.ndarray:
    """The last value known at each moment; NaN when there is none or it is older than STALE."""
    if not len(t):
        return np.full(len(at), np.nan)
    i = np.searchsorted(t, at, side="right") - 1
    j = np.maximum(i, 0)
    return np.where((i >= 0) & (at - t[j] <= STALE), v[j], np.nan)


def quote(q: tape.Quotes, at: np.ndarray):
    """(bid, ask) in force at each moment; NaN when the last valid quote is older than QUOTE_STALE."""
    if not len(q.t):
        return (np.full(len(at), np.nan),) * 2
    i = np.searchsorted(q.t, at, side="right") - 1
    j = np.maximum(i, 0)
    ok = (i >= 0) & (at - q.t[j] <= QUOTE_STALE)
    return np.where(ok, q.bid[j], np.nan), np.where(ok, q.ask[j], np.nan)


def charges(kind: str, side: int, price: np.ndarray, qty: float, broker: str = "upstox") -> np.ndarray:
    """trading.costs.fill_cost(...).total for an array of prices."""
    from trading import costs as c
    value = np.abs(price * qty)
    flat, pct = c.BROKERS[broker][kind]
    brk = np.minimum(flat, value * pct) if pct is not None else np.full(np.shape(value), flat)
    exchange, sebi = value * c.EXCHANGE[kind], value * c.SEBI_FEE
    tax = value * (c.STAMP[kind] if side > 0 else c.STT[f"{kind}_sell"])
    return brk + exchange + sebi + tax + c.GST * (brk + exchange + sebi)


def net(q: tape.Quotes, kind: str, side: int, t_in: np.ndarray, t_out: np.ndarray, lot: float) -> np.ndarray:
    """Net result of one lot in basis points of the entry mid (an option's premium, the future's price)."""
    b0, a0 = quote(q, t_in)
    b1, a1 = quote(q, t_out)
    p_in, p_out = (a0, b1) if side > 0 else (b0, a1)
    cost = charges(kind, side, p_in, lot) + charges(kind, -side, p_out, lot)
    with np.errstate(divide="ignore", invalid="ignore"):
        return 1e4 * (side * (p_out - p_in) * lot - cost) / ((a0 + b0) / 2 * lot)


def moments(s: SessionData) -> np.ndarray:
    """One random moment in every 20 seconds, from 5 minutes after the open; the seed is the study's, the day's and the index's."""
    day = pd.Timestamp(s.day).value
    start = np.arange(day + FROM, day + CLOSE - MOMENT * NS + 1, MOMENT * NS)
    rng = np.random.default_rng([SEED, s.day.toordinal(), UNDERLYINGS.index(s.underlying)])
    return start + rng.integers(0, MOMENT * NS, len(start))


def in_money(s: SessionData, at: np.ndarray, k: int) -> np.ndarray:
    """Is contract k within 1 % of the index at each moment?"""
    i = np.searchsorted(s.spot_t, at, side="right") - 1
    with np.errstate(invalid="ignore"):
        return (i >= 0) & (np.abs(s.strike[k] / s.spot[np.maximum(i, 0)] - 1) <= tape.MONEYNESS)


# ---------------------------------------------------------------------------------------------- cut-offs from earlier sessions
class CutOffs:
    """The top and bottom fifth of each (signal, cadence), from the 5 to 20 sessions of the same underlying before this one."""

    def __init__(self):
        self.past: dict = {}

    def of(self, key):
        """(low, high), or None before MIN_BEFORE sessions."""
        p = self.past.get(key, [])
        if len(p) < MIN_BEFORE:
            return None
        lo, hi = np.quantile(np.concatenate(p[-MAX_BEFORE:]), [0.2, 0.8])
        return float(lo), float(hi)

    def add(self, key, values: np.ndarray) -> None:
        v = values[~np.isnan(values)]
        if len(v):
            v = v[np.linspace(0, len(v) - 1, min(len(v), POOL)).astype(int)].astype(np.float32)
            self.past.setdefault(key, []).append(v)
            del self.past[key][:-MAX_BEFORE]


def side_of(v: np.ndarray, cut: tuple, buy_only: bool) -> np.ndarray:
    """+1 above the top fifth, -1 below the bottom fifth, else 0 (an empty value is 0)."""
    with np.errstate(invalid="ignore"):
        up, down = v > cut[1], v < cut[0]
    return up.astype(int) - (0 if buy_only else down.astype(int))


# ---------------------------------------------------------------------------------------------- one session
def entries(fast: tuple, slow: tuple, cuts: tuple, seconds: int, side: int, t0: int, t1: int, buy_only: bool):
    """The entries of a faster and a slower cadence into one side, matched on the slower one's buckets.

    In each bucket of the slower cadence: it enters when its value moves into the fifth at the bucket's end; the faster one enters at the first time
    its value moves into the fifth within the bucket, unless the slower one already was in (both then hold the trade).
    Returns (time the faster enters or -1, time the slower enters or -1), one row per bucket where either does."""
    td = seconds * NS
    grid = np.arange(t0, t1 + 1, td)
    st = side_of(offered(*slow, grid), cuts[1], buy_only) == side
    now, before = st[1:], st[:-1]
    tf, vf = fast
    out_f = np.full(len(grid) - 1, -1, dtype=np.int64)
    if len(tf):
        sf = side_of(vf, cuts[0], buy_only) == side
        fresh = np.r_[True, np.diff(tf) > STALE]
        enter = sf & (fresh | ~np.r_[False, sf[:-1]]) & (tf > t0) & (tf <= grid[-1])
        te = tf[enter]
        j, first = np.unique((te - t0 - 1) // td, return_index=True)
        out_f[j] = te[first]
    out_f[before] = -1
    out_s = np.where(now & ~before, grid[1:], -1)
    any_ = (out_f >= 0) | (out_s >= 0)
    return out_f[any_], out_s[any_]


def entry_gain(q, kind: str, side: int, tf: np.ndarray, ts: np.ndarray, delay: int, lot: float, close: int):
    """Per entry the gain of the faster cadence over the slower in bp, and how many entries both, only the faster, only the slower take."""
    d = delay * NS
    both, only_f, only_s = (tf >= 0) & (ts >= 0), (tf >= 0) & (ts < 0), (tf < 0) & (ts >= 0)
    g = np.full(len(tf), np.nan)
    if both.any():
        (bf, af), (bs, as_) = quote(q, tf[both] + d), quote(q, ts[both] + d)
        pf, ps = (af, as_) if side > 0 else (bf, bs)
        g[both] = 1e4 * side * (ps - pf) / ((af + bf) / 2)
    for m, t, sign in ((only_f, tf, 1), (only_s, ts, -1)):
        if m.any():
            t_in = t[m] + d
            g[m] = sign * net(q, kind, side, t_in, np.minimum(t_in + FULL * NS, close), lot)
    ok = ~np.isnan(g)
    return g[ok], np.array([(both & ok).sum(), (only_f & ok).sum(), (only_s & ok).sum()]), float(g[both & ok].sum())


class Study:
    """Feed it the sessions of one underlying in date order; it keeps one row of numbers per session, never a price or a value."""

    def __init__(self):
        self.cut = CutOffs()
        self.rows: list = []

    def add(self, s: SessionData, change=None) -> None:
        """`change(kind, column, contract, cadence, known_at, values) -> values` replaces the signals (the random and planted checks)."""
        change = change or (lambda kind, col, k, c, t, v: v)
        day = pd.Timestamp(s.day).value
        at, close = moments(s), day + CLOSE
        r = {"day": str(s.day), "underlying": s.underlying, "same": {}, "own": {}, "entry": {}, "matched": {}, "trades": {}, "cost": {}}
        # the front future
        q, lot = s.quotes[0], float(s.lot[0])
        prices = {(d, h): _both_sides(q, "fut", at, d, h, lot, close) for d in DELAYS for h in HORIZONS}
        for name, col in FUT:
            if col not in s.fut[CADENCES[0]] or (name in NEEDS_BOOK and not s.has_book):
                continue
            rows = {c: (s.fut[c][col][0], change("fut", col, 0, c, *s.fut[c][col])) for c in CADENCES}
            vals = {c: offered(*rows[c], at) for c in CADENCES}
            cuts = {c: self.cut.of((name, c)) for c in CADENCES}
            for c in CADENCES:
                self.cut.add((name, c), vals[c])
            if any(x is None for x in cuts.values()):
                continue
            pos = {c: side_of(vals[c], cuts[c], False) for c in CADENCES}
            for (d, h), (up, down, ok) in prices.items():
                if ok.any():
                    r["same"][name, d, h] = [float(np.where(pos[c] > 0, up, np.where(pos[c] < 0, down, 0.0))[ok].mean()) for c in CADENCES]
            self._entries(r, name, [(q, "fut", lot, rows, None)], cuts, (1, -1), day, close)
        self._options(r, s, at, day, close, change)
        self.rows.append(r)

    def _options(self, r: dict, s: SessionData, at: np.ndarray, day: int, close: int, change) -> None:
        n = len(s.symbols)
        inside = [in_money(s, at, k) for k in range(n)]
        use = [k for k in range(1, n) if inside[k].any() and len(s.quotes[k].t)]
        if not use:
            return
        where = np.concatenate([np.full(int(inside[k].sum()), i) for i, k in enumerate(use)])
        up = {}
        for d in DELAYS:
            for h in HORIZONS:
                x = np.concatenate([_long(s.quotes[k], at[inside[k]], d, h, float(s.lot[k]), close) for k in use])
                up[d, h] = (x, ~np.isnan(x))
        for name, col in OPT:
            if name in NEEDS_BOOK and not s.has_book:
                continue
            rows = {k: {c: _changed(s, change, col, k, c) for c in CADENCES} for k in use}
            vals = {c: np.concatenate([offered(*rows[k][c], at[inside[k]]) for k in use]) for c in CADENCES}
            cuts = {c: self.cut.of((name, c)) for c in CADENCES}
            by_time = np.argsort(np.concatenate([at[inside[k]] for k in use]), kind="stable")          # the pool spreads over the day, not over contracts
            for c in CADENCES:
                self.cut.add((name, c), vals[c][by_time])
            if any(x is None for x in cuts.values()):
                continue
            pos = {c: side_of(vals[c], cuts[c], True) for c in CADENCES}
            for (d, h), (x, ok) in up.items():
                if ok.any():
                    r["same"][name, d, h] = [float(np.where(pos[c] > 0, x, 0.0)[ok].mean()) for c in CADENCES]
            legs = [(s.quotes[k], "opt", float(s.lot[k]), rows[k], (s, k)) for k in use]
            self._entries(r, name, legs, cuts, (1,), day, close)
        for name, col in COST:
            shown = {c: np.concatenate([offered(*_changed(s, change, col, k, c), at[inside[k]]) for k in use]) for c in CADENCES}
            for d in DELAYS:
                met = np.concatenate([_met(s, col, k, at[inside[k]] + d * NS) for k in use])
                miss = np.array([np.abs(shown[c] - met) for c in CADENCES])
                ok = ~np.isnan(miss).any(axis=0)
                if ok.any():
                    r["cost"][name, d] = [float(x) for x in 1e4 * miss[:, ok].mean(axis=1)]
        r["contracts"] = int(len(np.unique(where)))

    @staticmethod
    def _entries(r: dict, name: str, legs: list, cuts: dict, sides: tuple, day: int, close: int) -> None:
        for a, b in STEPS + EXTRA_STEPS:
            total, matched = {d: 0.0 for d in DELAYS}, {d: 0.0 for d in DELAYS}
            count = {d: np.zeros(3, dtype=int) for d in DELAYS}
            for q, kind, lot, rows, member in legs:
                for side in sides:
                    tf, ts = entries(rows[a], rows[b], (cuts[a], cuts[b]), b, side, day + FROM, day + LAST_ENTRY, kind == "opt")
                    if member is not None and len(tf):                       # both sides judged at one moment: the start of the slower bucket
                        t = np.where(ts >= 0, ts, tf)
                        ok = in_money(member[0], (t - 1) // (b * NS) * (b * NS), member[1])
                        tf, ts = tf[ok], ts[ok]
                    if not len(tf):
                        continue
                    for d in DELAYS:
                        g, k, both = entry_gain(q, kind, side, tf, ts, d, lot, close)
                        total[d] += float(g.sum())
                        matched[d] += both
                        count[d] += k
            for d in DELAYS:
                if count[d].sum():
                    r["entry"][name, d, a, b] = total[d] / int(count[d].sum())
                    r["trades"][name, d, a, b] = count[d].tolist()
                if count[d][0]:
                    r["matched"][name, d, a, b] = matched[d] / int(count[d][0])


def _changed(s: SessionData, change, col: str, k: int, c: int) -> tuple:
    t, v = s.rows(c, col, k)
    return t, change("opt", col, k, c, t, v)


def _long(q, at, d, h, lot, close, kind="opt", side=1) -> np.ndarray:
    t_in = at + d * NS
    t_out = t_in + h * NS
    return np.where(t_out <= close, net(q, kind, side, t_in, t_out, lot), np.nan)


def _both_sides(q, kind, at, d, h, lot, close):
    up, down = _long(q, at, d, h, lot, close, kind), _long(q, at, d, h, lot, close, kind, -1)
    return up, down, ~np.isnan(up) & ~np.isnan(down)


def _met(s: SessionData, col: str, k: int, at: np.ndarray) -> np.ndarray:
    """The relative spread, or the spread x thinness, of the quote in force at each moment."""
    q = s.quotes[k]
    b, a = quote(q, at)
    with np.errstate(divide="ignore", invalid="ignore"):
        rel = (a - b) / ((a + b) / 2)
        if col == "rel_spread":
            return rel
        j = np.maximum(np.searchsorted(q.t, at, side="right") - 1, 0)
        touch = np.minimum(q.bid_qty[j], q.ask_qty[j]) / s.lot[k]
        return rel * np.maximum(1.0, tape.TOUCH_REF / np.where(touch == 0, np.nan, touch))


# ---------------------------------------------------------------------------------------------- the comparisons and their intervals
def comparisons(delays=tuple(MAIN_DELAYS), steps=STEPS) -> list:
    """(measure, signal, delay, faster, slower, horizon or None): 276 at each main delay."""
    out = []
    for d in delays:
        for a, b in steps:
            out += [("same", n, d, a, b, h) for n in TRADED for h in HORIZONS]
            out += [("entry", n, d, a, b, None) for n in TRADED]
            out += [("cost", n, d, a, b, None) for n, _ in COST]
    return out


def difference(r: dict, cmp: tuple) -> float:
    """What the faster cadence gained over the slower in this session (above zero: the faster is better)."""
    m, n, d, a, b, h = cmp
    i, j = CADENCES.index(a), CADENCES.index(b)
    if m == "same":
        x = r["same"].get((n, d, h))
        return x[i] - x[j] if x else np.nan
    if m == "entry":
        return r["entry"].get((n, d, a, b), np.nan)
    x = r["cost"].get((n, d))
    return x[j] - x[i] if x else np.nan


def table(rows: list, cmps: list) -> np.ndarray:
    """[index, session, comparison]; both indexes on the same session order."""
    days = sorted({r["day"] for r in rows})
    out = np.full((len(UNDERLYINGS), len(days), len(cmps)), np.nan)
    for r in rows:
        out[UNDERLYINGS.index(r["underlying"]), days.index(r["day"])] = [difference(r, c) for c in cmps]
    return out


def simultaneous(x: np.ndarray, draws: int = DRAWS, seed: int = SEED, level: float = LEVEL):
    """(mean, standard error, critical value) of the columns of `x` [session, comparison], the critical value holding for all columns at once: the
    `level` quantile, over resampled sessions, of the largest |mean* - mean| / se* of any column."""
    ok = ~np.isnan(x)
    n = ok.sum(axis=0)
    v = np.where(ok, x, 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        mean = np.where(n > 1, v.sum(axis=0) / n, np.nan)
        dev = np.where(ok, x - mean, 0.0)
        se = np.where(n > 1, np.sqrt((dev ** 2).sum(axis=0) / (n - 1) / n), np.nan)
    live = (n >= MIN_BEFORE) & (se > 0)
    if not live.any():
        return mean, se, np.nan
    rng = np.random.default_rng(seed)
    w = rng.multinomial(len(x), np.full(len(x), 1 / len(x)), size=draws).astype(float)
    o, z = ok[:, live].astype(float), dev[:, live]
    m = w @ o
    with np.errstate(divide="ignore", invalid="ignore"):
        shift = (w @ z) / m                                                        # mean* - mean
        var = (w @ z ** 2) / m - shift ** 2
        t = np.abs(shift) / np.sqrt(var / (m - 1))
    t[(m < 3) | ~(var > 1e-6 * se[live] ** 2)] = 0.0                                 # a draw of one session over and over says nothing
    return mean, se, float(np.quantile(t.max(axis=1), level))


def judge(rows: list, draws: int = DRAWS) -> list:
    """One line per main comparison: the gain, its widened interval, and whether the three conditions of the rule hold."""
    cmps = comparisons()
    x = table(rows, cmps)
    both = x.mean(axis=0)                                                           # a session counts when both indexes have it
    mean, se, crit = simultaneous(both, draws)
    out = []
    with np.errstate(invalid="ignore"):
        for i, c in enumerate(cmps):
            y = both[:, i]
            got = np.flatnonzero(~np.isnan(y))
            line = dict(zip(("measure", "signal", "delay", "faster", "slower", "horizon"), c))
            if len(got) < MIN_BEFORE:
                out.append({**line, "sessions": len(got), "verdict": "not enough sessions"})
                continue
            half = len(got) // 2
            per = [float(np.nanmean(x[u, got, i])) for u in range(len(UNDERLYINGS))]
            parts = [float(y[got[:half]].mean()), float(y[got[half:]].mean())]
            lo, hi = float(mean[i] - crit * se[i]), float(mean[i] + crit * se[i])
            keep = bool(lo > 0 and min(per) > 0 and min(parts) > 0)
            verdict = "faster is better" if keep else "slower is better" if hi < 0 else "above zero, not in every half or index" if lo > 0 else \
                "the same" if se[i] == 0 else "no difference found"
            out.append({**line, "sessions": len(got), "gain_bp": float(mean[i]), "low": lo, "high": hi, "per_index": per, "halves": parts,
                        "smallest_detectable_bp": float((crit + POWER_Z) * se[i]), "verdict": verdict})
    return out


def verdicts(lines: list) -> list:
    """Per signal, main delay and step: keep the faster cadence, or not, on which measures, and which ones speak against it."""
    out = []
    for d, who in MAIN_DELAYS.items():
        for n in (*TRADED, *(c for c, _ in COST)):
            for a, b in STEPS:
                mine = [x for x in lines if (x["signal"], x["delay"], x["faster"], x["slower"]) == (n, d, a, b)]
                wins = [x for x in mine if x["verdict"] == "faster is better"]
                loses = [x for x in mine if x["verdict"] == "slower is better"]
                names = lambda v: [f"{x['measure']}{'' if x['horizon'] is None else ' ' + str(x['horizon']) + ' s'}" for x in v]
                call = "keep the faster" if wins else "slower is better" if loses else "no difference found"
                out.append({"signal": n, "delay": d, "for": who, "faster": a, "slower": b, "verdict": call, "on": names(wins), "against": names(loses)})
    return out


def secondary(rows: list) -> dict:
    """Shown, deciding nothing: each cadence's own net result, the other delays, 1 s against 10 s, the entries counted, and the gain on the entries both
    cadences take (the price of waiting alone, without the charges of the extra entries)."""
    mean = lambda v: [round(float(x), 4) for x in np.mean(v, axis=0)]
    own = [{"signal": n, "delay": d, "horizon": h, "net_bp_per_moment": dict(zip(map(str, CADENCES), mean(v)))}
           for n in TRADED for d in DELAYS for h in HORIZONS if (v := [r["same"][n, d, h] for r in rows if (n, d, h) in r["same"]])]
    cmps = comparisons(DELAYS, STEPS + EXTRA_STEPS)
    x = table(rows, cmps).mean(axis=0)
    main = set(comparisons())
    others = []
    for i, c in enumerate(cmps):
        y = x[~np.isnan(x[:, i]), i]
        if c not in main and len(y) >= MIN_BEFORE:
            others.append({**dict(zip(("measure", "signal", "delay", "faster", "slower", "horizon"), c)), "gain_bp": float(y.mean()),
                           "standard_error": float(y.std(ddof=1) / len(y) ** 0.5)})
    trades = [{"signal": n, "delay": d, "faster": a, "slower": b, "both": int(k[0]), "only_faster": int(k[1]), "only_slower": int(k[2])}
              for n in TRADED for d in MAIN_DELAYS for a, b in STEPS + EXTRA_STEPS
              if (v := [r["trades"][n, d, a, b] for r in rows if (n, d, a, b) in r["trades"]]) for k in [np.sum(v, axis=0)]]
    for t in trades:
        k = t["signal"], t["delay"], t["faster"], t["slower"]
        per = pd.DataFrame([(r["day"], r["matched"][k]) for r in rows if k in r["matched"]], columns=["day", "g"]).groupby("day")["g"].mean()
        t["matched_gain_bp"], t["matched_standard_error"] = (float(per.mean()), float(per.std(ddof=1) / len(per) ** 0.5)) if len(per) > 1 else (None, None)
    return {"own_result": own, "other_comparisons": others, "entries": trades}


# ---------------------------------------------------------------------------------------------- signals that know nothing, and one that knows
def random_values(seed: int, s: SessionData, plant: tuple = ()):
    """Replaces every signal by a random walk around zero that forgets in about 5 minutes, sampled where the real rows are, so nothing real is read.
    `plant`: columns given the move from 2 to 12 seconds ahead instead: news a 1 s cadence passes on in time and a slower one does not."""
    tag = zlib_id(f"{s.underlying}{s.day}")
    day = pd.Timestamp(s.day).value
    cache: dict = {}

    def path(kind, col, k):
        if (kind, col, k) not in cache:
            rng = np.random.default_rng([seed, tag, zlib_id(f"{kind}{col}"), k])
            n = int((CLOSE - OPEN) // NS) + 1801
            grid = day + OPEN - 900 * NS + np.arange(n) * NS
            if (kind, col) in plant:
                m = [np.nan_to_num(sum(quote(s.quotes[k], grid + x * NS)) / 2) for x in (2, 12)]
                cache[kind, col, k] = grid, np.where((m[0] > 0) & (m[1] > 0), m[1] / np.maximum(m[0], 1e-9) - 1, 0.0) + rng.normal(0, 1e-7, n)
            else:
                cache[kind, col, k] = grid, _forgetful(rng.normal(size=n), 300.0)
        return cache[kind, col, k]

    def change(kind, col, k, c, t, v):
        grid, x = path(kind, col, k)
        return x[np.clip((t - grid[0]) // NS, 0, len(x) - 1)]
    return change


def zlib_id(text: str) -> int:
    import zlib
    return zlib.crc32(text.encode())


def _forgetful(e: np.ndarray, seconds: float) -> np.ndarray:
    """x[i] = a x[i-1] + e[i] with memory `seconds`, in blocks of numpy (a cumulative sum of e / a^i, restarted before it overflows)."""
    a = np.exp(-1.0 / seconds)
    out, last, step = np.empty(len(e)), 0.0, 2000
    for i in range(0, len(e), step):
        b = e[i:i + step]
        p = a ** np.arange(1, len(b) + 1)
        out[i:i + step] = p * (last + np.cumsum(b / p))
        last = out[i + len(b) - 1]
    return out


# ---------------------------------------------------------------------------------------------- files, locks, commands
def folder() -> Path:
    from research.tools import research_dir
    return research_dir() / "cadence"


def _sha(*names: str) -> str:
    h = hashlib.sha256()
    for n in names:
        h.update((Path(__file__).parent / n).read_bytes())
    return h.hexdigest()[:16]


def tape_stamp() -> str:
    """The code the session files were made with."""
    return _sha("cadence_tape.py")


def study_stamp() -> str:
    """The code a check vouches for: a changed line asks for the checks again."""
    return _sha("cadence.py", "cadence_tape.py")


def session_file(underlying: str, day: date) -> Path:
    return folder() / "sessions" / f"{underlying}_{day}.npz"


def _missing() -> list:
    stamp = tape_stamp()
    return [f"{u} {d}" for d in SESSIONS for u in UNDERLYINGS if not (f := session_file(u, d)).exists() or tape.stamp_of(f) != stamp]


def _days(text: str | None) -> list:
    days = [date.fromisoformat(x.strip()) for x in text.split(",") if x.strip()] if text else list(SESSIONS)
    from backtester import testset
    for d in days:
        testset.check(d, d)                                                       # the sealed test set is refused before anything else
        if d not in SESSIONS:
            raise Refused(f"{d} is not one of the study's {len(SESSIONS)} sessions (frozen on 25 Dec 2026)")
    return days


def extract(lake, underlyings, days, log=print) -> dict:
    """One file per session.  Reads a session at a time; a file made by this very code is kept."""
    from signals.lakeio import read_contracts, read_rates
    done, kept, stamp = [], 0, tape_stamp()
    rates = read_rates(Path(lake))
    for u in underlyings:
        contracts = read_contracts(Path(lake), u)
        for d in days:
            f = session_file(u, d)
            if f.exists() and tape.stamp_of(f) == stamp:
                kept += 1
                continue
            t0 = datetime.now()
            s = tape.session(lake, u, d, contracts=contracts, rates=rates)
            tape.save(s, f, stamp)
            done.append({"session": f"{u} {d}", "options": len(s.symbols) - 1, "five_levels": s.has_book, "seconds": round((datetime.now() - t0).total_seconds()),
                         "mb": round(f.stat().st_size / 2 ** 20, 1)})
            log(f"cadence extract: {done[-1]}")
    return {"made": done, "kept": kept, "missing": len(_missing())}


def _read_checks() -> dict:
    f = folder() / "checks.json"
    return json.loads(f.read_text()) if f.exists() else {}


def _write(name: str, doc: dict) -> None:
    f = folder() / name
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1, default=str))
    tmp.replace(f)


def _record(what: str, out: dict) -> dict:
    out = {**out, "code": study_stamp(), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    c = _read_checks()
    if what in ("stored", "engine"):                                               # several sessions, each its own line
        old = c.get(what, {})
        out["sessions"] = {**(old.get("sessions", {}) if old.get("code") == out["code"] else {}), **out["sessions"]}
        need = {"stored": 3, "engine": 1}[what]                                    # design: 3 sessions per index; 2 sessions, one of each index
        per = {u: sum(k.startswith(u + " ") and v["passed"] for k, v in out["sessions"].items()) for u in UNDERLYINGS}
        out["passed"] = min(per.values()) >= need and all(v["passed"] for v in out["sessions"].values())
    c[what] = out
    _write("checks.json", c)
    return out


# ---- check 1 and 2: the values
SOURCES = {("fut", "ofi_norm"): ("fut_ofi", "ofi_norm"), ("fut", "mlofi"): ("mlofi_future", "mlofi"), ("fut", "micro_rel"): ("book_pressure", "micro_rel"),
           ("fut", "depth_imb"): ("depth_features", "depth_imb"), ("fut", "delta_flow"): ("signed_flow", "delta_flow"),
           ("fut", "fut_21_plus"): ("trade_size_flow", "fut_21_plus"), ("fut", "net_open"): ("opening_flow", None),
           ("opt", "micro_rel"): ("book_pressure", "micro_rel"), ("opt", "depth_imb"): ("depth_features", "depth_imb"),
           ("opt", "buy_edge"): ("fair_value_gap", "buy_edge"), ("opt", "rel_spread"): ("spread_gate", "rel_spread"), ("opt", "illiq"): ("illiquidity", "illiq")}
SIGNAL_IDS = tuple(sorted({s for s, _ in SOURCES.values()}))
AGREE = 0.99                                                 # set before the first comparison: rows on both sides, and equal values among them


def agreement(s: SessionData, cadence: int, frames: dict, edge: str = "") -> dict:
    """Our rows against `frames` (signal id -> rows of the store or of the engine), column by column.  `edge` "_v2": fair_value_gap by the formula of
    version 2, for rows stored before SCRUM-367."""
    out = {}
    for (kind, col), (sid, name) in SOURCES.items():
        df = frames.get(sid)
        if kind == "fut" and col not in s.fut[cadence] or col == "depth_imb" and not s.has_book:
            continue
        if df is None or not len(df):
            out[f"{sid}.{name or 'net_open'} ({kind})"] = {"ours": None, "theirs": 0, "passed": False}
            continue
        if name is None:
            val = (df["net_open_buy_calls"] - df["net_open_buy_puts"]).to_numpy(dtype=float)
        else:
            val = df[name].to_numpy(dtype=float)
        known = pd.to_datetime(df["known_at"]).to_numpy(dtype="datetime64[ns]").astype(np.int64)
        theirs = pd.DataFrame({"known": known, "theirs": val, "symbol": df["symbol"].astype(str).to_numpy() if "symbol" in df.columns else s.symbols[0]})
        if kind == "fut":
            t, v = s.fut[cadence][col]
            ours = pd.DataFrame({"known": t, "ours": v, "symbol": s.symbols[0]})
            theirs = theirs[theirs["symbol"] == s.symbols[0]]
        else:
            o = s.opt[cadence]
            ours = pd.DataFrame({"known": o["known_at"], "ours": o[col + edge if col == "buy_edge" else col], "symbol": np.array(s.symbols, dtype=object)[o["code"]]})
            if col == "buy_edge":
                ours = ours[o["edge_row" + edge]]
            theirs = theirs[theirs["symbol"].isin(s.symbols[1:])]
        m = ours.merge(theirs, on=["known", "symbol"], how="outer", indicator=True)
        x = m[m["_merge"] == "both"]
        a, b = x["ours"].to_numpy(dtype=float), x["theirs"].to_numpy(dtype=float)
        same = np.isclose(a, b, rtol=1e-4, atol=1e-6) | (np.isnan(a) & np.isnan(b))       # our files keep 7 digits
        rows, equal = len(x) / max(len(m), 1), float(same.mean()) if len(x) else 0.0
        out[f"{sid}.{name or 'net_open'} ({kind})"] = {"ours": len(ours), "theirs": len(theirs), "rows_on_both": round(rows, 5), "equal": round(equal, 5),
                                                      "passed": rows >= AGREE and equal >= AGREE}
    return out


def _loaded(u: str, d: date) -> SessionData:
    f = session_file(u, d)
    if not f.exists() or tape.stamp_of(f) != tape_stamp():
        raise Refused(f"{u} {d}: no session file made by this code; run `cadence extract --underlying {u} --days {d}` first")
    return tape.load(f)


def stored_rows(store, underlying: str, day: date, symbols: list) -> dict:
    """The 1 s rows of the store for one session, the study's contracts only.  fair_value_gap: version 2, what the study's sessions were stored as."""
    import pyarrow.parquet as pq
    from backtester.data import _layer_files, _version_dir
    out = {}
    for sid in SIGNAL_IDS:
        v = Path(store) / "signals" / sid / "v2" if sid == "fair_value_gap" else _version_dir(Path(store), sid)
        f = _layer_files(v, "intraday/bucket=1s", underlying, day, day).get(day) if v is not None else None
        if f is None:
            continue
        schema = pq.read_schema(f)                                                 # one row a second (fut_ofi, signed_flow, ...): the symbol column is empty
        names = [n for n in schema.names if n != "symbol" or str(schema.field(n).type) != "null"]
        want = [c for c in ("known_at", "symbol", "net_open_buy_calls", "net_open_buy_puts", *(n for s, n in SOURCES.values() if s == sid and n)) if c in names]
        out[sid] = pd.read_parquet(f, columns=sorted(set(want)), filters=[("symbol", "in", symbols)] if "symbol" in names else None)
    return out


def engine_rows(lake, underlying: str, day: date, cadence: str, symbols: list, window=pd.Timedelta(minutes=30)) -> dict:
    """The study's signals from the live engine itself, run over the session at `cadence`, in memory (nothing is written)."""
    from signals.engine import core
    from signals.live_runner import history_for
    d = pd.Timestamp(day)
    eng = core.OperatorEngine(underlying, history_for(Path(lake), underlying, day), {s: cadence for s in SIGNAL_IDS}, d, fallback=False)
    parts: dict = {s: [] for s in SIGNAL_IDS}

    def keep(rows):
        if rows is None or not len(rows):
            return
        for sid, g in rows.groupby("signal"):
            g = g.dropna(axis=1, how="all")
            if "symbol" in g.columns:
                g = g[g["symbol"].isin(symbols)]
            want = {"known_at", "symbol", "net_open_buy_calls", "net_open_buy_puts", *(n for s, n in SOURCES.values() if s == sid and n)}
            parts[sid].append(g[[c for c in g.columns if c in want]].copy())
    t = d + core.SESSION_WINDOW_UTC[0]
    while t < d + core.SESSION_WINDOW_UTC[1]:
        w = core.read_tick_window(lake, d, underlying, t, t + window)
        if len(w):
            w["fts"] = pd.to_datetime(w["fts"])
            for _, part in w.groupby(w["fts"].dt.floor("5min"), sort=True):
                keep(eng.on_ticks(part))
        t += window
    keep(eng.finish())
    out = {s: pd.concat(p, ignore_index=True) for s, p in parts.items() if p}
    if "opening_flow" in out:
        out["opening_flow"] = out["opening_flow"].fillna(0.0)
    return out


def check_values(what: str, lake, store, underlying: str, days: list) -> dict:
    lines = {}
    for d in days:
        s = _loaded(underlying, d)
        c = 1 if what == "stored" else 10
        got = agreement(s, c, stored_rows(store, underlying, d, s.symbols), edge="_v2") if what == "stored" else \
            agreement(s, c, engine_rows(lake, underlying, d, "10s", s.symbols))
        lines[f"{underlying} {d}"] = {"passed": bool(got) and all(x["passed"] for x in got.values()), "columns": got}
    return _record(what, {"sessions": lines})


# ---- check 3 and 4: the method
def _studies(changes: list, log=None) -> list:
    """One Study per change, each fed every session; the sessions are read once."""
    out = [[] for _ in changes]
    for u in UNDERLYINGS:
        st = [Study() for _ in changes]
        for d in SESSIONS:
            s = _loaded(u, d)
            for x, c in zip(st, changes):
                x.add(s, c(s) if c else None)
            if log:
                log(f"cadence: {u} {d}")
        for o, x in zip(out, st):
            o += x.rows
    return out


def _detectable(all_lines: list) -> list:
    """The smallest gain the data can show, per kind of signal, delay, step and horizon: the median over random signals (no real value is read)."""
    kind = {**{n: "future" for n, _ in FUT}, **{n: "option" for n, _ in OPT}, **{n: "cost" for n, _ in COST}}
    df = pd.DataFrame([x for lines in all_lines for x in lines if "smallest_detectable_bp" in x])
    df = df.assign(kind=df["signal"].map(kind), horizon=df["horizon"].fillna(0).astype(int))
    g = df.groupby(["measure", "kind", "delay", "faster", "slower", "horizon"])["smallest_detectable_bp"].median().reset_index()
    return g.round(4).to_dict("records")


def check_random(runs: int = 20, log=None) -> dict:
    """On signals that know nothing, no faster cadence may win, and at the same moments (and in the cost check) no slower one either.  In the entry
    measure a slower cadence may: it pays fewer charges.  With a 5 % chance per run of one false alarm among the 552, more than 3 runs of 20 with any
    has a probability of 1.6 %."""
    if _missing():
        raise Refused(f"{len(_missing())} session files are missing: run `cadence extract` first")
    lines = [judge(r, draws=2000) for r in _studies([lambda s, i=i: random_values(1000 + i, s) for i in range(runs)], log)]
    wrong = [sum(x["verdict"] == "faster is better" for x in v) for v in lines]
    either = [sum(x["verdict"] == "faster is better" or x["verdict"] == "slower is better" and x["measure"] != "entry" for x in v) for v in lines]
    fewer = [sum(x["verdict"] == "slower is better" and x["measure"] == "entry" for x in v) for v in lines]
    limit = max(1, round(0.15 * runs))
    return _record("random", {"runs": runs, "runs_with_a_false_win": int(np.sum(np.array(wrong) > 0)), "runs_with_any_false_call": int(np.sum(np.array(either) > 0)),
                              "entry_comparisons_lost_to_charges": round(float(np.mean(fewer)), 1),
                              "allowed": limit, "comparisons": len(comparisons()), "passed": int(np.sum(np.array(either) > 0)) <= limit,
                              "smallest_detectable_bp": _detectable(lines)})


PLANTED = (("fut", "ofi_norm"), ("opt", "buy_edge"))


def check_planted(log=None) -> dict:
    """The planted signals must be found at 1 s against 5 s with the 2 s delay, and nothing else may be."""
    if _missing():
        raise Refused(f"{len(_missing())} session files are missing: run `cadence extract` first")
    lines = judge(_studies([lambda s: random_values(2000, s, PLANTED)], log)[0])
    names = {FUT[0][0], OPT[2][0]}
    wins = {(x["signal"], x["delay"], x["faster"]) for x in lines if x["verdict"] == "faster is better"}
    found = {n: (n, 2, 1) in wins for n in names}
    others = sorted({w[0] for w in wins} - names)
    return _record("planted", {"found": found, "others_called": others, "passed": all(found.values()) and not others})


def status() -> dict:
    c, stamp = _read_checks(), study_stamp()
    out = {n: "not run" if n not in c else "made with other code: run it again" if c[n]["code"] != stamp else "passed" if c[n]["passed"] else
           "not passed yet" for n in CHECKS}
    return {"sessions": len(SESSIONS), "session_files_missing": len(_missing()), "checks": out, "comparisons": len(comparisons()), "code": stamp,
            "result": str(folder() / "result.json") if (folder() / "result.json").exists() else None}


def run(log=None) -> dict:
    """The study, once."""
    st = status()
    if st["result"]:
        raise Refused(f"the study has been run: {st['result']}.  A second run with anything changed is a new study and needs the owner's OK")
    bad = {k: v for k, v in st["checks"].items() if v != "passed"}
    if bad or st["session_files_missing"]:
        raise Refused(f"results stay closed: checks {bad or 'passed'}, session files missing {st['session_files_missing']}")
    rows = _studies([None], log)[0]
    lines = judge(rows)
    out = {"ticket": "SCRUM-364", "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "code": st["code"], "seed": SEED,
           "sessions": [str(d) for d in SESSIONS], "comparisons": len(lines), "verdicts": verdicts(lines), "main": lines, "secondary": secondary(rows)}
    _write("result.json", out)
    from research.tools import journal_path
    with journal_path().open("a") as fh:
        fh.write(f"\n## {out['at'][:10]} cadence study (SCRUM-364)\nOne study of {len(lines)} comparisons named in advance, over {len(SESSIONS)} sessions; no strategy "
                 f"backtest.  Result: {folder() / 'result.json'}\n")
    return {"result": str(folder() / "result.json"), "verdicts": out["verdicts"]}


def command(a) -> dict:
    """`python -m research cadence ...` (research/__main__.py)."""
    if os.getenv("JARVIS_AGENT_RUN"):
        raise Refused("the cadence study is the owner's: the research agent does not run it")
    if a.action == "status":
        return status()
    from research import tools
    tools.market_hours_guard()
    from data_layer.lake import LAKE_DIR
    lake = Path(a.lake or os.getenv("JARVIS_LAKE") or LAKE_DIR)
    store = Path(a.store or os.getenv("JARVIS_SIGNAL_STORE") or "store")
    import sys
    log = lambda m: print(m, file=sys.stderr, flush=True)
    if a.action == "run":
        return run(log)
    us = [u.strip() for u in a.underlying.split(",") if u.strip()] if a.underlying else list(UNDERLYINGS)
    if set(us) - set(UNDERLYINGS):
        raise Refused(f"--underlying: {' or '.join(UNDERLYINGS)}")
    if a.action == "extract":
        return extract(lake, us, _days(a.days), log)
    if a.what in ("stored", "engine"):
        if not a.days or len(us) != 1:
            raise Refused(f"check --what {a.what} needs --underlying (one) and --days")
        return check_values(a.what, lake, store, us[0], _days(a.days))
    if a.what == "random":
        return check_random(a.runs, log)
    if a.what == "planted":
        return check_planted(log)
    raise Refused(f"check needs --what, one of {', '.join(CHECKS)}")
