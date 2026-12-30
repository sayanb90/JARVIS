"""Filters picked on the page, written into the SQL of the admin Query tab (SCRUM-415).

`apply(sql, filters, types)` returns the query with the filters in it.  A plain `SELECT columns FROM table [WHERE ...] [ORDER BY ...] [LIMIT ...]` gets the
conditions in its own WHERE, before the LIMIT, so the text stays readable; anything else (joins, groups, WITH, expressions) is put in brackets and
filtered from outside, which is right for every query.  Nothing runs here: the result goes through the same read-only checks as a typed query."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

OPS = ("is", "is not", "contains", "at least", "at most", "is empty", "is not empty")
NO_VALUE = ("is empty", "is not empty")
MAX_FILTERS, MAX_VALUE = 20, 200
_SKIP = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|--[^\n]*|/\*.*?\*/""", re.S)
_COL = r"\w+"
_PLAIN = re.compile(rf"\s*SELECT\s+(?:\*|{_COL}(?:\s*,\s*{_COL})*)\s+FROM\s+{_COL}(?:\.{_COL})*(?:\s*\(\s*\))?"
                    r"(?:\s+WHERE\s+(?P<where>.+?))?(?P<tail>\s+(?:ORDER\s+BY|LIMIT)\b.*)?\s*", re.S | re.I)
_CLAUSE = re.compile(r"\b(GROUP|HAVING|QUALIFY|WINDOW|UNION|INTERSECT|EXCEPT|JOIN|USING|TABLESAMPLE|FROM|SELECT|WHERE)\b", re.I)
_RESERVED = {"index"}                                  # not reserved for DuckDB, but quoted everywhere on the page and in the docs


def kind(sql_type: str) -> str:
    """What a column holds, for the page: text, number, date, time, bool or other."""
    t = sql_type.upper()
    if t.endswith("]") or t.startswith(("STRUCT", "MAP", "UNION", "BLOB")):
        return "other"
    if t.startswith(("VARCHAR", "ENUM", "UUID")):
        return "text"
    if t.startswith("DATE"):
        return "date"
    if t.startswith("TIMESTAMP"):
        return "time"
    if t == "BOOLEAN":
        return "bool"
    return "number" if re.match(r"(U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?|FLOAT|DOUBLE|DECIMAL)", t) else "other"


def ident(name: str) -> str:
    plain = re.fullmatch(r"[a-z_][a-z0-9_]*", name) and name not in _RESERVED and name not in _keywords()
    return name if plain else '"' + name.replace('"', '""') + '"'


def _keywords() -> set[str]:
    global _KEYWORDS
    if _KEYWORDS is None:
        import duckdb
        with duckdb.connect() as con:
            _KEYWORDS = {r[0] for r in con.execute("SELECT keyword_name FROM duckdb_keywords() WHERE keyword_category <> 'unreserved'").fetchall()}
    return _KEYWORDS


_KEYWORDS: set[str] | None = None


def _text(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def _literal(col: str, k: str, value: str) -> tuple[str, str]:
    """(left side, literal) for a comparison; ValueError with a sentence for the page when the value does not fit the column."""
    c = ident(col)
    if k == "number":
        try:
            n = Decimal(value.replace(",", ""))
        except InvalidOperation:
            n = None
        if n is None or not n.is_finite():
            raise ValueError(f"{col} holds numbers: {value!r} is not one")
        return c, f"{n:f}" if abs(n.adjusted()) < 30 else str(n)
    if k == "bool":
        if value.lower() not in ("true", "false"):
            raise ValueError(f"{col} is either true or false")
        return c, value.lower()
    if k in ("date", "time"):
        day = re.fullmatch(r"\d{4}-\d\d-\d\d", value)
        try:
            date.fromisoformat(value) if day else datetime.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{col} needs a day such as 2026-12-29" + ("" if k == "date" else " or a time such as 2026-12-29 09:30")) from None
        return (f"CAST({c} AS DATE)" if k == "time" and day and col != "date" else c), _text(value)      # a day against a time: the whole day
    return c, _text(value)


def conditions(filters: list[dict], types: dict[str, str]) -> list[str]:
    """One SQL condition per filter; several "is" on one column become one IN list."""
    if len(filters) > MAX_FILTERS:
        raise ValueError(f"at most {MAX_FILTERS} filters")
    out: list[str] = []
    equal: dict[str, tuple[int, str, list[str]]] = {}
    for f in filters:
        col, op, value = str(f.get("column", "")), str(f.get("op", "")), str(f.get("value") if f.get("value") is not None else "").strip()
        if col not in types:
            raise ValueError(f"this query has no column named {col[:80]!r}")
        if op not in OPS:
            raise ValueError("unknown condition")
        k = kind(types[col])
        if op in NO_VALUE:
            out.append(f"{ident(col)} IS {'NOT ' if op == 'is not empty' else ''}NULL")
            continue
        if not value:
            raise ValueError(f"choose a value for {col}")
        if len(value) > MAX_VALUE:
            raise ValueError("value too long")
        if op == "contains":
            esc = re.sub(r"([\\%_])", r"\\\1", value)
            left = ident(col) if k == "text" else f"CAST({ident(col)} AS VARCHAR)"
            out.append(f"{left} ILIKE {_text('%' + esc + '%')}" + (r" ESCAPE '\'" if esc != value else ""))
            continue
        if k == "other":
            raise ValueError(f"{col} can only be filtered with contains, is empty or is not empty")
        left, lit = _literal(col, k, value)
        if op == "is":
            if left in equal:
                at, _, lits = equal[left]
                if lit not in lits:
                    lits.append(lit)
                out[at] = f"{left} IN ({', '.join(lits)})" if len(lits) > 1 else f"{left} = {lits[0]}"
                continue
            equal[left] = (len(out), left, [lit])
        out.append(f"{left} {({'is': '=', 'is not': '<>', 'at least': '>=', 'at most': '<='})[op]} {lit}")
    return out


def _mask(sql: str) -> str | None:
    """The query with strings, quoted names, comments and everything in brackets blanked out, same length; None when that cannot be done safely."""
    if "$" in sql or re.search(r"\b[eE]'", sql):       # dollar-quoted and E'' strings have their own escapes
        return None
    s = _SKIP.sub(lambda m: (" " if m[0][:2] in ("--", "/*") else "q") * len(m[0]), sql)
    out, depth = [], 0
    for ch in s:
        depth -= ch == ")"
        if depth < 0:
            return None
        out.append(ch if not depth else " ")
        depth += ch == "("
    return "".join(out) if depth == 0 else None


def apply(sql: str, filters: list[dict], types: dict[str, str]) -> str:
    conds = conditions(filters, types)
    if not conds:
        return sql
    masked = _mask(sql)
    m = _PLAIN.fullmatch(masked) if masked is not None else None
    if m and not _CLAUSE.search((m["where"] or "") + " " + (m["tail"] or "")):
        cut = m.start("tail") if m["tail"] else len(sql)
        head, tail = sql[:cut].rstrip(), sql[cut:].strip()
        if m["where"]:
            a = m.start("where")
            first = sql[a:cut].strip()
            if re.search(r"\bOR\b", m["where"], re.I):
                first = f"({first}\n)" if "--" in first else f"({first})"
            head = sql[:a] + "\n  AND ".join([first, *conds])
        else:
            head += "\nWHERE " + "\n  AND ".join(conds)
        return head + (f"\n{tail}" if tail else "")
    return f"SELECT *\nFROM (\n{sql}\n) AS t\nWHERE " + "\n  AND ".join(conds)
