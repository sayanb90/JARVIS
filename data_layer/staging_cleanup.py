"""
Remove the day files of Yahoo bars (data/bars/<interval>/<market>/YYYY-MM-DD.csv) once the lake holds them (SCRUM-432).

  python -m data_layer.staging_cleanup                # DRY RUN: says what would go, changes nothing
  python -m data_layer.staging_cleanup --apply        # removes them

These CSVs are only the way into the lake: `scheduler.py --job bars` writes them and loads them into lake/bars at once, and nothing else
reads them.  They were never removed, and grew by about 70 MB a day.  The bars job calls `clean` after each load.

A file goes only when all of this holds:
  * its day is more than KEEP_DAYS days ago (the daily load reads the last 7 days again);
  * every (symbol, ts) in it is in the lake's file of that interval and day;
  * it did not change while it was being compared.
Anything else stays and is reported.  Only files named YYYY-MM-DD.csv two folders below data/bars are looked at; the lake is never written.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import duckdb

from . import lake as lake_mod

log = logging.getLogger(__name__)

KEEP_DAYS = 14
MIN_KEEP_DAYS = 8                       # lake.load_bars reads the files of the last 7 days again every night


@dataclass
class Result:
    path: Path
    size: int
    missing: Optional[int]              # rows of the file that the lake does not hold; None when they could not be compared
    why: str = ""
    removed: bool = False

    @property
    def safe(self) -> bool:
        return self.missing == 0


def old_files(bars: Path, today: date, keep_days: int = KEEP_DAYS) -> list[Path]:
    """Day files older than keep_days, oldest first."""
    if keep_days < MIN_KEEP_DAYS:
        raise ValueError(f"keep_days must be at least {MIN_KEEP_DAYS}: the daily load reads the last 7 days again")
    out = []
    for p in bars.glob("*/*/????-??-??.csv"):
        try:
            day = date.fromisoformat(p.stem)
        except ValueError:
            continue
        if day < today - timedelta(days=keep_days) and p.is_file() and not p.is_symlink():
            out.append(p)
    return sorted(out, key=lambda p: (p.stem, str(p)))


def missing_rows(con: duckdb.DuckDBPyConnection, csv_path: Path, parquet: Path) -> int:
    """Rows of the day file whose (symbol, ts) the lake file does not hold."""
    return int(con.execute(
        f"SELECT count(*) FROM ({lake_mod._read_csv_sql(csv_path, lake_mod.BAR_TYPES)}) c "
        f"WHERE NOT EXISTS (SELECT 1 FROM read_parquet({lake_mod._q(parquet)}) l WHERE l.symbol = c.symbol AND l.ts = c.ts)").fetchone()[0])


def _stamp(p: Path) -> tuple[int, int]:
    st = p.stat()
    return st.st_mtime_ns, st.st_size


def clean(bars: Path, lake_dir: Path, today: Optional[date] = None, keep_days: int = KEEP_DAYS, apply: bool = False) -> list[Result]:
    """Compare every old day file with the lake and, with `apply`, remove those the lake holds completely."""
    today = today or datetime.now(timezone.utc).date()
    out = []
    con = duckdb.connect()
    try:
        con.execute("SET threads=1")
        con.execute("SET memory_limit='1GB'")
        for p in old_files(Path(bars), today, keep_days):
            try:
                before = _stamp(p)
                target = Path(lake_dir) / "bars" / f"interval={p.parts[-3]}" / f"date={p.stem}" / "bars.parquet"
                if not target.exists():
                    out.append(Result(p, before[1], None, "the lake has no file for this day"))
                    continue
                r = Result(p, before[1], missing_rows(con, p, target))
                if not r.safe:
                    r.why = f"{r.missing} row(s) are not in the lake"
                elif apply:
                    if _stamp(p) == before:
                        p.unlink()
                        r.removed = True
                    else:
                        r.why = "it changed while it was being compared"
            except (OSError, duckdb.Error) as exc:              # one bad file must not stop the others, and is never removed
                r = Result(p, 0, None, f"{type(exc).__name__}: {str(exc)[:120]}")
            out.append(r)
    finally:
        con.close()
    return out


def summary(results: list[Result], apply: bool) -> str:
    if not results:
        return "no old day files"
    done = [r for r in results if (r.removed if apply else r.safe)]
    text = f"{len(done)} old day file(s), {sum(r.size for r in done) / 1e6:.0f} MB, {'removed' if apply else 'would be removed'}"
    kept = len(results) - len(done)
    return text + (f"; {kept} kept" if kept else "")


def after_load(bars: Path, lake_dir: Path) -> None:
    """What the bars job runs after its load.  Never raises: the night's bars are already in the lake."""
    try:
        res = clean(bars, lake_dir, apply=True)
        log.info("day files of bars: %s", summary(res, True))
        for r in res:
            if not r.removed:
                log.warning("kept %s: %s", r.path, r.why)
    except Exception as exc:                                    # noqa: BLE001
        log.error("clean-up of the bars day files failed: %s", exc)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m data_layer.staging_cleanup", description="remove Yahoo day files the lake already holds")
    ap.add_argument("--apply", action="store_true", help="remove them (default: only say what would go)")
    ap.add_argument("--days", type=int, default=KEEP_DAYS, help=f"keep this many days (default {KEEP_DAYS}, at least {MIN_KEEP_DAYS})")
    ap.add_argument("--bars", type=Path, default=lake_mod.DATA_DIR / "bars")
    ap.add_argument("--lake", type=Path, default=Path(lake_mod.LAKE_DIR))
    a = ap.parse_args(argv)
    if a.days < MIN_KEEP_DAYS:
        ap.error(f"--days must be at least {MIN_KEEP_DAYS}")
    res = clean(a.bars, a.lake, keep_days=a.days, apply=a.apply)
    kept = [r for r in res if not r.safe or (a.apply and not r.removed)]
    for r in kept:
        print(f"  keep  {r.path}  [{r.why}]")
    print(("" if a.apply else "DRY RUN (add --apply to remove): ") + summary(res, a.apply))
    return 1 if kept else 0


if __name__ == "__main__":
    sys.exit(main())
