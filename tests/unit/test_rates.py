"""Money-market rates (SCRUM-186): the RBI home page's Current Rates block (real, trimmed), files saved by hand, and rate_on."""

import json
from datetime import date
from pathlib import Path

import pytest

from data_layer import rates as r
from data_layer.nse_archive import ParseError

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "rates"
PAGE = (FIX / "rbi_home_2027-01-01.html").read_text()


TODAY = date(2027, 1, 1)


def test_rbi_page_values():
    df = r.parse_rbi(PAGE, TODAY)
    assert dict(zip(df["series"], df["value_pct"])) == {
        "repo": 6.00, "sdf": 5.75, "msf": 6.25, "bank_rate": 6.25, "reverse_repo": 3.35, "tbill_91d": 6.1077, "tbill_182d": 6.6192,
        "tbill_364d": 6.7087, "call_low": 4.80, "call_high": 6.30}
    assert (df["source"] == "RBI").all() and len(df) == 10 and set(df["date"]) == {TODAY}


def test_the_call_rates_take_the_date_of_their_own_note():
    """A group can have more than one note, each with its mark; the day a call rate is from stands in the note with the mark of its row."""
    page = PAGE.replace('"notes":["* as on January 1, 2027"]', '"notes":["# as on January 1, 2027","* as on December 31, 2026"]', 1)
    df = r.parse_rbi(page, TODAY)
    assert set(df[df["series"].str.startswith("call")]["date"]) == {date(2026, 12, 31)} and set(df["date"]) == {TODAY, date(2026, 12, 31)}


def test_checks():
    with pytest.raises(ParseError, match="not on the page"):
        r.parse_rbi(PAGE.replace("Policy Repo Rate", "Policy Rate"), TODAY)
    with pytest.raises(ParseError, match="corridor"):
        r.parse_rbi(PAGE.replace('"5.75%"', '"6.15%"'), TODAY)
    with pytest.raises(ParseError, match="as on"):
        r.parse_rbi(PAGE, date(2026, 12, 30))                  # call rates dated after "today"
    with pytest.raises(ParseError, match="as on"):
        r.parse_rbi(PAGE, date(2027, 2, 15))                   # a stale page
    with pytest.raises(ParseError, match="as on"):
        r.parse_rbi(PAGE.replace("* as on January 1, 2027", "* provisional"), TODAY)


@pytest.mark.parametrize("page", ["", "<table><tr><th>Policy Repo Rate</th><td>: 6.00%</td></tr></table>", PAGE.replace("current_rates", "x"),
                                  PAGE.replace('{"body"', '{"body'),
                                  PAGE.replace('"data":{"title":"Current Rates"', '"data":null,"x":{"title":"Current Rates"')])
def test_a_page_of_another_design_is_reported(tmp_path, page):
    assert "Current Rates" in r.daily(tmp_path, fetch=lambda url: (200, page.encode()), today=TODAY)["error"]
    assert r.load(tmp_path).empty


def test_daily_stores_and_rate_on(tmp_path):
    res = r.daily(tmp_path, fetch=lambda url: (200, PAGE.encode()), today=TODAY)
    assert res["stored"] == 10 and "note" not in res and r.table_path(tmp_path).exists()
    assert r.rate_on(tmp_path, TODAY, "repo") == pytest.approx(0.06)
    assert r.rate_on(tmp_path, date(2027, 1, 8), "tbill_91d") == pytest.approx(0.061077)
    assert r.rate_on(tmp_path, date(2026, 12, 31), "repo") == 0.065            # nothing on or before that day: the default
    assert r.rate_on(tmp_path, TODAY) == 0.065                                 # no MIBOR stored yet
    assert r.rate_on(tmp_path / "nowhere", TODAY, default=0.07) == 0.07
    again = r.daily(tmp_path, fetch=lambda url: (200, PAGE.encode()), today=TODAY)
    assert again["rows"] == 10                                                   # upserted, not doubled
    s = r.status(tmp_path)
    assert s["repo"]["value_pct"] == 6.0 and s["bytes"] > 0


def test_daily_reports_a_refusal(tmp_path):
    assert "HTTP 403" in r.daily(tmp_path, fetch=lambda url: (403, b""), today=TODAY)["error"]


