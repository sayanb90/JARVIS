"""
JARVIS admin: data browser, read-only SQL console and the subscription list, at /admin on the viewer's host.

Separate from the TensorT Labs admin console (its own repo and subdomain).  Off unless ADMIN_USER and ADMIN_PASSWORD
are set; then every /admin path needs those credentials (HTTP Basic, over HTTPS via the reverse proxy).

Tables are grouped into services, the way a kdb+ setup splits them across ports.  Here they are only a catalog:
the data stays one Parquet lake read by DuckDB, so a "service" is a schema name, not a process.

The catalog is vendor-neutral: a table is named for what it holds, never for who supplied it, and each table says which vendor(s)
provide it (a `vendor` attribute, and a `vendor` column where one table holds several vendors' rows).  A new data source is a new
vendor on an existing table, not a new table.

  reference     universe, instrument tables, F&O watchlist and contracts, company profiles, corporate actions, FX rates
  market        raw ticks (live feed), stored 1- and 5-minute candles, legacy 1-second bars
  aggregates    daily OHLC, 1-second and 1-minute bars derived from ticks (per day)
  fundamentals  statement and ratio items from every vendor, income statement, balance sheet, cash flow, pillar metrics
  indices       global index constituents (US, UK, EU, Japan, Korea, Taiwan, Singapore, China, Hong Kong) and the rejects
  operations    fetch logs of every vendor, fundamentals completeness
  signals       every stored signal and the live rows; analytics: option chain, at-the-money table, trial log.  Query tab only (store_tables.py)

Everything is read-only except the subscription list upload, which writes data/universe.local.csv (versioned).
SQL runs in a DuckDB sandbox: one SELECT statement, reads only inside the lake and the signal store's
tables, configuration locked, row, time and memory limits.  Pages are fetched one at a time, so opening page 2 of a day of ticks reads 200 rows, not the day.
"""

from __future__ import annotations

import base64
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from data_layer import jobrun, tick_store, universe_files, universe as uni
from data_layer import lake as lake_mod
from data_layer.query import Lake
from data_layer.upstox import fo_instruments as fo

from . import query_filter, reduced, store_tables

log = logging.getLogger("jarvis.admin")
STATIC = Path(__file__).parent / "static"
IST = timezone(timedelta(hours=5, minutes=30))
PAGE_SIZES = (50, 100, 200, 500)
QUERY_TIMEOUT_S = 20.0
VALUES_TIMEOUT_S, VALUES_MAX = 5.0, 300              # the list of values offered next to a filter
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NAME_RE = re.compile(r"^[a-z0-9_]{1,40}$")
TABLE_RE = re.compile(r"^[a-z]{1,40}\.[a-z0-9_]{1,80}$")
SYMBOL_RE = re.compile(r"^[A-Za-z0-9&._|-]{1,40}$")
SERVICES = [("reference", "Reference"), ("market", "Market data"), ("aggregates", "Aggregates"), ("fundamentals", "Fundamentals"),
            ("indices", "Global indices"), ("operations", "Operations"), ("analytics", "Analytics")]


NEWEST_FIRST = ("reference.rates", "reference.corporate_actions")      # dated rows, but not a full set every day
# not all updated on the same day: one latest day for the table would hide the others
LATEST_PER = {"reference.index_weights": "index", "reference.fx_rates": "currency", "aggregates.ohlc_daily": "market",
              "market.candles_1m": "market", "analytics.option_chain": "underlying", "analytics.atm": "underlying"}


@dataclass(frozen=True)
class Table:
    service: str
    name: str
    title: str
    about: str
    kind: str                  # days: lake/<dir>/date=YYYY-MM-DD/*.parquet | file: one parquet | years: lake/<dir>/year=YYYY/*.parquet (ohlc: ohlc.parquet) | frame: CSV | derived | union: several vendors' files
    location: str = ""         # relative to the lake (days, file, years) or a loader key (frame)
    time_col: str | None = None
    width_s: int = 0           # derived bars width
    vendor: str = ""           # who supplies it ("Upstox", "Yahoo", "Upstox · Yahoo", "Internal" ...): shown in the viewer, never part of a table name
    vendor_sql: str | None = None   # a SQL expression adding a `vendor` column when one table holds several vendors' rows
    parts: tuple = ()          # kind "union": ((vendor, file under the lake, "SELECT ... FROM {src}" mapping to the table's columns), ...)


# One row per normalized item, whoever supplied it.  Each vendor's file is mapped onto the same columns; a column a vendor does not give is NULL.
ITEM_PARTS = (
    ("Yahoo", "yf_fundamentals/versions.parquet",
     "SELECT 'Yahoo' AS vendor, symbol, CAST(NULL AS VARCHAR) AS isin, statement AS section, item, CAST(period_end AS VARCHAR) AS period, "
     "CAST(value AS DOUBLE) AS value, CAST(NULL AS VARCHAR) AS text, CAST(NULL AS DOUBLE) AS \"change\", currency, first_seen, last_seen FROM {src}"),
    ("Upstox", "upstox_fundamentals/versions.parquet",
     "SELECT 'Upstox' AS vendor, CAST(NULL AS VARCHAR) AS symbol, isin, endpoint AS section, item, CAST(period AS VARCHAR) AS period, "
     "CAST(value AS DOUBLE) AS value, CAST(text AS VARCHAR) AS text, CAST(\"change\" AS DOUBLE) AS \"change\", CAST(NULL AS VARCHAR) AS currency, first_seen, last_seen FROM {src}"),
)
LOG_PARTS = (
    ("Yahoo", "yf_fundamentals/fetch_log.parquet",
     "SELECT 'Yahoo' AS vendor, 'fundamentals' AS dataset, symbol, CAST(NULL AS VARCHAR) AS isin, part AS endpoint, fetched_at, ok, "
     "CAST(error_class AS VARCHAR) AS error_class, CAST(NULL AS BIGINT) AS status, CAST(rows AS BIGINT) AS rows, attempts, latency_s, message FROM {src}"),
    ("Upstox", "upstox_fundamentals/fetch_log.parquet",
     "SELECT 'Upstox' AS vendor, 'fundamentals' AS dataset, symbol, isin, endpoint, fetched_at, ok, CAST(error_code AS VARCHAR) AS error_class, "
     "CAST(status AS BIGINT) AS status, CAST(rows AS BIGINT) AS rows, attempts, latency_s, error_message AS message FROM {src}"),
)

