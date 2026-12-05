"""The shared rule evaluator (SCRUM-242): the backtester makes every decision through backtester/rules.py and still gives, byte for byte, the
results stored before the evaluator existed; stepping the rules by hand over a day's rows gives the backtester's entries and exits."""

import json
from datetime import time

import pandas as pd
import pytest

from backtester import rules, spec
from backtester.engine import Backtest
from tests.unit import rules_golden
from tests.unit.test_backtester import DAYS, LOT, make_lake, make_signal, minutes, strat


def test_the_engine_gives_the_stored_results_byte_for_byte(tmp_path):
    want = rules_golden._plain(json.loads(rules_golden.GOLDEN.read_text()))     # the stored copy keeps the commit it was made on (fdd2a46)
    got = json.loads(json.dumps(rules_golden.scenarios(tmp_path), sort_keys=True))
    assert sorted(got) == sorted(want)
    for name in want:
        assert got[name] == want[name], name


def _by_hand(s, bt: Backtest, day):
    """Steps DayRules over the day's decided minutes, as the paper trader will, with the backtester's market: the future's next open as the fill,
    its bars' low and high against the stop and target.  Returns [(time, action, reason, direction, lots)]."""
    dr = rules.DayRules(s, day)
    out, pos = [], None
    fut = bt.prices.bars(bt.prices.choose("future", day, 0.0, None, 0, "nearest", 0)["symbol"], day).set_index("ts", drop=False)
    for b in fut.itertuples(index=False):
        t = b.ts + pd.Timedelta(minutes=1)
        row = bt._row(t)
        if pos is not None:
            hit = None
            if b.ts >= pos["entry_at"]:
                adverse, favourable = (b.low, b.high) if pos["dir"] > 0 else (b.high, b.low)
                hit = "stop" if rules.touched(s, pos["price"], pos["dir"], float(adverse)) == "stop" else (
                    "target" if rules.touched(s, pos["price"], pos["dir"], float(favourable)) == "target" else None)
            d = rules.Decision("exit", hit) if hit else dr.step(t, row, float(b.close), LOT, position=type("P", (), pos)())
            if d.action == "exit":
                out.append((b.ts if hit else t, "exit", d.reason, 0, 0))
                dr.closed(0.0)
                pos = None
            continue
        d = dr.step(t, row, float(b.close), LOT)
        if d.action == "enter":
            fill = fut[fut["ts"] >= t].iloc[0]
            out.append((t, "enter", "", d.direction, d.lots))
            dr.opened()
            pos = {"price": float(fill["open"]), "dir": d.direction, "entry_at": fill["ts"]}
    return out


@pytest.mark.parametrize("exit_cfg, sig", [
    ({"any": [{"signal": "trend", "column": "z", "op": "<", "value": -1.0}], "stop_loss_pct": 0.01}, {30: 2.0, 90: -2.0, 200: 2.0, 260: -2.0}),
    ({"any": [], "stop_loss_pct": 0.002, "max_hold_minutes": 7}, {20: 2.0, 60: 4.0, 120: 1.5}),
    ({"any": [], "stop_loss_pct": 0.02, "take_profit_pct": 0.0004}, {20: 2.0, 100: 2.0}),
])
def test_stepping_the_rules_by_hand_gives_the_backtesters_entries_and_exits(tmp_path, exit_cfg, sig):
    make_lake(tmp_path / "lake", step=0.5)
    make_signal(tmp_path / "store", sig)
    s = strat(entry={"max_trades_per_day": 5}, exit=exit_cfg)
    bt = Backtest(s, tmp_path / "lake", tmp_path / "store", DAYS[0], DAYS[0])
    res = bt.run()
    assert res.trades
    want = []
    for t in res.trades:
        want.append((t.decided_at, "enter", "", t.direction, t.lots))
        want.append((t.exit_at, "exit", t.exit_reason, 0, 0))         # a stop or target: the bar that touched; else the next bar's open
    got = _by_hand(s, bt, DAYS[0])
    assert got == want


