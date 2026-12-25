"""The research tools (SCRUM-223): `python -m research ...` on synthetic lakes; the test set and the walk-forward budget are enforced, and a
recommendation is only valid when every number in it is in the trial log."""

import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from backtester import spec
from research import tools
from research.__main__ import main
from tests.unit.test_backtest_validation import CONFIG
from tests.unit.test_walk_forward import DAYS, market, minutes, write_lake


@pytest.fixture(autouse=True)
def research_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")                   # the market-hours guard is tested on its own
    monkeypatch.delenv("JARVIS_AGENT_RUN", raising=False)


def call(capsys, *argv):
    rc = main([str(x) for x in argv])
    return rc, json.loads(capsys.readouterr().out)


def world(tmp_path):
    lake, store = market(tmp_path)
    cfg = tmp_path / "s.json"
    cfg.write_text(json.dumps(CONFIG))
    return ["--lake", lake, "--store", store], cfg


SPAN = ["--from", DAYS[0], "--to", DAYS[-1]]


def test_every_command_answers_in_json(tmp_path, capsys):
    common, cfg = world(tmp_path)
    rc, cat = call(capsys, "signals", *common, *SPAN)
    assert rc == 0 and cat["trading_days"] == len(DAYS) and len(cat["signals"]) > 10
    assert {"id", "family", "columns", "coverage", "version"} <= set(cat["signals"][0])
    rc, bt = call(capsys, "backtest", "--config", cfg, *common, *SPAN, "--baseline", "5")
    assert rc == 0 and bt["summary"]["trades"] > 0 and bt["random_baseline"]["runs"] == 5 and bt["trial_id"]
    rc, sw = call(capsys, "sweep", "--config", cfg, "--grid", '{"exit.max_hold_minutes": [15, 25]}', *common, *SPAN)
    assert rc == 0 and sw["trials"] == 2 and len(sw["trial_ids"]) == 2
    rc, tr = call(capsys, "trials", "--strategy", "edge")
    assert rc == 0 and tr["matching"] == 3 and {t["kind"] for t in tr["trials"]} == {"backtest", "sweep"}
    rc, st = call(capsys, "signal-stats", "--signal", "trend", "--column", "z", *common, *SPAN, "--horizons", "15")
    assert rc == 0 and "15m" in st["horizons"]
    rc, err = call(capsys, "backtest", "--config", tmp_path / "missing.json", *common, *SPAN)
    assert rc == 2 and "error" in err
    with pytest.raises(SystemExit):
        main(["--help"])
    helptext = capsys.readouterr().out
    assert all(c in helptext for c in ("signals", "signal-stats", "trials", "backtest", "sweep", "walkforward", "validate")), helptext[:500]


def test_a_registered_signal_shows_its_columns_and_coverage(tmp_path, capsys):
    from signals import catalogue  # noqa: F401
    from signals.framework import specs
    from tests.unit.test_backtester import make_signal
    sid = specs()[0].id
    common, _ = world(tmp_path)
    make_signal(tmp_path / "store", {5: 1.0}, sid=sid, col="score", days=DAYS[:7])
    rc, cat = call(capsys, "signals", *common, *SPAN)
    row = next(s for s in cat["signals"] if s["id"] == sid)
    assert row["columns"] == ["score"] and row["days_with_data"] == 7 and row["coverage"] == pytest.approx(0.5) and row["version"] == "v1"


