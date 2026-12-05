"""Forward tests of tick-era strategies (SCRUM-240): registration freezes the settings (a change starts a new clock), each evening's record runs
only the sessions after registration, and the gate (net > 0, enough trades, no constraint breach, better than random entries on the same sessions)
is judged on the planned sessions alone and logged as kind "test"; the agent cannot start one."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from backtester import spec, walkforward
from research import agent, forward, tools
from research.__main__ import main
from tests.unit.test_backtest_validation import CONFIG, path_with_edge
from tests.unit.test_backtester import make_signal
from tests.unit.test_research_agent import research_env  # noqa: F401  (the fixture)
from tests.unit.test_walk_forward import reversed_edge, weekdays, write_lake

DAYS = weekdays(date(2026, 10, 1), 22)                       # before the future's expiry (26 Nov)
GOOD = {**CONFIG, "name": "fwd", "exit": {**CONFIG["exit"], "stop_loss_pct": 0.001}}
REGISTERED = datetime(2026, 9, 30, 18, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def few_random_runs(monkeypatch):
    monkeypatch.setattr(forward, "RANDOM_RUNS", 20)          # the smallest count that can give p < 0.05 (1/21)


def lake_store(tmp_path, path=path_with_edge):
    write_lake(tmp_path / "lake", DAYS, [path() for _ in DAYS])
    make_signal(tmp_path / "store", {m: 2.0 for m in (29, 149, 269)}, days=DAYS)
    return tmp_path / "lake", tmp_path / "store"


# ---------------------------------------------------------------------------------------------- registering
def test_registration_checks_the_session_count_the_settings_and_duplicates():
    for n in (19, 31):
        with pytest.raises(forward.Refused, match="20 to 30"):
            forward.start(GOOD, n, now=REGISTERED)
    with pytest.raises(forward.Refused, match="option selling"):
        forward.start({**GOOD, "instrument": {"kind": "option", "side": "sell", "right": "CE", "strike": "atm"}}, now=REGISTERED)
    t = forward.start(GOOD, 20, now=REGISTERED)
    assert t["status"] == "running" and t["config_hash"] == spec.config_hash(GOOD) and t["first_session_after"] == "2026-09-30"
    assert t["constraints"]["max_lots"] == 2 and t["random_runs"] == 20
    with pytest.raises(forward.Refused, match="already have a running forward test"):
        forward.start(GOOD, 25, now=REGISTERED + timedelta(hours=1))


def test_changed_settings_supersede_the_running_test_and_start_a_new_clock(tmp_path):
    lake, store = lake_store(tmp_path)
    old = forward.start(GOOD, now=REGISTERED)
    forward.record(lake, store, DAYS[4])
    assert forward.status()["tests"][0]["sessions_done"] == 5
    changed = {**GOOD, "exit": {**GOOD["exit"], "max_hold_minutes": 20}}
    new = forward.start(changed, now=datetime(2026, 10, 7, 18, 0, tzinfo=timezone.utc))
    tests = {t["id"]: t for t in forward.tests()}
    assert tests[old["id"]]["status"] == "superseded" and new["supersedes"] == [old["id"]] and new["id"] != old["id"]
    forward.record(lake, store, DAYS[8])
    tests = {t["id"]: t for t in forward.tests()}
    assert tests[old["id"]]["sessions_done"] == 5                                     # a superseded test is not run any more
    assert DAYS[8] == date(2026, 10, 13)
    assert tests[new["id"]]["sessions_done"] == 4 and tests[new["id"]]["last_session"] == "2026-10-13"     # 8, 9, 12, 13 Oct: after 7 Oct only


def test_settings_edited_after_registration_are_refused_not_run(tmp_path):
    lake, store = lake_store(tmp_path)
    t = forward.start(GOOD, now=REGISTERED)
    p = forward.forward_dir() / t["id"] / "test.json"
    d = json.loads(p.read_text())
    d["config"]["exit"]["stop_loss_pct"] = 0.002
    p.write_text(json.dumps(d))
    out = forward.record(lake, store, DAYS[3])
    assert "edited after registration" in out[0]["error"] and forward.tests()[0]["status"] == "invalid"
    assert not (forward.forward_dir() / t["id"] / "sessions.jsonl").exists()


# ---------------------------------------------------------------------------------------------- recording and the gate
def test_sessions_are_recorded_once_each_and_the_gate_is_judged_on_the_planned_sessions_only(tmp_path):
    lake, store = lake_store(tmp_path)
    t = forward.start(GOOD, 20, min_trades=20, now=REGISTERED)
    first = forward.record(lake, store, DAYS[9])
    assert first[0]["recorded"] == 10 and first[0]["sessions"][0] == str(DAYS[0])
    assert forward.record(lake, store, DAYS[9])[0]["recorded"] == 0                    # nothing new: nothing run twice
    st = forward.status()["tests"][0]
    assert st["sessions_done"] == 10 and st["sessions"] == 20 and st["status"] == "running" and st["net"] > 0 and st["trades"] == 30
    forward.record(lake, store, DAYS[-1])                                              # 22 days in the lake: only 20 are the test
    done = forward.tests()[0]
    r = done["result"]
    assert done["status"] == "passed" and done["sessions_done"] == 20 and r["last"] == str(DAYS[19]) and r["trades"] == 60
    assert all(r["checks"].values()) and r["p_value"] == pytest.approx(1 / 21, abs=1e-4) and r["random_runs"] == 20
    lines = (forward.forward_dir() / t["id"] / "sessions.jsonl").read_text().splitlines()
    trades = (forward.forward_dir() / t["id"] / "trades.csv").read_text().splitlines()
    assert len(lines) == 20 and len(trades) == 61 and all(len(json.loads(x)["random_nets"]) == 20 for x in lines)
    log = [x for x in tools.read_trials(tools.trials_path()) if x.get("forward_id") == t["id"]]
    assert len(log) == 1 and log[0]["kind"] == "test" and log[0]["promotable"] is True and log[0]["trial_id"] == r["trial_id"]
    assert walkforward.family_sharpes(tools.trials_path(), done["config_hash"], "fwd") == []    # a look at a test set is not a try
    assert forward.record(lake, store, DAYS[-1])[0:1] == []                             # a finished test is not run again


def test_a_strategy_that_loses_forward_fails_with_its_reasons(tmp_path):
    lake, store = lake_store(tmp_path, reversed_edge)
    tight = {**GOOD, "constraints": {"max_drawdown": 5000}}
    forward.start(tight, 20, min_trades=100, now=REGISTERED)
    forward.record(lake, store, DAYS[-1])
    t = forward.tests()[0]
    r = t["result"]
    assert t["status"] == "failed" and r["net"] < 0 and not r["passed"]
    assert not r["checks"]["net_positive"] and not r["checks"]["enough_trades"] and not r["checks"]["inside_constraints"]
    assert any("max_drawdown" in b for b in r["breaches"]) and any("needs 100" in x for x in r["reasons"])
    assert [x for x in tools.read_trials(tools.trials_path()) if x["kind"] == "test"][0]["promotable"] is False


# ---------------------------------------------------------------------------------------------- the command
def test_the_command_starts_records_and_reports_and_the_agent_may_not_use_it(tmp_path, capsys, monkeypatch):
    lake, store = lake_store(tmp_path)
    monkeypatch.setattr(tools, "_now", lambda: REGISTERED)
    assert main(["forward-test", "start", "--source", "replay", "--config", json.dumps(GOOD), "--sessions", "20"]) == 0
    tid = json.loads(capsys.readouterr().out)["id"]
    assert main(["forward-test", "start", "--source", "replay", "--config", json.dumps(GOOD)]) == 2 and "already" in capsys.readouterr().out
    assert main(["forward-test", "start", "--config", json.dumps(GOOD)]) == 2 and "--strategy" in capsys.readouterr().out
    assert main(["forward-test", "start", "--source", "replay", "--config", json.dumps(GOOD), "--sessions", "40"]) == 2
    capsys.readouterr()
    assert main(["forward-test", "record", "--date", str(DAYS[2]), "--lake", str(lake), "--store", str(store)]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["forward_tests"][0]["recorded"] == 3 and "session 3/20" in out.err
    assert main(["forward-test", "status"]) == 0
    row = json.loads(capsys.readouterr().out)["tests"][0]
    assert row["id"] == tid and row["sessions_done"] == 3 and row["status"] == "running" and row["source"] == "replay"
    deny = json.loads(agent.SETTINGS.read_text())["permissions"]["deny"]
    assert "Bash(python -m research forward-test *)" in deny and "Bash(python -m research forward-test)" in deny
