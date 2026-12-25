"""The owner's constraints, the reward and the Optuna optimiser (SCRUM-238): option selling is refused, a breach makes a trial infeasible, the
optimiser finds a planted optimum on training data, refuses a span that reaches the test set, and every trial it runs is counted by the deflated
Sharpe."""

import json
from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest

import backtester

from backtester import constraints, optimise, spec, sweep, testset, walkforward
from backtester.__main__ import main
from backtester.constraints import Constraints
from backtester.engine import Result, Trade
from tests.unit.test_backtest_validation import CONFIG, write_config
from tests.unit.test_backtester import FUT, LOT
from tests.unit.test_walk_forward import DAYS, WF, market, weekdays

TIGHT = {**CONFIG, "exit": {**CONFIG["exit"], "stop_loss_pct": 0.001}}       # 1 lot risks Rs 1,807 at the stop: inside the default limits
HOLD = {"exit.max_hold_minutes": {"low": 5, "high": 60, "int": True}}
IST = timedelta(hours=5, minutes=30)


def trade(day, at="10:00", minutes=10, net=100.0, lots=1, risk=1000.0) -> Trade:
    entry = pd.Timestamp(datetime.combine(day, time.fromisoformat(at)) - IST)            # naive UTC, as the engine keeps them
    return Trade(day=day, symbol=FUT, kind="future", direction=1, lots=lots, lot_size=LOT, decided_at=entry, entry_at=entry,
                 entry_price=24000.0, score=1.0, size_scale=1.0, planned_risk=risk, exit_at=entry + pd.Timedelta(minutes=minutes),
                 exit_price=24000.0 + net / (lots * LOT), exit_reason="signal")


def result(trades, days) -> Result:
    return Result(spec.from_dict(CONFIG), trades=trades, days=list(days))


# ---------------------------------------------------------------------------------------------- the rules
def test_option_selling_is_refused_by_the_strategy_settings_and_futures_may_still_be_sold():
    sell = {**CONFIG, "instrument": {"kind": "option", "side": "sell", "right": "PE", "strike": "atm"}, "exit": {"stop_loss_pct": 0.3}}
    with pytest.raises(ValueError, match="option selling is not allowed"):
        spec.from_dict(sell)
    assert spec.from_dict({**CONFIG, "instrument": {"kind": "future", "side": "sell"}}).instrument.direction == -1
    assert spec.from_dict({**CONFIG, "instrument": {"kind": "option", "side": "buy", "right": "PE", "strike": "atm"}}).instrument.kind == "option"


def test_the_owners_limits_are_the_defaults_and_a_strategy_may_only_tighten_them():
    owner = constraints.load(constraints.FILE)
    assert owner == Constraints() and constraints.load() == Constraints()                 # the file and the built-in defaults agree
    assert (owner.max_drawdown, owner.max_risk_per_trade, owner.max_premium_per_trade, owner.max_lots, owner.max_total_lots, owner.max_hold_minutes,
            owner.flat_by, owner.max_trades_per_day, owner.daily_loss_stop, owner.cvar_alpha, owner.cvar_lambda) == \
           (100000, None, 15000, 2, 4, 375, time(15, 15), 5, 20000, 0.05, 0.5)          # the owner's numbers of 15 Dec 2026 (SCRUM-338)
    t = constraints.tighten(owner, {"max_lots": 1, "flat_by": "15:00", "max_risk_per_trade": 8000})
    assert t.max_lots == 1 and t.flat_by == time(15, 0) and t.daily_loss_stop == 20000 and t.max_risk_per_trade == 8000
    with pytest.raises(ValueError, match="looser than the owner's limit"):
        constraints.tighten(owner, {"max_lots": 3})
    with pytest.raises(ValueError, match="unknown setting"):
        constraints.tighten(owner, {"max_leverage": 3})
    with pytest.raises(ValueError, match="looser"):                                       # caught when the strategy is read, not at optimisation
        spec.from_dict({**CONFIG, "constraints": {"daily_loss_stop": 50000}})


