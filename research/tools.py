"""
The research agent's tools (SCRUM-223), usable by a person too: `python -m research <command>`, JSON on stdout.  They read the lake and the signal
store, never the sealed test set (backtester/testset.py: no command here takes --final), and write only to the research folder (the trial log).
Ranges default to Track 1's training and validation data (up to the day before the test set); a range that starts after the test set (Track 2,
the tick era) defaults to end yesterday.  Only walkforward accepts a range that spans the test set: it builds its windows on each side.

  catalogue(...)      every registered signal: family, grid, description, the version in the store, its columns, and its coverage in the range
  signal_stats(...)   one signal column against the index's forward return at a few horizons: mean return by quintile, the rank correlation (IC)
                      overall and by year.  A planted signal shows monotonic quintiles; noise does not.
  trials(...)         the trial log (filtered) and the agent's journal
  backtest(...)       one backtest with its random-entry baseline; logged as a trial (kind "backtest") whose trial_id a recommendation can cite
  sweep(...)          a capped grid (backtester/sweep.py), every combination logged
  walkforward(...)    backtester/walkforward.py, at most WF_BUDGET times per agent run; logged as one "walkforward" trial with the gate; with
                      search="optuna" each training window is searched with Optuna inside the owner's constraints (SCRUM-238)
  optimise(...)       backtester/optimise.py on training data only, at most OPT_BUDGET studies per agent run, every trial logged (kind "opt")
  audit(...)          research/screen.py: per signal and day coverage, empty and stale shares, the known_at delay, gap days; the lake's datasets
  screen(...)         research/screen.py: every signal column against forward returns, one IC per session, Newey-West t, q-values, regimes,
                      quintile spread after costs, redundancy clusters and capture sensitivity; cached per range under survey/
  evidence(...)       research/evidence.py: adds the missing sessions, writes the dated table of evidence weights (and, with history_from, one for
                      every past session that has none)
  weights(...)        the newest evidence table, read only (what the agent may call; `evidence` writes and is the nightly job's)
  validate_iteration(...)  a campaign iteration's answer (SCRUM-239): validate() plus the hypothesis backlog (ids, statuses, cited trials)
  validate(...)       checks a recommendation file: its shape, that every cited trial exists, that it belongs to the proposal's settings, and that
                      every number quoted matches the log.  Numbers in a recommendation come from the log, never from the agent.

  log_call(...)        one line per research command an agent run made (SCRUM-342): calls.jsonl
  run_check(...)      the goal's done check of a weekly run (SCRUM-342): enough option backtests held 2-3 hours with a stop, every rejected
                      idea backtested, daily signals screened per session

The research folder is $JARVIS_RESEARCH_DIR (default logs/research): trials.jsonl, calls.jsonl, journal.md, runs/<run id>/.
"""

from __future__ import annotations

import json
import math
import operator
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from backtester import testset
from backtester.sweep import log_trial, read_trials

REPO = Path(__file__).resolve().parents[1]
WF_BUDGET = 3
OPT_BUDGET = 2
OPT_TRIALS = 30
BACKLOG_STATUS = ("open", "testing", "promising", "rejected")
TOLERANCE = 0.005                                               # a quoted number may differ from the log by 0.5 % (or 1 unit), for rounding


class Refused(ValueError):
    pass


def research_dir() -> Path:
    return Path(os.getenv("JARVIS_RESEARCH_DIR") or REPO / "logs" / "research")


def trials_path() -> Path:
    return research_dir() / "trials.jsonl"


def journal_path() -> Path:
    return research_dir() / "journal.md"


def default_end(d0: date) -> date:
    """Where a range from d0 ends when no end is given: the day before the test set when d0 is before it, else yesterday."""
    ts = testset.load()
    if ts is not None and d0 < ts.start:
        return ts.start - timedelta(days=1)
    return date.today() - timedelta(days=1)


def span(d0: date, d1: date | None, across_test_set: bool = False) -> tuple:
    d1 = d1 or default_end(d0)
    if d1 < d0:
        raise Refused(f"empty range {d0}..{d1}")
    ts = testset.load()
    if across_test_set and ts is not None and testset.open_spans(d0, d1, ts):
        return d0, d1                                           # walkforward: windows on each side, never across, never inside
    try:
        testset.check(d0, d1)
    except testset.Sealed as exc:
        raise Refused(str(exc)) from None
    return d0, d1


def _now() -> datetime:
    return datetime.now(timezone.utc)


def market_hours_guard() -> None:
    """Heavy work never runs during the Indian session (03:40-10:05 UTC on weekdays).  Only the environment can lift it (tests)."""
    now = _now()
    if os.getenv("JARVIS_RESEARCH_FORCE") != "1" and now.weekday() < 5 and (3 * 60 + 40) <= now.hour * 60 + now.minute < (10 * 60 + 5):
        raise Refused("market session (03:40-10:05 UTC on a weekday): research commands do not run now")


def survey(kind: str, lake, store, underlying: str, d0: date, d1: date | None = None, signals: list | None = None, refresh: bool = False,
           targets=None) -> dict:
    """The audit or the screen (research/screen.py) of a range outside the test set, cached under <research dir>/survey/.  `targets`: the
    screen's (default return and move_vs_implied, SCRUM-337)."""
    from research import screen
    d0, d1 = span(d0, d1)
    targets = tuple(targets or screen.DEFAULT_TARGETS)
    bad = [x for x in targets if x not in screen.TARGETS]
    if bad:
        raise Refused(f"--target {','.join(bad)}: one or more of {', '.join(screen.TARGETS)}")
    folder = research_dir() / "survey" / kind / f"{underlying}_{d0}_{d1}"
    return screen.run(kind, lake, store, underlying, d0, d1, folder, signals, refresh, targets=targets)


def combo_screen(lake, store, underlying: str, d0: date, d1: date | None = None, a: str | None = None, b: str | None = None,
                 all_pairs: list | None = None, preset: str | None = None, horizons=(60, 120, 180), target: str = "return",
                 at: str | None = None) -> dict:
    """The pair screen (research/combos.py): one pair (a, b), every pair of a list (written under <research dir>/combos/), or a preset."""
    import hashlib
    from research import combos
    d0, d1 = span(d0, d1)
    try:
        if preset:
            return combos.preset(lake, store, underlying, preset, d0, d1, horizons, target)
        if all_pairs:
            key = hashlib.sha256(json.dumps([sorted(all_pairs), list(map(str, horizons)), target, at]).encode()).hexdigest()[:10]
            folder = research_dir() / "combos" / f"{underlying}_{d0}_{d1}_{key}"
            return combos.all_pairs(lake, store, underlying, all_pairs, d0, d1, folder, horizons, target, at)
        if not (a and b):
            raise Refused("combo-screen needs --a and --b, or --all-pairs, or --preset")
        return combos.combo_screen(lake, store, underlying, a, b, d0, d1, horizons, target, at)
    except combos.BadColumn as exc:
        raise Refused(str(exc)) from None


def model(lake, store, underlying: str, features: list, d0: date, d1: date | None = None, horizons=(120, 180), target: str = "sign",
          train: str = "12M", predict: str = "3M", write: bool = False, models_: tuple = ("logit", "tree"), how: str = "clock",
          keep_all: bool = False) -> dict:
    """The multi-signal model (research/models.py): walk-forward logit and shallow trees; with `write`, the out-of-sample predictions of the
    models that beat the best single feature become the signal combo_score (`not_written` names the others).  Its windows are built on each side of the sealed test set, never across it."""
    from research import combos, models
    d0, d1 = span(d0, d1, across_test_set=True)
    try:
        res = models.run(lake, store, underlying, features, d0, d1, horizons, target, train, predict, models_, how, keep_all)
    except (models.BadModel, combos.BadColumn) as exc:
        raise Refused(str(exc)) from None
    out = {k: v for k, v in res.items() if k != "predictions"}
    if write and res["predicted_sessions"]:
        better, out["not_written"] = models.only_better(res)
        if len(better["predictions"].columns) > 3:                       # more than ts, t and day
            out["written"] = str(models.write(store, underlying, better))
        else:
            out["write_note"] = "nothing stored: no model beat the best single feature in 2 of the last 3 windows; use that feature by itself"
    return out


