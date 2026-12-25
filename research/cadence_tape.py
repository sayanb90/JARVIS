"""
One session of recorded ticks -> the twelve signal columns of the cadence study (SCRUM-364) at 1, 5, 10 and 60 seconds, and the quotes to trade
them on.  Read-only on the lake.  research/cadence.py is the study; this file only computes values, never a result.

The live engine computes a bucket at a time (signals/engine/operators.py) and runs at 1 s, 10 s or 1 min.  Here a whole session is computed at
once, at any width, with the same formulas: every value is a last, mean, median or sum over the ticks of one contract in one bucket, so ticks sorted
by (contract, event time) make each bucket a run of neighbouring rows and numpy reduces them all in one pass.  tests/unit/test_research_cadence.py
compares every column with the engine at 1 s, 10 s and 1 min and with the batch functions at 5 s; `cadence check --what stored` and `--what engine`
do the same on real sessions.

Ticks are read some contracts at a time (ROWS_PER_READ), so memory follows the largest read, not the session (about 10 M rows for NIFTY).

At 1 minute the engine takes the bucket grid of the live chain from the index bars; here every bucket is on the grid at every width.  It matters
only in a minute without any index tick.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from analytics import black76
from signals.engine.core import SESSION_WINDOW_UTC
from signals.engine.state import EXPIRY_NS, NS_MIN, YEAR_NS, day_rate, stale_steps
from signals.options.core import INDEX_SYMBOL, MIN_IV_PRICE, PARITY_AGE, PARITY_PAIRS
from signals.options.live import LEVELS, TOUCH_REF

NS = 10**9
CADENCES = (1, 5, 10, 60)                                   # seconds
FUT_COLUMNS = ("ofi_norm", "mlofi", "micro_rel", "depth_imb", "delta_flow", "fut_21_plus", "net_open")
OPT_COLUMNS = ("micro_rel", "depth_imb", "buy_edge", "rel_spread", "illiq")
EDGE_ROWS = ("edge_row", "edge_row_v2")
MONEYNESS = 0.01                                            # options within 1 % of the index
ROWS_PER_READ = 1_500_000
BASE = ("ltp", "vol_today", "ltq", "bid", "ask", "bid_qty", "ask_qty", "oi")
DEEP = tuple(f"{s}{i}{q}" for s in ("bid", "ask") for i in range(2, LEVELS + 1) for q in ("", "_qty"))
SIZE_LOTS = 20                                              # trade_size_flow's largest bucket: more than 20 lots


@dataclass
class Quotes:
    """The valid quotes of one contract (bid above zero, ask at or above it), in event-time order."""
    t: np.ndarray
    bid: np.ndarray
    ask: np.ndarray
    bid_qty: np.ndarray
    ask_qty: np.ndarray


@dataclass
class SessionData:
    """What the study needs of one underlying's session.  Contract 0 is the front future; the options follow."""
    underlying: str
    day: date
    has_book: bool                                          # 5 levels recorded
    symbols: list
    strike: np.ndarray
    is_call: np.ndarray
    lot: np.ndarray
    spot_t: np.ndarray                                      # the index
    spot: np.ndarray
    fut: dict = field(default_factory=dict)                 # cadence -> column -> (known_at ns, value)
    opt: dict = field(default_factory=dict)                 # cadence -> {"code", "known_at", "edge_row", column...}, sorted by (code, known_at)
    quotes: list = field(default_factory=list)              # per contract

    def rows(self, cadence: int, col: str, k: int):
        """(known_at, value) of an option column for contract k.  fair_value_gap has a row only where the bucket before had one too (edge_row)."""
        o = self.opt[cadence]
        a, b = np.searchsorted(o["code"], [k, k + 1])
        t, v = o["known_at"][a:b], o[col][a:b]
        if col == "buy_edge":
            ok = o["edge_row"][a:b]
            return t[ok], v[ok]
        return t, v


