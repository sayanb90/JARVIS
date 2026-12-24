"""
A small parameter sweep (SCRUM-221): one strategy, a grid over a few of its settings, every combination backtested on the same data, and every trial
recorded.  Recording every trial matters: the best of 50 tries looks better than it is, and the deflated Sharpe ratio and walk-forward validation need
the number of tries.  The grid is capped: a sweep is for a few thresholds, not a search over everything.

Grid file (TOML), one dotted path into the strategy's settings per key, a list of values each:

  [grid]
  "entry.all.0.value" = [1.0, 1.5, 2.0]
  "exit.stop_loss_pct" = [0.003, 0.005]

  expand(grid, cap)                         every combination, or ValueError when there are more than `cap`
  apply(config, path, value)                a copy of the settings with one value replaced (list items by index)
  run(config, grid, lake, store, d0, d1, trials_path, cap)   backtests each combination, appends one line per trial to trials_path, returns the table
"""

from __future__ import annotations

import copy
import itertools
import json
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

MAX_TRIALS = 50
HARD_CAP = 500


def expand(grid: dict, cap: int = MAX_TRIALS) -> list:
    if not grid:
        return [{}]
    keys = list(grid)
    for k in keys:
        if not isinstance(grid[k], list) or not grid[k]:
            raise ValueError(f"grid {k!r}: give a non-empty list of values")
    n = 1
    for k in keys:
        n *= len(grid[k])
    cap = min(cap, HARD_CAP)
    if n > cap:
        raise ValueError(f"the grid has {n} combinations, more than the cap of {cap}: narrow it (or raise --max-trials, at most {HARD_CAP})")
    return [dict(zip(keys, vals)) for vals in itertools.product(*(grid[k] for k in keys))]


def apply(config: dict, path: str, value) -> dict:
    out = copy.deepcopy(config)
    node, parts = out, path.split(".")
    for i, p in enumerate(parts):
        last = i == len(parts) - 1
        key = int(p) if isinstance(node, list) else p
        if isinstance(node, list) and not 0 <= key < len(node):
            raise KeyError(f"{path}: index {key} out of range")
        if isinstance(node, dict) and p not in node and not last:
            raise KeyError(f"{path}: {p!r} is not in the settings")
        if last:
            node[key] = value
        else:
            node = node[key]
    return out


def metrics(summary: dict) -> dict:
    keys = ("trades", "net", "gross", "costs", "win_rate", "profit_factor", "avg_net", "sharpe_daily_annualised", "max_drawdown", "days_traded")
    return {k: summary.get(k) for k in keys}


def log_trial(trials_path: Path, rec: dict) -> str:
    """Appends one trial; gives it a `trial_id` (if it has none) that a recommendation can cite.  Returns the id.
    A trial that tested a strategy carries its full settings as `config`: `config_hash` is their hash, and a rerun needs nothing else (SCRUM-368)."""
    trials_path = Path(trials_path)
    trials_path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"trial_id": uuid.uuid4().hex[:12], **rec}
    with trials_path.open("a") as f:
        f.write(json.dumps(rec, default=str) + "\n")
    return rec["trial_id"]


def read_trials(trials_path: Path) -> list:
    from backtester.testset import normalise
    p = Path(trials_path)
    return [normalise(json.loads(x)) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def run(config: dict, grid: dict, lake, store, d0: date, d1: date, trials_path, cap: int = MAX_TRIALS, sweep_id: str | None = None,
        log=None, prices=None, tag: dict | None = None, describe=None) -> pd.DataFrame:
    """`tag`: fields added to every trial (the agent run); `describe(strategy) -> dict`: more fields from each trial's settings (research
    run-check reads the instrument, hold and stop, SCRUM-342)."""
    from backtester import report, spec
    from backtester.data import Prices, signal_panel
    from backtester.engine import Backtest
    from backtester.manifest import _git
    combos = expand(grid, cap)
    base = spec.from_dict(config)
    prices = prices or Prices(lake, base.underlying, d0, d1)
    grid_ts = prices.index["ts"] + pd.Timedelta(minutes=1)
    panels: dict = {}                                                   # the signal table, read once per set of signals
    sweep_id = sweep_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    commit, rows = _git("rev-parse", "--short", "HEAD"), []
    for i, params in enumerate(combos, 1):
        cfg = config
        for path, v in params.items():
            cfg = apply(cfg, path, v)
        st = spec.from_dict(cfg)
        needs = tuple(st.needs())
        if needs not in panels:
            panels[needs] = signal_panel(store, st.underlying, d0, d1, list(needs), grid_ts).set_index("t")
        res = Backtest(st, lake, store, d0, d1, prices=prices, panel=panels[needs]).run()
        m = metrics(report.summary(res))
        rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": "sweep", "sweep": sweep_id, "trial": i, "of": len(combos),
               "strategy": st.name, "family_hash": spec.config_hash(config), "config_hash": spec.config_hash(cfg), "params": params, "config": cfg,
               "from": str(d0), "to": str(d1), "commit": commit, **m, **(tag or {}), **(describe(st) if describe else {})}
        log_trial(trials_path, rec)
        rows.append({**{f"param:{k}": v for k, v in params.items()}, **m, "config_hash": rec["config_hash"]})
        if log:
            log(i, len(combos), params, m)
    return pd.DataFrame(rows).sort_values("net", ascending=False, na_position="last").reset_index(drop=True)