def quality(lake, store, underlying: str, d0: date, d1: date | None = None, signals: list | None = None) -> dict:
    """The signal quality audit (research/quality.py), its full table under <research dir>/quality/."""
    from research import quality as q
    d0, d1 = span(d0, d1)
    return q.run(lake, store, underlying, d0, d1, research_dir() / "quality" / f"{underlying}_{d0}_{d1}", signals)


def regimes(lake, store, underlying: str, d0: date, d1: date | None = None, features=None, states: int = 3, train: str = "12M",
            predict: str = "3M", write: bool = False) -> dict:
    """The HMM regimes (research/regimes.py): filtered state probabilities, walk-forward; with `write`, the signal regime_state."""
    from research import combos, models, regimes as rg
    d0, d1 = span(d0, d1, across_test_set=True)
    try:
        res = rg.run(lake, store, underlying, d0, d1, features or rg.DEFAULT_FEATURES, states, train, predict)
    except (rg.BadRegimes, models.BadModel, combos.BadColumn) as exc:
        raise Refused(str(exc)) from None
    out = {k: v for k, v in res.items() if k != "predictions"}
    if write and res["predicted_sessions"]:
        out["written"] = str(rg.write(store, underlying, res))
    return out


def evidence(lake, store, underlying: str, asof: date | None = None, history_from: date | None = None, refresh: bool = False) -> dict:
    """The nightly evidence update: missing sessions into the cache, then the table as of `asof` (default yesterday); never the test set."""
    from research import evidence as ev
    asof = asof or (date.today() - timedelta(days=1))
    added = ev.update(lake, store, underlying, asof)
    out = {"added": added, **ev.write(underlying, asof)}
    if history_from:
        out["history_written"] = len(ev.history(underlying, history_from, asof, refresh))
    return out


def weights(underlying: str = "NIFTY", signal: str | None = None, top: int = 40, asof: date | None = None) -> dict:
    """The newest evidence table on or before asof (default today): per column its best-weighted horizon, sorted by weight."""
    from research import evidence as ev
    t = ev.table_as_of(asof or date.today(), underlying)
    if t is None or not len(t):
        return {"underlying": underlying, "asof": None, "rows": [], "note": "no evidence table yet: the nightly job `research evidence` writes it"}
    if signal:
        t = t[(t["signal"] == signal) | (t["key"] == signal)]
    best = t.sort_values("weight", ascending=False).drop_duplicates("key")
    cols = ["key", "horizon", "sessions", "edge_mean", "t", "posterior_edge", "p_nonnull", "shrinkage", "regime_coverage", "weight"]
    rows = [{k: (round(v, 5) if isinstance(v, float) and math.isfinite(v) else None if isinstance(v, float) else v) for k, v in r.items()}
            for r in best[[c for c in cols if c in best.columns]].head(top).to_dict("records")]
    return {"underlying": underlying, "asof": str(t["asof"].iloc[0]) if "asof" in t.columns and len(t) else None, "columns": int(best["key"].nunique()),
            "weight_above_half": int((best["weight"] >= ev.GATE_WEIGHT).sum()), "rows": rows,
            "note": "weight in [0, 1]: min(p_nonnull, recent) x shrinkage x regime coverage; the best-weighted horizon of each column"}


# ---------------------------------------------------------------------------------------------- catalogue
def _trading_days(lake: Path, d0: date, d1: date) -> list:
    out = set()
    for sub in ("bars", "bars_ticks"):
        for f in (Path(lake) / sub / "interval=1m").glob("date=*"):
            try:
                d = date.fromisoformat(f.name.split("=", 1)[1])
            except ValueError:
                continue
            if d0 <= d <= d1:
                out.add(d)
    return sorted(out)


def signal_files(store, sid: str, underlying: str, d0: date, d1: date) -> dict:
    """{day: file} of a signal's newest version in the store, over every layer (the first layer that has a day wins); folder listings only."""
    from backtester.data import LAYERS, _layer_files, _version_dir
    vdir = _version_dir(Path(store), sid)
    files: dict = {}
    if vdir is not None:
        for layer in LAYERS:
            for d, f in _layer_files(vdir, layer, underlying, d0, d1).items():
                files.setdefault(d, f)
    return files


def signal_days(store, sid: str, underlying: str, d0: date, d1: date) -> list:
    return sorted(str(d) for d in signal_files(store, sid, underlying, d0, d1))


def catalogue(lake, store, underlying: str, d0: date, d1: date | None = None, brief: bool = False, ids: list | None = None) -> dict:
    from backtester.data import _version_dir, day_columns
    from signals import catalogue as _registered                     # noqa: F401 -- registers every signal
    from signals.framework import specs
    d0, d1 = span(d0, d1)
    days = _trading_days(Path(lake), d0, d1)
    out = []
    for s in specs():
        if ids and s.id not in ids:
            continue
        vdir = _version_dir(Path(store), s.id)
        files = signal_files(store, s.id, underlying, d0, d1)
        cols = []
        if files:
            cols = day_columns(next(iter(files.values())))
        have = [d for d in days if d in files]
        out.append({"id": s.id, "family": s.family, "grid": s.grid, "kind": s.kind, "live_only": s.live_only,
                    "doc": (s.doc or "").strip().split("\n")[0][:200], "version": vdir.name if vdir else None, "columns": cols,
                    "days_with_data": len(have), "trading_days": len(days),
                    "days_track1": sum(testset.track(d) == 1 for d in have), "days_track2": sum(testset.track(d) == 2 for d in have),
                    "coverage": round(len(have) / len(days), 3) if days else None,
                    "first_day": str(min(files)) if files else None, "last_day": str(max(files)) if files else None})
    if ids and not out:
        raise Refused(f"no registered signal among {', '.join(ids)}")
    if brief:                                       # one line per signal: what the agent needs to pick columns, in a few KB
        return {"underlying": underlying, "from": str(d0), "to": str(d1), "trading_days": len(days),
                "format": "id | grid | coverage | columns",
                "signals": [f"{x['id']} | {x['grid']} | {x['coverage']} | {','.join(x['columns'])}" for x in out]}
    return {"underlying": underlying, "from": str(d0), "to": str(d1), "trading_days": len(days),
            "tracks": {"1": f"minute-candle history, before {testset.TRACK2_FROM}", "2": f"tick era, from {testset.TRACK2_FROM}"},
            "days_by_track": {"1": sum(testset.track(d) == 1 for d in days), "2": sum(testset.track(d) == 2 for d in days)}, "signals": out}


# ---------------------------------------------------------------------------------------------- signal against forward returns
IST = pd.Timedelta(hours=5, minutes=30)
FEW_VALUES = 10                                                 # a column with at most this many distinct values gets a table per value
_WHEN = re.compile(r"^\s*([A-Za-z_]\w*)\s*(==|!=|<=|>=|<|>)\s*(.+?)\s*$")
_OPS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def signal_grid(sid: str) -> str | None:
    """The registered grid of a signal ('1m', 'daily', 'snap' ...), or None for one the registry does not know."""
    try:
        from signals import catalogue as _registered                 # noqa: F401 -- registers every signal
        from signals.framework import REGISTRY
        return REGISTRY[sid][0].grid if sid in REGISTRY else None
    except Exception:  # noqa: BLE001 -- an unknown or unloadable signal is scored per minute, as before
        return None


