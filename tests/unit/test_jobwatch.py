"""The Jobs tab's heartbeat, data written and checks (SCRUM-220), and the end-of-day tick statistics they compare against."""

import json
import re
import shutil
import tomllib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from data_layer import jobwatch, tick_stats
from data_layer.jobrun import State, parse_crontab

REPO = Path(__file__).resolve().parents[2]


def test_every_crontab_job_has_an_entry_in_jobs_toml_and_every_regex_compiles():
    """A new cron job adds its jobs.toml entry with its cron line (the rule in deploy/jobs.toml)."""
    reg = tomllib.loads((REPO / "deploy" / "jobs.toml").read_text())
    names = [j.name for j in parse_crontab((REPO / "deploy" / "crontab").read_text())]
    assert names and set(names) <= set(reg), sorted(set(names) - set(reg))
    for name, r in reg.items():
        for k in ("written",):
            if k in r:
                re.compile(r[k])
        if "beat" in r and "log" in r["beat"]:
            re.compile(r["beat"]["log"])


NOW = datetime(2026, 11, 20, 6, 0, 0, tzinfo=timezone.utc)          # 11:30 IST, in the session (slot 27)


def world(tmp_path, beat_age_s=2.5, hb_age_s=0.18, ticks=1_000_000):
    root, store, lake = tmp_path / "root", tmp_path / "store", tmp_path / "lake"
    (root / "deploy").mkdir(parents=True)
    shutil.copy(REPO / "deploy" / "jobs.toml", root / "deploy" / "jobs.toml")
    (root / "logs").mkdir()
    t = NOW - timedelta(seconds=beat_age_s)
    (root / "logs" / "fo-feed.log").write_text(
        f"{(t - timedelta(seconds=15)):%Y-%m-%d %H:%M:%S},100 INFO frames=10 ticks={ticks - 5000} ticks_written=12\n"
        f"{t:%Y-%m-%d %H:%M:%S},{t.microsecond // 1000:03d} INFO frames=77941 ticks={ticks} ticks_written=4274 policy_dropped=0\n")
    (root / "logs" / "backfill-recent.log").write_text("2026-11-19 10:40:20,510 WARNING something\n"
                                                      "recent done: days 2026-11-19; 506 calls, 189,750 bars stored, 0 empty, 3 errors\n")
    (store / "live").mkdir(parents=True)
    (store / "live" / "engine-NIFTY.heartbeat.json").write_text(json.dumps(
        {"at": str((NOW - timedelta(seconds=hb_age_s)).replace(tzinfo=None)), "engines": {"NIFTY": {"ticks": 1947976, "late": 7407, "errors": 0, "lag_s": 0.03}}}))
    d = lake / "reference" / "tick_stats" / "date=2026-11-19"
    d.mkdir(parents=True)
    prof = [int(100_000 * (i + 1)) for i in range(75)]                # 100k fo ticks per 5 minutes, usually
    (d / "summary.json").write_text(json.dumps({"day": "2026-11-19", "closed": False, "baseline_days": 20, "segments": {}, "profile": {"fo": prof}}))
    return root, store, lake


def st(name, state="running", log=None):
    return State(name, "40 3 * * 1-5", "cmd", log, state)


def test_heartbeats_are_in_milliseconds_with_their_counters_and_what_was_written(tmp_path):
    root, store, lake = world(tmp_path)
    rows = {r["name"]: r for r in jobwatch.annotate([st("fo-feed-1", log="logs/fo-feed.log"), st("signals-live-nifty", log="logs/x.log"),
                                                     st("backfill-recent", "ok", "logs/backfill-recent.log")], root, store, lake, NOW)}
    feed = rows["fo-feed-1"]
    assert feed["beat_ms"] == pytest.approx(2500, abs=1) and feed["beat_counters"] == {"frames": 77941, "ticks": 1_000_000}
    assert feed["written"].startswith("frames=77941 ticks=1000000")
    eng = rows["signals-live-nifty"]
    assert eng["beat_ms"] == pytest.approx(180, abs=1) and "lag 30 ms" in eng["beat_text"] and eng["check_tag"] == "PASS"
    assert rows["backfill-recent"]["written"].startswith("recent done: days 2026-11-19") and rows["backfill-recent"]["check_tag"] == "PASS"
    assert jobwatch.fmt_ms(180) == "180 ms" and jobwatch.fmt_ms(61_000) == "1.0 min"


