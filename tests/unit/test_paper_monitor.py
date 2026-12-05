"""Paper monitoring (SCRUM-155): per-strategy risk limits that flatten the book, stop the day and are written to the ledger (and that parity
explains rather than flags); the summary since a strategy went live against the backtest's expected range, with a missing day as a gap; the
end-of-day digest in logs/ and the health report; python -m paper status; the viewer's Paper tab."""

import json
import subprocess
import sys
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_forward import DAYS as FDAYS, GOOD, lake_store
from tests.unit.test_forward_paper import write_ledger
from tests.unit.test_live_trading import DAY, FUT_CFG, register, replay, world
from tests.unit.test_research_agent import research_env  # noqa: F401  (the fixture)
from trading import live, monitor, parity, registry
from webapp.app import create_app

pytestmark = pytest.mark.usefixtures("research_env")


def limits_file(tmp_path, monkeypatch, body: str):
    p = tmp_path / "limits.toml"
    p.write_text(body)
    monkeypatch.setenv("JARVIS_PAPER_LIMITS_FILE", str(p))
    return p


# ---------------------------------------------------------------------------------------------- risk limits
def test_limits_default_to_the_owners_constraints_and_may_only_tighten(tmp_path, monkeypatch):
    from backtester import constraints
    c = constraints.Constraints()
    monkeypatch.setenv("JARVIS_PAPER_LIMITS_FILE", str(tmp_path / "none.toml"))
    assert live.paper_limits("a", c) == live.PaperLimits(c.daily_loss_stop, 1, c.max_trades_per_day)
    p = limits_file(tmp_path, monkeypatch, '[default]\nmax_daily_loss = 3000\n["a"]\nmax_trades_per_day = 1\n')
    assert live.paper_limits("a", c) == live.PaperLimits(3000, 1, 1) and live.paper_limits("b", c).max_trades_per_day == c.max_trades_per_day
    for body, msg in ((f"[default]\nmax_daily_loss = {c.daily_loss_stop + 1}\n", "looser"), ("[default]\nmax_trades_per_day = 99\n", "looser"),
                      ("[default]\nmax_open_positions = 2\n", "at most one"), ("[default]\nmax_lots = 1\n", "unknown limit")):
        p.write_text(body)
        with pytest.raises(ValueError, match=msg):
            live.paper_limits("a", c)
    assert (live.LIMITS_FILE).exists()
    assert live.paper_limits("a", c, live.LIMITS_FILE) == live.PaperLimits(c.daily_loss_stop, 1, c.max_trades_per_day)   # the committed file sets nothing


def test_a_daily_loss_breach_flattens_stops_the_day_survives_a_restart_and_parity_explains_it(tmp_path, monkeypatch):
    lake, store = world(tmp_path)
    fut = register(FUT_CFG)
    limits_file(tmp_path, monkeypatch, f'["{fut}"]\nmax_daily_loss = 1\n')               # the entry's own costs breach it
    desk = replay(lake, store, kill_after=(100,))                                        # a new process after the breach
    ev = live.Ledger(fut, DAY).read()
    breaches = [e for e in ev if e["event"] == "breach"]
    trades = [e for e in ev if e["event"] == "trade"]
    assert len(breaches) == 1 and breaches[0]["limit"] == "max_daily_loss" and "the limit is Rs 1" in breaches[0]["why"]
    assert len(trades) == 1 and trades[0]["exit_reason"] == "risk limit: max_daily_loss"   # flattened at market
    assert trades[0]["exit_decided_at"] - trades[0]["decided_at"] < 2 * live.MINUTE_NS     # at once, not at the exit signal
    starts = [e for e in ev if e["event"] == "start"]
    assert len(starts) == 2 and starts[1]["halted"] and starts[1]["limits"]["max_daily_loss"] == 1
    assert not [e for e in ev if e["event"] == "order" and e["purpose"] == "entry" and e["decided_at"] > breaches[0]["t"]]   # no entry after it
    assert desk.close()["strategies"][fut]["halted"].startswith("max_daily_loss")
    out = parity.run(DAY, lake, store, tmp_path / "logs")
    r = out["results"][0]
    assert out["mismatched"] == [] and r["match"] and r["breach"] and r["explained"] == 2, json.dumps(r, default=str)[:2000]
    assert r["trades"][0]["explained"] == "closed by a paper risk limit" and r["trades"][1]["explained"] == "after the paper risk-limit halt"