CATALOG = [
    Table("reference", "universe", "Equity universe", "Instruments the collectors follow (all markets; India is the live feed's list).", "frame", "universe", vendor="Internal"),
    Table("reference", "eq_instruments", "NSE equity instruments", "Every NSE cash-equity listing: ticker, ISIN, instrument key.", "file", "instruments/eq.parquet", vendor="Upstox"),
    Table("reference", "fo_contracts", "F&O contracts", "Every futures and options contract seen, expired ones kept.", "file", "instruments/fo.parquet", vendor="Upstox"),
    Table("reference", "fo_watchlist", "F&O watchlist", "Underlyings and the expiry/strike window to collect.", "frame", "fo_watchlist", vendor="Internal"),
    Table("reference", "fo_selected", "F&O selected contracts", "Today's contracts chosen from the watchlist (what the derivatives feed subscribes).", "frame", "fo_selected", vendor="Internal"),
    Table("reference", "company_profile", "Company profiles", "One row per symbol: price and reporting currency, market cap, shares, sector, type, name, exchange.",
          "file", "yf_fundamentals/profile.parquet", vendor="Yahoo"),
    Table("reference", "corporate_actions", "Dividends and splits", "Corporate actions per symbol and date: kind (dividend or split) and value.",
          "file", "yf_fundamentals/actions.parquet", vendor="Yahoo"),
    Table("reference", "index_weights", "Index weights", "Members of the NSE option indices and their weights, as dated snapshots: official top ten and an approximate full list.",
          "file", "reference/index_weights.parquet", "date", vendor="NSE"),
    Table("reference", "rates", "Money-market rates", "Policy repo rate and corridor, call money range and T-bill cut-offs each day; overnight MIBOR when loaded from a file.",
          "file", "reference/rates.parquet", "date", vendor="RBI · FBIL"),
    Table("reference", "fx_rates", "FX rates", "Daily closes of the currency pairs, as US dollars per unit of each currency, used to convert statements into the price's currency.",
          "file", "fx/rates.parquet", vendor="Yahoo"),
    Table("market", "ticks", "Ticks", "Every update from the live feed: last price, cumulative volume, best bid/ask and sizes, open interest.", "days", "ticks", "ts", vendor="Upstox"),
    Table("market", "candles_1m", "1-minute candles", "Stored one-minute candles: India from the exchange candle service, other markets from the daily bars job.", "days", "bars/interval=1m", "ts",
          vendor="Upstox · Yahoo", vendor_sql="CASE WHEN market = 'IN' THEN 'Upstox' ELSE 'Yahoo' END"),
    Table("market", "candles_5m", "5-minute candles", "Regular-session candles, one folder per UTC day, kept for about 60 days.", "days", "bars/interval=5m", "ts", vendor="Yahoo"),
    Table("market", "participant_oi", "Participant open interest", "Contracts held long and short at the close by Client, DII, FII and Pro, per instrument type (index options for all indices together).",
          "file", "positioning/participant_oi.parquet", "date", vendor="NSE"),
    Table("market", "participant_volume", "Participant volume", "Contracts traded long and short in the day by Client, DII, FII and Pro, per instrument type.",
          "file", "positioning/participant_volume.parquet", "date", vendor="NSE"),
    Table("market", "fii_derivatives", "FII derivatives", "FII buying, selling and open interest each day: contracts and crores for index and stock futures and options, by index from 2023.",
          "file", "positioning/fii_derivatives.parquet", "date", vendor="NSE"),
    Table("market", "delivery", "Delivery", "Every NSE equity's daily OHLC, volume, trades and the quantity and share delivered (not squared off), from October 2019.",
          "file", "market_files/delivery.parquet", "date", vendor="NSE"),
    Table("market", "ban_list", "F&O ban list", "Stocks in the F&O ban period each trade date (open interest above 95 % of the market-wide limit).",
          "file", "market_files/ban_list.parquet", "date", vendor="NSE"),
    Table("market", "combined_oi", "Combined OI and MWPL", "Each F&O stock's combined open interest against its market-wide position limit, and the limit for the next day.",
          "file", "market_files/combined_oi.parquet", "date", vendor="NSE"),
    Table("market", "short_selling", "Short selling", "Shares sold short per stock and trade date, as disclosed by NSE (the report date is a few days later).",
          "file", "market_files/short_selling.parquet", "date", vendor="NSE"),
    Table("market", "bulk_deals", "Bulk deals", "Trades above 0.5 % of a company's shares: client, side, quantity and price.",
          "file", "market_files/bulk_deals.parquet", "date", vendor="NSE"),
    Table("market", "block_deals", "Block deals", "Block-window trades: client, side, quantity and price.",
          "file", "market_files/block_deals.parquet", "date", vendor="NSE"),
    Table("market", "eod_fo", "F&O end of day", "Every futures and options contract each trading day from 2015: OHLC, settlement, OI, contracts traded, turnover.",
          "years", "eod_fo", "date", vendor="NSE"),
    Table("market", "bars_1s_legacy", "1-second bars (legacy)", "Bars written by the feed before it stored raw ticks.", "days", "bars/interval=1s", "ts", vendor="Upstox"),
    Table("aggregates", "ohlc_daily", "Daily OHLC", "Daily bars for every market, adjusted for splits and dividends by the vendor.", "years", "ohlc", "date", vendor="Yahoo"),
    Table("aggregates", "bars_1s", "1-second bars", "Derived from the day's ticks on read.", "derived", "ticks", "ts", 1, vendor="Upstox"),
    Table("aggregates", "bars_1m", "1-minute bars", "Derived from the day's ticks on read.", "derived", "ticks", "ts", 60, vendor="Upstox"),
    Table("fundamentals", "items", "Fundamental items", "Every statement line, ratio, holding and corporate-action item from every vendor, with the day we first and last "
          "saw each value (a restated value is a new row).", "union", vendor="Upstox · Yahoo", parts=ITEM_PARTS),
    Table("fundamentals", "income_statement", "Income statement", "Revenue, net income and EBIT per fiscal year (reporting currency).",
          "file", "fundamentals/income_statement.parquet", "date", vendor="Yahoo"),
    Table("fundamentals", "balance_sheet", "Balance sheet", "Assets, liabilities, long-term debt and equity per fiscal year.",
          "file", "fundamentals/balance_sheet.parquet", "date", vendor="Yahoo"),
    Table("fundamentals", "cash_flow", "Cash flow", "Free cash flow per fiscal year.", "file", "fundamentals/cash_flow.parquet", "date", vendor="Yahoo"),
    Table("fundamentals", "ratios", "Ratios", "ROIC (computed from EBIT, tax rate and invested capital) and share count per fiscal year.", "file",
          "fundamentals/ratios.parquet", "date", vendor="Yahoo"),
    Table("fundamentals", "pillar_metrics", "Pillar metrics", "One row per stock in its price's currency: averages, latest values, ROIC, periods used, currencies, FX rate and flags.",
          "file", "fundamentals/pillar_metrics.parquet", vendor="Yahoo"),
    Table("indices", "constituents", "Index constituents", "Member list of each global index: code, name, market, exchange, sector and the symbol the collectors use.",
          "frame", "index_members", vendor="Public index lists"),
    Table("indices", "rejected_constituents", "Rejected constituents", "Symbols or codes dropped while building the universe, with the index and the reason.",
          "frame", "index_rejects", vendor="Public index lists"),
    Table("operations", "fetch_log", "Fetch log", "One row per call to a data vendor: vendor, dataset, symbol or ISIN, endpoint, time, result, attempts and latency.",
          "union", vendor="Upstox · Yahoo", parts=LOG_PARTS),
    Table("operations", "fundamentals_completeness", "Fundamentals completeness", "Per symbol: status (complete, short, incomplete, gap, stale, fetch_failed, pending, no_data) "
          "and the items or years missing.", "file", "yf_fundamentals/completeness.parquet", vendor="Yahoo"),
]
BY_KEY = {(t.service, t.name): t for t in CATALOG}


