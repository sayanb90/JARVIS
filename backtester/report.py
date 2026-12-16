"""
What a backtest made, and how (SCRUM-217): the trades, the P&L per day, and a summary with the numbers a strategy is judged on.

  trades_frame(res)   one row per round trip: contract, lots, prices, reason for the exit, gross, costs, net, conviction score and scale, planned risk
  daily_frame(res)    one row per trading day the backtest saw (days without a trade at 0): trades, gross, costs, net, cumulative net, drawdown
  summary(res)        totals, win rate, average win and loss, profit factor, Sharpe (daily, x sqrt 250), max drawdown, worst day against the budget,
                      exits by reason, and the same numbers per conviction tier (does a bigger score really earn more?); fills by the source of
                      their half-spread (measured | fixed | none) and, for options, the trades on an expiry day
  write(res, folder)  trades.csv, daily.csv, skipped.csv, summary.json; with the validation (SCRUM-221) also manifest.json (what ran) and
                      data_check.csv (signal coverage per day), and summary.json gains "random_baseline", "cost_sensitivity", "breakdown", "data_check"
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pandas as pd

from backtester.engine import Result

COLS = ["day", "symbol", "kind", "direction", "lots", "lot_size", "qty", "decided_at", "entry_at", "entry_price", "exit_at", "exit_price",
        "exit_reason", "gross", "costs", "net", "score", "size_scale", "planned_risk", "entry_type", "entry_half_spread", "exit_half_spread",
        "entry_spread", "exit_spread", "strike", "right", "expiry"]


def trades_frame(res: Result) -> pd.DataFrame:
    rows = [{**{k: getattr(t, k) for k in COLS if k not in ("qty", "gross", "net")}, "qty": t.qty, "gross": t.gross, "net": t.net} for t in res.trades]
    return pd.DataFrame(rows, columns=COLS)


def daily_frame(res: Result) -> pd.DataFrame:
    tr = trades_frame(res)
    days = pd.DataFrame({"day": sorted(set(res.days))})
    if len(tr):
        g = tr.groupby("day").agg(trades=("net", "size"), gross=("gross", "sum"), costs=("costs", "sum"), net=("net", "sum")).reset_index()
        days = days.merge(g, on="day", how="left")
    for c in ("trades", "gross", "costs", "net"):
        days[c] = days[c].fillna(0) if c in days.columns else 0.0
    days["cum_net"] = days["net"].cumsum()
    days["drawdown"] = days["cum_net"] - days["cum_net"].cummax().clip(lower=0)
    return days


def _stats(tr: pd.DataFrame) -> dict:
    if not len(tr):
        return {"trades": 0}
    wins, losses = tr[tr["net"] > 0]["net"], tr[tr["net"] <= 0]["net"]
    return {"trades": int(len(tr)), "net": round(float(tr["net"].sum()), 2), "gross": round(float(tr["gross"].sum()), 2),
            "costs": round(float(tr["costs"].sum()), 2), "win_rate": round(float(len(wins) / len(tr)), 4),
            "avg_win": round(float(wins.mean()), 2) if len(wins) else 0.0, "avg_loss": round(float(losses.mean()), 2) if len(losses) else 0.0,
            "profit_factor": round(float(wins.sum() / -losses.sum()), 3) if len(losses) and losses.sum() < 0 else None,
            "avg_net": round(float(tr["net"].mean()), 2)}


def summary(res: Result) -> dict:
    tr, dl = trades_frame(res), daily_frame(res)
    s = res.strategy
    out = {"strategy": s.name, "underlying": s.underlying, "broker": s.broker, "days": int(len(dl)),
           "first_day": str(dl["day"].min()) if len(dl) else None, "last_day": str(dl["day"].max()) if len(dl) else None, **_stats(tr)}
    if len(dl):
        sd = float(dl["net"].std(ddof=1)) if len(dl) > 1 else 0.0
        out["sharpe_daily_annualised"] = round(float(dl["net"].mean() / sd * math.sqrt(250)), 3) if sd > 0 else None
        out["max_drawdown"] = round(float(dl["drawdown"].min()), 2)
        out["worst_day"] = round(float(dl["net"].min()), 2)
        out["days_over_budget"] = int((dl["net"] < -s.risk.daily_loss_budget).sum())          # gaps through stops: the real loss passed the plan
        out["days_traded"] = int((dl["trades"] > 0).sum())
    if len(tr):
        out["exits"] = {k: int(v) for k, v in tr["exit_reason"].value_counts().items()}
        out["costs_share_of_gross"] = round(float(tr["costs"].sum() / abs(tr["gross"].sum())), 4) if tr["gross"].sum() else None
        out["by_tier"] = {f"{scale:g}": _stats(g) for scale, g in tr.groupby("size_scale")}
    if len(tr):
        spread_cost = float((tr["entry_price"] * tr["entry_half_spread"] / (1 + tr["direction"] * tr["entry_half_spread"]) * tr["qty"]).sum()
                            + (tr["exit_price"] * tr["exit_half_spread"] / (1 - tr["direction"] * tr["exit_half_spread"]) * tr["qty"]).sum())
        out["spread_paid"] = round(spread_cost, 2)                     # already inside gross (fill prices): shown so it can be compared with costs
        out["entry_types"] = {k: int(v) for k, v in tr["entry_type"].value_counts().items()}
        src = pd.concat([tr["entry_spread"], tr["exit_spread"]]).replace("", "unknown")
        out["spread_source"] = {k: int(v) for k, v in src.value_counts().items()}      # fills by where their half-spread came from (SCRUM-341)
        opt = tr[tr["kind"] == "option"]
        if len(opt):                                                   # a same-day expiry: gamma and the last-hour collapse; flagged, not hidden
            out["expiry_day_trades"] = int((pd.to_datetime(opt["expiry"]).dt.date == pd.to_datetime(opt["day"]).dt.date).sum())
    out["notes"] = list(getattr(res, "notes", []))
    out["skipped"] = len(res.skipped)
    if res.skipped:
        out["skipped_reasons"] = pd.Series([x["reason"].split(",")[0] for x in res.skipped]).value_counts().to_dict()
    why = explain_skips(res, len(tr))
    out["notes"] += why.pop("notes", [])
    out.update(why)
    return out


def _rs(x) -> str:
    return f"Rs {x:,.0f}"


def explain_skips(res: Result, trades: int) -> dict:
    """Why entries did not become trades (SCRUM-340).  skipped_by_reason: entries the rules wanted but could not size or fill, by reason code,
    plus entry signals the day's rules stopped (outside_window, max_trades_reached, daily_stop_reached: once per signal onset) and the
    decisions in the entry window where an entry condition had no value (no_signal).  skipped_detail: the rupees behind risk_above_limit and
    premium_above_limit.  When more than half the entry signals were skipped, a plain sentence on the main reason goes into notes."""
    s = res.strategy
    counts: dict = {}
    for x in res.skipped:
        c = x.get("code") or "other"
        counts[c] = counts.get(c, 0) + 1
    for c, n in (getattr(res, "blocked", None) or {}).items():
        counts[c] = counts.get(c, 0) + n
    no_signal = int(getattr(res, "no_signal", 0))
    if no_signal:
        counts["no_signal"] = no_signal
    out: dict = {"skipped_by_reason": dict(sorted(counts.items(), key=lambda kv: -kv[1]))}
    detail = {}
    for code in ("risk_above_limit", "premium_above_limit"):
        xs = [x for x in res.skipped if x.get("code") == code]
        if xs:
            lots = [x["one_lot_rs"] for x in xs if x.get("one_lot_rs") is not None]
            lims = [x["limit_rs"] for x in xs if x.get("limit_rs") is not None]
            detail[code] = {"count": len(xs), "one_lot_rs_median": round(float(np.median(lots)), 0) if lots else None,
                            "limit_rs": round(float(np.median(lims)), 0) if lims else None}
    if detail:
        out["skipped_detail"] = detail
    notes = []
    wanted = {c: n for c, n in counts.items() if c != "no_signal"}
    total_skipped = sum(wanted.values())
    signals = trades + total_skipped
    if signals and total_skipped > signals / 2:
        main, n = max(wanted.items(), key=lambda kv: kv[1])
        d = detail.get(main, {})
        w0, w1 = (t.strftime("%H:%M") for t in s.entry.window)
        why = {
            "risk_above_limit": (f"each planned to risk about {_rs(d.get('one_lot_rs_median') or 0)} a lot, above the "
                                 f"{_rs(d.get('limit_rs') or 0)} limit"),
            "premium_above_limit": (f"one lot's premium was about {_rs(d.get('one_lot_rs_median') or 0)}, above the "
                                    f"{_rs(d.get('limit_rs') or 0)} limit"),
            "outside_window": f"the entry signal came outside the entry window {w0}-{w1} IST",
            "max_trades_reached": f"the day's {s.entry.max_trades_per_day} trades were already used",
            "daily_stop_reached": f"the day's loss had reached the {_rs(s.risk.daily_loss_budget)} stop",
            "no_option_price": "there was no option price to fill at",
            "low_conviction": "the conviction was below the lowest tier",
            "limit_not_filled": "the limit order was not filled",
            "no_evidence": "the evidence table gave the entry signals no weight",
        }.get(main, main.replace("_", " "))
        notes.append(f"{total_skipped} of {signals} entry signals skipped; {n} because {why}.")
    if res.window_decisions and no_signal > res.window_decisions / 2:
        notes.append(f"the entry signals had no value at {no_signal} of {res.window_decisions} decisions in the entry window: check their "
                     "coverage (python -m research signals --brief).")
    out["notes"] = notes
    return out


def write(res: Result, folder, extra: dict | None = None, manifest: dict | None = None, data_check: pd.DataFrame | None = None) -> Path:
    """`extra`: sections added to summary.json (the validation: random_baseline, cost_sensitivity, breakdown, data_check)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    trades_frame(res).to_csv(folder / "trades.csv", index=False)
    daily_frame(res).to_csv(folder / "daily.csv", index=False)
    pd.DataFrame(res.skipped).to_csv(folder / "skipped.csv", index=False)
    (folder / "summary.json").write_text(json.dumps({**summary(res), **(extra or {})}, indent=1, default=str))
    if manifest is not None:
        (folder / "manifest.json").write_text(json.dumps(manifest, indent=1, default=str))
    if data_check is not None:
        data_check.to_csv(folder / "data_check.csv", index=False)
    return folder
