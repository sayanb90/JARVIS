"""python -m ops doctor (SCRUM-264): each check on a fake prod tree, a fake /proc and a stubbed vision-priv.  Hermetic."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import doctor
from ops import __main__ as ops_main

SESSION = datetime(2026, 11, 16, 6, 0, tzinfo=timezone.utc)       # a Monday, in the session
EVENING = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
SATURDAY = datetime(2026, 11, 21, 6, 0, tzinfo=timezone.utc)

CRONTAB = """JARVIS=/x
0 1 * * 1-5 cd $JARVIS && python -m data_layer.jobrun run fx --shell 'x' >> logs/fx.log 2>&1
44 3 * * 1-5 cd $JARVIS && python -m data_layer.jobrun run eng --shell 'y' >> logs/eng.log 2>&1
"""
JOBS_TOML = """[defaults]
written = 'done'
[fx]
[eng]
beat = { heartbeat = "live/engine-NIFTY.heartbeat.json", every_s = 0.25 }
"""


def ok_run(args, **kw):
    return SimpleNamespace(returncode=0, stdout="ok: all good\n", stderr="")


GB = 1024 ** 3


@pytest.fixture()
def box(tmp_path, monkeypatch):
    # The disk check would otherwise read the real free space of whatever machine runs the tests (SCRUM-283).
    monkeypatch.setattr(doctor.shutil, "disk_usage", lambda p: SimpleNamespace(total=500 * GB, free=200 * GB))
    root = tmp_path / "prod"
    (root / "deploy").mkdir(parents=True)
    (root / "deploy/crontab").write_text(CRONTAB)
    (root / "deploy/jobs.toml").write_text(JOBS_TOML)
    (root / "logs/jobs").mkdir(parents=True)
    lake, store, proc = tmp_path / "lake", tmp_path / "store", tmp_path / "proc"
    (lake / "reference").mkdir(parents=True)
    (lake / "reference/market_calendar.json").write_text(json.dumps({"fetched_at": "2026-11-10T00:00:00", "holidays": [
        {"date": "2026-11-17", "holiday_type": "TRADING_HOLIDAY", "closed_exchanges": ["NSE", "NFO"], "description": "Test Day"},
        {"date": "2026-12-25", "holiday_type": "TRADING_HOLIDAY", "closed_exchanges": ["NSE"], "description": "Christmas"}]}))
    (store / "live").mkdir(parents=True)
    proc.mkdir()
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 16000000 kB\nMemAvailable: 10485760 kB\n")
    b = SimpleNamespace(root=root, lake=lake, store=store, proc=proc, meminfo=meminfo, tmp=tmp_path)
    for now in (SESSION, EVENING, SATURDAY):
        samples(b, now, [0.4] * 3)
    return b


def samples(box, end, used, step_min=1, name="resources-eq-20261101.jsonl"):
    """The equity feed's resource log: one sample every step_min minutes, the last one at `end`."""
    with (box.root / "logs" / name).open("a") as f:
        for i, u in enumerate(used):
            at = end - timedelta(minutes=step_min * (len(used) - 1 - i))
            f.write(json.dumps({"ts": f"{at:%Y-%m-%dT%H:%M:%SZ}", "mem_used_gb": 16 * u, "mem_total_gb": 16.0}) + "\n")


def ctx(box, now=EVENING, run=ok_run) -> doctor.Ctx:
    return doctor.Ctx(root=box.root, lake=box.lake, store=box.store, now=now, proc=box.proc, meminfo=box.meminfo,
                      guard_log=box.tmp / "guard.log", tmp=box.tmp, run=run)


def runs(box, *recs):
    with (box.root / "logs/jobs/runs.jsonl").open("a") as f:
        for r in recs:
            f.write(json.dumps(r) + "\n")


def proc_pid(box, pid: int, state="S", rss_kb=1000, cmd=b"python\0-m\0signals\0live"):
    p = box.proc / str(pid)
    p.mkdir()
    (p / "stat").write_text(f"{pid} (python) {state} 1 1")
    (p / "status").write_text(f"Name: python\nVmRSS:\t{rss_kb} kB\n")
    (p / "cmdline").write_bytes(cmd)


