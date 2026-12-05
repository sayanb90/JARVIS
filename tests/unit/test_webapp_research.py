"""The viewer's Research tab (SCRUM-225): the agent's runs and the backtester's outputs, on fixture folders shaped as research/agent and
backtester/report write them; and the tab in a real browser with an empty folder and with the fixtures."""

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from webapp import research_view
from webapp.app import create_app

CONFIG = {"name": "edge", "underlying": "NIFTY", "instrument": {"kind": "future", "side": "buy"},
          "entry": {"all": [{"signal": "trend", "column": "z", "op": ">", "value": 1.0}]}, "exit": {"stop_loss_pct": 0.004}}


def write_fixtures(root: Path) -> tuple:
    """A research folder with an accepted run (citing a walk-forward with two windows), a rejected run and an unanswered one; and two
    backtest output folders."""
    rdir, bdir = root / "research", root / "backtests"
    trials = [
        {"trial_id": "bt1", "kind": "backtest", "strategy": "edge", "config_hash": "h1", "family_hash": "h1", "from": "2024-01-01", "to": "2026-05-29",
         "net": 51234.5, "trades": 80, "sharpe_daily_annualised": 1.4, "p_value": 0.01},
        {"trial_id": "tr1", "kind": "wf-train", "sweep": "wfA", "window": 0, "params": {"exit.stop_loss_pct": 0.004}, "from": "2024-01-01",
         "to": "2024-12-31", "net": 30000.0, "trades": 40},
        {"trial_id": "tr2", "kind": "wf-train", "sweep": "wfA", "window": 0, "params": {"exit.stop_loss_pct": 0.006}, "net": 1000.0},
        {"trial_id": "te1", "kind": "wf-test", "sweep": "wfA", "window": 0, "params": {"exit.stop_loss_pct": 0.004}, "from": "2025-01-08",
         "to": "2025-03-31", "net": 9000.0, "trades": 11},
        {"trial_id": "te2", "kind": "wf-test", "sweep": "wfA", "window": 1, "params": {"exit.stop_loss_pct": 0.006}, "net": -2000.0, "trades": 9},
        {"trial_id": "wf1", "kind": "walkforward", "strategy": "edge", "config_hash": "h1", "family_hash": "h1", "wf_run": "wfA", "from": "2024-01-01",
         "to": "2026-05-29", "net": 7000.0, "trades": 20, "p_value": 0.03, "dsr": 0.97, "promotable": True, "reasons": []},
    ]
    rdir.mkdir(parents=True)
    (rdir / "trials.jsonl").write_text("".join(json.dumps(t) + "\n" for t in trials))

    def run(rid, meta, rec=None):
        f = rdir / "runs" / rid
        f.mkdir(parents=True)
        (f / "meta.json").write_text(json.dumps({"run_id": rid, "started": f"{rid[:10]}T20:10:02+00:00", "max_turns": 60, **meta}))
        if rec is not None:
            (f / "recommendation.json").write_text(json.dumps(rec))
            (f / "recommendation.md").write_text(f"# Research agent run {rid}\n")

    good = {"run_id": "2026-12-05", "summary": "one idea survived the walk-forward", "next": "options",
            "rejected": [{"idea": "noise band on BANKNIFTY", "why": "no IC"}],
            "proposals": [{"title": "trend long", "hypothesis": "momentum after a strong z", "config": CONFIG, "risks": "regime change",
                           "evidence": [{"trial_id": "bt1", "metrics": {"net": 51234.5}}, {"trial_id": "wf1", "metrics": {"dsr": 0.97}}]}],
            "harness": {"valid": True, "errors": [], "proposals": [{"title": "trend long", "config_hash": "h1", "oos_trial": "wf1", "promotable": True,
                                                                    "gate_reasons": []}]}}
    bad = {"run_id": "2026-12-12", "summary": "made up a number",
           "proposals": [{"title": "fake", "hypothesis": "x", "config": CONFIG, "evidence": [{"trial_id": "nope", "metrics": {"net": 1e9}}]}],
           "harness": {"valid": False, "errors": ["proposal 1, evidence 1: trial 'nope' is not in the trial log"],
                       "proposals": [{"title": "fake", "config_hash": "h1", "oos_trial": None, "promotable": False,
                                      "gate_reasons": ["no walk-forward trial cited"]}]}}
    run("2026-12-05", {"outcome": "valid", "exit_code": 0, "num_turns": 31, "duration_s": 2520.0, "proposals": 1, "promotable": 1,
                       "tokens": {"input_tokens": 1200000, "output_tokens": 40000}}, good)
    run("2026-12-12", {"outcome": "invalid", "exit_code": 1, "num_turns": 12, "duration_s": 600.0, "proposals": 1, "promotable": 0, "tokens": {}}, bad)
    run("2026-12-19", {"outcome": "timeout", "exit_code": 3, "num_turns": None, "duration_s": 10800.0, "detail": "killed after 180 minutes"})
    (rdir / "runs" / "not-a-run").mkdir()
    sv = rdir / "runs" / "2026-12-06-survey"                                       # the first pass (SCRUM-237): a report, not a recommendation
    sv.mkdir(parents=True)
    (sv / "meta.json").write_text(json.dumps({"run_id": sv.name, "mode": "survey", "started": "2026-12-06T20:10:02+00:00", "max_turns": 150,
                                              "outcome": "valid", "exit_code": 0, "num_turns": 97, "duration_s": 7200.0, "hypotheses": 2,
                                              "seed_strategies": 3, "tokens": {"input_tokens": 3000000, "output_tokens": 90000}}))
    (sv / "report.json").write_text(json.dumps({
        "run_id": sv.name, "summary": "two signals carry an edge after costs", "next": "walk-forward seed 1",
        "data_to_capture": [{"what": "book depth beyond level 5", "why": "the pressure signal saturates", "evidence": ["audit:book"]}],
        "signals_to_retune": [{"signal": "trend.z", "current": "raw", "proposed": "5-minute mean", "evidence": ["screen:trend.z"]}],
        "hypotheses": [{"rank": 2, "hypothesis": "book pressure leads the future", "track": 2, "signals": ["book.pressure"], "evidence_weight": 0.05,
                        "trial_ids": []},
                       {"rank": 1, "hypothesis": "momentum after a strong z", "track": 1, "signals": ["trend.z"], "evidence_weight": 0.62,
                        "trial_ids": ["bt1", "gone"]}],
        "seed_strategies": [{"title": f"seed {i}", "track": 1, "hypothesis_rank": 1, "config": CONFIG, "trial_ids": ["bt1"]} for i in (1, 2, 3)],
        "rejected": [{"idea": "noise band", "why": "q > 0.5"}],
        "harness": {"valid": True, "errors": [], "hypotheses": [{"rank": 1, "table_weight": {"NIFTY": 0.58, "BANKNIFTY": None}},
                                                                {"rank": 2, "table_weight": {"NIFTY": 0.02, "BANKNIFTY": None}}],
                    "seed_strategies": [{"title": f"seed {i}", "track": 1, "config_hash": "h1", "valid_config": True, "trials": ["bt1"]} for i in (1, 2, 3)]}}))
    (sv / "report.md").write_text("# Survey run 2026-12-06-survey: the initial report\n")

    days = pd.date_range("2025-01-01", periods=30, freq="B").date
    net = [(-1) ** i * 1000 + 200 for i in range(30)]
    cum = pd.Series(net).cumsum()
    daily = pd.DataFrame({"day": days, "trades": 1, "gross": net, "costs": 100.0, "net": net, "cum_net": cum, "drawdown": cum - cum.cummax().clip(lower=0)})
    trades = pd.DataFrame({"day": days, "symbol": "NIFTYFUT", "entry_time": "09:50", "exit_time": "10:30", "direction": 1, "qty": 75,
                           "entry_price": 24000.0, "exit_price": 24010.0, "exit_reason": "signal", "gross": net, "costs": 100.0, "net": net})
    for name, extra in (("edge-2025-01-01-2025-02-11", {"random_baseline": {"p_value": 0.02, "runs": 20}}),
                        ("wf-edge-2024-01-01-2026-05-29", {"walk_forward": {"windows": 2}, "random_baseline": {"p_value": 0.03},
                                                           "deflated_sharpe": {"dsr": 0.97, "trials": 6}, "gate": {"promotable": True, "reasons": []}})):
        f = bdir / name
        f.mkdir(parents=True)
        (f / "summary.json").write_text(json.dumps({"strategy": "edge", "first_day": str(days[0]), "last_day": str(days[-1]), "trades": 30,
                                                    "net": float(sum(net)), "sharpe_daily_annualised": 2.1, "max_drawdown": float(daily.drawdown.min()),
                                                    "days_traded": 30, **extra}))
        daily.to_csv(f / "daily.csv", index=False)
        trades.to_csv(f / "trades.csv", index=False)
        (f / "manifest.json").write_text(json.dumps({"commit": "abc1234"}))
    pd.DataFrame({"window": [0, 1], "test_from": ["2025-01-08", "2025-04-08"], "train_net": [30000.0, 12000.0], "test_net": [9000.0, -2000.0]}) \
        .to_csv(bdir / "wf-edge-2024-01-01-2026-05-29" / "windows.csv", index=False)
    (bdir / "stray").mkdir()                                                       # not a backtest: no summary.json
    write_campaigns(rdir)
    return rdir, bdir