def test_a_missed_beat_and_a_slow_pace_are_warnings_in_the_session_only(tmp_path):
    root, store, lake = world(tmp_path, beat_age_s=75, hb_age_s=12)
    rows = {r["name"]: r for r in jobwatch.annotate([st("fo-feed-1", log="logs/fo-feed.log"), st("signals-live-nifty")], root, store, lake, NOW)}
    assert rows["fo-feed-1"]["check_tag"] == "WARN" and "no beat for" in rows["fo-feed-1"]["check_text"]
    assert rows["signals-live-nifty"]["check_tag"] == "WARN"                            # 12 s against a 250 ms beat (limit 10 s)
    after = NOW.replace(hour=12)                                                        # after the close nothing is expected to beat
    rows = {r["name"]: r for r in jobwatch.annotate([st("fo-feed-1", log="logs/fo-feed.log")], root, store, lake, after)}
    assert rows["fo-feed-1"]["check_tag"] == "PASS"
    root, store, lake = world(tmp_path / "b", ticks=600_000)                           # slot 27: usually 2.8 M fo ticks, 1.4 M per shard
    r = jobwatch.annotate([st("fo-feed-1", log="logs/fo-feed.log")], root, store, lake, NOW)[0]
    assert r["check_tag"] == "WARN" and "of the usual ticks" in r["check_text"] and r["pace"] == pytest.approx(600_000 / 1_400_000, abs=1e-3)
    h = jobwatch.data_health(lake, [r], NOW)
    assert h["pace"]["fo"]["ticks"] == 600_000 and h["pace"]["fo"]["expected"] == 2_800_000


def test_failed_lost_and_late_runs_are_checks_too(tmp_path):
    root, store, lake = world(tmp_path)
    rows = jobwatch.annotate([st("fx", "failed"), st("eod-fo", "lost"), st("participant-oi", "late")], root, store, lake, NOW)
    assert [r["check_tag"] for r in rows] == ["FAIL", "FAIL", "WARN"]


# ------------------------------------------------------------------------------------------------ end-of-day tick statistics
def write_day(lake, d, gap0_ms, n=3, segment="fo", expiry="2027-01-28"):
    t0 = pd.Timestamp(d) + pd.Timedelta(hours=3, minutes=45)
    rows = []
    for k in range(n):
        gap = gap0_ms if k == 0 else 500
        m = int(6.25 * 3600 * 1000 / gap)
        t = t0 + pd.to_timedelta(np.arange(m) * gap, unit="ms")
        rows.append(pd.DataFrame({"ts": t, "rts": t, "symbol": f"NIFTY_2400{k}_CE_{expiry}", "ltp": 1.0}))
    f = Path(lake) / "ticks" / f"segment={segment}" / f"date={d}"
    f.mkdir(parents=True)
    pd.concat(rows).to_parquet(f / "ticks.parquet", index=False)


def test_tick_stats_measure_gaps_in_ms_and_flag_a_slowed_instrument_against_its_20_sessions(tmp_path):
    lake = tmp_path / "lake"
    days = [d for d in (date(2026, 11, 2) + timedelta(days=i) for i in range(9)) if d.weekday() < 5]
    for d in days[:-1]:
        write_day(lake, d, 500)
    write_day(lake, days[-1], 4000)                                                     # one option slows to an update every 4 s
    for d in days:
        s = tick_stats.daily(lake, d, log=lambda *a: None)
    sym = pd.read_parquet(tick_stats.out_dir(lake, days[-1]) / "symbols.parquet").set_index("symbol")
    assert sym.loc["NIFTY_24000_CE_2027-01-28", "gap_p50_ms"] == pytest.approx(4000) and sym.loc["NIFTY_24001_CE_2027-01-28", "gap_p50_ms"] == pytest.approx(500)
    assert s["baseline_days"] == 6 and s["slow_count"] == 1 and s["slow"][0]["symbol"] == "NIFTY_24000_CE_2027-01-28"
    assert s["slow"][0]["gap_p50_ms_20d"] == pytest.approx(500) and s["segments"]["fo"]["share_of_median"] == pytest.approx(95625 / 135000, rel=1e-3)
    assert len(s["profile"]["fo"]) == 75 and s["profile"]["fo"][-1] == 135000                   # the usual cumulative ticks per 5 minutes
    assert tick_stats.latest_summary(lake)["day"] == str(days[-1])


def test_an_expired_option_is_not_missing_and_a_closed_day_is_not_a_baseline(tmp_path, monkeypatch):
    lake = tmp_path / "lake"
    days = [d for d in (date(2026, 11, 2) + timedelta(days=i) for i in range(9)) if d.weekday() < 5]
    for d in days[:-1]:
        write_day(lake, d, 500, n=2)
        write_day(lake, d, 500, n=1, segment="eq", expiry="2026-11-05")                  # expires on the 5th
    write_day(lake, days[-1], 500, n=1)                                                 # NIFTY_24001 (still listed) is gone
    for d in days:
        s = tick_stats.daily(lake, d, log=lambda *a: None)
    assert s["missing"] == ["NIFTY_24001_CE_2027-01-28"]
    from data_layer import market_calendar
    closed = days[2]
    real = market_calendar.status
    monkeypatch.setattr(market_calendar, "status", lambda d, *a, **k: type("S", (), {"expects_data": d != closed})())
    s2 = tick_stats.daily(lake, closed, log=lambda *a: None)
    assert s2["closed"] is True
    assert tick_stats.daily(lake, days[-1], log=lambda *a: None)["baseline_days"] == 5            # the closed day left out of the baseline
