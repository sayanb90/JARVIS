"""
Search a strategy's settings with Optuna's TPE sampler, on training data only, inside the owner's constraints (SCRUM-238).

A grid tries every combination; TPE tries a capped number of settings, each chosen from how the earlier ones scored, so it can search wider ranges
for the same budget.  The price is the same as any search: the best of 100 tries looks better than it is.  So:

  * every trial is backtested on training data only: a span that reaches the sealed test set is refused, and there is no --final here;
  * every trial is logged (kind "opt", or "wf-train" inside a walk-forward) with its config_hash, so the deflated Sharpe counts it;
  * each trial's settings are first clamped to the constraints (backtester/constraints.py), and a trial that breaches one anyway is infeasible:
    TPE is told so (its constraints_func) and the best trial is the best feasible one;
  * the score is the constraints' reward: net P&L - lambda x CVaR(5 %) of daily net.

The search space (TOML [space] table, or JSON), one dotted path into the settings per key, as for a sweep's grid:

  [space]
  "entry.all.0.value" = { low = 0.5, high = 3.0 }                   # a float in [low, high]
  "exit.stop_loss_pct" = { low = 0.002, high = 0.02, log = true }   # on a log scale
  "exit.max_hold_minutes" = { low = 15, high = 240, int = true }    # an integer (`step` allowed for both)
  "instrument.strike" = ["atm", "atm+1", "atm-1"]                  # one of these

  search(config, space, evaluate, n_trials, seed, c, record)   the study; `evaluate(cfg) -> Result`, `record(params, cfg, result, score) -> id`
  run(config, space, lake, store, d0, d1, trials_path, ...)    `python -m backtester optimise`: loads the data once, logs every trial
"""

from __future__ import annotations

import warnings
from datetime import date, datetime, timezone

MAX_TRIALS = 100


def parse_space(space: dict) -> dict:
    """The space, checked: path -> ("float"|"int", low, high, log, step) or ("cat", [choices])."""
    if not space:
        raise ValueError("the search space is empty: give at least one setting to search")
    out = {}
    for k, v in space.items():
        if isinstance(v, list):
            if not v:
                raise ValueError(f"space {k!r}: give at least one choice")
            out[k] = ("cat", list(v))
            continue
        if not isinstance(v, dict) or "low" not in v or "high" not in v:
            raise ValueError(f"space {k!r}: give {{low, high}} (with int, log or step), or a list of choices")
        kind = "int" if v.get("int") else "float"
        lo, hi = (int(v["low"]), int(v["high"])) if kind == "int" else (float(v["low"]), float(v["high"]))
        if not lo < hi:
            raise ValueError(f"space {k!r}: low must be below high")
        log, step = bool(v.get("log", False)), v.get("step")
        if log and lo <= 0:
            raise ValueError(f"space {k!r}: a log scale needs low > 0")
        if log and step:
            raise ValueError(f"space {k!r}: log and step cannot be combined")
        out[k] = (kind, lo, hi, log, step)
    return out


def _suggest(trial, path: str, p: tuple):
    if p[0] == "cat":
        return trial.suggest_categorical(path, p[1])
    kind, lo, hi, log, step = p
    if kind == "int":
        return trial.suggest_int(path, lo, hi, log=log, step=int(step or 1))
    return trial.suggest_float(path, lo, hi, log=log, step=float(step) if step else None)


