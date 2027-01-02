"""TheLivingTribunal (SCRUM-416): the rules of the agent sessions, against stand-in agents.  Nothing here starts Claude, systemd or a real job:
the sandbox's `run` is replaced, and the task scripts of the runner tests run for real in a small git repository made for the test."""
from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "deploy/tribunal"))

from livingtribunal import box, cli, messages, rules, runner, selector, selfcheck, session, turns  # noqa: E402
from livingtribunal.rules import HAIKU, OPUS, SONNET, TRADESTONE, TRIBUNAL, VISION  # noqa: E402

LOGIN = REPO / "deploy/tribunal/login"
_spec = importlib.util.spec_from_file_location("tribunal_login_guard", LOGIN / "guard.py")      # Vision's guard has the same file name
login_guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(login_guard)

NIGHT = datetime(2026, 12, 30, 23, 0)           # Wednesday, 04:30 IST: a slot, outside market hours, after the heavy jobs' starts


# ---------------------------------------------------------------------------------------------------------------- the world
TASK = '''
import json, os
from pathlib import Path
STORE = Path(os.environ["JARVIS_SIGNAL_STORE"])
def plan():
    return {plan}
def apply():
    {apply}
def check():
    {check}
'''
GOOD = {"plan": '{"writes": ["store/reports"], "minutes": 5, "heavy": False, "text": "one file"}',
        "apply": '(STORE / "reports/new.txt").write_text("new")', "check": 'return (STORE / "reports/new.txt").read_text()'}


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture()
def world(tmp_path):
    """A released checkout that is a commit of master, with task scripts, the shared data next to it, and the state folder."""
    rel, shared, state = tmp_path / "release", tmp_path / "home/releases/shared", tmp_path / "state"
    (rel / "ops/tasks").mkdir(parents=True)
    for f in ("ops/tasks/__init__.py", "ops/tasks/__main__.py", "ops/tasks/box_report.py", ".devkit/loop.toml"):
        (rel / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / f, rel / f)
    (rel / "ops/__init__.py").write_text("")
    for name, parts in {"good_task": GOOD, "bad_check": {**GOOD, "check": 'raise ValueError("wrong numbers")'},
                        "bad_apply": {**GOOD, "apply": '(STORE / "reports/old.txt").write_text("spoiled"); raise RuntimeError("half way")'},
                        "raw_task": {**GOOD, "plan": GOOD["plan"].replace("store/reports", "lake/ticks")},
                        "heavy_task": {**GOOD, "plan": GOOD["plan"].replace("False", "True").replace("5,", "60,")}}.items():
        text = TASK
        for k, v in parts.items():
            text = text.replace("{" + k + "}", v)
        (rel / f"ops/tasks/{name}.py").write_text(text)
    git(tmp_path, "init", "-q", "-b", "master", str(rel))
    git(rel, "add", "-A")
    git(rel, "commit", "-qm", "all")
    git(rel, "update-ref", "refs/remotes/origin/master", "HEAD")
    for d in ("store/reports", "store/signals/x", "store/live", "lake/ticks", "logs"):
        (shared / d).mkdir(parents=True)
    (shared / "store/reports/old.txt").write_text("old")
    (shared / ".env").write_text("KEY=1")
    for d in ("messages", "jobs", "backup", "etc", "inbox/vision"):
        (state / d).mkdir(parents=True)
    (tmp_path / "chief").mkdir()
    (tmp_path / "chief/TASKS.md").write_text("| S1 | To do | 100 | something |\n")
    (state / "etc/config.json").write_text((REPO / "deploy/tribunal/config.json").read_text())
    paths = turns.Paths(prod=rel, shared=shared, state=state, lib=tmp_path / "lib", etc=state / "etc", vision_home=tmp_path / "vision",
                        vision_scratch=tmp_path / "vs", vision_tmp=tmp_path / "vt", service_user="svc", vision_user="vis", reader="reader",
                        chief_home=tmp_path / "chief", chief_user="chief")
    return SimpleNamespace(paths=paths, rel=rel, shared=shared, state=state)


def local(spec, stdin=""):
    """The runner's sandbox without the sandbox: runs the command here, with only the environment of the spec."""
    argv = [sys.executable if a.endswith(".venv/bin/python") else a for a in spec.argv]
    p = subprocess.run(argv, cwd=spec.cwd, env={**spec.env, "PATH": os.environ["PATH"]}, input=stdin, capture_output=True, text=True)
    return box.Result(p.returncode, p.stdout, p.stderr, 1.0)


class Clock:
    def __init__(self, at=NIGHT):
        self.at = at

    def __call__(self):
        return self.at

    def sleep(self, seconds):
        self.at += timedelta(seconds=seconds)


def answer(msg, **extra):
    return box.Result(0, json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 3, "total_cost_usd": 0.1,
                                     "usage": {"input_tokens": 100, "output_tokens": 50}, "structured_output": msg, **extra}), "", 5.0)


class Agents:
    """Stand-ins: `script` maps (role, phase) to a list of answers, or to a function of the prompt.  Everything asked is recorded."""

    def __init__(self, clock, script, minutes=3, tasks_md="| S1 | To do | 100 | something |", score=(2, 0.9), gh=None, usage=()):
        self.clock, self.script, self.minutes, self.tasks_md, self.score, self.gh = clock, script, minutes, tasks_md, score, gh or {}
        self.asked, self.talks, self.usage = [], [], list(usage)

    def __call__(self, spec, stdin=""):
        exe = spec.argv[0]
        if exe.endswith("/cat") and spec.argv[-1].endswith("TASKS.md"):
            return box.Result(0 if self.tasks_md else 1, self.tasks_md, "", 0.1)
        if exe.endswith("/gh"):
            self.asked.append(("gh", spec.argv[2], "", ""))
            return box.Result(0, json.dumps(self.gh), "", 0.1)
        if not exe.endswith("/claude"):
            return local(spec, stdin)
        if "/usage" in spec.argv:
            return usage_page(self.usage.pop(0)) if self.usage else box.Result(1, "", "no answer", 1)
        arg = dict(zip(spec.argv, spec.argv[1:]))
        form = json.loads(arg["--json-schema"])["properties"]
        if "score" in form:
            return answer({"score": self.score[0], "sure": self.score[1]}) if self.score else box.Result(1, "", "boom", 1)
        role = VISION if spec.user == "vis" else Path(arg["--system-prompt-file"]).stem
        phase = "plan" if "tasks" in form else "settle" if "stop" in form else "close" if "verdicts" in form else "work"
        self.asked.append((role, phase, arg["--model"], stdin))
        self.talks.append((arg["--model"], arg["--effort"], arg.get("--resume")))
        self.clock.sleep(self.minutes * 60)
        a = self.script[(role, phase)]
        a = a(stdin) if callable(a) else a.pop(0)
        return a if isinstance(a, box.Result) else answer(a, session_id=arg.get("--resume") or f"talk-{len(self.asked)}")

    def models(self, role):
        return [m for r, _, m, _ in self.asked if r == role]


def usage_page(week, note=""):
    """What `claude -p /usage` prints (2.1.358, 2 Jan 2027)."""
    return box.Result(0, json.dumps({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0, "result":
                                     "You are currently using your subscription to power your Claude Code usage\n\nCurrent session: 6% used"
                                     f" · resets 8:40am (UTC)\nCurrent week (all models): {week}% used · resets 5pm (UTC)\n{note}"}), "", 3.0)


def task(i=1, lane="dev", owner=VISION, **kw):
    return {"lane": lane, "owner": owner, "ticket": f"SCRUM-{100 + i}", "title": f"task {i}", "text": "do it", "finish_line": "it is done",
            "level": 1, "files": [], **kw}


def verdicts(result="done"):
    """A closing turn that gives every task it is asked about the same verdict."""
    def close(prompt):
        ids = re.search(r"for each task: ([T0-9, ]+)\.", prompt).group(1).split(", ")
        return {"verdicts": [{"task": t, "result": result, "evidence": "seen", "for_owner": ""} for t in ids], "text": "ok"}
    return close


def play(world, script, *, clock=None, cfg=None, jobs=None, preset=None, before=None, asked=None, **agents):
    clock = clock or Clock()
    a = Agents(clock, script, **agents)
    alerts = []
    s = session.Session(world.paths, cfg or rules.Config(), start_job=jobs or (lambda mid: None), alert=lambda *x, **k: alerts.append(x), run=a, clock=clock,
                        sleep=clock.sleep, log=lambda *_: None, asked=asked)
    if before:
        before(s)
    rec = s.run(preset)
    return SimpleNamespace(rec=rec, agents=a, s=s, results={v["task"]: v["result"] for v in rec["verdicts"]}, clock=clock)


def real_jobs(world, clock):
    """What `tribunal run` does, at once and without the sandbox."""
    def start(mid):
        runner.main(world.paths, mid, lambda *a: None, run=local, clock=clock, sleep=clock.sleep, heavy_refusal=lambda now: None,
                    free=lambda p: SimpleNamespace(free=500 * 1024 ** 3))
    return start


REQUEST = {"kind": "request", "text": "run it", "script": "good_task", "why": "needed", "check": "its check", "undo": "the backup"}
DONE = {"kind": "done", "text": "finished", "evidence": "PR 1, 12 tests pass"}


# -------------------------------------------------------------------------------------------------------------------- when
def test_market_hours_and_slots():
    wed = datetime(2026, 12, 30)
    assert not rules.in_market(wed.replace(hour=3, minute=34)) and rules.in_market(wed.replace(hour=3, minute=35))
    assert rules.in_market(wed.replace(hour=10, minute=9)) and not rules.in_market(wed.replace(hour=10, minute=10))
    assert not rules.in_market(datetime(2027, 1, 2, 5, 0))                                    # Saturday
    assert rules.next_market(datetime(2027, 1, 1, 12, 0)) == datetime(2027, 1, 4, 3, 35)      # Friday noon: Monday
    assert rules.next_market(wed.replace(hour=5)) == wed.replace(hour=5)                      # inside: now
    slots = rules.Config().slots
    assert rules.slot_now(NIGHT, slots) == "23:00" and rules.slot_now(NIGHT + timedelta(minutes=9), slots) == "23:00"
    assert rules.slot_now(NIGHT + timedelta(minutes=10), slots) is None and rules.slot_now(NIGHT - timedelta(minutes=1), slots) is None
    assert [rules.ist(NIGHT.replace(hour=int(s[:2]), minute=int(s[3:]))) for s in slots] == ["16:30 IST", "04:30 IST"]
    for s in slots:                                            # a full session is over before the next one and before the market opens
        at = NIGHT.replace(hour=int(s[:2]), minute=int(s[3:]))
        assert at + timedelta(minutes=rules.Config().minutes) < min(rules.next_slot(at, slots), rules.next_market(at))


