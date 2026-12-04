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
    return rdir, bdir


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
    assert [r["run_id"] for r in j["runs"]] == ["2026-12-19", "2026-12-12", "2026-12-05"]          # folders that are not runs are ignored
    good, bad, hung = j["runs"][2], j["runs"][1], j["runs"][0]
    assert good["valid"] is True and good["promotable"] == 1 and good["num_turns"] == 31 and good["tokens"]["input_tokens"] == 1200000
    assert bad["valid"] is False and bad["errors"] == 1 and bad["outcome"] == "invalid"
    assert hung["answered"] is False and hung["valid"] is None and "killed" in hung["detail"]
    assert j["trials_in_log"] == 6 and j["walkforwards"] == 1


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


def test_empty_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("JARVIS_BACKTEST_DIR", str(tmp_path / "none-either"))
    c = client(tmp_path)
    assert c.get("/api/research/runs").json()["runs"] == [] and c.get("/api/backtests").json()["backtests"] == []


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
