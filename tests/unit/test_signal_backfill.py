"""The signal history backfill job: what can be backfilled, and the resumable, gated, time- and memory-limited run (runners stubbed)."""
from __future__ import annotations

import fcntl
from datetime import date, datetime

import pytest

from signals import backfill_job as bj

NOW = datetime(2026, 11, 18, 12, 0)             # a Wednesday, after the session
YDAY = date(2026, 11, 17)


class Harness:
    def __init__(self, tmp_path, gate_pass=True, fail=(), secs=1.0):
        self.lake, self.root = tmp_path / "lake", tmp_path / "store"
        self.lake.mkdir(parents=True)
        self.calls, self.ranges, self.gates, self.fail, self.gate_pass, self.t, self.secs = [], [], [], set(fail), gate_pass, 0.0, secs

    def hist(self, lake, root, u, a, b):
        self.calls.append(("history", u, f"{a:%Y-%m}", b))
        self.ranges.append(("history", a, b))
        if (u, f"{a:%Y-%m}") in self.fail:
            raise RuntimeError("boom")
        return {"vrp": 10, "pin": 5}

    def minute(self, lake, root, u, a, b):
        self.calls.append(("minute", u, f"{a:%Y-%m}", b))
        self.ranges.append(("minute", a, b))
        return {"vrp": 100}

    def gate(self, lake, root, u, d0, d1):
        self.gates.append(u)
        return {"pass": self.gate_pass, "median_abs": 0.003, "p95_abs": 0.01, "n": 500, "reason": None if self.gate_pass else "too far apart"}

    def clock(self):
        self.t += self.secs
        return self.t

    def run(self, **kw):
        args = dict(lake=self.lake, root=self.root, underlyings=("NIFTY",), d0=date(2026, 9, 1), now=lambda: NOW, run_history=self.hist,
                    run_minute=self.minute, gate=self.gate, memory=lambda: 99.0, clock=self.clock, log=lambda *_: None)
        args.update(kw)
        return bj.run_job(**args)


# -- what can be backfilled ----------------------------------------------------------------------
def test_plan_marks_live_only_signals_as_not_backfillable_and_names_proxies():
    df = bj.plan().set_index("signal")
    assert df.loc["book_pressure", "backfill"] == "no" and "5-level book" in df.loc["book_pressure", "how"]
    assert df.loc["signed_flow", "backfill"] == "no" and "vol_demand_proxy" in df.loc["signed_flow", "how"]
    assert df.loc["vrp", "backfill"] == "yes" and "every minute" in df.loc["vrp", "how"]
    assert df.loc["noise_band", "how"] == "per minute"
    assert df.loc["basket_fair_value", "backfill"] == "partly" and "weights" in df.loc["basket_fair_value", "how"]
    assert set(df["backfill"]) == {"yes", "no", "partly"}


def test_plan_covers_every_registered_signal():
    import signals.catalogue  # noqa: F401
    from signals.framework import REGISTRY
    assert set(bj.plan()["signal"]) == set(REGISTRY)


# -- the run ---------------------------------------------------------------------------------------
def test_months_run_oldest_first_and_the_minute_layer_stops_before_the_tick_era(tmp_path):
    h = Harness(tmp_path)
    r = h.run()
    assert r.code == 0 and "finished" in r.message
    hist = [c[2] for c in h.calls if c[0] == "history"]
    assert hist == ["2026-09", "2026-10", "2026-11"]                             # oldest first, through yesterday
    assert [c[2] for c in h.calls if c[0] == "minute"] == ["2026-09", "2026-10", "2026-11"]
    assert [c[3] for c in h.calls if c[0] == "minute"][-1] == date(2026, 11, 2)    # from 2026-11-03 the live engine covers every bucket
    assert [c[3] for c in h.calls if c[0] == "history"][-1] == YDAY