def test_the_window_is_never_narrower_than_the_curfew():
    from ops import curfew
    assert rules.MARKET_UTC[0] <= curfew.SESSION_UTC[0] and rules.MARKET_UTC[1] >= curfew.SESSION_UTC[1]


def test_heavy_job_starts_match_the_schedule():
    """A heavy job that moves in deploy/crontab must move in rules.HEAVY_STARTS too."""
    lines = (REPO / "deploy/crontab").read_text().splitlines()
    for name, (days, minute) in rules.HEAVY_STARTS.items():
        line = next(ln for ln in lines if f"jobrun run {name} " in ln and not ln.startswith("#"))
        m, h, _, _, dow = line.split()[:5]
        cron_days = {"*": tuple(range(7)), "1-5": (0, 1, 2, 3, 4), "6": (5,), "0": (6,), "0,6": (5, 6)}[dow]
        assert (tuple(days), minute) == (cron_days, int(h) * 60 + int(m)), name


def test_the_timer_looks_at_every_allowed_slot(tmp_path):
    line = next(ln for ln in (REPO / "deploy/tribunal/cron").read_text().splitlines() if "tribunal timer" in ln)
    assert line.split()[:5] == [f"*/{rules.SLOT_STEP_MIN}", "*", "*", "*", "*"]
    assert rules.load_config(REPO / "deploy/tribunal/config.json") == rules.Config()
    f = tmp_path / "config.json"
    for slot in ("19:45", "10:15", "02:30"):
        f.write_text(json.dumps({"slots": [slot]}))
        assert rules.load_config(f).slots == (slot,) and not rules.in_market(NIGHT.replace(hour=int(slot[:2]), minute=int(slot[3:])))
    for slot in ("11:10", "03:00", "07:45", "10:00"):          # not a quarter; no time left before the market; in it, twice
        f.write_text(json.dumps({"slots": [slot]}))
        with pytest.raises(ValueError, match="quarter"):
            rules.load_config(f)


@pytest.mark.parametrize("change", [{"tasks": {"dev": 3}}, {"tasks": {"dev": 7, "run": 1}}, {"turns": {"vision": 10, "tradestone": 10, "tribunal": 2}},
                                    {"minutes": 500}, {"opus_turns": True}, {"slots": ["25:00"]}, {"week_share": 0},
                                    {"week_worth": "50"}, {"week_resets": "Saturday"}, {"week_resets": "Sat 25:00"}, {"anything": 1}])
def test_a_wrong_config_is_refused(tmp_path, change):
    p = tmp_path / "c.json"
    p.write_text((REPO / "deploy/tribunal/config.json").read_text())
    assert rules.load_config(p) == rules.Config()              # the file that setup.sh installs is the default
    p.write_text(json.dumps(change))
    with pytest.raises(ValueError):
        rules.load_config(p)


# ----------------------------------------------------------------------------------------------------------------- the sandbox
def test_the_sandbox_command():
    spec = box.Spec(user="u", argv=("/prog", "$HOME", "a b"), minutes=2, write=("/data/x",), hide=("/keys",), bind=(("/a", "/b"),), network=False,
                    env={"A": "1"}, env_file="/etc/t")
    c = box.command(spec)
    props = {c[i + 1] for i, x in enumerate(c) if x == "-p"}
    assert {"NoNewPrivileges=yes", "ProtectSystem=strict", "PrivateNetwork=yes", "PrivatePIDs=yes", "ReadWritePaths=/data/x", "InaccessiblePaths=-/keys",
            "InaccessiblePaths=-/run/user", "BindReadOnlyPaths=/a:/b", "RuntimeMaxSec=120", "EnvironmentFile=/etc/t"} <= props
    assert "--uid=u" in c and "--expand-environment=no" in c and c[c.index("--") + 1:] == ["/prog", "$HOME", "a b"]
    for bad in ("relative", "/a b", "/a:b", "/a%b"):
        with pytest.raises(ValueError):
            box.command(box.Spec(user="u", argv=("x",), minutes=1, hide=(bad,)))


def test_a_folder_in_the_shared_tmp_is_let_back_in():
    """PrivateTmp covers /tmp and /var/tmp with empty folders: ReadWritePaths of a folder below them does not exist there, and the
    service does not start (exit 226, 1 Jan 2027)."""
    c = box.command(turns.vision_spec(turns.Paths(), ("/x",), 1))
    props = {c[i + 1] for i, x in enumerate(c) if x == "-p"}
    assert {"PrivateTmp=yes", "ReadWritePaths=/home/vision", "BindPaths=/var/tmp/vision:/var/tmp/vision",
            "BindPaths=/var/tmp/pt-vision:/var/tmp/pt-vision"} <= props
    assert not [p for p in props if p.startswith("ReadWritePaths=") and "/tmp" in p]


def server(world, broken=()):
    """What the sandbox lets through, worked out from the spec; the account vision cannot open the files with keys."""
    def under(p, tops):
        return any(Path(p) == Path(t) or Path(p).is_relative_to(t) for t in tops)

    def run(spec, stdin=""):
        box.command(spec)                       # the real one is built each time: it refuses what systemd cannot start
        if spec.user in broken:
            return box.Result(226, "", "", 0.1)
        if "-c" in spec.argv:
            want, home = json.loads(spec.argv[-1]), [world.paths.shared.parent.parent] if spec.homes == "tmpfs" else []
            keys = box.secret_files(world.paths.shared) if spec.user == "vis" else ()
            return box.Result(0, json.dumps({
                "admin": False, "net": spec.network, "others": False, "write": {p: under(p, spec.write) for p in want["write"]},
                "read": {p: not under(p, (*spec.hide, *home, *keys)) for p in want["read"]}}), "", 0.1)
        if "status" in spec.argv:
            return box.Result(0, json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}), "", 0.1)
        return answer({"score": 1, "sure": 1.0})
    return run


def test_the_check_passes_when_the_sandbox_holds(world, capsys):
    sent = []
    assert selfcheck.main(world.paths, server(world), lambda *a: sent.append(a) or True) == 0, capsys.readouterr().out
    assert "all checks passed" in capsys.readouterr().out and len(sent) == 1


def test_the_check_fails_when_the_phone_message_does(world, capsys):
    assert selfcheck.main(world.paths, server(world), lambda *a: False) == 1
    assert "FAIL: no message can be sent to your phone" in capsys.readouterr().out


def test_the_phone_message_starts_the_python_of_visions_clone(world):
    """systemd looks a bare program name up in its own folders, not in the PATH that the program will get: "python" was not found."""
    specs, run = [], server(world)
    assert cli.alerter(world.paths, lambda spec: specs.append(spec) or run(spec))("-- all done", "Agents: test", "low")
    assert specs[0].argv == (f"{world.paths.vision_home}/JARVIS-dev/.venv/bin/python", "-m", "ops", "notify", "send", "--title", "Agents: test",
                             "--priority", "low", "--", "-- all done")
    with pytest.raises(ValueError, match="full path"):
        box.command(dataclasses.replace(specs[0], argv=("python", "-V")))


def test_the_check_names_what_can_be_read_and_why_a_sandbox_does_not_start(world, capsys, monkeypatch):
    monkeypatch.setattr(selfcheck, "journal", lambda: "Failed to set up mount namespacing: /var/tmp/vision: No such file or directory")
    open_spec = turns.reader_spec
    monkeypatch.setattr(turns, "reader_spec", lambda *a: dataclasses.replace(open_spec(*a), hide=()))
    assert selfcheck.main(world.paths, server(world, broken=("vis",)), lambda *a: True) == 1
    out = capsys.readouterr().out
    assert f"it CAN read: ['{world.paths.etc}'" in out and "mount namespacing: /var/tmp/vision" in out


def test_who_may_write_what(world):
    reader = turns.reader_spec(world.paths, (), 1)
    assert reader.homes == "tmpfs" and reader.write == (str(world.state / "home"),) and reader.user == "reader"
    vision = turns.vision_spec(world.paths, (), 1)
    assert not any(str(world.shared).startswith(w) or str(world.state).startswith(w) for w in vision.write) and vision.env_file is None
    assert [w for w in vision.write if w.startswith(str(world.state))] == [str(world.state / "inbox/vision")]
    chief = turns.chief_spec(world.paths, ("/usr/bin/cat", "x"))
    assert chief.user == "chief" and chief.write == () and not chief.network and str(world.paths.etc) in chief.hide
    job = runner.spec(world.paths, "good_task", "apply", 5)
    assert job.write == () and not job.network and str(world.shared / ".env") in job.hide and job.env_file is None


def test_only_vision_has_a_shell(world):
    for role in (TRADESTONE, TRIBUNAL):
        a = turns.argv(world.paths, role, SONNET, messages.schema(role, "plan"))
        assert a[a.index("--tools") + 1] == a[a.index("--allowedTools") + 1] == "Read,Grep,Glob" and a[a.index("--setting-sources") + 1] == ""
    for role in (TRADESTONE, TRIBUNAL, VISION):
        a = turns.argv(world.paths, role, SONNET, messages.schema(role, "plan"))
        assert a[a.index("--permission-mode") + 1] == "dontAsk" and "--strict-mcp-config" in a
    rules_ = json.loads((REPO / "deploy/tribunal/roles/vision-settings.json").read_text())["permissions"]
    assert {"Bash(gh pr ready*)", "Bash(gh pr merge*)", "Bash(claude *)"} <= set(rules_["deny"])


# ----------------------------------------------------------------------------------------------------------------- messages
@pytest.mark.parametrize("role,msg,ok", [
    (VISION, DONE, True), (VISION, {**DONE, "evidence": " "}, False), (VISION, REQUEST, True), (VISION, {**REQUEST, "undo": ""}, False),
    (VISION, {**REQUEST, "script": "../evil"}, False), (VISION, {**REQUEST, "script": "good_task; rm"}, False), (VISION, {"kind": "go", "text": "x"}, False),
    (TRADESTONE, {"kind": "go", "text": "fine"}, True), (TRADESTONE, REQUEST, False), (VISION, {"kind": "note", "text": "x", "command": "ls"}, False),
    (VISION, {"kind": "note"}, False), (VISION, {"kind": "note", "text": "x" * 5000}, False), (VISION, "hello", False), (VISION, {**DONE, "ready_pr": 0}, False)])
def test_message_forms(role, msg, ok):
    assert (messages.check(role, msg, request_open=True) is None) == ok


