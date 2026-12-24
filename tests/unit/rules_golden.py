"""Reference results of the backtester on the synthetic fixtures, kept from before the rule evaluator was extracted (SCRUM-242).

`scenarios(root)` builds each fixture world under `root` and returns every trade, skip and logged trial as plain data (floats exact).  The stored
copy (tests/unit/data/rules_golden.json) was written by the engine before backtester/rules.py existed; test_rules.py checks that today's engine
gives the same, byte for byte.  Regenerate only for a deliberate change of the backtester's behaviour:

    JARVIS_RESEARCH_FORCE=1 python -m tests.unit.rules_golden --write
"""

from __future__ import annotations

import json
import math
import sys
from datetime import date, datetime, timezone
from pathlib import Path

GOLDEN = Path(__file__).parent / "data" / "rules_golden.json"
VOLATILE = {"trial_id", "at", "git", "commit", "sweep_id", "sweep", "run", "seconds", "elapsed", "wf_id", "study", "dirty", "python", "host", "started", "finished",
            "manifest", "data_hash", "forward_id", "registered", "first_session_after", "superseded_at"}
# Labels a forward-test session row gained after the golden copy was stored (SCRUM-244: where the session came from, and its paper-vs-backtest
# parity); they describe the row and are not results, so they are left out of the comparison.  Everything else in the row is still compared.
FORWARD_ADDED = {"source", "parity"}
# Labels a skipped entry gained after the golden copy was stored (SCRUM-340: its reason as a code, and the rupees behind a risk or premium skip);
# like FORWARD_ADDED they describe the row, and the reason text, day, time and score are still compared.
SKIP_ADDED = {"code", "one_lot_rs", "limit_rs"}
# Labels a trade gained after the golden copy was stored (SCRUM-341: where each fill's half-spread came from); like FORWARD_ADDED they describe the
# fill and are not results (the half-spread itself, the prices and the costs are still compared).
TRADE_ADDED = {"entry_spread", "exit_spread"}
# A trial's full settings, logged after the golden copy was stored (SCRUM-368): the input, not a result; its config_hash is still compared.
TRIAL_ADDED = {"config"}


def _plain(x):
    if isinstance(x, float):
        return repr(x) if (math.isnan(x) or math.isinf(x)) else x
    if isinstance(x, dict):
        return {str(k): _plain(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0])) if k not in VOLATILE}
    if isinstance(x, (list, tuple)):
        return [_plain(v) for v in x]
    if hasattr(x, "item") and not isinstance(x, (str, bytes)):
        try:
            return _plain(x.item())
        except (ValueError, AttributeError):
            pass
    if isinstance(x, (str, int, bool)) or x is None:
        return x
    return str(x)


def _result(res) -> dict:
    trades = [{k: getattr(t, k) for k in t.__dataclass_fields__ if k not in TRADE_ADDED} | {"net": t.net} for t in res.trades]
    skipped = [{k: v for k, v in x.items() if k not in SKIP_ADDED} for x in res.skipped]
    return _plain({"trades": trades, "skipped": skipped, "days": res.days})


def _trials(p: Path) -> list:
    from backtester import sweep
    return _plain([{k: v for k, v in t.items() if k not in TRIAL_ADDED} for t in sweep.read_trials(p)])