def test_the_test_set_is_refused_by_every_command_that_reads_data(tmp_path, capsys, monkeypatch):
    common, cfg = world(tmp_path)
    ts = tmp_path / "testset.toml"
    ts.write_text(f"[test_set]\nstart = {DAYS[5]}\nend = {DAYS[8]}\n")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(ts))
    for cmd in (["backtest", "--config", cfg], ["sweep", "--config", cfg, "--grid", "{}"],
                ["signal-stats", "--signal", "trend", "--column", "z"], ["signals"]):
        rc, out = call(capsys, *cmd, *common, *SPAN)
        assert rc == 2 and "sealed test set" in out["error"], cmd
    rc, out = call(capsys, "walkforward", "--config", cfg, *common, "--from", DAYS[6], "--to", DAYS[7])     # wholly inside
    assert rc == 2 and "sealed test set" in out["error"]
    rc, out = call(capsys, "backtest", "--config", cfg, *common, "--from", DAYS[0], "--baseline", "0")    # default end: the day before
    assert rc == 0 and out["summary"]["trades"] > 0
    assert tools.default_end(DAYS[0]) == DAYS[5] - timedelta(days=1) and tools.default_end(DAYS[9]) == date.today() - timedelta(days=1)
    rc, out = call(capsys, "backtest", "--config", cfg, *common, "--from", DAYS[9], "--to", DAYS[-1], "--baseline", "0")   # after: open
    assert rc == 0 and out["summary"]["trades"] > 0
    rc, out = call(capsys, "walkforward", "--config", cfg, *common, *SPAN, "--train", "2D", "--validation", "1D", "--embargo", "0",
                   "--baseline", "0", "--run", "r1")                                                       # across: split, never inside
    assert rc == 0 and out["spans"] == [[str(DAYS[0]), str(DAYS[4])], [str(DAYS[9]), str(DAYS[-1])]]
    for w in out["windows"]:
        days = [date.fromisoformat(w[k]) for k in ("training_from", "training_to", "validation_from", "validation_to")]
        assert all(d <= DAYS[4] for d in days) or all(d >= DAYS[9] for d in days), w
    rc, cat = call(capsys, "signals", *common, "--from", DAYS[9], "--to", DAYS[-1])
    assert cat["days_by_track"] == {"1": 5, "2": 0} and set(cat["tracks"]) == {"1", "2"}         # synthetic October days: all Track 1
    with pytest.raises(SystemExit):
        main(["backtest", "--config", str(cfg), "--final"])                                      # there is no way to ask for it here


def test_the_walkforward_budget_is_three_per_run_and_every_call_is_logged(tmp_path, capsys):
    common, cfg = world(tmp_path)
    wf = ["walkforward", "--config", cfg, *common, "--from", DAYS[0], "--to", DAYS[7], "--train", "3D", "--test", "2D", "--embargo", "1",
          "--baseline", "0", "--run", "2026-12-05"]
    for left in (2, 1, 0):
        rc, out = call(capsys, *wf)
        assert rc == 0 and out["budget_left"] == left and set(out["gate"]["checks"]) >= {"oos_net_positive", "beats_random"}
    rc, out = call(capsys, *wf)
    assert rc == 2 and "budget spent: 3 of 3" in out["error"]
    rc, other = call(capsys, *wf[:-1], "another-run")
    assert rc == 0                                                                                  # the budget is per agent run
    rc, tr = call(capsys, "trials", "--kind", "walkforward", "--run", "2026-12-05")
    assert tr["matching"] == 3 and all("promotable" in t and t["trial_id"] for t in tr["trials"])
    log = [t for t in tools.read_trials(tools.trials_path()) if t.get("config_hash")]                # SCRUM-368: summary, training and test rows
    assert {t["kind"] for t in log} == {"walkforward", "wf-train", "wf-test"} and all(spec.config_hash(t["config"]) == t["config_hash"] for t in log)


def test_the_market_hours_guard(monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.delenv("JARVIS_RESEARCH_FORCE")
    monkeypatch.setattr(tools, "_now", lambda: datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc))         # a Monday, 10:30 IST
    with pytest.raises(tools.Refused, match="market session"):
        tools.market_hours_guard()
    monkeypatch.setattr(tools, "_now", lambda: datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc))         # a Saturday
    tools.market_hours_guard()


# ---------------------------------------------------------------------------------------------- signal against forward returns
def write_signal(store, values_by_day, sid="trend", col="z"):
    for d, z in values_by_day.items():
        ts = minutes(d)
        folder = store / "signals" / sid / "v1" / "underlying=NIFTY" / f"date={d}"
        folder.mkdir(parents=True)
        pd.DataFrame({"ts": ts, "known_at": ts + pd.Timedelta(minutes=1), col: z}).to_parquet(folder / "part.parquet", index=False)


