"""
Per-instrument tick statistics of a session, kept on disk, and compared with the last 20 sessions (SCRUM-220).

An instrument that usually updates several times a second but today only every few seconds is a feed problem; so is a day with far fewer ticks than
usual.  Finding that needs every tick of the day, which is too heavy for the viewer, so this runs once after the close (cron, a separate process,
DuckDB with a memory cap) and writes small files the viewer only reads:

  lake/reference/tick_stats/date=D/symbols.parquet   per symbol: segment, ticks, first and last tick, gap between updates in ms (p50, p90, max)
  lake/reference/tick_stats/date=D/slots.parquet     ticks per segment per 5-minute slot of the session
  lake/reference/tick_stats/date=D/summary.json      totals against the median of the last 20 sessions, slow instruments, missing ones, and
                                                     the time-of-day profile (median cumulative ticks per slot) the next session's pace is read against

  python -m data_layer.tick_stats daily [--day D] [--lake L]      (default: the newest day with ticks)
  python -m data_layer.tick_stats backfill --from D [--to D]      every tick day in the range, oldest first (the baselines read earlier days)

Times: the update time is the receive time (rts) where the day has it, else the tick's time; only the session (09:15-15:30 IST) is counted.
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import duckdb
import pandas as pd

SESSION_UTC = (3 * 60 + 45, 10 * 60)              # minutes after midnight UTC
SLOT_MIN = 5
BASELINE_DAYS = 20
MIN_BASELINE_DAYS = 5
SLOW_FACTOR = 3.0                                 # today's median gap at least this many times the usual one ...
SLOW_TICKS = 0.5                                  # ... and at most this share of the usual ticks
ACTIVE_GAP_MS = 2000.0                            # only instruments that usually update at least every 2 s are judged slow
SLOW_LIST = 50


def out_dir(lake, day) -> Path:
    return Path(lake) / "reference" / "tick_stats" / f"date={day}"


def tick_days(lake) -> list:
    from data_layer.tick_store import tick_days as td
    return sorted(date.fromisoformat(str(d)) for d in td(Path(lake)))


def _files(lake, day) -> list:
    from data_layer.tick_store import day_files
    return [str(f) for seg in ("eq", "fo") for f in day_files(Path(lake), str(day), seg) if not str(f).endswith(".tmp")]


def compute(lake, day: date, memory_mb: int = 1500) -> tuple:
    """(symbols, slots) of one day, from its tick files."""
    files = _files(lake, day)
    if not files:
        return pd.DataFrame(), pd.DataFrame()
    q = "[" + ", ".join("'" + f.replace("'", "''") + "'" for f in files) + "]"
    con = duckdb.connect()
    try:
        con.execute("SET threads=2")
        con.execute(f"SET memory_limit='{int(memory_mb)}MB'")
        cols = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({q}, union_by_name=true)").fetchall()}
        t = "coalesce(rts, ts)" if "rts" in cols else "ts"
        d0 = pd.Timestamp(day)
        lo, hi = d0 + pd.Timedelta(minutes=SESSION_UTC[0]), d0 + pd.Timedelta(minutes=SESSION_UTC[1])
        base = (f"SELECT symbol, CASE WHEN contains(filename, 'segment=eq') THEN 'eq' ELSE 'fo' END AS seg, CAST({t} AS TIMESTAMP) AS t "
                f"FROM read_parquet({q}, union_by_name=true, filename=true) WHERE symbol IS NOT NULL")
        sym = con.execute(f"""
            WITH x AS ({base}), s AS (SELECT * FROM x WHERE t >= ? AND t < ?),
            g AS (SELECT symbol, seg, t, epoch_ms(t) - epoch_ms(lag(t) OVER (PARTITION BY symbol ORDER BY t)) AS gap FROM s)
            SELECT symbol, any_value(seg) AS seg, count(*) AS ticks, min(t) AS first_tick, max(t) AS last_tick,
                   quantile_cont(gap, 0.5) AS gap_p50_ms, quantile_cont(gap, 0.9) AS gap_p90_ms, max(gap) AS gap_max_ms
            FROM g GROUP BY symbol ORDER BY symbol""", [lo.to_pydatetime(), hi.to_pydatetime()]).df()
        slots = con.execute(f"""
            WITH x AS ({base}) SELECT seg, CAST(floor((epoch(t) - epoch(?::TIMESTAMP)) / {SLOT_MIN * 60}) AS INTEGER) AS slot, count(*) AS ticks
            FROM x WHERE t >= ? AND t < ? GROUP BY 1, 2 ORDER BY 1, 2""", [lo.to_pydatetime(), lo.to_pydatetime(), hi.to_pydatetime()]).df()
    finally:
        con.close()
    return sym, slots


def _history(lake, day: date) -> tuple:
    """The last BASELINE_DAYS open sessions before `day` with stats on disk: (symbols, slots, totals per day and segment)."""
    root = Path(lake) / "reference" / "tick_stats"
    days = []
    for p in sorted(root.glob("date=*"), reverse=True) if root.is_dir() else []:
        try:
            d = date.fromisoformat(p.name.split("=", 1)[1])
        except ValueError:
            continue
        if d >= day:
            continue
        try:
            s = json.loads((p / "summary.json").read_text())
        except (OSError, ValueError):
            continue
        if s.get("closed"):
            continue
        days.append((d, p))
        if len(days) >= BASELINE_DAYS:
            break
    syms, slots = [], []
    for d, p in days:
        try:
            syms.append(pd.read_parquet(p / "symbols.parquet").assign(day=d))
            slots.append(pd.read_parquet(p / "slots.parquet").assign(day=d))
        except OSError:
            continue
    return (pd.concat(syms, ignore_index=True) if syms else pd.DataFrame(), pd.concat(slots, ignore_index=True) if slots else pd.DataFrame(),
            [d for d, _ in days])


def _num(x):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else (round(float(x), 1) if isinstance(x, float) else int(x))


def summarise(day: date, sym: pd.DataFrame, slots: pd.DataFrame, hist_sym: pd.DataFrame, hist_slots: pd.DataFrame, hist_days: list,
              closed: bool = False) -> dict:
    out = {"day": str(day), "closed": closed, "baseline_days": len(hist_days), "segments": {}, "slow": [], "missing": [], "profile": {}}
    for seg in ("eq", "fo"):
        today = sym[sym["seg"] == seg] if len(sym) else sym
        h = hist_sym[hist_sym["seg"] == seg] if len(hist_sym) else hist_sym
        per_day = h.groupby("day")["ticks"].sum() if len(h) else pd.Series(dtype=float)
        syms_day = h.groupby("day")["symbol"].nunique() if len(h) else pd.Series(dtype=float)
        ticks = int(today["ticks"].sum()) if len(today) else 0
        med = float(per_day.median()) if len(per_day) else None
        out["segments"][seg] = {"ticks": ticks, "symbols": int(len(today)), "median_ticks_20d": _num(med),
                                "share_of_median": round(ticks / med, 3) if med else None,
                                "median_symbols_20d": _num(float(syms_day.median())) if len(syms_day) else None,
                                "gap_p50_ms_median_symbol": _num(float(today["gap_p50_ms"].median())) if len(today) else None}
        hs = hist_slots[hist_slots["seg"] == seg] if len(hist_slots) else hist_slots
        if len(hs):                                       # the median cumulative ticks per slot: tomorrow's pace is read against it
            piv = hs.pivot_table(index="day", columns="slot", values="ticks", aggfunc="sum").fillna(0).sort_index(axis=1).cumsum(axis=1)
            out["profile"][seg] = [int(v) for v in piv.median(axis=0).tolist()]
    today_slots = slots.copy() if len(slots) else slots
    if len(today_slots):                                  # today's own profile too, so a first day has one for the next
        for seg, g in today_slots.groupby("seg"):
            out.setdefault("profile_today", {})[seg] = [int(v) for v in g.sort_values("slot")["ticks"].cumsum().tolist()]
    if len(hist_sym) and len(hist_days) >= MIN_BASELINE_DAYS and len(sym):
        base = hist_sym.groupby("symbol").agg(days=("day", "nunique"), ticks_med=("ticks", "median"), gap_med=("gap_p50_ms", "median"))
        m = sym.set_index("symbol").join(base, how="inner")
        slow = m[(m["gap_med"] <= ACTIVE_GAP_MS) & (m["days"] >= MIN_BASELINE_DAYS) & (m["gap_p50_ms"] >= SLOW_FACTOR * m["gap_med"])
                 & (m["ticks"] <= SLOW_TICKS * m["ticks_med"])]
        slow = slow.assign(ratio=slow["gap_p50_ms"] / slow["gap_med"]).sort_values("ratio", ascending=False)
        out["slow_count"] = int(len(slow))
        out["slow"] = [{"symbol": s, "seg": r["seg"], "ticks": int(r["ticks"]), "ticks_20d": _num(float(r["ticks_med"])),
                        "gap_p50_ms": _num(float(r["gap_p50_ms"])), "gap_p50_ms_20d": _num(float(r["gap_med"]))}
                       for s, r in slow.head(SLOW_LIST).iterrows()]
        usual = base[(base["days"] >= MIN_BASELINE_DAYS) & (base["gap_med"] <= ACTIVE_GAP_MS)]
        gone = usual.index.difference(sym["symbol"])
        gone = [s for s in gone if _still_listed(s, day)]
        out["missing_count"] = len(gone)
        out["missing"] = sorted(gone)[:SLOW_LIST]
    return out


def _still_listed(symbol: str, day: date) -> bool:
    """An option whose expiry is past is not missing, it expired; equities and futures are judged as listed."""
    tail = symbol.rsplit("_", 1)[-1]
    try:
        return date.fromisoformat(tail) >= day
    except ValueError:
        return True


def daily(lake, day: date, log=print) -> dict:
    from data_layer import market_calendar
    sym, slots = compute(lake, day)
    try:
        closed = not market_calendar.status(day, "NSE", cal=market_calendar.load(Path(lake)), today=day).expects_data
    except Exception:                                     # noqa: BLE001 -- no calendar: judged as an open day
        closed = False
    hist_sym, hist_slots, hist_days = _history(lake, day)
    summary = summarise(day, sym, slots, hist_sym, hist_slots, hist_days, closed)
    d = out_dir(lake, day)
    d.mkdir(parents=True, exist_ok=True)
    for name, df in (("symbols", sym), ("slots", slots)):
        tmp = d / f"{name}.parquet.tmp"
        df.to_parquet(tmp, index=False)
        tmp.replace(d / f"{name}.parquet")
    tmp = d / "summary.json.tmp"
    tmp.write_text(json.dumps(summary, indent=1, default=str))
    tmp.replace(d / "summary.json")
    seg = summary["segments"]
    log(f"tick stats {day}: " + "; ".join(f"{k} {v['ticks']:,} ticks, {v['symbols']} symbols, {v['share_of_median'] if v['share_of_median'] is not None else '-'} "
                                         f"of the 20-day median" for k, v in seg.items())
        + f"; slow {summary.get('slow_count', '-')}, missing {summary.get('missing_count', '-')}; baseline {summary['baseline_days']} days")
    return summary


def latest_summary(lake) -> Optional[dict]:
    """The newest summary.json (what the viewer reads: a few KB)."""
    root = Path(lake) / "reference" / "tick_stats"
    for p in sorted(root.glob("date=*"), reverse=True) if root.is_dir() else []:
        try:
            return json.loads((p / "summary.json").read_text())
        except (OSError, ValueError):
            continue
    return None


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m data_layer.tick_stats", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daily")
    d.add_argument("--day", type=date.fromisoformat, default=None)
    d.add_argument("--lake", default=None)
    b = sub.add_parser("backfill")
    b.add_argument("--from", dest="d0", type=date.fromisoformat, required=True)
    b.add_argument("--to", dest="d1", type=date.fromisoformat, default=None)
    b.add_argument("--lake", default=None)
    a = ap.parse_args(argv)
    from data_layer.lake import LAKE_DIR
    lake = Path(a.lake or LAKE_DIR)
    days = tick_days(lake)
    if a.cmd == "daily":
        day = a.day or (days[-1] if days else None)
        if day is None:
            print("no tick days in", lake)
            return 1
        daily(lake, day)
        return 0
    for day in [d for d in days if a.d0 <= d <= (a.d1 or days[-1])]:
        daily(lake, day)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