def signal_columns(store, sid: str, underlying: str, d0: date, d1: date) -> list:
    from backtester.data import day_columns
    files = signal_files(store, sid, underlying, d0, d1)
    return day_columns(next(iter(files.values()))) if files else []


def parse_when(when: str, columns: list) -> tuple:
    """'is_expiry==true' -> (column, operator, value); refused with the signal's columns when the column is not one of them."""
    m = _WHEN.match(when or "")
    if not m:
        raise Refused(f"--when {when!r}: write COLUMN OP VALUE with OP one of == != < <= > >=, for example is_expiry==true")
    col, op, raw = m.groups()
    if col not in columns:
        raise Refused(f"--when: the signal has no column {col!r}; its columns are {', '.join(columns) or 'none'}")
    raw = raw.strip().strip("'\"")
    val = {"true": True, "false": False}.get(raw.lower())
    if val is None:
        try:
            val = float(raw)
        except ValueError:
            val = raw
    if not isinstance(val, float) and op not in ("==", "!="):
        raise Refused(f"--when {when!r}: {op} needs a number")
    return col, op, val


def when_mask(values: pd.Series, op: str, val) -> pd.Series:
    if isinstance(val, bool):
        s = values.map(lambda x: str(x).strip().lower() in ("true", "1", "1.0") if pd.notna(x) else None)
    elif isinstance(val, float):
        s = pd.to_numeric(values, errors="coerce")
    else:
        s = values.astype("string")
    return (_OPS[op](s, val).fillna(False).astype(bool) & values.notna()).to_numpy()


def _plain(v):
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    if isinstance(v, (int, float, np.integer, np.floating)):
        return round(float(v), 6)
    return str(v)


def _score(df: pd.DataFrame, quantiles: int, note: str | None) -> dict:
    """Forward returns (ret_bps) against a signal's values: a table per value when it has few, quintiles otherwise; rank IC overall and by year."""
    n, distinct = len(df), df["value"].nunique()
    out: dict = {"samples": int(n)}
    numeric = pd.to_numeric(df["value"].map(lambda x: float(x) if isinstance(x, (bool, np.bool_)) else x), errors="coerce")
    if n and distinct and distinct <= FEW_VALUES:
        tab = df.groupby("value").agg(samples=("ret_bps", "size"), mean_ret_bps=("ret_bps", "mean"),
                                      hit_rate=("ret_bps", lambda r: float((r > 0).mean())))
        out["by_value"] = [{"value": _plain(v), "samples": int(r["samples"]), "mean_ret_bps": round(float(r["mean_ret_bps"]), 4),
                            "hit_rate": round(float(r["hit_rate"]), 4)} for v, r in tab.iterrows()]
    elif n < quantiles * 10 or distinct < quantiles:
        note = "too few samples for quantiles" + (f"; {note}" if note else "")
    else:
        df = df.assign(q=pd.qcut(df["value"].rank(method="first"), quantiles, labels=False) + 1)
        tab = df.groupby("q").agg(mean_value=("value", "mean"), mean_ret_bps=("ret_bps", "mean"), hit_rate=("ret_bps", lambda r: float((r > 0).mean())),
                                  samples=("ret_bps", "size"))
        mono = float(pd.Series(tab.index, dtype=float).corr(tab["mean_ret_bps"].rank().reset_index(drop=True)))   # rank vs rank: Spearman
        out.update(quantile_monotonicity=round(mono, 3), top_minus_bottom_bps=round(float(tab["mean_ret_bps"].iloc[-1] - tab["mean_ret_bps"].iloc[0]), 3),
                   quantiles=[{"q": int(q), **{k: round(float(v), 4) for k, v in r.items()}} for q, r in tab.iterrows()])
    if numeric.notna().sum() > 2 and numeric.nunique() > 1:
        x = pd.DataFrame({"v": numeric.to_numpy(), "r": df["ret_bps"].to_numpy(), "y": df["year"].to_numpy()}).dropna()
        out["ic"] = round(float(x["v"].rank().corr(x["r"].rank())), 4)
        out["ic_by_year"] = {int(y): round(float(g["v"].rank().corr(g["r"].rank())), 4) for y, g in x.groupby("y") if len(g) > 30}
    if note:
        out["note"] = note
    return out


def _decisions_per_session(px: pd.DataFrame, store, underlying: str, signal: str, column: str, d0: date, d1: date, at: str | None) -> np.ndarray:
    """One entry bar per session: the bar whose close (ts + 1 minute) is the first at or after the decision time.  The decision time is `at`
    (IST) each session, or else the known_at of each of the signal's rows (a daily signal's value is used from the moment it is known)."""
    from backtester.data import read_signal
    if at:
        try:
            hh, mm = (int(x) for x in at.split(":"))
        except ValueError:
            raise Refused(f"--at {at!r}: write HH:MM in IST, for example 15:00") from None
        times = pd.Series([pd.Timestamp(d) + pd.Timedelta(hours=hh, minutes=mm) - IST for d in sorted(set(px["day"]))])
    else:
        times = read_signal(store, signal, underlying, d0, d1, column)["known_at"]
        times = pd.to_datetime(times).astype("datetime64[ns]").sort_values()
    closes = (px["ts"] + pd.Timedelta(minutes=1)).to_numpy()
    idx = np.searchsorted(closes, times.to_numpy(dtype="datetime64[ns]"), side="left")
    idx = idx[idx < len(px)]
    keep, seen = [], set()
    for i in idx:                                               # the first decision of a session counts; a later row the same session is dropped
        day = px["day"].iat[i]
        if day not in seen:
            seen.add(day)
            keep.append(i)
    return np.array(keep, dtype=int)


