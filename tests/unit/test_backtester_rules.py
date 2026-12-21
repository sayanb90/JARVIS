"""Rules with several conditions on different signals (SCRUM-348): the research agent builds combinations, a regime filter plus a trigger,
so a three-condition entry must load and fire only on the minutes where all three hold."""

from tests.unit.test_backtester import DAYS, make_lake, make_signal, minutes, run, strat


def test_a_three_condition_entry_on_three_signals_fires_only_when_all_three_hold(tmp_path):
    make_lake(tmp_path / "lake")
    make_signal(tmp_path / "store", {30: 2.0, 50: 2.0, 70: 2.0}, sid="regime")             # the filter holds at 30, 50, 70
    make_signal(tmp_path / "store", {30: 2.0, 50: 2.0}, sid="trigger")                     # ... the trigger at 30 and 50
    make_signal(tmp_path / "store", {50: 2.0, 70: 2.0}, sid="flow")                        # ... the flow at 50 and 70: all three only at 50
    conds = [{"signal": s, "column": "z", "op": ">", "value": 1.0} for s in ("regime", "trigger", "flow")]
    s = strat(entry={"all": conds, "max_trades_per_day": 3}, exit={"any": [], "max_hold_minutes": 5})
    assert [c.signal for c in s.entry.all] == ["regime", "trigger", "flow"] and len(s.needs()) == 3
    res = run(tmp_path, s, d1=DAYS[0])
    assert [t.entry_at for t in res.trades] == [minutes(DAYS[0])[51]]                       # decided at 50's close, filled at 51's open
    two = strat(entry={"all": conds[:2], "max_trades_per_day": 3}, exit={"any": [], "max_hold_minutes": 5})
    assert [t.entry_at for t in run(tmp_path, two, d1=DAYS[0]).trades] == [minutes(DAYS[0])[31], minutes(DAYS[0])[51]]
