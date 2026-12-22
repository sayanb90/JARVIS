"""SCRUM-252: health FAILs when the Track 1 signal history is missing or thin (on 5 Dec 2026 no signal had a Track 1 day and nothing said so)."""

import json
import os
import time
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from signals import backfill_job, history_coverage as hc
from signals.health import history_checks

TODAY = date(2026, 12, 7)
T1 = hc.open_days(hc.START_DEFAULT, hc.TICK_ERA - timedelta(days=1), set())          # every Track 1 weekday (no calendar in the tests)


def tiny_plan(*sids, no=()):
    rows = [{"signal": s, "family": "test", "grid": "1m", "backfill": "yes", "how": "candles"} for s in sids]
    rows += [{"signal": s, "family": "test", "grid": "tick", "backfill": "no", "how": "needs ticks"} for s in no]
    return lambda: pd.DataFrame(rows)


def put(store, sid, days, underlying="NIFTY", layer="intraday/source=candles/bucket=1m", version="v1"):
    """Day folders with a part.parquet that is NOT a parquet file: the module must never open one."""
    base = store / "signals" / sid / version / layer / f"underlying={underlying}"
    for d in days:
        p = base / f"date={d}"
        p.mkdir(parents=True, exist_ok=True)
        (p / "part.parquet").write_bytes(b"not parquet")


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("JARVIS_TRACK1_MIN_COVERAGE", raising=False)
    # A summary without a lake reads the market calendar from the default lake.  On the VPS that holds the real NSE holidays, so
    # Track 1 had 13 fewer open days there than here and the release stopped (6 Dec 2026, SCRUM-256).  Point it at an empty folder:
    # only a test that builds its own calendar sees holidays.
    from data_layer import lake as lake_mod
    monkeypatch.setattr(lake_mod, "LAKE_DIR", tmp_path / "no-default-lake")


def test_an_empty_store_fails_with_every_registered_signal_listed(tmp_path):
    s = hc.summary(tmp_path, today=TODAY)
    assert {r["signal"] for r in s["signals"]} == set(backfill_job.plan().signal)                  # every registered signal, zero days
    assert all(r["days_track1"] == 0 and r["first_day"] is None for r in s["signals"])
    status, detail = hc.verdict(s)
    assert status == "FAIL" and "0 of " in detail and "python -m signals backfill status" in detail
    (c,) = history_checks(tmp_path, today=TODAY)
    assert c.name == "signal_history" and c.status == "FAIL"


def test_full_track1_coverage_passes_and_tick_only_signals_are_not_counted(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "plan", tiny_plan("a", "b", no=("ticky",)))
    for sid in ("a", "b"):
        put(tmp_path, sid, T1)
    s = hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",))
    a = next(r for r in s["signals"] if r["signal"] == "a")
    assert a["days_track1"] == len(T1) and a["coverage_track1"] == 1.0 and a["first_day"] == "2022-11-01" and a["gap_days"] == 0
    assert hc.verdict(s)[0] == "OK"