def write_campaigns(rdir: Path) -> None:
    """Two campaigns (SCRUM-239): an older one done, the newest paused on a usage limit; and this week's usage ledger."""
    from datetime import datetime, timezone
    def it(i, outcome, net, turns, summary):
        return {"i": i, "run_id": f"2026-12-12-campaign-i{i}", "outcome": outcome, "turns": turns, "max_turns": 40, "duration_s": 1800.0,
                "cost_usd": 1.5, "summary": summary, "best": {"trial_id": "wf1", "net": net} if net else None, "errors": []}
    states = [
        {"campaign_id": "2026-12-05-campaign", "started": "2026-12-05T06:10:00+00:00", "status": "done", "stop_reason": "no-improvement",
         "planned_iterations": 6, "iterations": [it(1, "valid", None, 35, "nothing held up")], "backlog": [], "rejected": [], "open_questions": [],
         "best": None, "no_improvement": 2},
        {"campaign_id": "2026-12-12-campaign", "started": "2026-12-12T06:10:00+00:00", "status": "paused", "stop_reason": "usage-limit",
         "resume_after": "2026-12-12T11:00:00+00:00", "planned_iterations": 6, "caps": {"iterations": 6, "turns": 240},
         "iterations": [it(1, "valid", 7000.0, 38, "trend survived the walk-forward"), it(2, "invalid", None, 40, "quoted a wrong number"),
                        it(3, "limited", None, 2, None)],
         "backlog": [{"id": "h2", "hypothesis": "noise band breakout", "track": 1, "status": "rejected", "trial_ids": ["bt1"], "note": "no edge"},
                     {"id": "h3", "hypothesis": "book pressure leads the future", "track": 2, "status": "open", "trial_ids": ["gone"], "note": "tick era"},
                     {"id": "h1", "hypothesis": "momentum after a strong z", "track": 1, "status": "promising", "trial_ids": ["bt1", "wf1"],
                      "note": "add a VIX filter"}],
         "rejected": [{"idea": "expiry-day straddle buying", "why": "costs eat it", "iteration": 1}],
         "open_questions": ["does the edge survive the 2026 regime?"],
         "best": {"trial_id": "wf1", "title": "trend long", "net": 7000.0, "trades": 20, "iteration": 1}, "no_improvement": 1, "candidate": None},
    ]
    for st in states:
        f = rdir / "campaigns" / st["campaign_id"]
        f.mkdir(parents=True)
        (f / "campaign.json").write_text(json.dumps(st))
    (rdir / "campaigns" / "junk").mkdir()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (rdir / "usage.jsonl").write_text("".join(json.dumps({"at": now, "turns": t, "cost_usd": 1.5, "tokens": {"input_tokens": 100000, "output_tokens": 5000}})
                                              + "\n" for t in (38, 40, 2)) + json.dumps({"at": "2026-01-01T00:00:00+00:00", "turns": 99}) + "\n")