def test_an_entry_beyond_the_trade_limit_is_a_breach(tmp_path, monkeypatch):
    lake, store = world(tmp_path)
    fut = register(FUT_CFG)
    limits_file(tmp_path, monkeypatch, "[default]\nmax_trades_per_day = 1\n")
    replay(lake, store)
    ev = live.Ledger(fut, DAY).read()
    b = [e for e in ev if e["event"] == "breach"]
    assert len(b) == 1 and b[0]["limit"] == "max_trades_per_day" and b[0]["trades"] == 1
    assert [e["exit_reason"] for e in ev if e["event"] == "trade"] == ["exit signal"]       # the first trade ran its course; no second one
    assert parity.run(DAY, lake, store, tmp_path / "logs")["mismatched"] == []


# ---------------------------------------------------------------------------------------------- the summary, the digest, the status
@pytest.fixture
def paper_days(tmp_path, monkeypatch):
    """GOOD live from FDAYS[12]; its paper ledgers on FDAYS[12..21] except FDAYS[15] (the feed was down).  The backtest range: FDAYS[0..11]."""
    lake, store = lake_store(tmp_path)
    e = registry.add(GOOD, "paper monitoring test")
    monkeypatch.setattr(registry, "_now", lambda: f"{FDAYS[12]}T02:00:00+00:00")
    registry.set_status(e["id"], "live", "on paper")
    for d in FDAYS[12:]:
        if d != FDAYS[15]:
            write_ledger(e["id"], lake, store, d)
    return e["id"], lake, store


def test_the_summary_counts_sessions_shows_a_missing_day_as_a_gap_and_compares_with_the_backtest(paper_days):
    sid, lake, store = paper_days
    e = registry.get(sid)
    s = monitor.summary(e, FDAYS[21], lake, store, today=FDAYS[21] + timedelta(days=1))
    days = {r["day"]: r for r in s["days"]}
    assert s["since"] == str(FDAYS[12]) and len(s["days"]) == 10
    gap = days[str(FDAYS[15])]
    assert gap["state"] == "missing" and gap["equity"] is None and gap["band"] is None and "net" not in gap
    t = s["totals"]
    assert t["sessions"] == 9 and t["missing"] == [str(FDAYS[15])] and t["trades"] == sum(r.get("trades", 0) for r in s["days"])
    ok = [r for r in s["days"] if r["state"] == "ok"]
    assert ok[-1]["equity"] == pytest.approx(t["net"]) and all(r["band"][0] <= r["band"][1] for r in ok)   # identical synthetic days: no spread
    assert s["expected"]["days"] == 12 and s["expected"]["from"] == str(FDAYS[12] - timedelta(days=monitor.EXPECT_DAYS))
    rng = t["range"]
    for k in ("trades", "net", "costs", "win_ratio", "drawdown"):
        assert rng[k][0] <= rng[k][1] and t["vs_range"][k] in ("inside", "below", "above")
    assert t["vs_range"] == {k: "inside" for k in ("trades", "win_ratio", "net", "costs", "drawdown")}   # the paper days are the backtest's days
    cache = live.paper_dir() / sid / "expected.json"
    first = json.loads(cache.read_text())["computed_at"]
    monitor.summary(e, FDAYS[21], lake, store, today=FDAYS[21] + timedelta(days=1))
    assert json.loads(cache.read_text())["computed_at"] == first                  # computed once per settings


def test_too_little_history_gives_no_range_not_a_made_up_one(tmp_path, monkeypatch):
    lake, store = lake_store(tmp_path)
    e = registry.add(GOOD, "t")
    monkeypatch.setattr(registry, "_now", lambda: f"{FDAYS[3]}T02:00:00+00:00")
    registry.set_status(e["id"], "live", "t")
    write_ledger(e["id"], lake, store, FDAYS[3])
    s = monitor.summary(registry.get(e["id"]), FDAYS[3], lake, store, today=FDAYS[4])
    assert s["totals"]["range"] is None and s["totals"]["vs_range"] is None and "not enough history" in s["expected"]["error"]
    assert "no backtest range: not enough history" in monitor.status_text([s])