def test_a_planted_signal_has_monotonic_quintiles_and_noise_does_not(tmp_path):
    rng = np.random.default_rng(5)
    days = DAYS[:8]
    paths = [24100 + np.concatenate([[0.0], np.cumsum(rng.normal(0, 3, 374))]) for _ in days]
    write_lake(tmp_path / "lake", days, paths)
    fwd = {d: np.concatenate([p[15:] - p[:-15], np.zeros(15)]) for d, p in zip(days, paths)}         # the next 15 minutes' move, known now
    write_signal(tmp_path / "store", {d: f + rng.normal(0, 2, len(f)) for d, f in fwd.items()}, sid="planted")
    write_signal(tmp_path / "store", {d: rng.normal(0, 1, 375) for d in days}, sid="noise")
    planted = tools.signal_stats(tmp_path / "lake", tmp_path / "store", "NIFTY", "planted", "z", days[0], days[-1], horizons=(15,))["horizons"]["15m"]
    noise = tools.signal_stats(tmp_path / "lake", tmp_path / "store", "NIFTY", "noise", "z", days[0], days[-1], horizons=(15,))["horizons"]["15m"]
    assert planted["ic"] > 0.5 and planted["quantile_monotonicity"] == 1.0 and planted["top_minus_bottom_bps"] > 10
    q = [x["mean_ret_bps"] for x in planted["quantiles"]]
    assert q == sorted(q)
    assert abs(noise["ic"]) < 0.1 and abs(noise["top_minus_bottom_bps"]) < planted["top_minus_bottom_bps"] / 5


# ---------------------------------------------------------------------------------------------- validating a recommendation
def test_a_recommendation_is_valid_only_when_its_numbers_are_in_the_log(tmp_path, capsys):
    common, cfg = world(tmp_path)
    rc, bt = call(capsys, "backtest", "--config", cfg, *common, *SPAN, "--baseline", "0")
    tid, net, trades = bt["trial_id"], bt["summary"]["net"], bt["summary"]["trades"]

    def rec(**over):
        p = {"title": "edge", "hypothesis": "the market rises after the signal", "config": CONFIG,
             "evidence": [{"trial_id": tid, "metrics": {"net": net, "trades": trades}}], **over}
        return {"run_id": "r1", "summary": "one idea", "proposals": [p]}

    def check(r):
        f = tmp_path / "rec.json"
        f.write_text(json.dumps(r))
        return call(capsys, "validate", "--file", f)

    rc, ok = check(rec())
    assert rc == 0 and ok["valid"] and ok["proposals"][0]["oos_trial"] is None and not ok["proposals"][0]["promotable"]
    rc, bad = check(rec(evidence=[{"trial_id": "nope", "metrics": {"net": net}}]))
    assert rc == 1 and any("not in the trial log" in e for e in bad["errors"])
    rc, bad = check(rec(evidence=[{"trial_id": tid, "metrics": {"net": net * 2}}]))
    assert rc == 1 and any("quotes net" in e for e in bad["errors"])
    other = {**CONFIG, "exit": {**CONFIG["exit"], "max_hold_minutes": 99}}
    rc, bad = check(rec(config=other))
    assert rc == 1 and any("none of the cited trials ran these settings" in e for e in bad["errors"])
    rc, bad = check({"proposals": "x"})
    assert rc == 1 and len(bad["errors"]) >= 3


def test_an_unexpected_error_keeps_the_json_and_adds_its_type_line_and_traceback(tmp_path, capsys, monkeypatch):
    """SCRUM-277: research-evidence printed only {"error": "'t'"} on 7 and 8 Dec 2026; a KeyError looked like a refusal."""
    import research.evidence as ev
    monkeypatch.setattr(tools, "market_hours_guard", lambda: None)
    monkeypatch.setattr(ev, "update", lambda *a, **k: {}["t"])
    rc = main(["evidence", "--underlying", "NIFTY", "--lake", str(tmp_path), "--store", str(tmp_path)])
    cap = capsys.readouterr()
    out = json.loads(cap.out)
    assert rc == 2 and out["error"] == "'t'" and out["type"] == "KeyError"
    assert out["where"].startswith("tests/unit/test_research_tools.py:") and "research/tools.py:" in out["where"]
    assert "Traceback (most recent call last)" in cap.err and "KeyError: 't'" in cap.err


