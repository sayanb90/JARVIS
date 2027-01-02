"""ops notify and ops routine: alerts, dead-man pings, scheduled doctor runs and the triage budget (SCRUM-268)."""
from __future__ import annotations

import io
import json
import subprocess
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import doctor, notify, routine

REPO = Path(__file__).resolve().parents[2]
TOKEN = "eyJ" + "a1B2c3D4e5F6g7H8i9J0" * 4
CFG = {"ntfy": "https://ntfy.example/topic-secret-123", "healthchecks": "https://hc.example/ping/uuid-secret"}
NOW = datetime(2026, 12, 7, 10, 35, tzinfo=timezone.utc)


class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Opener:
    """Stands in for urllib's urlopen: records every request; answers with `status`, or raises `exc`."""

    def __init__(self, status=200, exc=None):
        self.calls, self.status, self.exc = [], status, exc

    def __call__(self, req, timeout=None):
        self.calls.append(SimpleNamespace(url=req.full_url, data=(req.data or b"").decode(), headers=dict(req.header_items())))
        if self.exc:
            raise self.exc
        return _Resp(self.status)


@pytest.fixture()
def opener():
    o = Opener()
    return o


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VISION_HOME", str(tmp_path / "v"))
    return tmp_path / "v"


# --------------------------------------------------------------------------------------------------------------- notify
def test_send_posts_redacted_alert(opener):
    assert notify.send(f"job x failed token={TOKEN}", "Vision: x", "high", ("warning", ""), CFG, opener)
    (c,) = opener.calls
    assert c.url == CFG["ntfy"] and TOKEN not in c.data and "[hidden]" in c.data
    assert c.headers["Priority"] == "high" and c.headers["Tags"] == "warning" and c.headers["Title"] == "Vision: x"
    assert "Authorization" not in c.headers


def test_send_cuts_long_text_and_uses_token(opener):
    assert notify.send("x" * 10 + " word" * 2000, "t", "bogus", (), {**CFG, "ntfy_token": "tk_1"}, opener)
    c = opener.calls[0]
    assert len(c.data) <= notify.MAX_BODY and c.data.endswith("[... cut]")
    assert c.headers["Priority"] == "default" and c.headers["Authorization"] == "Bearer tk_1"


def test_send_without_config_or_on_error_returns_false(opener, capsys):
    assert not notify.send("m", cfg={}, opener=opener) and not opener.calls
    opener.exc = urllib.error.URLError("down")
    assert not notify.send("m", cfg=CFG, opener=opener)
    err = capsys.readouterr().err
    assert "ntfy.example" in err and "topic-secret" not in err
    opener.exc, opener.status = None, 500
    assert not notify.send("m", cfg=CFG, opener=opener)
    assert "answered 500" in capsys.readouterr().err


@pytest.mark.parametrize("kind, suffix", [("", ""), ("start", "/start"), ("fail", "/fail"), ("3", "/3")])
def test_ping_urls(opener, kind, suffix):
    assert notify.ping(kind, f"report {TOKEN}", CFG, opener)
    c = opener.calls[0]
    assert c.url == CFG["healthchecks"] + suffix and TOKEN not in c.data


def test_ping_refuses_bad_kind_and_missing_config(opener):
    with pytest.raises(ValueError):
        notify.ping("rm", "", CFG, opener)
    assert notify.ping("", "", {}, opener) is False and not opener.calls


def test_load_config(home):
    assert notify.load_config() == {}
    home.mkdir()
    (home / "notify.json").write_text("[1]")
    assert notify.load_config() == {}
    (home / "notify.json").write_text(json.dumps(CFG))
    assert notify.load_config() == CFG