def test_clamp_brings_every_limit_the_engine_enforces_inside_the_constraints():
    cfg = {**CONFIG, "risk": {"daily_loss_budget": 100000, "max_trade_fraction": 0.6, "max_lots": 50},
           "entry": {**CONFIG["entry"], "max_trades_per_day": 9, "window": ["09:15", "15:25"]},
           "exit": {**CONFIG["exit"], "max_hold_minutes": None, "flat_at": "15:25"}}
    out = constraints.clamp(cfg, Constraints(max_risk_per_trade=2000))
    assert out["risk"] == {"daily_loss_budget": 20000, "max_trade_fraction": 0.6, "max_lots": 2, "size_by": "lots", "max_premium": 15000,
                           "max_risk": 2000}                                        # lots by conviction; the daily stop no longer sizes a trade
    assert out["entry"]["max_trades_per_day"] == 5 and out["entry"]["window"] == ["09:15", "15:15"]
    assert out["exit"]["max_hold_minutes"] == constraints.DEFAULT_HOLD_MINUTES == 180 and out["exit"]["flat_at"] == "15:15"
    assert cfg["risk"]["max_lots"] == 50                                                  # a copy: the caller's settings are untouched
    st = spec.from_dict(out)
    assert st.risk.max_lots == 2 and st.exit.flat_at == time(15, 15)


# ---------------------------------------------------------------------------------------------- feasibility and the reward
def test_a_breach_makes_a_trial_infeasible_whatever_it_earned():
    c = Constraints()
    d = weekdays(date(2026, 1, 5), 12)
    cases = {                                                                              # limit: (trades, the constraints they run under)
        "max_lots": ([trade(d[0], lots=3, net=50000)], c),
        "max_risk_per_trade": ([trade(d[0], risk=12000, net=50000)], Constraints(max_risk_per_trade=10000)),     # only when a cap is set
        "max_total_lots": ([trade(d[0], "10:00", 30, lots=2, net=9000), trade(d[0], "10:10", 30, lots=2, net=9000),
                            trade(d[0], "10:15", 5, lots=1, net=9000)], c),
        "max_hold_minutes": ([trade(d[0], "09:30", 300, net=50000)], Constraints(max_hold_minutes=240)),   # 375 cannot be held before 15:15
        "flat_by": ([trade(d[0], "15:10", 20, net=50000)], c),
        "max_trades_per_day": ([trade(d[0], f"1{i}:00", 5, net=9000) for i in range(6)], c),
        "daily_loss_stop": ([trade(d[0], net=-20200), trade(d[1], net=80000)], c),
        "max_drawdown": ([trade(d[i], net=-19000) for i in range(6)] + [trade(d[6], net=200000)], c),
    }
    for limit, (trades, lim) in cases.items():
        r = constraints.reward(result(trades, d), lim)
        assert not r["feasible"] and any(x.startswith(limit) for x in r["reasons"]), (limit, r["reasons"])
        assert [x.split(":")[0] for x in r["reasons"]] == [limit], (limit, r["reasons"])          # and only that limit
    edge = [trade(d[0], "10:00", 241, net=100), trade(d[1], "15:00", 16, net=100),            # one minute of grace for the next bar's fill
            trade(d[2], "10:00", 30, lots=2), trade(d[2], "10:30", 30, lots=2)]               # an exit and an entry in the same minute
    assert constraints.reward(result(edge, d), c)["feasible"]
    assert constraints.reward(result([], d), c)["reasons"] == ["trades: 0, fewer than 1"]


def test_the_reward_is_net_less_half_the_cvar_of_the_worst_days():
    d = weekdays(date(2026, 1, 5), 20)
    trades = [trade(x, net=1000) for x in d[:19]] + [trade(d[19], net=-2000)]
    r = constraints.reward(result(trades, d), Constraints())
    assert r["feasible"] and r["days"] == 20 and r["net"] == pytest.approx(17000)
    assert r["cvar"] == pytest.approx(2000) and r["reward"] == pytest.approx(17000 - 0.5 * 2000)    # worst 5 % of 20 days: one day
    assert backtester.reward(result(trades, d), Constraints()) == r and r["mean_daily_net"] == pytest.approx(850)
    assert constraints.cvar([5, 7, 9], 0.05) == 0 and constraints.cvar([-4, -2, 1, 3], 0.5) == pytest.approx(3)