def _ist_today() -> date:
    return datetime.now(IST).date()


def _safe(v):
    if v is None or v is pd.NaT or v is pd.NA:
        return None
    if isinstance(v, float):
        return v if np.isfinite(v) else None
    if isinstance(v, (np.floating,)):
        return _safe(float(v))
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, np.bool_):              # a true/false column with empty values: DuckDB gives pandas' nullable boolean
        return bool(v)
    if isinstance(v, (pd.Timestamp, datetime)):
        return v.isoformat(sep=" ", timespec="milliseconds" if v.microsecond else "seconds")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, (list, tuple, dict)):
        return str(v)
    return v


def _rows(df: pd.DataFrame) -> list[list]:
    return [[_safe(v) for v in row] for row in df.itertuples(index=False, name=None)]


class Catalog:
    """Where each table's files are, which days exist, and the SQL that reads one page of it."""

    def __init__(self, lake_dir: Path, data_dir: Path, store_dir: Path | None = None) -> None:
        self.lake, self.data, self.store = Path(lake_dir), Path(data_dir), store_dir

    # -- discovery ----------------------------------------------------------
    def days(self, t: Table) -> list[str]:
        if t.location == "ticks":                      # raw ticks: one folder per segment and day, or the older single folder (SCRUM-133)
            return sorted(tick_store.tick_days(self.lake), reverse=True)
        if t.kind in ("days", "derived"):
            base = self.lake / t.location
            return sorted((p.name.split("=", 1)[1] for p in base.glob("date=*") if any(p.glob("*.parquet"))), reverse=True)
        return []

    def files(self, t: Table, day: str | None = None) -> list[Path]:
        if t.location == "ticks":
            return tick_store.day_files(self.lake, day) if day else [f for d in sorted(tick_store.tick_days(self.lake)) for f in tick_store.day_files(self.lake, d)]
        if t.kind in ("days", "derived"):
            return sorted((self.lake / t.location / f"date={day}").glob("*.parquet")) if day else \
                sorted((self.lake / t.location).glob("date=*/*.parquet"))
        if t.kind == "file":
            p = self.lake / t.location
            return [p] if p.exists() else []
        if t.kind == "years":
            return sorted((self.lake / t.location).glob("year=*/ohlc.parquet" if t.location == "ohlc" else "year=*/*.parquet"))
        if t.kind == "union":
            return [self.lake / loc for _, loc, _ in t.parts if (self.lake / loc).exists()]
        return []

    def frame(self, t: Table) -> pd.DataFrame:
        try:
            if t.location == "universe":
                df = pd.DataFrame(universe_files.read_universe(None))
                if len(df):
                    df["source"] = universe_files.active_universe_csv().name
                return df
            if t.location == "fo_watchlist":
                p = self.data / "fo_watchlist.csv"
                return pd.read_csv(p) if p.exists() else pd.DataFrame()
            if t.location == "fo_selected":
                p = self.data / "fo_universe.csv"
                return pd.read_csv(p) if p.exists() else pd.DataFrame()
            if t.location == "index_members":           # the build writes a '#' header line above the CSV
                p = self.data / "universe_global.csv"
                return pd.read_csv(p, comment="#") if p.exists() else pd.DataFrame()
            if t.location == "index_rejects":
                p = self.data / "index_sources" / "_rejects.csv"
                return pd.read_csv(p) if p.exists() else pd.DataFrame()
        except Exception as exc:                       # noqa: BLE001 -- a bad CSV shows as an empty table, not a 500
            log.warning("could not read %s: %s", t.location, exc)
        return pd.DataFrame()

    def available(self, t: Table) -> bool:
        if t.kind == "frame":
            return not self.frame(t).empty
        return bool(self.files(t))

    def file_rows(self, files: list[Path]) -> int:
        n = 0
        for f in files:
            try:
                n += pq.ParquetFile(f).metadata.num_rows       # footer only: no data read
            except Exception:                                  # noqa: BLE001 -- a file being written right now
                pass
        return n

    # -- one table as SQL -----------------------------------------------------
    @staticmethod
    def _q(p: Path) -> str:
        return "'" + str(p).replace("'", "''") + "'"

    def union_sql(self, t: Table) -> str | None:
        """The vendors' files mapped onto the table's columns, one SELECT per vendor that has data."""
        sel = [select.format(src=f"read_parquet({self._q(self.lake / loc)}, union_by_name=true, hive_partitioning=false)")
               for _, loc, select in t.parts if (self.lake / loc).exists()]
        return " UNION ALL BY NAME ".join(sel) or None

    def source_sql(self, t: Table, day: str | None) -> str | None:
        files = self.files(t, day)
        if t.kind == "union":
            u = self.union_sql(t)
            return f"({u}) AS u" if u else None
        if t.kind in ("days", "file", "years"):
            if not files:
                return None
            src = f"read_parquet([{', '.join(self._q(f) for f in files)}], union_by_name=true, hive_partitioning=false)"
            return f"(SELECT *, {t.vendor_sql} AS vendor FROM {src}) AS v" if t.vendor_sql else src
        if t.kind == "derived":
            if not day or not files:
                return None
            return Lake._ticks_bars_sql(files, t.width_s)
        return None


