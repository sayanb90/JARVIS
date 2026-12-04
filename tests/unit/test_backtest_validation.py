"""Backtester validation (SCRUM-221): the random-entry baseline, cost sensitivity, breakdowns, the run manifest, the data check and the sweep, on
synthetic markets where the right answer is known."""

import json
import math
from datetime import date

import numpy as np
import pandas as pd
import pytest

from backtester import datacheck, report, spec, sweep, validate
from backtester.engine import Backtest, Result, Trade
from signals.options.core import INDEX_SYMBOL
from tests.unit.test_backtester import DAYS, FUT, LOT, make_signal, minutes

ENTRIES = (29, 149, 269)                       # the signal fires at these minutes; the market rises for the 25 minutes after each, and falls otherwise


def path_with_edge(n=375):
    step = np.full(n, -1.0)
    for m in ENTRIES:
        step[m + 1:m + 31] = 3.0
    return 24100 + np.concatenate([[0.0], np.cumsum(step[1:])])


def random_walk(seed, n=375):
    return 24100 + np.concatenate([[0.0], np.cumsum(np.random.default_rng(seed).normal(0, 3, n - 1))])


def write_lake(root, paths):
    for d, p in zip(DAYS, paths):
        ts = minutes(d)
        folder = root / "bars" / "interval=1m" / f"date={d}"
        folder.mkdir(parents=True)
        frames = [pd.DataFrame({"ts": ts, "symbol": sym, "open": p, "high": p + 1, "low": p - 1, "close": p, "volume": 100, "oi": 1000,
                                "market": "IN"}) for sym in (INDEX_SYMBOL["NIFTY"], FUT)]
        pd.concat(frames).to_parquet(folder / "bars.parquet", index=False)
    inst = root / "instruments"
    inst.mkdir(parents=True)
    pd.DataFrame([{"symbol": FUT, "underlying": "NIFTY", "instrument_type": "FUT", "strike": np.nan, "expiry": "2026-11-26", "lot_size": LOT}]
                 ).to_parquet(inst / "fo_expired.parquet", index=False)


CONFIG = {"name": "edge", "underlying": "NIFTY", "broker": "zerodha", "instrument": {"kind": "future", "side": "buy"},
          "entry": {"all": [{"signal": "trend", "column": "z", "op": ">", "value": 1.0}], "window": ["09:15", "15:00"], "max_trades_per_day": 3},
          "exit": {"stop_loss_pct": 0.01, "max_hold_minutes": 25, "flat_at": "15:15"},
          "fills": {"half_spread_fut_bps": 0.0, "half_spread_opt_pct": 0.0}}


def world(tmp_path, paths, signal_minutes):
    write_lake(tmp_path / "lake", paths)
    make_signal(tmp_path / "store", {m: 2.0 for m in signal_minutes})
    return tmp_path / "lake", tmp_path / "store"


def backtest(lake, store, cfg=CONFIG):
    bt = Backtest(spec.from_dict(cfg), lake, store, DAYS[0], DAYS[-1])
    return bt, bt.run()


# ---------------------------------------------------------------------------------------------- 1. random entries
def test_a_signal_with_an_edge_beats_every_random_entry_and_says_so(tmp_path):
    lake, store = world(tmp_path, [path_with_edge()] * 2, ENTRIES)
    bt, res = backtest(lake, store)
    assert len(res.trades) == 6 and all(t.gross > 0 for t in res.trades)
    b = validate.random_baseline(bt, res, n=30, seed=1)
    assert b["percentile"] == 1.0 and b["p_value"] == pytest.approx(1 / 31, abs=1e-4) and b["verdict"].startswith("beats random")
    assert b["random_net_p95"] < b["strategy_net"] and 0 < b["entry_rate"] < 0.05
    assert b["random_trades_mean"] > 0                                                  # the coin did trade, at about the real rule's rate


def test_a_signal_with_no_information_is_not_mistaken_for_an_edge(tmp_path):
    rng = np.random.default_rng(7)
    fires = sorted(rng.choice(np.arange(20, 330), 3, replace=False))                    # minutes picked with no regard to the price
    lake, store = world(tmp_path, [random_walk(11), random_walk(12)], fires)
    bt, res = backtest(lake, store)
    b = validate.random_baseline(bt, res, n=30, seed=1)
    assert b["p_value"] > 0.05 and b["verdict"].startswith("NOT distinguishable")


