"""
Walk-forward validation (SCRUM-153): choose the settings on one stretch of history, judge them on the next stretch they never saw, step forward,
repeat, and report only the judged stretches stitched together.  The result of a sweep is the best of many tries on the data it was tuned on; this
is the number that might repeat.

  windows(days, train, test, step, embargo)   [(train days, test days)]: rolling windows over trading days.  Sizes as "12M" (calendar months) or
                                              "60D" (trading days); `embargo` trading days are skipped between a train and its test, so nothing
                                              measured just before the test (a lookback, a position held over) leaks into it.  A test
                                              window ends before the next one starts: no day is judged twice.
  purged_kfold(days, k, horizon, embargo)      K contiguous folds; the train days whose `horizon`-day label reaches into the test fold are dropped
                                              (purged), and so are `embargo` days after it: for signal studies whose labels overlap in time.
  run(config, grid, ...)                      for each window: every grid combination is backtested on train (each one logged as a trial), the best
                                              by `objective` is run on test (logged), and so are `baseline` random-entry runs of it.  Returns the
                                              windows, the stitched out-of-sample result, its random baseline, its deflated Sharpe and the gate.
  run(..., search="optuna", space=...)        the same, but each training window is searched with Optuna TPE inside the constraints
                                              (backtester/optimise.py, `opt_trials` per window, each logged as a wf-train trial) instead of a
                                              grid; the out-of-sample result must then also stay inside the constraints to be promotable.
  gate(oos, baseline, dsr, ...)               promotable only if out-of-sample net > 0, it beats random entries (p < 0.05), the deflated Sharpe
                                              probability is above 0.95, and there are enough trades and days.

Nothing here reads the sealed test set (backtester/testset.py) unless `final` is set, and that use is logged.  A range that spans the test set is
split around it: windows are built on each side, never across it, so a training window never ends before the test set and validates after it.
"""

from __future__ import annotations

import bisect
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

from backtester import report, spec, sweep, testset, validate
from backtester.deflated import ANNUAL, deflated_sharpe
from backtester.engine import Backtest, Result

MIN_TRADES = 30
MIN_DAYS = 60
P_MAX = 0.05
DSR_MIN = 0.95


@dataclass
class Window:
    i: int
    train: list
    test: list

    def describe(self) -> dict:
        return {"window": self.i, "train_from": str(self.train[0]), "train_to": str(self.train[-1]), "train_days": len(self.train),
                "test_from": str(self.test[0]), "test_to": str(self.test[-1]), "test_days": len(self.test)}


def _size(s: str) -> tuple:
    m = re.fullmatch(r"\s*(\d+)\s*([MD])\s*", str(s).upper())
    if not m or int(m.group(1)) <= 0:
        raise ValueError(f"window size {s!r}: give e.g. '12M' (calendar months) or '60D' (trading days)")
    return int(m.group(1)), m.group(2)


def _end(days: list, i0: int, size: str) -> int:
    """Index just past the window of `size` that starts at days[i0]."""
    n, unit = _size(size)
    if unit == "D":
        return min(i0 + n, len(days))
    stop = (pd.Timestamp(days[i0]) + pd.DateOffset(months=n)).date()
    return bisect.bisect_left(days, stop)


def windows(days, train: str = "12M", test: str = "3M", step: str | None = None, embargo: int = 5) -> list:
    days = sorted(set(days))
    step = step or test
    if _size(step)[1] == _size(test)[1] and _size(step)[0] < _size(test)[0]:
        raise ValueError(f"step {step} is shorter than the test window {test}: test windows would overlap and count trades twice")
    out, i0 = [], 0
    while i0 < len(days):
        tr_end = _end(days, i0, train)
        te0 = tr_end + embargo
        if tr_end >= len(days) or te0 >= len(days):
            break
        nxt = _end(days, i0, step)
        # By the calendar a test can run into the next window's test (holidays and weekends move the two apart): it ends where that one starts,
        # so no day is judged twice (SCRUM-411).
        te1 = min(_end(days, te0, test), _end(days, nxt, train) + embargo) if i0 < nxt < len(days) else _end(days, te0, test)
        if te1 > te0:
            out.append(Window(len(out), days[i0:tr_end], days[te0:te1]))
        if nxt <= i0:
            break
        i0 = nxt
    return out