def test_the_pure_rules():
    s = strat(exit={"any": [], "stop_loss_pct": 0.01, "take_profit_pct": 0.02},
              entry={"all": [{"signal": "a", "column": "z", "op": ">", "value": 1.0}],
                     "any": [{"signal": "b", "column": "z", "op": "<", "value": 0.0}, {"signal": "c", "column": "z", "op": ">", "value": 5.0}]},
              conviction={"tiers": [{"min_score": 0.0, "scale": 0.5}, {"min_score": 1.0, "scale": 1.0}]})
    assert rules.entry_signal(s, {"a.z": 2.0}) == (False, 0.0)                                  # no `any` condition holds
    ok, score = rules.entry_signal(s, {"a.z": 2.0, "b.z": -2.0})
    assert ok and score == pytest.approx((1.0 + 2.0) / 2)                                       # margins in |value| (or 1 at 0)
    assert rules.entry_signal(s, {"a.z": 2.0, "b.z": -2.0}, {"a.z": 1.0, "b.z": 0.0})[1] == pytest.approx(1.0)   # blended by edge
    assert rules.levels(s, 100.0, 1) == (99.0, 102.0) and rules.levels(s, 100.0, -1) == (101.0, 98.0)
    assert rules.touched(s, 100.0, 1, 99.0) == "stop" and rules.touched(s, 100.0, 1, 102.5) == "target" and rules.touched(s, 100.0, 1, 100.5) is None
    assert rules.touched(s, 100.0, -1, 101.0) == "stop" and rules.touched(s, 100.0, -1, 97.0) == "target"
    z = rules.size(s, 24000.0, LOT, 1.0, 100000.0)
    assert z.lots == int((100000 * 0.6) // (24000 * 0.01 * LOT)) and z.planned_risk == pytest.approx(24000 * 0.01 * LOT * z.lots) and z.why is None
    assert rules.size(s, 24000.0, LOT, 1.0, 100.0).why.startswith("one lot risks")             # the day's budget is nearly spent
    opt = spec.from_dict({**s.raw, "instrument": {"kind": "option", "side": "buy", "right": "CE"}, "exit": {"stop_loss_pct": None}})
    assert rules.size(opt, 100.0, LOT, 1.0, 100000.0).per_unit == 100.0                        # a bought option without a stop risks its premium


def test_the_day_rules_keep_the_budget_the_trade_count_the_window_and_the_flat_time():
    s = strat(entry={"max_trades_per_day": 2, "window": ["09:30", "14:00"]}, exit={"any": [], "stop_loss_pct": 0.01, "flat_at": "15:00"},
              risk={"daily_loss_budget": 100000, "max_trade_fraction": 0.6, "max_lots": 50})
    dr = rules.DayRules(s, DAYS[0])
    at = lambda hh, mm: pd.Timestamp(f"{DAYS[0]} {hh:02d}:{mm:02d}") - pd.Timedelta(hours=5, minutes=30)   # noqa: E731  IST -> naive UTC
    assert not dr.may_enter(at(9, 29)) and dr.may_enter(at(9, 30)) and not dr.may_enter(at(14, 0))
    row = {"trend.z": 2.0}
    d = dr.step(at(10, 0), row, 24000.0, LOT)
    assert d.action == "enter" and d.direction == 1 and d.why is None and d.lots == int((100000 * 0.6) // (24000 * 0.01 * LOT))
    assert dr.step(at(10, 0), {"trend.z": 0.5}, 24000.0, LOT).action == "none"                 # the rule does not hold
    assert dr.step(at(10, 0), row, 24000.0 * 10, LOT).why.startswith("one lot risks")           # cannot be sized: a reason, no entry
    dr.opened()
    pos = type("P", (), {"entry_at": at(10, 1)})()
    assert dr.step(at(10, 30), row, 24000.0, LOT, pos).action == "none"
    assert dr.step(at(15, 0), row, 24000.0, LOT, pos).reason == "flat time"
    dr.closed(-100000.0)                                                                        # the day's budget is spent
    assert dr.budget_left == 0 and not dr.may_enter(at(11, 0))
    dr2 = rules.DayRules(s, DAYS[0])
    dr2.opened()
    dr2.opened()
    assert not dr2.may_enter(at(11, 0))                                                         # the day's trade count


def test_for_live_clamps_the_settings_inside_the_owners_constraints():
    from tests.unit.test_backtest_validation import CONFIG
    st, c = rules.for_live({**CONFIG, "risk": {"max_lots": 50, "daily_loss_budget": 100000}})
    assert st.risk.max_lots == c.max_lots == 2 and st.risk.daily_loss_budget == c.daily_loss_stop
    assert st.exit.flat_at <= c.flat_by and st.entry.window[1] <= time(15, 15)