def test_a_rerun_the_same_day_does_nothing_and_the_next_day_adds_only_the_new_days(tmp_path):
    h = Harness(tmp_path)
    h.run()
    h.calls.clear()
    r = h.run()
    assert h.calls == [] and r.chunks == 0 and "nothing left to do" in r.message
    h.ranges.clear()
    r = h.run(now=lambda: datetime(2026, 11, 19, 12, 0))                               # a day later: yesterday is now 18 Nov
    assert h.ranges == [("history", date(2026, 11, 18), date(2026, 11, 18))]            # one day, not the whole month again
    assert bj.load_state(h.root)["NIFTY"]["history"]["2026-11"]["through"] == "2026-11-18"


def test_state_records_rows_and_signal_counts(tmp_path):
    h = Harness(tmp_path)
    h.run()
    st = bj.load_state(h.root)
    m = st["NIFTY"]["history"]["2026-10"]
    assert m["ok"] and m["rows"] == 15 and m["signals"] == {"vrp": 10, "pin": 5}


def test_failed_month_is_recorded_retried_and_makes_the_exit_code_one(tmp_path):
    h = Harness(tmp_path, fail=[("NIFTY", "2026-10")])
    r = h.run()
    assert r.code == 1 and "failed" in r.message
    st = bj.load_state(h.root)["NIFTY"]["history"]
    assert st["2026-10"]["ok"] is False and "boom" in st["2026-10"]["error"] and st["2026-09"]["ok"] and st["2026-11"]["ok"]
    h.fail.clear()
    h.calls.clear()
    h.ranges.clear()
    r = h.run()
    assert h.ranges == [("history", date(2026, 10, 1), date(2026, 10, 31))] and r.code == 0      # retried from the start of the month


def test_three_failures_in_a_row_stop_the_run(tmp_path):
    h = Harness(tmp_path, fail=[("NIFTY", m) for m in ("2026-07", "2026-08", "2026-09")])
    r = h.run(d0=date(2026, 7, 1))                                                      # Oct and Nov would work, but the run stops first
    assert "failed in a row" in r.message
    assert len([c for c in h.calls if c[0] == "history"]) == 3