def purged_kfold(days, k: int = 5, horizon: int = 0, embargo: int = 0) -> list:
    """[(train days, test days)] for K contiguous folds.  A train day is dropped when it lies within `horizon` trading days before the test fold (its
    label, measured over the next `horizon` days, would overlap the test) or within `embargo` trading days after it."""
    days = sorted(set(days))
    if k < 2 or k > len(days):
        raise ValueError(f"k={k}: need 2 <= k <= {len(days)}")
    bounds = np.linspace(0, len(days), k + 1).astype(int)
    out = []
    for a, b in zip(bounds[:-1], bounds[1:]):
        keep = [d for j, d in enumerate(days) if j < a - horizon or j >= b + embargo]
        out.append((keep, days[a:b]))
    return out


def _score(m: dict, objective: str) -> float:
    v = m.get("net" if objective == "net" else "sharpe_daily_annualised")
    return float(v) if v is not None and math.isfinite(float(v)) else -math.inf


def neighbourhood(rows: list, chosen: dict, grid: dict) -> dict:
    """How the settings next to the chosen ones did on train (one step away in one setting, the others equal): a lone peak among losers is a fit to
    noise; a plateau is more believable."""
    near = []
    for r in rows:
        p = r["params"]
        diff = [k for k in grid if p[k] != chosen[k]]
        if len(diff) == 1:
            k = diff[0]
            if abs(grid[k].index(p[k]) - grid[k].index(chosen[k])) == 1:
                near.append(r["metrics"].get("net") or 0.0)
    if not near:
        return {"neighbours": 0}
    return {"neighbours": len(near), "neighbour_net_mean": round(float(np.mean(near)), 2), "neighbour_net_min": round(float(np.min(near)), 2),
            "neighbours_positive": round(float(np.mean([x > 0 for x in near])), 3)}


def family_sharpes(trials_path, family: str, strategy: str) -> list:
    """Per-day Sharpe of every distinct setting tried in this family (same base settings, or same strategy name): the trial count the deflated
    Sharpe needs.  Train and test runs of one setting count once (its first logged result)."""
    seen: dict = {}
    for t in sweep.read_trials(trials_path):
        if testset.is_test_kind(t.get("kind")) or not t.get("config_hash"):
            continue
        if t.get("family_hash") != family and t.get("strategy") != strategy:
            continue
        s = t.get("sharpe_daily_annualised")
        seen.setdefault(t["config_hash"], None if s is None else s / ANNUAL)
    return list(seen.values())


def gate(oos: dict, baseline: dict, dsr: dict, min_trades: int = MIN_TRADES, min_days: int = MIN_DAYS) -> dict:
    checks = {
        "oos_net_positive": (oos.get("net") or 0) > 0,
        "beats_random": bool(baseline) and baseline.get("p_value", 1.0) < P_MAX,
        "deflated_sharpe": (dsr.get("dsr") or 0) > DSR_MIN,
        "enough_trades": oos.get("trades", 0) >= min_trades,
        "enough_days": oos.get("days", 0) >= min_days,
    }
    why = {"oos_net_positive": f"out-of-sample net {oos.get('net', 0)} is not above 0",
           "beats_random": ("no random baseline was run" if not baseline else
                            f"random entries do as well (p = {baseline.get('p_value')}, needs < {P_MAX})"),
           "deflated_sharpe": f"deflated Sharpe probability {dsr.get('dsr')} is not above {DSR_MIN} ({dsr.get('trials')} trials in the family)",
           "enough_trades": f"{oos.get('trades', 0)} out-of-sample trades, needs {min_trades}",
           "enough_days": f"{oos.get('days', 0)} out-of-sample days, needs {min_days}"}
    return {"promotable": all(checks.values()), "checks": checks, "reasons": [why[k] for k, ok in checks.items() if not ok],
            "thresholds": {"p_value_below": P_MAX, "dsr_above": DSR_MIN, "min_trades": min_trades, "min_days": min_days}}


