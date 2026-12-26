"""
Read the raw inputs of a Context from a lake directory or a research snapshot (same layout; never written to).

  load_raw(lake_dir, underlying, d0, d1, option_from=None, ticks=True)

  index_1m, vix_1m  lake/bars/interval=1m           NSE_INDEX:Nifty 50 (or Nifty Bank) and NSE_INDEX:India VIX, every day d0..d1
  fut_1m            lake/bars/interval=1m           <U>_FUT_* (expired futures from the backfill, current ones from the candle job)
  opt_1m            lake/bars/interval=1m           <U>_<strike>_CE|PE_* from `option_from` (defaults to d0) to d1, only the strikes that could
                                                    have been chosen by that minute (signals/options/knowable.py, SCRUM-400)
  contracts         lake/instruments/fo_expired.parquet and fo.parquet
  ticks_fo          lake/ticks/segment=fo/date=*    option and future ticks of U (live, from 2026-11-03)
  participant       lake/positioning/participant_oi.parquet, known the evening it is published (PARTICIPANT_KNOWN_UTC)
  events            data/reference/market_events.csv
  rates             lake/reference/rates.parquet (SCRUM-186): MIBOR or repo, used by the option chain from the next session
  weights           lake/reference/index_weights.parquet (SCRUM-183): dated constituent weights of U
  stocks_1m         lake/bars/interval=1m           the TOP_N_STOCKS heaviest constituents of U, for the basket signals (SCRUM-191), from
                                                    `stocks_from` (defaults to d0) to d1
Only the day folders in range are opened.  Ticks, and bars built from ticks, of a market holiday are left out (data_layer/market_calendar.py): the
feeds stored the last prices of the session before on 10 Nov, 24 Nov and 25 Dec 2026.  lake/bars keeps such a day: other markets trade on it.
Minute bars keep ts (naive UTC bar start), symbol, open, high, low, close, volume, oi.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Optional

import os

import duckdb
import pandas as pd

from data_layer.market_calendar import holidays
from signals.options.core import INDEX_SYMBOL, VIX_SYMBOL
from signals.options.knowable import knowable_strikes, range_from
from signals.framework import plain_numbers

PARTICIPANT_KNOWN_UTC = pd.Timedelta(hours=15)            # 20:30 IST: NSE posts the file in the evening; used from the next session
TICK_COLUMNS = ("ts", "fts", "symbol", "ltp", "vol_today", "ltq", "bid", "ask", "bid_qty", "ask_qty", "oi", "iv", "delta", "gamma",
                *(f"{s}{i}{q}" for s in ("bid", "ask") for i in range(2, 6) for q in ("", "_qty")))
INDEX_NAMES = {"NIFTY": ("NIFTY50", "NIFTY"), "BANKNIFTY": ("NIFTYBANK", "BANKNIFTY"),
               "FINNIFTY": ("NIFTYFIN", "NIFTYFINANCIALSERVICES", "FINNIFTY")}
TOP_N_STOCKS = 15                                        # constituents by weight whose minutes are loaded for the basket signals
READ_ATTEMPTS = 3                                        # a read whose listed file was compacted away is listed again and retried

log = logging.getLogger(__name__)


def _day_files(base: Path, d0: date, d1: date, skip=frozenset()) -> list[str]:
    out = []
    if not base.is_dir():
        return out
    for folder in sorted(base.glob("date=*")):
        try:
            d = date.fromisoformat(folder.name.split("=", 1)[1])
        except ValueError:
            continue
        if d0 <= d <= d1 and d not in skip:
            out += [str(f) for f in sorted(folder.glob("*.parquet"))]
    return out


def connect(threads: Optional[int] = None):
    """A DuckDB connection; `threads` limits how many cores a read may take (the live engines load 400 days of history at their start, and four
    of them at once took every core of the 4-core VPS for about 100 s, load average 6.05, 17 Nov 2026).  None: DuckDB's default."""
    con = duckdb.connect()
    if threads:
        con.execute(f"SET threads = {int(threads)}")
    return con