def test_the_baseline_is_reproducible_and_leaves_the_real_backtest_untouched(tmp_path):
    lake, store = world(tmp_path, [path_with_edge()] * 2, ENTRIES)
    bt, res = backtest(lake, store)
    checks = bt.entry_checks
    a, b = validate.random_baseline(bt, res, n=5, seed=3), validate.random_baseline(bt, res, n=5, seed=3)
    assert a == b and bt.entry_checks == checks and len(res.trades) == 6


# ---------------------------------------------------------------------------------------------- 2. costs and spread
def test_cost_sensitivity_matches_the_spread_paid_by_hand(tmp_path):
    lake, store = world(tmp_path, [path_with_edge()] * 2, ENTRIES)
    cfg = {**CONFIG, "fills": {"half_spread_fut_bps": 2.0, "half_spread_opt_pct": 0.0}}
    _, res = backtest(lake, store, cfg)
    hs = 2e-4
    spread = sum((t.entry_price * hs / (1 + hs) + t.exit_price * hs / (1 - hs)) * t.qty for t in res.trades)
    net, costs = sum(t.net for t in res.trades), sum(t.costs for t in res.trades)
    c = validate.cost_sensitivity(res)
    assert c["spread"] == pytest.approx(spread, abs=0.01) and c["net"] == pytest.approx(net, abs=0.01)
    assert c["net_at_spread_x"]["2"] == pytest.approx(net - spread, abs=0.02) and c["net_at_spread_x"]["0.5"] == pytest.approx(net + spread / 2, abs=0.02)
    assert c["breakeven_spread_multiple"] == pytest.approx(1 + net / spread, abs=1e-3)
    assert c["breakeven_extra_cost_per_trade"] == pytest.approx(net / 6, abs=0.01)
    assert c["friction_share_of_gross"] == pytest.approx((costs + spread) / (net + costs + spread), abs=1e-4)


# ---------------------------------------------------------------------------------------------- 3. statistics
def _trade(day, net, minute=60, held=20):
    t0 = minutes(day)[minute]
    t = Trade(day, FUT, "future", 1, 1, 1, t0, t0, 100.0, 1.0, 1.0, 1.0, exit_at=t0 + pd.Timedelta(minutes=held), exit_price=100.0 + net,
              exit_reason="x", expiry=date(2026, 11, 26))
    return t


def test_drawdown_sharpe_and_streaks_on_a_known_series():
    days = [date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26)]
    nets = [100.0, -50.0, -50.0, 200.0]
    res = Result(spec.from_dict(CONFIG), trades=[_trade(d, n) for d, n in zip(days, nets)], days=days)
    s = report.summary(res)
    assert s["max_drawdown"] == pytest.approx(-100.0)
    assert s["sharpe_daily_annualised"] == pytest.approx(np.mean(nets) / np.std(nets, ddof=1) * math.sqrt(250), abs=1e-3)
    b = validate.breakdown(res)
    assert b["losing_streak_trades"] == 2 and b["losing_streak_days"] == 2
    assert b["time_in_market"] == pytest.approx(4 * 20 / (4 * 375), abs=1e-4) and b["avg_minutes_held"] == 20
    assert b["by_month"] == {"2026-11": {"trades": 4, "net": 200.0, "win_rate": 0.5, "avg_net": 50.0}}
    assert set(b["by_days_to_expiry"]) == {"0 (expiry day)", "1", "2-3"} and b["by_entry_hour_ist"]["10"]["trades"] == 4


# ---------------------------------------------------------------------------------------------- 4-5. manifest and data check, through the command line
def write_config(tmp_path):
    """CONFIG, as the TOML file a person would write."""
    p = tmp_path / "s.toml"
    p.write_text('''name = "edge"
underlying = "NIFTY"
broker = "zerodha"
[instrument]
kind = "future"
side = "buy"
[entry]
all = [{ signal = "trend", column = "z", op = ">", value = 1.0 }]
window = ["09:15", "15:00"]
max_trades_per_day = 3
[exit]
stop_loss_pct = 0.01
max_hold_minutes = 25
[fills]
half_spread_fut_bps = 0.0
''')
    return p