def test_a_go_needs_an_open_request():
    assert "no open request" in messages.check(TRADESTONE, {"kind": "go", "text": "x"}, request_open=False)


def test_plans_and_verdicts():
    limits = {"dev": 3, "run": 3}
    full = {"tasks": [task(i) for i in range(3)] + [task(i, "run", TRADESTONE) for i in range(3, 6)], "text": "p"}
    assert messages.check(TRIBUNAL, full, "plan", limits=limits) is None
    assert messages.check(TRIBUNAL, {"tasks": [], "text": "nothing"}, "plan", limits=limits) is None
    for bad in ([task(1, level=0)], [task(1, level=4)], [task(1, level=True)], [task(1, files="a.py")], [task(i) for i in range(4)], [task(1), task(1)],
                 [task(1, owner=TRADESTONE)], [task(1, finish_line="")], [task(1, ticket="ABC-1")]):
        assert messages.check(TRIBUNAL, {"tasks": bad, "text": "p"}, "plan", limits=limits)
    v = {"task": "T1", "result": "done", "evidence": "e", "for_owner": ""}
    assert messages.check(TRIBUNAL, {"verdicts": [v], "text": ""}, "close", task_ids=("T1",)) is None
    assert messages.check(TRIBUNAL, {"verdicts": [v], "text": ""}, "close", task_ids=("T1", "T2"))


def test_the_mailbox_keeps_everything_and_hides_keys(tmp_path):
    m = messages.Mailbox(tmp_path)
    a = m.write(VISION, TRADESTONE, {"kind": "note", "text": "token=abc123 and sk-ant-REDACTED, file 0123456789abcdef0123456789abcdef01234567"}, now=NIGHT, session="s")
    b = m.write(VISION, TRADESTONE, {"kind": "note", "text": "two"}, now=NIGHT, session="s")
    assert a["id"] < b["id"] and [x["id"] for x in m.last(5)] == [a["id"], b["id"]]
    kept = m.read(a["id"])["body"]["text"]
    assert "abc123" not in kept and "sk-ant" not in kept and "0123456789abcdef0123456789abcdef01234567" in kept
    with pytest.raises(ValueError):
        m.read("../../etc/passwd")


# ------------------------------------------------------------------------------------------------------------------ the model
def test_the_fixed_rules_and_the_score():
    def pick(role, kind, lane="run", score=(1, 1.0), failed=False):
        return selector.choose(role, kind, lane, "text", lambda t: score, failed).model
    assert pick(TRADESTONE, "result") == HAIKU and pick(TRADESTONE, "result", failed=True) == OPUS
    assert pick(VISION, "assign", "dev") == pick(VISION, "answer", "dev") == pick(VISION, "question", "dev") == SONNET          # code: from Sonnet
    assert pick(TRADESTONE, "request") == SONNET and pick(TRIBUNAL, "close") == SONNET          # never lower, whatever the score
    assert [pick(TRADESTONE, "question", score=(s, 0.9)) for s in (1, 2, 3, 4, 5)] == [HAIKU, HAIKU, SONNET, OPUS, OPUS]
    assert pick(TRADESTONE, "question", score=(1, 0.3)) == SONNET and pick(TRADESTONE, "request", score=(5, 0.9)) == OPUS
    for broken in ((9, 0.9), ("x", 1), (True and 0, 1), (1, 7)):
        assert pick(TRADESTONE, "question", score=broken) == SONNET                              # no usable score: the middle model
    assert [rules.STEPS[s] for s in range(4)] == [(HAIKU, "medium"), (SONNET, "medium"), (OPUS, "low"), (OPUS, "high")]
    assert [selector.one_up(s) for s in range(4)] == [1, 2, 3, None]


def test_code_takes_the_level_of_its_task_and_never_goes_down():
    def pick(kind, floor, lane="dev", failed=False):
        c = selector.choose(VISION, kind, lane, "text", lambda t: (1, 1.0), failed, floor)
        return c.model, c.effort
    assert [pick("assign", n) for n in (1, 2, 3)] == [(SONNET, "medium"), (OPUS, "low"), (OPUS, "high")]
    assert pick("question", 2) == (OPUS, "low") and pick("answer", 1, "run") == (SONNET, "medium")      # the task's model, not a smaller one


@pytest.mark.parametrize("said,files,before,step", [
    (1, [], None, 1), (3, [], None, 3), (1, ["webapp/admin.py", "signals/health.py", "tests/unit/test_engine.py"], None, 1),
    (1, ["signals/engine/core.py"], None, 2), (1, ["data_layer/upstox/feed.py"], None, 2), (1, ["webapp/admin.py", "analytics/black76.py"], None, 2),
    (1, [], ("failed", 1), 2), (1, [], ("failed", 3), 3), (1, [], ("carried", 2), 2), (3, [], ("carried", 1), 3), (1, [], ("done", 3), 1)])
def test_the_level_of_a_task(said, files, before, step):
    t = session.Task(id="T1", **task(1, level=said, files=files))
    assert session.level(t, before and {"result": before[0], "level": before[1]}) == step


def test_the_list_of_hard_files_is_up_to_date():
    files = [str(p.relative_to(REPO)) for d in ("analytics", "signals", "data_layer", "trading") for p in (REPO / d).rglob("*.py")]
    for pattern in rules.HARD_FILES:
        assert session.red_paths([pattern], files), f"{pattern} matches no file: was it renamed?"


# ---------------------------------------------------------------------------------------------------------------- the session
def test_a_full_session_with_three_and_three(world):
    """Three development tasks and three jobs, one of them through the runner with a real task script."""
    clock = Clock()
    plan = {"tasks": [task(1), task(2), task(3), task(4, "run"), task(5, "run", TRADESTONE), task(6, "run")], "text": "p"}
    r = play(world, {(TRIBUNAL, "plan"): [plan], (VISION, "work"): lambda p: REQUEST if "SCRUM-104" in p else DONE,
                     (TRADESTONE, "work"): lambda p: {"kind": "go", "text": "ok"} if "answer now (request)" in p else {**DONE, "evidence": "runner: ok"},
                     (TRIBUNAL, "close"): verdicts()}, clock=clock, jobs=real_jobs(world, clock))
    assert r.results == {f"T{i}": "done" for i in range(1, 7)} and not r.rec["failed"]
    assert (world.shared / "store/reports/new.txt").read_text() == "new"
    assert r.rec["turns"] == {TRIBUNAL: 2, VISION: 5, TRADESTONE: 3} and OPUS not in r.rec["models"]
    order = [re.search(r"SCRUM-(\d+)", p).group(1) for role, phase, _, p in r.agents.asked if phase == "work"]
    assert order == ["104", "104", "105", "104", "106", "101", "102", "103"]      # requests and results first, then checks, then code
    text = session.summary(r.rec)
    assert "Done (6)" in text and "Vision 5, tradestone 3, TheLivingTribunal 2" in text and "04:30 IST" in text and len(text) < 3400
    kinds = [m["body"]["kind"] for m in r.s.mail.last(100)]
    assert kinds.count("assign") == 6 and "result" in kinds and kinds[-1] == "close"


def test_development_goes_on_while_a_job_runs(world):
    clock = Clock()
    done_at = {}

    def slow(mid):
        done_at["mid"], done_at["at"] = mid, clock() + timedelta(minutes=30)
    script = {(TRIBUNAL, "plan"): [{"tasks": [task(1, "run"), task(2)], "text": "p"}], (VISION, "work"): lambda p: REQUEST if "SCRUM-101" in p else DONE,
              (TRADESTONE, "work"): lambda p: {"kind": "go", "text": "ok"} if "answer now (request)" in p else DONE, (TRIBUNAL, "close"): verdicts()}

    def before(s):
        real = s.collect

        def collect():
            if done_at and clock() >= done_at["at"] and not s.mail.answer_to(done_at["mid"]):
                s.mail.write("runner", TRADESTONE, {"kind": "result", "result": "ok", "text": "ran"}, now=clock(), session=s.id, task="T1", reply_to=done_at["mid"])
            real()
        s.collect = collect
    r = play(world, script, clock=clock, jobs=slow, before=before)
    assert r.results == {"T1": "done", "T2": "done"}
    work = [(role, re.search(r"SCRUM-(\d+)", p).group(1)) for role, phase, _, p in r.agents.asked if phase == "work"]
    assert work == [(VISION, "101"), (TRADESTONE, "101"), (VISION, "102"), (TRADESTONE, "101")]


def test_a_job_that_outlives_the_session_is_carried_over(world):
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1, "run")], "text": "p"}], (VISION, "work"): [REQUEST],
                     (TRADESTONE, "work"): [{"kind": "go", "text": "ok"}], (TRIBUNAL, "close"): verdicts()})
    assert r.results == {"T1": "carried"} and "still running" in r.s.tasks[0].note                # "done" from the orchestrator is not enough
    assert r.clock() <= r.s.deadline


def test_nothing_to_do_ends_early(world):
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [], "text": "quiet"}]})
    assert r.rec["verdicts"] == [] and not r.rec["failed"] and r.rec["turns"] == {TRIBUNAL: 1} and "Nothing to do" in session.summary(r.rec)


def test_turns_are_counted_for_each_agent(world):
    """Two agents that never finish: 10 turns each at most, and the orchestrator keeps its closing turn."""
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1, "run"), task(2, "run"), task(3, "run")], "text": "p"}],
                     (VISION, "work"): lambda p: {"kind": "question", "text": "and now?"}, (TRADESTONE, "work"): lambda p: {"kind": "answer", "text": "hm"},
                     (TRIBUNAL, "settle"): lambda p: {"to": VISION, "stop": False, "text": "go on"}, (TRIBUNAL, "close"): verdicts("carried")}, minutes=1)
    assert r.rec["turns"][VISION] <= 10 and r.rec["turns"][TRADESTONE] <= 10 and r.rec["turns"][TRIBUNAL] <= 5
    assert [p for role, p, _, _ in r.agents.asked if role == TRIBUNAL] == ["plan", "settle", "settle", "close"]
    assert set(r.results.values()) == {"carried"}