def signal_stats(lake, store, underlying: str, signal: str, column: str, d0: date, d1: date | None = None, horizons=(5, 15, 30),
                 quantiles: int = 5, at: str | None = None, when: str | None = None, sampling: str | None = None, target: str = "return") -> dict:
    """A signal column against the index's forward return (bps).  A daily-grid signal (or any signal with `at`, HH:MM IST) is sampled once
    per session at the moment its value is known (or at `at`): a daily value is a decision made once a day, and scoring it at every minute
    mostly scores yesterday's value against an arbitrary window.  Other signals are sampled every minute.  A horizon is minutes, or "close"
    (to the session's last bar).  `when` keeps only the decisions where another column of the same signal meets a condition.  `target`: the
    signed forward return (bps), its size (abs_move), or its size over the move the ATM implied volatility priced at the decision
    (move_vs_implied, SCRUM-337: above 1, a bought straddle would have earned; decisions with no implied volatility known are left out)."""
    from backtester.data import Prices, signal_panel
    from research import screen as scr
    if target not in scr.TARGETS:
        raise Refused(f"--target {target!r}: one of {', '.join(scr.TARGETS)}")
    d0, d1 = span(d0, d1)
    px = Prices(lake, underlying, d0, d1).index[["ts", "close"]].sort_values("ts").reset_index(drop=True)
    if not len(px):
        raise Refused(f"no index minutes for {underlying} in {d0}..{d1}")
    px["day"] = px["ts"].dt.date
    columns = signal_columns(store, signal, underlying, d0, d1)
    if not columns:                                                    # SCRUM-342: say so, rather than answer with no samples
        raise Refused(f"no rows of {signal} for {underlying} in {d0}..{d1}: the signal has no data there (research signals --brief shows coverage)")
    if column not in columns:
        raise Refused(f"the signal {signal} has no column {column!r}; its columns are {', '.join(columns)}")
    grid = signal_grid(signal)
    sampling = sampling or ("per_session" if at or grid == "daily" else "per_minute")
    if sampling == "per_session":
        rows = _decisions_per_session(px, store, underlying, signal, column, d0, d1, at)
    else:
        rows = np.arange(len(px))
    decide = px["ts"].iloc[rows] + pd.Timedelta(minutes=1)                # known at the bar's close, when a decision would be made
    needs = [(signal, column)]
    cond = parse_when(when, columns) if when else None
    if cond and cond[0] != column:
        needs.append((signal, cond[0]))
    panel = signal_panel(store, underlying, d0, d1, needs, decide)
    order = np.argsort(decide.to_numpy(), kind="stable")                 # the panel comes back sorted by time
    value = pd.Series(index=rows[order], data=panel[f"{signal}.{column}"].to_numpy()).reindex(rows)
    keep = value.notna().to_numpy().copy()
    if cond:
        cv = pd.Series(index=rows[order], data=panel[f"{signal}.{cond[0]}"].to_numpy()).reindex(rows)
        keep &= when_mask(cv, cond[1], cond[2])
    rows, value = rows[keep], value[keep].to_numpy()
    clock = None
    if sampling == "per_minute":                                          # the score of the screen: each minute against the same clock minute of earlier days
        clock = scr.Clock(px["day"].to_numpy(), (px["ts"].dt.hour * 60 + px["ts"].dt.minute).to_numpy())
        full = np.full(len(px), np.nan)
        full[rows] = pd.to_numeric(pd.Series(value).map(lambda x: float(x) if isinstance(x, (bool, np.bool_)) else x), errors="coerce")
        z = clock.rank(full)
    out = {"signal": signal, "column": column, "underlying": underlying, "from": str(d0), "to": str(d1), "grid": grid, "sampling": sampling,
           "decision": (f"at {at} IST" if at else "when each value is known") if sampling == "per_session" else "every minute",
           "days": int(px["day"].nunique()), "horizons": {}}
    if when:
        out["when"] = when
    out["target"] = target
    iv = scr.implied_vol(store, underlying, d0, d1, px["ts"].iloc[rows] + pd.Timedelta(minutes=1)) if target == "move_vs_implied" else None
    if iv is not None:
        out["decisions_without_implied_vol"] = int((~np.isfinite(iv)).sum())
    out["sessions" if sampling == "per_session" else "minutes_with_value"] = int(len(rows))
    last_of_day = px.groupby("day")["ts"].transform("max").to_numpy()
    by_ts = pd.Series(np.arange(len(px)), index=px["ts"])
    for h in horizons:
        if str(h) == "close":
            fwd = np.searchsorted(px["ts"].to_numpy(), last_of_day[rows])
            ok = fwd > rows
            label = "close"
        else:
            ahead = px["ts"].to_numpy()[rows] + np.timedelta64(int(h), "m")
            fwd = by_ts.reindex(ahead).to_numpy()
            ok = ~np.isnan(fwd)
            fwd = np.where(ok, fwd, 0).astype(int)
            ok &= px["day"].to_numpy()[fwd] == px["day"].to_numpy()[rows]
            label = f"{int(h)}m"
        r, f = rows[ok], fwd[ok]
        y = (px["close"].to_numpy()[f] / px["close"].to_numpy()[r] - 1) * 1e4
        if target != "return":
            y = np.abs(y)
        if target == "move_vs_implied":
            mins = (px["ts"].to_numpy()[f] - px["ts"].to_numpy()[r]) / np.timedelta64(1, "m")
            imp = scr.implied_move_bps(iv[ok], mins)
            with np.errstate(invalid="ignore", divide="ignore"):
                y = np.where(imp > 0, y / imp, np.nan)
        keep_y = np.isfinite(y)
        df = pd.DataFrame({"value": value[ok][keep_y], "ret_bps": y[keep_y], "year": px["ts"].iloc[r[keep_y]].dt.year.to_numpy()})
        note = ("one sample per session" if sampling == "per_session" else
                "one sample per minute: they overlap, and ic and the quantiles mix times of day and price levels.  Judge the signal by same_clock: one score per session, against the same clock minute of earlier days")
        out["horizons"][label] = _score(df, quantiles, note)
        if clock is not None:
            fwd = np.full(len(px), np.nan)
            fwd[r[keep_y]] = y[keep_y]
            out["horizons"][label]["same_clock"] = {k: v for k, v in scr._row(clock.scores(z, clock.outcome(fwd, centre=target != "return"))).items()
                                                    if k != "p"}
    return out


# ---------------------------------------------------------------------------------------------- the trial log
def calls_path() -> Path:
    return research_dir() / "calls.jsonl"


def log_call(run: str | None, cmd: str, args: dict, out: dict | None = None, error: str | None = None) -> None:
    """One line per research command of an agent run (SCRUM-342): what was asked, how signal-stats sampled, and any refusal or note that
    said data was missing.  run-check reads it; nothing is logged outside an agent run."""
    if not run:
        return
    rec = {"at": _now().isoformat(timespec="seconds"), "agent_run": run, "cmd": cmd,
           **{k: v for k, v in args.items() if v is not None and not isinstance(v, (dict, list))}}
    if isinstance(out, dict):
        for k in ("sampling", "target", "trial_id"):
            if out.get(k) is not None:
                rec[k] = out[k]
        summ = out.get("summary") if isinstance(out.get("summary"), dict) else {}
        notes = out.get("notes") if isinstance(out.get("notes"), list) else summ.get("notes") if isinstance(summ.get("notes"), list) else []
        notes = [str(n) for n in notes if n]
        if notes:
            rec["notes"] = notes[:10]
    if error:
        rec["error"] = str(error)[:500]
    p = calls_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps(rec, default=str) + "\n")


def read_calls(run: str) -> list:
    p = calls_path()
    return [r for r in (json.loads(x) for x in p.read_text().splitlines() if x.strip()) if r.get("agent_run") == run] if p.exists() else []


def shape(cfg_or_strategy) -> dict:
    """What run-check needs of a tested strategy (SCRUM-342), as the engine ran it: instrument, right, hold and stop."""
    from backtester import spec
    st = cfg_or_strategy if isinstance(cfg_or_strategy, spec.Strategy) else spec.from_dict(cfg_or_strategy)
    return {"instrument_kind": st.instrument.kind, "right": st.instrument.right if st.instrument.kind == "option" else None,
            "max_hold_minutes": st.exit.max_hold_minutes, "stop_loss_pct": st.exit.stop_loss_pct,
            "entry_signals": sorted({c.signal for c in (*st.entry.all, *st.entry.any)})}


COMBO_SIGNAL = "combo_score"


def is_combination(t: dict) -> bool:
    """A combination trial (SCRUM-348): its entry reads at least two different signals, or the model's combo_score."""
    sigs = t.get("entry_signals") or []
    return len(set(sigs)) >= 2 or COMBO_SIGNAL in sigs


SETTINGS = ("config", "config_run")


def settings_of(cfg: dict, ran: dict) -> dict:
    """What a trial logs of its settings (SCRUM-368): `config` as given (config_hash is its hash) and, when the owner's limits changed them,
    `config_run`, the settings that ran."""
    return {"config": cfg, **({"config_run": ran} if ran != cfg else {})}