def load_threads(env=None) -> int:
    """Cores a startup history load may use (JARVIS_LOAD_THREADS, default 2)."""
    return max(1, int((os.environ if env is None else env).get("JARVIS_LOAD_THREADS", 2)))


def _q(files: list[str]) -> str:
    return "[" + ", ".join("'" + f.replace("'", "''") + "'" for f in files) + "]"


def _read_listed(list_files: Callable[[], list], read: Callable[[list], pd.DataFrame], what: str) -> pd.DataFrame:
    """read(list_files()), listed again and retried when a listed file vanished before DuckDB opened it.  A writer compacting a day folder
    (data_layer.tick_store.compact_day: seg-*.parquet merged into bars.parquet, then deleted) can run between the listing and the read; the
    rows are then in the merged file, which a new listing finds.  On 12 Dec 2026 the expired-options backfill compacted BANKNIFTY's August
    2025 bars while the signal backfill read them, and the month failed with a missing file (SCRUM-318).  Any other error, or a file still
    missing after READ_ATTEMPTS listings, is raised."""
    for attempt in range(1, READ_ATTEMPTS + 1):
        files = list_files()
        try:
            return read(files)
        except duckdb.IOException:
            gone = [f for f in files if not os.path.exists(f)]
            if not gone or attempt == READ_ATTEMPTS:
                raise
            log.warning("%s: %d listed file(s) vanished before the read (%s%s), compacted meanwhile: listing again (attempt %d of %d)",
                        what, len(gone), gone[0], ", ..." if len(gone) > 1 else "", attempt + 1, READ_ATTEMPTS)
    raise AssertionError("unreachable")


def read_bars(lake_dir: Path, d0: date, d1: date, where: str, params: Optional[list] = None, con=None,
              option_ticks: bool = False) -> pd.DataFrame:
    """1-minute bars: the vendor candles (lake/bars) and, for the index, VIX and futures of a day the vendor has not served yet, the bars built from
    our own ticks (lake/bars_ticks, data_layer/bars_from_ticks.py).  Where both have a (symbol, minute) the vendor's row is taken.
    `option_ticks` adds the option bars built from our ticks (lake/bars_ticks_opt, data_layer/option_bars.py; SCRUM-363), for pricing trades in a
    backtest.  Never for signals or the IV gate, which must know the vendor's candles from our ticks."""
    lake_dir = Path(lake_dir)
    con, closed = con or duckdb.connect(), holidays(lake_dir)

    def listing() -> list:
        subs = ("bars", "bars_ticks") + (("bars_ticks_opt",) if option_ticks else ())
        return [f for sub in subs for f in _day_files(lake_dir / sub / "interval=1m", d0, d1, () if sub == "bars" else closed)]

    def read(files: list) -> pd.DataFrame:
        if not files:
            return pd.DataFrame(columns=["ts", "symbol", "open", "high", "low", "close", "volume", "oi"])
        cols = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({_q(files)}, union_by_name=true)").fetchall()}
        oi = "oi" if "oi" in cols else "CAST(NULL AS BIGINT) AS oi"
        ours = any("/bars_ticks" in f for f in files)
        rank = "CASE WHEN filename LIKE '%/bars_ticks%' THEN 1 ELSE 0 END" if ours else "0"
        sql = (f"SELECT ts, symbol, open, high, low, close, volume, {oi} FROM read_parquet({_q(files)}, union_by_name=true, filename=true) WHERE {where} "
               f"QUALIFY row_number() OVER (PARTITION BY symbol, ts ORDER BY {rank}, ts) = 1 ORDER BY symbol, ts")
        return plain_numbers(con.execute(sql, params or []).df())     # oi is Int64 when a minute has no OI (SCRUM-269)

    return _read_listed(listing, read, "read_bars")


