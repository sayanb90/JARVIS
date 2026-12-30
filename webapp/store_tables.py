"""The signal store as SQL tables for the admin Query tab (SCRUM-414).

  signals.<id>            one signal's daily rows, newest version (the one every reader uses)
  signals.<id>_candles    its values inside the day, from one-minute candles
  signals.<id>_ticks      its values inside the day, from ticks
  signals.live            what the live engines wrote; a session appears after its evening compaction
  analytics.option_chain  computed IV and Greeks by contract and minute
  analytics.atm           the at-the-money table by minute
  analytics.trials        the research trial log

Read only.  Names come from folder listings and columns from the newest file's footer, so listing the tables reads no data.
The Query tab builds a new connection for every request: a view is made only when the query names it.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

log = logging.getLogger("jarvis.admin")
SCHEMAS = ("signals", "analytics")
UNDERLYING_DAY = "underlying=*/date=*/*.parquet"
LAYERS = (("", UNDERLYING_DAY), ("_candles", f"intraday/source=candles/bucket=*/{UNDERLYING_DAY}"), ("_ticks", f"intraday/bucket=*/{UNDERLYING_DAY}"))
ID_RE = re.compile(r"^[a-z0-9_]{1,60}$")


def _q(p: Path) -> str:
    return "'" + str(p).replace("'", "''") + "'"


class StoreTables:
    def __init__(self, store: Path | None) -> None:
        self.store = Path(store).resolve() if store else None
        self._tables: dict[str, tuple[Path, str]] | None = None

    # -- which tables exist ---------------------------------------------------
    def tables(self) -> dict[str, tuple[Path, str]]:
        """Table name -> (folder, the files' pattern under it), only for tables that have a file."""
        if self._tables is None:
            found: dict[str, tuple[Path, str]] = {}
            if self.store and self.store.is_dir():
                for sid in sorted(p.name for p in (self.store / "signals").glob("*") if p.is_dir() and ID_RE.match(p.name)):
                    vdir = self._newest_version(sid)
                    for suffix, pattern in LAYERS if vdir else ():
                        found[f"signals.{sid}{suffix}"] = (vdir, pattern)
                found["signals.live"] = (self.store / "live", "date=*/live-compacted.parquet")
                for name in ("option_chain", "atm"):
                    found[f"analytics.{name}"] = (self.store / "derived" / name, UNDERLYING_DAY)
                found["analytics.trials"] = (self.store, "trials.jsonl")
            self._tables = {n: (base, pat) for n, (base, pat) in found.items() if next(base.glob(pat), None)}
        return self._tables

    def _newest_version(self, sid: str) -> Path | None:
        vs = [p for p in (self.store / "signals" / sid).glob("v*") if p.is_dir() and p.name[1:].isdigit()]
        return max(vs, key=lambda p: int(p.name[1:]), default=None)

    def named_in(self, sql: str) -> list[str]:
        """The tables a query may read: schema and table name both appear in it as words (so quotes and spaces do not matter)."""
        words = set(re.findall(r"[a-z0-9_]+", sql.lower()))
        if not words & set(SCHEMAS):
            return []
        return [n for n in self.tables() if set(n.split(".")) <= words]

    # -- one table ------------------------------------------------------------
    def sql(self, name: str) -> str:
        base, pattern = self.tables()[name]
        if name == "analytics.trials":
            return f"SELECT * FROM read_json_auto({_q(base / pattern)})"
        return f"SELECT * FROM read_parquet({_q(base / pattern)}, hive_partitioning=true, union_by_name=true)"

    def columns(self) -> dict[str, list[str]]:
        """Every table's columns, from its newest file.  Tick files share one wide column set, most of it empty for any one signal:
        there, only the columns that hold a value."""
        return {n: self.columns_of(n) for n in self.tables()}

    def columns_of(self, name: str) -> list[str]:
        base, pattern = self.tables()[name]
        if name == "analytics.trials":
            return ["at", "signal", "version", "kind", "params", "params_hash", "underlying", "first", "last", "rows", "commit", "provenance", "note"]
        newest = max(base.glob(pattern), key=lambda p: (p.parent.name, str(p)), default=None)
        if newest is None:
            return []
        folders = [part.split("=", 1)[0] for part in newest.relative_to(base).parts[:-1] if "=" in part]
        try:
            meta = pq.read_metadata(newest)
        except Exception as exc:                       # noqa: BLE001 -- a file being replaced right now: list the table, without its columns
            log.warning("could not read the columns of %s: %s", name, exc)
            return folders
        cols = _filled(meta) if name.endswith("_ticks") else meta.schema.to_arrow_schema().names
        return folders + [c for c in cols if c not in folders]

    # -- what the connection may open -------------------------------------------
    def allowed_directories(self) -> list[Path]:
        return [p for p in (self.store / d for d in ("signals", "live", "derived")) if p.is_dir()] if self.store else []

    def allowed_paths(self) -> list[Path]:
        p = self.store / "trials.jsonl" if self.store else None
        return [p] if p and p.is_file() else []


def _filled(meta: pq.FileMetaData) -> list[str]:
    """Top-level columns with at least one value, by the footer's null counts; a column without statistics counts as filled."""
    out: dict[str, bool] = {}
    groups = [meta.row_group(g) for g in range(meta.num_row_groups)]
    for i in range(meta.num_columns):
        col = meta.schema.column(i).path.split(".", 1)[0]
        for g in groups:
            c = g.column(i)
            st = c.statistics
            if st is None or not st.has_null_count or st.null_count < c.num_values:
                out[col] = True
                break
        else:
            out.setdefault(col, not groups)
    untyped = {f.name for f in meta.schema.to_arrow_schema() if pa.types.is_null(f.type)}        # a file with only empty values may store no type
    return [c for c, has in out.items() if has and c not in untyped]