# ---------------------------------------------------------------------------------------------- groups of neighbouring rows
class Runs:
    """Rows sorted by (contract, time), cut where the contract or the bucket changes."""

    def __init__(self, code: np.ndarray, t: np.ndarray, td: int):
        self.n = len(t)
        b = t - t % td
        cut = np.empty(self.n, dtype=bool)
        if self.n:
            cut[0] = True
            cut[1:] = (code[1:] != code[:-1]) | (b[1:] != b[:-1])
        self.starts = np.flatnonzero(cut)
        self.gid = np.cumsum(cut) - 1
        self.code, self.b = code[self.starts], b[self.starts]

    def last(self, a: np.ndarray) -> np.ndarray:
        """The last non-empty value of each run."""
        pos = np.maximum.reduceat(np.where(np.isnan(a), -1, np.arange(self.n)), self.starts)
        return np.where(pos >= 0, a[np.maximum(pos, 0)], np.nan)

    def sum(self, a: np.ndarray) -> np.ndarray:
        return np.add.reduceat(np.nan_to_num(a, nan=0.0), self.starts)

    def mean(self, a: np.ndarray) -> np.ndarray:
        n = np.add.reduceat((~np.isnan(a)).astype(float), self.starts)
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(n > 0, self.sum(a) / n, np.nan)

    def median(self, a: np.ndarray) -> np.ndarray:
        ok = ~np.isnan(a)
        out = np.full(len(self.starts), np.nan)
        if not ok.any():
            return out
        g, v = self.gid[ok], a[ok]
        v = v[np.lexsort((v, g))]
        n = np.bincount(g, minlength=len(self.starts))
        first = np.cumsum(n) - n
        has = n > 0
        lo, hi = first[has] + (n[has] - 1) // 2, first[has] + n[has] // 2
        out[has] = (v[lo] + v[hi]) / 2
        return out


def _previous(code: np.ndarray, a: np.ndarray) -> np.ndarray:
    """The value on the previous row of the same contract (NaN on its first)."""
    out = np.full(len(a), np.nan)
    if len(a) > 1:
        same = code[1:] == code[:-1]
        out[1:][same] = a[:-1][same]
    return out


def signed_volume(code, ltp, vol, bid, ask):
    """(volume of each tick, its Lee-Ready sign), as the engine's Natives._lee_ready over a whole session."""
    dv = np.nan_to_num(np.clip(vol - _previous(code, vol), 0, None), nan=0.0)
    mid = (_previous(code, bid) + _previous(code, ask)) / 2
    with np.errstate(invalid="ignore"):
        d = np.sign(ltp - _previous(code, ltp))
    n = len(ltp)
    if not n:
        return dv, dv
    first = np.r_[True, code[1:] != code[:-1]]
    start = np.maximum.accumulate(np.where(first, np.arange(n), 0))
    last = np.maximum.accumulate(np.where((d == d) & (d != 0), np.arange(n), -1))       # the last change of price ...
    memory = np.where(last >= start, d[np.maximum(last, 0)], 0.0)                       # ... within this contract
    with np.errstate(invalid="ignore"):
        sign = np.where(np.isnan(mid), memory, np.where(ltp > mid, 1.0, np.where(ltp < mid, -1.0, memory)))
    return dv, sign


def _order_flow(code, bid, ask, bid_qty, ask_qty) -> np.ndarray:
    """Order flow imbalance of each quote against the one before (Natives._ofi), 0 on a contract's first."""
    pb, pa, pqb, pqa = (_previous(code, x) for x in (bid, ask, bid_qty, ask_qty))
    with np.errstate(invalid="ignore"):
        e = np.where(bid >= pb, bid_qty, 0) - np.where(bid <= pb, pqb, 0) - np.where(ask <= pa, ask_qty, 0) + np.where(ask >= pa, pqa, 0)
    return np.where(np.isnan(pb), 0.0, e)


# ---------------------------------------------------------------------------------------------- the lake
def _connect(memory: str = "1GB", threads: int = 2):
    import duckdb
    con = duckdb.connect()
    con.execute(f"SET memory_limit='{memory}'")
    con.execute(f"SET threads={int(threads)}")
    return con


