"""The weekly research agent's harness (SCRUM-224), with a fake `claude` executable: what it is started with (only the research commands, the
caps, a clean environment), what it writes for a valid, an invalid and a missing answer, the wall-time kill, the refusals, and that the token
never lands in a file."""

import json
import os
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest

from research import agent, tools
from research.__main__ import main
from tests.unit.test_backtest_validation import CONFIG
from tests.unit.test_walk_forward import DAYS, market

FAKE_TOKEN = "sk-ant-oat01-FAKE-TOKEN-0123456789abcdef"
DATA_CHECK = agent.data_check                                    # the real one; the fixture stubs it for the runs that are about other things


@pytest.fixture(autouse=True)
def research_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")
    monkeypatch.setenv(agent.TOKEN, FAKE_TOKEN)
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "broker-secret-must-not-reach-the-agent")
    monkeypatch.setenv("JARVIS_SIGNAL_STORE", str(tmp_path / "store"))
    monkeypatch.setattr(agent, "data_check", lambda *a, **k: {"ok": True, "detail": None, "best": None, "range": "", "store": ""})


def fake_claude(tmp_path, result: str = "", subtype: str = "success", hang: bool = False, leak: bool = True) -> Path:
    """An executable that records how it was started (argv, cwd, the environment's names, stdin) and prints a CLI-shaped JSON result."""
    rec = tmp_path / "fake-seen.json"
    body = f"""
        import json, os, subprocess, sys, time
        prompt = sys.stdin.read()
        seen = {{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": sorted(os.environ), "run": os.environ.get("JARVIS_AGENT_RUN"),
                 "prompt": prompt, "token_ok": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") == {FAKE_TOKEN!r},
                 "cli_env": {{k: os.environ.get(k) for k in ("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", "BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS")}}}}
        # the research tools are reachable from the agent's folder, with its run id
        r = subprocess.run([sys.executable, "-m", "research", "trials", "--last", "1"], capture_output=True, text=True)
        seen["tools_rc"], seen["tools_out"] = r.returncode, r.stdout[:200]
        if {hang!r}:
            child = subprocess.Popen(["sleep", "300"])
            seen["child"] = child.pid
        open({str(rec)!r}, "w").write(json.dumps(seen))
        if {hang!r}:
            time.sleep(300)
        leak = ("token " + os.environ["CLAUDE_CODE_OAUTH_TOKEN"]) if {leak!r} else ""
        print(leak, file=sys.stderr)
        print(json.dumps({{"type": "result", "subtype": {subtype!r}, "is_error": False, "num_turns": 7, "duration_ms": 1234,
                          "total_cost_usd": 0.42, "session_id": "s1", "usage": {{"input_tokens": 1000, "output_tokens": 200}},
                          "result": {result!r} + leak}}))
    """
    exe = tmp_path / "claude"
    exe.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    exe.chmod(0o755)
    return exe


