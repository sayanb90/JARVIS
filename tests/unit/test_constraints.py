"""The owner's risk limits as reworked on 15 Dec 2026 (SCRUM-338): futures sized in lots with a required stop and no rupee cap per trade, a bought
option's risk is its premium (at most Rs 15,000), the daily loss stop only stops new entries, and every strategy gets a time stop."""

import copy
from datetime import date, datetime, time

import pandas as pd
import pytest

from backtester import constraints, rules, spec

LOT = 75
FUT = {"name": "fut", "underlying": "NIFTY", "broker": "zerodha", "instrument": {"kind": "future", "side": "buy"},
       "entry": {"all": [{"signal": "trend", "column": "z", "op": ">", "value": 1.0}], "window": ["09:15", "15:00"], "max_trades_per_day": 3},
       "exit": {"stop_loss_pct": 0.004, "flat_at": "15:15"},
       "risk": {"daily_loss_budget": 5000, "max_trade_fraction": 1.0, "max_lots": 2}}            # what the 13 Dec agent run wrote
OPT = {**copy.deepcopy(FUT), "name": "opt", "instrument": {"kind": "option", "side": "buy", "right": "CE", "strike": "atm"},
       "exit": {"stop_loss_pct": 0.3, "flat_at": "15:15"}}


def owner(cfg, c=None):
    """The strategy as research runs and the paper trader run it: clamped inside the owner's limits."""
    c = c or constraints.load()
    return spec.from_dict(constraints.clamp(cfg, c))


def test_the_owner_file_holds_the_15_dec_numbers():
    c = constraints.load()
    assert (c.daily_loss_stop, c.max_drawdown, c.max_lots, c.max_premium_per_trade, c.max_hold_minutes) == (20000, 100000, 2, 15000, 375)
    assert c.max_risk_per_trade is None                                    # futures are sized in lots, not rupees


def test_a_04_pct_stop_on_one_nifty_lot_is_no_longer_skipped():
    """13 Dec: one lot at 24,000 with a 0.4 % stop risks Rs 7,200, and the old clamp capped a trade at the Rs 5,000 daily stop: every entry skipped."""
    st = owner(FUT)
    full = rules.size(st, 24000.0, LOT, 1.0, budget_left=st.risk.daily_loss_budget)
    assert full.why is None and full.lots == 2 and full.planned_risk == pytest.approx(2 * 24000 * 0.004 * LOT)
    half = rules.size(st, 24000.0, LOT, 0.5, budget_left=st.risk.daily_loss_budget)
    assert half.lots == 1                                                  # conviction picks 1 or 2 lots
    old = rules.size(spec.from_dict(FUT), 24000.0, LOT, 1.0, budget_left=5000)
    assert old.lots == 0 and "more than the 5,000 allowed" in old.why      # the budget sizing, unchanged for strategies outside the limits


def test_the_daily_stop_blocks_the_next_entry_but_never_caps_a_trade():
    cfg = copy.deepcopy(FUT)
    cfg["risk"].pop("daily_loss_budget")                                   # no budget of its own: the owner's Rs 20,000 stop applies
    st = owner(cfg)
    assert st.risk.daily_loss_budget == 20000
    day = rules.DayRules(st, date(2026, 12, 16))
    t = pd.Timestamp(datetime(2026, 12, 16, 5, 0))                         # 10:30 IST
    day.realised = -19000.0
    assert day.may_enter(t)
    assert day.size(24000.0, LOT, 1.0).lots == 2                           # only Rs 1,000 of the day is left, the trade is still 2 lots
    day.realised = -20000.0
    assert not day.may_enter(t)


def test_a_futures_strategy_without_a_stop_is_refused():
    bad = copy.deepcopy(FUT)
    bad["exit"].pop("stop_loss_pct")
    with pytest.raises(ValueError, match="needs exit.stop_loss_pct"):
        owner(bad)


def test_a_bought_option_above_the_premium_limit_is_skipped_and_one_below_is_sized_to_fit():
    st = owner(OPT)
    assert st.risk.max_premium == 15000
    dear = rules.size(st, 250.0, LOT, 1.0, budget_left=20000)              # Rs 18,750 for one lot
    assert dear.lots == 0 and "above the Rs 15,000 limit" in dear.why
    one = rules.size(st, 150.0, LOT, 1.0, budget_left=20000)               # Rs 11,250 a lot: two would cost 22,500, one fits
    assert one.why is None and one.lots == 1
    two = rules.size(st, 90.0, LOT, 1.0, budget_left=20000)                # Rs 6,750 a lot: two fit
    assert two.lots == 2 and two.planned_risk == pytest.approx(2 * 90 * 0.3 * LOT)