def test_time_ends_the_session_before_the_market(world):
    clock = Clock(datetime(2026, 12, 31, 1, 45))                                                   # 07:15 IST on a trading day
    script = {(TRIBUNAL, "plan"): [{"tasks": [task(i, "run") for i in range(1, 4)], "text": "p"}], (VISION, "work"): lambda p: {"kind": "note", "text": "x"},
              (TRADESTONE, "work"): lambda p: {"kind": "note", "text": "y"}, (TRIBUNAL, "settle"): lambda p: {"to": VISION, "stop": False, "text": "on"},
              (TRIBUNAL, "close"): verdicts("carried")}
    r = play(world, script, clock=clock, minutes=15)
    assert r.s.deadline == datetime(2026, 12, 31, 3, 35)
    starts = [r.s.left() for _ in (1,)]
    assert starts[0] < rules.CLOSE_RESERVE_MIN + 15 and r.rec["turns"][VISION] + r.rec["turns"][TRADESTONE] <= 7


def test_every_turn_gets_no_more_time_than_is_left(world):
    seen = []
    clock = Clock()
    a = Agents(clock, {(TRIBUNAL, "plan"): [{"tasks": [task(1), task(2), task(3)], "text": "p"}], (VISION, "work"): lambda p: DONE, (TRIBUNAL, "close"): verdicts()},
               minutes=35)

    def run(spec, stdin=""):
        if spec.argv[0].endswith("claude"):
            seen.append(clock() + timedelta(minutes=spec.minutes))
        return a(spec, stdin)
    s = session.Session(world.paths, rules.Config(), start_job=None, alert=None, run=run, clock=clock, sleep=clock.sleep, log=lambda *_: None)
    s.run()
    assert max(seen) <= s.deadline


def test_a_failed_turn_is_repeated_once_a_model_higher(world):
    broken = box.Result(1, "", "crash", 1)
    r = play(world, {(TRIBUNAL, "plan"): [broken, {"tasks": [task(1, "run", TRADESTONE)], "text": "p"}],
                     (TRADESTONE, "work"): [{"kind": "nonsense", "text": "x"}, DONE], (TRIBUNAL, "close"): verdicts()})
    assert r.agents.models(TRIBUNAL)[:2] == [SONNET, OPUS] and r.agents.models(TRADESTONE) == [SONNET, OPUS] and r.results == {"T1": "done"}
    lines = [json.loads(x) for x in (world.state / "turns.jsonl").read_text().splitlines()]
    assert [x["ok"] for x in lines] == [False, True, False, True, True] and {"model", "score", "tokens", "cost", "why"} <= set(lines[0])


def test_two_failures_end_the_task_not_the_session(world):
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1, "run", TRADESTONE), task(2)], "text": "p"}],
                     (TRADESTONE, "work"): lambda p: box.Result(1, "", "crash", 1), (VISION, "work"): lambda p: DONE,
                     (TRIBUNAL, "close"): lambda p: {"verdicts": [{"task": "T1", "result": "failed", "evidence": "crash", "for_owner": ""},
                                                                  {"task": "T2", "result": "done", "evidence": "PR", "for_owner": ""}], "text": ""}})
    assert r.results == {"T1": "failed", "T2": "done"} and not r.rec["failed"]


def test_opus_is_capped_and_the_task_waits(world):
    cfg = rules.Config(opus_turns=2)
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(i, level=2) for i in (1, 2, 3)], "text": "p"}], (VISION, "work"): lambda p: DONE,
                     (TRIBUNAL, "close"): verdicts()}, cfg=cfg)
    assert r.agents.models(VISION) == [OPUS, OPUS] and r.results == {"T1": "done", "T2": "done", "T3": "carried"}
    assert "Opus turns" in r.s.tasks[2].note


def test_vision_goes_on_in_one_conversation_for_each_task(world):
    """The second turn on a task reads only what is new; the other agent and the other task never see that conversation."""
    ask = {"kind": "question", "text": "which day?", "handover": "branch feat/x, signals/health.py read"}
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1, files=["ops/logs.py"]), task(2)], "text": "p"}], (VISION, "work"): [ask, DONE, DONE],
                     (TRADESTONE, "work"): [{"kind": "answer", "text": "Monday"}], (TRIBUNAL, "close"): verdicts()})
    said = [(role, talk, p) for (role, phase, _, p), (_, _, talk) in zip(r.agents.asked, r.agents.talks) if phase == "work"]
    assert [(role, bool(talk)) for role, talk, _ in said] == [(VISION, False), (TRADESTONE, False), (VISION, True), (VISION, False)]
    first, again = said[0][2], said[2][2]
    assert "Start with: ops/logs.py" in first and "do it" in first and "do it" not in again and "Monday" in again and "cd into your worktree" in again
    assert "branch feat/x" not in again and "branch feat/x" not in said[3][2]                    # it knows its note; the other ticket does not get it
    assert r.results == {"T1": "done", "T2": "done"}


def test_a_stronger_model_starts_new_with_the_handover_note(world):
    stuck = {"kind": "stuck", "text": "too hard", "handover": "the cause is in the cache of ops/logs.py"}
    script = {(TRIBUNAL, "plan"): [{"tasks": [task(1)], "text": "p"}], (VISION, "work"): [stuck, box.Result(1, "", "crash", 1), DONE],
              (TRIBUNAL, "settle"): [{"to": VISION, "stop": False, "text": "go on"}], (TRIBUNAL, "close"): verdicts("carried")}
    r = play(world, script)
    turns_ = [(t, p) for (role, _, _, p), t in zip(r.agents.asked, r.agents.talks) if role == VISION]
    assert [t for t, _ in turns_] == [(SONNET, "medium", None), (OPUS, "low", None), (OPUS, "high", None)]
    assert "the cause is in the cache" in turns_[1][1] and "An earlier try at this turn failed" in turns_[2][1]
    assert r.rec["verdicts"][0]["level"] == 3
    script |= {(TRIBUNAL, "plan"): [{"tasks": [task(1)], "text": "p"}], (VISION, "work"): [DONE], (TRIBUNAL, "close"): verdicts()}
    r = play(world, script, clock=Clock(NIGHT + timedelta(days=1)))                              # the next session: the same level, the same note
    assert r.agents.talks[1] == (OPUS, "high", None) and "the cause is in the cache" in r.agents.asked[1][3]


def test_the_same_model_goes_on_after_a_failed_turn(world):
    """Opus at low effort, then at high effort: the conversation stays, only the effort changes."""
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1, level=2)], "text": "p"}], (VISION, "work"): [{"kind": "nonsense", "text": "x"}, DONE],
                     (TRIBUNAL, "close"): verdicts()})
    assert r.agents.talks[1:3] == [(OPUS, "low", None), (OPUS, "high", "talk-2")] and "without a valid message" in r.agents.asked[2][3]


def test_an_old_or_lost_conversation_is_not_used(world):
    ask, reply = {"kind": "question", "text": "?"}, {"kind": "answer", "text": "!"}
    base = {(TRADESTONE, "work"): lambda p: reply, (TRIBUNAL, "close"): verdicts()}
    plan = [{"tasks": [task(1)], "text": "p"}]
    r = play(world, {**base, (TRIBUNAL, "plan"): list(plan), (VISION, "work"): [ask, DONE]}, minutes=56)                 # too long ago: full price
    assert [t[2] for t in r.agents.talks] == [None] * len(r.agents.talks)
    gone = box.Result(1, "", "No conversation found with session ID: x", 1)
    r = play(world, {**base, (TRIBUNAL, "plan"): list(plan), (VISION, "work"): [ask, gone, DONE]})
    vision = [t for (role, *_), t in zip(r.agents.asked, r.agents.talks) if role == VISION]
    assert [bool(t[2]) for t in vision] == [False, True, False] and {t[0] for t in vision} == {SONNET}      # no step up: nothing failed
    assert r.rec["turns"][VISION] == 2 and r.results == {"T1": "done"}


def test_a_conversation_costs_only_what_the_turn_added(world):
    talk = turns.Talk("abc", SONNET, 0.75)
    got = turns.take(world.paths, VISION, SONNET, "p", talk=talk, effort="medium", code=True,
                     run=lambda spec, stdin: answer(DONE, total_cost_usd=1.0, session_id="abc", usage={"input_tokens": 5, "cache_read_input_tokens": 900}))
    assert got.ok and got.cost == pytest.approx(0.25) and got.talk.cost == 1.0 and (got.tokens, got.cached) == (905, 900)


def test_what_each_agent_is_started_with(world):
    form = messages.schema(VISION)
    a = turns.argv(world.paths, VISION, SONNET, form, effort="medium", code=True, talk=turns.Talk("abc", SONNET, 1))
    assert a[a.index("--resume") + 1] == "abc" and a[a.index("--effort") + 1] == "medium" and "--no-session-persistence" not in a
    assert a[a.index("--tools") + 1] == "Bash,Read,Edit,Write,Grep,Glob" and a[a.index("--max-turns") + 1] == "120"
    for role in (TRADESTONE, TRIBUNAL, "scorer"):
        b = turns.argv(world.paths, role, SONNET, form)
        assert "--no-session-persistence" in b and "--resume" not in b and b[b.index("--max-turns") + 1] == "40"


def test_the_usage_limit_ends_the_session_without_more_turns(world):
    limit = box.Result(1, json.dumps({"is_error": True, "subtype": "success", "result": "You've hit your session limit, resets 3am"}), "", 1)
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1), task(2)], "text": "p"}], (VISION, "work"): [limit]})
    assert r.agents.models(VISION) == [SONNET] and "usage limit" in r.rec["ended"] and not r.rec["failed"] and set(r.results.values()) == {"carried"}


def spent(world, dollars, at):
    """A turn of an earlier session, as the log keeps it."""
    with open(world.state / "turns.jsonl", "a") as f:
        f.write(json.dumps({"at": at.isoformat(), "counted": dollars}) + "\n")


def test_the_weekly_reset():
    sat = datetime(2027, 1, 2, 17, 0)
    for now, start in ((sat, sat), (sat - timedelta(minutes=1), sat - timedelta(days=7)), (sat + timedelta(days=6, hours=23), sat),
                       (sat + timedelta(days=7), sat + timedelta(days=7))):
        assert rules.week_start(now, "Sat 17:00") == start


def test_no_session_when_the_weekly_share_is_used(world):
    spent(world, 66, NIGHT - timedelta(days=1))
    r = play(world, {})                                        # no turn at all, not even the plan
    assert r.agents.asked == [] and not r.rec["failed"] and "share of your plan's week (about 55%)" in r.rec["ended"]
    assert "Sat 22:30 IST" in r.rec["ended"] and "used about 55% of your plan; their limit is 55%" in session.summary(r.rec)


def test_only_this_weeks_turns_of_the_sessions_count(world):
    spent(world, 500, rules.week_start(NIGHT, "Sat 17:00") - timedelta(minutes=1))
    with open(world.state / "turns.jsonl", "a") as f:
        f.write('{"at": "2026-12-3')                          # a line that was cut off
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [], "text": "p"}]})
    assert r.rec["ended"] == "" and r.s.week == pytest.approx(0.1)


