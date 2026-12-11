"""Research campaigns (SCRUM-239) with a fake `claude` that answers from a script, one answer per iteration: the state carried between
iterations (and kept under 30 KB in the brief), the usage ledger and the weekly cap, and each stop rule: no improvement, a candidate that passes
the gate, a usage limit (paused, then resumed), and the curfew (which also caps an iteration's wall time)."""

import json
import sys
import textwrap
from datetime import datetime, timedelta, timezone

import pytest

from backtester import spec
from research import agent, campaign, tools
from research.__main__ import main
from tests.unit.test_backtest_validation import CONFIG
from tests.unit.test_research_agent import FAKE_TOKEN, research_env  # noqa: F401  (the fixture)

H = spec.config_hash(CONFIG)
SUNDAY = datetime(2026, 12, 6, 6, 0, tzinfo=timezone.utc)


def scripted_claude(tmp_path, answers: list) -> object:
    """An executable that answers the n-th call with answers[n] ({"result", "is_error", "rc", "stderr", "turns"}), and keeps every prompt
    and argv it was given."""
    (tmp_path / "script.json").write_text(json.dumps(answers))
    body = f"""
        import json, os, sys
        prompt = sys.stdin.read()
        seen_p = {str(tmp_path / "seen.json")!r}
        seen = json.load(open(seen_p)) if os.path.exists(seen_p) else []
        a = json.load(open({str(tmp_path / "script.json")!r}))[len(seen)]
        seen.append({{"argv": sys.argv[1:], "prompt": prompt, "run": os.environ.get("JARVIS_AGENT_RUN")}})
        json.dump(seen, open(seen_p, "w"))
        print(a.get("stderr", ""), file=sys.stderr)
        print(json.dumps({{"type": "result", "subtype": "success", "is_error": a.get("is_error", False), "num_turns": a.get("turns", 30),
                          "duration_ms": 60000, "total_cost_usd": 1.25, "session_id": "s", "usage": {{"input_tokens": 50000, "output_tokens": 4000}},
                          "result": a["result"]}}))
        sys.exit(a.get("rc", 0))
    """
    exe = tmp_path / "claude"
    exe.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    exe.chmod(0o755)
    return exe


def seen(tmp_path) -> list:
    return json.loads((tmp_path / "seen.json").read_text())


def wf_trial(tid, net, promotable=False):
    tools.log_trial(tools.trials_path(), {"trial_id": tid, "kind": "walkforward", "strategy": "edge", "config_hash": H, "family_hash": H,
                                          "net": net, "trades": 40, "dsr": 0.5, "p_value": 0.2, "promotable": promotable, "reasons": []})


def answer(i, wf=None, backlog=None, **over) -> dict:
    r = {"run_id": "x", "summary": f"iteration {i}",
         "backlog": backlog if backlog is not None else [{"id": "h1", "hypothesis": "momentum after a strong z", "track": 1, "status": "testing",
                                                          "trial_ids": [wf] if wf else [], "note": f"after iteration {i}: try a regime filter"}],
         "proposals": [{"title": "trend long", "hypothesis": "momentum", "config": CONFIG, "evidence": [{"trial_id": wf}], "risks": "regimes"}]
         if wf else [],
         "rejected": [{"idea": f"idea {i}", "why": "no edge"}], "open_questions": [f"question {i}"], "next": "more"}
    r.update(over)
    return {"result": "Done.\n\n```json\n" + json.dumps(r) + "\n```\n"}


class Clock:
    def __init__(self, t, step=timedelta(minutes=50)):
        self.t, self.step = t, step

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    """tools._now, moved on by `step` after each iteration."""
    c = Clock(SUNDAY)
    monkeypatch.setattr(tools, "_now", c)
    real = agent._run

    def run(*a, **k):
        out = real(*a, **k)
        c.t += c.step
        return out
    monkeypatch.setattr(agent, "_run", run)
    return c