def live_session(box, beat_age_s=0.1):
    runs(box, {"ev": "start", "job": "fx", "id": "1", "at": "2026-11-16T01:00:00", "pid": 10},
         {"ev": "end", "job": "fx", "id": "1", "at": "2026-11-16T01:01:00", "code": 0},
         {"ev": "start", "job": "eng", "id": "2", "at": "2026-11-16T03:44:00", "pid": 4242})
    proc_pid(box, 4242)
    at = SESSION.replace(tzinfo=None).timestamp() - beat_age_s
    (box.store / "live/engine-NIFTY.heartbeat.json").write_text(json.dumps(
        {"at": datetime.fromtimestamp(at, timezone.utc).replace(tzinfo=None).isoformat(),
         "engines": {"NIFTY": {"lag_s": 0.2, "ticks": 1000, "errors": 0}}}))
    ticks = box.lake / "ticks/segment=fo/date=2026-11-16/hour=05"
    ticks.mkdir(parents=True)
    t = ticks / "part-0.parquet"
    t.write_text("x")
    os.utime(t, (SESSION.timestamp() - 30, SESSION.timestamp() - 30))
    live = box.store / "live/date=2026-11-16"
    live.mkdir(parents=True)
    (live / "part-0.parquet").write_text("x")


def by_name(checks):
    return {c.name: c for c in checks}


# --- the whole run ------------------------------------------------------------------------------------------------------------------

def test_healthy_session_passes(box):
    live_session(box)
    checks = doctor.run_checks(ctx(box, SESSION), "in-session")
    assert [c.name for c in checks] == list(doctor.MODES["in-session"])
    assert {c.name: c.status for c in checks} == {n: "PASS" for n in doctor.MODES["in-session"]}, doctor.render(checks, ctx(box), "x")
    assert doctor.exit_code(checks) == 0


def test_exit_codes():
    P, W, F = (doctor.Check("x", s, "") for s in ("PASS", "WARN", "FAIL"))
    assert doctor.exit_code([P]) == 0 and doctor.exit_code([P, W]) == 2 and doctor.exit_code([W, F]) == 1


def test_a_check_that_raises_is_a_warn(box, monkeypatch):
    monkeypatch.setitem(doctor.CHECKS, "disk", lambda c: 1 / 0)
    c = by_name(doctor.run_checks(ctx(box), "all"))["disk"]
    assert c.status == "WARN" and "could not run: ZeroDivisionError" in c.detail


# --- session ------------------------------------------------------------------------------------------------------------------------

def test_session_day(box):
    assert "open" in doctor.check_session(ctx(box, EVENING)).detail
    assert "Test Day" in doctor.check_session(ctx(box, datetime(2026, 11, 17, 12, tzinfo=timezone.utc))).detail
    (box.lake / "reference/market_calendar.json").unlink()
    assert doctor.check_session(ctx(box, EVENING)).status == "WARN"


# --- services and cron, through vision-priv ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("code, status", [(0, "PASS"), (1, "FAIL"), (3, "WARN")])
def test_priv_checks(box, code, status):
    seen = []

    def run(args, **kw):
        seen.append(args)
        return SimpleNamespace(returncode=code, stdout="jarvis-feed: inactive\n", stderr="")
    assert doctor.check_services(ctx(box, run=run)).status == status
    assert doctor.check_cron(ctx(box, run=run)).status == status
    assert seen == [["sudo", "-n", "-u", "tradestone", doctor.PRIV, "services"], ["sudo", "-n", "-u", "tradestone", doctor.PRIV, "cron-check"]]


def test_priv_not_callable_is_a_warn(box):
    def run(args, **kw):
        raise FileNotFoundError("sudo")
    c = doctor.check_services(ctx(box, run=run))
    assert c.status == "WARN" and "not checked" in c.detail


# --- jobs and live ------------------------------------------------------------------------------------------------------------------

def test_jobs_with_no_runs_is_a_warn(box):
    assert doctor.check_jobs(ctx(box)).status == "WARN"


def test_failed_job_is_listed(box):
    runs(box, {"ev": "start", "job": "fx", "id": "1", "at": "2026-11-16T01:00:00", "pid": 10},
         {"ev": "end", "job": "fx", "id": "1", "at": "2026-11-16T01:01:00", "code": 3})
    c = doctor.check_jobs(ctx(box))
    assert c.status == "WARN" and any(x.startswith("fx: failed") and "exit 3" in x for x in c.items)


