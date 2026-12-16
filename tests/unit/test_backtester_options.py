"""Options backtests for 2-3 hour holds (SCRUM-341): bought calls, puts and long straddles end to end on a lake of option minutes, the premium stop and
the time stop, costs on the premium (brokerage per order, STT on the sale, exchange charges), measured half-spreads with the fixed one as the
fallback, the expiry-day rule, and the example configs."""

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from backtester import report, spec, spreads
from backtester.engine import Backtest
from signals.options.core import INDEX_SYMBOL
from tests.unit.test_backtester import bars, make_signal, minutes
from trading.costs import fill_cost

DAY, EXP_DAY = date(2026, 11, 24), date(2026, 11, 26)         # a Tuesday, and Thursday: the nearest expiry
NEXT = date(2026, 12, 3)
FUT = "NIFTY_FUT_26_NOV_26"
LOT = 75


def sym(strike, right, expiry=EXP_DAY):
    return f"NIFTY_{strike}_{right}_{expiry}"


CE, PE = sym(24000, "CE"), sym(24000, "PE")


def lake(root, days=(DAY,), legs=None, listed=None):
    """Index and future flat at 24000; `legs`: {symbol: bars(day) function}, default a call at 100 and a put at 80 (both flat).  `listed`: the
    contracts in the instrument table (default every leg)."""
    legs = legs or {CE: lambda d: bars(d, CE, 100.0), PE: lambda d: bars(d, PE, 80.0)}
    for d in days:
        folder = root / "bars" / "interval=1m" / f"date={d}"
        folder.mkdir(parents=True)
        pd.concat([bars(d, INDEX_SYMBOL["NIFTY"], 24000.0), bars(d, FUT, 24050.0), *(f(d) for f in legs.values())]
                  ).to_parquet(folder / "bars.parquet", index=False)
    rows = [{"symbol": FUT, "underlying": "NIFTY", "instrument_type": "FUT", "strike": np.nan, "expiry": str(EXP_DAY), "lot_size": LOT}]
    for s in listed or legs:
        _, k, r, e = s.split("_")
        rows.append({"symbol": s, "underlying": "NIFTY", "instrument_type": r, "strike": float(k), "expiry": e, "lot_size": LOT})
    (root / "instruments").mkdir(parents=True)
    pd.DataFrame(rows).to_parquet(root / "instruments" / "fo_expired.parquet", index=False)


def opt(right="CE", **over):
    d = {"name": "o", "underlying": "NIFTY", "broker": "upstox",
         "instrument": {"kind": "option", "side": "buy", "right": right, "strike": "atm", "min_days_to_expiry": 0},
         "entry": {"all": [{"signal": "trend", "column": "z", "op": ">", "value": 1.0}], "window": ["09:15", "15:00"], "max_trades_per_day": 1},
         "exit": {"any": [{"signal": "trend", "column": "z", "op": "<", "value": -1.0}], "stop_loss_pct": 0.3, "flat_at": "15:15"},
         "risk": {"daily_loss_budget": 100000, "max_trade_fraction": 0.6, "size_by": "lots", "max_lots": 1},
         "fills": {"half_spread_opt_pct": 0.5}}
    for k, v in over.items():
        d[k] = {**d[k], **v} if isinstance(v, dict) and isinstance(d.get(k), dict) else v
    return spec.from_dict(d)


def run(tmp_path, s, days=(DAY,)):
    return Backtest(s, tmp_path / "lake", tmp_path / "store", days[0], days[-1]).run()


def round_trip(entry, exit_, qty, legs=None):
    """Brokerage, STT, exchange and the rest of one bought option bought at `entry` and sold at `exit_` (legs: the call's share per fill)."""
    if legs is None:
        return fill_cost("opt", 1, entry, qty).total + fill_cost("opt", -1, exit_, qty).total
    (w_in, w_out) = legs
    return sum(fill_cost("opt", 1, entry * w, qty).total for w in (w_in, 1 - w_in)) + \
        sum(fill_cost("opt", -1, exit_ * w, qty).total for w in (w_out, 1 - w_out))


def test_a_call_is_stopped_at_30_percent_of_its_premium_and_pays_costs_on_the_premium(tmp_path):
    ts = minutes(DAY)
    lake(tmp_path / "lake", legs={CE: lambda d: bars(d, CE, 100.0, override={60: {"low": 60.0}})})
    make_signal(tmp_path / "store", {30: 2.0}, days=[DAY])
    res = run(tmp_path, opt())
    t = res.trades[0]
    assert t.symbol == CE and t.entry_at == ts[31] and t.entry_price == pytest.approx(100 * 1.005)       # the next bar's open, plus the half-spread
    stop = t.entry_price * 0.7
    assert t.exit_reason == "stop" and t.exit_at == ts[60] and t.exit_price == pytest.approx(stop * 0.995)
    assert t.costs == pytest.approx(round_trip(t.entry_price, t.exit_price, LOT))
    sale = fill_cost("opt", -1, t.exit_price, LOT)
    assert sale.stt == pytest.approx(t.exit_price * LOT * 0.0015) and fill_cost("opt", 1, t.entry_price, LOT).stt == 0
    assert sale.exchange == pytest.approx(t.exit_price * LOT * 0.0003553)
    assert t.net == pytest.approx((t.exit_price - t.entry_price) * LOT - t.costs)
    s = report.summary(res)
    assert s["spread_source"] == {"fixed": 2} and s["expiry_day_trades"] == 0 and s["exits"] == {"stop": 1}