def test_vision_home_default(monkeypatch, tmp_path):
    monkeypatch.delenv("VISION_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert notify.vision_home() == tmp_path / ".vision"


@pytest.mark.parametrize("payload, title, prio", [
    ({"notification_type": "permission_prompt", "message": "Claude needs your permission to use Bash"}, "Vision: your go is needed", "high"),
    ({"notification_type": "idle_prompt"}, "Vision is waiting", "default"),
    ({"title": "T", "message": "m"}, "T", "default"),
])
def test_from_hook(payload, title, prio):
    t, m, p = notify.from_hook(payload)
    assert (t, p) == (title, prio) and m


def _write_cfg(home, cfg=CFG):
    home.mkdir(parents=True, exist_ok=True)
    (home / "notify.json").write_text(json.dumps(cfg))


def test_cli(home, opener, capsys):
    _write_cfg(home)
    assert notify.main(["send", "hello", "--tags", "a, b"], opener=opener) == 0
    assert opener.calls[-1].headers["Tags"] == "a,b"
    assert notify.main(["ping", "start"], opener=opener) == 0 and opener.calls[-1].url.endswith("/start")
    assert notify.main(["ping", "oops"], opener=opener) == 2
    assert notify.main(["hook"], stdin=io.StringIO('{"notification_type": "permission_prompt", "message": "go?"}'), opener=opener) == 0
    assert opener.calls[-1].headers["Priority"] == "high"
    assert notify.main(["hook"], stdin=io.StringIO("not json"), opener=opener) == 0
    capsys.readouterr()
    assert notify.main(["test"], opener=opener) == 0
    out = capsys.readouterr().out
    assert "alert: sent to ntfy.example" in out and "ping: sent to hc.example" in out and "secret" not in out
    opener.status = 500
    assert notify.main(["test"], opener=opener) == 1 and "FAILED" in capsys.readouterr().out
    opener.status = 200
    assert notify.main(["send", "x"], opener=Opener(exc=OSError("no route"))) == 1
    _write_cfg(home, {"ntfy": CFG["ntfy"]})
    assert notify.main(["test"], opener=opener) == 1 and "ping: not configured" in capsys.readouterr().out
    assert notify.main(["ping"], opener=opener) == 1


def test_hook_never_fails_without_config(home):
    assert notify.main(["hook"], stdin=io.StringIO("{}")) == 0


# --------------------------------------------------------------------------------------------------------------- routine
def _check(name, status, detail="d", items=()):
    return doctor.Check(name, status, detail, list(items))


@pytest.fixture()
def box(monkeypatch, tmp_path):
    """A routine with the doctor stubbed: set box.checks and box.state."""
    b = SimpleNamespace(checks=[_check("session", "PASS")], state="open", ran=[])
    ctx = doctor.Ctx(root=tmp_path, lake=tmp_path, store=tmp_path, now=NOW)
    monkeypatch.setattr(doctor, "_session_day", lambda c: _Day(b.state))
    monkeypatch.setattr(doctor, "run_checks", lambda c, mode: b.ran.append(mode) or b.checks)
    b.ctx = ctx
    return b


class _Day:
    def __init__(self, state):
        self.state = state

    def __str__(self):
        return f"2026-12-07 {self.state}"


def _runner(outcome="ok", text="engine x is stale: restart needs the go", minutes=2.5, turns=7):
    calls = []

    def run(prompt, max_turns, max_minutes):
        calls.append((prompt, max_turns, max_minutes))
        return routine.Triage(outcome, text, minutes, turns)
    run.calls = calls
    return run


def test_routine_clean_run_pings_only(box, home, opener, capsys):
    rc = routine.routine("after-close", True, box.ctx, CFG, opener, _runner(), home)
    assert rc == 0 and box.ran == ["after-close"]
    assert [c.url for c in opener.calls] == [CFG["healthchecks"] + "/start", CFG["healthchecks"]]
    rec = json.loads((home / "routine.jsonl").read_text())
    assert rec["exit"] == 0 and rec["fail"] == [] and "triage" not in rec
    assert "ops doctor (after-close)" in capsys.readouterr().out


def test_routine_fail_alerts_and_triages(box, home, opener):
    box.checks = [_check("session", "PASS"), _check("live", "FAIL", "engine nifty stale", ["a", "b"]), _check("disk", "WARN", "18 GB")]
    run = _runner()
    assert routine.routine("pre-market", True, box.ctx, CFG, opener, run, home) == 1
    urls = [c.url for c in opener.calls]
    assert urls == [CFG["healthchecks"] + "/start", CFG["ntfy"], CFG["ntfy"], CFG["healthchecks"]]
    alert, tri = opener.calls[1], opener.calls[2]
    assert alert.headers["Priority"] == "high" and "1 FAIL, 1 WARN" in alert.headers["Title"]
    assert "FAIL live: engine nifty stale" in alert.data and "WARN disk" in alert.data and "session" not in alert.data
    assert "triage (ok)" in tri.headers["Title"] and "restart needs the go" in tri.data
    (prompt, turns, minutes), = run.calls
    assert "--pre-market" in prompt and "FAIL  live" in prompt and "nobody is watching" in prompt
    assert turns == routine.BUDGET["max_turns"] and minutes == routine.BUDGET["max_minutes"]
    use = json.loads((home / "usage.jsonl").read_text())
    assert use["day"] == "2026-12-07" and use["minutes"] == 2.5 and use["turns"] == 7
    assert json.loads((home / "routine.jsonl").read_text())["triage"] == "ok"


def test_routine_warn_without_triage(box, home, opener):
    box.checks = [_check("disk", "WARN")]
    run = _runner()
    assert routine.routine("after-close", False, box.ctx, CFG, opener, run, home) == 2
    assert not run.calls and opener.calls[1].headers["Priority"] == "default"


def test_a_disk_that_fills_up_alerts_but_starts_no_triage(box, home, opener):
    box.checks = [_check("session", "PASS"), _check("disk", "WARN", "disk getting full (81% used)")]
    run = _runner()
    assert routine.routine("after-close", True, box.ctx, CFG, opener, run, home) == 2
    assert not run.calls and "81% used" in opener.calls[1].data
    for checks in ([_check("disk", "WARN"), _check("jobs", "WARN")], [_check("disk", "FAIL")]):
        box.checks = checks
        routine.routine("after-close", True, box.ctx, CFG, opener, run, home)
    assert len(run.calls) == 2


def test_after_the_close_the_old_test_folders_go_first(box, home, opener, monkeypatch, tmp_path, capsys):
    got = []
    res = {"folders": 2, "gb": 1.5, "errors": []}
    monkeypatch.setattr(routine.scratch, "clean", lambda root, apply: got.append((root, apply, list(box.ran))) or res)
    assert routine.routine("pre-market", False, box.ctx, CFG, opener, _runner(), home, tmp_path) == 0 and got == []
    box.ran.clear()
    assert routine.routine("after-close", False, box.ctx, CFG, opener, _runner(), home, tmp_path) == 0
    assert got == [(tmp_path, True, [])] and "test folders: 2 removed (1.5 GB)" in capsys.readouterr().out


def test_routine_pre_market_skips_closed_day(box, home, opener):
    box.state = "closed"
    assert routine.routine("pre-market", True, box.ctx, CFG, opener, _runner(), home) == 0
    assert box.ran == [] and json.loads((home / "routine.jsonl").read_text())["skipped"] == "market closed"
    assert "nothing to check" in opener.calls[-1].data
    box.state = "closed"
    assert routine.routine("after-close", False, box.ctx, CFG, opener, _runner(), home) == 0 and box.ran == ["after-close"]


def test_routine_broken_pings_fail(box, home, opener, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "run_checks", lambda c, m: 1 / 0)
    assert routine.routine("after-close", False, box.ctx, CFG, opener, _runner(), home) == 3
    assert [c.url for c in opener.calls][-2:] == [CFG["healthchecks"] + "/fail", CFG["ntfy"]]
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_budget(home):
    usage = home / "usage.jsonl"
    b = routine.budget({"budget": {"runs_per_day": 2, "minutes_per_day": 10, "bogus": 1, "max_turns": -1}})
    assert b["runs_per_day"] == 2 and b["max_turns"] == routine.BUDGET["max_turns"] and "bogus" not in b
    assert routine.budget_left(usage, "2026-12-07", b) == (2, 10.0)
    usage.parent.mkdir(parents=True)
    usage.write_text('{"day": "2026-12-07", "minutes": 4}\n{"day": "2026-12-06", "minutes": 9}\ntorn{\n[2]\n')
    assert routine.budget_left(usage, "2026-12-07", b) == (1, 6.0)


def test_triage_caps_minutes_and_stops_when_spent(home):
    usage = home / "usage.jsonl"
    cfg = {"budget": {"runs_per_day": 2, "minutes_per_day": 12}}
    run = _runner(minutes=9)
    assert routine.triage("after-close", "r", NOW, cfg, usage, run).outcome == "ok"
    assert run.calls[0][2] == 12.0
    t = routine.triage("after-close", "r", NOW, cfg, usage, run)
    assert run.calls[1][2] == 3.0 and t.outcome == "ok"
    t = routine.triage("after-close", "r", NOW, cfg, usage, run)
    assert t.outcome == "budget" and len(run.calls) == 2


class FakePopen:
    def __init__(self, out="", err="", rc=0, hang=False):
        self.out, self.err, self.rc, self.hang, self.argv, self.kw = out, err, rc, hang, None, None
        self.pid = 4242

    def __call__(self, argv, **kw):
        self.argv, self.kw = argv, kw
        return self

    def communicate(self, timeout=None):
        if self.hang and timeout is not None:
            raise subprocess.TimeoutExpired(self.argv, timeout)
        self.returncode = self.rc
        return self.out, self.err


def test_run_claude_ok():
    p = FakePopen(out=json.dumps({"result": "all fine", "num_turns": 4, "is_error": False}))
    t = routine.run_claude("prompt", 30, 20, popen=p, claude="/x/claude")
    assert t.outcome == "ok" and t.text == "all fine" and t.turns == 4
    assert p.argv[:3] == ["/x/claude", "-p", "prompt"] and "dontAsk" in p.argv and p.argv[p.argv.index("--max-turns") + 1] == "30"
    assert p.kw["start_new_session"] and p.kw["cwd"] == str(routine.REPO)


@pytest.mark.parametrize("p, outcome, text", [
    (FakePopen(out="garbage", err="boom", rc=1), "error", "boom"),
    (FakePopen(out=json.dumps({"result": "x", "is_error": True}), rc=0), "error", "x"),
    (FakePopen(out="", err="", rc=2), "error", "claude exited 2"),
])
def test_run_claude_errors(p, outcome, text):
    t = routine.run_claude("p", 1, 1, popen=p, claude="c")
    assert (t.outcome, t.text) == (outcome, text)


def test_run_claude_timeout_kills_group(monkeypatch):
    killed = []
    monkeypatch.setattr(routine.os, "killpg", lambda pid, sig: killed.append(pid) or (_ for _ in ()).throw(OSError()))
    t = routine.run_claude("p", 1, 0.5, popen=FakePopen(hang=True), claude="c")
    assert t.outcome == "timeout" and "0.5-minute" in t.text and killed == [4242]


def test_run_claude_missing(monkeypatch):
    monkeypatch.setattr(routine, "find_claude", lambda: None)
    assert routine.run_claude("p", 1, 1).outcome == "no-claude"


def test_find_claude_uses_research_agent(monkeypatch):
    import research.agent as ra
    monkeypatch.setattr(ra, "find_claude", lambda name="claude": "/opt/claude")
    assert routine.find_claude() == "/opt/claude"


def test_main(monkeypatch):
    got = []
    monkeypatch.setattr(routine, "routine", lambda mode, tri, test_root: got.append((mode, tri, test_root)) or 0)
    assert routine.main(["after-close", "--triage"]) == 0 and got == [("after-close", True, routine.scratch.TEST_ROOT)]
    from ops import __main__ as ops_main
    assert ops_main.main(["routine", "pre-market"]) == 0 and got[-1][:2] == ("pre-market", False)


# --------------------------------------------------------------------------------------------------------------- install
def test_cron_file_and_settings():
    cron = (REPO / "deploy/vision/cron").read_text()
    jobs = [l for l in cron.splitlines() if l and not l.startswith("#") and "=" not in l.split()[0]]
    assert len(jobs) == 2 and all(l.split()[5] == "vision" for l in jobs)
    assert "ops routine pre-market --triage" in jobs[0] and "ops routine after-close --triage" in jobs[1]
    assert "JARVIS_ENV=/dev/null" in cron and "@SIGNAL_STORE@" in cron
    s = json.loads((REPO / "deploy/vision/settings.json").read_text())
    assert "ops notify hook" in s["hooks"]["Notification"][0]["hooks"][0]["command"]
    assert "Read(//home/vision/.vision/notify.json)" in s["permissions"]["deny"]
    setup = (REPO / "deploy/vision/setup.sh").read_text()
    assert "deploy/vision/cron" in setup and "$CROND" in setup