def trials(strategy: str | None = None, family: str | None = None, kind: str | None = None, run: str | None = None, last: int = 50,
           trial: str | None = None, settings: bool = False) -> dict:
    """The trial log, filtered, and the journal.  The full settings are left out of a list (the agent reads it: 50 trials of them are long)
    unless `settings`; `trial` gives one trial with its settings and no journal."""
    rows = read_trials(trials_path())
    if trial:
        one = [t for t in rows if t.get("trial_id") == trial]
        if not one:
            raise Refused(f"no trial {trial!r} in the trial log")
        return {"total_in_log": len(rows), "matching": 1, "trials": one, **_no_settings(one)}
    keep = [t for t in rows if (not strategy or t.get("strategy") == strategy) and (not family or t.get("family_hash") == family)
            and (not kind or t.get("kind") == kind) and (not run or t.get("agent_run") == run)]
    j = journal_path()
    keep, matching = keep[-last:], len(keep)
    more = _no_settings(keep) if settings else {}
    if not settings:
        keep = [{k: v for k, v in t.items() if k not in SETTINGS} for t in keep]
    return {"total_in_log": len(rows), "matching": matching, "trials": keep, **more,
            "journal": j.read_text()[-20000:] if j.exists() else ""}


def _no_settings(rows: list) -> dict:
    ids = [t.get("trial_id") for t in rows if t.get("config_hash") and "config" not in t]
    note = "without_settings: logged with only the hash of their settings (before SCRUM-368, or the result of a forward test)"
    return {"without_settings": ids, "note": note} if ids else {}


# ---------------------------------------------------------------------------------------------- running things
def _load_config(path) -> dict:
    """A strategy's settings: a TOML or JSON file, or the JSON itself (the agent has no file access, so it passes settings inline)."""
    import json
    from backtester import spec
    if isinstance(path, dict):
        return path
    if str(path).lstrip().startswith("{"):
        d = json.loads(str(path))
        if not isinstance(d, dict):
            raise ValueError("--config: a JSON object of strategy settings")
        return d
    p = Path(path)
    if p.suffix == ".json":
        return json.loads(p.read_text())
    return spec.load_dict(p)


def _months(v: str) -> float:
    v = str(v).strip().upper()
    return float(v[:-1]) if v.endswith("M") else float(v[:-1]) / 21 if v.endswith("D") else float(v)


def _walkforward_estimate(lake, store, cfg: dict, grid: dict, d0: date, d1: date, kw: dict) -> dict:
    """A walk-forward replays each training session once per grid setting in each window that holds it (train / step of them), and each
    validation session once plus once per random-entry run.  Timed on the first open sessions; refused over --max-minutes (default 55)."""
    from backtester import spec, sweep as sw, testset
    from backtester.engine import Backtest
    spans = testset.open_spans(d0, d1)
    if not spans:
        return {}
    a, b = spans[0]
    probe = Backtest(spec.from_dict(cfg), lake, store, a, min(b, a + timedelta(days=60)))
    sec, _ = _seconds_per_session(probe)
    sessions = sum(len(_trading_days(Path(lake), x, y)) for x, y in spans)
    train, test = _months(kw.get("train", "12M")), _months(kw.get("test", "3M"))
    step = _months(kw.get("step") or kw.get("test", "3M"))
    combos = len(sw.expand(grid or {}, kw.get("cap", sw.MAX_TRIALS)))
    runs = max(1, round(combos * train / max(step, 1e-9) + 1 + int(kw.get("baseline", 20)) * test / max(train + test, 1e-9)))
    return runtime_guard("walkforward", sec, sessions, runs, d1, kw.get("max_minutes"))


BASELINE_SCREEN = 5                                             # random-entry runs of a screening backtest; the walk-forward gate keeps 20
MAX_MINUTES = {"backtest": 25, "sweep": 25, "walkforward": 55}  # refused above these (the agent's shell gives a command at most 60 minutes)
CALIBRATION_SESSIONS = 8                                        # sessions timed to estimate a run before it starts


def _seconds_per_session(bt) -> tuple:
    """(seconds one session takes, sessions in the range), timed on the first few sessions of `bt` (its entry counters are reset after)."""
    import time
    from backtester.engine import Result
    days = [d for d in bt.prices.days() if bt.d0 <= d <= bt.d1]
    probe = days[:CALIBRATION_SESSIONS]
    t0 = time.perf_counter()
    scratch = Result(bt.s)
    for d in probe:
        bt.run_day(d, scratch)
    sec = (time.perf_counter() - t0) / max(len(probe), 1)
    bt.entry_checks = bt.entry_signals = 0
    return sec, len(days)


def runtime_guard(what: str, sec: float, sessions: int, runs: int, d1: date, max_minutes: float | None = None) -> dict:
    """The estimated minutes of `runs` replays of `sessions` sessions at `sec` each; refused (with a range that fits) above the limit."""
    limit = MAX_MINUTES[what] if max_minutes is None else max_minutes
    minutes = sec * sessions * runs / 60
    est = {"sessions": sessions, "seconds_per_session": round(sec, 3), "runs": runs, "minutes": round(minutes, 1), "max_minutes": limit}
    if minutes > limit:
        fit = max(1, int(limit * 60 / max(sec * runs, 1e-9)))
        start = d1 - timedelta(days=int(fit * 7 / 5))
        raise Refused(f"this {what} would take about {minutes:.0f} minutes ({sessions} sessions x {runs} runs at {sec:.2f} s a session), over "
                      f"--max-minutes {limit:g}.  About {fit} sessions fit: try --from {start} (or fewer random-entry runs, or a smaller grid)")
    return est


def owner_limits(cfg: dict) -> dict:
    """The strategy's settings inside the owner's limits (research/constraints.toml, SCRUM-338): what every research run trades, as the paper
    trader would.  A looser limit in the strategy's own [constraints] is refused."""
    from backtester import constraints
    return constraints.clamp(cfg, constraints.for_config(cfg))


def backtest(lake, store, config_path, d0: date, d1: date | None = None, baseline: int = BASELINE_SCREEN, seed: int = 0, run: str | None = None,
             max_minutes: float | None = None) -> dict:
    import time
    from backtester import report, spec, validate
    from backtester.engine import Backtest
    from backtester.manifest import _git
    d0, d1 = span(d0, d1)
    cfg = _load_config(config_path)
    limited = owner_limits(cfg)
    st = spec.from_dict(limited)
    t0 = time.perf_counter()
    bt = Backtest(st, lake, store, d0, d1)
    est = runtime_guard("backtest", *_seconds_per_session(bt), 1 + max(baseline, 0), d1, max_minutes)
    res = bt.run()
    summ = report.summary(res)
    base = validate.random_baseline(bt, res, baseline, seed) if baseline > 0 else {}
    from backtester.sweep import metrics
    m = metrics(summ)
    tid = log_trial(trials_path(), {"at": _now().isoformat(timespec="seconds"), "kind": "backtest", "agent_run": run, "strategy": st.name,
                                    "family_hash": spec.config_hash(cfg), "config_hash": spec.config_hash(cfg), **settings_of(cfg, limited),
                                    "from": str(d0), "to": str(d1), "commit": _git("rev-parse", "--short", "HEAD"), **m, **shape(st),
                                    "p_value": base.get("p_value"), "percentile": base.get("percentile")})
    return {"trial_id": tid, "summary": {k: summ.get(k) for k in (*m, "exits", "by_tier", "notes", "skipped")}, "random_baseline": base,
            "cost_sensitivity": validate.cost_sensitivity(res), "runtime": {"estimate": est, "minutes": round((time.perf_counter() - t0) / 60, 1)}}