class Sandbox:
    """A DuckDB connection that sees each table as <service>.<name> and can read nothing outside the lake and the signal store's tables."""

    def __init__(self, cat: Catalog, memory: str = "1GB", threads: int = 2) -> None:
        self.con = duckdb.connect(config={"threads": threads, "memory_limit": memory})
        self.views: dict[str, list[str]] = {}
        for svc in dict.fromkeys([s for s, _ in SERVICES] + list(store_tables.SCHEMAS)):
            self.con.execute(f"CREATE SCHEMA {svc}")
        self.store = store_tables.StoreTables(cat.store)
        self._made: set[str] = set()                   # store views made so far: only those a query names (_store_views)
        for t in CATALOG:
            sql = None
            if t.kind == "days" and cat.files(t):
                layouts = [cat.lake / t.location / "date=*" / "*.parquet"]
                if t.location == "ticks":                  # the segment layout too: each layout read with its own folder-name columns
                    layouts.append(cat.lake / t.location / "segment=*" / "date=*" / "*.parquet")
                parts = [f"SELECT * FROM read_parquet({cat._q(g)}, hive_partitioning=true, union_by_name=true)"
                         for g in layouts if any(cat.lake.glob(str(g.relative_to(cat.lake))))]
                sql = " UNION ALL BY NAME ".join(parts)
                if sql and t.vendor_sql:
                    sql = f"SELECT *, {t.vendor_sql} AS vendor FROM ({sql})"
            elif t.kind == "union":
                sql = cat.union_sql(t)
            elif t.kind in ("file", "years") and cat.files(t):
                sql = f"SELECT * FROM {cat.source_sql(t, None)}"
            elif t.kind == "frame":
                df = cat.frame(t)
                if not df.empty:
                    self.con.register(f"_frame_{t.name}", df)
                    sql = f"SELECT * FROM _frame_{t.name}"
            if sql:
                self.con.execute(f"CREATE VIEW {t.service}.{t.name} AS {sql}")
                cols = [r[0] for r in self.con.execute(f"DESCRIBE {t.service}.{t.name}").fetchall()]
                self.views[f"{t.service}.{t.name}"] = cols
        dirs = [cat.lake.resolve(), *self.store.allowed_directories()]
        self.con.execute(f"SET allowed_directories=[{', '.join(cat._q(d) for d in dirs)}]")
        if self.store.allowed_paths():
            self.con.execute(f"SET allowed_paths=[{', '.join(cat._q(p) for p in self.store.allowed_paths())}]")
        self.con.execute("SET enable_external_access=false")
        self.con.execute("SET lock_configuration=true")

    def open_sql(self, name: str, latest: bool = True) -> str | None:
        """The query that opens a table on its raw rows: every column of the latest day (of each index, market or currency where those
        are not updated together, see LATEST_PER).  Tables with only a few rows a day (a signal's daily rows, rates,
        statements) and tables without a day come whole, newest first.  `latest=False`: every day.  None: no such table."""
        in_store = name in self.store.tables()
        cols = self.store.columns_of(name) if in_store else self.views.get(name)
        if cols is None:
            return None
        schema, table = name.split(".")
        what = "*"
        if in_store and table.endswith("_ticks") and cols:       # the shared column set is mostly empty for one signal: name the columns that hold a value
            reserved = {r[0] for r in self.con.execute("SELECT keyword_name FROM duckdb_keywords() WHERE keyword_category = 'reserved'").fetchall()}
            what = ", ".join(f'"{c}"' if c in reserved else c for c in cols)
        sql = f"SELECT {what}\nFROM {name}"
        daily_signal = in_store and schema == "signals" and table != "live" and not table.endswith(("_ticks", "_candles"))
        if "date" in cols and not (daily_signal or schema == "fundamentals" or name in NEWEST_FIRST):
            if not latest:
                return sql
            per = LATEST_PER.get(name) or ("underlying" if in_store and table.endswith("_candles") else None)
            if per in cols:
                c = f'"{per}"' if per == "index" else per
                return f"{sql}\nWHERE ({c}, date) IN (SELECT {c}, max(date) FROM {name} GROUP BY {c})"
            return f"{sql}\nWHERE date = (SELECT max(date) FROM {name})"
        order = [c for c in ("date", "known_at", "at", "fetched_at") if c in cols]
        return f"{sql}\nORDER BY {', '.join(f'\"{c}\" DESC' if c == 'at' else f'{c} DESC' for c in order)}" if order else sql

    def every_day(self, sql: str) -> str:
        """The query of a table on its latest day (open_sql) without that condition, for a filter on the date; any other query as it is."""
        m = re.search(r"\nFROM ([a-z]+\.[a-z0-9_]+)\nWHERE ", sql)
        return self.open_sql(m[1], latest=False) if m and sql == self.open_sql(m[1]) else sql

    def types(self, sql: str) -> dict[str, str]:
        """Column name -> type of a query's result; the query itself is not run."""
        df = self.run(f"DESCRIBE SELECT * FROM (\n{sql}\n) AS q")
        return dict(zip(df["column_name"], df["column_type"]))

    def _store_views(self, sql: str) -> None:
        for name in self.store.named_in(sql):
            if name not in self._made:
                self.con.execute(f"CREATE VIEW {name} AS {self.store.sql(name)}")
                self._made.add(name)

    def run(self, sql: str, params: list | None = None, timeout: float = QUERY_TIMEOUT_S) -> pd.DataFrame:
        timer = threading.Timer(timeout, self.con.interrupt)
        timer.start()
        try:
            self._store_views(sql)
            return self.con.execute(sql, params or []).df()
        except duckdb.InterruptException:
            raise HTTPException(408, f"query stopped after {timeout:.0f} s; filter by date or symbol, or aggregate first")
        finally:
            timer.cancel()