def test_a_refusal_prints_only_its_message(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(tools, "market_hours_guard", lambda: (_ for _ in ()).throw(tools.Refused("the market session is running")))
    rc = main(["evidence", "--underlying", "NIFTY", "--lake", str(tmp_path), "--store", str(tmp_path)])
    cap = capsys.readouterr()
    assert rc == 2 and json.loads(cap.out) == {"error": "the market session is running"} and cap.err == ""


# ---------------------------------------------------------------------------------------------- SCRUM-339: faster backtests, a runtime guard
def test_a_screening_backtest_runs_five_random_entries_and_loads_its_data_once(tmp_path, capsys, monkeypatch):
    from backtester import data, engine
    common, cfg = world(tmp_path)
    loads = {"prices": 0, "panel": 0, "rows": 0}
    real_prices, real_panel, real_to_dict = engine.Prices, engine.signal_panel, pd.DataFrame.to_dict

    def prices(*a, **k):
        loads["prices"] += 1
        return real_prices(*a, **k)

    def panel(*a, **k):
        loads["panel"] += 1
        return real_panel(*a, **k)

    def to_dict(self, orient="dict", *a, **k):
        loads["rows"] += orient == "index"
        return real_to_dict(self, orient, *a, **k)
    monkeypatch.setattr(engine, "Prices", prices)
    monkeypatch.setattr(engine, "signal_panel", panel)
    monkeypatch.setattr(pd.DataFrame, "to_dict", to_dict)
    rc, out = call(capsys, "backtest", *common, *SPAN, "--config", cfg)
    assert rc == 0 and out["random_baseline"]["runs"] == 5
    assert loads == {"prices": 1, "panel": 1, "rows": 1}                    # one load and one row table for the strategy and its 5 random runs
    assert out["runtime"]["estimate"]["runs"] == 6 and out["runtime"]["estimate"]["sessions"] == len(DAYS)
    rc, more = call(capsys, "backtest", *common, *SPAN, "--config", cfg, "--baseline-runs", "8")
    assert rc == 0 and more["random_baseline"]["runs"] == 8


def test_a_backtest_that_cannot_finish_in_time_is_refused_before_it_runs(tmp_path, capsys, monkeypatch):
    common, cfg = world(tmp_path)
    monkeypatch.setattr(tools, "_seconds_per_session", lambda bt: (90.0, 300))       # 300 sessions x 6 runs at 90 s: 2,700 minutes
    ran = []
    monkeypatch.setattr("backtester.engine.Backtest.run", lambda self, log=None: ran.append(1))
    rc, out = call(capsys, "backtest", *common, *SPAN, "--config", cfg)
    assert rc == 2 and "would take about 2700 minutes" in out["error"] and "try --from" in out["error"] and not ran
    rc, out = call(capsys, "sweep", *common, *SPAN, "--config", cfg, "--grid", '{"exit.max_hold_minutes": [10, 20, 30]}')
    assert rc == 2 and "this sweep would take" in out["error"]


def test_the_guard_names_a_range_that_fits():
    with pytest.raises(tools.Refused, match=r"About 16 sessions fit: try --from 2026-05-09"):
        tools.runtime_guard("backtest", 15.0, 400, 6, date(2026, 5, 31))           # 25 minutes / (15 s x 6 runs) = 16 sessions
    est = tools.runtime_guard("backtest", 0.5, 400, 6, date(2026, 5, 31))
    assert est == {"sessions": 400, "seconds_per_session": 0.5, "runs": 6, "minutes": 20.0, "max_minutes": 25}


# ---------------------------------------------------------------------------------------------- SCRUM-336: daily signals per session, --when, few values
from tests.unit.test_walk_forward import weekdays  # noqa: E402

LONG = weekdays(date(2026, 9, 1), 40)


def walks(days, seed=3):
    rng = np.random.default_rng(seed)
    return [24000 + np.concatenate([[0.0], np.cumsum(rng.normal(0, 4, 374))]) for _ in days]


def write_daily(store, rows, sid="daily_sig"):
    """rows: {day: {column: value, ..., 'known_at': Timestamp}} -> one daily row per day, as the nightly writes them."""
    for d, r in rows.items():
        folder = store / "signals" / sid / "v1" / "underlying=NIFTY" / f"date={d}"
        folder.mkdir(parents=True)
        pd.DataFrame([{"date": pd.Timestamp(d), **r}]).to_parquet(folder / "part.parquet", index=False)


def at_utc(d, hh, mm):
    return pd.Timestamp(d) + pd.Timedelta(hours=hh, minutes=mm)


def test_a_daily_signal_is_scored_once_per_session_when_it_is_known(tmp_path, monkeypatch):
    """Known at 15:00 IST (09:30 UTC): the decision is the 09:29 bar's close.  A value that foresees 15:00 -> close scores IC 1 on 'close';
    the same value known after the close moves to the next session and its edge is gone, so nothing is read before its known_at."""
    paths = walks(LONG)
    write_lake(tmp_path / "lake", LONG, paths)
    monkeypatch.setattr(tools, "signal_grid", lambda sid: "daily")
    i15 = 9 * 60 + 29 - (3 * 60 + 45)                                  # the 09:29 UTC bar: its close is 15:00 IST
    foresight = {d: p[-1] / p[i15] - 1 for d, p in zip(LONG, paths)}
    write_daily(tmp_path / "store", {d: {"z": v, "known_at": at_utc(d, 9, 30)} for d, v in foresight.items()})
    out = tools.signal_stats(tmp_path / "lake", tmp_path / "store", "NIFTY", "daily_sig", "z", LONG[0], LONG[-1], horizons=(30, "close"))
    assert out["sampling"] == "per_session" and out["sessions"] == len(LONG)
    assert out["horizons"]["close"]["samples"] == len(LONG) and out["horizons"]["close"]["ic"] == 1.0
    write_daily(tmp_path / "late", {d: {"z": v, "known_at": at_utc(d, 10, 10)} for d, v in foresight.items()})
    late = tools.signal_stats(tmp_path / "lake", tmp_path / "late", "NIFTY", "daily_sig", "z", LONG[0], LONG[-1], horizons=("close",))
    assert late["sessions"] == len(LONG) - 1                               # the last day's value is known after the range ends
    assert abs(late["horizons"]["close"]["ic"]) < 0.5


def test_at_samples_a_minute_signal_once_per_session_at_that_ist_time(tmp_path):
    paths = walks(LONG[:12])
    write_lake(tmp_path / "lake", LONG[:12], paths)
    write_signal(tmp_path / "store", {d: np.arange(375, dtype=float) for d in LONG[:12]}, sid="clock")
    out = tools.signal_stats(tmp_path / "lake", tmp_path / "store", "NIFTY", "clock", "z", LONG[0], LONG[11], horizons=(15,), at="10:00")
    assert out["sampling"] == "per_session" and out["sessions"] == 12
    # at 10:00 IST (04:30 UTC) the newest known value is the 04:29 bar's (index 44): one session, one sample, all equal
    assert out["horizons"]["15m"]["by_value"] == [{"value": 44.0, "samples": 12, **{k: out["horizons"]["15m"]["by_value"][0][k]
                                                                                    for k in ("mean_ret_bps", "hit_rate")}}]


def test_when_keeps_only_the_sessions_that_meet_the_condition_and_refuses_an_unknown_column(tmp_path, monkeypatch):
    paths = walks(LONG)
    write_lake(tmp_path / "lake", LONG, paths)
    monkeypatch.setattr(tools, "signal_grid", lambda sid: "daily")
    expiry = {d: i % 5 == 3 for i, d in enumerate(LONG)}
    write_daily(tmp_path / "store", {d: {"z": float(i), "is_expiry": expiry[d], "known_at": at_utc(d, 9, 30)} for i, d in enumerate(LONG)})
    out = tools.signal_stats(tmp_path / "lake", tmp_path / "store", "NIFTY", "daily_sig", "z", LONG[0], LONG[-1], horizons=("close",),
                             when="is_expiry==true")
    assert out["sessions"] == sum(expiry.values()) == 8 and out["when"] == "is_expiry==true"
    low = tools.signal_stats(tmp_path / "lake", tmp_path / "store", "NIFTY", "daily_sig", "z", LONG[0], LONG[-1], horizons=("close",),
                             when="z<10")
    assert low["sessions"] == 10
    with pytest.raises(tools.Refused, match="its columns are z, is_expiry"):
        tools.signal_stats(tmp_path / "lake", tmp_path / "store", "NIFTY", "daily_sig", "z", LONG[0], LONG[-1], when="expiry==true")


def test_a_column_with_few_values_gets_a_table_per_value_that_matches_a_hand_count(tmp_path, monkeypatch):
    paths = walks(LONG)
    write_lake(tmp_path / "lake", LONG, paths)
    monkeypatch.setattr(tools, "signal_grid", lambda sid: "daily")
    rng = np.random.default_rng(9)
    sig = {d: float(rng.choice([-1, 0, 1])) for d in LONG}
    write_daily(tmp_path / "store", {d: {"signal": v, "known_at": at_utc(d, 9, 30)} for d, v in sig.items()})
    out = tools.signal_stats(tmp_path / "lake", tmp_path / "store", "NIFTY", "daily_sig", "signal", LONG[0], LONG[-1], horizons=("close",))
    i15 = 9 * 60 + 29 - (3 * 60 + 45)
    ret = {d: (p[-1] / p[i15] - 1) * 1e4 for d, p in zip(LONG, paths)}
    table = {row["value"]: row for row in out["horizons"]["close"]["by_value"]}
    for v in (-1.0, 0.0, 1.0):
        mine = [ret[d] for d in LONG if sig[d] == v]
        assert table[v]["samples"] == len(mine)
        assert table[v]["mean_ret_bps"] == pytest.approx(np.mean(mine), abs=1e-3)
        assert table[v]["hit_rate"] == pytest.approx(np.mean([r > 0 for r in mine]), abs=1e-3)
    assert "note" not in out["horizons"]["close"] or "too few" not in out["horizons"]["close"]["note"]


def test_a_minute_signal_with_few_values_is_tabled_not_refused(tmp_path):
    write_lake(tmp_path / "lake", LONG[:6], walks(LONG[:6]))
    write_signal(tmp_path / "store", {d: np.tile([-1.0, 0.0, 1.0], 125) for d in LONG[:6]}, sid="band")
    out = tools.signal_stats(tmp_path / "lake", tmp_path / "store", "NIFTY", "band", "z", LONG[0], LONG[5], horizons=(15,))
    h = out["horizons"]["15m"]
    assert out["sampling"] == "per_minute" and [r["value"] for r in h["by_value"]] == [-1.0, 0.0, 1.0]
    assert sum(r["samples"] for r in h["by_value"]) == h["samples"] > 2000


def test_the_brief_catalogue_is_one_line_per_signal_and_small(tmp_path, capsys):
    common, _ = world(tmp_path)
    rc, out = call(capsys, "signals", *common, *SPAN, "--brief")
    assert rc == 0 and out["format"] == "id | grid | coverage | columns"
    assert all(line.count(" | ") == 3 for line in out["signals"]) and len(json.dumps(out)) < 8000
    rc, one = call(capsys, "signals", *common, *SPAN, "--brief", "--ids", "noise_band,vix_regime")
    assert [line.split(" | ")[0] for line in one["signals"]] == ["noise_band", "vix_regime"]


def test_signal_stats_scores_a_column_against_the_move_the_options_priced(tmp_path, capsys):
    """SCRUM-337: a column that knows the size of the next hour's move has a positive IC against |move| / implied move, and none against the
    signed return's sign; days with no ATM row are counted and left out; --target move_vs_implied defaults to 60/120/180 minutes."""
    days = LONG[:10]
    paths = walks(days)
    write_lake(tmp_path / "lake", days, paths)
    size = {}
    for d, p in zip(days, paths):
        a = np.full(len(p), np.nan)
        a[:-60] = np.abs(p[60:] / p[:-60] - 1)
        size[d] = a
    write_signal(tmp_path / "store", size, sid="bigmove")
    for d in days[1:]:                                                                     # the first day has no implied volatility
        folder = tmp_path / "store" / "derived" / "atm" / "underlying=NIFTY" / f"date={d}"
        folder.mkdir(parents=True)
        pd.DataFrame({"ts": minutes(d), "iv7": 16.0}).to_parquet(folder / "part.parquet", index=False)
    lake, store = ["--lake", tmp_path / "lake", "--store", tmp_path / "store"], tmp_path / "store"
    rc, out = call(capsys, "signal-stats", *lake, "--signal", "bigmove", "--column", "z", "--from", days[0], "--to", days[-1],
                   "--target", "move_vs_implied")
    assert rc == 0 and out["target"] == "move_vs_implied" and list(out["horizons"]) == ["60m", "120m", "180m"]
    assert out["decisions_without_implied_vol"] == 375 - 60                                   # day one's minutes with a value
    h = out["horizons"]["60m"]
    assert h["ic"] > 0.95 and h["samples"] == 9 * (375 - 60)
    signed = tools.signal_stats(tmp_path / "lake", store, "NIFTY", "bigmove", "z", days[0], days[-1], horizons=(60,))
    assert signed["target"] == "return" and abs(signed["horizons"]["60m"]["ic"]) < 0.3 and "decisions_without_implied_vol" not in signed
    with pytest.raises(tools.Refused, match="one of return, abs_move, move_vs_implied"):
        tools.signal_stats(tmp_path / "lake", store, "NIFTY", "bigmove", "z", days[0], days[-1], target="straddle")