def test_every_strategy_gets_a_time_stop_at_most_the_session():
    assert owner(FUT).exit.max_hold_minutes == constraints.DEFAULT_HOLD_MINUTES == 180
    long = copy.deepcopy(FUT)
    long["exit"]["max_hold_minutes"] = 600
    assert owner(long).exit.max_hold_minutes == 375
    short = copy.deepcopy(FUT)
    short["exit"]["max_hold_minutes"] = 120
    assert owner(short).exit.max_hold_minutes == 120


def test_a_strategy_may_tighten_but_never_loosen_and_may_add_a_rupee_cap():
    loose = {**FUT, "constraints": {"daily_loss_stop": 50000}}
    with pytest.raises(ValueError, match="looser than the owner's limit"):
        constraints.for_config(loose)
    capped = {**FUT, "constraints": {"max_risk_per_trade": 8000}}
    st = owner(capped, constraints.for_config(capped))
    z = rules.size(st, 24000.0, LOT, 1.0, budget_left=20000)
    assert z.lots == 1 and z.planned_risk <= 8000                         # Rs 7,200 a lot: one fits under the strategy's own cap


def test_an_option_trade_that_paid_more_than_the_limit_is_a_breach():
    from backtester.engine import Result, Trade
    c = constraints.load()
    t0 = pd.Timestamp("2026-12-16 05:00")
    trade = Trade(date(2026, 12, 16), "NIFTY_CE", "option", 1, 2, LOT, t0, t0, 120.0, 1.0, 1.0, 120 * LOT * 2)
    trade.exit_at, trade.exit_price = t0 + pd.Timedelta(minutes=30), 130.0
    res = Result(strategy=owner(OPT), trades=[trade], days=[date(2026, 12, 16)])
    assert any(b.startswith("max_premium_per_trade") for b in constraints.breaches(res, c))   # 2 x 75 x 120 = Rs 18,000



def test_a_straddle_may_cost_up_to_its_own_limit_one_lot_only():
    """Owner, 22 Dec 2026 (SCRUM-355): one lot of an ATM NIFTY straddle costs about Rs 17,700 to 25,400, so the Rs 15,000 limit blocked most."""
    cfg = {**copy.deepcopy(OPT), "instrument": {"kind": "option", "side": "buy", "right": "straddle", "strike": "atm"}}
    st = owner(cfg)
    assert st.risk.max_premium == 30000 and st.risk.max_lots == 1
    one = rules.size(st, 330.0, LOT, 1.0, budget_left=20000)               # Rs 24,750 a lot
    assert one.why is None and one.lots == 1
    assert rules.size(st, 90.0, LOT, 1.0, budget_left=20000).lots == 1     # a cheap one is still one lot
    dear = rules.size(st, 410.0, LOT, 1.0, budget_left=20000)              # Rs 30,750
    assert dear.lots == 0 and "above the Rs 30,000 limit" in dear.why
    assert owner(OPT).risk.max_premium == 15000 and owner(OPT).risk.max_lots == 2       # a single option is as before
    own = {**cfg, "constraints": {"max_premium_per_trade": 9000}}          # a strategy's own tighter cap holds for its straddles too
    assert owner(own, constraints.for_config(own)).risk.max_premium == 9000
    with pytest.raises(ValueError, match="looser than the owner's limit"):
        constraints.for_config({**cfg, "constraints": {"max_premium_straddle": 40000}})


def test_the_breach_check_uses_the_straddles_own_limit():
    from backtester.engine import Result, Trade
    c, t0 = constraints.load(), pd.Timestamp("2026-12-16 05:00")

    def breached(right, price):
        t = Trade(date(2026, 12, 16), "NIFTY", "option", 1, 1, LOT, t0, t0, price, 1.0, 1.0, price * LOT)
        t.exit_at, t.exit_price, t.right = t0 + pd.Timedelta(minutes=30), price, right
        return any(b.startswith("max_premium") for b in constraints.breaches(Result(strategy=owner(OPT), trades=[t], days=[t.day]), c))
    assert not breached("straddle", 330.0) and breached("straddle", 410.0) and breached("CE", 330.0)