def test_every_run_writes_a_manifest_and_a_data_check(tmp_path, capsys):
    lake, store = world(tmp_path, [path_with_edge()] * 2, ENTRIES)
    cfg = write_config(tmp_path)
    from backtester.__main__ import main
    assert main(["run", "--config", str(cfg), "--from", str(DAYS[0]), "--to", str(DAYS[1]), "--lake", str(lake), "--store", str(store),
                 "--out", str(tmp_path / "out"), "--force", "--baseline", "20", "--seed", "1"]) == 0
    out = tmp_path / "out" / f"edge-{DAYS[0]}-{DAYS[1]}"
    m = json.loads((out / "manifest.json").read_text())
    assert m["config_hash"] == spec.config_hash(spec.load_dict(cfg)) and m["signal_versions"] == {"trend": "v1"}
    assert m["from"] == str(DAYS[0]) and m["cost_rates"]["broker"] == "zerodha" and "commit" in m and m["baseline_runs"] == 20
    s = json.loads((out / "summary.json").read_text())
    assert s["random_baseline"]["percentile"] == 1.0 and s["data_check"]["trend.z"]["days_without_data"] == 0
    assert {"cost_sensitivity", "breakdown"} <= set(s) and (out / "data_check.csv").exists()
    assert "VERDICT: beats random" in capsys.readouterr().err


def test_a_day_without_the_signal_is_reported_as_a_gap(tmp_path, capsys):
    write_lake(tmp_path / "lake", [path_with_edge()] * 2)
    make_signal(tmp_path / "store", {m: 2.0 for m in ENTRIES}, days=[DAYS[0]])            # the second day has no signal at all
    bt = Backtest(spec.from_dict(CONFIG), tmp_path / "lake", tmp_path / "store", DAYS[0], DAYS[-1])
    per_day, cover = datacheck.check(bt)
    assert cover["trend.z"]["days_without_data"] == 1 and cover["trend.z"]["missing_days"] == [str(DAYS[1])]
    assert any(n.startswith("DATA GAP trend.z: 1 of 2 days") for n in datacheck.notes(cover))
    from backtester.__main__ import main
    cfg = write_config(tmp_path)
    assert main(["check", "--config", str(cfg), "--from", str(DAYS[0]), "--to", str(DAYS[1]), "--lake", str(tmp_path / "lake"),
                 "--store", str(tmp_path / "store"), "--force"]) == 1


# ---------------------------------------------------------------------------------------------- 6. the sweep
def test_the_sweep_runs_every_combination_and_logs_every_trial(tmp_path):
    lake, store = world(tmp_path, [path_with_edge()] * 2, ENTRIES)
    trials = tmp_path / "trials.jsonl"
    grid = {"entry.all.0.value": [1.0, 3.0], "exit.max_hold_minutes": [10, 25]}
    table = sweep.run(CONFIG, grid, lake, store, DAYS[0], DAYS[-1], trials)
    assert len(table) == 4 and len(sweep.read_trials(trials)) == 4
    best = table.iloc[0]
    assert best["param:entry.all.0.value"] == 1.0 and best["param:exit.max_hold_minutes"] == 25 and best["trades"] == 6
    assert (table[table["param:entry.all.0.value"] == 3.0]["trades"] == 0).all()        # z never passes 3: no trade
    recs = sweep.read_trials(trials)
    assert len({r["config_hash"] for r in recs}) == 4 and len({r["family_hash"] for r in recs}) == 1 and recs[0]["of"] == 4
    sweep.run(CONFIG, {"exit.max_hold_minutes": [25]}, lake, store, DAYS[0], DAYS[-1], trials)
    assert len(sweep.read_trials(trials)) == 5                                           # the log keeps every try, across sweeps


def test_the_grid_is_capped_and_a_wrong_path_is_refused(tmp_path):
    with pytest.raises(ValueError, match="9 combinations, more than the cap of 4"):
        sweep.expand({"a": [1, 2, 3], "b": [1, 2, 3]}, cap=4)
    with pytest.raises(ValueError, match="more than the cap of 500"):
        sweep.expand({"a": list(range(30)), "b": list(range(30))}, cap=10_000)
    with pytest.raises(KeyError):
        sweep.apply(CONFIG, "entry.all.5.value", 1.0)
    with pytest.raises(KeyError):
        sweep.apply(CONFIG, "entry.nope.value", 1.0)
    assert sweep.apply(CONFIG, "exit.stop_loss_pct", 0.02)["exit"]["stop_loss_pct"] == 0.02 and CONFIG["exit"]["stop_loss_pct"] == 0.01
