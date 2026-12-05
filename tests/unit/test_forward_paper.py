"""Forward tests judged on the paper trader's own trades (SCRUM-244): a test is started on a live registry strategy, each session's trades and P&L
come from the paper ledger with that day's parity result, a day with no ledger is a gap that does not count, archiving the strategy stops the
test, and a synthetic ledger holding the backtester's trades reaches the same verdict as the replay on the same days."""

import json
from datetime import datetime, timezone

import pytest

from backtester import constraints, spec
from backtester.engine import Backtest
from research import forward, tools
from research.__main__ import main
from tests.unit.test_forward import DAYS, GOOD, REGISTERED, lake_store
from tests.unit.test_research_agent import research_env  # noqa: F401  (the fixture)
from trading import live, registry

pytestmark = pytest.mark.usefixtures("research_env")


@pytest.fixture(autouse=True)
def few_random_runs(monkeypatch):
    monkeypatch.setattr(forward, "RANDOM_RUNS", 20)


def live_strategy(config=GOOD) -> str:
    e = registry.add(config, "forward test of the paper path")
    registry.set_status(e["id"], "live", "on paper")
    return e["id"]


def write_ledger(sid, lake, store, day, config=GOOD, close=True):
    """The day as the paper trader would have written it, with the backtester's trades of the day (same clamp, same fills)."""
    c = constraints.for_config(config)
    st = spec.from_dict(constraints.clamp(config, c))
    res = Backtest(st, lake, store, day, day).run()
    led = live.Ledger(sid, day)
    led.append("start", config_hash=spec.config_hash(config), resumed=False)
    for t in res.trades:
        led.append("trade", symbol=t.symbol, kind=t.kind, direction=t.direction, lots=t.lots, lot_size=t.lot_size, decided_at=t.decided_at.value,
                   entry_at=str(t.entry_at), entry_price=t.entry_price, exit_decided_at=t.exit_at.value, exit_at=str(t.exit_at),
                   exit_price=t.exit_price, exit_reason=t.exit_reason, score=t.score, planned_risk=t.planned_risk, gross=round(t.gross, 2),
                   costs=round(t.costs, 2), net=round(t.net, 2))
    if close:
        led.append("close", open=None)
    return res


# ---------------------------------------------------------------------------------------------- starting
def test_a_paper_test_needs_a_live_registry_strategy_and_replay_is_for_settings_outside_it():
    with pytest.raises(forward.Refused, match="no strategy"):
        forward.start_paper("nope-123456", now=REGISTERED)
    e = registry.add(GOOD, "archived first")
    with pytest.raises(forward.Refused, match="is archived"):
        forward.start_paper(e["id"], now=REGISTERED)
    registry.set_status(e["id"], "live", "on paper")
    t = forward.start_paper(e["id"], now=REGISTERED)
    assert t["source"] == "paper" and t["strategy_id"] == e["id"] and t["config_hash"] == e["config_hash"] and t["status"] == "running"
    with pytest.raises(forward.Refused, match="in the registry as"):
        forward.start(GOOD, now=REGISTERED)                                         # a registry strategy is never tested on a replay
    with pytest.raises(forward.Refused, match="already have a running forward test"):
        forward.start_paper(e["id"], now=REGISTERED)


def test_new_settings_of_the_same_strategy_supersede_the_paper_test(tmp_path):
    old = forward.start_paper(live_strategy(), now=REGISTERED)
    changed = {**GOOD, "exit": {**GOOD["exit"], "max_hold_minutes": 20}}
    new = forward.start_paper(live_strategy(changed), now=datetime(2026, 10, 7, 18, 0, tzinfo=timezone.utc))
    tests = {t["id"]: t for t in forward.tests()}
    assert tests[old["id"]]["status"] == "superseded" and new["supersedes"] == [old["id"]] and new["config_hash"] != old["config_hash"]


# ---------------------------------------------------------------------------------------------- recording
def test_a_synthetic_paper_ledger_reaches_the_same_verdict_as_the_replay(tmp_path):
    lake, store = lake_store(tmp_path)
    rep = forward.start(GOOD, 20, min_trades=20, now=REGISTERED)
    forward.record(lake, store, DAYS[-1])
    replay = {t["id"]: t for t in forward.tests()}[rep["id"]]
    assert replay["status"] == "passed"

    sid = live_strategy()
    for d in DAYS:
        write_ledger(sid, lake, store, d)
    pap = forward.start_paper(sid, 20, min_trades=20, now=REGISTERED)
    out = forward.record(lake, store, DAYS[-1])
    paper = {t["id"]: t for t in forward.tests()}[pap["id"]]
    assert out[-1]["source"] == "paper" and out[-1]["missing"] == []
    a, b = paper["result"], replay["result"]
    assert paper["status"] == replay["status"] == "passed"
    for k in ("trades", "p_value", "first", "last", "checks", "breaches"):
        assert a[k] == b[k], k
    for k in ("net", "max_drawdown"):                                       # the ledger keeps each trade's costs to the paisa, as the paper trader does
        assert a[k] == pytest.approx(b[k], abs=0.01 * a["trades"]), k
    lines = [json.loads(x) for x in (forward.forward_dir() / pap["id"] / "sessions.jsonl").read_text().splitlines()]
    assert len(lines) == 20 and all(x["source"] == "paper" for x in lines)
    assert lines[0]["parity"]["match"] is None and "no parity report" in lines[0]["parity"]["why"]
    log = [x for x in tools.read_trials(tools.trials_path()) if x.get("forward_id") == pap["id"]]
    assert len(log) == 1 and log[0]["kind"] == "test" and log[0]["promotable"] is True