def validate_select(sql: str) -> str:
    """One read-only SELECT (or WITH ... SELECT); anything else is refused before it runs."""
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        raise HTTPException(422, "empty query")
    if len(sql) > 20_000:
        raise HTTPException(422, "query too long")
    try:
        stmts = duckdb.extract_statements(sql)
    except duckdb.Error as exc:
        raise HTTPException(422, f"syntax error: {str(exc).splitlines()[0][:300]}")
    if len(stmts) != 1:
        raise HTTPException(422, "one statement at a time")
    if stmts[0].type != duckdb.StatementType.SELECT:
        raise HTTPException(422, f"read-only console: {stmts[0].type.name} statements are not allowed, only SELECT")
    return sql


def credentials() -> tuple[str | None, str | None]:
    """The one login of the viewer and /admin (SCRUM-202): WEBAPP_USER/WEBAPP_PASSWORD; ADMIN_USER/ADMIN_PASSWORD only when those are
    not both set (the older arrangement).  Both pairs empty: no login exists, so /admin is not served at all."""
    import os
    u, p = os.getenv("WEBAPP_USER"), os.getenv("WEBAPP_PASSWORD")
    if u and p:
        return u, p
    return os.getenv("ADMIN_USER"), os.getenv("ADMIN_PASSWORD")