def test_a_bar_that_opens_through_the_stop_exits_on_that_bar_at_its_open(tmp_path):
    ts = minutes(DAY)
    lake(tmp_path / "lake", legs={CE: lambda d: bars(d, CE, 100.0, override={32: {"open": 50.0, "low": 49.0}})})
    make_signal(tmp_path / "store", {30: 2.0}, days=[DAY])
    t = run(tmp_path, opt()).trades[0]
    assert t.entry_at == ts[31] and t.exit_reason == "stop" and t.exit_at == ts[32]                    # the bar right after the entry
    assert t.exit_price == pytest.approx(50.0 * 0.995)                                                # the gap is a real loss, past the plan


def test_the_time_stop_closes_a_two_hour_hold_at_the_next_open(tmp_path):
    ts = minutes(DAY)
    lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {30: 2.0}, days=[DAY])
    t = run(tmp_path, opt(exit={"max_hold_minutes": 120})).trades[0]
    # decided at the close of the bar that ends 120 minutes after the entry (bar 150), filled at the next bar's open
    assert t.exit_reason == "time stop" and t.exit_at == ts[151] and (t.exit_at - t.entry_at) == pd.Timedelta(minutes=120)


def test_a_put_is_bought_on_a_down_signal_and_gains_as_the_index_falls(tmp_path):
    lake(tmp_path / "lake", legs={PE: lambda d: bars(d, PE, 80.0, step=0.2)})
    make_signal(tmp_path / "store", {30: -2.0, 150: 2.0}, days=[DAY])
    s = opt("PE", entry={"all": [{"signal": "trend", "column": "z", "op": "<", "value": -1.0}]},
            exit={"any": [{"signal": "trend", "column": "z", "op": ">", "value": 1.0}]})
    t = run(tmp_path, s).trades[0]
    assert t.symbol == PE and t.right == "PE" and t.direction == 1 and t.exit_reason == "exit signal"
    assert t.exit_price == pytest.approx((80 + 0.2 * 151) * 0.995) and t.net > 0


def test_a_straddle_buys_both_legs_pays_spread_and_costs_per_leg_and_is_stopped_on_the_worst_case(tmp_path):
    ts = minutes(DAY)
    lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {30: 2.0, 90: -2.0}, days=[DAY])
    res = run(tmp_path, opt("straddle"))
    t = res.trades[0]
    assert t.symbol == f"{CE}+{PE}" and t.right == "straddle" and t.strike == 24000.0
    assert t.entry_price == pytest.approx(180 * 1.005) and t.exit_at == ts[91] and t.exit_price == pytest.approx(180 * 0.995)
    w = 100 / 180
    assert t.costs == pytest.approx(round_trip(t.entry_price, t.exit_price, LOT, legs=(w, w)))
    assert t.costs > round_trip(t.entry_price, t.exit_price, LOT) + 2 * 20                                # four orders, not two
    assert report.summary(res)["spread_source"] == {"fixed": 2}
    # a minute in which each leg dips: the sum of the lows (110) is under the stop (0.7 x 180.9) though the sum may never have been there
    (tmp_path / "s2").mkdir()
    lake(tmp_path / "s2" / "lake", legs={CE: lambda d: bars(d, CE, 100.0, override={50: {"low": 60.0}}),
                                          PE: lambda d: bars(d, PE, 80.0, override={50: {"low": 50.0}})})
    make_signal(tmp_path / "s2" / "store", {30: 2.0}, days=[DAY])
    t2 = run(tmp_path / "s2", opt("straddle")).trades[0]
    assert t2.exit_reason == "stop" and t2.exit_at == ts[50] and t2.exit_price == pytest.approx(t2.entry_price * 0.7 * 0.995)


def test_a_straddle_without_its_put_is_not_traded_and_bad_rights_are_refused(tmp_path):
    lake(tmp_path / "lake", legs={CE: lambda d: bars(d, CE, 100.0)})
    make_signal(tmp_path / "store", {30: 2.0}, days=[DAY])
    res = run(tmp_path, opt("straddle"))
    assert res.trades == [] and res.skipped[0]["reason"] == "no contract"
    assert opt("ce").instrument.right == "CE" and opt("STRADDLE").instrument.right == "straddle"
    with pytest.raises(ValueError, match="CE, PE or straddle"):
        opt("strangle")
    with pytest.raises(ValueError, match="a straddle enters at market"):
        opt("straddle", fills={"entry": "limit"})