def test_a_day_without_a_ledger_is_missing_and_does_not_count(tmp_path):
    lake, store = lake_store(tmp_path)
    sid = live_strategy()
    for d in DAYS:
        if d != DAYS[3]:
            write_ledger(sid, lake, store, d)
    t = forward.start_paper(sid, 20, min_trades=20, now=REGISTERED)
    out = forward.record(lake, store, DAYS[9])
    assert out[0]["recorded"] == 9 and out[0]["missing"] == [str(DAYS[3])]
    st = forward.status()["tests"][0]
    assert st["sessions_done"] == 9 and st["missing"] == [str(DAYS[3])] and any("1 missing session" in f for f in st["flags"])
    forward.record(lake, store, DAYS[-1])                                   # 22 days, one missing: 21 recorded, the last 20 sessions
    done = forward.tests()[0]
    assert done["sessions_done"] == 20 and done["result"]["sessions"] == 20 and done["result"]["last"] == str(DAYS[20])
    rows = [json.loads(x) for x in (forward.forward_dir() / t["id"] / "sessions.jsonl").read_text().splitlines()]
    gap = [r for r in rows if r.get("missing")]
    assert len(gap) == 1 and gap[0]["day"] == str(DAYS[3]) and "no paper ledger" in gap[0]["why"] and "net" not in gap[0]


def test_a_ledger_of_other_settings_or_an_unclosed_day_is_not_taken_as_the_session(tmp_path):
    lake, store = lake_store(tmp_path)
    sid = live_strategy()
    other = {**GOOD, "exit": {**GOOD["exit"], "max_hold_minutes": 20}}
    write_ledger(sid, lake, store, DAYS[0], config=other)
    write_ledger(sid, lake, store, DAYS[1], close=False)
    forward.start_paper(sid, now=REGISTERED)
    out = forward.record(lake, store, DAYS[1])
    assert out[0]["missing"] == [str(DAYS[0])] and out[0]["recorded"] == 1
    line = [json.loads(x) for x in (forward.forward_dir() / forward.tests()[0]["id"] / "sessions.jsonl").read_text().splitlines()][-1]
    assert any("did not close the day" in b for b in line["breaches"])


def test_a_parity_failure_is_stored_with_the_session_and_flagged(tmp_path):
    lake, store = lake_store(tmp_path)
    sid = live_strategy()
    for d in DAYS[:3]:
        write_ledger(sid, lake, store, d)
    folder = live.Ledger(sid, DAYS[1]).path.parent
    (folder / "parity.json").write_text(json.dumps({"match": False, "paper_trades": 3, "backtest_trades": 3,
                                                    "trades": [{"n": 1, "match": True}, {"n": 2, "match": False}, {"n": 3, "match": True}]}))
    (live.Ledger(sid, DAYS[0]).path.parent / "parity.json").write_text(json.dumps({"match": True, "trades": []}))
    t = forward.start_paper(sid, now=REGISTERED)
    forward.record(lake, store, DAYS[2])
    rows = [json.loads(x) for x in (forward.forward_dir() / t["id"] / "sessions.jsonl").read_text().splitlines()]
    assert rows[0]["parity"]["match"] is True and rows[1]["parity"]["match"] is False and rows[1]["parity"]["trades_differing"] == [2]
    st = forward.status()["tests"][0]
    assert st["parity_failures"] == [str(DAYS[1])] and any("parity differs" in f for f in st["flags"])


def test_archiving_the_strategy_stops_the_test(tmp_path, capsys, monkeypatch):
    lake, store = lake_store(tmp_path)
    sid = live_strategy()
    for d in DAYS:
        write_ledger(sid, lake, store, d)
    monkeypatch.setattr(tools, "_now", lambda: REGISTERED)
    assert main(["forward-test", "start", "--strategy", sid, "--sessions", "20"]) == 0
    tid = json.loads(capsys.readouterr().out)["id"]
    forward.record(lake, store, DAYS[2])
    registry.set_status(sid, "archived", "stop it")
    out = forward.record(lake, store, DAYS[-1])
    assert {"id": tid, "status": "stopped"} in out
    t = forward.tests()[0]
    assert t["status"] == "stopped" and t["sessions_done"] == 3 and "archived" in t["stopped_reason"] and t["result"] is None
    assert main(["forward-test", "status"]) == 0
    row = json.loads(capsys.readouterr().out)["tests"][0]
    assert row["status"] == "stopped" and row["source"] == "paper" and "stop it" in row["stopped_reason"]
    assert not [x for x in tools.read_trials(tools.trials_path()) if x.get("forward_id") == tid]      # no verdict for a stopped test