class TickFiles:
    """A session's tick files, read by contract (both segments: the index is in the equity one)."""

    def __init__(self, lake, day: date, con=None):
        from data_layer.tick_store import day_folders
        self.day = day
        self.files = [str(f) for d in day_folders(Path(lake), day) for f in sorted(Path(d).glob("*.parquet"))]
        if not self.files:
            raise FileNotFoundError(f"no ticks for {day} in {lake}")
        self.con = con or _connect()
        from signals.lakeio import _q
        self.src = f"read_parquet({_q(self.files)}, union_by_name=true)"
        self.have = {r[0] for r in self.con.execute(f"DESCRIBE SELECT * FROM {self.src}").fetchall()}
        if "fts" not in self.have:
            raise ValueError(f"{day}: the ticks have no message time (fts)")
        d = pd.Timestamp(day)
        self.span = [(d + x).to_pydatetime() for x in SESSION_WINDOW_UTC]
        self.order = ", ".join(c for c in ("fts", "rts", "ts") if c in self.have)

    def counts(self, underlying: str) -> dict:
        q = f"SELECT symbol, count(*) FROM {self.src} WHERE starts_with(symbol, ?) AND fts >= ? AND fts < ? GROUP BY 1"
        return dict(self.con.execute(q, [f"{underlying}_", *self.span]).fetchall())

    def read(self, symbols: list, columns) -> tuple:
        """(code, t ns, {column: float array}) sorted by contract, in the order of `symbols`, then event time."""
        sel = ", ".join(f"t.{c}::DOUBLE AS {c}" if c in self.have else f"NULL::DOUBLE AS {c}" for c in columns)
        w = pd.DataFrame({"symbol": list(symbols), "code": np.arange(len(symbols), dtype=np.int32)})
        self.con.register("wanted", w)
        names = "[" + ", ".join("'" + s.replace("'", "''") + "'" for s in symbols) + "]"       # a literal list prunes the file's row groups
        got = self.con.execute(f"SELECT w.code, epoch_ns(t.fts) AS t, {sel} FROM {self.src} t JOIN wanted w USING (symbol) "
                               f"WHERE t.symbol IN {names.replace('[', '(').replace(']', ')')} AND t.fts >= ? AND t.fts < ? "
                               f"ORDER BY w.code, {', '.join('t.' + c for c in self.order.split(', '))}", self.span).fetchnumpy()
        self.con.unregister("wanted")
        arr = {k: np.ma.filled(v.astype(float), np.nan) if np.ma.isMaskedArray(v) else np.asarray(v, dtype=float)
               for k, v in got.items() if k not in ("code", "t")}
        return np.asarray(got["code"], dtype=np.int64), np.asarray(got["t"], dtype=np.int64), arr


def _batches(symbols: list, counts: dict, limit: int) -> list:
    out, cur, n = [], [], 0
    for s in symbols:
        if cur and n + counts[s] > limit:
            out.append(cur)
            cur, n = [], 0
        cur.append(s)
        n += counts[s]
    return out + ([cur] if cur else [])