def read_ticks(lake_dir: Path, d0: date, d1: date, where: str, params: Optional[list] = None, con=None) -> pd.DataFrame:
    base = Path(lake_dir) / "ticks"
    con, closed = con or duckdb.connect(), holidays(Path(lake_dir))

    def read(files: list) -> pd.DataFrame:
        if not files:
            return pd.DataFrame(columns=list(TICK_COLUMNS))
        cols = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({_q(files)}, union_by_name=true)").fetchall()}
        sel = ", ".join(c if c in cols else f"NULL AS {c}" for c in TICK_COLUMNS)
        return con.execute(f"SELECT {sel} FROM read_parquet({_q(files)}, union_by_name=true) WHERE {where} ORDER BY fts NULLS LAST, ts",
                           params or []).df()

    return _read_listed(lambda: _day_files(base / "segment=fo", d0, d1, closed) + _day_files(base, d0, d1, closed), read, "read_ticks")


MINUTE_DUCKDB_MEMORY = "1500MB"          # read_option_minutes: DuckDB's own cap (it spills to disk beyond it), inside the backfill's 6 GB


def read_option_minutes(lake_dir: Path, day: date, symbols: list, con=None) -> pd.DataFrame:
    """One row per (minute, option) of `day` for `symbols`, computed in DuckDB: exactly the rows signals.options.live.chain_live builds
    in pandas from the ticks (the last non-empty trade price, quote, sizes, OI, vendor IV, delta and gamma in the minute; the day volume
    counter's last value and the volume traded in the minute, from its rises).  The ticks never reach pandas: a NIFTY session is ~10 M
    rows and took the IV gate past the backfill's 6 GB cap on 6 Dec 2026 (SCRUM-257).  Event time is fts, or ts when no tick has one."""
    cols_out = ["ts", "symbol", "close", "volume", "vol_day", "oi", "bid", "ask", "bid_qty", "ask_qty", "iv_vendor", "delta_vendor", "gamma_vendor"]
    base = Path(lake_dir) / "ticks"
    if not len(symbols):
        return pd.DataFrame(columns=cols_out)
    con, closed = con or duckdb.connect(), holidays(Path(lake_dir))
    return _read_listed(lambda: _day_files(base / "segment=fo", day, day, closed) + _day_files(base, day, day, closed),
                        lambda files: _option_minutes(files, symbols, con, cols_out), "read_option_minutes")


def _option_minutes(files: list, symbols: list, con, cols_out: list) -> pd.DataFrame:
    if not files:
        return pd.DataFrame(columns=cols_out)
    con.execute(f"SET memory_limit = '{MINUTE_DUCKDB_MEMORY}'")
    src = f"read_parquet({_q(files)}, union_by_name=true)"
    have = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()}
    col = {c: (c if c in have else "NULL::DOUBLE") for c in ("ltp", "vol_today", "bid", "ask", "bid_qty", "ask_qty", "oi", "iv", "delta", "gamma")}
    has_fts = "fts" in have and con.execute(f"SELECT count(fts) FROM {src} WHERE list_contains(?, symbol)", [list(symbols)]).fetchone()[0] > 0
    tev = "fts" if has_fts else "ts"
    last = lambda c, name: f"arg_max({c}, (t_evt, ts)) FILTER (WHERE {c} IS NOT NULL) AS {name}"
    sql = f"""
        WITH t AS (
            SELECT symbol, {tev} AS t_evt, ts, {", ".join(f"{v} AS {k}" for k, v in col.items())}
            FROM {src} WHERE list_contains(?, symbol) AND {tev} IS NOT NULL),
        d AS (
            SELECT *, date_trunc('minute', t_evt) AS minute,
                   coalesce(greatest(vol_today - lag(vol_today) OVER (PARTITION BY symbol ORDER BY t_evt, ts), 0), 0) AS dv
            FROM t)
        SELECT minute AS ts, symbol, {last("ltp", "close")}, sum(dv)::DOUBLE AS volume, {last("vol_today", "vol_day")}, {last("oi", "oi")},
               {last("bid", "bid")}, {last("ask", "ask")}, {last("bid_qty", "bid_qty")}, {last("ask_qty", "ask_qty")},
               {last("iv", "iv_vendor")}, {last("delta", "delta_vendor")}, {last("gamma", "gamma_vendor")}
        FROM d GROUP BY minute, symbol ORDER BY minute, symbol"""
    out = con.execute(sql, [list(symbols)]).df()
    out["ts"] = pd.to_datetime(out["ts"])
    return out[cols_out]


