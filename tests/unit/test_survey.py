"""The survey (first-pass) mode of the research agent (SCRUM-237), with a fake `claude`: the harness prepares the audit, screen and evidence
first, the brief is the survey brief (150 turns, no option selling, Track 2 low-confidence), the report is checked by the harness (every cited
trial in the log, ranks, tracks, three to five valid buy-only seed strategies) and written as report.json and report.md; plus `weights`."""

import json

import pytest

from research import agent, evidence, tools
from research.__main__ import main
from tests.unit.test_backtest_validation import CONFIG
from tests.unit.test_research_agent import FAKE_TOKEN, fake_claude, research_env  # noqa: F401  (the fixture)
from tests.unit.test_screen import world  # noqa: F401  (the synthetic lake fixture)
from tests.unit.test_walk_forward import DAYS, market

RUN = "2026-12-06-survey"


def seeds(tmp_path, capsys) -> list:
    """Three settings, each backtested once: (config, trial id)."""
    lake, store = market(tmp_path)
    out = []
    for hold in (15, 25, 40):
        cfg = {**CONFIG, "name": f"edge{hold}", "exit": {**CONFIG["exit"], "max_hold_minutes": hold}}
        assert main(["backtest", "--config", json.dumps(cfg), "--lake", str(lake), "--store", str(store), "--from", str(DAYS[0]), "--to",
                     str(DAYS[-1]), "--baseline", "0"]) == 0
        out.append((cfg, json.loads(capsys.readouterr().out)["trial_id"]))
    return out


def report(seed_list, **over) -> dict:
    r = {"run_id": "x", "summary": "one signal shows an edge; the rest is noise",
         "data_to_capture": [{"what": "trend.z at 1 s", "why": "its IC fades when refreshed every 5 min", "evidence": ["screen:trend.z"]}],
         "signals_to_retune": [{"signal": "trend.z", "current": "raw", "proposed": "5-minute mean", "evidence": ["screen:trend.z"]}],
         "hypotheses": [{"rank": 1, "hypothesis": "momentum after a strong z", "track": 1, "signals": ["trend.z"], "evidence_weight": 0.4,
                         "trial_ids": [seed_list[0][1]]},
                        {"rank": 2, "hypothesis": "order-book pressure leads the future", "track": 2, "signals": ["book.pressure"],
                         "evidence_weight": 0.05, "trial_ids": []}],
         "seed_strategies": [{"title": c["name"], "track": 1, "hypothesis_rank": 1, "config": c, "trial_ids": [t]} for c, t in seed_list],
         "rejected": [{"idea": "noise band", "why": "q > 0.5"}], "next": "walk-forward the first seed"}
    r.update(over)
    return r


def fenced(r: dict) -> str:
    return "Report follows.\n\n```json\n" + json.dumps(r, indent=1) + "\n```\n"


@pytest.fixture
def prepared(monkeypatch):
    calls = []
    monkeypatch.setattr(agent, "prepare", lambda log=None: calls.append(1) or {"NIFTY.audit": {"ok": True}})
    return calls


def survey_run(capsys, exe, *extra):
    rc = main(["agent-run", "--mode", "survey", "--claude", str(exe), "--run", RUN, *extra])
    return rc, capsys.readouterr().out


# ---------------------------------------------------------------------------------------------- the run
def test_a_survey_prepares_the_data_then_writes_the_checked_report(tmp_path, capsys, prepared):
    sl = seeds(tmp_path, capsys)
    exe = fake_claude(tmp_path, fenced(report(sl)))
    rc, line = survey_run(capsys, exe)
    assert rc == 0 and f"run {RUN} done: valid, 3 seed strategies, 2 hypotheses" in line and prepared == [1]
    folder = tmp_path / "research" / "runs" / RUN
    rep = json.loads((folder / "report.json").read_text())
    assert rep["run_id"] == RUN and rep["harness"]["valid"] and len(rep["harness"]["seed_strategies"]) == 3
    assert rep["harness"]["hypotheses"][0]["table_weight"] == {"NIFTY": None, "BANKNIFTY": None}          # no evidence table yet
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["mode"] == "survey" and meta["max_turns"] == 150 and meta["prepared"] == {"NIFTY.audit": {"ok": True}}
    md = (folder / "report.md").read_text()
    for want in ("## Data to capture", "## Signals to retune", "## Hypotheses", "Track 2, low confidence", "## Seed strategies", "### edge15"):
        assert want in md, want
    assert not (folder / "recommendation.json").exists() and FAKE_TOKEN not in md
    assert "## Survey 2026-12-06-survey" in tools.journal_path().read_text()
    seen = json.loads((tmp_path / "fake-seen.json").read_text())
    i = seen["argv"].index("--max-turns")
    assert seen["argv"][i + 1] == "150"
    p = seen["prompt"]
    assert "survey" in p and "No option selling" in p and "low-confidence" in p and "python -m research weights" in p and "{{" not in p
    settings = json.loads(agent.SETTINGS.read_text())["permissions"]["deny"]
    assert "Bash(python -m research evidence *)" in settings and "Bash(python -m research agent-run *)" in settings