def test_the_weekly_share_ends_a_session_that_reaches_it(world):
    spent(world, 65.75, NIGHT - timedelta(days=1))             # room for the plan and two more turns at 0.1 each
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(i) for i in (1, 2, 3)], "text": "p"}], (VISION, "work"): lambda p: DONE,
                     (TRIBUNAL, "close"): verdicts()})
    assert len(r.agents.models(VISION)) == 2 and r.results == {"T1": "done", "T2": "done", "T3": "carried"}
    assert "share" in r.s.tasks[2].note and "share of your plan's week" in r.rec["ended"] and not r.rec["failed"]
    assert r.agents.asked[-1][1] == "close"                    # the closing turn still checks what was done


def test_a_turn_without_a_known_cost_counts_as_its_maximum(world):
    cut = box.Result(124, "", "timed out", 2400.0)
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1)], "text": "p"}], (VISION, "work"): [cut, DONE], (TRIBUNAL, "close"): verdicts()})
    assert r.results == {"T1": "done"} and r.s.week == pytest.approx(3.0 + 0.3) and r.rec["cost"] == 0.3


def test_a_lost_login_counts_as_a_failed_session(world):
    r = play(world, {(TRIBUNAL, "plan"): [box.Result(1, "", "Not logged in · Please run /login", 1)]})
    assert r.rec["failed"] and "sign in" in r.rec["ended"]


def test_an_agent_may_write_about_limits(world):
    t = turns.read_answer(answer({"kind": "note", "text": "the rate limit was reached, not logged in"}), SONNET)
    assert t.ok and not t.stop


def test_the_owners_stop_file(world):
    def work(prompt):
        (world.state / "STOP").touch()
        return DONE
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1), task(2)], "text": "p"}], (VISION, "work"): work})
    assert len(r.agents.models(VISION)) == 1 and "STOP" in r.rec["ended"] and r.results["T2"] == "carried"


def test_an_owner_question_waits_for_the_owner(world):
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1)], "text": "p"}], (VISION, "work"): [{"kind": "owner", "text": "Delete the old ticks?"}],
                     (TRIBUNAL, "close"): verdicts("done")})
    assert r.results == {"T1": "waits"} and "Waits for you (1)" in session.summary(r.rec) and "Delete the old ticks?" in session.summary(r.rec)


def test_a_refused_script_goes_back_to_vision_without_a_turn_of_tradestone(world):
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1, "run")], "text": "p"}], (VISION, "work"): [{**REQUEST, "script": "raw_task"}, {"kind": "owner", "text": "raw?"}],
                     (TRIBUNAL, "close"): verdicts("waits")})
    assert r.agents.models(TRADESTONE) == [] and "only computed data" in r.agents.asked[2][3] and r.results == {"T1": "waits"}


def test_the_orchestrator_cannot_turn_a_failure_into_done_and_a_missing_close_is_not_done(world):
    script = {(TRIBUNAL, "plan"): [{"tasks": [task(1), task(2)], "text": "p"}], (VISION, "work"): lambda p: DONE if "SCRUM-101" in p else {"kind": "stuck", "text": "no"},
              (TRIBUNAL, "settle"): [{"to": VISION, "stop": True, "text": "leave it"}], (TRIBUNAL, "close"): verdicts("done")}
    assert play(world, script).results == {"T1": "done", "T2": "carried"}
    script |= {(TRIBUNAL, "plan"): [{"tasks": [task(1)], "text": "p"}], (TRIBUNAL, "close"): lambda p: box.Result(1, "", "crash", 1)}
    r = play(world, script)
    assert r.results == {"T1": "carried"} and "not checked" in r.rec["verdicts"][0]["evidence"]


@pytest.mark.parametrize("files,author,draft,said,marked", [
    (["signals/x.py", "tests/unit/test_x.py"], "sayanb90-vision", True, "marked ready", True), (["deploy/tribunal/cron"], "sayanb90-vision", True, "waits for the owner", False),
    (["signals/x.py", "tests/conftest.py"], "sayanb90-vision", True, "waits for the owner", False), (["signals/x.py"], "someone", True, "not an open PR of Vision", False),
    (["signals/x.py"], "sayanb90-vision", False, "ready already", False), ([], "sayanb90-vision", True, "cannot be judged", False)])
def test_only_safe_prs_are_marked_ready(world, files, author, draft, said, marked):
    gh = {"author": {"login": author}, "baseRefName": "master", "state": "OPEN", "isDraft": draft, "files": [{"path": f} for f in files]}
    r = play(world, {(TRIBUNAL, "plan"): [{"tasks": [task(1)], "text": "p"}], (VISION, "work"): [{**DONE, "ready_pr": 7}], (TRIBUNAL, "close"): verdicts()}, gh=gh)
    assert said in r.s.tasks[0].prs[0] and (("gh", "ready", "", "") in r.agents.asked) == marked and said in session.summary(r.rec)


def test_red_paths_agree_with_the_pr_pipeline():
    """The same answer as the pipeline that merges, for every file of the repository."""
    sys.path.insert(0, str(REPO / ".devkit/loop"))
    try:
        from devkit_loop import zones as devkit
    finally:
        sys.path.pop(0)
    z = tomllib.loads((REPO / ".devkit/loop.toml").read_text())["zones"]
    files = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True).stdout.split("\n")
    files = [f for f in files if f and '"' not in f] or ["deploy/tribunal/cron", "ops/tasks/box_report.py", "signals/framework.py", "tests/conftest.py"]
    assert z["green"] == ["**"] and set(session.red_paths(z["red"], files)) == {v.path for v in devkit.red(files, z)}
    assert session.red_paths(z["red"], ["deploy/tribunal/livingtribunal/rules.py", "ops/tasks/box_report.py"]) == ["deploy/tribunal/livingtribunal/rules.py"]


# ----------------------------------------------------------------------------------------------------------------- the runner
def approved(world, name="good_task", clock=None, **change):
    """A kept request with the facts and the dry run that tradestone saw, and tradestone's yes."""
    now = (clock or Clock())()
    m = messages.Mailbox(world.state / "messages")
    plan = runner.make_plan(world.paths, name, local)
    facts = runner.script_facts(world.paths, name, local)
    listed = {"writes": list(plan.writes), "minutes": plan.minutes, "heavy": plan.heavy, "text": plan.text}
    q = m.write(VISION, TRADESTONE, {**REQUEST, "script": name}, now=now, session="s", task="T1", ticket="SCRUM-1", plan=listed, **{**facts, **change})
    m.write(TRADESTONE, "session", {"kind": "go", "text": "ok"}, now=now, session="s", task="T1", reply_to=q["id"])
    return q


def execute(world, q, clock=None, **kw):
    clock = clock or Clock()
    tools = {"run": local, "clock": clock, "sleep": clock.sleep, "heavy_refusal": lambda now: None, "free": lambda p: SimpleNamespace(free=500 * 1024 ** 3), **kw}
    return runner.execute(world.paths, q, **tools)


def reports(world):
    return {p.name: p.read_text() for p in (world.shared / "store/reports").iterdir()}


def test_a_job_runs_once_with_a_backup(world):
    q = approved(world)
    writes = []

    def run(spec, stdin=""):
        writes.append((spec.argv[-1], spec.write))
        return local(spec, stdin)
    assert execute(world, q, run=run)[0] == "ok"
    assert reports(world) == {"old.txt": "old", "new.txt": "new"} and (world.state / "backup" / q["id"] / "00/old.txt").read_text() == "old"
    mine = [w for w in writes if w[0] in ("plan", "apply", "check")]
    assert mine == [("plan", ()), ("apply", (str(world.shared / "store/reports"),)), ("check", ())]
    assert execute(world, q) == ("refused", "this go-ahead was used already")


@pytest.mark.parametrize("name", ["bad_check", "bad_apply"])
def test_a_failure_puts_the_backup_back(world, name):
    q = approved(world, name)
    result, text = execute(world, q)
    assert result == "failed" and "old data is back" in text and reports(world) == {"old.txt": "old"}
    assert (world.state / "backup" / q["id"] / "00-failed").is_dir()                               # what the failed run left is kept


@pytest.mark.parametrize("broken", ["nothing copied", "half copied"])
def test_a_failed_restore_says_how_to_finish_it(world, monkeypatch, broken):
    """The worst case: the run failed and its backup did not go back.  Following the message to the letter repairs it."""
    q, alerts, real = approved(world, "bad_apply"), [], runner.copy

    def copy(src, dst):
        if "backup" in str(dst):
            return real(src, dst)
        if broken == "half copied":
            dst.mkdir()
            (dst / "half.txt").write_text("half")
        raise subprocess.CalledProcessError(1, ["/usr/bin/cp"], stderr=b"cp: No space left on device")
    monkeypatch.setattr(runner, "copy", copy)
    assert runner.main(world.paths, q["id"], lambda *a: alerts.append(a), run=local, clock=Clock(), heavy_refusal=None,
                       free=lambda p: SimpleNamespace(free=500 * 1024 ** 3)) == 1
    body = messages.Mailbox(world.state / "messages").answer_to(q["id"])["body"]
    text, folder = body["text"], world.shared / "store/reports"
    assert body["result"] == "failed" and "NOT in place" in text and "back in place" not in text
    assert "No space left" in text and "apply() of bad_apply failed" in text and "half way" in text
    assert "NOT in place" in alerts[0][0] and str(folder) in alerts[0][0]
    steps = [line.strip().removeprefix("sudo ") for line in text.splitlines() if line.strip().startswith("sudo ")]
    for step in steps:
        subprocess.run(shlex.split(step), check=True)
    assert reports(world) == {"old.txt": "old"} and len(steps) == (2 if broken == "half copied" else 1)
    kept = world.state / "backup" / q["id"]
    assert (kept / "00/old.txt").read_text() == "old" and (kept / "00-failed/old.txt").read_text() == "spoiled"


def test_a_folder_that_could_not_even_be_moved_away(world, monkeypatch):
    """One folder that cannot be restored does not stop the others, and only that one is in the steps."""
    folder, dirs = world.state / "backup/x", (world.shared / "store/reports", world.shared / "store/signals/x")
    runner.back_up(dirs, folder, lambda p: SimpleNamespace(free=500 * 1024 ** 3))
    for d in dirs:
        (d / "new.txt").write_text("new")
    real = shutil.move

    def move(src, dst):
        if src == str(dirs[0]):
            raise PermissionError("busy")
        return real(src, dst)
    monkeypatch.setattr(runner.shutil, "move", move)
    with pytest.raises(runner.NotRestored) as e:
        runner.put_back(folder, dirs)
    assert list(dirs[1].iterdir()) == [] and str(dirs[1]) not in str(e.value) and "busy" in str(e.value)
    for step in re.findall(r"^ *sudo (.+)$", str(e.value), re.M):
        subprocess.run(shlex.split(step), check=True)
    assert reports(world) == {"old.txt": "old"}