def logged_backtest(tmp_path, capsys) -> dict:
    lake, store = market(tmp_path)
    rc = main(["backtest", "--config", json.dumps(CONFIG), "--lake", str(lake), "--store", str(store), "--from", str(DAYS[0]),
               "--to", str(DAYS[-1]), "--baseline", "0"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    return out


def answer(tid, net, **over) -> str:
    p = {"title": "edge", "hypothesis": "the market rises after the signal", "config": CONFIG,
         "evidence": [{"trial_id": tid, "metrics": {"net": net}}], "risks": "a regime change", **over}
    rec = {"run_id": "whatever", "summary": "tested one idea", "proposals": [p], "rejected": [{"idea": "noise", "why": "no IC"}],
           "next": "try options"}
    return "I tested the idea.\n\n```json\n" + json.dumps(rec, indent=1) + "\n```\n"


def files_text(root: Path) -> str:
    return "".join(p.read_text(errors="replace") for p in root.rglob("*") if p.is_file())


def agent_run(capsys, exe, *extra) -> tuple:
    rc = main(["agent-run", "--claude", str(exe), "--run", "2026-12-05", *extra])
    return rc, capsys.readouterr().out


# ---------------------------------------------------------------------------------------------- the three outcomes
def test_a_valid_answer_is_written_with_the_harness_verdict_and_journalled(tmp_path, capsys):
    bt = logged_backtest(tmp_path, capsys)
    exe = fake_claude(tmp_path, answer(bt["trial_id"], bt["summary"]["net"]))
    rc, line = agent_run(capsys, exe)
    assert rc == 0 and "run 2026-12-05 done: valid, 1 proposals (0 promotable), 7 turns" in line

    folder = tmp_path / "research" / "runs" / "2026-12-05"
    rec = json.loads((folder / "recommendation.json").read_text())
    assert rec["run_id"] == "2026-12-05" and rec["harness"]["valid"]                  # the harness, not the agent, sets the run id
    assert rec["harness"]["proposals"][0]["promotable"] is False                       # no walk-forward cited: not promotable
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["outcome"] == "valid" and meta["num_turns"] == 7 and meta["tokens"]["input_tokens"] == 1000 and meta["total_cost_usd"] == 0.42
    md = (folder / "recommendation.md").read_text()
    assert "## 1. edge" in md and "Promotable (from the trial log): **no**" in md and "## Rejected ideas" in md
    journal = tools.journal_path().read_text()
    assert "## Run 2026-12-05" in journal and "next: try options" in journal
    out = main(["trials", "--last", "1"]) or json.loads(capsys.readouterr().out)
    assert "## Run 2026-12-05" in out["journal"]                                      # the next run reads it with `trials`

    seen = json.loads((tmp_path / "fake-seen.json").read_text())
    assert seen["cwd"] == str(folder) and seen["run"] == "2026-12-05" and seen["token_ok"]
    assert seen["cli_env"] == agent.CLI_ENV                                            # the child gets them too, not only through settings.json
    assert seen["tools_rc"] == 0 and '"total_in_log": 1' in seen["tools_out"]
    assert "UPSTOX_ACCESS_TOKEN" not in seen["env"] and "JARVIS_RESEARCH_FORCE" not in seen["env"]   # no broker secret; the guard stays on
    assert "2026-12-05" in seen["prompt"] and "test set" in seen["prompt"] and '"noise_band"' in seen["prompt"]
    assert "{{" not in seen["prompt"] and "No option selling" in seen["prompt"]


def test_an_answer_whose_numbers_are_not_in_the_log_is_rejected(tmp_path, capsys):
    bt = logged_backtest(tmp_path, capsys)
    exe = fake_claude(tmp_path, answer(bt["trial_id"], bt["summary"]["net"] * 3 + 1000))
    rc, line = agent_run(capsys, exe)
    assert rc == 1 and "done: invalid" in line
    folder = tmp_path / "research" / "runs" / "2026-12-05"
    assert not json.loads((folder / "recommendation.json").read_text())["harness"]["valid"]
    assert "Rejected by the harness" in (folder / "recommendation.md").read_text()
    assert "the harness rejected the answer" in tools.journal_path().read_text()


def test_no_answer_at_the_turn_cap(tmp_path, capsys):
    exe = fake_claude(tmp_path, "still working", subtype="error_max_turns")
    rc, line = agent_run(capsys, exe, "--max-turns", "5")
    assert rc == 1 and "done: no-recommendation" in line and "turn cap (5)" in line
    seen = json.loads((tmp_path / "fake-seen.json").read_text())
    i = seen["argv"].index("--max-turns")
    assert seen["argv"][i + 1] == "5"
    assert not (tmp_path / "research" / "runs" / "2026-12-05" / "recommendation.json").exists()
    assert "no recommendation" in tools.journal_path().read_text()


def test_an_invalid_answer_says_why_in_the_cron_line_and_the_journal(tmp_path, capsys):
    """SCRUM-319: the weekly job exited 1 and neither its log line nor the journal said which check failed."""
    bt = logged_backtest(tmp_path, capsys)
    exe = fake_claude(tmp_path, answer(bt["trial_id"], bt["summary"]["net"] * 3 + 1000))
    rc, line = agent_run(capsys, exe)
    assert rc == 1 and "done: invalid" in line
    assert "; 1 validation error(s): proposal 1" in line and f"trial {bt['trial_id']}: quotes net" in line
    meta = json.loads((tmp_path / "research" / "runs" / "2026-12-05" / "meta.json").read_text())
    assert meta["detail"].startswith("1 validation error(s): ")


def test_no_answer_block_says_how_many_messages_had_none(tmp_path, capsys):
    exe = fake_claude(tmp_path, "I looked at the data and found nothing worth recommending.")
    rc, line = agent_run(capsys, exe)
    assert rc == 1 and "done: no-recommendation" in line
    assert 'none of the agent\'s 1 distinct text message(s) held a fenced json block with "proposals"' in line
    assert "held a fenced json block" in tools.journal_path().read_text()


def test_invalid_detail_is_short_and_counts_the_rest():
    errs = [f"proposal {i}: " + "x" * 300 for i in range(1, 6)]
    d = agent.invalid_detail(errs)
    assert d.startswith("5 validation error(s): proposal 1: ") and d.endswith(" (+2 more)") and d.count("...") == 3 and len(d) < 600
    assert agent.invalid_detail(["one"]) == "1 validation error(s): one"


def test_a_hanging_agent_is_killed_with_its_children_at_the_wall_time_cap(tmp_path, capsys):
    exe = fake_claude(tmp_path, hang=True)
    rc, line = agent_run(capsys, exe, "--max-minutes", "0.05")                       # 3 seconds
    assert rc == 3 and "done: timeout" in line
    meta = json.loads((tmp_path / "research" / "runs" / "2026-12-05" / "meta.json").read_text())
    assert meta["outcome"] == "timeout" and meta["duration_s"] < 30
    child = json.loads((tmp_path / "fake-seen.json").read_text())["child"]
    status = Path(f"/proc/{child}/status")
    assert not status.exists() or "\nState:\tZ" in status.read_text()                 # the whole process group went


def test_the_token_never_lands_in_a_file(tmp_path, capsys):
    bt = logged_backtest(tmp_path, capsys)
    exe = fake_claude(tmp_path, answer(bt["trial_id"], bt["summary"]["net"], summary_extra=FAKE_TOKEN), leak=True)
    rc, line = agent_run(capsys, exe)
    assert rc == 0
    text = files_text(tmp_path / "research")
    assert FAKE_TOKEN not in text and FAKE_TOKEN not in line and "[redacted]" in text


# ---------------------------------------------------------------------------------------------- how it is started
def test_the_agent_is_started_with_only_the_research_commands():
    s = json.loads(agent.SETTINGS.read_text())["permissions"]
    assert s["allow"] == ["Bash(python -m research *)"] and s["defaultMode"] == "dontAsk"
    assert {"Read", "Write", "Edit", "WebFetch", "WebSearch"} <= set(s["deny"]) and any("agent-run" in d for d in s["deny"])
    cmd = agent.command("claude", 60)
    assert cmd[:2] == ["claude", "-p"] and "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    for flag, value in (("--permission-mode", "dontAsk"), ("--allowedTools", "Bash(python -m research *)"), ("--max-turns", "60"),
                        ("--output-format", "stream-json"), ("--settings", str(agent.SETTINGS))):
        assert cmd[cmd.index(flag) + 1] == value
    assert "--verbose" in cmd                                                        # stream-json in print mode needs it
    assert "Bash" not in cmd[cmd.index("--disallowedTools") + 1].split(",")
    env = json.loads(agent.SETTINGS.read_text())["env"]                              # no background tasks, a long shell timeout (SCRUM-249)
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1" and int(env["BASH_DEFAULT_TIMEOUT_MS"]) >= 30 * 60_000
    assert {k: env[k] for k in agent.CLI_ENV} == agent.CLI_ENV


def test_the_cron_line_is_weekly_on_saturday_before_any_session():
    line = next(x for x in Path(tools.REPO / "deploy" / "crontab").read_text().splitlines() if "run research-agent" in x)
    minute, hour, _, _, dow = line.split()[:5]
    assert dow == "6" and (int(hour), int(minute)) == (20, 10)
    assert "python -m research agent-run" in line and "logs/research-agent.log" in line


# ---------------------------------------------------------------------------------------------- refusals
def test_refusals(tmp_path, capsys, monkeypatch):
    exe = fake_claude(tmp_path)
    monkeypatch.delenv(agent.TOKEN)
    rc, line = agent_run(capsys, exe)
    assert rc == 2 and "claude setup-token" in line

    env = tmp_path / ".env"                                                          # the token is read from .env, nothing else from it is
    env.write_text(f"{agent.TOKEN}={FAKE_TOKEN}\nOTHER=1\n")
    from data_layer import lake
    monkeypatch.setattr(lake, "ENV_FILE", env)
    assert agent.token() == FAKE_TOKEN and "OTHER" not in os.environ

    monkeypatch.delenv("JARVIS_RESEARCH_FORCE")
    monkeypatch.setattr(tools, "_now", lambda: datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc))          # Monday, in the session
    rc, line = agent_run(capsys, exe)
    assert rc == 2 and "market session" in line
    monkeypatch.setattr(tools, "_now", lambda: datetime(2026, 12, 7, 3, 20, tzinfo=timezone.utc))         # 20 minutes before it
    rc, line = agent_run(capsys, exe)
    assert rc == 2 and "before the next market session" in line
    assert not (tmp_path / "fake-seen.json").exists()                                                       # nothing was started

    rc, line = agent_run(capsys, tmp_path / "no-such-claude")
    assert rc == 2                                                                                          # still 03:20 Monday
    monkeypatch.setattr(tools, "_now", lambda: datetime(2026, 12, 5, 4, 10, tzinfo=timezone.utc))         # Saturday 04:10
    rc, line = agent_run(capsys, tmp_path / "no-such-claude")
    assert rc == 3 and "not found" in line