def test_the_digest_is_written_to_logs_and_read_by_the_health_report(paper_days, tmp_path):
    sid, lake, store = paper_days
    logs = tmp_path / "logs"
    d = monitor.digest(FDAYS[21], lake, store, logs)
    assert (logs / f"paper-digest-{FDAYS[21]}.json").exists() and (logs / f"paper-digest-{FDAYS[21]}.txt").read_text() == d["text"] + "\n"
    s = d["strategies"][0]
    assert s["id"] == sid and s["today"]["state"] == "ok" and s["totals"]["sessions"] == 9
    for want in (sid, "today:", "parity: not run yet", "since start: 9 sessions", "expected", "missing days (gaps, not counted)", "review: 9/20 sessions"):
        assert want in d["text"], want
    lvl, text = monitor.health_line(logs, FDAYS[21])
    assert text.startswith(f"paper digest {FDAYS[21]}: 1 strategies")
    gap = monitor.digest(FDAYS[15], lake, store, logs)
    assert gap["strategies"][0]["today"]["state"] == "missing" and "MISSING (no paper ledger)" in gap["text"]
    lvl, text = monitor.health_line(logs, FDAYS[15])
    assert lvl == "WARN" and "missing" in text
    assert monitor.health_line(logs, FDAYS[21] + timedelta(days=3))[0] == "WARN"                    # live, and no digest for the day


def test_no_live_strategy_is_a_pass_and_an_empty_digest(tmp_path):
    lake, store = lake_store(tmp_path)
    d = monitor.digest(FDAYS[0], lake, store, tmp_path / "logs")
    assert d["strategies"] == [] and "no live strategies" in d["text"]
    assert monitor.health_line(tmp_path / "logs", FDAYS[1]) == ("PASS", "paper digest: no live strategies")


def test_python_m_paper_status_prints_the_summary(paper_days, capsys):
    sid, lake, store = paper_days
    assert monitor.main(["status", "--date", str(FDAYS[21]), "--lake", str(lake), "--store", str(store)]) == 0
    out = capsys.readouterr().out
    for want in (sid, "sessions 9/20", "gaps (no ledger): " + str(FDAYS[15]), f"{FDAYS[15]}  MISSING", "parity –"):
        assert want in out, want
    assert monitor.main(["status", "--strategy", "nope"]) == 2
    r = subprocess.run([sys.executable, "-m", "paper", "status", "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "python -m paper" in r.stdout


# ---------------------------------------------------------------------------------------------- the viewer
def test_the_paper_tab_api(paper_days, tmp_path):
    sid, lake, store = paper_days
    import os
    os.environ["JARVIS_SIGNAL_STORE"] = str(store)
    try:
        c = TestClient(create_app(lake))
        j = c.get("/api/paper").json()
        assert [s["id"] for s in j["strategies"]] == [sid] and j["strategies"][0]["status"] == "live"
        one = c.get(f"/api/paper/{sid}", params={"day": str(FDAYS[13])}).json()
        assert one["day"] == str(FDAYS[13]) and one["trades"] and set(one["bars"]) == {t["symbol"] for t in one["trades"]}
        b = next(iter(one["bars"].values()))
        assert len(b["t"]) == len(b["close"]) > 100 and b["t"][0].startswith(str(FDAYS[13]))
        gap = next(r for r in one["days"] if r["day"] == str(FDAYS[15]))
        assert gap["state"] == "missing" and gap["equity"] is None
        assert c.get("/api/paper/nope").status_code == 404 and c.get(f"/api/paper/{sid}", params={"day": "x"}).status_code == 400
        assert c.get("/api/paper/bad%20id").status_code == 404
    finally:
        os.environ.pop("JARVIS_SIGNAL_STORE", None)


@pytest.mark.browser
def test_the_paper_tab_in_a_real_browser(paper_days, tmp_path, monkeypatch):
    import os
    import socket
    import threading
    import time
    from pathlib import Path

    import uvicorn

    from tests.unit.test_webapp_browser import node_path
    found = node_path()
    if not found:
        pytest.skip("Node + Playwright with Chromium not installed")
    node, root = found
    sid, lake, store = paper_days
    monkeypatch.setenv("JARVIS_SIGNAL_STORE", str(store))
    monitor.digest(FDAYS[21], lake, store, tmp_path / "logs")                     # caches the backtest's range, as the evening job does
    script = Path(__file__).resolve().parent.parent / "browser" / "paper.js"
    for mode in ("full", "empty"):
        if mode == "empty":
            monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "none"))
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        server = uvicorn.Server(uvicorn.Config(create_app(lake), host="127.0.0.1", port=port, log_level="warning"))
        t = threading.Thread(target=server.run, daemon=True); t.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.1)
        try:
            out = subprocess.run([node, str(script), f"http://127.0.0.1:{port}", mode], env={**os.environ, "NODE_PATH": root},
                                 capture_output=True, text=True, timeout=180)
        finally:
            server.should_exit = True; t.join(10)
        assert out.returncode == 0 and out.stdout.strip() == "OK", mode + ": " + out.stdout + out.stderr