def test_a_failure_streak_stops_that_underlying_only_and_the_others_go_on(tmp_path):
    """SCRUM-269: on 6 Dec 2026 three failed NIFTY months (2024-09..11) stopped the whole job, so BANKNIFTY never ran."""
    h = Harness(tmp_path, fail=[("NIFTY", m) for m in ("2026-07", "2026-08", "2026-09")])
    logs = []
    r = h.run(d0=date(2026, 7, 1), underlyings=("NIFTY", "BANKNIFTY"), log=logs.append)
    hist = [c[1:3] for c in h.calls if c[0] == "history"]
    assert hist[:3] == [("NIFTY", "2026-07"), ("NIFTY", "2026-08"), ("NIFTY", "2026-09")]
    assert ("NIFTY", "2026-10") not in hist                                             # the rest of NIFTY waits for the next run
    assert [m for u, m in hist if u == "BANKNIFTY"] == ["2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
    assert r.code == 1 and "NIFTY stopped after 3 months failed in a row" in r.message
    assert bj.load_state(h.root)["BANKNIFTY"]["history"]["2026-11"]["ok"]
    assert not bj.last_stop(h.root)                                                     # not a stop of the job
    assert any("the other underlyings go on" in m for m in logs)


def test_a_failed_month_keeps_the_line_of_our_code_that_raised_and_logs_the_traceback(tmp_path):
    """SCRUM-269: the state file kept only the message, and finding basket.py:250 took a separate diagnostic run on the VPS."""
    h = Harness(tmp_path, fail=[("NIFTY", "2026-10")])
    logs = []
    h.run(log=logs.append)
    v = bj.load_state(h.root)["NIFTY"]["history"]["2026-10"]
    assert v["error"] == "RuntimeError: boom"
    assert v["where"].startswith("tests/unit/test_signal_backfill.py:") and v["where"].split(" < ")[0].endswith(" hist")
    assert any("Traceback (most recent call last)" in m and 'raise RuntimeError("boom")' in m for m in logs)
    assert any(m.endswith(f"FAILED RuntimeError: boom at {v['where']}") for m in logs)
    text = bj.status_text(h.root, today=date(2026, 11, 18))
    assert f"2026-10: RuntimeError: boom at {v['where']}" in text


def test_where_failed_skips_library_frames():
    import pandas as pd
    try:
        pd.Series([pd.NA], dtype="object").astype(int)
    except TypeError as exc:
        w = bj.where_failed(exc)
    assert w.startswith("tests/unit/test_signal_backfill.py:") and "pandas" not in w


def test_the_gate_checks_the_live_sessions_to_yesterday_whatever_to_is(tmp_path):
    """SCRUM-276: with --to 2024-09-30 the gate got the window 2026-11-03..2024-09-30, failed, and no month ran, so a past month could
    not be reproduced into a scratch store."""
    h = Harness(tmp_path)
    windows = []
    real = h.gate
    h.gate = lambda lake, root, u, d0, d1: windows.append((d0, d1)) or real(lake, root, u, d0, d1)
    r = h.run(d0=date(2024, 8, 1), d1=date(2024, 9, 30))
    assert windows == [(bj.TICK_ERA, YDAY)]
    assert [c[2] for c in h.calls if c[0] == "history"] == ["2024-08", "2024-09"]
    assert r.code == 0 and r.chunks >= 2


def test_a_failed_gate_skips_the_underlying_and_a_pass_is_cached(tmp_path):
    h = Harness(tmp_path, gate_pass=False)
    r = h.run(underlyings=("NIFTY", "BANKNIFTY"))
    assert h.calls == [] and r.chunks == 0 and h.gates == ["NIFTY", "BANKNIFTY"]
    assert bj.load_state(h.root)["NIFTY"]["gate"]["pass"] is False
    h2 = Harness(tmp_path / "ok")
    h2.run()
    h2.run()
    assert h2.gates == ["NIFTY"]                                                      # asked once, not again within 14 days


def test_time_limit_stops_between_months_and_the_next_run_continues(tmp_path):
    h = Harness(tmp_path, secs=60)                                                     # every clock reading is a minute later
    r = h.run(max_minutes=3)
    assert "time limit" in r.message and r.code == 0 and 0 < r.chunks < 6
    done = r.chunks
    h.t, h.calls = 0.0, []
    r2 = h.run(max_minutes=999)
    assert r2.code == 0 and "stopped" not in r2.message
    assert len(h.calls) == 6 - done                                                    # exactly what was left


def test_low_memory_stops_the_run(tmp_path):
    h = Harness(tmp_path)
    r = h.run(memory=lambda: 2.0, min_free_gb=5)
    assert h.calls == [] and "free memory" in r.message


def test_refuses_during_the_session_and_when_another_run_holds_the_lock(tmp_path):
    h = Harness(tmp_path)
    r = h.run(now=lambda: datetime(2026, 11, 18, 5, 0))                                # Wednesday 05:00 UTC
    assert r.code == 3 and "session" in r.message and h.calls == []
    assert h.run(now=lambda: datetime(2026, 11, 21, 5, 0)).code == 0                  # a Saturday is fine
    (h.root / "backfill").mkdir(parents=True, exist_ok=True)
    with open(h.root / "backfill" / "lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        r = h.run()
    assert r.code == 3 and "lock" in r.message


def test_the_store_must_be_outside_the_lake(tmp_path):
    h = Harness(tmp_path)
    with pytest.raises(SystemExit):
        h.run(root=h.lake / "inside")


def test_status_text_reports_progress_and_failures(tmp_path):
    h = Harness(tmp_path, fail=[("NIFTY", "2026-10")])
    h.run()
    t = bj.status_text(h.root, d0=date(2026, 9, 1), today=NOW.date())
    assert "NIFTY: IV gate passed" in t and "history  2/3 months" in t and "FAILED: 2026-10" in t and "next 2026-10" in t
    assert "minute" in t
    assert "nothing has run yet" in bj.status_text(tmp_path / "empty")


def test_command_line_plan_and_status(tmp_path, capsys):
    from signals.__main__ import main
    assert main(["backfill", "plan"]) == 0
    assert "book_pressure" in capsys.readouterr().out
    assert main(["backfill", "status", "--root", str(tmp_path)]) == 0
    assert "nothing has run yet" in capsys.readouterr().out


# -- beside the nightly (SCRUM-378) ------------------------------------------------------------------
class Nightly:
    """Holds the nightly's lock and lets go after `polls` sleeps."""

    def __init__(self, root, polls):
        root.mkdir(parents=True, exist_ok=True)
        self.fh, self.left, self.slept = open(root / "nightly.lock", "w"), polls, []
        fcntl.flock(self.fh, fcntl.LOCK_EX)

    def sleep(self, s):
        self.slept.append(s)
        self.left -= 1
        if self.left == 0:
            self.fh.close()


def test_waits_for_the_nightly_and_then_runs(tmp_path):
    h, said = Harness(tmp_path), []
    n = Nightly(h.root, polls=20)
    seen = []
    r = h.run(sleep=lambda s: (seen.append((len(h.calls), repair_waits(h.root))), n.sleep(s)), log=said.append, max_minutes=5)
    assert r.code == 0 and len(h.calls) > 0 and n.slept == [30.0] * 20
    assert set(seen) == {(0, True)}                                       # nothing ran before, and the repair would have waited behind it
    assert sum("nightly signals job is running" in x for x in said) == 1 and "waited 10 min" in said


def repair_waits(root):
    from signals.repair_job import backfill_running
    return backfill_running(root)


def test_gives_up_when_the_nightly_does_not_end_and_changes_nothing(tmp_path):
    h = Harness(tmp_path)
    n = Nightly(h.root, polls=10**6)
    r = h.run(sleep=n.sleep, wait_minutes=90)
    assert r.code == 3 and "still running after 90 minutes" in r.message and sum(n.slept) == 90 * 60
    assert not h.calls and not h.gates and not bj.state_path(h.root).exists() and not repair_waits(h.root)
    n.fh.close()
    assert h.run().code == 0                                              # the next run is free to go


def test_a_wait_that_ends_in_the_session_starts_nothing(tmp_path):
    h = Harness(tmp_path)
    n = Nightly(h.root, polls=1)
    times = iter([datetime(2026, 11, 18, 3, 30), datetime(2026, 11, 18, 3, 45)])
    r = h.run(sleep=n.sleep, now=lambda: next(times))
    assert r.code == 3 and "session started" in r.message and not h.calls and not repair_waits(h.root)


def test_no_wait_when_the_nightly_is_over(tmp_path):
    h, said = Harness(tmp_path), []
    r = h.run(sleep=lambda s: pytest.fail("slept"), log=said.append)
    assert r.code == 0 and not any("waiting" in x for x in said)


# -- SCRUM-255: the IV gate one session at a time, and the memory cap ---------------------------------------------------------------------
def test_low_memory_stops_before_the_gate_and_the_reason_is_in_status(tmp_path):
    h = Harness(tmp_path)
    r = h.run(memory=lambda: 2.0, min_free_gb=5)
    assert h.gates == [] and "before the IV gate" in r.message                     # 6 Dec 2026: the gate itself ran out of memory
    assert "last stop" in bj.status_text(h.root) and "free memory below 5 GB" in bj.status_text(h.root)
    h.run()                                                                         # a clean run clears the old reason
    assert "last stop" not in bj.status_text(h.root, d0=date(2026, 9, 1), today=NOW.date())


def test_the_watchdog_calls_its_breach_handler_above_the_cap():
    seen, used = [], [1.0]
    with bj.MemoryWatchdog(2.0, interval=0.01, rss=lambda: used[0], on_breach=seen.append):
        import time
        time.sleep(0.1)
        assert seen == []
        used[0] = 3.5
        for _ in range(100):
            if seen:
                break
            time.sleep(0.01)
    assert seen and "3.5 GB used, cap 2 GB" in seen[0]


def test_a_process_past_the_memory_cap_stops_itself_with_exit_code_4_and_records_why(tmp_path):
    """The real protection, in a real process: the default breach handler logs, writes last_stop.json and ends the process (code 4)
    while it is still allocating, instead of growing until the kernel kills it with nothing written."""
    import subprocess
    import sys
    code = ("import time, sys; from pathlib import Path; from signals import backfill_job as bj\n"
            f"root = Path({str(tmp_path)!r})\n"
            "base = bj.rss_gb()\n"
            "with bj.MemoryWatchdog(base + 0.15, root, log=lambda m: print(m, flush=True), interval=0.05):\n"
            "    blocks = []\n"
            "    for _ in range(40):\n"
            "        blocks.append(bytearray(25 * 1024 * 1024))\n"
            "        time.sleep(0.05)\n"
            "print('NOT STOPPED', flush=True)\n")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert p.returncode == bj.EXIT_MEMORY, (p.stdout, p.stderr)
    assert "memory cap reached" in p.stdout and "NOT STOPPED" not in p.stdout
    assert "memory cap reached" in bj.last_stop(tmp_path)["reason"] and "memory cap reached" in bj.status_text(tmp_path)


def test_the_iv_gate_loads_one_session_at_a_time_newest_first(tmp_path, monkeypatch):
    import pandas as pd
    import signals.__main__ as sm
    for d in ("2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09", "2026-10-30"):
        f = tmp_path / "lake" / "ticks" / "segment=fo" / f"date={d}" / "t.parquet"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"x")
    calls = []

    def rows_of_day(lake, u, day):                                # one session per call (its own test: per expiry, test_signals_runner)
        calls.append(day)
        return pd.DataFrame({"iv": [0.151] * 10, "iv_ours_on_ticks": 0.150, "iv_vendor": 0.150, "gap": 0.001, "gap_ticks": 0.0, "t": 0.01,
                             "cp": ["C", "P"] * 5})                 # the columns compare_chains returns

    monkeypatch.setattr(sm, "iv_rows_of_day", rows_of_day)
    monkeypatch.setattr(sm, "has_option_candles", lambda lake, u, day: True)     # candles on every tick day (SCRUM-258 has its own test)
    res = sm.validate_iv(tmp_path / "lake", tmp_path / "store", "NIFTY", date(2026, 11, 3), date(2026, 11, 8), max_days=3)
    assert calls == [date(2026, 11, 6), date(2026, 11, 5), date(2026, 11, 4)]                    # newest first, inside the range, 3 days
    assert res["n"] == 30 and res["pass"] and res["days"] == ["2026-11-06", "2026-11-05", "2026-11-04"]
    monkeypatch.setenv("JARVIS_IV_GATE_DAYS", "1")
    calls.clear()
    sm.validate_iv(tmp_path / "lake", tmp_path / "store", "NIFTY", date(2026, 11, 3), date(2026, 11, 9))
    assert calls == [date(2026, 11, 9)]


def test_the_iv_gate_compares_only_sessions_with_both_ticks_and_option_candles(tmp_path, monkeypatch):
    """SCRUM-258: on 6 Dec 2026 the 8 newest tick days had no option candles (those come from the expired-contract backfill only),
    so the gate compared nothing ("n": 0).  It now takes the newest sessions that have both."""
    import pandas as pd
    import signals.__main__ as sm
    lake = tmp_path / "lake"
    days = [date(2026, 11, d) for d in (3, 4, 5, 6, 9, 10, 11, 12, 13, 16)]
    for d in days:
        f = lake / "ticks" / "segment=fo" / f"date={d}" / "t.parquet"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"x")
        syms = ["NSE_INDEX:Nifty 50", "NIFTY_FUT_25_NOV_26"] + (["NIFTY_26000_CE_11_NOV_26"] if d <= date(2026, 11, 6) else [])
        if d == date(2026, 11, 16):
            syms.append("BANKNIFTY_52000_PE_25_NOV_26")                             # another underlying's option: not NIFTY's
        b = lake / "bars" / "interval=1m" / f"date={d}" / "bars.parquet"
        b.parent.mkdir(parents=True)
        pd.DataFrame({"ts": pd.Timestamp(d) + pd.Timedelta(hours=4), "symbol": syms, "close": 1.0}).to_parquet(b)
    seen = []
    monkeypatch.setattr(sm, "iv_rows_of_day", lambda lake, u, day: seen.append(day) or pd.DataFrame({"iv": [0.151] * 6, "iv_ours_on_ticks": 0.150,
                                                                                          "iv_vendor": 0.150, "gap": 0.001, "gap_ticks": 0.0,
                                                                                          "t": 0.01, "cp": ["C", "P"] * 3}))
    res = sm.validate_iv(lake, tmp_path / "store", "NIFTY", date(2026, 11, 3), date(2026, 11, 30))
    assert seen == [date(2026, 11, 6), date(2026, 11, 5), date(2026, 11, 4), date(2026, 11, 3)]          # newest first, candles only
    assert res["pass"] and res["days"] == ["2026-11-06", "2026-11-05", "2026-11-04", "2026-11-03"]
    assert sm.gate_days(lake, date(2026, 11, 3), date(2026, 11, 30), 2, "NIFTY") == [date(2026, 11, 6), date(2026, 11, 5)]
    assert sm.gate_days(lake, date(2026, 11, 3), date(2026, 11, 30), 3) == [date(2026, 11, 16), date(2026, 11, 13), date(2026, 11, 12)]
    seen.clear()
    res = sm.validate_iv(lake, tmp_path / "store", "NIFTY", date(2026, 11, 9), date(2026, 11, 30))     # ticks, but no NIFTY option candles
    assert not seen and not res["pass"] and res["n"] == 0
    assert "no session from 2026-11-09 to 2026-11-30 has both ticks and option candles of NIFTY" in res["reason"]