def sweep(lake, store, config_path, grid: dict, d0: date, d1: date | None = None, cap: int = 50, run: str | None = None,
          max_minutes: float | None = None) -> dict:
    from backtester import spec
    from backtester import sweep as sw
    from backtester.engine import Backtest
    d0, d1 = span(d0, d1)
    cfg = owner_limits(_load_config(config_path))
    probe = Backtest(spec.from_dict(cfg), lake, store, d0, d1)
    est = runtime_guard("sweep", *_seconds_per_session(probe), len(sw.expand(grid, cap)), d1, max_minutes)
    table = sw.run(cfg, grid, lake, store, d0, d1, trials_path(), cap=cap, sweep_id=f"{run or 'manual'}-{_now().strftime('%H%M%S')}",
                   prices=probe.prices, tag={"agent_run": run}, describe=shape)
    ids = [t["trial_id"] for t in read_trials(trials_path())[-len(table):]]
    return {"trials": len(table), "trial_ids": ids, "runtime_estimate": est, "table": table.head(20).replace({np.nan: None}).to_dict("records"),
            "note": "in-sample: the best of these tries is flattered by the choice; judge it with walkforward"}


def walkforward(lake, store, config_path, grid: dict, d0: date, d1: date | None = None, run: str | None = None, budget: int = WF_BUDGET,
                **kw) -> dict:
    from backtester import spec
    from backtester import walkforward as wf
    from backtester.sweep import metrics
    d0, d1 = span(d0, d1, across_test_set=True)
    run = run or "manual"
    used = [t for t in read_trials(trials_path()) if t.get("kind") == "walkforward" and t.get("agent_run") == run]
    if len(used) >= budget:
        raise Refused(f"walk-forward budget spent: {len(used)} of {budget} for run {run!r}.  Every out-of-sample look is a try; more would turn "
                      "the out-of-sample data into training data")
    cfg = _load_config(config_path)
    limited = owner_limits(cfg)
    est = _walkforward_estimate(lake, store, limited, grid, d0, d1, kw)
    r = wf.run(limited, grid, lake, store, d0, d1, trials_path(), **{k: v for k, v in kw.items() if k != "max_minutes"})
    g, b, dsr = r["gate"], r["random_baseline"], r["deflated_sharpe"]
    tid = log_trial(trials_path(), {"at": _now().isoformat(timespec="seconds"), "kind": "walkforward", "agent_run": run,
                                    "strategy": spec.from_dict(cfg).name, "family_hash": spec.config_hash(cfg), "config_hash": spec.config_hash(cfg),
                                    **settings_of(cfg, limited), "from": str(d0), "to": str(d1), "wf_run": r["run_id"], "grid": grid,
                                    **metrics(r["oos"]), **shape(limited),
                                    "p_value": b.get("p_value"), "dsr": dsr.get("dsr"), "promotable": g["promotable"], "reasons": g["reasons"],
                                    "evidence_weight": g.get("evidence", {}).get("weight"), "paper_only": g.get("evidence", {}).get("paper_only")})
    return {"trial_id": tid, "budget_left": budget - len(used) - 1, "runtime_estimate": est, "oos": {k: r["oos"].get(k) for k in metrics(r["oos"])},
            "windows": [{"window": w["window"], "training_from": w["train_from"], "training_to": w["train_to"], "validation_from": w["test_from"],
                         "validation_to": w["test_to"], "chosen": w["chosen"], "neighbourhood": w["neighbourhood"],
                         "training_net": w["train"].get("net"), "validation_net": w["test"].get("net")} for w in r["windows"]],
            "spans": r["settings"]["spans"],
            "random_baseline": b, "deflated_sharpe": dsr, "gate": g}


def optimise(lake, store, config_path, space: dict, d0: date, d1: date | None = None, run: str | None = None, n_trials: int = OPT_TRIALS,
             seed: int = 0, budget: int = OPT_BUDGET) -> dict:
    from backtester import constraints
    from backtester import optimise as opt
    d0, d1 = span(d0, d1)
    run = run or "manual"
    used = {t.get("sweep") for t in read_trials(trials_path()) if t.get("kind") == "opt" and t.get("agent_run") == run}
    if len(used) >= budget:
        raise Refused(f"optimiser budget spent: {len(used)} of {budget} studies for run {run!r}")
    cfg = _load_config(config_path)
    # the study number keeps two studies started in the same second apart: the budget counts distinct ids
    out = opt.run(cfg, space, lake, store, d0, d1, trials_path(), n_trials, seed, constraints.for_config(cfg),
                  study_id=f"{run}-opt{len(used) + 1}-{_now().strftime('%H%M%S')}", tag={"agent_run": run})
    table = out.pop("table")
    return {**out, "budget_left": budget - len(used) - 1, "top": table.head(10).replace({np.nan: None}).to_dict("records")}


# ---------------------------------------------------------------------------------------------- checking a recommendation
NUMERIC = ("net", "gross", "costs", "trades", "win_rate", "profit_factor", "avg_net", "sharpe_daily_annualised", "max_drawdown", "days_traded",
           "p_value", "percentile", "dsr")


def _close(a, b) -> bool:
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return False
    return math.isclose(a, b, rel_tol=TOLERANCE, abs_tol=1.0 if max(abs(a), abs(b)) >= 10 else 1e-3)


def sells_options(cfg: dict) -> bool:
    """Option selling is not allowed (owner, 4 Dec 2026): a strategy may buy options and buy or sell futures."""
    i = (cfg or {}).get("instrument") or {}
    return i.get("kind") == "option" and i.get("side") == "sell"


def _trial_ref(ref, log: dict) -> str | None:
    """An error for a cited id: a trial id must be in the log; a survey reference (audit:, screen:, weights:) is accepted as it is."""
    if not isinstance(ref, str) or not ref:
        return f"{ref!r} is not an id"
    if ref.split(":", 1)[0] in SURVEY_REFS and ":" in ref:
        return None
    return None if ref in log else f"trial {ref!r} is not in the trial log"


SURVEY_REFS = ("audit", "screen", "weights")