# ---------------------------------------------------------------------------------------------- the loop and its state
def test_iterations_carry_the_state_and_stop_after_two_without_improvement(tmp_path, clock):
    wf_trial("wfA", 5000.0)
    wf_trial("wfB", 3000.0)
    exe = scripted_claude(tmp_path, [answer(1, "wfA"), answer(2, "wfB"), answer(3)])
    st = campaign.run(iterations=6, claude=str(exe))
    assert st["status"] == "done" and st["stop_reason"] == "no-improvement" and len(st["iterations"]) == 3
    assert st["best"]["trial_id"] == "wfA" and st["best"]["net"] == 5000.0 and st["best"]["iteration"] == 1 and st["no_improvement"] == 2
    cid = st["campaign_id"]
    assert cid == "2026-12-06-campaign" and campaign.load(cid) == json.loads(json.dumps(st, default=str))
    assert [s["run"] for s in seen(tmp_path)] == [f"{cid}-i{i}" for i in (1, 2, 3)]
    assert st["backlog"][0]["note"] == "after iteration 3: try a regime filter" and [r["idea"] for r in st["rejected"]] == ["idea 1", "idea 2", "idea 3"]
    p1, p2 = seen(tmp_path)[0]["prompt"], seen(tmp_path)[1]["prompt"]
    assert "iteration 1 of at most 6" in p1 and "No option selling" in p1 and "{{" not in p1
    assert '"trial_id": "wfA"' in p2 and "after iteration 1: try a regime filter" in p2 and "iteration 2 of at most 6" in p2
    argv = seen(tmp_path)[0]["argv"]
    assert argv[argv.index("--max-turns") + 1] == "40"
    ledger = campaign.ledger()
    assert len(ledger) == 3 and all(r["turns"] == 30 and r["cost_usd"] == 1.25 and r["tokens"]["input_tokens"] == 50000 for r in ledger)
    u = campaign.usage(clock.t)
    assert (u["iterations"], u["turns"], u["cost_usd"], u["cap_iterations"], u["cap_turns"]) == (3, 90, 3.75, 6, 240)
    assert (tools.research_dir() / "runs" / f"{cid}-i1" / "iteration.json").exists()
    assert "## Campaign 2026-12-06-campaign: done (no-improvement)" in tools.journal_path().read_text()
    assert FAKE_TOKEN not in state_text(cid)


def state_text(cid) -> str:
    return campaign.state_path(cid).read_text()


def test_a_candidate_that_passes_the_gate_stops_the_campaign(tmp_path, clock):
    wf_trial("wfP", 9000.0, promotable=True)
    st = campaign.run(claude=str(scripted_claude(tmp_path, [answer(1, "wfP")])))
    assert st["status"] == "done" and st["stop_reason"] == "candidate" and st["candidate"]["trial_id"] == "wfP" and len(st["iterations"]) == 1


def test_an_invalid_answer_counts_as_no_improvement_and_its_backlog_is_not_taken(tmp_path, clock):
    wf_trial("wfA", 5000.0)
    bad = answer(2, "wfA", backlog=[{"id": "h9", "hypothesis": "x", "track": 3, "status": "passed", "trial_ids": ["made-up"]}])
    st = campaign.run(claude=str(scripted_claude(tmp_path, [answer(1, "wfA"), bad, answer(3)])))
    assert st["stop_reason"] == "no-improvement" and [it["outcome"] for it in st["iterations"]] == ["valid", "invalid", "valid"]
    errs = " | ".join(st["iterations"][1]["errors"])
    assert "status must be one of" in errs and "'track' must be 1 or 2" in errs and "'made-up' is not in the trial log" in errs
    assert all(h["id"] == "h1" for h in st["backlog"])


def test_the_iteration_count_ends_a_campaign_that_keeps_improving(tmp_path, clock):
    for i in range(3):
        wf_trial(f"wf{i}", 1000.0 * (i + 1))
    st = campaign.run(iterations=3, claude=str(scripted_claude(tmp_path, [answer(i + 1, f"wf{i}") for i in range(3)])))
    assert st["status"] == "done" and st["stop_reason"] == "iterations" and st["best"]["trial_id"] == "wf2" and st["no_improvement"] == 0