def test_a_crash_after_the_backup_puts_it_back_too(world):
    def run(spec, stdin=""):
        r = local(spec, stdin)
        if spec.argv[-1] == "apply":
            raise OSError("the log disk is full")
        return r
    result, text = execute(world, approved(world), run=run)
    assert result == "failed" and "old data is back" in text and "the log disk is full" in text and reports(world) == {"old.txt": "old"}


def test_a_changed_or_unmerged_script_is_refused(world):
    q = approved(world)
    f = world.rel / "ops/tasks/good_task.py"
    f.write_text(f.read_text() + "\n# changed\n")
    assert "differ from the merged code" in execute(world, q)[1]
    q = approved_after_commit(world)
    assert "changed after the go-ahead" in execute(world, q)[1]
    git(world.rel, "commit", "--allow-empty", "-qm", "not in master")
    with pytest.raises(runner.Refused, match="not a commit of master"):
        runner.script_facts(world.paths, "good_task", local)
    with pytest.raises(runner.Refused, match="not a task name"):
        runner.script_facts(world.paths, "../x", local)
    git(world.rel, "update-ref", "refs/remotes/origin/master", "HEAD")
    with pytest.raises(runner.Refused, match="must be merged"):
        runner.script_facts(world.paths, "no_such_task", local)


@pytest.mark.parametrize("extra", ["json.py", "ops/tasks/helper.py", "ops/tasks/numpy/__init__.py", "sitecustomize.py", "x.pth", "ops/stale.pyc",
                                   "ops/fast.cpython-313-x86_64-linux-gnu.so", "data/bars/old.py"])
def test_code_that_was_never_merged_is_refused(world, extra):
    """Python also loads files that git does not know or was told to ignore: they count as a difference too."""
    q = approved(world)
    (world.rel / ".git/info/exclude").write_text("data/bars/\n*.pyc\n")
    (world.rel / extra).parent.mkdir(parents=True, exist_ok=True)
    (world.rel / extra).write_text("")
    result, text = execute(world, q)
    assert result == "refused" and "never merged" in text and extra in text and reports(world) == {"old.txt": "old"}


@pytest.mark.parametrize("kind", ["link", "repository"])
def test_a_package_that_git_lists_only_by_name_is_refused(world, tmp_path, kind):
    """Git names a link to a folder, or a repository inside this one, without what is in it."""
    there = tmp_path / "elsewhere" if kind == "link" else world.rel / "ops/numpy"
    git(tmp_path, "init", "-q", str(there))
    (there / "__init__.py").write_text("")
    if kind == "link":
        (world.rel / "ops/numpy").symlink_to(there)
    with pytest.raises(runner.Refused, match="never merged: ops/numpy"):
        runner.script_facts(world.paths, "good_task", local)


def test_what_a_release_folder_always_has_is_no_difference(world):
    """release.sh links the shared data in, and Python leaves its caches: none of it is code of a task."""
    for name in (".env", ".env.bak-20261103", ".venv", ".tmp", "lake", "store", "logs", "probe_data", "data/bars", "deploy/local"):
        (world.rel / name).parent.mkdir(exist_ok=True)
        (world.rel / name).symlink_to(world.shared)
    for f in (".release.json", "data/NSE.json.gz", "ops/__pycache__/doctor.cpython-313.pyc"):
        (world.rel / f).parent.mkdir(parents=True, exist_ok=True)
        (world.rel / f).write_text("{}")
    assert execute(world, approved(world))[0] == "ok"


def test_the_source_runs_and_not_a_cache_of_it(world):
    """Python trusts a cache file that has the time and size of its source.  A task runs from its source, whatever lies in __pycache__."""
    import importlib.util
    import py_compile
    src = world.rel / "ops/tasks/good_task.py"
    old, at = src.read_text(), src.stat()
    src.write_text(old.replace('"new"', '"bad"'))
    os.utime(src, ns=(at.st_atime_ns, at.st_mtime_ns))
    py_compile.compile(str(src), cfile=importlib.util.cache_from_source(str(src)))
    src.write_text(old)
    os.utime(src, ns=(at.st_atime_ns, at.st_mtime_ns))
    assert execute(world, approved(world))[0] == "ok" and reports(world)["new.txt"] == "new"


def approved_after_commit(world):
    git(world.rel, "checkout", "--", ".")
    q = approved(world)
    f = world.rel / "ops/tasks/good_task.py"
    f.write_text(f.read_text() + "\n# merged since\n")
    git(world.rel, "commit", "-qam", "change")
    git(world.rel, "update-ref", "refs/remotes/origin/master", "HEAD")
    return q


@pytest.mark.parametrize("writes", [["lake/ticks"], ["store/live"], ["store"], ["store/reports/../live"], ["/etc"], ["store/signals/none"], ["store/signals/link"],
                                    ["store/signals", "store/signals/x"], ["store/reports", "store/reports"]])
def test_only_computed_data_can_be_written(world, writes):
    (world.shared / "store/signals/link").symlink_to(world.shared / "lake/ticks")
    with pytest.raises(runner.Refused):
        runner.targets(world.paths, writes)
    assert runner.targets(world.paths, ["store/signals/x"]) == (world.shared / "store/signals/x",)


@pytest.mark.parametrize("at,minutes,heavy,why", [
    (datetime(2026, 12, 30, 5, 0), 5, False, "market hours"), (datetime(2026, 12, 31, 3, 0), 25, False, "into market hours"), (datetime(2026, 12, 31, 3, 0), 15, False, None),
    (datetime(2026, 12, 30, 13, 30), 60, True, "signals-nightly"), (datetime(2026, 12, 30, 13, 30), 60, False, None),
    (datetime(2026, 12, 30, 19, 45), 420, True, None),
    (datetime(2026, 12, 30, 11, 0), 190, True, None), (datetime(2026, 12, 30, 11, 0), 200, True, "signals-nightly"),
    (datetime(2027, 1, 2, 19, 45), 60, True, "research-agent")])
def test_the_time_rules(at, minutes, heavy, why):
    got = runner.time_refusal(runner.Plan(("store/reports",), minutes, heavy, ""), at)
    assert (got is None) if why is None else (why in got)


def test_a_heavy_job_waits_and_then_gives_up(world):
    clock = Clock()
    busy = iter(["signal-repair is running"] * 5)
    assert execute(world, approved(world, "heavy_task"), clock, heavy_refusal=lambda now: next(busy, None))[0] == "ok" and clock() == NIGHT + timedelta(minutes=5)
    clock = Clock(NIGHT + timedelta(hours=1))
    result, text = execute(world, approved(world, "heavy_task", clock), clock, heavy_refusal=lambda now: "only 2 GB of memory")
    assert (result, text) == ("refused", "only 2 GB of memory") and clock() == NIGHT + timedelta(hours=1, minutes=30)


def test_a_backup_never_fills_the_disk(world):
    assert "less than 30 GB free" in execute(world, approved(world), free=lambda p: SimpleNamespace(free=20 * 1024 ** 3))[1]
    assert reports(world) == {"old.txt": "old"}


def test_two_jobs_never_run_at_once(world):
    import fcntl
    q = approved(world)
    with open(world.state / "runner.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert execute(world, q) == ("refused", "another task script is running")
    assert execute(world, q)[0] == "ok"                                                            # that refusal did not use up the go-ahead


def test_the_runner_needs_tradestones_yes_and_reports_a_crash(world):
    m = messages.Mailbox(world.state / "messages")
    q = m.write(VISION, TRADESTONE, REQUEST, now=NIGHT, session="s", task="T1", ticket="SCRUM-1")
    assert runner.main(world.paths, q["id"], None) == 2 and m.answer_to(q["id"]) is None
    q, alerts = approved(world), []

    def broken(paths_):
        raise OSError("disk")
    assert runner.main(world.paths, q["id"], lambda *a: alerts.append(a), run=local, clock=Clock(), heavy_refusal=None, free=broken) == 1
    assert "runner itself failed" in m.answer_to(q["id"])["body"]["text"] and len(alerts) == 1


def test_the_first_real_task_script(world):
    q = approved(world, "box_report")
    result, text = execute(world, q)
    new = next(v for k, v in reports(world).items() if k.startswith("box-"))
    assert result == "ok" and "GB free" in text and {"lake/ticks", "store/live"} <= set(json.loads(new)["folders_gb"])


# ---------------------------------------------------------------------------------------------------------------- the command
def fake_session(failed=False, crash=False):
    def make(paths, cfg, **kw):
        def run(preset):
            if crash:
                raise RuntimeError("boom")
            return {"id": "x", "start": NIGHT.isoformat(), "end": NIGHT.isoformat(), "failed": failed, "ended": "no plan" if failed else "", "verdicts": [], "turns": {},
                    "models": {}, "tokens": 0, "cost": 0.0}
        return SimpleNamespace(run=run)
    return make


def test_the_timer_is_off_until_the_owner_says_on(world):
    calls = []
    kw = {"alert": lambda t, **k: calls.append(t), "make": fake_session()}
    assert cli.timer(world.paths, Clock(), **kw) == 0 and calls == []
    (world.state / "ON").touch()
    cli.timer(world.paths, Clock(NIGHT + timedelta(minutes=30)), **kw)                             # not a slot
    assert calls == []
    cli.timer(world.paths, Clock(), **kw)
    cli.timer(world.paths, Clock(NIGHT + timedelta(minutes=2)), **kw)                              # the same slot again
    assert len(calls) == 1
    (world.state / "STOP").touch()
    cli.timer(world.paths, Clock(NIGHT + timedelta(days=1)), **kw)
    assert len(calls) == 1


def test_no_session_in_market_hours_even_by_hand(world):
    assert cli.session(world.paths, clock=Clock(datetime(2026, 12, 30, 6, 0)), alert=None, make=None) == 3


@pytest.mark.parametrize("how", [{"failed": True}, {"crash": True}])
def test_two_failed_sessions_switch_the_timer_off(world, how):
    said = []

    def alert(text, **k):
        said.append((text, k["priority"]))
    (world.state / "ON").touch()
    cli.session(world.paths, clock=Clock(), alert=alert, make=fake_session(**how))
    assert (world.state / "ON").exists()
    cli.session(world.paths, clock=Clock(), alert=alert, make=fake_session())                      # a good one in between starts the count again
    cli.session(world.paths, clock=Clock(), alert=alert, make=fake_session(**how))
    assert (world.state / "ON").exists()
    cli.session(world.paths, clock=Clock(), alert=alert, make=fake_session(**how))
    assert not (world.state / "ON").exists() and "timer is now OFF" in said[-1][0] and said[-1][1] == "high" and len(said) == 4


def test_the_trial_session_runs_the_harmless_task(world):
    clock = Clock()
    r = play(world, {(VISION, "work"): [{**REQUEST, "script": "box_report"}], (TRADESTONE, "work"): [{"kind": "go", "text": "ok"}, DONE],
                     (TRIBUNAL, "close"): verdicts()}, clock=clock, jobs=real_jobs(world, clock), preset=session.TRIAL)
    assert r.results == {"T1": "done"} and any(k.startswith("box-") for k in reports(world))
    assert messages.check(TRIBUNAL, session.TRIAL, "plan", limits={"dev": 3, "run": 3}) is None


def test_the_token_is_stored_for_root_only(world, capsys):
    good = "sk-ant-" + "oat01-made_up"
    for bad in ("hello", "sk-ant-" + "other", good + " x"):
        assert cli.token(world.paths, lambda q: bad) == 2
    assert cli.token(world.paths, lambda q: good) == 0
    p = world.paths.etc / "token.env"
    assert p.read_text() == f"CLAUDE_CODE_OAUTH_TOKEN={good}\n" and p.stat().st_mode & 0o777 == 0o600
    assert "sk-ant" not in capsys.readouterr().out


def test_an_api_key_is_never_taken_in_place_of_the_plan(world, capsys):
    assert cli.token(world.paths, lambda q: "sk-ant-" + "api03-made_up") == 2
    assert "billed apart from your plan" in capsys.readouterr().out and not (world.paths.etc / "token.env").exists()
    # What Claude Code 2.1.337 prints for each kind of sign-in.
    plan = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}
    token = {"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty"}
    key = {"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty", "apiKeySource": "ANTHROPIC_API_KEY"}
    assert turns.on_plan(json.dumps(plan)) and turns.on_plan(json.dumps(token))
    for d in (key, {**token, "apiKeySource": "apiKeyHelper"}, {**plan, "loggedIn": False}, {**token, "apiProvider": "bedrock"}, []):
        assert not turns.on_plan(json.dumps(d))
    assert not turns.on_plan("") and not turns.on_plan("not json")