def search(config: dict, space: dict, evaluate, n_trials: int = 50, seed: int = 0, c=None, record=None, min_trades: int = 1) -> dict:
    """Runs the study.  {"trials": [{"params", "config", "score", "trial_id"}], "best": the best feasible one or None, "feasible": n}."""
    import optuna

    from backtester import constraints, sweep
    if not 1 <= n_trials <= MAX_TRIALS:
        raise ValueError(f"n_trials must be between 1 and {MAX_TRIALS}: every trial is a try the deflated Sharpe has to pay for")
    sp = parse_space(space)
    c = constraints.for_config(config, c)
    for path in sp:                                                      # a bad path fails before the first backtest
        sweep.apply(config, path, None)
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    with warnings.catch_warnings():                                      # constraints_func is marked experimental (Optuna 4); pinned below 5
        warnings.simplefilter("ignore", optuna.exceptions.ExperimentalWarning)
        sampler = optuna.samplers.TPESampler(seed=seed, n_startup_trials=min(10, max(1, n_trials // 3)),
                                             constraints_func=lambda t: t.user_attrs["violations"])
    study = optuna.create_study(direction="maximize", sampler=sampler)
    rows: list = []

    def objective(trial):
        params = {k: _suggest(trial, k, p) for k, p in sp.items()}
        cfg = config
        for path, v in params.items():
            cfg = sweep.apply(cfg, path, v)
        cfg = constraints.clamp(cfg, c)
        res = evaluate(cfg)
        score = constraints.reward(res, c, min_trades)
        trial.set_user_attr("violations", [float(len(score["reasons"]))])
        tid = record(params, cfg, res, score) if record else None
        rows.append({"params": params, "config": cfg, "score": score, "trial_id": tid, "result": res})
        return score["reward"]

    study.optimize(objective, n_trials=n_trials)
    ok = [r for r in rows if r["score"]["feasible"]]
    best = max(ok, key=lambda r: r["score"]["reward"]) if ok else None
    return {"trials": rows, "best": best, "feasible": len(ok), "constraints": c.describe()}


def run(config: dict, space: dict, lake, store, d0: date, d1: date, trials_path, n_trials: int = 50, seed: int = 0, c=None, log=None,
        prices=None, study_id: str | None = None, tag: dict | None = None) -> dict:
    """`python -m backtester optimise`: the study over [d0, d1], which must lie outside the test set; every trial goes to the trial log."""
    import pandas as pd

    from backtester import report, spec, sweep, testset
    from backtester.data import Prices, signal_panel
    from backtester.engine import Backtest
    from backtester.manifest import _git
    testset.check(d0, d1, final=False)                                  # raises Sealed: the optimiser never reads the test set
    base = spec.from_dict(config)
    prices = prices or Prices(lake, base.underlying, d0, d1)
    grid_ts = prices.index["ts"] + pd.Timedelta(minutes=1)
    panels: dict = {}
    study_id = study_id or datetime.now(timezone.utc).strftime("opt-%Y%m%dT%H%M%S")
    family, commit = spec.config_hash(config), _git("rev-parse", "--short", "HEAD")
    count = [0]

    def evaluate(cfg):
        st = spec.from_dict(cfg)
        needs = tuple(st.needs())
        if needs not in panels:
            panels[needs] = signal_panel(store, st.underlying, d0, d1, list(needs), grid_ts).set_index("t")
        return Backtest(st, lake, store, d0, d1, prices=prices, panel=panels[needs]).run()

    def record(params, cfg, res, score):
        count[0] += 1
        m = sweep.metrics(report.summary(res))
        tid = sweep.log_trial(trials_path, {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": "opt", "sweep": study_id,
                                            "trial": count[0], "of": n_trials, "strategy": base.name, "family_hash": family,
                                            "config_hash": spec.config_hash(cfg), "params": params, "config": cfg, "from": str(d0), "to": str(d1),
                                            "commit": commit, **m, "reward": score["reward"], "feasible": score["feasible"],
                                            "breaches": score["reasons"], **(tag or {})})
        if log:
            log(count[0], n_trials, params, score)
        return tid

    out = search(config, space, evaluate, n_trials, seed, c, record)
    rows = [{**{f"param:{k}": v for k, v in r["params"].items()}, "reward": r["score"]["reward"], "feasible": r["score"]["feasible"],
             "net": r["score"]["net"], "trades": r["score"]["trades"], "cvar": r["score"]["cvar"], "trial_id": r["trial_id"],
             "breaches": "; ".join(r["score"]["reasons"])} for r in out["trials"]]
    table = pd.DataFrame(rows).sort_values(["feasible", "reward"], ascending=[False, False]).reset_index(drop=True)
    b = out["best"]
    return {"study": study_id, "from": str(d0), "to": str(d1), "trials": len(out["trials"]), "feasible": out["feasible"],
            "constraints": out["constraints"], "table": table,
            "best": None if b is None else {"trial_id": b["trial_id"], "params": b["params"], "config": b["config"],
                                            "config_hash": spec.config_hash(b["config"]), "score": b["score"]},
            "note": (f"the best of {len(out['trials'])} tries on training data is in-sample: walk it forward (--search optuna) before believing it"
                     if b else "no trial stayed inside the constraints")}