# ---------------------------------------------------------------------------------------------- the optimiser
def test_the_optimiser_finds_a_planted_optimum_and_logs_every_trial(tmp_path):
    lake, store = market(tmp_path)                       # the market rises for 30 minutes after each signal, then falls: the best hold is ~30
    trials = tmp_path / "trials.jsonl"
    out = optimise.run(TIGHT, HOLD, lake, store, DAYS[0], DAYS[-1], trials, n_trials=25, seed=3, c=Constraints())
    best = out["best"]
    assert out["trials"] == 25 and out["feasible"] >= 20
    assert 28 <= best["params"]["exit.max_hold_minutes"] <= 32, out["table"].head()
    assert best["score"]["feasible"] and best["score"]["reward"] == out["table"]["reward"].max()
    assert best["config"]["risk"]["max_lots"] == 2 and best["config"]["risk"]["daily_loss_budget"] == 20000    # clamped before it ran
    log = sweep.read_trials(trials)
    assert len(log) == 25 and {t["kind"] for t in log} == {"opt"} and all("reward" in t and "breaches" in t for t in log)
    assert {t["trial_id"] for t in log} == set(out["table"]["trial_id"]) and best["trial_id"] in {t["trial_id"] for t in log}
    assert all(t["family_hash"] == spec.config_hash(TIGHT) for t in log)
    assert all(spec.config_hash(t["config"]) == t["config_hash"] for t in log)                 # the full settings of every try (SCRUM-368)


def test_a_seeded_search_repeats_and_its_trials_are_clamped_before_they_run():
    d = weekdays(date(2026, 1, 5), 10)
    seen = []

    def evaluate(cfg):                                   # a stand-in backtest: earns most at a 30-minute hold
        hold = cfg["exit"]["max_hold_minutes"]
        seen.append(cfg)
        return result([trade(x, net=1000 - 5 * (hold - 30) ** 2) for x in d], d)
    a = optimise.search(TIGHT, {"exit.max_hold_minutes": {"low": 5, "high": 400, "int": True}}, evaluate, n_trials=15, seed=7, c=Constraints())
    b = optimise.search(TIGHT, {"exit.max_hold_minutes": {"low": 5, "high": 400, "int": True}}, evaluate, n_trials=15, seed=7, c=Constraints())
    assert [r["params"] for r in a["trials"]] == [r["params"] for r in b["trials"]] and a["best"]["params"] == b["best"]["params"]
    assert all(cfg["exit"]["max_hold_minutes"] <= 375 and cfg["risk"]["max_lots"] == 2 for cfg in seen)    # 400 asked for, 375 run


def test_an_infeasible_space_reports_no_best(tmp_path):
    lake, store = market(tmp_path, turn=0)               # the market falls after every signal: each trial loses, past a Rs 1 drawdown limit
    out = optimise.run(TIGHT, HOLD, lake, store, DAYS[0], DAYS[-1], tmp_path / "t.jsonl", n_trials=6, c=Constraints(max_drawdown=1,
                                                                                                                      daily_loss_stop=1))
    assert out["feasible"] == 0 and out["best"] is None and "no trial stayed inside the constraints" in out["note"]
    assert (out["table"]["breaches"].str.len() > 0).all()


def test_a_span_reaching_the_test_set_is_refused_before_any_backtest(tmp_path, monkeypatch):
    lake, store = market(tmp_path)
    ts = tmp_path / "ts.toml"
    ts.write_text(f"[test_set]\nstart = {DAYS[-3]}\nend = {DAYS[-1]}\n")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(ts))
    trials = tmp_path / "t.jsonl"
    with pytest.raises(testset.Sealed):
        optimise.run(TIGHT, HOLD, lake, store, DAYS[0], DAYS[-1], trials, n_trials=3)
    assert not trials.exists()
    cfg = write_config(tmp_path)
    args = ["optimise", "--config", str(cfg), "--space", json.dumps(HOLD), "--lake", str(lake), "--store", str(store), "--out", str(tmp_path / "o"),
            "--trials", str(trials), "--max-trials", "3", "--force"]
    assert main([*args, "--from", str(DAYS[0]), "--to", str(DAYS[-1])]) == 4 and not trials.exists()
    assert main([*args, "--from", str(DAYS[0]), "--to", str(DAYS[-4])]) == 0                            # the days before the test set
    with pytest.raises(SystemExit):                                                                    # and there is no --final to offer
        main([*args, "--from", str(DAYS[0]), "--to", str(DAYS[-4]), "--final"])
    assert len(sweep.read_trials(trials)) == 3