def validate_report(rec: dict) -> dict:
    """The harness's reading of a survey report (SCRUM-237): its shape, every cited trial in the log, ranks 1..n, tracks 1 or 2, three to five
    seed strategies that are valid configs with no option selling; and per hypothesis the evidence weight from the table, next to the quoted one."""
    from backtester import spec
    from research import evidence as ev
    errors: list = []
    log = {t["trial_id"]: t for t in read_trials(trials_path()) if "trial_id" in t}
    for key, typ in (("run_id", str), ("summary", str), ("data_to_capture", list), ("signals_to_retune", list), ("hypotheses", list),
                     ("seed_strategies", list), ("rejected", list)):
        if not isinstance(rec.get(key), typ):
            errors.append(f"'{key}' is missing or not a {typ.__name__}")

    def refs(where, xs):
        if not isinstance(xs, list):
            errors.append(f"{where}: the cited ids are not a list")
            return
        errors.extend(f"{where}: {e}" for e in (_trial_ref(x, log) for x in xs) if e)

    for i, d in enumerate(rec.get("data_to_capture") or [], 1):
        if not isinstance(d, dict) or not all(isinstance(d.get(k), str) and d.get(k) for k in ("what", "why")):
            errors.append(f"data_to_capture {i}: needs 'what' and 'why'")
            continue
        refs(f"data_to_capture {i}", d.get("evidence", []))
    for i, d in enumerate(rec.get("signals_to_retune") or [], 1):
        if not isinstance(d, dict) or not all(d.get(k) not in (None, "") for k in ("signal", "current", "proposed")):
            errors.append(f"signals_to_retune {i}: needs 'signal', 'current' and 'proposed'")
            continue
        refs(f"signals_to_retune {i}", d.get("evidence", []))
    hyps, asof = [], date.today() - timedelta(days=1)
    ranks = []
    for i, h in enumerate(rec.get("hypotheses") or [], 1):
        where = f"hypothesis {i}"
        if not isinstance(h, dict):
            errors.append(f"{where}: not an object")
            continue
        if not isinstance(h.get("hypothesis"), str) or not h.get("hypothesis"):
            errors.append(f"{where}: 'hypothesis' is missing")
        if h.get("track") not in (1, 2):
            errors.append(f"{where}: 'track' must be 1 or 2")
        w = h.get("evidence_weight")
        if not isinstance(w, (int, float)) or isinstance(w, bool) or not 0 <= w <= 1:
            errors.append(f"{where}: 'evidence_weight' must be a number in [0, 1]")
        if isinstance(h.get("rank"), int) and not isinstance(h.get("rank"), bool):
            ranks.append(h["rank"])
        else:
            errors.append(f"{where}: 'rank' must be an integer")
        refs(where, h.get("trial_ids", []))
        sigs = [x for x in h.get("signals") or [] if isinstance(x, str)]
        table = {u: ev.weight(sigs, asof, u) for u in ("NIFTY", "BANKNIFTY")} if sigs else {}
        hyps.append({"rank": h.get("rank"), "track": h.get("track"), "quoted_weight": w, "signals": sigs,
                     "table_weight": {u: (None if x is None else round(x, 4)) for u, x in table.items()}})
    if ranks and sorted(ranks) != list(range(1, len(ranks) + 1)):
        errors.append(f"hypotheses: ranks {sorted(ranks)} are not 1..{len(ranks)}")
    seeds = rec.get("seed_strategies") if isinstance(rec.get("seed_strategies"), list) else []
    if not 3 <= len(seeds) <= 5:
        errors.append(f"seed_strategies: {len(seeds)} given, three to five are needed")
    out = []
    for i, sd in enumerate(seeds, 1):
        where = f"seed strategy {i}"
        if not isinstance(sd, dict) or not isinstance(sd.get("config"), dict):
            errors.append(f"{where}: needs a 'config' object")
            continue
        if sd.get("track") not in (1, 2):
            errors.append(f"{where}: 'track' must be 1 or 2")
        if sells_options(sd["config"]):
            errors.append(f"{where}: sells options, which is not allowed")
        ok = True
        try:
            spec.from_dict(sd["config"])
        except Exception as exc:                                          # noqa: BLE001 -- any invalid setting is reported, not raised
            errors.append(f"{where}: the config is not a valid strategy: {exc}")
            ok = False
        refs(where, sd.get("trial_ids", []))
        h = spec.config_hash(sd["config"])
        ran = [t for t in (log.get(x) for x in sd.get("trial_ids") or [] if isinstance(x, str)) if t and h in (t.get("config_hash"), t.get("family_hash"))]
        if not ran:
            errors.append(f"{where}: none of its cited trials ran these settings (config hash {h})")
        out.append({"title": sd.get("title"), "track": sd.get("track"), "config_hash": h, "valid_config": ok, "trials": [t["trial_id"] for t in ran]})
    return {"valid": not errors, "errors": errors, "hypotheses": hyps, "seed_strategies": out}


def validate(rec: dict, rejected_rule: bool = False) -> dict:
    """{"valid": bool, "errors": [...], "proposals": [{"title", "config_hash", "oos_trial", "promotable"}]}: the harness's reading of a
    recommendation.  `promotable` is copied from the log's walk-forward record, never from the recommendation."""
    from backtester import spec
    errors: list = []
    log = {t["trial_id"]: t for t in read_trials(trials_path()) if "trial_id" in t}
    for key, typ in (("run_id", str), ("summary", str), ("proposals", list)):
        if not isinstance(rec.get(key), typ):
            errors.append(f"'{key}' is missing or not a {typ.__name__}")
    out = []
    for i, p in enumerate(rec.get("proposals") or []):
        where = f"proposal {i + 1}"
        if not isinstance(p, dict):
            errors.append(f"{where}: not an object")
            continue
        for key, typ in (("title", str), ("hypothesis", str), ("config", dict), ("evidence", list)):
            if not isinstance(p.get(key), typ):
                errors.append(f"{where}: '{key}' is missing or not a {typ.__name__}")
        if not isinstance(p.get("config"), dict) or not isinstance(p.get("evidence"), list):
            continue
        try:
            spec.from_dict(p["config"])
        except Exception as exc:                                          # noqa: BLE001 -- any invalid setting is reported, not raised
            errors.append(f"{where}: the config is not a valid strategy: {exc}")
        if sells_options(p["config"]):
            errors.append(f"{where}: sells options, which is not allowed")
        h = spec.config_hash(p["config"])
        matched, oos = False, None
        for j, ev in enumerate(p["evidence"]):
            tid = ev.get("trial_id") if isinstance(ev, dict) else None
            t = log.get(tid)
            if t is None:
                errors.append(f"{where}, evidence {j + 1}: trial {tid!r} is not in the trial log")
                continue
            if h in (t.get("config_hash"), t.get("family_hash")):
                matched = True
            for k, v in (ev.get("metrics") or {}).items():
                if k not in NUMERIC:
                    errors.append(f"{where}, trial {tid}: '{k}' is not a number the log records")
                elif not _close(v, t.get(k)):
                    errors.append(f"{where}, trial {tid}: quotes {k} = {v}, the log says {t.get(k)}")
            if t.get("kind") == "walkforward" and h in (t.get("config_hash"), t.get("family_hash")):
                oos = t
        if p["evidence"] and not matched:
            errors.append(f"{where}: none of the cited trials ran these settings (config hash {h})")
        out.append({"title": p.get("title"), "config_hash": h, "oos_trial": oos["trial_id"] if oos else None,
                    "promotable": bool(oos and oos.get("promotable")), "gate_reasons": oos.get("reasons") if oos else ["no walk-forward trial cited"]})
    if rejected_rule:
        errors += rejected_errors(rec, log)
    return {"valid": not errors, "errors": errors, "proposals": out}


TESTED = ("backtest", "sweep", "walkforward", "opt")                  # the kinds of trial that test an idea


def _missing_reported(what: str, calls: list) -> bool:
    """Whether a tool of this run reported `what` missing: a refusal or a note of this run contains it whole, or, when `what` is a column
    id (SIG.COL), names its signal as a whole word.  Free text is matched whole only (loop review of #171: a prefix match let any note
    that shared the words before a full stop count)."""
    w = what.strip().lower()
    if len(w) < 3:
        return False
    texts = [str(c.get("error") or "").lower() for c in calls] + [str(n).lower() for c in calls for n in c.get("notes", [])]
    if any(w in t for t in texts):
        return True
    m = re.fullmatch(r"([a-z0-9_]{3,})\.[a-z0-9_]+", w)
    return bool(m) and any(re.search(rf"\b{re.escape(m.group(1))}\b", t) for t in texts)


def rejected_errors(rec: dict, log: dict | None = None) -> list:
    """The weekly rule (SCRUM-342): every rejected idea cites the trial (backtest, sweep, walk-forward or optimiser study) of this run that
    rejected it, in `trial_ids`, or names in `missing_data` the data a tool of this run reported missing.  On 13 Dec two ideas were rejected
    from a screen alone."""
    run = rec.get("run_id")
    log = log if log is not None else {t["trial_id"]: t for t in read_trials(trials_path()) if "trial_id" in t}
    calls = read_calls(run) if run else []
    errors = []
    rejected = rec.get("rejected", [])
    if not isinstance(rejected, list):
        return ["'rejected' is not a list"]
    for i, r in enumerate(rejected, 1):
        where = f"rejected {i} ({r.get('idea', '?')})" if isinstance(r, dict) else f"rejected {i} ({r!r})"
        if not isinstance(r, dict):
            errors.append(f"{where}: not an object")
            continue
        ids = r.get("trial_ids") or ([r["trial_id"]] if r.get("trial_id") else [])
        ok = [x for x in ids if isinstance(x, str) and log.get(x, {}).get("kind") in TESTED and log[x].get("agent_run") == run]
        if ok:
            continue
        if isinstance(r.get("missing_data"), str) and r["missing_data"].strip():
            if _missing_reported(r["missing_data"], calls):
                continue
            errors.append(f"{where}: no tool of this run reported {r['missing_data']!r} missing")
            continue
        bad = [x for x in ids if x not in ok]
        errors.append(f"{where}: cites no backtest, sweep or walk-forward of this run" + (f" ({', '.join(map(str, bad))} are not)" if bad else "")
                      + "; backtest the idea before rejecting it, or name the missing data in 'missing_data'")
    return errors