def cron_path(tmp_path) -> str:
    """A PATH like cron's: git (the run records the commit) and nothing else, so no `claude` the machine happens to have is found."""
    import shutil
    bin_ = tmp_path / "cron-bin"
    bin_.mkdir(exist_ok=True)
    if shutil.which("git") and not (bin_ / "git").exists():
        (bin_ / "git").symlink_to(shutil.which("git"))
    return str(bin_)


def test_claude_in_the_installers_folder_is_found_when_crons_path_lacks_it(tmp_path, capsys, monkeypatch):
    """5 Dec 2026 (VPS): Claude Code is ~/.local/bin/claude, which is not on cron's PATH, so the Saturday job would have ended "'claude' not
    found" even with the token (SCRUM-248)."""
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    fake_claude(tmp_path).rename(home / ".local" / "bin" / "claude")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", cron_path(tmp_path))
    rc, line = agent_run(capsys, "claude")                                                                  # the name, as the crontab runs it
    assert "not found" not in line and (tmp_path / "fake-seen.json").exists()                              # the fake was started
    assert agent.find_claude("claude") == str(home / ".local" / "bin" / "claude")
    assert main(["agent-run", "--print-prompt"]) == 0 and capsys.readouterr().out.startswith(str(home / ".local" / "bin" / "claude") + " -p")
    assert agent.find_claude(str(tmp_path / "given")) == str(tmp_path / "given")                           # a path is used as given


