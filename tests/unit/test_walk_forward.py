"""Walk-forward validation, the sealed test set, the deflated Sharpe ratio and the promotion gate (SCRUM-153), on synthetic markets where the right
answer is known."""

import json
import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from backtester import deflated, spec, sweep, testset, walkforward
from backtester.engine import Backtest
from signals.options.core import INDEX_SYMBOL
from tests.unit.test_backtest_validation import CONFIG, ENTRIES, path_with_edge, write_config
from tests.unit.test_backtester import FUT, LOT, make_signal, minutes


def weekdays(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = weekdays(date(2026, 10, 1), 14)                     # all before the future's expiry (26 Nov)


def reversed_edge(n=375):
    """After each signal the market falls: the edge of the first days, turned against the strategy."""
    step = np.full(n, 1.0)
    for m in ENTRIES:
        step[m + 1:m + 31] = -3.0
    return 24100 + np.concatenate([[0.0], np.cumsum(step[1:])])


def write_lake(root, days, paths):
    for d, p in zip(days, paths):
        folder = root / "bars" / "interval=1m" / f"date={d}"
        folder.mkdir(parents=True)
        pd.concat([pd.DataFrame({"ts": minutes(d), "symbol": sym, "open": p, "high": p + 1, "low": p - 1, "close": p, "volume": 100, "oi": 1000,
                                 "market": "IN"}) for sym in (INDEX_SYMBOL["NIFTY"], FUT)]).to_parquet(folder / "bars.parquet", index=False)
    inst = root / "instruments"
    inst.mkdir(parents=True)
    pd.DataFrame([{"symbol": FUT, "underlying": "NIFTY", "instrument_type": "FUT", "strike": np.nan, "expiry": "2026-11-26", "lot_size": LOT}]
                 ).to_parquet(inst / "fo_expired.parquet", index=False)


def market(tmp_path, turn=None):
    """14 days; the signal fires at ENTRIES every day.  Up to `turn` the market rises after it, from `turn` on it falls."""
    turn = len(DAYS) if turn is None else turn
    write_lake(tmp_path / "lake", DAYS, [path_with_edge() if i < turn else reversed_edge() for i in range(len(DAYS))])
    make_signal(tmp_path / "store", {m: 2.0 for m in ENTRIES}, days=DAYS)
    return tmp_path / "lake", tmp_path / "store"


WF = dict(train="4D", test="2D", embargo=1, baseline=5, min_trades=5, min_days=5)


# ---------------------------------------------------------------------------------------------- windows
def test_windows_step_through_history_with_an_embargo_and_never_overlap():
    days = weekdays(date(2023, 1, 2), 800)
    ws = walkforward.windows(days, "12M", "3M", embargo=5)
    assert len(ws) >= 8
    for w in ws:
        gap = days.index(w.test[0]) - days.index(w.train[-1]) - 1
        assert gap == 5 and w.train[-1] < w.test[0]
        assert (pd.Timestamp(w.train[0]) + pd.DateOffset(months=12)).date() > w.train[-1]       # a year of train, no more
    tests = [d for w in ws for d in w.test]
    assert len(tests) == len(set(tests)) and tests == sorted(tests)                            # the test windows tile forward, no day twice
    with pytest.raises(ValueError, match="overlap"):
        walkforward.windows(days, "12M", "3M", step="1M")
    with pytest.raises(ValueError):
        walkforward.windows(days, "12X", "3M")


def test_a_test_window_ends_before_the_next_one_starts_across_holidays():
    """SCRUM-411: a test window is 3 calendar months from its own first day, the next one starts 5 sessions after its train.  Where holidays and
    weekends move the two apart, both held the same day (5 Jan 2026 in the stored combo_score), and its trades counted twice."""
    shut = {date(2024, 1, 22), date(2024, 1, 26), date(2024, 3, 8), date(2024, 3, 25), date(2024, 3, 29), date(2024, 4, 11), date(2024, 4, 17),
            date(2024, 5, 1), date(2024, 5, 20), date(2024, 6, 17), date(2024, 7, 17), date(2024, 8, 15), date(2024, 10, 2), date(2024, 11, 1),
            date(2024, 11, 15), date(2024, 12, 25), date(2025, 2, 26), date(2025, 3, 14), date(2025, 3, 31), date(2025, 4, 10), date(2025, 4, 14),
            date(2025, 4, 18), date(2025, 5, 1), date(2025, 8, 15), date(2025, 8, 27), date(2025, 10, 2), date(2025, 10, 21), date(2025, 10, 22),
            date(2025, 11, 5), date(2025, 12, 25)}
    days = [d for d in weekdays(date(2024, 1, 1), 640) if d not in shut]
    seen = 0
    for start in range(120):                                                                   # the overlap depends on the first day
        ws = walkforward.windows(days[start:], "12M", "3M", embargo=5)
        seen += len(ws)
        for w, nxt in zip(ws, ws[1:]):
            assert w.test[-1] < nxt.test[0]
        for w in ws:
            assert days.index(w.test[0]) - days.index(w.train[-1]) - 1 == 5                    # the train and the embargo are untouched
    assert seen > 200


def test_sizes_in_mixed_units_do_not_overlap_either():
    days = weekdays(date(2024, 1, 1), 400)
    ws = walkforward.windows(days, "6M", "3M", step="20D", embargo=5)                          # the unit check cannot compare 20D with 3M
    tests = [d for w in ws for d in w.test]
    assert len(ws) > 5 and len(tests) == len(set(tests)) and tests == sorted(tests)
    assert [w.i for w in ws] == list(range(len(ws))) and all(w.test for w in ws)


def test_purged_kfold_drops_train_days_whose_labels_reach_into_the_test_fold():
    days = weekdays(date(2024, 1, 1), 100)
    for train, test in walkforward.purged_kfold(days, k=5, horizon=3, embargo=2):
        a, b = days.index(test[0]), days.index(test[-1])
        for d in train:
            j = days.index(d)
            assert j < a - 3 or j > b + 2                                                     # purged before, embargoed after
        assert not set(train) & set(test)


# ---------------------------------------------------------------------------------------------- no look-ahead
class Spy(Backtest):
    calls: list = []

    def run_day(self, day, res):
        Spy.calls.append((self.d0, self.d1, day))
        return super().run_day(day, res)


def test_no_test_day_is_seen_while_the_settings_are_chosen(tmp_path):
    lake, store = market(tmp_path)
    Spy.calls = []
    grid = {"exit.max_hold_minutes": [15, 25]}
    wf = walkforward.run(CONFIG, grid, lake, store, DAYS[0], DAYS[-1], tmp_path / "trials.jsonl", backtest_cls=Spy, **WF)
    assert len(wf["windows"]) == 5
    for w in wf["windows"]:
        t0, t1 = date.fromisoformat(w["train_from"]), date.fromisoformat(w["train_to"])
        s0 = date.fromisoformat(w["test_from"])
        seen = [day for a, b, day in Spy.calls if (a, b) == (t0, t1)]
        assert seen and max(seen) == t1 and DAYS.index(s0) - DAYS.index(max(seen)) - 1 == 1    # train runs stop an embargo day before the test
        assert len(seen) == 4 * len(grid["exit.max_hold_minutes"])                             # every combination, on the train days only
    log = sweep.read_trials(tmp_path / "trials.jsonl")
    assert sum(t["kind"] == "wf-train" for t in log) == 10 and sum(t["kind"] == "wf-test" for t in log) == 5
    assert all(spec.config_hash(t["config"]) == t["config_hash"] for t in log)                 # the full settings of every try (SCRUM-368)


def test_the_settings_chosen_are_the_best_on_train_and_their_neighbours_are_reported(tmp_path):
    lake, store = market(tmp_path)
    grid = {"exit.max_hold_minutes": [10, 20, 30]}
    wf = walkforward.run(CONFIG, grid, lake, store, DAYS[0], DAYS[-1], tmp_path / "t.jsonl", **WF)
    # the market rises for 30 minutes after each signal: holding longest earns most on every train window
    assert all(w["chosen"] == {"exit.max_hold_minutes": 30} and w["neighbourhood"]["neighbours"] == 1 for w in wf["windows"])
    w = wf["windows"][0]                                                                         # the same choice as a plain sweep of that train window
    table = sweep.run(CONFIG, grid, lake, store, date.fromisoformat(w["train_from"]), date.fromisoformat(w["train_to"]), tmp_path / "x.jsonl")
    assert table.iloc[0]["param:exit.max_hold_minutes"] == 30 and table.iloc[0]["net"] == pytest.approx(w["train"]["net"])


# ---------------------------------------------------------------------------------------------- the gate
def test_a_strategy_that_works_out_of_sample_passes_the_trade_and_net_checks(tmp_path):
    lake, store = market(tmp_path)
    wf = walkforward.run(CONFIG, {}, lake, store, DAYS[0], DAYS[-1], tmp_path / "t.jsonl", **WF)
    g = wf["gate"]
    assert wf["oos"]["net"] > 0 and g["checks"]["oos_net_positive"] and g["checks"]["enough_trades"]
    assert wf["random_baseline"]["runs"] == 5 and wf["random_baseline"]["percentile"] == 1.0
    assert not g["checks"]["beats_random"] and not g["promotable"]                             # 5 random runs cannot give p < 0.05: no shortcut
    assert any("random entries" in r for r in g["reasons"])


def test_a_strategy_that_shines_in_sample_but_loses_out_of_sample_is_not_promotable(tmp_path):
    lake, store = market(tmp_path, turn=8)                                                      # the edge turns against the rule on day 8
    wf = walkforward.run(CONFIG, {}, lake, store, DAYS[0], DAYS[-1], tmp_path / "t.jsonl", **{**WF, "baseline": 0})
    assert wf["windows"][0]["train"]["net"] > 0                                                 # tuned on the good days ...
    assert wf["oos"]["net"] < 0                                                                 # ... judged on the days after
    g = wf["gate"]
    assert not g["promotable"] and not g["checks"]["oos_net_positive"] and not g["checks"]["beats_random"]
    assert any(r.startswith("out-of-sample net") for r in g["reasons"])


def test_the_gate_passes_only_when_every_check_holds():
    good = {"net": 1000, "trades": 100, "days": 200}
    base = {"p_value": 0.01}
    assert walkforward.gate(good, base, {"dsr": 0.97, "trials": 9})["promotable"]
    assert not walkforward.gate(good, base, {"dsr": 0.90, "trials": 9})["promotable"]
    assert not walkforward.gate(good, {"p_value": 0.2}, {"dsr": 0.99})["promotable"]
    assert not walkforward.gate({**good, "trades": 10}, base, {"dsr": 0.99})["promotable"]


# ---------------------------------------------------------------------------------------------- deflated Sharpe
def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def test_the_probabilistic_and_deflated_sharpe_match_a_hand_computation():
    # normal returns: PSR = Phi(SR sqrt(T-1) / sqrt(1 + SR^2 / 2))
    assert deflated.psr(0.1, 250) == pytest.approx(phi(0.1 * math.sqrt(249) / math.sqrt(1 + 0.5 * 0.01)), abs=1e-9)
    # negative skew and fat tails make the same Sharpe less certain
    hand = phi(0.1 * math.sqrt(249) / math.sqrt(1 + 1 * 0.1 + (6 - 1) / 4 * 0.01))
    assert deflated.psr(0.1, 250, skew=-1, kurt=6) == pytest.approx(hand, abs=1e-9) and hand < deflated.psr(0.1, 250)
    # the best of 100 tries whose Sharpes vary by 0.05^2: 0.05 ((1-g) Phi^-1(0.99) + g Phi^-1(1 - 1/(100 e)))
    g = 0.5772156649015329
    assert deflated.expected_max_sharpe(0.05 ** 2, 100) == pytest.approx(0.05 * ((1 - g) * 2.326348 + g * 2.680327), abs=1e-5)
    assert deflated.expected_max_sharpe(0.01, 1) == 0.0
    # deflating: the same daily series is judged against a higher bar when more tries were made
    rng = np.random.default_rng(3)
    daily = rng.normal(0.15, 1.0, 400)
    one = deflated.deflated_sharpe(daily, [0.15])
    many = deflated.deflated_sharpe(daily, list(rng.normal(0.0, 0.05, 200)))
    assert one["trials"] == 1 and one["dsr"] == one["psr_vs_zero"]
    assert many["trials"] == 200 and many["sr_star_daily"] > 0.1 and many["dsr"] < one["dsr"]


def test_the_trial_count_comes_from_every_distinct_setting_in_the_family(tmp_path):
    log = tmp_path / "t.jsonl"
    for h, s in [("a", 1.0), ("a", 2.0), ("b", 1.5), ("c", None)]:
        sweep.log_trial(log, {"kind": "sweep", "strategy": "edge", "family_hash": "F", "config_hash": h, "sharpe_daily_annualised": s})
    sweep.log_trial(log, {"kind": "sweep", "strategy": "other", "family_hash": "G", "config_hash": "z", "sharpe_daily_annualised": 3.0})
    sweep.log_trial(log, {"kind": "test", "strategy": "edge"})
    sweep.log_trial(log, {"kind": "holdout", "strategy": "edge", "config_hash": "h"})              # a look before SCRUM-234
    got = walkforward.family_sharpes(log, "F", "edge")
    assert len(got) == 3 and got[0] == pytest.approx(1.0 / math.sqrt(250))                    # a, b, c once each; not the other family


# ---------------------------------------------------------------------------------------------- the test set, through the command line
def test_the_test_set_is_refused_unless_final_and_every_final_look_is_logged(tmp_path, monkeypatch, capsys):
    lake, store = market(tmp_path)
    cfg = write_config(tmp_path)
    ts = tmp_path / "testset.toml"
    ts.write_text(f"[test_set]\nstart = {DAYS[5]}\nend = {DAYS[8]}\n")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(ts))
    assert (testset.load().start, testset.load().end) == (DAYS[5], DAYS[8])
    from backtester.__main__ import main
    common = ["--config", str(cfg), "--lake", str(lake), "--store", str(store), "--out", str(tmp_path / "out"), "--force"]
    for cmd in (["run", "--baseline", "0"], ["check"]):
        for d0, d1 in ((DAYS[0], DAYS[-1]), (DAYS[0], DAYS[5]), (DAYS[8], DAYS[-1]), (DAYS[6], DAYS[7])):
            assert main(cmd + common + ["--from", str(d0), "--to", str(d1)]) == 4, (cmd, d0, d1)
    assert "sealed test set" in capsys.readouterr().err
    trials = tmp_path / "out" / "trials.jsonl"
    assert not trials.exists()
    assert main(["run", "--baseline", "0"] + common + ["--from", str(DAYS[0]), "--to", str(DAYS[4])]) == 0      # before: training data
    assert main(["run", "--baseline", "0"] + common + ["--from", str(DAYS[9]), "--to", str(DAYS[-1])]) == 0     # after: open again
    assert main(["run", "--baseline", "0", "--final"] + common + ["--from", str(DAYS[0]), "--to", str(DAYS[-1])]) == 0
    looks = [t for t in sweep.read_trials(trials) if t["kind"] == "test"]
    assert len(looks) == 1 and looks[0]["test_start"] == str(DAYS[5]) and looks[0]["test_end"] == str(DAYS[8]) and looks[0]["command"] == "run"
    capsys.readouterr()
    assert main(["test-set"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert (shown["start"], shown["end"]) == (str(DAYS[5]), str(DAYS[8])) and set(shown["tracks"]) == {"1", "2"}


def test_walkforward_builds_windows_on_each_side_of_the_test_set_never_across_it(tmp_path, monkeypatch, capsys):
    lake, store = market(tmp_path)
    cfg = write_config(tmp_path)
    ts = tmp_path / "testset.toml"
    ts.write_text(f"[test_set]\nstart = {DAYS[5]}\nend = {DAYS[8]}\n")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(ts))
    from backtester.__main__ import main
    common = ["--config", str(cfg), "--lake", str(lake), "--store", str(store), "--out", str(tmp_path / "out"), "--force", "--train", "2D",
              "--validation", "1D", "--embargo", "0", "--baseline", "0", "--min-trades", "1", "--min-days", "1"]
    assert main(["walkforward"] + common + ["--from", str(DAYS[0]), "--to", str(DAYS[-1])]) == 0
    s = json.loads((tmp_path / "out" / f"wf-edge-{DAYS[0]}-{DAYS[-1]}" / "summary.json").read_text())
    wins = s["walk_forward"]["windows"]
    assert s["walk_forward"]["settings"]["spans"] == [[str(DAYS[0]), str(DAYS[4])], [str(DAYS[9]), str(DAYS[-1])]]
    assert len(wins) == 6 and [w["window"] for w in wins] == list(range(6))
    for w in wins:
        days = [date.fromisoformat(w[k]) for k in ("train_from", "train_to", "test_from", "test_to")]
        assert not any(DAYS[5] <= d <= DAYS[8] for d in days), w                        # nothing inside the test set
        assert all(d <= DAYS[4] for d in days) or all(d >= DAYS[9] for d in days), w    # and no window across it
    trials = sweep.read_trials(tmp_path / "out" / "trials.jsonl")
    assert trials and not any(t["kind"] == "test" for t in trials)
    assert all(not (DAYS[5] <= date.fromisoformat(t["from"]) <= DAYS[8]) for t in trials if t.get("from"))
    assert main(["walkforward"] + common + ["--from", str(DAYS[6]), "--to", str(DAYS[7])]) == 4     # wholly inside: nothing open
    assert "sealed test set" in capsys.readouterr().err


def test_the_walkforward_command_writes_the_judged_result_the_gate_and_the_windows(tmp_path, capsys):
    lake, store = market(tmp_path)
    cfg = write_config(tmp_path)
    grid = tmp_path / "g.toml"
    grid.write_text('[grid]\n"exit.max_hold_minutes" = [15, 25]\n')
    from backtester.__main__ import main
    assert main(["walkforward", "--config", str(cfg), "--grid", str(grid), "--from", str(DAYS[0]), "--to", str(DAYS[-1]), "--lake", str(lake),
                 "--store", str(store), "--out", str(tmp_path / "out"), "--force", "--train", "4D", "--test", "2D", "--embargo", "1",
                 "--baseline", "19", "--min-trades", "5", "--min-days", "5"]) == 0
    folder = tmp_path / "out" / f"wf-edge-{DAYS[0]}-{DAYS[-1]}"
    s = json.loads((folder / "summary.json").read_text())
    assert s["trades"] > 0 and s["random_baseline"]["p_value"] == pytest.approx(0.05) and s["deflated_sharpe"]["trials"] == 2
    assert s["walk_forward"]["settings"]["combinations"] == 2 and len(s["walk_forward"]["windows"]) == 5
    assert set(s["gate"]["checks"]) == {"oos_net_positive", "beats_random", "deflated_sharpe", "enough_trades", "enough_days"}
    assert len(pd.read_csv(folder / "windows.csv")) == 5 and (folder / "manifest.json").exists() and (folder / "trades.csv").exists()
    err = capsys.readouterr().err
    assert "PROMOTABLE" in err and "the test set is still sealed" in err