# ---------------------------------------------------------------------------------------------- the goal's done check
HOLD_RANGE = (120, 375)                                               # minutes: the owner's 2-3 hour target, at most the full session


def runs_dir() -> Path:
    return research_dir() / "runs"


def latest_run(mode: str = "weekly") -> str | None:
    """The newest run folder of `mode` (by its meta.json start time)."""
    best = None
    for f in runs_dir().glob("*/meta.json") if runs_dir().is_dir() else []:
        try:
            m = json.loads(f.read_text())
        except ValueError:
            continue
        if m.get("mode", "weekly") == mode and (best is None or str(m.get("started")) > best[0]):
            best = (str(m.get("started")), f.parent.name)
    return best[1] if best else None


def run_check(run: str = "latest", min_option_trials: int = 3, min_combo_trials: int = 0) -> dict:
    """Did a weekly run do what the goal (SCRUM-335) asks: at least `min_option_trials` option trials held 120-375 minutes with a stop, every
    rejected idea backtested (or its missing data reported by a tool), and every daily signal it judged screened per session?  Exit 0 only
    when every check passes; the missing items are listed."""
    run_id = latest_run() if run == "latest" else run
    if not run_id:
        raise Refused("no weekly run folder under " + str(runs_dir()))
    folder = runs_dir() / run_id
    meta = json.loads((folder / "meta.json").read_text()) if (folder / "meta.json").exists() else {}
    rec_path = folder / "recommendation.json"
    rec = json.loads(rec_path.read_text()) if rec_path.exists() else None
    log = {t["trial_id"]: t for t in read_trials(trials_path()) if "trial_id" in t}
    mine = [t for t in log.values() if t.get("agent_run") == run_id]
    calls = read_calls(run_id)
    checks, missing = {}, []

    lo, hi = HOLD_RANGE
    opt = [t for t in mine if t.get("kind") in TESTED and t.get("instrument_kind") == "option" and t.get("stop_loss_pct")
           and t.get("max_hold_minutes") is not None and lo <= float(t["max_hold_minutes"]) <= hi]
    checks["option_trials"] = {"count": len(opt), "needed": min_option_trials, "ok": len(opt) >= min_option_trials,
                               "trial_ids": [t["trial_id"] for t in opt][:20]}
    if not checks["option_trials"]["ok"]:
        others = sum(t.get("instrument_kind") == "option" for t in mine if t.get("kind") in TESTED)
        missing.append(f"{len(opt)} option trials held {lo}-{hi} minutes with a stop, {min_option_trials} needed"
                       + (f" ({others - len(opt)} other option trials had no stop or a hold outside that range)" if others > len(opt) else ""))

    combo = [t for t in mine if t.get("kind") in TESTED and is_combination(t)]
    checks["combination_trials"] = {"count": len(combo), "needed": min_combo_trials, "ok": len(combo) >= min_combo_trials,
                                    "trial_ids": [t["trial_id"] for t in combo][:20]}
    if not checks["combination_trials"]["ok"]:
        missing.append(f"{len(combo)} combination trials (two or more signals, or {COMBO_SIGNAL}), {min_combo_trials} needed")

    if rec is None:
        checks["rejected"] = {"ok": False, "detail": f"no recommendation.json (outcome {meta.get('outcome')!r})"}
        missing.append(f"the run left no answer (outcome {meta.get('outcome')!r}): its rejected ideas cannot be checked")
    else:
        errs = rejected_errors({**rec, "run_id": run_id}, log)
        checks["rejected"] = {"count": len(rec.get("rejected") or []), "ok": not errs, "errors": errs}
        missing += errs

    from signals import catalogue as _registered                     # noqa: F401 -- registers every signal
    from signals.framework import REGISTRY
    stats = [c for c in calls if c.get("cmd") == "signal-stats" and not c.get("error")]
    daily_per_minute = sorted({c.get("signal") for c in stats if c.get("signal") in REGISTRY and REGISTRY[c["signal"]][0].grid == "daily"
                               and c.get("sampling") == "per_minute"})
    screened = any(c.get("cmd") == "screen" and not c.get("error") for c in calls) or any(c.get("sampling") == "per_session" for c in stats)
    checks["screening"] = {"screen_or_per_session": screened, "daily_signals_per_minute": daily_per_minute,
                           "ok": screened and not daily_per_minute}
    if not screened:
        missing.append("neither `research screen` nor a per-session signal-stats was run")
    if daily_per_minute:
        missing.append(f"daily signals judged per minute: {', '.join(daily_per_minute)}")
    passed = all(c["ok"] for c in checks.values())
    return {"run": run_id, "outcome": meta.get("outcome"), "passed": passed, "checks": checks, "missing": missing}


def validate_iteration(rec: dict) -> dict:
    """A campaign iteration's answer (SCRUM-239): the weekly checks (validate) plus the backlog: every item has an id, a hypothesis, a track
    (1 or 2) and a status in BACKLOG_STATUS, and cites only trials in the log.  "passed" is not the agent's to give: the harness marks a
    candidate from the logged walk-forward's gate.  Adds "backlog" (the items as checked) and "best" (the best cited walk-forward)."""
    v = validate(rec)
    errors = list(v["errors"])
    log = {t["trial_id"]: t for t in read_trials(trials_path()) if "trial_id" in t}
    items = rec.get("backlog")
    if not isinstance(items, list):
        errors.append("'backlog' is missing or not a list")
        items = []
    seen, out = set(), []
    for i, h in enumerate(items, 1):
        where = f"backlog {i}"
        if not isinstance(h, dict) or not isinstance(h.get("id"), str) or not isinstance(h.get("hypothesis"), str):
            errors.append(f"{where}: needs 'id' and 'hypothesis'")
            continue
        if h["id"] in seen:
            errors.append(f"{where}: id {h['id']!r} repeated")
        seen.add(h["id"])
        if h.get("status") not in BACKLOG_STATUS:
            errors.append(f"{where}: status must be one of {', '.join(BACKLOG_STATUS)}")
        if h.get("track") not in (1, 2):
            errors.append(f"{where}: 'track' must be 1 or 2")
        for tid in h.get("trial_ids") or []:
            if tid not in log:
                errors.append(f"{where}: trial {tid!r} is not in the trial log")
        out.append({k: h.get(k) for k in ("id", "hypothesis", "track", "status", "trial_ids", "note")})
    for key in ("rejected", "open_questions"):
        if key in rec and not isinstance(rec[key], list):
            errors.append(f"'{key}' is not a list")
    best = None
    for p in v["proposals"]:
        t = log.get(p["oos_trial"]) if p["oos_trial"] else None
        if t is not None and t.get("net") is not None and (best is None or t["net"] > best["net"]):
            best = {"trial_id": t["trial_id"], "title": p["title"], "net": t["net"], "trades": t.get("trades"), "dsr": t.get("dsr"),
                    "promotable": bool(t.get("promotable")), "config_hash": p["config_hash"]}
    return {**v, "valid": not errors, "errors": errors, "backlog": out, "best": best}