# -- redo (SCRUM-294): finished months computed before their inputs existed ------------------------
class IdsHarness(Harness):
    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **kw)
        self.ids = []

    def hist(self, lake, root, u, a, b, ids=None):
        self.ids.append(("history", f"{a:%Y-%m}", ids))
        out = super().hist(lake, root, u, a, b)
        return {k: v for k, v in out.items() if not ids or k in ids} if ids else {"vrp": 11, "pin": 7}

    def minute(self, lake, root, u, a, b, ids=None):
        self.ids.append(("minute", f"{a:%Y-%m}", ids))
        return super().minute(lake, root, u, a, b)


def test_redo_recomputes_finished_months_in_its_range_only(tmp_path):
    h = IdsHarness(tmp_path)
    h.run()
    h.calls.clear()
    assert h.run().chunks == 0 and h.calls == []                                     # without --redo nothing is redone
    r = h.run(redo=(date(2026, 9, 1), date(2026, 10, 31)), layers=("history",))
    assert [c[2] for c in h.calls] == ["2026-09", "2026-10"] and r.code == 0
    assert h.ranges[-1] == ("history", date(2026, 10, 1), date(2026, 10, 31))       # the whole month, from its first day
    m = bj.load_state(h.root)["NIFTY"]["history"]["2026-10"]
    assert m["ok"] and m["redone"] and "queued" not in m