def test_the_trial_cap_and_a_bad_space_are_refused(tmp_path, capsys):
    lake, store = market(tmp_path)
    with pytest.raises(ValueError, match="between 1 and 100"):
        optimise.search(TIGHT, HOLD, lambda cfg: None, n_trials=101)
    for bad, why in (({}, "empty"), ({"exit.stop_loss_pct": {"low": 0.01, "high": 0.001}}, "low must be below high"),
                     ({"exit.stop_loss_pct": {"low": 0, "high": 0.01, "log": True}}, "log scale"),
                     ({"exit.nope.x": [1, 2]}, "not in the settings")):
        with pytest.raises((ValueError, KeyError), match=why):
            optimise.search(TIGHT, bad, lambda cfg: None, n_trials=3)
    cfg = write_config(tmp_path)
    assert main(["optimise", "--config", str(cfg), "--space", json.dumps(HOLD), "--from", str(DAYS[0]), "--to", str(DAYS[-1]), "--lake", str(lake),
                 "--store", str(store), "--max-trials", "500", "--force"]) == 2
    assert "between 1 and 100" in capsys.readouterr().err


# ---------------------------------------------------------------------------------------------- the deflated Sharpe and walk-forward
def test_every_optimiser_trial_is_counted_by_the_deflated_sharpe(tmp_path):
    lake, store = market(tmp_path)
    trials = tmp_path / "t.jsonl"
    optimise.run(TIGHT, HOLD, lake, store, DAYS[0], DAYS[5], trials, n_trials=12, c=Constraints())
    distinct = {t["config_hash"] for t in sweep.read_trials(trials)}
    tried = walkforward.family_sharpes(trials, spec.config_hash(TIGHT), "edge")
    assert len(distinct) > 5 and len(tried) == len(distinct)
    wf = walkforward.run(TIGHT, {}, lake, store, DAYS[0], DAYS[-1], trials, **{**WF, "baseline": 0})
    assert wf["deflated_sharpe"]["trials"] >= len(distinct)                               # the optimiser's tries are paid for


def test_walk_forward_can_search_each_training_window_with_the_optimiser(tmp_path):
    lake, store = market(tmp_path)
    trials = tmp_path / "t.jsonl"
    wf = walkforward.run(TIGHT, {}, lake, store, DAYS[0], DAYS[-1], trials, **{**WF, "baseline": 0}, search="optuna", space=HOLD, opt_trials=12,
                         constraints=Constraints())
    assert wf["settings"]["search"] == "optuna" and wf["settings"]["objective"] == "reward" and wf["settings"]["constraints"]["max_lots"] == 2
    assert len(wf["windows"]) == 5 and all(w["tried"] == 12 and w["train_feasible"] for w in wf["windows"])
    assert all(20 <= w["chosen"]["exit.max_hold_minutes"] <= 40 for w in wf["windows"])
    log = sweep.read_trials(trials)
    train = [t for t in log if t["kind"] == "wf-train"]
    assert len(train) == 60 and all(t["search"] == "optuna" and "reward" in t for t in train)
    assert wf["oos"]["net"] > 0 and wf["oos_constraints"]["feasible"] and wf["gate"]["checks"]["inside_constraints"]
    with pytest.raises(ValueError, match="not both"):
        walkforward.run(TIGHT, {"exit.max_hold_minutes": [10]}, lake, store, DAYS[0], DAYS[-1], trials, **WF, search="optuna", space=HOLD)
