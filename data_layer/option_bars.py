"""
1-minute bars of the NIFTY and BANKNIFTY options from our own ticks (SCRUM-363).

Upstox serves an option's 1-minute candles only after it expires, so the newest weeks have none (23 Dec 2026: NIFTY from 16 Dec, BANKNIFTY from
25 Nov) and a backtest could not price an option trade there.  Our ticks have those days from the close.

  python -m data_layer.option_bars build                    every closed tick day since 2026-11-03 whose bars are missing or older than its ticks
  python -m data_layer.option_bars build --from 2026-12-01 --to 2026-12-05 [--force]
  python -m data_layer.option_bars status                   the days still to build; changes nothing

Where they go: lake/bars_ticks_opt/interval=1m/date=D/bars.parquet, a folder of its own on purpose.  signals/lakeio.read_bars reads it only when
asked (option_ticks=True, the backtester), and takes the vendor's candle where both have a minute.  The live engines, the signal history and the
IV gate must not see these bars: the gate compares the vendor's candles with our ticks, and would be comparing the ticks with themselves.

A bar holds trades of that day only.  The feed sends no trade flag, so a trade is a rise of the contract's day volume counter (vol_today):
  * until its first trade of the day a contract carries YESTERDAY's counter and last price (about 1,350 contracts at each open), so nothing
    counts before the counter first changes; a contract that never trades has no bars;
  * open, high and low come from the ticks that brought a trade: a minute's first tick often still shows the last trade of the minute before;
  * close is the last price in the minute.  A minute with quotes but no trade is flat at the last trade with volume 0, as in the vendor's candles;
  * volume is the rise of the counter within the minute, oi its last value.  Minutes are those of the session, 03:45 to 10:00 UTC, in event time
    (fts; the days before 4 Nov 2026 have only ts).

The job exits 1 when a day fails, or when a session day gives no bars for one of the two indexes.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import duckdb

from data_layer.bars_from_ticks import OUT_COLUMNS, SESSION_UTC

FIRST_DAY = date(2026, 11, 3)                          # the first day with recorded F&O ticks
UNDERLYINGS = ("NIFTY", "BANKNIFTY")
OPTION_REGEX = r"^(NIFTY|BANKNIFTY)_[0-9.]+_(CE|PE)_"


def tick_file(lake: Path, day: date) -> Path:
    return Path(lake) / "ticks" / "segment=fo" / f"date={day}" / "ticks.parquet"          # written when the feeds have closed the day


def bars_file(lake: Path, day: date) -> Path:
    return Path(lake) / "bars_ticks_opt" / "interval=1m" / f"date={day}" / "bars.parquet"


def missing_days(lake: Path, d0: date, d1: date, force: bool = False) -> list[date]:
    """The sessions of d0..d1 with a closed tick file whose bars are missing, or older than the ticks."""
    from data_layer import market_calendar
    cal, out = market_calendar.load(lake), []
    for d in market_calendar.session_days(d0, d1, cal):
        if market_calendar.status(d, cal=cal).state == "closed":                           # the feeds recorded a little on 10 and 24 Nov 2026
            continue
        ticks, bars = tick_file(lake, d), bars_file(lake, d)
        if ticks.exists() and (force or not bars.exists() or bars.stat().st_mtime < ticks.stat().st_mtime):
            out.append(d)
    return out


def build_day(lake: Path, day: date, memory_gb: float = 2.0, threads: int = 2) -> dict:
    """Write the day's option bars; returns {underlying: bars}.  Raises when a session day has none for an underlying (nothing is written)."""
    src = "read_parquet('" + str(tick_file(lake, day)).replace("'", "''") + "')"
    out = bars_file(lake, day)
    lo, hi = (f"TIMESTAMP '{day} {x}'" for x in SESSION_UTC)
    with duckdb.connect() as con:
        con.execute(f"SET memory_limit='{memory_gb}GB'")
        con.execute(f"SET threads={int(threads)}")
        t = "fts" if "fts" in {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()} else "ts"
        con.execute(f"""
        CREATE TEMP TABLE bars AS
        WITH a AS (
            SELECT symbol, CAST({t} AS TIMESTAMP) AS t, ltp, oi, vol_today AS v, row_number() OVER w AS k,
                   lag(vol_today) OVER w AS pv, first_value(vol_today) OVER w AS v0, first_value(CAST({t} AS TIMESTAMP)) OVER w AS t0
            FROM {src} WHERE regexp_matches(symbol, '{OPTION_REGEX}') AND ltp IS NOT NULL AND vol_today IS NOT NULL
            WINDOW w AS (PARTITION BY symbol ORDER BY {t}, ts)
        ), f AS (            -- each contract's first trade of the day: where the counter first differs from the one it came with
            SELECT symbol, min(k) AS k1 FROM a WHERE v <> v0 GROUP BY symbol
        ), d AS (            -- a first trade below yesterday's counter, or after a pre-open tick, is today's whole counter
            SELECT symbol, t, k, ltp, oi, CASE WHEN k = k1 AND (v < v0 OR t0 < {lo}) THEN v ELSE greatest(v - pv, 0) END AS traded
            FROM a JOIN f USING (symbol) WHERE k >= k1
        )
        SELECT date_trunc('minute', t) AS ts, symbol,
               coalesce(arg_min(ltp, k) FILTER (WHERE traded > 0), arg_max(ltp, k)) AS open,
               greatest(coalesce(max(ltp) FILTER (WHERE traded > 0), arg_max(ltp, k)), arg_max(ltp, k)) AS high,
               least(coalesce(min(ltp) FILTER (WHERE traded > 0), arg_max(ltp, k)), arg_max(ltp, k)) AS low,
               arg_max(ltp, k) AS close, CAST(sum(traded) AS BIGINT) AS volume, arg_max(oi, k) AS oi, 'IN' AS market, 'ticks' AS src
        FROM d WHERE t >= {lo} AND t < {hi} GROUP BY 1, 2""")
        n = dict(con.execute("SELECT split_part(symbol, '_', 1), count(*) FROM bars GROUP BY 1").fetchall())
        none = [u for u in UNDERLYINGS if not n.get(u)]
        if none:
            raise ValueError(f"no option trades of {', '.join(none)} in the ticks of {day}")
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name("bars.parquet.tmp")
        con.execute(f"COPY (SELECT {', '.join(OUT_COLUMNS)} FROM bars ORDER BY symbol, ts) TO '{str(tmp).replace(chr(39), chr(39) * 2)}' (FORMAT PARQUET)")
    tmp.replace(out)
    return {u: int(n[u]) for u in UNDERLYINGS}