# ---------------------------------------------------------------------------------------------- one session
class _Width:
    """What accumulates over the reads at one bucket width: per bucket sums over the chain, and each option's buckets."""

    def __init__(self, seconds: int, t0: int, t1: int):
        self.seconds, self.td, self.t0 = seconds, seconds * NS, t0
        self.nb = int((t1 - t0) // self.td)
        self.start = t0 + np.arange(self.nb) * self.td
        z = lambda dtype=float: np.zeros(self.nb, dtype=dtype)
        self.net_open, self.large, self.delta_flow = z(), z(), z()
        self.any_option, self.any_trade = z(bool), z(bool)
        self.options: dict = {}                             # symbol -> (bucket numbers, close, signed volume)
        self.fut_micro = np.full(self.nb, np.nan)           # the front future's last known microprice
        self.fut_micro_v2 = np.full(self.nb, np.nan)        # fair_value_gap v2: that of the nearest future that ticked in the bucket (check 1)
        self.fut_seen = z(bool)
        self.fut_mid = np.full(self.nb, np.nan)             # the front future's last mid (else its last trade)

    def bucket(self, b: np.ndarray) -> np.ndarray:
        return (b - self.t0) // self.td

    def known(self, i: np.ndarray) -> np.ndarray:
        return self.start[i] + self.td


def _flat_forward(pos: np.ndarray, nb: int) -> np.ndarray:
    """For every bucket the index of the last entry of `pos` (sorted bucket numbers) at or before it, -1 when none."""
    return np.searchsorted(pos, np.arange(nb), side="right") - 1


def _forward(w: _Width, facts: pd.DataFrame, expiry, r: float, t_fut_end: int | None) -> tuple:
    """(forward, years to expiry) per bucket of one expiry: put-call parity on the PARITY_PAIRS strikes with the smallest |C - P| whose two sides are
    fresh, else the front future (signals.engine.state.build_chain, the live chain)."""
    c = facts[facts["expiry"] == expiry]
    ends = w.start + w.td
    t = (pd.Timestamp(expiry).value + EXPIRY_NS - ends) / YEAR_NS
    span = stale_steps(w.td)
    fresh_steps = PARITY_AGE * NS_MIN / w.td
    now = np.arange(w.nb)

    def side(sym):
        got = w.options.get(sym)
        if got is None:
            return None
        pos, close, _ = got
        i = _flat_forward(pos, w.nb)
        ok = (i >= 0) & (now - pos[np.maximum(i, 0)] <= fresh_steps)
        v = ~np.isnan(close)
        if not v.any():
            return None
        j = _flat_forward(pos[v], w.nb)
        at = np.maximum(j, 0)
        ok &= (j >= 0) & (now - pos[v][at] <= span)
        return np.where(ok, close[v][at], np.nan)

    strikes, diffs, fs = [], [], []
    with np.errstate(over="ignore"):
        grow = np.exp(r * t)
    for k, g in c.groupby("strike", sort=True):
        by = dict(zip(g["instrument_type"], g["symbol"]))
        if "CE" not in by or "PE" not in by:
            continue
        x, y = side(by["CE"]), side(by["PE"])
        if x is None or y is None:
            continue
        strikes.append(k)
        diffs.append(np.where(np.isnan(x - y), np.inf, np.abs(x - y)))
        fs.append(k + grow * (x - y))
    fwd = np.full(w.nb, np.nan)
    if strikes:
        d, f = np.array(diffs).T, np.array(fs).T
        o = np.argsort(d, axis=1, kind="stable")[:, :PARITY_PAIRS]
        dd, ff = np.take_along_axis(d, o, 1), np.take_along_axis(f, o, 1)
        n = np.isfinite(dd).sum(axis=1)
        ff = np.sort(np.where(np.isfinite(dd), ff, np.inf), axis=1)
        a = np.arange(w.nb)
        with np.errstate(invalid="ignore"):
            fwd = np.where(n > 0, (ff[a, np.maximum(n - 1, 0) // 2] + ff[a, np.minimum(n // 2, ff.shape[1] - 1)]) / 2, np.nan)
    if t_fut_end is not None:
        t_fut = (t_fut_end - ends) / YEAR_NS
        fwd = np.where(np.isnan(fwd), w.fut_mid * np.exp(-r * (t_fut - t)), fwd)
    return fwd, t


def _delta(close, fwd, strike, t, is_call, r) -> np.ndarray:
    ok = (close >= MIN_IV_PRICE) & (t > 0) & ~np.isnan(fwd)
    out = np.full(len(close), np.nan)
    if ok.any():
        rr = np.full(int(ok.sum()), float(r))
        iv = black76.implied_vol(is_call[ok], close[ok], fwd[ok], strike[ok], t[ok], rr)
        with np.errstate(divide="ignore", invalid="ignore"):
            out[ok] = black76.greeks(is_call[ok], fwd[ok], strike[ok], t[ok], iv, rr)["delta"]
    return out


def _carried_close(run: Runs, tape: dict, td: int) -> np.ndarray:
    """The live chain's close of each (contract, bucket): the last trade, else the last quote mid, else the contract's earlier one while not stale."""
    ltp = run.last(tape["ltp"])
    close = np.where(np.isnan(ltp), (run.last(tape["bid"]) + run.last(tape["ask"])) / 2, ltp)
    gap = np.isnan(close)
    if gap.any():
        n = len(close)
        first = np.r_[True, run.code[1:] != run.code[:-1]]
        start = np.maximum.accumulate(np.where(first, np.arange(n), 0))
        last = np.maximum.accumulate(np.where(gap, -1, np.arange(n)))
        ok = gap & (last >= start)
        ok[ok] = (run.b[ok] - run.b[last[ok]]) <= stale_steps(td) * td
        close[ok] = close[last[ok]]
    return close


def _measures(x: dict) -> dict:
    with np.errstate(divide="ignore", invalid="ignore"):
        mid = (x["bid"] + x["ask"]) / 2
        tot = x["bid_qty"] + x["ask_qty"]
        tot = np.where(tot == 0, np.nan, tot)
        return {"mid": mid, "rel_spread": (x["ask"] - x["bid"]) / mid, "micro": (x["bid"] * x["ask_qty"] + x["ask"] * x["bid_qty"]) / tot}


def _depth_imbalance(x: dict) -> np.ndarray:
    bq = np.nan_to_num(x["bid_qty"]) + sum(np.nan_to_num(x[f"bid{i}_qty"]) for i in range(2, LEVELS + 1))
    aq = np.nan_to_num(x["ask_qty"]) + sum(np.nan_to_num(x[f"ask{i}_qty"]) for i in range(2, LEVELS + 1))
    with np.errstate(divide="ignore", invalid="ignore"):
        return (bq - aq) / np.where(bq + aq == 0, np.nan, bq + aq)


def _over(a, b) -> np.ndarray:
    """a / b, NaN where b is 0."""
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(b == 0, np.nan, a / b)


def _chain_sums(w: _Width, run: Runs, tape: dict, dv, sign, symbols: list, is_call: np.ndarray) -> None:
    """Add these options to opening_flow's per-bucket sums and keep their closes and signed volumes for the chain."""
    i = w.bucket(run.b)
    signed, vol, oi = run.sum(sign * dv), run.sum(dv), run.last(tape["oi"])
    # the OI change since the contract's last bucket that had one
    n = len(oi)
    first = np.r_[True, run.code[1:] != run.code[:-1]]
    start = np.maximum.accumulate(np.where(first, np.arange(n), 0))
    seen = np.maximum.accumulate(np.where(np.isnan(oi), -1, np.arange(n)))
    before = np.r_[-1, seen[:-1]]
    prev = np.where(before >= start, oi[np.maximum(before, 0)], np.nan)
    d_oi = np.nan_to_num(oi - prev, nan=0.0)
    opened = np.where(d_oi > 0, np.sign(signed), 0.0) * vol
    w.net_open += np.bincount(i, weights=np.where(is_call[run.code], opened, -opened), minlength=w.nb)
    w.any_option[i] = True
    w.any_trade[i[vol > 0]] = True
    close = _carried_close(run, tape, w.td)
    cut = np.flatnonzero(first)
    for a, b in zip(cut, np.r_[cut[1:], n]):
        w.options[symbols[run.code[a]]] = (i[a:b], close[a:b], signed[a:b])


def _future_columns(w: _Width, code, t, x: dict, lot: np.ndarray, front: int, has_book: bool) -> dict:
    """The futures' part: the front future's own columns, the large-trade sum over every future, and the microprice fair_value_gap reads."""
    run = Runs(code, t, w.td)
    i = w.bucket(run.b)
    m = _measures(x)
    dv, sign = signed_volume(code, x["ltp"], x["vol_today"], x["bid"], x["ask"])
    lots = np.where(np.isnan(_over(x["ltq"], lot[code])), 1.0, _over(x["ltq"], lot[code]))
    w.large += np.bincount(i, weights=run.sum(np.where((dv > 0) & (lots > SIZE_LOTS), sign * lots, 0.0)), minlength=w.nb)
    w.any_trade[i[run.sum(dv) > 0]] = True
    micro = run.last(m["micro"])
    for k in range(len(lot)):                                                           # nearest expiry first
        mine = np.flatnonzero(run.code == k)
        new = mine[~w.fut_seen[i[mine]]]
        w.fut_micro_v2[i[new]] = micro[new]
        w.fut_seen[i[new]] = True
    own = run.code == front
    has = own & ~np.isnan(micro)
    at = _flat_forward(i[has], w.nb)
    w.fut_micro = np.where(at >= 0, micro[has][np.maximum(at, 0)], np.nan) if has.any() else w.fut_micro
    mid, ltp = run.last(m["mid"]), run.last(x["ltp"])
    w.fut_mid[i[own]] = np.where(np.isnan(mid), ltp, mid)[own]
    known = w.known(i[own])
    ofi = run.sum(_order_flow(code, x["bid"], x["ask"], x["bid_qty"], x["ask_qty"]))
    out = {"ofi_norm": (known, _over(ofi, run.mean((x["bid_qty"] + x["ask_qty"]) / 2))[own]), "micro_rel": (known, _over(micro - mid, mid)[own])}
    if has_book:
        levels = []
        for n in range(1, LEVELS + 1):
            b, a, qb, qa = (x["bid"], x["ask"], x["bid_qty"], x["ask_qty"]) if n == 1 else (x[f"bid{n}"], x[f"ask{n}"], x[f"bid{n}_qty"], x[f"ask{n}_qty"])
            levels.append(_over(run.sum(_order_flow(code, b, a, qb, qa)), run.mean((qb + qa) / 2))[own])
        lv = np.array(levels)
        cnt = (~np.isnan(lv)).sum(axis=0)
        out["mlofi"] = (known, _over(np.nansum(lv, axis=0), cnt.astype(float)))
        out["depth_imb"] = (known, run.mean(_depth_imbalance(x))[own])
    return out


def _option_columns(w: _Width, code, t, x: dict, lot: np.ndarray, has_book: bool) -> dict:
    """The traded options' columns that need no chain, one row per (contract, bucket)."""
    run = Runs(code, t, w.td)
    m = _measures(x)
    mid, rs, bq, aq = run.last(m["mid"]), run.median(m["rel_spread"]), run.last(x["bid_qty"]), run.last(x["ask_qty"])
    touch = _over(np.where(aq < bq, aq, bq), lot[run.code])
    pen = _over(float(TOUCH_REF), touch)
    return {"code": run.code, "i": w.bucket(run.b), "mid": mid, "ask": run.last(x["ask"]), "micro_rel": _over(run.last(m["micro"]) - mid, mid),
            "rel_spread": rs, "illiq": np.where(np.isnan(pen), np.nan, rs * np.maximum(1.0, pen)),
            "depth_imb": run.mean(_depth_imbalance(x)) if has_book else np.full(len(mid), np.nan)}


def with_lost_contracts(c: pd.DataFrame, underlying: str, symbols) -> pd.DataFrame:
    """The contracts, with those that have ticks but no row any more.  The table lost rows of expired contracts whose exchange number was given to a
    new one (63 NIFTY options of 1 Dec 2026 on 24 Dec): name, strike, type and expiry are in the symbol, the lot size is that of the same expiry."""
    from signals.options.stream import MONTHS
    lost = sorted(set(symbols) - set(c["symbol"]))
    if not lost:
        return c
    lots = c.assign(expiry=pd.to_datetime(c["expiry"]).dt.date).groupby("expiry")["lot_size"].agg(lambda x: x.mode().iloc[0])
    rows = []
    for sym in lost:
        k, kind, d, mon, yy = sym[len(underlying) + 1:].rsplit("_", 4)
        exp = date(2000 + int(yy), MONTHS[mon], int(d))
        if kind not in ("CE", "PE") or exp not in lots.index:
            raise ValueError(f"{sym}: ticks without a contract, and its name does not give one")
        rows.append({"symbol": sym, "underlying": underlying, "instrument_type": kind, "strike": float(k), "expiry": exp, "lot_size": lots[exp]})
    return pd.concat([c, pd.DataFrame(rows)], ignore_index=True)


def session(lake, underlying: str, day: date, cadences=CADENCES, rows_per_read: int = ROWS_PER_READ, contracts: pd.DataFrame | None = None,
            rates: pd.DataFrame | None = None, index: pd.DataFrame | None = None, files: TickFiles | None = None) -> SessionData:
    """Every column of the study for one session.  `index` (ts, close) replaces the index ticks when the lake has none (tests)."""
    from signals.lakeio import read_contracts, read_rates
    tf = files or TickFiles(lake, day)
    c = contracts if contracts is not None else read_contracts(Path(lake), underlying)
    c = c[c["underlying"] == underlying].drop_duplicates("symbol", keep="last")
    counts = tf.counts(underlying)
    c = with_lost_contracts(c, underlying, counts)
    facts = c[c["symbol"].isin(counts)].assign(expiry=lambda f: pd.to_datetime(f["expiry"]).dt.date).reset_index(drop=True)
    r = day_rate(day, read_rates(Path(lake)) if rates is None else rates, 0.065)
    futs = facts[facts["instrument_type"] == "FUT"].sort_values("expiry")
    opts = facts[facts["instrument_type"].isin(["CE", "PE"])].sort_values(["expiry", "strike", "instrument_type"])
    if futs.empty or opts.empty:
        raise ValueError(f"{underlying} {day}: no future or no option ticks")
    if index is None:
        _, st, sx = tf.read([INDEX_SYMBOL[underlying]], ("ltp",))
        ok = sx["ltp"] > 0
        spot_t, spot = st[ok], sx["ltp"][ok]
    else:
        spot_t, spot = pd.to_datetime(index["ts"]).to_numpy(dtype="datetime64[ns]").astype(np.int64), index["close"].to_numpy(dtype=float)
    if not len(spot):
        raise ValueError(f"{underlying} {day}: no index ticks")
    later = [e for e in opts["expiry"].unique() if e > day]                             # on an expiry day the next expiry is traded
    if not later:
        raise ValueError(f"{underlying} {day}: no option expiry after the session")
    near = opts[(opts["expiry"] == min(later)) & (opts["strike"] > spot.min() * (1 - MONEYNESS)) & (opts["strike"] < spot.max() * (1 + MONEYNESS))]

    t0, t1 = (pd.Timestamp(day).value + x.value for x in SESSION_WINDOW_UTC)
    widths = {s: _Width(s, t0, t1) for s in cadences}
    num = lambda f, col: pd.to_numeric(f[col], errors="coerce").to_numpy(dtype=float)

    # the futures: the front one is contract 0 of the study
    code, t, x = tf.read(futs["symbol"].tolist(), BASE + DEEP)
    has_book = bool(np.any(~np.isnan(x["bid2"]) & ~np.isnan(x["bid2_qty"])))
    front = futs.iloc[0]
    out = SessionData(underlying, day, has_book, [front["symbol"], *near["symbol"]], np.r_[np.nan, num(near, "strike")],
                      np.r_[False, (near["instrument_type"] == "CE").to_numpy()], np.r_[num(futs, "lot_size")[0], num(near, "lot_size")], spot_t, spot)
    for s, w in widths.items():
        out.fut[s] = _future_columns(w, code, t, x, num(futs, "lot_size"), 0, has_book)
    out.quotes = [_quotes(code, t, x, 0)]

    # the options, those traded in the study first (they need the five levels), then the rest of the chain
    rows = {s: [] for s in cadences}
    traded = near["symbol"].tolist()
    number = {s: k + 1 for k, s in enumerate(traded)}
    info = opts.set_index("symbol")
    rest = [s for s in opts["symbol"] if s not in number]
    for syms, deep in [(b, True) for b in _batches(traded, counts, rows_per_read // 2)] + [(b, False) for b in _batches(rest, counts, rows_per_read)]:
        code, t, x = tf.read(syms, BASE + (DEEP if deep else ()))
        if not len(t):
            continue
        f = info.loc[syms]
        call, lot = (f["instrument_type"] == "CE").to_numpy(), num(f, "lot_size")
        dv, sign = signed_volume(code, x["ltp"], x["vol_today"], x["bid"], x["ask"])
        for s, w in widths.items():
            _chain_sums(w, Runs(code, t, w.td), x, dv, sign, syms, call)
            if deep:
                part = _option_columns(w, code, t, x, lot, has_book)
                part["code"] = np.array([number[z] for z in syms], dtype=np.int64)[part["code"]]
                rows[s].append(part)
        if deep:
            out.quotes += [_quotes(code, t, x, k) for k in range(len(syms))]

    t_fut_end = pd.Timestamp(front["expiry"]).value + EXPIRY_NS
    for s, w in widths.items():
        o = {k: np.concatenate([p[k] for p in rows[s]]) for k in rows[s][0]} if rows[s] else {}
        edge = _greeks(w, opts, set(traded), number, r, t_fut_end, o)
        i = np.flatnonzero(w.any_option)
        out.fut[s]["delta_flow"] = (w.known(i), w.delta_flow[i])
        out.fut[s]["net_open"] = (w.known(i), w.net_open[i])
        i = np.flatnonzero(w.any_trade)
        out.fut[s]["fut_21_plus"] = (w.known(i), w.large[i])
        out.opt[s] = {"code": o["code"], "known_at": w.known(o["i"]), **edge, **{k: o[k] for k in OPT_COLUMNS if k != "buy_edge"}}
    return out


def _quotes(code, t, x: dict, k: int) -> Quotes:
    a, b = np.searchsorted(code, [k, k + 1])
    s = slice(a, b)
    ok = (x["bid"][s] > 0) & (x["ask"][s] >= x["bid"][s])
    return Quotes(t[s][ok], *(x[c][s][ok] for c in ("bid", "ask", "bid_qty", "ask_qty")))


def _greeks(w: _Width, opts: pd.DataFrame, traded: set, number: dict, r: float, t_fut_end: int, o: dict) -> dict:
    """Fill delta_flow and return fair_value_gap for the rows of `o`: buy_edge, and whether the engine writes a row there (edge_row); both also by
    the formula of version 2, which the rows stored before SCRUM-367 hold (check 1 only, the study never reads them).  A delta is solved only
    where it is used: a contract's bucket with net signed volume, and every bucket of a traded option."""
    n = len(o["code"])
    out = {"buy_edge": np.full(n, np.nan), "edge_row": np.zeros(n, dtype=bool), "buy_edge_v2": np.full(n, np.nan), "edge_row_v2": np.zeros(n, dtype=bool)}
    for e, g in opts.groupby("expiry", sort=True):
        fwd, t = _forward(w, opts, e, r, t_fut_end)
        for sym, k, typ, lot in zip(g["symbol"], g["strike"], g["instrument_type"], g["lot_size"]):
            got = w.options.get(sym)
            if got is None:
                continue
            i, close, signed = got
            use = np.ones(len(i), dtype=bool) if sym in traded else signed != 0
            j = i[use]
            d = _delta(close[use], fwd[j], np.full(len(j), float(k)), t[j], np.full(len(j), typ == "CE"), r)
            lot = float(lot) if lot == lot else 1.0
            w.delta_flow += np.bincount(j, weights=signed[use] * np.nan_to_num(d, nan=0.0) * lot, minlength=w.nb)
            if sym in traded:
                a, b = np.searchsorted(o["code"], [number[sym], number[sym] + 1])
                assert np.array_equal(o["i"][a:b], i), sym                          # both cut the same ticks into the same buckets
                mid, ask = o["mid"][a:b], o["ask"][a:b]
                near = np.r_[False, np.diff(i) == 1]                                # only against the bucket just before
                pmid = np.r_[np.nan, mid[:-1]]
                for v, fut in (("", w.fut_micro), ("_v2", w.fut_micro_v2)):
                    fair = np.where(near, pmid + d * (fut[i] - np.r_[np.nan, fut[i[:-1]]]), np.nan)
                    out["buy_edge" + v][a:b], out["edge_row" + v][a:b] = _over(fair - ask, mid), ~np.isnan(fair)
    return out


# ---------------------------------------------------------------------------------------------- one file per session
def save(s: SessionData, path: Path, stamp: str) -> None:
    """Values and quotes as one compressed file; float32 for the values (7 digits), exact prices."""
    d = {"stamp": np.array(stamp), "underlying": np.array(s.underlying), "day": np.array(str(s.day)), "has_book": np.array(s.has_book),
         "symbols": np.array(s.symbols), "strike": s.strike, "is_call": s.is_call, "lot": s.lot, "spot_t": s.spot_t, "spot": s.spot,
         "cadences": np.array(sorted(s.fut))}
    for c, cols in s.fut.items():
        for k, (t, v) in cols.items():
            d[f"f{c}_{k}_t"], d[f"f{c}_{k}"] = t, v.astype(np.float32)
    for c, cols in s.opt.items():
        for k, v in cols.items():
            d[f"o{c}_{k}"] = v.astype(np.int16) if k == "code" else v if k == "known_at" or v.dtype == bool else v.astype(np.float32)
    d["q_n"] = np.array([len(q.t) for q in s.quotes])
    for k in ("t", "bid", "ask", "bid_qty", "ask_qty"):
        d[f"q_{k}"] = np.concatenate([getattr(q, k) for q in s.quotes])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.npz")
    np.savez_compressed(tmp, **d)
    tmp.replace(path)


def stamp_of(path: Path) -> str:
    with np.load(path) as z:
        return str(z["stamp"])


def load(path: Path) -> SessionData:
    with np.load(path) as z:
        d = {k: z[k] for k in z.files}
    s = SessionData(str(d["underlying"]), date.fromisoformat(str(d["day"])), bool(d["has_book"]), d["symbols"].tolist(), d["strike"], d["is_call"], d["lot"],
                    d["spot_t"], d["spot"])
    for c in d["cadences"].tolist():
        s.fut[c] = {k: (d[f"f{c}_{k}_t"], d[f"f{c}_{k}"].astype(float)) for k in FUT_COLUMNS if f"f{c}_{k}" in d}
        s.opt[c] = {k: d[f"o{c}_{k}"] if k in ("known_at", *EDGE_ROWS) else d[f"o{c}_{k}"].astype(np.int64 if k == "code" else float)
                    for k in ("code", "known_at", *EDGE_ROWS, *OPT_COLUMNS, "buy_edge_v2")}
    cut = np.r_[0, np.cumsum(d["q_n"])]
    s.quotes = [Quotes(*(d[f"q_{k}"][a:b] for k in ("t", "bid", "ask", "bid_qty", "ask_qty"))) for a, b in zip(cut[:-1], cut[1:])]
    return s