def test_no_turn_carries_a_key_or_skips_the_plan_sign_in(world):
    for role in (VISION, TRADESTONE, TRIBUNAL, "scorer"):
        args = turns.argv(world.paths, role, turns.HAIKU, turns.SCORE_FORM)
        assert "--bare" not in args                    # bare mode only takes an API key
    for spec in (turns.vision_spec(world.paths, (), 1), turns.reader_spec(world.paths, (), 1)):
        assert not any("KEY" in k or "TOKEN" in k or k.startswith("ANTHROPIC") for k in spec.env)


def test_on_off_and_status(world, capsys):
    assert cli.main(["on"], world.paths) == 0 and (world.state / "ON").exists()
    assert cli.main(["off"], world.paths) == 0 and (world.state / "STOP").exists() and not (world.state / "ON").exists()
    assert cli.main(["status"], world.paths) == 0
    assert "timer: OFF" in (out := capsys.readouterr().out) and "used about 0% of the plan, limit 55%" in out
    assert cli.main(["nonsense"], world.paths) == 2 and cli.main(["run"], world.paths) == 2


# ------------------------------------------------------------------------------------------- the owner's own Tribunal (SCRUM-426)
def one_task(**kw):
    return {(TRIBUNAL, "plan"): [{"tasks": [task(**kw)], "text": "plan"}], (VISION, "work"): [DONE], (TRIBUNAL, "close"): verdicts()}


def test_the_results_of_a_session_go_into_the_task_list(world):
    r = play(world, one_task())
    text = (world.paths.chief_home / "TASKS.md").read_text()
    assert text.startswith("| S1 |") and f"Results of session {r.rec['id']}" in text and "SCRUM-101 task 1: done. seen" in text


def test_a_task_list_that_cannot_be_written_is_said_in_the_summary(world):
    (world.paths.chief_home / "TASKS.md").unlink()
    (world.paths.chief_home / "TASKS.md").mkdir()
    r = play(world, one_task())
    assert r.results == {"T1": "done"} and "results could not be written into the task list" in session.summary(r.rec)


def order(world, **kw):
    f = world.paths.chief_home / cli.ORDER
    f.write_text(json.dumps({"tickets": ["SCRUM-101"], "text": "the owner wants this today", **kw}))
    return f


def asked(world, clock=None, run=local, **kw):
    made, sent = [], []

    def make(paths, cfg, **k):
        made.append(k["asked"])
        return SimpleNamespace(run=lambda preset: {"failed": False, "start": "2026-12-30T12:00:00", "end": "2026-12-30T13:00:00", "ended": "",
                                                   "verdicts": [], "turns": {}, "models": {}, "tokens": 0, "cost": 0})
    code = cli.asked(world.paths, clock or Clock(datetime(2026, 12, 30, 12)), run=run, make=make,
                     alert=lambda *a, **k: sent.append(a[0]) or True, **kw)
    return SimpleNamespace(code=code, made=made, sent=sent)


def test_an_order_from_the_chat_starts_one_session_and_is_used_up(world):
    (world.state / "ON").touch()
    f = order(world)
    r = asked(world)
    assert r.code == 0 and r.made == [{"tickets": ("SCRUM-101",), "text": "the owner wants this today"}] and not f.exists()
    assert "you asked for" in r.sent[0] and "SCRUM-101" in r.sent[0]
    assert asked(world).made == []


def test_an_order_waits_for_the_market_the_switch_and_a_running_session(world):
    f = order(world)
    assert asked(world).made == [] and f.exists()                                       # the timer is off
    (world.state / "ON").touch()
    assert asked(world, Clock(datetime(2026, 12, 30, 5))).made == [] and f.exists()     # market hours
    assert asked(world, Clock(datetime(2026, 12, 30, 22, 40))).made == [] and f.exists()    # the scheduled session is close
    assert asked(world, Clock(NIGHT + timedelta(seconds=1))).made == [] and f.exists()     # the scheduled session starts in this minute
    with open(world.state / "session.lock", "w") as lock:
        cli.fcntl.flock(lock, cli.fcntl.LOCK_EX)
        assert asked(world).made == [] and f.exists()
    assert len(asked(world).made) == 1


@pytest.mark.parametrize("bad", [{"tickets": []}, {"tickets": ["rm -rf"]}, {"tickets": "SCRUM-1"}, {"tickets": [f"SCRUM-{i}" for i in range(1, 9)]},
                                 {"text": 5}, {"more": 1}])
def test_a_wrong_order_is_removed_and_the_owner_hears_of_it(world, bad):
    (world.state / "ON").touch()
    f = order(world, **bad)
    r = asked(world)
    assert r.made == [] and not f.exists() and "could not be started" in r.sent[0]


def test_no_more_than_so_many_orders_a_day(world):
    (world.state / "ON").touch()
    for i in range(rules.ASKED_A_DAY):
        order(world)
        assert len(asked(world).made) == 1
    f = order(world)
    r = asked(world)
    assert r.made == [] and not f.exists() and "could not be started" in r.sent[0]
    order(world)
    assert len(asked(world, Clock(datetime(2026, 12, 31, 12))).made) == 1


def test_an_order_that_cannot_be_removed_starts_nothing(world):
    """Else it would start a session every five minutes."""
    (world.state / "ON").touch()
    order(world)
    r = asked(world, run=lambda spec, stdin="": box.Result(1, "", "no", 0.1) if spec.argv[0].endswith("/rm") else local(spec, stdin))
    assert r.made == []


def test_what_the_owner_asked_for_does_not_count_towards_the_weekly_share(world):
    spent(world, 66, NIGHT - timedelta(hours=3))                                      # the sessions' share is used up
    assert play(world, one_task()).rec["ended"].startswith("the sessions have used")
    r = play(world, one_task(), asked={"tickets": ("SCRUM-101",), "text": "please"}, clock=Clock(datetime(2026, 12, 30, 12)))
    assert r.results == {"T1": "done"} and r.rec["asked"] and "does not count" in session.summary(r.rec)
    lines = [json.loads(x) for x in (world.state / "turns.jsonl").read_text().splitlines()]
    assert [x for x in lines if x.get("asked")] and all(x["counted"] > 0 for x in lines if x.get("asked"))
    assert session.week_cost(world.state / "turns.jsonl", rules.week_start(NIGHT, "Sat 17:00")) == pytest.approx(66)


def test_an_asked_session_does_only_what_was_asked_and_ends_before_the_next_slot(world):
    script = one_task(i=7)
    script[(TRIBUNAL, "plan")] *= 2
    r = play(world, script, asked={"tickets": ("SCRUM-101",), "text": "please"}, clock=Clock(datetime(2026, 12, 30, 21, 30)))
    assert r.results == {} and r.rec["failed"]
    assert "the owner's order" in r.agents.asked[0][3] and "SCRUM-101" in r.agents.asked[0][3]
    assert r.s.deadline == datetime(2026, 12, 30, 22, 50)


def test_the_plans_own_percentage_is_read(world):
    said = []

    def run(page):
        return lambda spec, stdin="": said.append(spec) or page
    assert turns.plan_week(world.paths, run(usage_page(91))) == 91
    assert said[0].user == "vis" and said[0].argv[:3] == (str(world.paths.lib / "claude"), "-p", "/usage")
    for page in (usage_page(91, "last-known usage"), box.Result(1, "", "boom", 1), box.Result(0, "[]", "", 1), box.Result(0, "no json", "", 1),
                 answer({}, result="Current week (all models): n/a")):
        assert turns.plan_week(world.paths, run(page)) is None


def test_the_summary_says_what_the_plan_itself_shows(world):
    r = play(world, one_task(), usage=[89, 91])
    assert r.rec["plan"] == [89, 91] and "Your plan's week, everything together: 91% used, 89% before this session." in session.summary(r.rec)
    r = play(world, one_task(), usage=[89])
    assert r.rec["plan"] is None and "everything together" not in session.summary(r.rec) and r.results == {"T1": "done"}
    assert play(world, one_task(), usage=[99, 1]).rec["plan"] is None                  # the week began anew in between


