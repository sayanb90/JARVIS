"""Filters written into a typed query (webapp/query_filter.py): the text, and that it returns the same rows as filtering from outside."""
import duckdb
import pytest

from webapp import query_filter as qf


@pytest.fixture(scope="module")
def con():
    c = duckdb.connect()
    c.execute("""CREATE TABLE t AS SELECT * FROM (VALUES
        ('NIFTY50', 'A_1', 1.5, DATE '2026-12-28', TIMESTAMP '2026-12-28 09:15', true, 1),
        ('NIFTYBANK', 'AB1', 20, DATE '2026-12-29', TIMESTAMP '2026-12-29 09:15', false, 2),
        ('NIFTYBANK', 'O''X', NULL, DATE '2026-12-29', TIMESTAMP '2026-12-29 15:29', NULL, 3)) v("index", symbol, px, date, ts, ok, id)""")
    return c


def types(con, sql):
    return {r[0]: r[1] for r in con.execute(f"DESCRIBE SELECT * FROM (\n{sql}\n)").fetchall()}


def go(con, sql, *filters):
    return qf.apply(sql, [dict(zip(("column", "op", "value"), f)) for f in filters], types(con, sql))


def ids(con, sql):
    r = con.execute(sql); at = [d[0] for d in r.description].index("id")
    return sorted(x[at] for x in r.fetchall())


@pytest.mark.parametrize("filters,want", [
    ([("index", "is", "NIFTYBANK")], [2, 3]),
    ([("index", "is", "NIFTYBANK"), ("index", "is", "NIFTY50")], [1, 2, 3]),                   # the same column twice: either value
    ([("index", "is not", "NIFTYBANK")], [1]),
    ([("symbol", "contains", "a_")], [1]),                                                     # _ and % are letters here, not wildcards
    ([("symbol", "contains", "b")], [2]),
    ([("symbol", "is", "O'X")], [3]),
    ([("px", "at least", "1.5"), ("px", "at most", "1,000")], [1, 2]),
    ([("px", "is empty", "")], [3]),
    ([("px", "is not empty", "")], [1, 2]),
    ([("px", "contains", "0")], [2]),
    ([("date", "is", "2026-12-29")], [2, 3]),
    ([("ts", "is", "2026-12-29")], [2, 3]),                                                    # a day against a time: the whole day
    ([("ts", "at most", "2026-12-29")], [1, 2, 3]),
    ([("ts", "at least", "2026-12-29 10:00")], [3]),
    ([("ok", "is", "True")], [1]),
])
def test_each_condition_picks_its_rows(con, filters, want):
    assert ids(con, go(con, "SELECT * FROM t", *filters)) == want


F = ("index", "is", "NIFTYBANK")


@pytest.mark.parametrize("sql,want", [
    ("SELECT * FROM t", "SELECT * FROM t\nWHERE \"index\" = 'NIFTYBANK'"),
    ("SELECT id, \"index\"\nFROM t\nORDER BY id DESC\nLIMIT 1", "SELECT id, \"index\"\nFROM t\nWHERE \"index\" = 'NIFTYBANK'\nORDER BY id DESC\nLIMIT 1"),
    ("SELECT * FROM t WHERE id > 1 LIMIT 5", "SELECT * FROM t WHERE id > 1\n  AND \"index\" = 'NIFTYBANK'\nLIMIT 5"),
    ("SELECT * FROM t WHERE id = 1 OR id = 2", "SELECT * FROM t WHERE (id = 1 OR id = 2)\n  AND \"index\" = 'NIFTYBANK'"),
    ("SELECT * FROM t WHERE id IN (SELECT id FROM t WHERE id = 1 OR id = 2)",
     "SELECT * FROM t WHERE id IN (SELECT id FROM t WHERE id = 1 OR id = 2)\n  AND \"index\" = 'NIFTYBANK'"),
])
def test_a_plain_query_gets_the_condition_in_its_own_where(con, sql, want):
    assert go(con, sql, F) == want
    con.execute(want)


@pytest.mark.parametrize("sql", [
    "SELECT * FROM t WHERE symbol <> ' WHERE ( ORDER BY '",
    "SELECT * FROM t -- all of it",
    "SELECT * FROM t WHERE id > 0 -- WHERE id = 1 OR",
    "SELECT * FROM t WHERE id = 1 OR id = 2 -- two )",
    "SELECT * /* FROM x */ FROM t",
    "SELECT * FROM t a JOIN t b USING (id, \"index\")",
    "SELECT * FROM t, (SELECT 1 AS one)",
    "SELECT \"index\", max(id) AS id FROM t GROUP BY 1",
    "SELECT \"index\", id + 0 AS id FROM t",
    "WITH x AS (SELECT * FROM t) SELECT * FROM x",
    "SELECT * FROM t UNION ALL SELECT * FROM t",
    "SELECT * FROM t WHERE id > 0 UNION ALL SELECT * FROM t ORDER BY id",
    "SELECT * FROM t QUALIFY row_number() OVER (ORDER BY id) > 1",
    "SELECT 'NIFTY50' AS \"index\", id FROM t",
    "SELECT * FROM t WHERE symbol = $$it's$$",
    "SELECT DISTINCT \"index\", id FROM t",
    "FROM t",
])
def test_any_other_query_gives_the_rows_a_filter_from_outside_gives(con, sql):
    want = ids(con, f"SELECT * FROM (\n{sql}\n) AS z WHERE \"index\" = 'NIFTYBANK'")
    assert ids(con, go(con, sql, F)) == want


@pytest.mark.parametrize("f,says", [
    (("nosuch", "is", "1"), "no column named"), (("px", "is", "1; DROP"), "holds numbers"), (("px", "is", "nan"), "holds numbers"),
    (("date", "is", "29 Dec"), "needs a day"), (("ts", "is", "x"), "or a time"), (("ok", "is", "yes"), "true or false"),
    (("index", "is", " "), "choose a value"), (("index", "or 1=1", "x"), "unknown condition"), (("index", "is", "x" * 201), "too long"),
])
def test_a_filter_that_makes_no_sense_is_refused_with_a_sentence(con, f, says):
    with pytest.raises(ValueError, match=says):
        go(con, "SELECT * FROM t", f)