def main(argv: Optional[list[str]] = None) -> int:
    from data_layer.lake import LAKE_DIR
    ap = argparse.ArgumentParser(prog="python -m data_layer.option_bars", description="1-minute option bars from our own ticks")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("build", "status"):
        p = sub.add_parser(name)
        p.add_argument("--lake", type=Path, default=Path(LAKE_DIR))
        p.add_argument("--from", dest="d0", type=date.fromisoformat, default=FIRST_DAY)
        p.add_argument("--to", dest="d1", type=date.fromisoformat, default=None, help="default: today (UTC)")
        p.add_argument("--force", action="store_true", help="also the days that have their bars")
    a = ap.parse_args(argv)
    days = missing_days(a.lake, a.d0, a.d1 or datetime.now(timezone.utc).date(), a.force)
    if a.cmd == "status":
        print(f"option bars: {len(days)} day(s) to build" + (f": {', '.join(map(str, days))}" if days else ""))
        return 0
    failed = []
    for d in days:
        try:
            n = build_day(a.lake, d)
            print(f"option bars {d}: " + ", ".join(f"{u} {k:,}" for u, k in n.items()), flush=True)
        except Exception as exc:                       # noqa: BLE001 -- the other days are still built; the job exits 1
            failed.append(d)
            print(f"option bars {d}: failed: {exc!r}", flush=True)
    print(f"option bars: {len(days) - len(failed)} day(s) written" + (f", FAILED: {', '.join(map(str, failed))}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
