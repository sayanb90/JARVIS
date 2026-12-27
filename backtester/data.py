"""
What a backtest reads (SCRUM-217): the signals as they were known, minute by minute, and the prices of the contracts it trades.  Nothing is written.

  signal_panel(store, underlying, d0, d1, needs, grid)   one column per (signal, column), as-of joined on known_at to the decision times `grid`
  Prices(lake, underlying, d0, d1)                        index and futures minutes for the range, an option's minutes on demand, the contracts

Where a signal's rows come from, in this order for each day (the first that holds the day wins):
  <store>/signals/<id>/v<n>/intraday/bucket=1m/          the live engine's replay of the tick era (from 2026-11-03)
  <store>/signals/<id>/v<n>/intraday/bucket=10s/, 1s/    the same for signals the engine computes every 10 s or 1 s (order flow, depth, spread, and the
                                                          chain signals), read at one value a minute: the last one known by the minute's end (SCRUM-355)
  <store>/signals/<id>/v<n>/intraday/source=candles/bucket=1m/   snapshot signals at every minute from candles (to 2026-11-02)
  <store>/signals/<id>/v<n>/                            the batch history: 1-minute signals per minute, snapshot signals at 09:20/12:00/15:15, daily
A per-contract signal (rows per symbol) is read at its front future's row.  A signal with a row per participant (Client, DII, FII, Pro) has one
column per participant instead: net_futures_client, net_futures_fii ...  (SCRUM-355: reading the bare column kept whichever row came last).  The
other signals with several rows at one time and no symbol follow the same idea, one value with a stated meaning (`one_row_per_time`): a column per
moneyness group (option_volume: rel_volume_atm ...) or holding leg (day_night_returns: ret_overnight, ret_intraday; see `carry_leg`), the median over the option
contracts (amihud, volume_burst), the nearest expiry (rr25), the newest snapshot (implied_move_outcome).  A value is used from its known_at on, and not longer than `stale`
(15 minutes for an intraday series, 5 days for a daily one), so yesterday's last value never drives this morning's entry.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import duckdb
import pandas as pd

LAYERS = ("intraday/bucket=1m", "intraday/bucket=10s", "intraday/bucket=1s", "intraday/source=candles/bucket=1m", "")
SUB_MINUTE = ("bucket=10s", "bucket=1s")
PARTICIPANT = "participant"
LEG_ENDS = ("_overnight", "_intraday")       # the holding legs (day_night_returns), known at two times of the day: see `carry_leg`
SPLIT = (PARTICIPANT, "group", "leg")        # a row per value of one of these: each number column becomes <column>_<value>
LABELS = {"ts", "known_at", "date", "symbol", "underlying", "expiry", "strike", "right", "cp", "bucket", "source", *SPLIT}
# Signals whose stored rows are read another way than before: what research cached of them under a lower number is not used again.
READING = {**{sid: 2 for sid in ("amihud", "implied_move_outcome", "option_volume", "rr25", "volume_burst")}, "day_night_returns": 3}
STALE_INTRADAY = pd.Timedelta(minutes=15)
STALE_DAILY = pd.Timedelta(days=5)


def _version_dir(store: Path, sid: str) -> Optional[Path]:
    base = Path(store) / "signals" / sid
    vs = sorted((p for p in base.glob("v*") if p.is_dir() and p.name[1:].isdigit()), key=lambda p: int(p.name[1:]))
    return vs[-1] if vs else None


def _layer_files(vdir: Path, layer: str, underlying: str, d0: date, d1: date) -> dict:
    """{day: file} of one layer."""
    base = (vdir / layer if layer else vdir) / f"underlying={underlying}"
    out = {}
    for folder in base.glob("date=*") if base.is_dir() else []:
        try:
            d = date.fromisoformat(folder.name.split("=", 1)[1])
        except ValueError:
            continue
        f = folder / "part.parquet"
        if d0 <= d <= d1 and f.exists():
            out[d] = f
    return out


def _minute_ends(known_at: pd.Series) -> pd.Series:
    """The newest known_at within each minute that ends at a whole minute (09:31:00 belongs to the minute that ends then, 09:31:01 to the next)."""
    k = pd.to_datetime(known_at)
    return k.groupby(k.dt.ceil("min")).max()


def read_day(f: Path) -> pd.DataFrame:
    """One day of one signal as research and the backtester use it: a sub-minute layer at one moment a minute, and one row per time
    (`one_row_per_time`), except for a signal with a row per symbol, which its reader reduces."""
    import pyarrow.parquet as pq
    f = Path(f)
    if any(p in SUB_MINUTE for p in f.parts) and "known_at" in pq.read_schema(f).names:
        keep = _minute_ends(pd.read_parquet(f, columns=["known_at"])["known_at"].dropna())
        df = pd.read_parquet(f, filters=[("known_at", "in", list(keep))]) if len(keep) else pd.read_parquet(f).iloc[:0]
    else:
        df = pd.read_parquet(f)
    return one_row_per_time(df)


def _numbers(df: pd.DataFrame) -> list:
    return [c for c in df.columns if c not in LABELS and pd.api.types.is_numeric_dtype(df[c])]


def _filled(df: pd.DataFrame, column: str) -> bool:
    """The live layers share one set of columns: a signal's own ones are those with a value."""
    return column in df.columns and bool(df[column].notna().any())