@pytest.fixture
def folders(tmp_path, monkeypatch):
    rdir, bdir = write_fixtures(tmp_path)
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(rdir))
    monkeypatch.setenv("JARVIS_BACKTEST_DIR", str(bdir))
    return rdir, bdir


def client(tmp_path):
    (tmp_path / "lake").mkdir(exist_ok=True)
    return TestClient(create_app(tmp_path / "lake"))


def test_runs_list_newest_first_with_outcome_and_usage(folders, tmp_path):
    j = client(tmp_path).get("/api/research/runs").json()
    assert [r["run_id"] for r in j["runs"]] == ["2026-12-19", "2026-12-12", "2026-12-06-survey", "2026-12-05"]    # not-a-run is ignored
    good, survey, bad, hung = j["runs"][3], j["runs"][2], j["runs"][1], j["runs"][0]
    assert survey["mode"] == "survey" and survey["valid"] is True and survey["seed_strategies"] == 3 and good["mode"] == "weekly"
    assert good["valid"] is True and good["promotable"] == 1 and good["num_turns"] == 31 and good["tokens"]["input_tokens"] == 1200000
    assert bad["valid"] is False and bad["errors"] == 1 and bad["outcome"] == "invalid"
    assert hung["answered"] is False and hung["valid"] is None and "killed" in hung["detail"]
    assert j["trials_in_log"] == 6 and j["walkforwards"] == 1