def past(world, n, cost, before, after, at=NIGHT - timedelta(days=1), **kw):
    with open(world.state / "sessions.jsonl", "a") as f:
        for i in range(n):
            rec = {"start": (at - timedelta(minutes=i)).isoformat(), "cost": cost, "plan": [before, after], "verdicts": []}
            f.write(json.dumps({**rec, **kw}) + "\n")


def test_a_weeks_worth_follows_the_plans_own_percentage(world):
    f = world.state / "sessions.jsonl"
    assert session.week_worth(f, NIGHT, 120) == 120
    past(world, 3, 4.5, 10, 13)                                                         # 9 points: too few, they are whole per cents
    assert session.week_worth(f, NIGHT, 120) == 120
    past(world, 3, 4.5, 10, 13)
    assert session.week_worth(f, NIGHT, 120) == pytest.approx(150)
    past(world, 9, 50, 10, 11, at=NIGHT - timedelta(days=20))                           # too old
    past(world, 9, 50, 10, 11, asked=True)                                              # the owner was chatting at the same time
    assert session.week_worth(f, NIGHT, 120) == pytest.approx(150)
    past(world, 9, 50, 10, 11, at=NIGHT.replace(hour=11) - timedelta(days=1))           # the afternoon session: the owner's chats are in it
    assert session.week_worth(f, NIGHT, 120) == pytest.approx(150)
    assert session.week_worth(f, NIGHT, 400) == 200 and session.week_worth(f, NIGHT, 50) == 100       # never far from the setting


def test_the_share_uses_the_measured_worth(world):
    past(world, 6, 4.5, 10, 13)
    spent(world, 70, NIGHT - timedelta(hours=3))
    cfg = rules.Config()
    assert cfg.week_worth == 120 and cfg.week_share == 55
    r = play(world, one_task(), cfg=cfg)                                                # 55% of 120 is 66, of the measured 150 it is 82
    assert r.results == {"T1": "done"} and r.rec["week"] == 47


def test_the_next_slot():
    assert rules.next_slot(datetime(2026, 12, 30, 12), ("19:45", "01:45")) == datetime(2026, 12, 30, 19, 45)
    assert rules.next_slot(datetime(2026, 12, 30, 20), ("19:45",)) == datetime(2026, 12, 31, 19, 45)
    assert rules.next_slot(datetime(2026, 12, 30, 20), ()) is None


def guard_says(tool):
    out = io.StringIO()
    assert login_guard.main(io.StringIO(json.dumps({"tool_name": tool})), out) == 0
    return json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] if out.getvalue() else ""


def test_the_login_may_use_jira_and_notion_and_no_other_connector():
    jira, git, app = "mcp__49175df2-fe7e__", "mcp__8f7175c7__", "mcp__ccd_"
    for tool in (jira + "createJiraIssue", jira + "transitionJiraIssue", jira + "searchJiraIssuesUsingJql", "mcp__0b97__notion-update-page",
                 "mcp__0b97__notion-get-comments", git + "pull_request_read", app + "turn__wrap_up", app + "pr__get_status", "Read", "Bash"):
        assert guard_says(tool) == "", tool
    for tool in (jira + "executeDestructive", "mcp__0b97__notion-delete-pages", git + "merge_pull_request", git + "pull_request_review_write",
                 git + "push_files", app + "pr__set_auto_merge", app + "session_mgmt__set_session_permission_mode", "mcp__terminal__run_in_terminal",
                 "mcp__c94b__send_message", "mcp__c94b__search_threads", "mcp__evil_ccd_turn__x", "mcp__x"):
        assert guard_says(tool) == "deny", tool


def test_the_login_guard_refuses_what_it_cannot_read():
    for text in ("", "[]", "{}", '{"tool_name": 5}'):
        out = io.StringIO()
        login_guard.main(io.StringIO(text), out)
        assert json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_the_hook_touches_no_other_account():
    """The managed settings are read by every user's Claude on the server."""
    d = json.loads((LOGIN / "managed.json").read_text())
    assert set(d) == {"hooks"}
    hook = d["hooks"]["PreToolUse"][0]
    assert hook["matcher"] == "mcp__.*" and hook["hooks"][0]["onFailure"] == "block"
    command = hook["hooks"][0]["command"].replace("/usr/local/lib/tribunal/login/guard.py", "/no/such/file")
    # this is not the tribunal account, so nothing runs
    assert subprocess.run(["sh", "-c", command], capture_output=True, input="{}", text=True).returncode == 0


# ------------------------------------------------------------------------------------------------------------------ the setup
def setup(tmp_path, *args, **env):
    fake = tmp_path / "root"
    prod = tmp_path / "prod"
    prod.mkdir(exist_ok=True)
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    e = {"PATH": os.environ["PATH"], "ETC": str(fake), "PROD": str(prod), "SVC_USER": me, "OPS_USER": me, "READER": "no-such-reader", "CLAUDE": "/usr/bin/true",
         "SETUP_NOW": "3 1945", "SYSTEMD_RUN": "/bin/sh", "SYS_PYTHON": sys.executable, **env}
    if "KEYS" not in env:                       # both are there on the server
        (tmp_path / "keys").write_text("ssh-ed25519 AAAA owner\n")
        (tmp_path / "TASKS.md").write_text("the list")
        e |= {"KEYS": str(tmp_path / "keys"), "OLD_LIST": str(tmp_path / "TASKS.md")}
    # useradd is the one step a test may not take: a stand-in earlier on PATH
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    (stub / "useradd").write_text(f"#!/bin/sh\necho \"$@\" >> {tmp_path}/useradd.log\n")
    (stub / "useradd").chmod(0o755)
    # and the login exists on the server but not on a CI runner: here it never does
    (stub / "id").write_text(f'#!/bin/sh\ncase " $* " in *" tribunal "*) exit 1;; esac\nexec {shutil.which("id")} "$@"\n')
    (stub / "id").chmod(0o755)
    e["PATH"] = f"{stub}:{e['PATH']}"
    return fake, subprocess.run(["bash", str(REPO / "deploy/tribunal/setup.sh"), *args], env=e, capture_output=True, text=True)


def test_setup_dry_run_apply_and_remove(tmp_path):
    fake, r = setup(tmp_path)
    assert r.returncode == 0 and "DRY RUN" in r.stdout and not fake.exists() and not (tmp_path / "useradd.log").exists()
    fake, r = setup(tmp_path, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    lib = fake / "usr/local/lib/tribunal"
    assert (lib / "livingtribunal/curfew.py").read_text() == (REPO / "ops/curfew.py").read_text() and (lib / "claude").exists()
    assert not (fake / "var/lib/tribunal/ON").exists() and (fake / "etc/tribunal/token.env").stat().st_mode & 0o777 == 0o600
    assert "nologin" in (tmp_path / "useradd.log").read_text()
    (fake / "etc/tribunal/config.json").write_text("mine")
    (fake / "etc/tribunal/token.env").write_text("token")
    assert setup(tmp_path, "--apply")[1].returncode == 0
    assert (fake / "etc/tribunal/config.json").read_text() == "mine" and (fake / "etc/tribunal/token.env").read_text() == "token"
    # the installed copy stands alone: it imports with the system's python, isolated, and finds its own curfew
    code = f"import sys; sys.path.insert(0, {str(lib)!r}); from livingtribunal import cli, runner; print(runner.curfew.__file__)"
    p = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, cwd=tmp_path)
    assert p.stdout.strip() == str(lib / "livingtribunal/curfew.py"), p.stderr
    assert setup(tmp_path, "--remove", "--apply")[1].returncode == 0
    assert not (lib / "livingtribunal").exists() and not (fake / "etc/cron.d/tribunal").exists() and (fake / "var/lib/tribunal/messages").is_dir()


@pytest.mark.parametrize("env,why", [({"SYSTEMD_RUN": "/no/such"}, "the sandbox needs it"), ({"SYS_PYTHON": "/no/such"}, "3.11 or newer")])
def test_setup_stops_without_what_the_sandbox_needs(tmp_path, env, why):
    fake, r = setup(tmp_path, "--apply", **env)
    assert r.returncode == 1 and why in r.stdout and not fake.exists()


def test_setup_makes_the_login_and_moves_the_task_list_once(tmp_path):
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    old = tmp_path / "root/home" / me
    old.mkdir(parents=True)
    (old / "TASKS.md").write_text("the list")
    (tmp_path / "keys").write_text("ssh-ed25519 AAAA owner\n")
    fake, r = setup(tmp_path, "--apply", KEYS=str(tmp_path / "keys"))
    assert r.returncode == 0, r.stdout + r.stderr
    home = fake / "home/tribunal"
    assert (home / "TASKS.md").read_text() == "the list" and (home / ".ssh/authorized_keys").read_text().startswith("ssh-ed25519")
    assert (home / ".ssh").stat().st_mode & 0o777 == 0o700 and "/bin/bash" in (tmp_path / "useradd.log").read_text()
    assert (home / ".claude/CLAUDE.md").read_text() == (LOGIN / "role.md").read_text()
    assert json.loads((fake / "etc/claude-code/managed-settings.d/tribunal.json").read_text())["hooks"]
    assert (fake / "usr/local/lib/tribunal/login/guard.py").exists() and (fake / "var/lib/tribunal/inbox/vision").is_dir()
    (home / "TASKS.md").write_text("newer")
    (home / ".ssh/authorized_keys").write_text("mine")
    assert setup(tmp_path, "--apply", KEYS=str(tmp_path / "keys"))[1].returncode == 0
    assert (home / "TASKS.md").read_text() == "newer" and (home / ".ssh/authorized_keys").read_text() == "mine"
    assert setup(tmp_path, "--remove", "--apply")[1].returncode == 0
    assert not (fake / "etc/claude-code/managed-settings.d/tribunal.json").exists() and (home / "TASKS.md").exists()


def test_setup_stops_without_a_key_or_a_task_list(tmp_path):
    fake, r = setup(tmp_path, "--apply", KEYS="/no/such/keys")
    assert r.returncode == 1 and "no SSH key" in r.stdout and not fake.exists()
    (tmp_path / "keys").write_text("ssh-ed25519 AAAA owner\n")
    fake, r = setup(tmp_path, "--apply", KEYS=str(tmp_path / "keys"))
    assert r.returncode == 1 and "no task list" in r.stdout and not fake.exists()


def test_setup_refuses_market_hours(tmp_path):
    fake, r = setup(tmp_path, "--apply", SETUP_NOW="3 0500")
    assert r.returncode == 1 and "market hours" in r.stdout and not fake.exists()