def _time_key(df: pd.DataFrame) -> Optional[str]:
    return next((c for c in ("known_at", "ts", "date") if c in df.columns), None)


def one_row_per_time(df: pd.DataFrame) -> pd.DataFrame:
    """One row per known_at for a signal whose rows have no symbol.  Without this the readers kept whichever row came last: one arbitrary
    contract, group or expiry of the moment."""
    split = next((c for c in SPLIT if c in df.columns and (c == PARTICIPANT or _filled(df, c))), None)
    if split is None:
        return _reduce(df)
    keys = [c for c in ("date", "ts", "known_at", "underlying") if c in df.columns]
    num = _numbers(df)
    who = df[split].astype(str).str.lower()
    out = None
    for name, g in df.groupby(who, sort=True):
        g = _reduce(g).drop_duplicates(keys, keep="last")[keys + num].rename(columns={c: f"{c}_{name}" for c in num})
        out = g if out is None else out.merge(g, on=keys, how="outer")
    return out if out is not None else df[keys]


def leg_columns(columns) -> list:
    """The columns that are one of a pair of holding legs (ret_overnight and ret_intraday); a lone vrp_intraday is no leg."""
    names = {c[:-len(e)] for e in LEG_ENDS for c in columns if c.endswith(e)}
    return [n + e for n in sorted(names) if {n + x for x in LEG_ENDS} <= set(columns) for e in LEG_ENDS]


def _other_leg(column: str) -> Optional[str]:
    a, b = LEG_ENDS
    return column[:-len(a)] + b if column.endswith(a) else column[:-len(b)] + a if column.endswith(b) else None


def carry_leg(known_at: pd.Series, value: pd.Series) -> pd.Series:
    """One holding leg over the days, rows in order of known_at.  The two legs become known at different times (the overnight return at 09:17,
    the intraday one at the close), so every row lacks one of them, and a reader takes the newest row: from the next morning on the intraday
    return was gone.  A row without this leg gets the value of the row before it, never one from further back, and only when that row is at
    most STALE_DAILY older."""
    recent = pd.to_datetime(known_at).diff() <= STALE_DAILY
    return value.where(value.notna() | ~recent, value.shift())


def _reduce(df: pd.DataFrame) -> pd.DataFrame:
    t = _time_key(df)
    if t is None or _filled(df, "symbol") or not df[t].duplicated().any():
        return df
    if _filled(df, "strike") and _filled(df, "cp"):                           # a row per contract: the median of them, as for contracts with a symbol
        num = [c for c in _numbers(df) if not pd.api.types.is_bool_dtype(df[c])]
        same = [c for c in ("date", "ts", "known_at", "underlying") if c in df.columns and c != t]
        g = df.groupby(t)
        return pd.concat([g[same].first(), g[num].median()], axis=1).reset_index()
    order = [c for c in ("date", "snap") if _filled(df, c)]                   # else the newest snapshot, and of that the nearest expiry
    if order:
        df = df.sort_values(order, kind="stable")
        newest = df.groupby(t)[order].transform("last")
        df = df[(df[order] == newest).all(axis=1)]
    if _filled(df, "expiry"):
        df = df.assign(_e=pd.to_datetime(df["expiry"])).sort_values([t, "_e"], kind="stable").drop(columns="_e").drop_duplicates(t, keep="first")
    return df.sort_values(t, kind="stable")