def test_the_survey_report_with_tracks_evidence_and_seeds(folders, tmp_path):
    d = client(tmp_path).get("/api/research/runs/2026-12-06-survey").json()
    assert d["answered"] and d["valid"] and d["proposals"] == [] and d["markdown"].startswith("# Survey run")
    r = d["report"]
    assert [h["rank"] for h in r["hypotheses"]] == [1, 2] and r["hypotheses"][0]["table_weight"]["NIFTY"] == 0.58
    assert r["hypotheses"][0]["trials"] == [{"trial_id": "bt1", "in_log": True}, {"trial_id": "gone", "in_log": False}]
    assert r["hypotheses"][1]["track"] == 2 and len(r["seed_strategies"]) == 3 and r["seed_strategies"][0]["harness"]["config_hash"] == "h1"
    assert r["data_to_capture"][0]["what"] == "book depth beyond level 5" and r["signals_to_retune"][0]["proposed"] == "5-minute mean"


def test_one_run_with_cited_trials_and_the_walk_forward_windows(folders, tmp_path):
    c = client(tmp_path)
    d = c.get("/api/research/runs/2026-12-05").json()
    assert d["valid"] is True and d["next"] == "options" and d["rejected_ideas"][0]["why"] == "no IC" and d["markdown"].startswith("# Research")
    p = d["proposals"][0]
    assert p["promotable"] is True and p["oos_trial"] == "wf1" and p["config"] == CONFIG
    bt, wf = p["evidence"]
    assert bt["in_log"] and bt["trial"]["net"] == 51234.5 and bt["windows"] == []
    assert [(w["window"], w["train_net"], w["test_net"]) for w in wf["windows"]] == [(0, 30000.0, 9000.0), (1, None, -2000.0)]   # train net of the chosen settings
    bad = c.get("/api/research/runs/2026-12-12").json()
    assert bad["valid"] is False and "not in the trial log" in bad["errors"][0]
    assert bad["proposals"][0]["evidence"][0]["in_log"] is False and bad["proposals"][0]["promotable"] is False
    hung = c.get("/api/research/runs/2026-12-19").json()
    assert hung["answered"] is False and hung["proposals"] == [] and hung["meta"]["outcome"] == "timeout"
    for rid in ("2026-12-26", "..", "not-a-run", "2026-12-05%2F..%2F..%2Ftrials.jsonl"):
        assert c.get(f"/api/research/runs/{rid}").status_code == 404, rid


def test_backtests_list_and_one_with_daily_pnl_trades_and_windows(folders, tmp_path):
    c = client(tmp_path)
    j = c.get("/api/backtests").json()
    names = {b["name"]: b for b in j["backtests"]}
    assert set(names) == {"edge-2025-01-01-2025-02-11", "wf-edge-2024-01-01-2026-05-29"}
    assert names["wf-edge-2024-01-01-2026-05-29"]["kind"] == "walkforward" and names["wf-edge-2024-01-01-2026-05-29"]["promotable"] is True
    assert names["edge-2025-01-01-2025-02-11"]["kind"] == "backtest" and names["edge-2025-01-01-2025-02-11"]["p_value"] == 0.02
    d = c.get("/api/backtests/wf-edge-2024-01-01-2026-05-29").json()
    assert d["summary"]["gate"]["promotable"] and d["manifest"]["commit"] == "abc1234"
    assert len(d["daily"]) == 30 and {"day", "net", "cum_net", "drawdown"} <= set(d["daily"][0]) and d["daily"][-1]["cum_net"] == pytest.approx(6000)
    assert d["trades_total"] == 30 and len(d["trades"]) == 30 and len(d["windows"]) == 2
    for name in ("stray", "..", "nope", ".hidden"):
        assert c.get(f"/api/backtests/{name}").status_code == 404, name