def test_running_job_of_another_user_is_seen_through_proc(box):
    """os.kill(pid, 0) fails with EPERM for another user's process: doctor must not call that job lost."""
    live_session(box)
    rows = {r["name"]: r for r in doctor._job_rows(ctx(box, SESSION))}
    assert rows["eng"]["state"] == "running"
    alive = doctor.pid_alive(box.proc)
    proc_pid(box, 77, state="Z")
    assert alive(4242) and not alive(77) and not alive(5) and not alive("x")
    (box.proc / "88").mkdir()
    (box.proc / "88/stat").write_text("garbage")
    assert alive(88)


def test_live_engine_not_running_fails_in_session(box):
    live_session(box)
    (box.proc / "4242/stat").unlink()
    c = doctor.check_live(ctx(box, SESSION))
    assert c.status == "FAIL" and c.items[0].startswith("eng: lost")


def test_stale_heartbeat_fails_in_session(box):
    live_session(box, beat_age_s=60)
    c = doctor.check_live(ctx(box, SESSION))
    assert c.status == "FAIL" and "no beat for" in c.items[0]


def test_live_outside_session_and_on_holidays(box):
    assert doctor.check_live(ctx(box, EVENING)).detail.startswith("not in the session")
    assert doctor.check_live(ctx(box, datetime(2026, 11, 17, 6, tzinfo=timezone.utc))).detail == "not a trading day"
    (box.root / "deploy/jobs.toml").write_text("[fx]\n[eng]\n")
    assert doctor.check_live(ctx(box, SESSION)).status == "WARN"


# --- data ---------------------------------------------------------------------------------------------------------------------------

def test_data(box):
    assert doctor.check_data(ctx(box, SATURDAY)).detail.endswith("no data expected today")
    assert "before 03:50" in doctor.check_data(ctx(box, datetime(2026, 11, 16, 3, 30, tzinfo=timezone.utc))).detail
    c = doctor.check_data(ctx(box, SESSION))
    assert c.status == "FAIL" and "no tick files" in c.detail
    live_session(box)
    assert doctor.check_data(ctx(box, SESSION)).status == "PASS"
    late = datetime(2026, 11, 16, 6, 30, tzinfo=timezone.utc)
    assert "min old" in doctor.check_data(ctx(box, late)).detail
    assert doctor.check_data(ctx(box, EVENING)).status == "PASS"                     # after the close an old tick file is fine
    for f in (box.store / "live/date=2026-11-16").iterdir():
        f.unlink()
    assert doctor.check_data(ctx(box, EVENING)).status == "WARN"


# --- disk and memory ----------------------------------------------------------------------------------------------------------------

def test_disk(box, monkeypatch):
    usage = {"free": 101 * GB}
    monkeypatch.setattr(doctor.shutil, "disk_usage", lambda p: SimpleNamespace(total=500 * GB, free=usage["free"]))
    assert doctor.check_disk(ctx(box)).status == "PASS"
    usage["free"] = 99 * GB                                          # above 80% used: the owner's line
    c = doctor.check_disk(ctx(box))
    assert c.status == "WARN" and c.detail == "disk getting full (80% used)" and "99.0 GB free" in c.items[0]
    usage["free"] = 2 * GB
    c = doctor.check_disk(ctx(box))
    assert c.status == "FAIL" and len(c.items) == 3
    c = doctor.check_disk(doctor.Ctx(root=box.root, lake=box.tmp / "nope", store=box.store, now=EVENING, tmp=box.tmp))
    assert c.status == "FAIL" and "unreadable" in c.items[0]


@pytest.mark.parametrize("kb, status", [(10485760, "PASS"), (3 * 1048576, "WARN"), (1048576, "FAIL")])
def test_memory(box, kb, status):
    box.meminfo.write_text(f"MemAvailable: {kb} kB\n")
    proc_pid(box, 11, rss_kb=2 * 1048576, cmd=b"python\0-m\0signals\0live")
    proc_pid(box, 12, rss_kb=1024)
    (box.proc / "13").mkdir()                                       # a process that ended while being read
    c = doctor.check_memory(ctx(box))
    assert c.status == status
    assert c.items[0].startswith("2.00 GB  pid 11  python -m signals live")