def test_a_stopped_redo_resumes_on_a_plain_run_and_is_not_redone_again(tmp_path):
    h = IdsHarness(tmp_path, secs=60)
    h.run(max_minutes=999)
    h.calls.clear()
    h.t = 0.0
    r = h.run(redo=(date(2026, 9, 1), date(2026, 11, 30)), max_minutes=2)           # stops after the first month
    assert "time limit" in r.message and r.code == 0
    first = [c[2] for c in h.calls]
    st = bj.load_state(h.root)["NIFTY"]
    assert st["history"]["2026-11"].get("queued") == "redo"
    assert "redo" in bj.status_text(h.root, today=date(2026, 11, 18))
    h.calls.clear()
    h.t = 0.0
    r2 = h.run(max_minutes=999)                                                       # no --redo: the queued months still run
    assert r2.code == 0
    redone = first + [c[2] for c in h.calls if c[0] == "history"]
    assert sorted(set(redone)) == ["2026-09", "2026-10", "2026-11"]
    h.calls.clear()
    assert h.run(max_minutes=999).chunks == 0 and h.calls == []                      # and once done, never again


def test_redo_with_signal_ids_runs_only_those_and_keeps_the_other_counts(tmp_path):
    h = IdsHarness(tmp_path)
    h.run(layers=("history",))
    h.ids.clear()
    h.run(redo=(date(2026, 10, 1), date(2026, 10, 31)), layers=("history",), ids=("vrp",))
    assert h.ids == [("history", "2026-10", ("vrp",))]
    m = bj.load_state(h.root)["NIFTY"]["history"]["2026-10"]
    assert m["signals"] == {"vrp": 10, "pin": 7} and m["rows"] == 17                 # vrp recomputed, pin kept from the first run