def read_contracts(lake_dir: Path, underlying: str) -> pd.DataFrame:
    parts = []
    for name in ("fo_expired.parquet", "fo.parquet"):
        p = Path(lake_dir) / "instruments" / name
        if p.exists():
            df = pd.read_parquet(p)
            keep = [c for c in ("symbol", "underlying", "instrument_type", "strike", "expiry", "lot_size") if c in df.columns]
            parts.append(df[keep])
    if not parts:
        return pd.DataFrame(columns=["symbol", "underlying", "instrument_type", "strike", "expiry", "lot_size"])
    c = pd.concat(parts, ignore_index=True)
    c = c[c["underlying"] == underlying].drop_duplicates("symbol", keep="last")
    c["expiry"] = pd.to_datetime(c["expiry"]).dt.date
    return c


def read_participant(lake_dir: Path) -> pd.DataFrame:
    p = Path(lake_dir) / "positioning" / "participant_oi.parquet"
    if not p.exists():
        return pd.DataFrame()
    df = pd.read_parquet(p)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["known_at"] = pd.to_datetime(df["date"]) + PARTICIPANT_KNOWN_UTC
    return df


def norm_index(name: str) -> str:
    return "".join(ch for ch in str(name).upper() if ch.isalnum())


def blend_weights(w: pd.DataFrame) -> pd.DataFrame:
    """One weight set per snapshot date from the collector's sources (SCRUM-183): the official factsheet top ten where published (latest
    on or before the date), the approximate market-cap weights for the other members rescaled to fill the rest of 100 %.  A table with
    a plain `weight` column and no `source` (tests, older files) is returned as is."""
    if "source" not in w.columns:
        return w
    w = w[w["source"].isin(["approx_mcap", "factsheet_top10"]) & w["weight"].notna()]
    out = []
    for d in sorted(w["date"].unique()):
        approx = w[(w["source"] == "approx_mcap") & (w["date"] <= d)]
        top = w[(w["source"] == "factsheet_top10") & (w["date"] <= d)]
        a = approx[approx["date"] == approx["date"].max()] if len(approx) else approx
        t = top[top["date"] == top["date"].max()] if len(top) else top
        if a.empty and t.empty:
            continue
        official = dict(zip(t["symbol"], t["weight"]))
        rest = a[~a["symbol"].isin(official)]
        room = max(0.0, 1.0 - sum(official.values()))
        scale = room / rest["weight"].sum() if len(rest) and rest["weight"].sum() > 0 else 0.0
        rows = [(s_, wt) for s_, wt in official.items()] + [(s_, wt * scale) for s_, wt in zip(rest["symbol"], rest["weight"])]
        out.append(pd.DataFrame(rows, columns=["symbol", "weight"]).assign(date=d))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame(columns=["date", "symbol", "weight"])


def read_weights(lake_dir: Path, underlying: str) -> pd.DataFrame:
    """Dated index weights of `underlying` (lake/reference/index_weights.parquet, SCRUM-183): date, symbol (lake symbol, e.g. HDFCBANK.NS),
    weight (fraction), known_at (that day's close).  Empty when the collector has not run."""
    p = Path(lake_dir) / "reference" / "index_weights.parquet"
    if not p.exists():
        return pd.DataFrame(columns=["date", "symbol", "weight", "known_at"])
    w = pd.read_parquet(p)
    names = set(INDEX_NAMES.get(underlying, (underlying,)))
    w = w[w["index"].map(norm_index).isin(names)].copy()
    col = "weight_pct" if "weight_pct" in w.columns else "weight"
    w["weight"] = pd.to_numeric(w[col], errors="coerce") / (100.0 if col == "weight_pct" else 1.0)
    w["symbol"] = w["symbol"].astype(str).map(lambda x: x if "." in x else f"{x}.NS")
    w["date"] = pd.to_datetime(w["date"]).dt.date
    w = blend_weights(w)
    w["known_at"] = pd.to_datetime(w["date"]) + pd.Timedelta(hours=10)
    return w[["date", "symbol", "weight", "known_at"]]