def scenarios(root: Path) -> dict:
    import os
    os.environ.setdefault("JARVIS_RESEARCH_FORCE", "1")
    os.environ["JARVIS_TEST_SET_FILE"] = str(Path(root) / "no-test-set.toml")           # as tests/conftest.py: synthetic dates, built-in limits
    os.environ["JARVIS_CONSTRAINTS_FILE"] = str(Path(root) / "no-constraints.toml")
    from backtester import optimise, validate, walkforward
    from backtester.constraints import Constraints
    from backtester.engine import Backtest
    from tests.unit import test_backtester as tb
    from tests.unit.test_backtest_validation import CONFIG
    from tests.unit.test_walk_forward import DAYS as WDAYS, WF, market

    out = {}
    root = Path(root)

    def world(name, fut_over=None, step=0.5, sig=None):
        r = root / name
        tb.make_lake(r / "lake", fut_over=fut_over, step=step)
        tb.make_signal(r / "store", sig or {30: 2.0, 90: -2.0})
        return r / "lake", r / "store"

    def bt(s, lake, store, d1=tb.DAYS[-1]):
        b = Backtest(s, lake, store, tb.DAYS[0], d1)
        return b, b.run()

    lake, store = world("signal")
    b, res = bt(tb.strat(), lake, store)
    out["future_on_signal"] = _result(res) | {"checks": [b.entry_checks, b.entry_signals],
                                              "random": [_result(r) for r in validate.random_results(b, res, 4, seed=11)]}
    entry_open = 24100 + 0.5 * 31
    lake, store = world("both", fut_over={40: {"high": entry_open * 1.02, "low": entry_open * 0.98}}, sig={30: 2.0})
    out["stop_and_target_in_one_bar"] = _result(bt(tb.strat(exit={"any": [], "stop_loss_pct": 0.01, "take_profit_pct": 0.01}), lake, store)[1])
    lake, store = world("gap", fut_over={40: {"open": entry_open * 0.97, "high": entry_open * 0.975, "low": entry_open * 0.96}}, sig={30: 2.0})
    out["gap_through_stop"] = _result(bt(tb.strat(exit={"any": [], "stop_loss_pct": 0.01}), lake, store)[1])
    lake, store = world("falling", step=-2.0, sig={20: 1.5, 60: 4.0, 120: 1.5, 200: 1.5, 260: 3.0})
    s = tb.strat(entry={"max_trades_per_day": 10}, exit={"any": [], "stop_loss_pct": 0.002, "max_hold_minutes": 5},
                 conviction={"tiers": [{"min_score": 0.0, "scale": 0.5}, {"min_score": 2.0, "scale": 1.0}]},
                 risk={"daily_loss_budget": 20000, "max_trade_fraction": 0.6, "max_lots": 50})
    out["budget_and_conviction"] = _result(bt(s, lake, store)[1])
    s = tb.strat(entry={"max_trades_per_day": 10}, exit={"any": [], "stop_loss_pct": 0.002, "max_hold_minutes": 5},
                 conviction={"tiers": [{"min_score": 1.0, "scale": 1.0}]})
    out["below_the_lowest_tier"] = _result(bt(s, lake, store)[1])
    lake, store = world("flat", step=0.0)
    out["option_atm"] = _result(bt(tb.strat(instrument={"kind": "option", "side": "buy", "right": "CE", "strike": "atm"},
                                            exit={"stop_loss_pct": None}, fills={"half_spread_opt_pct": 1.0}), lake, store)[1])
    out["option_atm_plus_1"] = _result(bt(tb.strat(instrument={"kind": "option", "side": "buy", "right": "CE", "strike": "atm+1"},
                                                   exit={"stop_loss_pct": None, "take_profit_pct": 0.02}), lake, store)[1])
    out["short_future"] = _result(bt(tb.strat(instrument={"kind": "future", "side": "sell"}, entry={"max_trades_per_day": 3},
                                              exit={"any": [], "stop_loss_pct": 0.0005, "take_profit_pct": 0.001, "flat_at": "15:00"}),
                                     *world("short", step=0.3, sig={30: 2.0, 150: 2.0, 300: 2.0}))[1])
    ref = 24100 + 0.5 * 30
    limit = ref * (1 - 0.1 / 100)
    lake, store = world("limit", fut_over={31: {"low": limit}, 32: {"low": limit}, 33: {"low": limit - 0.5}})
    out["limit_entry"] = _result(bt(tb.strat(fills={"entry": "limit", "limit_offset_pct": 0.1, "limit_ttl_minutes": 5, "half_spread_fut_bps": 3.0}),
                                    lake, store)[1])
    lake, store = world("limit_missed", fut_over={31: {"low": limit}})
    out["limit_not_filled"] = _result(bt(tb.strat(fills={"entry": "limit", "limit_offset_pct": 0.1, "limit_ttl_minutes": 5}), lake, store)[1])
    target = entry_open * (1 + 0.002)
    lake, store = world("target_limit", fut_over={40: {"high": target}, 41: {"high": target + 1.0}}, sig={30: 2.0})
    out["target_as_limit"] = _result(bt(tb.strat(exit={"any": [], "stop_loss_pct": 0.01, "take_profit_pct": 0.002},
                                                 fills={"target_as_limit": True}), lake, store)[1])
    out["flat_time"] = _result(bt(tb.strat(exit={"any": [], "stop_loss_pct": 0.05, "flat_at": "09:50"}), *world("flat_time", sig={20: 2.0}))[1])

    wl, ws = market(root / "wf", turn=9)
    walkforward.run(CONFIG, {"exit.max_hold_minutes": [10, 30]}, wl, ws, WDAYS[0], WDAYS[-1], root / "wf.jsonl", **WF)
    out["walkforward"] = _trials(root / "wf.jsonl")
    tight = {**CONFIG, "exit": {**CONFIG["exit"], "stop_loss_pct": 0.001}}
    optimise.run(tight, {"exit.max_hold_minutes": {"low": 5, "high": 60, "int": True}}, wl, ws, WDAYS[0], WDAYS[5], root / "opt.jsonl",
                 n_trials=6, seed=3, c=Constraints())
    out["optimise"] = _trials(root / "opt.jsonl")

    os.environ["JARVIS_RESEARCH_DIR"] = str(root / "research")
    from research import forward
    forward.RANDOM_RUNS = 5
    t = forward.start({**tight, "name": "fwd"}, 20, now=datetime(2026, 9, 30, 18, 0, tzinfo=timezone.utc))
    forward.record(wl, ws, WDAYS[3])
    rows = [json.loads(x) for x in (forward.forward_dir() / t["id"] / "sessions.jsonl").read_text().splitlines()]
    out["forward"] = _plain([{k: v for k, v in r.items() if k not in FORWARD_ADDED} for r in rows])
    return out


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        got = scenarios(Path(d))
    text = json.dumps(got, indent=1, sort_keys=True)
    if "--write" in sys.argv:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(text + "\n")
        print(f"wrote {GOLDEN}: {len(got)} scenarios, {sum(len(v.get('trades', [])) for v in got.values() if isinstance(v, dict))} trades")
    else:
        print(text[:2000])