# ---------------------------------------------------------------------------------------------- pausing and resuming
def test_a_usage_limit_pauses_the_campaign_until_the_reset_and_the_next_call_resumes_it(tmp_path, clock):
    wf_trial("wfA", 5000.0)
    reset = SUNDAY + timedelta(hours=3)
    limit = {"result": f"Claude AI usage limit reached|{int(reset.timestamp())}", "is_error": True, "rc": 1, "turns": 2}
    exe = scripted_claude(tmp_path, [answer(1, "wfA"), limit, answer(3), answer(4)])
    st = campaign.run(claude=str(exe))
    assert st["status"] == "paused" and st["stop_reason"] == "usage-limit" and st["resume_after"] == reset.isoformat()
    assert [it["outcome"] for it in st["iterations"]] == ["valid", "limited"] and "resets at" in st["iterations"][1]["detail"]
    with pytest.raises(agent.Refused, match="paused \\(usage-limit\\) until"):
        campaign.run(claude=str(exe))
    clock.t = reset + timedelta(minutes=1)
    st2 = campaign.run(claude=str(exe))
    assert st2["campaign_id"] == st["campaign_id"] and [s["run"][-3:] for s in seen(tmp_path)] == ["-i1", "-i2", "-i3", "-i4"]
    assert st2["stop_reason"] == "no-improvement" and len(st2["iterations"]) == 4


def test_a_limit_without_a_reset_time_pauses_for_five_hours_and_429_in_an_answer_is_no_limit(tmp_path, clock):
    wf_trial("wfA", 4290.0)
    st = campaign.run(claude=str(scripted_claude(tmp_path, [{"result": "", "is_error": True, "rc": 1, "stderr": "API Error: 429 rate_limit_error"}])))
    assert st["stop_reason"] == "usage-limit" and datetime.fromisoformat(st["resume_after"]) == SUNDAY + timedelta(minutes=50, hours=5)
    assert agent.limited({"is_error": False}, "net 4290 on 429 trades", "", 0) is None


def test_the_curfew_pauses_before_an_iteration_and_caps_its_wall_time(tmp_path, clock, monkeypatch):
    monkeypatch.delenv("JARVIS_RESEARCH_FORCE")
    wf_trial("wfA", 5000.0)
    wf_trial("wfB", 6000.0)
    clock.t = datetime(2026, 12, 7, 2, 30, tzinfo=timezone.utc)                       # Monday 02:30 UTC: 70 minutes to the session
    st = campaign.run(claude=str(scripted_claude(tmp_path, [answer(1, "wfA"), answer(2, "wfB")])))
    assert st["status"] == "paused" and st["stop_reason"] == "curfew" and len(st["iterations"]) == 1
    assert st["resume_after"] == "2026-12-07T10:05:00+00:00"
    meta = json.loads((tools.research_dir() / "runs" / f"{st['campaign_id']}-i1" / "meta.json").read_text())
    assert meta["max_minutes"] == 60                                                   # capped 10 minutes before the session
    clock.t = datetime(2026, 12, 7, 3, 35, tzinfo=timezone.utc)                         # inside the curfew margin, outside the guard
    with pytest.raises(agent.Refused, match="paused \\(curfew\\)"):
        campaign.run(claude="unused")


def test_the_weekly_cap_refuses_a_new_iteration_and_shortens_the_last_one(tmp_path, clock):
    wf_trial("wfA", 5000.0)
    p = campaign.ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps({"at": (SUNDAY - timedelta(hours=h)).isoformat(), "turns": 46}) + "\n" for h in range(5)))   # 230 turns
    old = json.dumps({"at": (SUNDAY - timedelta(days=7)).isoformat(), "turns": 40}) + "\n"                                      # last week
    p.write_text(old + p.read_text())
    st = campaign.run(claude=str(scripted_claude(tmp_path, [answer(1, "wfA")])))
    argv = seen(tmp_path)[0]["argv"]
    assert argv[argv.index("--max-turns") + 1] == "10"                                 # 240 - 230 turns left this week
    assert st["status"] == "paused" and st["stop_reason"] == "weekly-cap" and st["resume_after"] == "2026-12-07T00:00:00+00:00"
    assert len(st["iterations"]) == 1 and campaign.usage(clock.t)["iterations"] == 6