def read_rates(lake_dir: Path) -> pd.DataFrame:
    """lake/reference/rates.parquet (SCRUM-186): date, series, value_pct.  Empty when the collector has not run."""
    p = Path(lake_dir) / "reference" / "rates.parquet"
    if not p.exists():
        return pd.DataFrame(columns=["date", "series", "value_pct"])
    return pd.read_parquet(p, columns=["date", "series", "value_pct"])


def read_events() -> pd.DataFrame:
    try:
        from data_layer import market_events
        ev = market_events.load()
    except Exception:                                                     # noqa: BLE001 -- events are optional context
        return pd.DataFrame(columns=["date", "kind", "time_ist", "description"])
    return pd.DataFrame([{"date": e.day, "kind": e.kind, "time_ist": e.time_ist.strftime("%H:%M") if e.time_ist else "",
                          "description": e.description} for e in ev])


def load_raw(lake_dir: Path, underlying: str, d0: date, d1: date, option_from: Optional[date] = None, ticks: bool = True,
             stocks: bool = True, threads: Optional[int] = None, stocks_from: Optional[date] = None) -> dict:
    """`stocks=False` skips the minutes of the constituents (only the basket signals, which are research signals, read them); `threads` limits the cores.
    `stocks_from` starts the constituents' minutes later than d0 (SCRUM-284: pass 2 reads the index from 2022 for the HAR forecasts, and the
    constituents over the same range were ~6.4 M rows, which took the BANKNIFTY nightly past its memory cap)."""
    con = connect(threads)
    idx = INDEX_SYMBOL[underlying]
    index_1m = read_bars(lake_dir, d0, d1, "symbol = ?", [idx], con)
    vix_1m = read_bars(lake_dir, d0, d1, "symbol = ?", [VIX_SYMBOL], con)
    fut_1m = read_bars(lake_dir, d0, d1, "regexp_matches(symbol, ?)", [f"^{underlying}_FUT_"], con)
    opt_1m = read_bars(lake_dir, option_from or d0, d1, "regexp_matches(symbol, ?)", [f"^{underlying}_[0-9.]+_(CE|PE)_"], con)
    if len(opt_1m):
        first = range_from(underlying, pd.to_datetime(opt_1m["ts"].min()).date())
        before = read_bars(lake_dir, first, d0 - timedelta(days=1), "symbol = ?", [idx], con) if first < d0 else index_1m.iloc[:0]
        opt_1m = knowable_strikes(opt_1m, pd.concat([before, index_1m], ignore_index=True) if len(before) else index_1m, underlying)
    weights = read_weights(lake_dir, underlying)
    stocks_1m = pd.DataFrame(columns=["ts", "symbol", "open", "high", "low", "close", "volume"])
    if len(weights) and stocks:
        top = weights.sort_values("weight", ascending=False).groupby("date").head(TOP_N_STOCKS)
        syms = sorted(set(top["symbol"]))
        stocks_1m = read_bars(lake_dir, max(d0, stocks_from or d0), d1, "list_contains(?, symbol)", [syms], con)
    raw = {"index_1m": index_1m, "vix_1m": vix_1m, "fut_1m": fut_1m, "opt_1m": opt_1m, "contracts": read_contracts(lake_dir, underlying),
           "participant": read_participant(lake_dir), "events": read_events(), "weights": weights, "stocks_1m": stocks_1m,
           "rates": read_rates(lake_dir)}
    if ticks:
        t = read_ticks(lake_dir, option_from or d0, d1, "regexp_matches(symbol, ?)", [f"^{underlying}_([0-9.]+_(CE|PE)|FUT)_"], con)
        for c in ("ts", "fts"):
            if c in t.columns:
                t[c] = pd.to_datetime(t[c])
        if len(t) and t["fts"].isna().all():
            t["fts"] = t["ts"]
        raw["ticks_fo"] = t
    for k in ("index_1m", "vix_1m", "fut_1m", "opt_1m", "stocks_1m"):
        raw[k]["ts"] = pd.to_datetime(raw[k]["ts"])
    return raw