def evidence_mark(strategy, asof: date) -> dict:
    """The evidence weight of the strategy's entry signals as of `asof` (research/evidence.py).  Below GATE_WEIGHT the strategy is paper-only:
    its signals have not yet earned live money, however good the backtest.  With no evidence table yet, it is paper-only too."""
    from research import evidence as ev
    w = ev.weight(strategy.entry_keys(), asof, strategy.underlying, strategy.sizing.evidence_horizon)
    return {"weight": None if w is None else round(w, 4), "threshold": ev.GATE_WEIGHT, "asof": str(asof),
            "paper_only": w is None or w < ev.GATE_WEIGHT,
            "reason": ("no evidence table yet (python -m research evidence)" if w is None else
                       f"entry signals' evidence weight {w:.2f} is below {ev.GATE_WEIGHT}" if w < ev.GATE_WEIGHT else "enough evidence")}


def _stitch(strategy, results: list) -> Result:
    out = Result(strategy)
    for r in results:
        out.trades += r.trades
        out.skipped += r.skipped
        out.days += r.days
        out.notes += [n for n in r.notes if n not in out.notes]
    return out


def run(config: dict, grid: dict, lake, store, d0: date, d1: date, trials_path, train: str = "12M", test: str = "3M", step: str | None = None,
        embargo: int = 5, objective: str = "net", baseline: int = 20, seed: int = 0, cap: int = sweep.MAX_TRIALS, final: bool = False,
        min_trades: int = MIN_TRADES, min_days: int = MIN_DAYS, log=None, prices=None, backtest_cls=Backtest, search: str = "grid",
        space: dict | None = None, opt_trials: int = 30, constraints=None) -> dict:
    from backtester.data import Prices, signal_panel
    if objective not in ("net", "sharpe"):
        raise ValueError("objective: 'net' or 'sharpe'")
    ts = testset.load()
    spans = testset.open_spans(d0, d1, ts, final)
    if not spans:
        raise testset.Sealed(f"{d0}..{d1} lies inside the sealed test set ({ts.start}..{ts.end}): nothing is open for training or validation")
    if search not in ("grid", "optuna"):
        raise ValueError("search: 'grid' or 'optuna'")
    if search == "optuna" and grid:
        raise ValueError("give a grid or a search space, not both")
    base = spec.from_dict(config)
    combos = sweep.expand(grid or {}, cap) if search == "grid" else []
    if search == "optuna":
        from backtester import constraints as cons
        from backtester import optimise
        limits = cons.for_config(config, constraints)
        optimise.parse_space(space or {})
    given = prices
    segs, wins = [], []                                   # one segment per open span: its prices, panels and windows
    for a, b in spans:
        sp = given or Prices(lake, base.underlying, a, b)
        seg = {"from": a, "to": b, "prices": sp, "grid_ts": sp.index["ts"] + pd.Timedelta(minutes=1), "panels": {}}
        for w in windows([d for d in sp.days() if a <= d <= b], train, test, step, embargo):
            wins.append((Window(len(wins), w.train, w.test), seg))
        segs.append(seg)
    if not wins:
        raise ValueError(f"{d0}..{d1}{' outside the test set' if len(spans) > 1 or spans[0] != (d0, d1) else ''} is too short for one window "
                         f"of {train} train + {embargo} days embargo + {test} test")
    if final:
        testset.record_use(trials_path, "walkforward", base.name, d0, d1, ts)
    prices = segs[0]["prices"]
    family = spec.config_hash(config)
    run_id = datetime.now(timezone.utc).strftime("wf-%Y%m%dT%H%M%S")
    commit = __import__("backtester.manifest", fromlist=["_git"])._git("rev-parse", "--short", "HEAD")
    say = log or (lambda *a: None)

    def backtest(cfg, a, b, seg):
        st = spec.from_dict(cfg)
        needs = tuple(st.needs())
        if needs not in seg["panels"]:
            seg["panels"][needs] = signal_panel(store, st.underlying, seg["from"], seg["to"], list(needs), seg["grid_ts"]).set_index("t")
        bt = backtest_cls(st, lake, store, a, b, prices=seg["prices"], panel=seg["panels"][needs])
        return st, bt, bt.run()

    def logged(kind, w, params, cfg, res, extra=None):
        m = sweep.metrics(report.summary(res))
        sweep.log_trial(trials_path, {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind, "sweep": run_id,
                                      "window": w.i, "strategy": base.name, "family_hash": family, "config_hash": spec.config_hash(cfg),
                                      "params": params, "config": cfg, "from": str(res.days[0]) if res.days else None,
                                      "to": str(res.days[-1]) if res.days else None, "commit": commit, **m, **(extra or {})})
        return m

    rows_out, tests, randoms = [], [], [[] for _ in range(max(baseline, 0))]
    for w, seg in wins:
        rows = []
        if search == "optuna":
            def record(params, cfg, res, score, w=w):
                rows.append({"params": params, "cfg": cfg, "score": score,
                             "metrics": logged("wf-train", w, params, cfg, res, {"search": "optuna", "reward": score["reward"],
                                                                                 "feasible": score["feasible"], "breaches": score["reasons"]})})
            found = optimise.search(config, space, lambda cfg, w=w, seg=seg: backtest(cfg, w.train[0], w.train[-1], seg)[2], opt_trials,
                                    seed + w.i, limits, record)
            best = (next(r for r in rows if r["cfg"] is found["best"]["config"]) if found["best"] else
                    max(rows, key=lambda r: r["score"]["reward"]))          # nothing feasible: the least bad, and the window says so
        else:
            for params in combos:
                cfg = config
                for path, v in params.items():
                    cfg = sweep.apply(cfg, path, v)
                _, _, res = backtest(cfg, w.train[0], w.train[-1], seg)
                rows.append({"params": params, "cfg": cfg, "metrics": logged("wf-train", w, params, cfg, res)})
            best = max(rows, key=lambda r: _score(r["metrics"], objective))
        _, bt, res = backtest(best["cfg"], w.test[0], w.test[-1], seg)
        tm = logged("wf-test", w, best["params"], best["cfg"], res)
        tests.append(res)
        for i, r in enumerate(validate.random_results(bt, res, baseline, seed + 1000 * w.i)):
            randoms[i].append(r)
        rows_out.append({**w.describe(), "chosen": best["params"], "train": best["metrics"], "test": tm,
                         "neighbourhood": neighbourhood(rows, best["params"], grid or {}), "tried": len(rows),
                         "entry_rate": round(validate.entry_rate(bt), 6),
                         **({"train_feasible": best["score"]["feasible"], "train_reward": best["score"]["reward"]} if search == "optuna" else {})})
        say(f"window {w.i}: train {w.train[0]}..{w.train[-1]} chose {best['params'] or '(fixed settings)'} "
            f"(train net {best['metrics'].get('net')}); test {w.test[0]}..{w.test[-1]} net {tm.get('net')}")
    oos = _stitch(base, tests)
    summ = report.summary(oos)
    rates = [r["entry_rate"] for r in rows_out]
    base_cmp = validate.compare(oos, [_stitch(base, rs) for rs in randoms], float(np.mean(rates)) if rates else 0.0) if baseline > 0 else {}
    daily = report.daily_frame(oos)["net"].tolist()
    dsr = deflated_sharpe(daily, family_sharpes(trials_path, family, base.name))
    g = gate(summ, base_cmp, dsr, min_trades, min_days)
    oos_limits = None
    if search == "optuna":                                # the constraints were part of the choice: the judged stretch must keep them too
        oos_limits = cons.reward(oos, limits)
        g["checks"]["inside_constraints"] = oos_limits["feasible"]
        if not oos_limits["feasible"]:
            g["reasons"].append("out of sample, the constraints were breached: " + "; ".join(oos_limits["reasons"]))
        g["promotable"] = all(g["checks"].values())
    g["evidence"] = evidence_mark(base, max(w.test[-1] for w, _ in wins) if wins else d1)
    if g["evidence"]["paper_only"]:
        g["status"] = "paper-only"
    return {"run_id": run_id, "windows": rows_out, "oos": summ, "random_baseline": base_cmp, "deflated_sharpe": dsr,
            "gate": g, "result": oos, "prices": prices, "oos_constraints": oos_limits,
            "settings": {"train": train, "test": test, "step": step or test, "embargo_days": embargo,
                         "objective": objective if search == "grid" else "reward", "grid": grid or {},
                         "search": search, "space": space if search == "optuna" else None,
                         "opt_trials": opt_trials if search == "optuna" else None,
                         "constraints": limits.describe() if search == "optuna" else None,
                         "combinations": len(combos), "baseline_runs": baseline, "seed": seed, "test_set": ts.describe() if ts else None,
                         "spans": [[str(a), str(b)] for a, b in spans],
                         "final": final}}
