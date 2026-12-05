"""The strategy registry (SCRUM-241): entries start archived, only `set` changes a status and every change is appended to the history; invalid
settings, option selling, duplicates and unknown trial ids are refused; an entry whose stored settings were edited is never live; the agent may not
run any `python -m trading` command."""

import json
import subprocess
import sys

import pytest

from backtester import spec
from research import agent, tools
from tests.unit.test_backtest_validation import CONFIG
from tests.unit.test_research_agent import research_env  # noqa: F401  (the fixture)
from trading import registry
from trading.registry import Refused, main

pytestmark = pytest.mark.usefixtures("research_env")
OPTION = {**CONFIG, "name": "opt", "instrument": {"kind": "option", "side": "buy", "right": "CE", "strike": "atm"}}


def test_add_list_set_show(capsys):
    trial = tools.log_trial(tools.trials_path(), {"kind": "walkforward", "strategy": "edge"})
    e = registry.add(CONFIG, "walk-forward passed", [trial])
    assert e["status"] == "archived" and e["config_hash"] == spec.config_hash(CONFIG) and e["trials"] == [trial]
    assert e["id"] == f"edge-{e['config_hash'][:6]}" and e["underlying"] == "NIFTY" and e["history"][0]["to"] == "archived"
    registry.add(OPTION, "a bought call")
    assert registry.live() == ([], [])

    assert main(["set", e["id"], "live", "--note", "owner: go on paper"]) == 0
    capsys.readouterr()
    ok, bad = registry.live("NIFTY")
    assert [x["id"] for x in ok] == [e["id"]] and bad == [] and registry.live("BANKNIFTY") == ([], [])

    assert main(["list", "--status", "live"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in out["strategies"]] == [e["id"]] and out["problems"] == []
    assert main(["list"]) == 0 and len(json.loads(capsys.readouterr().out)["strategies"]) == 2
    assert main(["show", e["id"]]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["config"] == CONFIG and [h["to"] for h in shown["history"]] == ["archived", "live"]
    assert main(["show", "nope"]) == 2 and "no strategy" in capsys.readouterr().out


def test_the_command_line_entry_point_dispatches_strategies(tmp_path):
    cfg = tmp_path / "s.json"
    cfg.write_text(json.dumps(CONFIG))
    r = subprocess.run([sys.executable, "-m", "trading", "strategies", "add", "--config", str(cfg), "--note", "n"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["status"] == "archived"


@pytest.mark.parametrize("cfg, note, trials, why", [
    ({**CONFIG, "instrument": {"kind": "option", "side": "sell", "right": "CE"}}, "n", [], "option selling"),
    ({**CONFIG, "entry": {"all": []}}, "n", [], "invalid strategy settings"),
    ({**CONFIG, "exit": {"flat_at": "15:15"}}, "n", [], "invalid strategy settings"),     # a future without a stop
    (CONFIG, "", [], "--note"),
    (CONFIG, "n", ["deadbeef0000"], "not in the trial log"),
])
def test_refusals(cfg, note, trials, why):
    with pytest.raises(Refused, match=why):
        registry.add(cfg, note, trials)
    assert registry.entries() == []


def test_a_duplicate_and_a_bad_status_change_are_refused():
    e = registry.add(CONFIG, "first")
    with pytest.raises(Refused, match="already registered"):
        registry.add(dict(CONFIG), "again")
    with pytest.raises(Refused, match="already archived"):
        registry.set_status(e["id"], "archived", "n")
    with pytest.raises(Refused, match="status"):
        registry.set_status(e["id"], "paused", "n")
    with pytest.raises(Refused, match="--note"):
        registry.set_status(e["id"], "live", " ")
    with pytest.raises(Refused, match="no strategy"):
        registry.set_status("missing", "live", "n")


def test_the_history_is_appended_never_rewritten():
    e = registry.add(CONFIG, "added")
    registry.set_status(e["id"], "live", "on")
    first_two = registry.get(e["id"])["history"]
    registry.set_status(e["id"], "archived", "off")
    registry.set_status(e["id"], "live", "on again")
    h = registry.get(e["id"])["history"]
    assert h[:2] == first_two and len(h) == 4
    assert [(x["from"], x["to"], x["note"]) for x in h] == [(None, "archived", "added"), ("archived", "live", "on"), ("live", "archived", "off"),
                                                            ("archived", "live", "on again")]


def test_settings_edited_in_the_file_are_reported_and_never_live(capsys):
    e = registry.add(CONFIG, "added")
    registry.set_status(e["id"], "live", "on")
    raw = json.loads(registry.path().read_text())
    raw["strategies"][0]["config"]["entry"]["all"][0]["value"] = 0.1           # edited by hand after registration
    registry.path().write_text(json.dumps(raw))
    ok, bad = registry.live()
    assert ok == [] and bad and bad[0][0] == e["id"] and "hash" in bad[0][1]
    assert main(["list"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["problems"] == [e["id"]] and "never run" in out.err
    registry.set_status(e["id"], "archived", "off")                            # archiving a broken entry is allowed ...
    with pytest.raises(Refused, match="cannot go live"):                       # ... setting it live is not
        registry.set_status(e["id"], "live", "on")


def test_the_agent_may_not_run_any_trading_command():
    s = json.loads(agent.SETTINGS.read_text())["permissions"]
    for d in ("Bash(python -m trading strategies *)", "Bash(python -m trading strategies)", "Bash(python -m trading *)", "Bash(python -m trading)"):
        assert d in s["deny"]
    assert not any("trading" in a for a in s["allow"])


def test_nothing_here_touches_live_orders():
    src = registry.__file__ and open(registry.__file__).read()
    assert "JARVIS_LIVE_ORDERS" not in src.split('"""', 2)[2]