def test_no_claude_anywhere_is_recorded_with_where_it_looked(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.setenv("PATH", cron_path(tmp_path))
    assert agent.find_claude("claude") is None
    rc, line = agent_run(capsys, "claude")
    assert rc == 3 and "not found" in line and "JARVIS_CLAUDE_BIN" in line and ".local/bin" in line


def test_the_wall_time_cap_stops_before_monday(monkeypatch):
    sat = datetime(2026, 12, 5, 4, 10, tzinfo=timezone.utc)
    assert agent.minutes_until_session(sat) == pytest.approx((2 * 24 - 0.5) * 60)
    assert agent.minutes_until_session(datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc)) == pytest.approx(40)
    assert agent.minutes_until_session(datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)) == pytest.approx(16 * 60 + 40)


def test_one_run_at_a_time_and_run_ids_do_not_collide(tmp_path, capsys, monkeypatch):
    import fcntl
    rdir = tools.research_dir()
    rdir.mkdir(parents=True)
    with open(rdir / "agent.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        rc, line = agent_run(capsys, fake_claude(tmp_path))
        assert rc == 2 and "another agent run" in line
    now = datetime(2026, 12, 5, 4, 10, tzinfo=timezone.utc)
    assert agent.new_run_id(now) == "2026-12-05"
    (rdir / "runs" / "2026-12-05").mkdir(parents=True)
    assert agent.new_run_id(now) == "2026-12-05-2"


def test_extract_takes_the_last_json_block():
    assert agent.extract('```json\n{"a": 1}\n```\ntext\n```json\n{"b": 2}\n```') == {"b": 2}
    assert agent.extract('{"c": 3}') == {"c": 3}
    assert agent.extract("```json\nnot json\n```") is None and agent.extract("") is None


# ---------------------------------------------------------------------------------------------- the stream (SCRUM-249)
def stream_claude(tmp_path, events: list, hang_after: bool = False) -> Path:
    """An executable that prints CLI-shaped stream-json events, one per line (then, with hang_after, waits to be killed)."""
    (tmp_path / "events.json").write_text(json.dumps(events))
    body = f"""
        import json, sys, time
        sys.stdin.read()
        for e in json.load(open({str(tmp_path / "events.json")!r})):
            print(json.dumps(e), flush=True)
        if {hang_after!r}:
            time.sleep(300)
    """
    exe = tmp_path / "claude"
    exe.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    exe.chmod(0o755)
    return exe


def assistant(*texts, tool: str | None = None) -> dict:
    content = [{"type": "text", "text": t} for t in texts] + ([{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": tool}}]
                                                             if tool else [])
    return {"type": "assistant", "message": {"role": "assistant", "content": content}}


def result(text, turns, ms, cost, tokens) -> dict:
    return {"type": "result", "subtype": "success", "is_error": False, "num_turns": turns, "duration_ms": ms, "total_cost_usd": cost,
            "session_id": "s1", "usage": {"input_tokens": tokens, "output_tokens": tokens // 10}, "result": text}


def test_the_answer_in_an_earlier_message_survives_a_recap_after_a_background_task(tmp_path, capsys):
    """5 Dec 2026 (VPS): the agent answered, a background task it had started was killed on its timeout, the CLI woke it for one more turn,
    and that turn's recap was the only result read: "no-recommendation", "1 turn, 8 s" for a 16-minute run, and the answer lost."""
    bt = logged_backtest(tmp_path, capsys)
    ans = answer(bt["trial_id"], bt["summary"]["net"])
    events = [{"type": "system", "subtype": "init", "session_id": "s1"},
              assistant("Let me look at the trial log.", tool="python -m research trials --last 50"),
              {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                                                        "content": '```json\n{"proposals": "a tool printed this"}\n```'}]}},
              assistant(ans),
              result(ans, 30, 950_000, 1.20, 90_000),
              assistant("That background task was killed on timeout; my answer above stands."),
              result("That background task was killed on timeout; my answer above stands.", 1, 8_401, 1.33, 2)]
    rc, line = agent_run(capsys, stream_claude(tmp_path, events))
    assert rc == 0 and "done: valid, 1 proposals" in line and "31 turns" in line

    folder = tmp_path / "research" / "runs" / "2026-12-05"
    rec = json.loads((folder / "recommendation.json").read_text())
    assert rec["harness"]["valid"] and rec["proposals"][0]["title"] == "edge"         # the agent's answer, not the tool's output
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["num_turns"] == 31 and meta["cli_duration_ms"] == 958_401 and meta["results"] == 2
    assert meta["tokens"]["input_tokens"] == 90_002 and meta["tokens"]["output_tokens"] == 9_000
    assert meta["total_cost_usd"] == 1.33                                              # the session's running total: the last, not a sum
    lines = (folder / "transcript.jsonl").read_text().splitlines()
    assert [json.loads(x)["type"] for x in lines] == [e["type"] for e in events]       # every event kept for auditing
    assert json.loads((folder / "claude.json").read_text())["num_turns"] == 1          # the CLI's last result, as printed


def test_the_token_is_redacted_from_the_transcript(tmp_path, capsys):
    leak = f"token {FAKE_TOKEN} seen in the environment"
    events = [assistant(leak, tool=f"echo {FAKE_TOKEN}"),
              {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": FAKE_TOKEN}]}},
              result(leak, 2, 1000, 0.1, 10)]
    rc, line = agent_run(capsys, stream_claude(tmp_path, events))
    assert rc == 1 and "no-recommendation" in line
    folder = tmp_path / "research" / "runs" / "2026-12-05"
    text = files_text(tmp_path / "research")
    assert FAKE_TOKEN not in text and "[redacted]" in (folder / "transcript.jsonl").read_text()


def test_an_answer_given_before_the_wall_time_cap_is_kept(tmp_path, capsys):
    bt = logged_backtest(tmp_path, capsys)
    ans = answer(bt["trial_id"], bt["summary"]["net"])
    rc, _ = agent_run(capsys, stream_claude(tmp_path, [assistant(ans)], hang_after=True), "--max-minutes", "0.05")
    meta = json.loads((tmp_path / "research" / "runs" / "2026-12-05" / "meta.json").read_text())
    assert rc == 0 and meta["outcome"] == "valid" and "killed after" in meta["detail"]


def test_the_answer_is_the_last_block_of_the_right_kind():
    weekly = '```json\n{"proposals": [], "summary": "x"}\n```'
    events = [assistant(weekly), assistant('Example config:\n```json\n{"signal": "skew"}\n```')]
    assert agent.answer_of(events, "proposals") == {"proposals": [], "summary": "x"}  # a later, other JSON block is not the answer
    assert agent.answer_of(events[1:], "proposals") == {"signal": "skew"}             # with none of the right kind, the last block
    assert agent.answer_of([], "proposals") is None
    assert agent.read_stream('{"type": "result", "result": "a"}') == [{"type": "result", "result": "a"}]   # the older single object
    assert agent.read_stream('not json\n{"type": "x"}\n\n[1]') == [{"type": "x"}]
    assert agent.totals([]) == {}


# ---------------------------------------------------------------------------------------------- nothing to research (SCRUM-250)
def signal_history(store: Path, days: list, sid: str = "noise_band", underlying: str = "NIFTY") -> None:
    """A signal with a day folder for each of `days` (one small file, hard-linked: only listings and one schema are ever read)."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    one = store / "one.parquet"
    one.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"ts": [1], "known_at": [1], "signal_value": [0.5]}), one)
    for d in days:
        f = store / "signals" / sid / "v1" / f"underlying={underlying}" / f"date={d}" / "part.parquet"
        f.parent.mkdir(parents=True, exist_ok=True)
        os.link(one, f)


def weekdays_between(d0, d1) -> list:
    from datetime import timedelta
    out, d = [], d0
    while d <= d1:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_an_empty_store_is_refused_before_claude_starts_and_recorded(tmp_path, capsys, monkeypatch):
    """5 Dec 2026 (VPS): Track 1 had no signal day at all (the history backfill had never run), and the agent spent 16 minutes finding out."""
    monkeypatch.setattr(agent, "data_check", DATA_CHECK)
    exe = fake_claude(tmp_path)
    rc, line = agent_run(capsys, exe)
    assert rc == 2 and "no data to research" in line and "backfill status" in line and "--allow-thin-data" in line
    assert not (tmp_path / "fake-seen.json").exists()                                       # Claude was never started
    meta = json.loads((tmp_path / "research" / "runs" / "2026-12-05" / "meta.json").read_text())
    assert meta["outcome"] == "no-data" and meta["exit_code"] == 2 and "backfill status" in meta["detail"]
    assert "## Run 2026-12-05" in tools.journal_path().read_text() and "no-data" in tools.journal_path().read_text()

    rc, line = agent_run(capsys, exe, "--allow-thin-data")                                  # a deliberate run on little data
    assert rc == 1 and "no-recommendation" in line and (tmp_path / "fake-seen.json").exists()   # started (the fake gives no answer)


def test_a_store_with_one_walk_forward_window_of_history_runs(tmp_path, capsys, monkeypatch):
    from datetime import date
    monkeypatch.setattr(agent, "data_check", DATA_CHECK)
    signal_history(tmp_path / "store", weekdays_between(date(2024, 1, 1), date(2024, 12, 31))[:200])   # nine months: not enough
    chk = agent.data_check(["NIFTY"])
    assert not chk["ok"] and chk["best"]["signal"] == "noise_band" and chk["best"]["days"] == 200 and "at most 200 days" in chk["detail"]
    signal_history(tmp_path / "store", weekdays_between(date(2025, 1, 1), date(2025, 9, 30)))       # now 21 months
    chk = agent.data_check(["NIFTY"])
    assert chk["ok"] and chk["best"]["windows"] >= 1 and chk["detail"] is None
    rc, line = agent_run(capsys, fake_claude(tmp_path))
    assert rc == 1 and "no-recommendation" in line and (tmp_path / "fake-seen.json").exists()     # it started (and the fake gave no answer)


def test_the_check_reads_folder_listings_only(tmp_path, monkeypatch):
    import time
    from datetime import date
    import pyarrow.parquet as pq
    signal_history(tmp_path / "store", weekdays_between(date(2024, 1, 1), date(2026, 5, 29)))
    for sid in ("skew", "gex", "vrp"):
        signal_history(tmp_path / "store", weekdays_between(date(2024, 1, 1), date(2026, 5, 29)), sid=sid)
    opened = []
    monkeypatch.setattr(pq, "read_table", lambda *a, **k: opened.append(a) or None)
    monkeypatch.setattr(pq, "ParquetFile", lambda *a, **k: opened.append(a) or None)
    t0 = time.monotonic()
    chk = DATA_CHECK(["NIFTY", "BANKNIFTY"])
    assert chk["ok"] and not opened and time.monotonic() - t0 < 5


def test_the_agents_commands_get_the_store_as_an_absolute_path(tmp_path, monkeypatch):
    """The commands run in the run's own folder, where the tools' relative default ("store") would find nothing."""
    monkeypatch.delenv("JARVIS_SIGNAL_STORE")
    monkeypatch.chdir(tmp_path)
    env = agent.child_env("r1", FAKE_TOKEN)
    assert env["JARVIS_SIGNAL_STORE"] == str(tmp_path / "store") and Path(env["JARVIS_LAKE"]).is_absolute()


def test_a_campaign_on_an_empty_store_is_refused_too(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(agent, "data_check", DATA_CHECK)
    exe = fake_claude(tmp_path)
    rc = main(["campaign", "--claude", str(exe), "--iterations", "1"])
    assert rc == 2 and "no data to research" in capsys.readouterr().out and not (tmp_path / "fake-seen.json").exists()


def test_the_data_check_uses_the_coverage_reports_eligible_days(tmp_path, monkeypatch):
    """SCRUM-296: one definition of the days a signal can have, in the coverage report and in the agent's data check."""
    from datetime import date
    from signals import eligibility
    monkeypatch.setattr(agent, "data_check", DATA_CHECK)
    signal_history(tmp_path / "store", weekdays_between(date(2024, 1, 1), date(2025, 12, 31)), sid="basket_fair_value")  # would be best
    signal_history(tmp_path / "store", weekdays_between(date(2024, 9, 2), date(2025, 12, 31)), sid="skew")
    chk = agent.data_check(["NIFTY"])
    assert chk["best"]["signal"] == "skew"                                    # the basket's days before the index weights do not count
    assert chk["eligible"]["basket_fair_value"] == "2026-11-16" and chk["eligible"]["skew"] == str(eligibility.eligible_from("skew"))
    assert all(eligibility.eligible_from(s) > date.fromisoformat(chk["range"].split(" to ")[1]) for s in chk["not_available"])


# ---------------------------------------------------------------------------------------------- SCRUM-343: longer runs, a cost cap, one retry after a usage limit
def test_the_weekly_run_has_150_turns_360_minutes_and_a_usd_5_cap():
    w = agent.MODES["weekly"]
    assert (w["max_turns"], w["max_minutes"], w["max_cost_usd"]) == (150, 360, 5.0)
    cmd = agent.command("claude", 150, 5.0)
    assert cmd[cmd.index("--max-budget-usd") + 1] == "5" and cmd[cmd.index("--max-turns") + 1] == "150"
    assert "--max-budget-usd" not in agent.command("claude", 40)                  # a campaign iteration keeps its own caps


def test_a_run_stopped_by_the_cost_cap_says_so(tmp_path, capsys):
    rc, line = agent_run(capsys, fake_claude(tmp_path, result="ran out of budget", subtype="error_max_budget_usd", leak=False))
    meta = json.loads((tools.research_dir() / "runs" / "2026-12-05" / "meta.json").read_text())
    assert rc == 1 and meta["stopped"] == "cost cap" and meta["outcome"] == "no-recommendation"
    assert meta["detail"] == "the cost cap (USD 5) was reached before an answer"
    seen = json.loads((tmp_path / "fake-seen.json").read_text())
    assert seen["argv"][seen["argv"].index("--max-budget-usd") + 1] == "5"


def limited_then_valid(tmp_path, reset_epoch: int, good: str) -> Path:
    """A fake CLI that stops on the usage limit the first time it is started and answers the second time."""
    count = tmp_path / "starts"
    body = f"""
        import json, os, sys
        sys.stdin.read()
        n = int(open({str(count)!r}).read()) + 1 if os.path.exists({str(count)!r}) else 1
        open({str(count)!r}, "w").write(str(n))
        if n == 1:
            print(json.dumps({{"type": "result", "subtype": "success", "is_error": True, "num_turns": 0, "duration_ms": 900,
                              "result": "Claude AI usage limit reached|{reset_epoch}"}}))
            sys.exit(1)
        print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 9, "duration_ms": 5000,
                          "total_cost_usd": 1.2, "session_id": "s2", "result": {good!r}}}))
    """
    exe = tmp_path / "claude"
    exe.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    exe.chmod(0o755)
    return exe


def test_a_run_stopped_by_the_usage_limit_is_retried_once_after_it_resets(tmp_path, capsys, monkeypatch):
    out = logged_backtest(tmp_path, capsys)
    now = datetime(2026, 12, 12, 20, 10, tzinfo=timezone.utc)                         # Saturday, the cron time
    monkeypatch.setattr(tools, "_now", lambda: now)
    reset = datetime(2026, 12, 12, 23, 0, tzinfo=timezone.utc)
    exe = limited_then_valid(tmp_path, int(reset.timestamp()), answer(out["trial_id"], out["summary"]["net"]))
    slept = []
    monkeypatch.setattr(agent._time, "sleep", lambda s: slept.append(s))
    rc = main(["agent-run", "--claude", str(exe)])
    capsys.readouterr()
    assert slept == [(reset - now).total_seconds() + 120]                              # until the reset, plus two minutes
    first = json.loads((tools.research_dir() / "runs" / "2026-12-12" / "meta.json").read_text())
    second = json.loads((tools.research_dir() / "runs" / "2026-12-12-2" / "meta.json").read_text())
    assert first["outcome"] == "limited" and first["retry"]["retry"] and first["retry"]["run_id"] == "2026-12-12-2"
    assert second["outcome"] == "valid" and second["previous_attempt"] == {"run_id": "2026-12-12", "outcome": "limited",
                                                                          "reset_at": "2026-12-12T23:00:00+00:00"}
    assert rc == 0 and first["retry"]["outcome"] == "valid"


def test_a_reset_inside_the_weekday_curfew_is_not_retried():
    meta = {"outcome": "limited", "reset_at": "2026-12-14T05:00:00+00:00"}           # Monday 10:30 IST
    plan = agent.retry_plan(meta, datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc))
    assert not plan["retry"] and "curfew" in plan["why"]
    far = agent.retry_plan({"reset_at": "2026-12-13T09:00:00+00:00"}, datetime(2026, 12, 12, 20, 10, tzinfo=timezone.utc))
    assert not far["retry"] and "more than" in far["why"]
    sunday = agent.retry_plan({"reset_at": "2026-12-13T05:00:00+00:00"}, datetime(2026, 12, 13, 2, 0, tzinfo=timezone.utc))
    assert sunday["retry"] and sunday["wait_s"] == 3 * 3600 + 120                    # Sunday morning is no curfew
