"""Why a backtest skipped entries (SCRUM-340): one count per reason in the summary's skipped_by_reason, the rupees behind a risk or premium skip,
and a plain sentence in notes when more than half the entry signals were skipped (on 13 Dec 2026 a run said "skipped": 1494 with empty notes)."""

import pytest

from backtester import report
from tests.unit.test_backtester import DAYS, LOT, make_lake, make_signal, run, strat


def summary(tmp_path, s, d1=DAYS[0]):
    return report.summary(run(tmp_path, s, d1=d1))


def test_risk_above_the_limit_is_counted_with_its_rupees_and_explained_in_a_sentence(tmp_path):
    make_lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {i: 2.0 for i in range(30, 60)})                 # 30 decided minutes in a row want to enter
    s = strat(risk={"daily_loss_budget": 5000, "max_trade_fraction": 1.0}, exit={"stop_loss_pct": 0.004})
    out = summary(tmp_path, s)
    assert out["trades"] == 0 and out["skipped_by_reason"] == {"risk_above_limit": 30}
    d = out["skipped_detail"]["risk_above_limit"]
    assert d["count"] == 30 and d["limit_rs"] == 5000 and d["one_lot_rs_median"] == pytest.approx((24100 + 0.5 * 46) * 0.004 * LOT, abs=1)
    assert any(n.startswith("30 of 30 entry signals skipped; 30 because each planned to risk about Rs 7,2") and "above the Rs 5,000 limit" in n
               for n in out["notes"])


def test_premium_above_the_limit_is_counted_for_a_bought_option(tmp_path):
    make_lake(tmp_path / "lake", step=0.0)
    make_signal(tmp_path / "store", {30: 2.0})
    s = strat(instrument={"kind": "option", "side": "buy", "right": "CE", "strike": "atm"}, exit={"stop_loss_pct": 0.3},
              risk={"size_by": "lots", "max_lots": 2, "max_premium": 5000})
    out = summary(tmp_path, s)
    assert out["skipped_by_reason"] == {"premium_above_limit": 1}
    assert out["skipped_detail"]["premium_above_limit"] == {"count": 1, "one_lot_rs_median": round((100 + 0.1 * 31) * LOT), "limit_rs": 5000}
    assert any("one lot's premium was about Rs 7,732, above the Rs 5,000 limit" in n for n in out["notes"])


def test_signals_outside_the_entry_window_are_counted_once_per_onset(tmp_path):
    make_lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {5: 2.0, 6: 2.0, 7: 2.0, 20: 2.0})               # 09:20-09:22 and 09:35 IST: two onsets, before the window
    out = summary(tmp_path, strat(entry={"window": ["10:00", "11:00"]}))
    assert out["trades"] == 0 and out["skipped_by_reason"] == {"outside_window": 2}
    assert any("2 of 2 entry signals skipped; 2 because the entry signal came outside the entry window 10:00-11:00 IST" in n for n in out["notes"])


def test_signals_after_the_days_trades_are_used_are_counted(tmp_path):
    make_lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {30: 2.0, 40: -2.0, 60: 2.0, 90: 2.0})
    out = summary(tmp_path, strat())                                                  # max_trades_per_day = 1
    assert out["trades"] == 1 and out["skipped_by_reason"] == {"max_trades_reached": 2}
    assert any("because the day's 1 trades were already used" in n for n in out["notes"])


def test_signals_after_the_daily_stop_are_counted(tmp_path):
    make_lake(tmp_path / "lake", fut_over={35: {"open": 23000.0, "low": 22990.0}})    # a gap through the stop: the day's loss passes the budget
    make_signal(tmp_path / "store", {30: 2.0, 60: 2.0, 90: 2.0})
    s = strat(risk={"daily_loss_budget": 20000, "max_trade_fraction": 1.0}, entry={"max_trades_per_day": 5})
    out = summary(tmp_path, s)
    assert out["trades"] == 1 and out["worst_day"] < -20000 and out["skipped_by_reason"] == {"daily_stop_reached": 2}
    assert any("because the day's loss had reached the Rs 20,000 stop" in n for n in out["notes"])


def test_an_option_with_no_price_is_counted(tmp_path):
    make_lake(tmp_path / "lake")                                                      # lists calls only
    make_signal(tmp_path / "store", {30: 2.0})
    out = summary(tmp_path, strat(instrument={"kind": "option", "side": "buy", "right": "PE", "strike": "atm"}, exit={"stop_loss_pct": 0.3}))
    assert out["skipped_by_reason"] == {"no_option_price": 1} and any("there was no option price to fill at" in n for n in out["notes"])


def test_decisions_without_a_signal_value_are_counted_and_flagged(tmp_path):
    make_lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {30: 2.0}, sid="other")                          # the strategy reads "trend", which is not there
    res = run(tmp_path, strat(), d1=DAYS[0])
    out = report.summary(res)
    window = res.window_decisions
    assert window == 344 and out["skipped_by_reason"] == {"no_signal": window}        # decided at 09:16 ... 14:59 IST (bar closes), flat all day
    assert any(f"the entry signals had no value at {window} of {window} decisions in the entry window" in n for n in out["notes"])


def test_no_sentence_when_most_entry_signals_became_trades(tmp_path):
    make_lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {30: 2.0, 40: -2.0, 60: 2.0})
    out = summary(tmp_path, strat(entry={"max_trades_per_day": 1}))
    assert out["skipped_by_reason"] == {"max_trades_reached": 1} and out["trades"] == 1
    assert not any("entry signals skipped" in n for n in out["notes"])                  # 1 of 2: not more than half


def test_the_random_baseline_runs_count_nothing(tmp_path):
    from backtester.engine import Backtest
    from backtester.validate import _RandomEntries
    make_lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {5: 2.0, 30: 2.0})
    bt = Backtest(strat(entry={"window": ["09:30", "15:00"]}), tmp_path / "lake", tmp_path / "store", DAYS[0], DAYS[0])
    assert bt.run().blocked == {"outside_window": 1}
    rnd = _RandomEntries(bt, 0.5, [0.0], 1).run()
    assert rnd.blocked == {} and rnd.no_signal == 0 and rnd.window_decisions == 0