def test_a_queued_redo_is_not_a_failure(tmp_path):
    h = IdsHarness(tmp_path)
    h.run()
    r = h.run(redo=(date(2026, 9, 1), date(2026, 9, 30)), max_minutes=0)            # queued, nothing run
    assert r.code == 0 and r.chunks == 0
    p = [x for x in bj.progress(h.root, date(2026, 9, 1), date(2026, 11, 18)) if x["underlying"] == "NIFTY"]
    assert all(x["failed"] == [] for x in p) and all(x["redo"] == ["2026-09"] for x in p)


def test_command_line_redo_needs_from_and_signals_need_redo(tmp_path, capsys):
    with pytest.raises(SystemExit):
        bj.main(["run", "--root", str(tmp_path / "s"), "--redo"])
    with pytest.raises(SystemExit):
        bj.main(["run", "--root", str(tmp_path / "s"), "--from", "2024-11-01", "--signals", "vrp"])
    with pytest.raises(SystemExit):
        bj.main(["run", "--root", str(tmp_path / "s"), "--from", "2024-11-01", "--redo", "--signals", "no_such_signal"])


def test_command_line_redo_passes_the_range_and_known_signal_ids(tmp_path, monkeypatch):
    seen = {}

    def fake(lake, root, us, d0, d1, layers, max_minutes, min_free_gb, log, redo, ids):
        seen.update(us=us, redo=redo, ids=ids, layers=layers)
        return bj.Result(0, "ok")
    monkeypatch.setattr(bj, "run_job", fake)
    code = bj.main(["run", "--lake", str(tmp_path / "lake"), "--root", str(tmp_path / "s"), "--underlying", "BANKNIFTY", "--layers", "history",
                    "--from", "2024-11-01", "--to", "2026-11-02", "--redo", "--signals", "term_slope,event_variance"])
    assert code == 0
    assert seen == {"us": ("BANKNIFTY",), "redo": (date(2024, 11, 1), date(2026, 11, 2)), "ids": ("term_slope", "event_variance"),
                    "layers": ("history",)}