def test_disk_says_when_it_fills_up(box):
    log = box.root / "logs/storage.jsonl"
    log.write_text(json.dumps({"at": "2026-11-13T13:20:00+00:00", "growth_mb_per_session": 2859.0, "runway_sessions": 30.0}) + "\n")
    assert doctor.check_disk(ctx(box)).items[1:] == []              # a report from before the 80% line: nothing to say
    with log.open("a") as f:
        f.write(json.dumps({"at": "2026-11-16T13:20:00+00:00", "growth_mb_per_session": 1750.0, "runway_sessions": 52.4,
                            "sessions_to_80pct": 29.1}) + "\n")
    c = doctor.check_disk(ctx(box))
    assert c.status == "PASS"
    assert c.items[-1] == "grows 1.8 GB a trading day: 80% used in about 29 trading days, full in about 52 (report of 2026-11-16)"


def test_memory_above_80_percent_for_long_is_a_warning(box):
    samples(box, EVENING - timedelta(hours=4), [0.5] + [0.85] * 20 + [0.93] * 15 + [0.5])
    c = doctor.check_memory(ctx(box))
    assert c.status == "WARN" and c.detail == "10.0 GB available; above 80% used for 34 min from Mon 07:25 UTC (peak 93%)"


@pytest.mark.parametrize("used, step", [
    ([0.95] * 30, 1),                                               # 29 minutes
    ([0.95] * 20 + [0.7] + [0.95] * 20, 1),                         # it came down in between
    ([0.95] * 10, 6),                                               # samples too far apart to be one stretch
])
def test_memory_above_80_percent_for_a_short_time_is_fine(box, used, step):
    samples(box, EVENING - timedelta(hours=3), used, step)
    assert doctor.check_memory(ctx(box)).status == "PASS"


def test_memory_looks_back_a_day_and_on_monday_over_the_weekend(box):
    samples(box, SATURDAY - timedelta(hours=30), [0.9] * 60)
    assert doctor.check_memory(ctx(box, now=SATURDAY)).status == "PASS"
    monday = SATURDAY + timedelta(days=2)
    samples(box, monday, [0.4])
    samples(box, monday - timedelta(hours=40), [0.9] * 60, name="resources-eq-20261121.jsonl")        # the feed restarted: a second file
    c = doctor.check_memory(ctx(box, now=monday))
    assert c.status == "WARN" and "for 59 min from Sat" in c.detail


def test_memory_history_that_stopped_is_not_a_pass(box):
    with (box.root / "logs/resources-eq-20261101.jsonl").open("a") as f:
        f.write('{"ts": "2026-11-16T11:5')                         # a torn last line is skipped
    assert doctor.check_memory(ctx(box)).status == "PASS"
    c = doctor.check_memory(ctx(box, now=EVENING + timedelta(hours=3)))
    assert c.status == "WARN" and "not checked" in c.detail
    (box.root / "logs/resources-eq-20261101.jsonl").unlink()
    assert "not checked" in doctor.check_memory(ctx(box)).detail


def test_memory_unreadable(box):
    box.meminfo.unlink()
    assert doctor.check_memory(ctx(box)).status == "WARN"


# --- readable -----------------------------------------------------------------------------------------------------------------------

@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_unreadable_recent_file_is_reported(box):
    d = box.lake / "ticks/segment=fo/date=2026-11-16"
    d.mkdir(parents=True)
    f = d / "hidden.parquet"
    f.write_text("x")
    f.chmod(0o000)
    c = doctor.check_readable(ctx(box, datetime.now(timezone.utc).replace(year=2026, month=11, day=16)))
    assert c.status == "WARN" and str(f) in c.items


def test_readable_scans_recent_partitions_only(box, monkeypatch):
    now = datetime.now(timezone.utc)
    old = box.lake / "ticks/segment=fo/date=2020-01-01"
    old.mkdir(parents=True)
    (old / "a.parquet").write_text("x")
    new = box.lake / f"ticks/segment=fo/date={now.date().isoformat()}"
    new.mkdir(parents=True)
    (new / "b.parquet").write_text("x")
    (box.root / ".env").write_text("secret")
    looked = []
    monkeypatch.setattr(doctor.os, "access", lambda p, m: looked.append(str(p)) or False)
    c = doctor.check_readable(ctx(box, now))
    assert c.status == "WARN" and any(x.endswith("b.parquet") for x in c.items)
    assert not any("2020-01-01" in x for x in looked)
    monkeypatch.setattr(doctor, "READABLE_SCAN_MAX", 1)
    monkeypatch.setattr(doctor.os, "access", lambda p, m: True)
    assert "scan capped" in doctor.check_readable(ctx(box, now)).detail