def admin_router(lake_dir: Path, data_dir: Path | None = None, store_dir: Path | None = None) -> APIRouter | None:
    user, password = credentials()
    if not (user and password):
        return None                                   # admin off: /admin is simply not there (admin is never served without a login)
    data_dir = Path(data_dir or lake_mod.DATA_DIR)
    cat = Catalog(lake_dir, data_dir, reduced.resolve_store(store_dir))

    def auth(request: Request) -> None:
        header = request.headers.get("authorization", "")
        ok = False
        if header.lower().startswith("basic "):
            try:
                u, _, p = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(u, user) & secrets.compare_digest(p, password)
            except Exception:                         # noqa: BLE001
                ok = False
        if not ok:
            time.sleep(0.5)                           # slows password guessing; the proxy rate-limits as well
            raise HTTPException(401, "authentication required", headers={"WWW-Authenticate": 'Basic realm="JARVIS admin"'})

    def same_origin(request: Request) -> None:
        # a page on another site cannot set this header without a CORS preflight, which this app never answers:
        # so a logged-in browser cannot be tricked into changing the subscription list
        if request.headers.get("x-jarvis-admin") != "1":
            raise HTTPException(403, "missing admin header")

    r = APIRouter(prefix="/admin", dependencies=[Depends(auth)], include_in_schema=False)
    noindex = {"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"}

    def table_or_404(service: str, name: str) -> Table:
        if not (NAME_RE.match(service) and NAME_RE.match(name)) or (service, name) not in BY_KEY:
            raise HTTPException(404, "no such table")
        return BY_KEY[(service, name)]

    # -- pages ----------------------------------------------------------------
    @r.get("")
    @r.get("/")
    def page():
        return FileResponse(STATIC / "admin.html", headers=noindex)

    @r.get("/static/{name}")
    def asset(name: str):
        if name not in ("admin.js", "admin.css", "style.css"):     # served here too: the viewer's own /static may sit behind other credentials
            raise HTTPException(404)
        return FileResponse(STATIC / name, headers=noindex)

    # -- catalog ----------------------------------------------------------------
    @r.get("/api/catalog")
    def catalog():
        out = []
        for svc, title in SERVICES:
            tables = []
            for t in [t for t in CATALOG if t.service == svc]:
                days = cat.days(t)
                tables.append({"name": t.name, "title": t.title, "about": t.about, "kind": t.kind, "vendor": t.vendor,
                               "vendors": [v.strip() for v in t.vendor.split("·") if v.strip()],
                               "days": days[:400], "available": cat.available(t), "time_col": t.time_col,
                               "query_name": None if t.kind == "derived" else f"{t.service}.{t.name}"})
            out.append({"service": svc, "title": title, "tables": tables})
        return JSONResponse(out, headers=noindex)

    # -- one page of a table --------------------------------------------------------
    @r.get("/api/table")
    def table(service: str, name: str, day: str | None = None, page: int = Query(1, ge=1, le=1_000_000),
              size: int = Query(200), symbol: str | None = None, order: str = Query("stored")):
        t = table_or_404(service, name)
        if size not in PAGE_SIZES:
            raise HTTPException(422, f"size must be one of {PAGE_SIZES}")
        if order not in ("stored", "asc", "desc"):
            raise HTTPException(422, "order must be stored, asc or desc")
        if symbol and not SYMBOL_RE.match(symbol):
            raise HTTPException(422, "invalid symbol")
        if t.kind in ("days", "derived"):
            days = cat.days(t)
            if day is None:
                day = days[0] if days else None
            elif not DATE_RE.match(day):
                raise HTTPException(422, "day must be YYYY-MM-DD")
        else:
            day = None
        t0 = time.perf_counter()
        sb = Sandbox(cat)
        if t.kind == "frame":
            df = cat.frame(t)
            if df.empty:
                return {"columns": [], "rows": [], "total": 0, "page": 1, "pages": 0, "day": day, "elapsed_ms": 0}
            sb.con.register("_frame", df)
            src = "_frame"
        else:
            src = cat.source_sql(t, day)
            if src is None:
                return {"columns": [], "rows": [], "total": 0, "page": 1, "pages": 0, "day": day, "elapsed_ms": 0}
        where, params = [], []
        cols = [c[0] for c in sb.con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()]
        if symbol:
            if "symbol" not in cols:
                raise HTTPException(422, "this table has no symbol column")
            where.append("symbol = ?"); params.append(symbol)
        star = "* EXCLUDE (date)" if t.kind == "days" and "date" in cols else "*"   # the day is already chosen above
        sql = f"SELECT {star} FROM {src}" + (f" WHERE {' AND '.join(where)}" if where else "")
        tc = t.time_col if t.time_col in cols else None
        if order != "stored" and tc:
            sql += f' ORDER BY "{tc}" {"DESC" if order == "desc" else "ASC"}'
        # total: from the Parquet footers when nothing is filtered (reads no data), else a count of the filter
        if not where and t.kind in ("days", "file", "years", "union"):
            total = cat.file_rows(cat.files(t, day))
        else:
            total = int(sb.run(f"SELECT count(*) AS n FROM ({sql})", params)["n"].iloc[0])
        pages = max(1, -(-total // size))
        page = min(page, pages)
        df = sb.run(f"SELECT * FROM ({sql}) LIMIT {size} OFFSET {(page - 1) * size}", params)
        return JSONResponse({"columns": list(df.columns), "rows": _rows(df), "total": total, "page": page, "pages": pages,
                             "size": size, "day": day, "elapsed_ms": round((time.perf_counter() - t0) * 1000)}, headers=noindex)

    # -- read-only SQL ----------------------------------------------------------
    # -- jobs (Autosys style): the crontab, each job's state from its heartbeat records, and a log tail ---------------------------------
    root = data_dir.parent

    def job_states():
        return jobrun.states(jobrun.load_jobs(root)[0], jobrun.load_runs(root), root=root)

    watch_cache: dict = {}                       # the data panel only: 15 s (job states stay fresh, so a start or stop shows at once)

    def signal_store() -> Path:
        import os
        env = os.getenv("JARVIS_SIGNAL_STORE")
        if env:
            return Path(env)
        local = root / "store"
        return local if (local / "live").is_dir() else Path("/srv/jarvis-research/store")

    def watched() -> list:
        """Each job with its heartbeat (ms), what it wrote and its check (data_layer/jobwatch.py: log tails, heartbeat files, a summary.json; never
        tick or signal data)."""
        from data_layer import jobwatch
        return jobwatch.annotate(job_states(), root, signal_store(), lake_dir)

    @r.get("/api/jobs")
    def jobs():
        rows = watched()
        counts: dict[str, int] = {}
        for s in rows:
            counts[s["state"]] = counts.get(s["state"], 0) + 1
        checks = {t: sum(1 for s in rows if s.get("check_tag") == t) for t in ("PASS", "WARN", "FAIL")}
        return JSONResponse({"now": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), "counts": counts, "checks": checks, "jobs": rows,
                             "control": control_on(), "source": jobrun.load_jobs(root)[1]}, headers=noindex)

    @r.get("/api/jobs/data")
    def jobs_data():
        """The Data health panel: the newest end-of-day tick statistics against the last 20 sessions, and today's pace (data_layer/tick_stats.py)."""
        import time as _t
        from data_layer import jobwatch
        hit = watch_cache.get("data")
        if not hit or _t.monotonic() - hit[0] >= 15:
            hit = watch_cache["data"] = (_t.monotonic(), jobwatch.data_health(lake_dir, watched()))
        return JSONResponse(hit[1], headers=noindex)

    def control_on() -> bool:
        import os
        return os.getenv("JARVIS_JOB_CONTROL", "").strip().lower() in ("1", "true", "yes", "on")

    # Re-entering the password for every start/stop (an accidental click, or a browser left logged in, must not run a job).  The
    # browser sends it in the X-Jarvis-Confirm header as base64(user:password); 5 wrong tries in 5 minutes lock the actions for that time.
    bad_confirms: list[float] = []
    confirm_lock = threading.Lock()

    def confirm_password(request: Request) -> None:
        now = time.monotonic()
        with confirm_lock:
            bad_confirms[:] = [x for x in bad_confirms if now - x < 300]
            if len(bad_confirms) >= 5:
                raise HTTPException(429, "too many wrong passwords: job control is locked for a few minutes")
        header = request.headers.get("x-jarvis-confirm", "")
        ok = False
        try:
            u, _, p = base64.b64decode(header).decode().partition(":")
            ok = bool(header) and secrets.compare_digest(u, user) & secrets.compare_digest(p, password)
        except Exception:                                 # noqa: BLE001
            ok = False
        if not ok:
            if header:                                    # a wrong password counts towards the lock; a missing one is a page bug, not a guess
                with confirm_lock:
                    bad_confirms.append(now)
            log.warning("admin %s: job control refused, wrong or missing password confirmation", user)
            time.sleep(0.5)
            raise HTTPException(403, "password confirmation failed: enter the admin username and password")

    def require_control() -> None:
        if not control_on():
            raise HTTPException(403, "job control is off: set JARVIS_JOB_CONTROL=1 in .env and restart the viewer")

    def control(name: str, action: str, force: bool = False):
        try:
            if action == "start":
                pid = jobrun.start_job(name, root, by=user)
            else:
                pid = jobrun.stop_job(name, root, force=force)
        except jobrun.ControlError as exc:
            raise HTTPException(404 if str(exc) == "no such job" else 409, str(exc))
        log.warning("admin %s: job %s %s%s (pid/pgid %s)", user, name, action, " --force" if force else "", pid)
        watch_cache.clear()                      # the next poll shows the new state, not a 15 s old one
        return JSONResponse({"ok": True, "name": name, "action": action, "pid": pid}, headers=noindex)

    @r.post("/api/jobs/start", dependencies=[Depends(same_origin), Depends(require_control), Depends(confirm_password)])
    def job_start(body: dict):
        return control(str(body.get("name", ""))[:80], "start")

    @r.post("/api/jobs/stop", dependencies=[Depends(same_origin), Depends(require_control), Depends(confirm_password)])
    def job_stop(body: dict):
        return control(str(body.get("name", ""))[:80], "stop", force=bool(body.get("force")))

    @r.get("/api/jobs/log")
    def job_log(name: str = Query(..., max_length=80), lines: int = Query(200, ge=1, le=jobrun.MAX_TAIL_LINES)):
        job = next((s for s in job_states() if s.name == name), None)          # only a log named in the crontab, never a path from the client
        if job is None:
            raise HTTPException(404, "no such job")
        if not job.log:
            raise HTTPException(404, "this job writes no log file")
        try:
            text = jobrun.tail(job.log, lines, root)
        except FileNotFoundError:
            raise HTTPException(404, "the log file does not exist yet")
        except (ValueError, OSError):
            raise HTTPException(404, "the log cannot be read")
        return JSONResponse({"name": name, "log": job.log, "lines": lines, "text": text}, headers=noindex)

    @r.get("/api/schema")
    def schema():
        sb = Sandbox(cat)
        return JSONResponse({**sb.views, **sb.store.columns()}, headers=noindex)

    @r.get("/api/open")
    def open_table(table: str):
        sql = Sandbox(cat).open_sql(table) if TABLE_RE.match(table) else None
        if sql is None:
            raise HTTPException(404, f"no table named {table[:120]} in the Query tab")
        return JSONResponse({"table": table, "sql": sql}, headers=noindex)

    @r.post("/api/query", dependencies=[Depends(same_origin)])
    async def query(request: Request):
        body = await request.json()
        sql = validate_select(str(body.get("sql", "")))
        page = int(body.get("page", 1) or 1)
        size = int(body.get("size", 200) or 200)
        if size not in PAGE_SIZES or not 1 <= page <= 1_000_000:
            raise HTTPException(422, "bad page or size")
        t0 = time.perf_counter()
        sb = Sandbox(cat)
        try:
            df = sb.run(f"SELECT * FROM ({sql}) AS q LIMIT {size + 1} OFFSET {(page - 1) * size}")
        except HTTPException:
            raise
        except duckdb.Error as exc:
            raise HTTPException(422, str(exc).splitlines()[0][:400])
        more = len(df) > size
        ms = round((time.perf_counter() - t0) * 1000)
        log.info("admin query by %s (%d ms, page %d): %s", user, ms, page, " ".join(sql.split())[:500])
        return JSONResponse({"columns": list(df.columns), "rows": _rows(df.head(size)), "page": page, "size": size,
                             "has_more": more, "elapsed_ms": ms}, headers=noindex)

    @r.post("/api/filter", dependencies=[Depends(same_origin)])
    def filter_query(body: dict = Body(...)):
        """The query with the filters picked on the page written into it (webapp/query_filter.py); nothing is run."""
        sql, filters = validate_select(str(body.get("sql", ""))), body.get("filters")
        if not isinstance(filters, list) or not all(isinstance(f, dict) for f in filters):
            raise HTTPException(422, "filters: a list of column, op and value")
        sb = Sandbox(cat)
        try:
            if any(f.get("column") == "date" for f in filters):
                sql = sb.every_day(sql)                # "date is 15 Dec" on a table opened on its latest day must find 15 Dec
            out = validate_select(query_filter.apply(sql, filters, sb.types(sql)))
            sb.types(out)                              # the new text is a valid query on the same tables
        except (ValueError, duckdb.Error) as exc:
            raise HTTPException(422, str(exc).splitlines()[0][:400])
        return JSONResponse({"sql": out}, headers=noindex)

    @r.post("/api/values", dependencies=[Depends(same_origin)])
    def column_values(body: dict = Body(...)):
        """What a column of the query holds: its kind, and up to VALUES_MAX of its values to choose from (none when they take too long to list)."""
        sql, col = validate_select(str(body.get("sql", ""))), str(body.get("column", ""))
        sb = Sandbox(cat)
        try:
            types = sb.types(sql)
            if col not in types:
                raise HTTPException(422, f"this query has no column named {col[:80]}")
            kind = "date" if col == "date" and query_filter.kind(types[col]) == "time" else query_filter.kind(types[col])
            values: list[str] = []
            if kind not in ("time", "other"):
                c = query_filter.ident(col)
                what = f"CAST({c} AS DATE)" if kind == "date" else c
                src = sb.every_day(sql) if col == "date" else sql
                try:
                    df = sb.run(f"SELECT DISTINCT CAST({what} AS VARCHAR) AS v, {what} AS o FROM (\n{src}\n) AS q WHERE {c} IS NOT NULL "
                                f"ORDER BY o {'DESC' if kind == 'date' else 'ASC'} LIMIT {VALUES_MAX}", timeout=VALUES_TIMEOUT_S)
                    values = [str(v) for v in df["v"]]
                except HTTPException:
                    pass                               # too slow to list: the value is typed instead
        except duckdb.Error as exc:
            raise HTTPException(422, str(exc).splitlines()[0][:400])
        return JSONResponse({"kind": kind, "values": values}, headers=noindex)

    # -- subscription list --------------------------------------------------------
    def today_ticks() -> tuple[str | None, pd.DataFrame]:
        days = cat.days(BY_KEY[("market", "ticks")])
        if not days:
            return None, pd.DataFrame(columns=["symbol", "ticks", "first_tick", "last_tick", "last_price"])
        d = days[0]
        files = ", ".join(cat._q(f) for f in cat.files(BY_KEY[("market", "ticks")], d))
        df = Sandbox(cat).run(f"""
            SELECT symbol, count(*)::BIGINT AS ticks, min(ts) AS first_tick, max(ts) AS last_tick, arg_max(ltp, ts) FILTER (WHERE ltp IS NOT NULL) AS last_price
            FROM read_parquet([{files}], union_by_name=true, hive_partitioning=false) GROUP BY symbol""")
        return d, df

    @r.get("/api/universe")
    def universe_snapshot():
        current = universe_files.read_universe("IN")
        eq = fo.load_eq_table(cat.lake)
        meta = {r.symbol: r for r in eq.itertuples()} if len(eq) else {}
        day, ticks = today_ticks()
        tk = {r.symbol: r for r in ticks.itertuples()}
        rows = []
        for r in current:
            t = r["symbol"][:-3] if r["symbol"].endswith(".NS") else r["symbol"]
            m, k = meta.get(t), tk.get(r["symbol"])
            isin = r.get("isin", "")
            rows.append({"symbol": r["symbol"], "ticker": t, "name": r.get("name") or (m.name if m else ""), "isin": isin,
                         "instrument_key": f"NSE_EQ|{isin}" if uni.ISIN_RE.match(isin) else None,
                         "listed": bool(m) if meta else None, "tick_size": m.tick_size if m else None,
                         "ticks": int(k.ticks) if k else 0, "first_tick": _safe(k.first_tick) if k else None,
                         "last_tick": _safe(k.last_tick) if k else None, "last_price": _safe(k.last_price) if k else None})
        fo_sel = cat.frame(BY_KEY[("reference", "fo_selected")])
        fo_rows = []
        if len(fo_sel):
            grp = fo_sel.groupby(["underlying", "instrument_type"]).size().unstack(fill_value=0)
            exp = fo_sel.groupby("underlying")["expiry"].agg(lambda s: ", ".join(sorted(set(map(str, s)))[:4]))
            fo_ticks = ticks[ticks["symbol"].isin(set(fo_sel["symbol"]))] if len(ticks) else ticks
            fo_ticks = fo_ticks.merge(fo_sel[["symbol", "underlying"]], on="symbol") if len(fo_ticks) else fo_ticks
            for u in grp.index:
                g = fo_ticks[fo_ticks["underlying"] == u] if len(fo_ticks) else fo_ticks
                fo_rows.append({"underlying": u, "futures": int(grp.loc[u].get("FUT", 0)), "calls": int(grp.loc[u].get("CE", 0)),
                                "puts": int(grp.loc[u].get("PE", 0)), "expiries": exp.get(u, ""),
                                "ticking": int(len(g)), "ticks": int(g["ticks"].sum()) if len(g) else 0})
        watch = cat.frame(BY_KEY[("reference", "fo_watchlist")])
        return JSONResponse(_jsonable({
            "source": universe_files.active_universe_csv().name, "eq_table": bool(meta), "eq_listings": len(eq),
            "tick_day": day, "equities": rows, "fo": fo_rows, "watchlist": watch.to_dict("records") if len(watch) else [],
            "history": uni.history(data_dir / "universe_history"),
        }), headers=noindex)

    @r.post("/api/universe/preview", dependencies=[Depends(same_origin)])
    async def universe_preview(request: Request):
        body = await request.json()
        return JSONResponse(_jsonable(_plan(body, cat)), headers=noindex)

    @r.post("/api/universe/apply", dependencies=[Depends(same_origin)])
    async def universe_apply(request: Request):
        body = await request.json()
        plan = _plan(body, cat)                       # mapped again here: the browser's preview is never trusted
        if not plan["rows"]:
            raise HTTPException(422, "none of the tickers could be mapped; nothing changed")
        res = uni.write_active_universe(plan["india"], data_dir / "universe_history")
        log.warning("admin %s set the India universe: %d instruments (+%d / -%d); backup %s",
                    user, len(plan["india"]), len(plan["added"]), len(plan["removed"]), res["backup"])
        return JSONResponse(_jsonable({**res, "added": plan["added"], "removed": plan["removed"],
                                       "skipped": [u["ticker"] for u in plan["unknown"]] + plan["invalid"]}), headers=noindex)

    @r.post("/api/universe/restore", dependencies=[Depends(same_origin)])
    async def universe_restore(request: Request):
        body = await request.json()
        try:
            res = uni.restore(str(body.get("name", "")), data_dir / "universe_history")
        except ValueError as exc:
            raise HTTPException(404, str(exc))
        log.warning("admin %s restored universe version %s", user, body.get("name"))
        return JSONResponse(_jsonable(res), headers=noindex)

    return r


def _plan(body: dict, cat: Catalog) -> dict:
    tickers = body.get("tickers")
    if isinstance(tickers, str):
        tickers = uni.parse_ticker_text(tickers)
    if not isinstance(tickers, list) or not tickers:
        raise HTTPException(422, "send a list of tickers")
    tickers = [uni.normalise_ticker(str(t)) for t in tickers][: uni.MAX_TICKERS + 1]
    tickers = list(dict.fromkeys(t for t in tickers if t))
    mode = body.get("mode", "replace")
    if mode not in ("replace", "add"):
        raise HTTPException(422, "mode must be replace or add")
    current = universe_files.read_universe(None)
    eq = fo.load_eq_table(cat.lake)
    m = uni.map_tickers(tickers, eq, current)
    plan = uni.plan_india(m["rows"], current, mode)
    return {**m, **plan, "mode": mode, "eq_table": len(eq) > 0, "requested": len(tickers)}


def _jsonable(obj):
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_jsonable(v) for v in obj]
    return _safe(obj)