# -- option prices that arrive after a contract's expiry -----------------------------------------
class LateHarness(IdsHarness):
    """The lake's option candles as {day: number of expiries}, changed between runs."""
    candles: dict = {}

    def run(self, **kw):
        have = dict(self.candles)
        kw.setdefault("options", lambda lake, u, a, b: {d: n for d, n in have.items() if a.isoformat() <= d <= b.isoformat()})
        return super().run(**kw)


def test_a_month_is_redone_when_its_option_prices_arrive_later_and_only_then(tmp_path):
    h = LateHarness(tmp_path)
    h.candles = {"2026-10-29": 1}
    h.run(layers=("history",))
    h.calls.clear()
    assert h.run(layers=("history",)).chunks == 0                                      # nothing new: nothing redone
    h.candles = {"2026-10-29": 1, "2026-11-04": 1}
    r = h.run(layers=("history",))
    assert [c[2] for c in h.calls] == ["2026-11"] and r.code == 0
    assert h.ranges[-1] == ("history", date(2026, 11, 1), YDAY)                        # the whole open month, not the new days only
    h.calls.clear()
    assert h.run(layers=("history",)).chunks == 0                                      # once


def test_one_more_expiry_on_an_old_day_redoes_its_month_and_the_later_ones(tmp_path):
    h = LateHarness(tmp_path)
    h.candles = {"2026-10-29": 1, "2026-11-04": 1}
    h.run(layers=("history",))
    h.calls.clear()
    h.candles = {"2026-10-29": 2, "2026-11-04": 1}
    h.run(layers=("history",))
    assert [c[2] for c in h.calls] == ["2026-10", "2026-11"]
    m = bj.load_state(h.root)["NIFTY"]["history"]
    assert m["2026-10"]["options"] == {"2026-10-29": 2} and m["2026-10"]["rows"] == 18   # rows counted once, not added to the old ones