# --- audit --------------------------------------------------------------------------------------------------------------------------

def test_audit(box):
    (box.root / "logs/vision").mkdir()
    (box.root / "logs/vision/actions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
        {"at": "2026-11-14T10:00:00", "verb": "status", "job": "", "approved": "no", "code": 0},          # older than 24 h
        {"at": "2026-11-16T10:00:00", "verb": "start", "job": "fx", "approved": "no", "code": 0},
        {"at": "2026-11-16T11:00:00", "verb": "start", "job": "signals-live-nifty", "approved": "no", "code": 3})) + "torn{\n")
    (box.tmp / "guard.log").write_text(json.dumps({"at": "2026-11-16T11:30:00+00:00", "command": "crontab -l", "decision": "deny",
                                                   "reason": "r"}) + "\n")
    c = doctor.check_audit(ctx(box))
    assert c.status == "PASS" and c.detail == "last 24 h: 2 vision-priv call(s) (1 non-zero), 1 guard refusal(s)"
    assert any("guard refused: crontab -l" in x for x in c.items)


# --- command line -------------------------------------------------------------------------------------------------------------------

def test_main_text_and_json(box, capsys):
    live_session(box)
    assert doctor.main(["--in-session"], ctx=ctx(box, SESSION)) == 0
    out = capsys.readouterr().out
    assert out.startswith("ops doctor (in-session)") and out.rstrip().endswith("7 pass, 0 warn, 0 fail")
    assert doctor.main(["--json", "--after-close"], ctx=ctx(box, EVENING)) in (0, 2)
    doc = json.loads(capsys.readouterr().out)
    assert doc["mode"] == "after-close" and [c["name"] for c in doc["checks"]] == list(doctor.MODES["after-close"])


def test_default_ctx(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_PROD_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_SIGNAL_STORE", str(tmp_path / "store"))
    c = doctor.default_ctx()
    assert c.root == tmp_path and c.store == tmp_path / "store"
    monkeypatch.setenv("JARVIS_PROD_ROOT", str(tmp_path / "absent"))
    from data_layer import lake as lake_mod
    assert doctor.default_ctx().root == lake_mod.ROOT


def test_refuses_to_run_from_a_clone_without_the_path_variables(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("JARVIS_PROD_ROOT", str(tmp_path))            # a prod checkout that is not this code's own root
    monkeypatch.delenv("JARVIS_LAKE", raising=False)
    monkeypatch.setenv("JARVIS_SIGNAL_STORE", str(tmp_path / "store"))
    assert doctor.unset_paths() == ["JARVIS_LAKE"]
    assert doctor.main(["--after-close"]) == 2
    assert "JARVIS_LAKE not set" in capsys.readouterr().err
    monkeypatch.setenv("JARVIS_LAKE", str(tmp_path / "lake"))
    assert doctor.unset_paths() == []
    from data_layer import lake as lake_mod
    monkeypatch.delenv("JARVIS_LAKE")
    monkeypatch.setenv("JARVIS_PROD_ROOT", str(lake_mod.ROOT))       # run in the prod checkout itself: its own lake is prod's
    assert doctor.unset_paths() == []
    monkeypatch.setenv("JARVIS_PROD_ROOT", str(tmp_path / "absent"))  # not on the box (CI, a laptop)
    assert doctor.unset_paths() == []


def test_ops_entry_point(capsys, monkeypatch):
    assert ops_main.main([]) == 2
    assert ops_main.main(["--help"]) == 0 and "doctor" in capsys.readouterr().out
    assert ops_main.main(["nope"]) == 2
    monkeypatch.setattr(doctor, "main", lambda argv: 7)
    assert ops_main.main(["doctor", "--json"]) == 7


def test_module_runs(tmp_path):
    r = subprocess.run(["python3", "-m", "ops", "--help"], capture_output=True, text=True, cwd=Path(__file__).resolve().parents[2])
    assert r.returncode == 0 and "doctor" in r.stdout