def test_measured_half_spreads_are_used_where_a_bucket_has_quotes_and_the_summary_says_which(tmp_path):
    lake(tmp_path / "lake", legs={CE: lambda d: bars(d, CE, 100.0), PE: lambda d: bars(d, PE, 30.0)})
    make_signal(tmp_path / "store", {30: 2.0, 90: -2.0}, days=[DAY])
    tab = pd.DataFrame([{"kind": "option", "premium": "50-150", "moneyness": None, "dte": None, "tod": None, "n": 1000, "p50": 0.02, "p75": 0.03}])
    path = spreads.table_path(tmp_path / "store", "NIFTY")
    path.parent.mkdir(parents=True)
    tab.to_parquet(path, index=False)
    res = run(tmp_path, opt(fills={"spread": "measured"}))
    t = res.trades[0]
    assert t.entry_half_spread == pytest.approx(0.02) and t.entry_price == pytest.approx(102.0) and t.entry_spread == "measured"
    s = report.summary(res)
    assert s["spread_source"] == {"measured": 2} and any("half-spreads measured" in n for n in s["notes"])
    # the straddle's put (premium 30) has no bucket: it pays the fixed 0.5 %, the call the measured 2 %, weighted by premium; reported as fixed
    st = run(tmp_path, opt("straddle", fills={"spread": "measured"})).trades[0]
    assert st.entry_half_spread == pytest.approx((100 * 0.02 + 30 * 0.005) / 130) and st.entry_spread == "fixed"
    path.unlink()
    res = run(tmp_path, opt(fills={"spread": "measured"}))
    assert res.trades[0].entry_half_spread == pytest.approx(0.005) and any("half-spreads FIXED" in n for n in res.notes)


def test_a_same_day_expiry_is_traded_only_when_allowed_and_is_flagged(tmp_path):
    ce_next, pe_next = sym(24000, "CE", NEXT), sym(24000, "PE", NEXT)
    lake(tmp_path / "lake", days=(EXP_DAY,), legs={CE: lambda d: bars(d, CE, 40.0), ce_next: lambda d: bars(d, ce_next, 150.0),
                                                    PE: lambda d: bars(d, PE, 35.0), pe_next: lambda d: bars(d, pe_next, 140.0)})
    make_signal(tmp_path / "store", {30: 2.0}, days=[EXP_DAY])
    same = run(tmp_path, opt(), days=(EXP_DAY,))
    assert same.trades[0].symbol == CE and report.summary(same)["expiry_day_trades"] == 1
    later = run(tmp_path, opt(instrument={"min_days_to_expiry": 1}), days=(EXP_DAY,))
    assert later.trades[0].symbol == ce_next and report.summary(later)["expiry_day_trades"] == 0
    st = run(tmp_path, opt("straddle", instrument={"min_days_to_expiry": 1}), days=(EXP_DAY,))
    assert st.trades[0].symbol == f"{ce_next}+{pe_next}"


def test_the_owner_premium_cap_sizes_a_straddle_or_skips_it_with_the_reason(tmp_path):
    lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {30: 2.0}, days=[DAY])
    ok = run(tmp_path, opt("straddle", risk={"max_lots": 2, "max_premium": 15000}))
    assert ok.trades[0].lots == 1                                                       # 180.9 x 75 = 13,568: one lot fits, two do not
    capped = run(tmp_path, opt("straddle", risk={"max_lots": 2, "max_premium": 12000}))
    assert capped.trades == [] and "above the Rs 12,000 limit" in capped.skipped[0]["reason"]


EXAMPLES = Path(__file__).resolve().parents[2] / "backtester" / "examples"


@pytest.mark.parametrize("name,right", [("opt_call_up_2h", "CE"), ("opt_put_down_2h", "PE"), ("opt_straddle_vol_2h", "straddle")])
def test_the_options_examples_load_hold_two_to_three_hours_with_a_stop_and_use_registered_signals(name, right):
    from signals import catalogue  # noqa: F401 -- registers every signal
    from signals.framework import REGISTRY
    s = spec.load(EXAMPLES / f"{name}.toml")
    assert s.name == name and s.instrument.kind == "option" and s.instrument.right == right and s.instrument.min_days_to_expiry >= 1
    assert s.exit.stop_loss_pct and 120 <= s.exit.max_hold_minutes <= 180
    assert s.risk.size_by == "lots" and s.risk.max_premium == 15000 and s.fills.spread == "measured"
    assert all(sid in REGISTRY for sid, _ in s.needs())