# ---------------------------------------------------------------------------------------------- the brief's state, the CLI
def test_the_state_in_a_brief_stays_under_30_kb():
    st = campaign.new_state("c", SUNDAY, 6)
    st["iterations"] = [{"i": i, "outcome": "valid", "summary": "s" * 5000, "best": None, "proposals": 1, "errors": []} for i in range(40)]
    st["backlog"] = [{"id": f"h{i}", "hypothesis": "x" * 400, "track": 1, "status": "open", "trial_ids": ["t"] * 20, "note": "n" * 400}
                     for i in range(80)]
    st["rejected"] = [{"idea": "i" * 300, "why": "w" * 300} for _ in range(100)]
    st["open_questions"] = ["q" * 400] * 30
    text = campaign.compact(st)
    assert len(text.encode()) < 30_000 and json.loads(text)["campaign_id"] == "c"
    small = campaign.compact(campaign.new_state("c", SUNDAY, 6))
    assert json.loads(small)["iteration_next"] == 1


def test_the_campaign_command_reports_and_the_agent_may_not_start_one(tmp_path, clock, capsys):
    wf_trial("wfP", 9000.0, promotable=True)
    exe = scripted_claude(tmp_path, [answer(1, "wfP")])
    assert main(["campaign", "--claude", str(exe), "--iterations", "2"]) == 0
    line = capsys.readouterr().out
    assert "research-campaign: campaign 2026-12-06-campaign done (candidate): 1 iterations, best walk-forward net 9000.0 (wfP)" in line
    assert main(["campaign", "--claude", str(exe), "--resume-only"]) == 0                 # the Sunday line: nothing paused, nothing started
    assert capsys.readouterr().out.strip() == "research-campaign: nothing to resume" and len(campaign.all_campaigns()) == 1
    deny = json.loads(agent.SETTINGS.read_text())["permissions"]["deny"]
    assert "Bash(python -m research campaign *)" in deny and "Bash(python -m research campaign)" in deny


# ---------------------------------------------------------------------------------------------- the tools a campaign iteration adds
def test_optimiser_budget_counts_studies_started_in_the_same_second(tmp_path, capsys, monkeypatch):
    """Study ids carried only HHMMSS, so two studies in one second shared an id and the budget saw one (CI, 11 Dec 2026)."""
    from datetime import datetime, timezone
    from research import tools as research_tools
    monkeypatch.setattr(research_tools, "_now", lambda: datetime(2026, 12, 11, 19, 40, 0, tzinfo=timezone.utc))
    test_research_optimise_tags_its_trials_with_the_run_and_has_a_budget(tmp_path, capsys)


def test_research_optimise_tags_its_trials_with_the_run_and_has_a_budget(tmp_path, capsys):
    from tests.unit.test_walk_forward import DAYS, market
    lake, store = market(tmp_path)
    cfg = json.dumps({**CONFIG, "exit": {**CONFIG["exit"], "stop_loss_pct": 0.001}})
    space = json.dumps({"exit.max_hold_minutes": {"low": 10, "high": 60, "int": True}})
    args = ["optimise", "--config", cfg, "--space", space, "--from", str(DAYS[0]), "--to", str(DAYS[5]), "--lake", str(lake), "--store", str(store),
            "--max-trials", "3", "--run", "2026-12-06-campaign-i1"]
    for left in (1, 0):
        assert main(args) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["trials"] == 3 and out["budget_left"] == left and out["best"]["config"]["risk"]["max_lots"] == 2
    assert main(args) == 2 and "optimiser budget spent: 2 of 2" in json.loads(capsys.readouterr().out)["error"]
    opt = [t for t in tools.read_trials(tools.trials_path()) if t["kind"] == "opt"]
    assert len(opt) == 6 and {t["agent_run"] for t in opt} == {"2026-12-06-campaign-i1"} and len({t["sweep"] for t in opt}) == 2
    assert main([*args[:-1], "other-run", "--max-trials", "200"]) == 2                                   # the cap, whatever the budget
    wf = ["walkforward", "--config", cfg, "--from", str(DAYS[0]), "--to", str(DAYS[-1]), "--lake", str(lake), "--store", str(store),
          "--train", "4D", "--validation", "2D", "--embargo", "1", "--baseline", "0", "--search", "optuna", "--space", space, "--opt-trials", "4",
          "--run", "2026-12-06-campaign-i1"]
    capsys.readouterr()
    assert main(wf) == 0
    w = json.loads(capsys.readouterr().out)
    assert len(w["windows"]) == 5 and "inside_constraints" in w["gate"]["checks"]