def day_columns(f: Path) -> list:
    """The value columns read_day gives for this file; only a file with a row per participant, group or leg is opened."""
    import pyarrow.parquet as pq
    names = pq.read_schema(f).names
    return [c for c in (read_day(f).columns if set(SPLIT) & set(names) else names) if c not in LABELS]


def read_signal(store, sid: str, underlying: str, d0: date, d1: date, column: str) -> pd.DataFrame:
    """(known_at, value) of one column of one signal, every row known in [d0, d1], each day from its finest layer."""
    vdir = _version_dir(Path(store), sid)
    if vdir is None:
        return pd.DataFrame(columns=["known_at", "value"])
    chosen: dict = {}
    for layer in LAYERS:
        for d, f in _layer_files(vdir, layer, underlying, d0, d1).items():
            chosen.setdefault(d, f)
    if not chosen:
        return pd.DataFrame(columns=["known_at", "value"])
    parts, leg = [], False
    for d in sorted(chosen):
        df = read_day(chosen[d])
        if column not in df.columns and _other_leg(column) in df.columns:       # a day with one leg only: its rows say that this one is missing
            df = df.assign(**{column: float("nan")})
        leg = leg or column in leg_columns(df.columns)
        if column not in df.columns:
            continue
        if "known_at" not in df.columns:                          # older outputs: a bar's value is known at its end, a daily one at the next session
            if "ts" in df.columns:
                df["known_at"] = pd.to_datetime(df["ts"]) + pd.Timedelta(minutes=1)
            else:
                df["known_at"] = pd.to_datetime(df["date"]) + pd.Timedelta(days=1, hours=3, minutes=45)
        if "symbol" in df.columns and df["symbol"].notna().any():  # per contract: the front future's row
            fut = df[df["symbol"].astype(str).str.contains("_FUT_", regex=False)]
            if len(fut):
                order = "expiry" if "expiry" in fut.columns else "symbol"
                df = fut.sort_values(["known_at", order]).drop_duplicates("known_at", keep="first")
            else:
                df = df.groupby("known_at", as_index=False)[column].median()
        parts.append(df[["known_at", column]].rename(columns={column: "value"}))
    if not parts:
        return pd.DataFrame(columns=["known_at", "value"])
    out = pd.concat(parts, ignore_index=True)
    out["known_at"] = pd.to_datetime(out["known_at"]).astype("datetime64[ns]")
    out["value"] = pd.to_numeric(out["value"], errors="coerce")
    out = out.dropna(subset=["known_at"]).sort_values("known_at").drop_duplicates("known_at", keep="last").reset_index(drop=True)
    return out.assign(value=carry_leg(out["known_at"], out["value"])) if leg else out


def signal_panel(store, underlying: str, d0: date, d1: date, needs: list, grid: pd.Series) -> pd.DataFrame:
    """One row per decision time in `grid` (naive UTC), one column '<signal>.<column>' per need: the newest value known at that time."""
    panel = pd.DataFrame({"t": pd.to_datetime(grid).astype("datetime64[ns]")}).sort_values("t").reset_index(drop=True)
    for sid, col in needs:
        s = read_signal(store, sid, underlying, d0 - timedelta(days=10), d1, col)
        key = f"{sid}.{col}"
        if not len(s):
            panel[key] = float("nan")
            continue
        gaps = s["known_at"].diff().dropna()
        stale = STALE_INTRADAY if len(gaps) and gaps.median() < pd.Timedelta(hours=1) else STALE_DAILY
        m = pd.merge_asof(panel[["t"]], s, left_on="t", right_on="known_at", direction="backward", tolerance=stale)
        panel[key] = m["value"].to_numpy()
    return panel