def test_import_a_rate_file_saved_by_hand(tmp_path):
    p = tmp_path / "mibor.csv"
    p.write_text("Date,Overnight MIBOR (%)\n10-11-2026,5.52\n11-11-2026,5.49\n12-11-2026,5.45\n")
    df = r.parse_rate_file(p, "mibor_overnight", "FBIL")
    assert list(df["value_pct"]) == [5.52, 5.49, 5.45] and df["date"].iloc[0] == date(2026, 11, 10)
    r.save(df, tmp_path)
    assert r.rate_on(tmp_path, date(2026, 11, 13)) == pytest.approx(0.0545)
    assert r.rate_on(tmp_path, date(2026, 11, 11)) == pytest.approx(0.0549)
    bad = tmp_path / "bad.csv"
    bad.write_text("Date,Rate\n10-11-2026,545\n")
    with pytest.raises(ParseError, match="outside"):
        r.parse_rate_file(bad, "mibor_overnight", "FBIL")


# -- a call rate RBI leaves blank (SCRUM-351) ---------------------------------------------------
def _cell(label, text, page=PAGE):
    import re
    out, n = re.subn(rf'("label":"{label}","value":)"[^"]*"', lambda m: m.group(1) + json.dumps(text), page)
    assert n == 1
    return out


def _call_cell(text):
    return _cell("Call Rates", text)


def test_a_blank_call_rate_is_left_out_and_the_other_rates_are_stored(tmp_path):
    page = _call_cell("-%")                                      # 21 Dec 2026, on the old page: ": -% *"
    res = r.daily(tmp_path, fetch=lambda url: (200, page.encode()), today=TODAY)
    assert "error" not in res and res["stored"] == 8 and "no call rate" in res["note"]
    assert r.rate_on(tmp_path, TODAY, "repo") == pytest.approx(0.06)
    assert not set(r.load(tmp_path)["series"]) & {"call_low", "call_high"}


def test_a_call_rate_in_an_unknown_format_still_fails(tmp_path):
    for cell in ("5.10%", "5.10 to 5.60"):
        assert "call rates" in r.daily(tmp_path, fetch=lambda url: (200, _call_cell(cell).encode()), today=TODAY)["error"]
    assert r.load(tmp_path).empty


# -- a T-bill cut-off RBI leaves blank (SCRUM-365) ----------------------------------------------
def test_a_blank_tbill_is_left_out_and_the_other_rates_are_stored(tmp_path):
    page = _cell("182 day T-bills", "-%")                        # 23 and 24 Dec 2026, on the old page: ": -%*"
    r.daily(tmp_path, fetch=lambda url: (200, PAGE.encode()), today=TODAY)
    res = r.daily(tmp_path, fetch=lambda url: (200, page.encode()), today=date(2027, 1, 2))
    assert "error" not in res and res["stored"] == 9 and "tbill_182d" in res["note"] and "call" not in res["note"]
    df = r.load(tmp_path)
    assert set(df[df["date"] == date(2027, 1, 2)]["series"]) == {"repo", "sdf", "msf", "bank_rate", "reverse_repo", "tbill_91d", "tbill_364d"}
    assert r.rate_on(tmp_path, date(2027, 1, 2), "tbill_182d") == pytest.approx(0.066192)      # the last auction's value carries on


def test_blank_tbill_and_call_rate_on_the_same_day(tmp_path):
    page = _cell("91 day T-bills", "-%", _call_cell("-% - -%"))
    res = r.daily(tmp_path, fetch=lambda url: (200, page.encode()), today=TODAY)
    assert res["stored"] == 7 and "tbill_91d" in res["note"] and "call" in res["note"]


def test_a_blank_policy_rate_or_an_unknown_tbill_format_still_fails(tmp_path):
    for page in (_cell("Policy Repo Rate", "-%"), _cell("Bank Rate", None), _cell("182 day T-bills", "6.51"), _cell("182 day T-bills", "")):
        assert "no percentage" in r.daily(tmp_path, fetch=lambda url: (200, page.encode()), today=TODAY)["error"]
    assert r.load(tmp_path).empty