def test_a_report_citing_a_trial_not_in_the_log_or_selling_options_is_rejected(tmp_path, capsys, prepared):
    sl = seeds(tmp_path, capsys)
    sell = {**sl[2][0], "instrument": {"kind": "option", "side": "sell", "right": "CE", "strike": "atm"}}
    bad = report(sl, hypotheses=[{"rank": 1, "hypothesis": "h", "track": 1, "evidence_weight": 0.3, "trial_ids": ["made-up"]}],
                 seed_strategies=[{"title": "a", "track": 1, "config": sl[0][0], "trial_ids": [sl[0][1]]},
                                  {"title": "b", "track": 3, "config": sl[1][0], "trial_ids": [sl[1][1]]},
                                  {"title": "c", "track": 1, "config": sell, "trial_ids": [sl[2][1]]}])
    rc, line = survey_run(capsys, fake_claude(tmp_path, fenced(bad)))
    assert rc == 1 and "done: invalid" in line
    errors = json.loads((tmp_path / "research" / "runs" / RUN / "report.json").read_text())["harness"]["errors"]
    joined = " | ".join(errors)
    assert "trial 'made-up' is not in the trial log" in joined and "seed strategy 2: 'track' must be 1 or 2" in joined
    assert "seed strategy 3: sells options" in joined and "seed strategy 3: none of its cited trials ran these settings" in joined
    assert "Rejected by the harness" in (tmp_path / "research" / "runs" / RUN / "report.md").read_text()


def test_the_report_validator_checks_shape_ranks_and_the_seed_count(tmp_path, capsys):
    sl = seeds(tmp_path, capsys)
    assert tools.validate_report({**report(sl), "run_id": RUN})["valid"]
    v = tools.validate_report(report(sl[:2], hypotheses=[{"rank": 1, "hypothesis": "a", "track": 1, "evidence_weight": 1.5},
                                                         {"rank": 3, "hypothesis": "b", "track": 2, "evidence_weight": 0.1}],
                                     data_to_capture=[{"what": "x"}], signals_to_retune="no"))
    joined = " | ".join(v["errors"])
    for want in ("seed_strategies: 2 given, three to five are needed", "ranks [1, 3] are not 1..2", "'evidence_weight' must be a number in [0, 1]",
                 "data_to_capture 1: needs 'what' and 'why'", "'signals_to_retune' is missing or not a list"):
        assert want in joined, want
    assert tools.sells_options({"instrument": {"kind": "option", "side": "sell"}}) and not tools.sells_options({"instrument": {"kind": "future",
                                                                                                                              "side": "sell"}})


def test_the_weekly_validator_also_refuses_option_selling(tmp_path, capsys):
    sl = seeds(tmp_path, capsys)
    cfg = {**sl[0][0], "instrument": {"kind": "option", "side": "sell", "right": "PE", "strike": "atm"}}
    v = tools.validate({"run_id": "r", "summary": "s", "proposals": [{"title": "t", "hypothesis": "h", "config": cfg,
                                                                       "evidence": [{"trial_id": sl[0][1]}]}]})
    assert not v["valid"] and any("sells options" in e for e in v["errors"])


# ---------------------------------------------------------------------------------------------- the deterministic first step, and weights
def test_prepare_runs_audit_screen_and_evidence_and_records_a_failing_step(world, monkeypatch):  # noqa: F811
    lake, store = world
    monkeypatch.setenv("JARVIS_LAKE", str(lake))
    monkeypatch.setenv("JARVIS_SIGNAL_STORE", str(store))
    monkeypatch.setenv("JARVIS_EVIDENCE_UNDERLYINGS", "NIFTY")
    out = agent.prepare()
    assert out["NIFTY.audit"]["ok"] and out["NIFTY.screen_track1"]["ok"] and out["NIFTY.screen_track1"]["significant_q05"] >= 2
    assert out["NIFTY.evidence"]["ok"] and out["NIFTY.evidence"]["rows"] > 0
    assert not out["NIFTY.screen_track2"]["ok"] and "no index minutes" in out["NIFTY.screen_track2"]["error"]   # the tick era is not in this lake
    assert agent.prepare()["NIFTY.screen_track1"]["cached"] is True


def test_weights_reads_the_newest_table(tmp_path, capsys):
    assert main(["weights"]) == 0 and json.loads(capsys.readouterr().out)["rows"] == []
    from tests.unit.test_evidence import plant_sessions
    from tests.unit.test_evidence import DAYS as EDAYS
    plant_sessions()
    evidence.write("NIFTY", EDAYS[-1])
    assert main(["weights", "--top", "3"]) == 0
    w = json.loads(capsys.readouterr().out)
    assert w["rows"][0]["key"] == "true.edge" and len(w["rows"]) == 3 and w["asof"] == str(EDAYS[-1])
    assert main(["weights", "--signal", "decay"]) == 0 and [r["key"] for r in json.loads(capsys.readouterr().out)["rows"]] == ["decay.edge"]