def test_a_state_from_before_the_counts_is_brought_up_to_date_once(tmp_path):
    h = LateHarness(tmp_path)
    h.run(layers=("history",))
    st = bj.load_state(h.root)
    for v in st["NIFTY"]["history"].values():
        v.pop("options")
    bj.save_state(h.root, st)
    h.calls.clear()
    h.candles = {"2026-11-04": 1}
    h.run(layers=("history",))
    h.run(layers=("history",))
    assert [c[2] for c in h.calls] == ["2026-11"]


def test_the_open_month_grows_and_keeps_its_counts(tmp_path):
    h = LateHarness(tmp_path)
    h.candles = {"2026-11-04": 1}
    h.run(layers=("history",))
    h.calls.clear()
    h.ranges.clear()
    h.candles = {"2026-11-04": 1, "2026-11-18": 1}
    h.run(layers=("history",), now=lambda: datetime(2026, 11, 19, 12, 0))
    assert h.ranges == [("history", date(2026, 11, 18), date(2026, 11, 18))]           # a day with its prices in time is not a redo
    assert bj.load_state(h.root)["NIFTY"]["history"]["2026-11"]["options"] == {"2026-11-04": 1, "2026-11-18": 1}


def test_a_redo_of_some_signals_does_not_hide_late_prices_from_the_others(tmp_path):
    h = LateHarness(tmp_path)
    h.run(layers=("history",))
    h.candles = {"2026-11-04": 1}
    h.run(redo=(date(2026, 11, 1), date(2026, 11, 30)), layers=("history",), ids=("vrp",))
    h.ids.clear()
    h.run(layers=("history",))
    assert h.ids == [("history", "2026-11", None)]


def test_option_expiries_counts_each_underlyings_expiries_per_day(tmp_path):
    import pandas as pd
    def day(d, symbols):
        p = tmp_path / "bars" / "interval=1m" / f"date={d}"
        p.mkdir(parents=True)
        pd.DataFrame({"ts": pd.Timestamp(d), "symbol": symbols, "close": 1.0}).to_parquet(p / "bars.parquet")
    day("2026-12-02", ["NIFTY_24000_CE_08_DEC_26", "NIFTY_24000_PE_08_DEC_26", "NIFTY_24100_CE_15_DEC_26", "NIFTY_FUT_29_DEC_26", "NIFTY 50"])
    day("2026-12-03", ["BANKNIFTY_52000_PE_29_DEC_26"])
    day("2026-12-04", ["NIFTY 50"])
    span = (date(2026, 12, 1), date(2026, 12, 31))
    assert bj.option_expiries(tmp_path, "NIFTY", *span) == {"2026-12-02": 2}
    assert bj.option_expiries(tmp_path, "BANKNIFTY", *span) == {"2026-12-03": 1}


def test_status_says_how_far_option_prices_go(tmp_path):
    h = LateHarness(tmp_path)
    h.candles = {"2026-11-04": 1}
    h.run(layers=("history",))
    assert "option prices to 2026-11-04" in bj.status_text(h.root, today=date(2026, 11, 18))


def test_a_weekday_run_ends_before_the_evidence_job(tmp_path):
    """Whatever --max-minutes says: the evidence job at 21:20 UTC reads the history that this run writes."""
    h = Harness(tmp_path, secs=600)
    # Wednesday: 21 minutes left
    assert "21 minutes" in h.run(now=lambda: datetime(2026, 11, 18, 20, 39), max_minutes=360).message
    for at in (datetime(2026, 11, 18, 21, 30), datetime(2026, 11, 21, 20, 39)):                                      # started later, or a Saturday
        assert "21 minutes" not in Harness(tmp_path / f"{at:%d}", secs=600).run(now=lambda: at, max_minutes=360).message