def test_one_signal_short_warns_and_names_it_with_its_gaps(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "plan", tiny_plan("a", "b", "c"))
    for sid in ("a", "b"):
        put(tmp_path, sid, T1)
    put(tmp_path, "c", T1[: len(T1) // 2] + T1[-10:])                                                 # a hole in the middle
    s = hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",))
    c = next(r for r in s["signals"] if r["signal"] == "c")
    assert c["gap_days"] == len(T1) - len(T1) // 2 - 10                                              # days the others have and c lacks
    status, detail = hc.verdict(s)
    assert status == "WARN" and "2 of 3" in detail and "lowest: c NIFTY" in detail


def test_tick_era_days_do_not_count_as_track1(tmp_path, monkeypatch):
    """The 5 Dec 2026 store: 2 to 33 tick-era days per signal, nothing before 3 Nov."""
    monkeypatch.setattr(hc, "plan", tiny_plan("a"))
    put(tmp_path, "a", hc.open_days(hc.TICK_ERA, TODAY - timedelta(days=1), set()), layer="intraday/bucket=1m")
    s = hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",))
    (a,) = s["signals"]
    assert a["days_track1"] == 0 and a["days_track2"] == s["tracks"]["2"]["open_days"] and a["coverage_track2"] == 1.0
    assert hc.verdict(s)[0] == "FAIL"


def test_only_the_newest_version_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "plan", tiny_plan("a"))
    put(tmp_path, "a", T1, version="v1")
    put(tmp_path, "a", T1[-5:], version="v2")                                                      # a new version not yet rebuilt
    (a,) = hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",))["signals"]
    assert a["version"] == "v2" and a["days_track1"] == 5


def test_the_threshold_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "plan", tiny_plan("a"))
    put(tmp_path, "a", T1[: int(len(T1) * 0.8)])
    assert hc.verdict(hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",)))[0] == "FAIL"        # 80 % < 90 %
    monkeypatch.setenv("JARVIS_TRACK1_MIN_COVERAGE", "0.75")
    assert hc.verdict(hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",)))[0] == "OK"


def test_known_holidays_are_not_open_days(tmp_path, monkeypatch):
    from data_layer import market_calendar
    market_calendar.save([{"date": "2024-01-26", "description": "Republic Day", "holiday_type": "TRADING_HOLIDAY",
                           "closed_exchanges": ["NSE"], "open_exchanges": [], "timings": []}], tmp_path / "lake", now=datetime(2026, 12, 1))
    monkeypatch.setattr(hc, "plan", tiny_plan("a"))
    s = hc.summary(tmp_path / "store", lake=tmp_path / "lake", today=TODAY, underlyings=("NIFTY",))
    assert s["tracks"]["1"]["open_days"] == len(T1) - 1


def test_backfill_progress_is_in_the_detail(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "plan", tiny_plan("a"))
    st = {"NIFTY": {"gate": {"pass": True, "at": "2026-12-06T14:00:00"},
                    "history": {"2022-11": {"ok": True, "rows": 10}, "2022-12": {"ok": False, "error": "x"}}}}
    p = backfill_job.state_path(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(st))
    s = hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",))
    nh = next(r for r in s["backfill"] if r["underlying"] == "NIFTY" and r["layer"] == "history")
    assert nh["gate"] == "passed" and nh["done"] == 1 and nh["failed"] == ["2022-12"] and nh["next"] == "2022-12"
    assert "NIFTY history 1/" in hc.verdict(s)[1] and "(1 failed)" in hc.verdict(s)[1]


def test_listings_only_and_fast_on_thousands_of_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "plan", tiny_plan(*[f"s{i}" for i in range(8)]))
    for i in range(8):
        put(tmp_path, f"s{i}", T1)                                                                   # about 8,300 day folders
    opened = []
    real = pd.read_parquet
    monkeypatch.setattr(pd, "read_parquet", lambda *a, **k: opened.append(a) or real(*a, **k))
    t = time.perf_counter()
    s = hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",))
    assert time.perf_counter() - t < 1.0 and not opened
    assert hc.verdict(s)[0] == "OK"


def test_signals_health_reports_the_line(tmp_path, monkeypatch, capsys):
    from signals import health
    lake = tmp_path / "lake"
    (lake / "bars" / "interval=1m" / "date=2026-12-04").mkdir(parents=True)
    monkeypatch.setattr(health, "check_day", lambda lake, day: [])
    monkeypatch.setattr(health, "engine_checks", lambda store, day: [])
    assert health.main(["--lake", str(lake), "--store", str(tmp_path / "store")]) == 1
    out = capsys.readouterr().out
    assert "signal_history" in out and "FAIL" in out


def test_the_daily_health_report_has_the_line_where_a_store_exists(tmp_path, monkeypatch, capsys):
    from data_layer import health
    monkeypatch.setattr(health.shutil, "disk_usage", lambda p: type("D", (), {"total": 100, "free": 60})())
    store = tmp_path / "store"
    (store / "signals").mkdir(parents=True)
    r = health.check(datetime(2026, 12, 7, 12, 0), lake_dir=tmp_path / "lake", root=tmp_path, signal_store=store)
    out = capsys.readouterr().out
    assert "[FAIL] signal history: Track 1" in out and r.fails >= 1
    health.check(datetime(2026, 12, 7, 12, 0), lake_dir=tmp_path / "lake", root=tmp_path, signal_store=tmp_path / "none")
    assert "signal history" not in capsys.readouterr().out                                       # no store on this machine: no line


# -- the days each signal can have (SCRUM-296, decisions D1 and D2 of 11 Dec 2026) -----------------
from signals import eligibility as el                                                     # noqa: E402

OPT_DAYS = [d for d in T1 if d >= date(2024, 9, 1)]


def test_option_signals_are_measured_from_the_first_options_month(tmp_path, monkeypatch):
    """D1: no expired options exist before Sep 2024 (Upstox), so skew is complete with every day from then, not 'at 51 %'."""
    monkeypatch.setattr(hc, "plan", tiny_plan("skew", "vix_regime"))
    put(tmp_path, "skew", OPT_DAYS)
    put(tmp_path, "vix_regime", OPT_DAYS)                                                 # an index signal keeps 2022-11
    s = hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",))
    skew = next(r for r in s["signals"] if r["signal"] == "skew")
    vix = next(r for r in s["signals"] if r["signal"] == "vix_regime")
    assert skew["eligible_from"] == "2024-09-01" and skew["coverage_track1"] == 1.0 and skew["availability"] == "ok"
    assert skew["coverage_track1_all_days"] < 0.6                                         # the old measure, kept for comparison
    assert vix["eligible_from"] == "2022-11-01" and vix["coverage_track1"] < 0.6
    status, detail = hc.verdict(s)
    assert status == "WARN" and "vix_regime" in detail and "skew" not in detail.split("lowest:")[1]


def test_futures_signals_start_with_the_futures_and_optional_inputs_do_not_move_the_start():
    assert el.eligible_from("basis_roll") == date(2024, 8, 1) and el.eligible_from("future_lead") == date(2024, 8, 1)
    for sid in ("noise_band", "last30_momentum", "vol_of_vol", "manipulation_flag", "vix_regime"):   # futures / options are optional
        assert el.eligible_from(sid) == hc.START_DEFAULT, sid
    assert el.eligible_from("buy_permission") == date(2024, 9, 1)                          # through gex, vrp, term_slope: options


def test_basket_signals_are_inputs_not_available_and_do_not_count(tmp_path, monkeypatch):
    """D2: no index weights before 2026-11-16 and no look-ahead, so Track 1 has no day these can have."""
    monkeypatch.setattr(hc, "plan", tiny_plan("basket_fair_value", "constituent_flow", "implied_corr_proxy", "a"))
    put(tmp_path, "a", T1)
    s = hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",))
    rows = {r["signal"]: r for r in s["signals"]}
    for sid in ("basket_fair_value", "constituent_flow", "implied_corr_proxy"):
        assert rows[sid]["availability"] == "inputs not available" and rows[sid]["coverage_track1"] is None, sid
        assert "weights" in rows[sid]["why"]
    status, detail = hc.verdict(s)
    assert status == "OK" and "1 of 1" in detail and "3 with inputs not available" in detail


def test_sparse_signals_are_measured_by_month(tmp_path, monkeypatch):
    """pin is computed on expiry days only: one day in each month that has options is complete, not '3 %'."""
    monkeypatch.setattr(hc, "plan", tiny_plan("pin"))
    months = sorted({(d.year, d.month) for d in OPT_DAYS})
    one_a_month = [next(d for d in OPT_DAYS if (d.year, d.month) == m) for m in months]
    put(tmp_path, "pin", one_a_month[:-2])                                                 # the last two months missing
    s = hc.summary(tmp_path, today=TODAY, underlyings=("NIFTY",))
    (pin,) = [r for r in s["signals"] if r["signal"] == "pin"]
    assert pin["unit"] == "months" and pin["eligible_track1"] == len(months)
    assert pin["coverage_track1"] == round((len(months) - 2) / len(months), 4)


def test_unknown_signal_ids_keep_the_track1_start():
    assert el.eligible_from("no_such_signal") == hc.START_DEFAULT
    m = el.measure("no_such_signal", set(T1[:10]), T1)
    assert m["coverage"] == round(10 / len(T1), 4) and m["availability"] == "ok" and m["unit"] == "days"


def test_months_the_vendor_has_no_contracts_for_are_not_expected():
    """BANKNIFTY fair_straddle, Sep and Dec 2024 (SCRUM-334): no contract to price, so no job can fill them.  NIFTY has both months."""
    from signals import eligibility
    days = [date(2024, m, 15) for m in (8, 9, 10, 11, 12)] + [date(2025, 1, 15)]
    have = {date(2024, 10, 15), date(2024, 11, 15), date(2025, 1, 15)}
    bank = eligibility.measure("fair_straddle", have, days, underlying="BANKNIFTY")
    assert (bank["eligible"], bank["covered"], bank["coverage"]) == (3, 3, 1.0) and "2024-12" in bank["why"]
    nifty = eligibility.measure("fair_straddle", have, days, underlying="NIFTY")
    assert (nifty["eligible"], nifty["covered"]) == (5, 3) and "not expected" not in nifty["why"]