def test_large_trade_lists_are_capped(folders, tmp_path, monkeypatch):
    monkeypatch.setattr(research_view, "MAX_TRADES", 10)
    d = client(tmp_path).get("/api/backtests/edge-2025-01-01-2025-02-11").json()
    assert d["trades_total"] == 30 and d["trades_shown"] == 10


def test_campaigns_list_usage_and_one_with_its_leaderboard(folders, tmp_path):
    c = client(tmp_path)
    j = c.get("/api/research/campaigns").json()
    assert [x["campaign_id"] for x in j["campaigns"]] == ["2026-12-12-campaign", "2026-12-05-campaign"]
    u = j["usage"]
    assert (u["iterations"], u["turns"], u["cap_iterations"], u["cap_turns"], u["cost_usd"]) == (3, 80, 6, 240, 4.5)
    one = c.get("/api/research/campaigns/2026-12-12-campaign").json()
    assert one["status"] == "paused" and one["stop_reason"] == "usage-limit" and one["best"]["trial_id"] == "wf1" and len(one["iterations"]) == 3
    assert [h["id"] for h in one["leaderboard"]] == ["h1", "h3", "h2"]                     # promising, open, rejected
    h1 = one["leaderboard"][0]
    assert h1["best_wf"]["trial_id"] == "wf1" and h1["best_wf"]["promotable"] is True and h1["trials"] == 2 and h1["missing"] == []
    assert one["leaderboard"][1]["missing"] == ["gone"] and one["rejected"][0]["idea"] == "expiry-day straddle buying"
    assert c.get("/api/research/campaigns/junk").status_code == 404 and c.get("/api/research/campaigns/..%2Fx").status_code == 404
    assert research_view.RUN_ID.match("2026-12-12-campaign-i3") and research_view.RUN_ID.match("2026-12-12-campaign-2-i1")


def test_empty_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("JARVIS_BACKTEST_DIR", str(tmp_path / "none-either"))
    c = client(tmp_path)
    assert c.get("/api/research/runs").json()["runs"] == [] and c.get("/api/backtests").json()["backtests"] == []
    cg = c.get("/api/research/campaigns").json()
    assert cg["campaigns"] == [] and cg["usage"]["iterations"] == 0 and cg["usage"]["cap_turns"] == 240


# ---------------------------------------------------------------------------------------------- in a real browser
@pytest.mark.browser
def test_the_research_tab_in_a_real_browser(tmp_path, monkeypatch):
    import uvicorn
    from tests.unit.test_webapp_browser import node_path
    found = node_path()
    if not found:
        pytest.skip("Node + Playwright with Chromium not installed")
    node, root = found
    rdir, bdir = write_fixtures(tmp_path / "full")
    (tmp_path / "lake").mkdir()
    script = Path(__file__).resolve().parent.parent / "browser" / "research.js"
    for mode, r, b in (("empty", tmp_path / "none", tmp_path / "none"), ("full", rdir, bdir)):
        monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(r))
        monkeypatch.setenv("JARVIS_BACKTEST_DIR", str(b))
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        server = uvicorn.Server(uvicorn.Config(create_app(tmp_path / "lake"), host="127.0.0.1", port=port, log_level="warning"))
        t = threading.Thread(target=server.run, daemon=True); t.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.1)
        try:
            out = subprocess.run([node, str(script), f"http://127.0.0.1:{port}", mode], env={**os.environ, "NODE_PATH": root},
                                 capture_output=True, text=True, timeout=120)
        finally:
            server.should_exit = True; t.join(10)
        assert out.returncode == 0 and out.stdout.strip() == "OK", mode + ": " + out.stdout + out.stderr