class Prices:
    """Minute bars of the index (for the strike at the money), the futures (read once for the range) and an option (read for one day when it is traded)."""

    def __init__(self, lake, underlying: str, d0: date, d1: date):
        from signals.lakeio import read_bars, read_contracts
        from signals.options.core import INDEX_SYMBOL
        self.lake, self.underlying = Path(lake), underlying
        self._read_bars = read_bars
        con = duckdb.connect()
        self.index = read_bars(self.lake, d0, d1, "symbol = ?", [INDEX_SYMBOL[underlying]], con)
        self.futures = read_bars(self.lake, d0, d1, "regexp_matches(symbol, ?)", [f"^{underlying}_FUT_"], con)
        con.close()
        for df in (self.index, self.futures):
            df["ts"] = pd.to_datetime(df["ts"]).astype("datetime64[ns]")
        self.contracts = read_contracts(self.lake, underlying)
        self._day_cache: dict = {}

    def days(self) -> list:
        return sorted(set(self.index["ts"].dt.date))

    def bars(self, symbol: str, day: date) -> pd.DataFrame:
        """One contract's minutes of one day, ordered (empty when it did not trade)."""
        key = (symbol, day)
        if key not in self._day_cache:
            if "_FUT_" in symbol:
                df = self.futures[(self.futures["symbol"] == symbol) & (self.futures["ts"].dt.date == day)]
            else:
                df = self._read_bars(self.lake, day, day, "symbol = ?", [symbol], option_ticks=True)
                df["ts"] = pd.to_datetime(df["ts"]).astype("datetime64[ns]")
            if len(self._day_cache) > 64:
                self._day_cache.clear()
            self._day_cache[key] = df.sort_values("ts").reset_index(drop=True)
        return self._day_cache[key]

    def choose(self, kind: str, day: date, spot: float, right: str = "CE", strike_offset: int = 0, expiry: str = "nearest",
               min_days: int = 0) -> Optional[dict]:
        """The contract a rule trades on `day` (choose_contract on this range's contract table; a straddle: choose_straddle)."""
        if kind == "option" and str(right).lower() == STRADDLE:
            return choose_straddle(self.contracts, day, spot, strike_offset, expiry, min_days)
        return choose_contract(self.contracts, kind, day, spot, right, strike_offset, expiry, min_days)


STRADDLE = "straddle"


def choose_straddle(contracts: pd.DataFrame, day: date, spot: float, strike_offset: int = 0, expiry: str = "nearest",
                    min_days: int = 0) -> Optional[dict]:
    """A long straddle: the call choose_contract picks and the put of the same strike and expiry.  {symbol "CALL+PUT", expiry, strike,
    lot_size, legs (call, put)}, or None when the put is not listed or the lot sizes differ."""
    ce = choose_contract(contracts, "option", day, spot, "CE", strike_offset, expiry, min_days)
    if ce is None or ce["strike"] is None:
        return None
    c = contracts
    pe = c[(c["instrument_type"] == "PE") & (c["expiry"] == ce["expiry"]) & (c["strike"] == ce["strike"])]
    if not len(pe) or int(pe["lot_size"].iloc[0]) != ce["lot_size"]:
        return None
    put = str(pe["symbol"].iloc[0])
    return {"symbol": f"{ce['symbol']}+{put}", "expiry": ce["expiry"], "strike": ce["strike"], "lot_size": ce["lot_size"], "legs": (ce["symbol"], put)}


def choose_contract(contracts: pd.DataFrame, kind: str, day: date, spot: float, right: str = "CE", strike_offset: int = 0,
                    expiry: str = "nearest", min_days: int = 0) -> Optional[dict]:
    """The contract a rule trades on `day`: {symbol, expiry, strike, lot_size}, or None.  Options: the strike nearest `spot` in the chosen expiry,
    then `strike_offset` strikes up (+) or down (-).  The backtester and the paper trader both choose with this."""
    c = contracts
    if not len(c):
        return None
    itype = "FUT" if kind == "future" else right
    c = c[(c["instrument_type"] == itype) & (c["expiry"] >= day + timedelta(days=min_days))]
    if not len(c):
        return None
    exps = sorted(set(c["expiry"]))
    if expiry == "next" and len(exps) > 1:
        e = exps[1]
    elif expiry == "monthly":
        first = exps[0]
        same_month = [x for x in exps if (x.year, x.month) == (first.year, first.month)]
        e = same_month[-1]
    else:
        e = exps[0]
    c = c[c["expiry"] == e].sort_values("strike")
    if kind == "future":
        row = c.iloc[0]
    else:
        strikes = c["strike"].to_numpy()
        i = int(abs(strikes - spot).argmin()) + strike_offset
        if not 0 <= i < len(c):
            return None
        row = c.iloc[i]
    return {"symbol": row["symbol"], "expiry": row["expiry"], "strike": float(row["strike"]) if row["strike"] == row["strike"] else None,
            "lot_size": int(row["lot_size"])}
