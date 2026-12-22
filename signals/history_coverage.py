"""
How much signal history the store holds (SCRUM-251, SCRUM-252): per registered signal and underlying, its days in Track 1 (the minute-candle
history the backfill builds, 2022-11-01 to the day before the tick era) and in Track 2 (the tick era, to yesterday), its first and last day,
the days missing inside its own range, and whether the history can be built from candles at all (signals.backfill_job.plan).

On 6 Dec 2026 the store held no Track 1 day for any signal (the backfill job had never run) and nothing said so: the Data tab covered only the
raw lake, and no health check looked at the signal history.  This module is the one place that counts it, for the health check
(`check()`, in `python -m signals health` and the daily health report) and the viewer's Data tab.

Coverage counts the days each signal can have (SCRUM-296, signals/eligibility.py, shared with the research agent's data check): option
signals from Sep 2024, futures signals from Aug 2024, basket signals "inputs not available" (no index weights before 2026-11-16), and the
sparse signals (pin, fair_straddle, volume_burst) by month.  coverage_track1_all_days keeps the old count against every Track 1 day.

Only folder listings are read (<store>/signals/<id>/v<N>/[layer/]underlying=U/date=D/part.parquet); no data file is opened.

Open days are weekdays minus the NSE holidays the market calendar knows (lake/reference; it may hold only recent years).  A holiday it does
not know counts as an open day, so full coverage of older years reads about 94 %: the threshold (JARVIS_TRACK1_MIN_COVERAGE, default 0.9)
leaves room for that.  Gap days are open days inside a signal's own range where it has no row but some other signal of the store has one, so
an unknown holiday (no signal has it) is not reported as a gap.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from signals import eligibility
from signals.backfill_job import START_DEFAULT, TICK_ERA, UNDERLYINGS, plan, progress

MIN_COVERAGE = 0.9                    # Track 1 share of open days a backfillable signal needs (JARVIS_TRACK1_MIN_COVERAGE)
FAIL_SHARE = 0.5                      # below this share of backfillable signals at MIN_COVERAGE, the check FAILs
LAYERS = ("intraday/bucket=1m", "intraday/bucket=10s", "intraday/bucket=1s", "intraday/source=candles/bucket=1m", "")   # backtester.data.LAYERS


def min_coverage() -> float:
    try:
        return float(os.getenv("JARVIS_TRACK1_MIN_COVERAGE") or MIN_COVERAGE)
    except ValueError:
        return MIN_COVERAGE


def _holidays(lake: Optional[Path]) -> set:
    try:
        from data_layer import market_calendar
        cal = market_calendar.load(lake) or {}
        return {date.fromisoformat(h["date"][:10]) for h in cal.get("holidays", [])
                if h.get("holiday_type") == "TRADING_HOLIDAY" and "NSE" in h.get("closed_exchanges", [])}
    except Exception:                                                      # noqa: BLE001 -- no calendar: weekdays only
        return set()


def open_days(d0: date, d1: date, holidays: set) -> list:
    out, d = [], d0
    while d <= d1:
        if d.weekday() < 5 and d not in holidays:
            out.append(d)
        d += timedelta(days=1)
    return out


def _version_dir(store: Path, sid: str) -> Optional[Path]:
    base = store / "signals" / sid
    vs = sorted((p for p in base.glob("v*") if p.is_dir() and p.name[1:].isdigit()), key=lambda p: int(p.name[1:])) if base.is_dir() else []
    return vs[-1] if vs else None


def signal_days(vdir: Optional[Path], underlying: str) -> set:
    """Days of one signal version for one underlying, over every layer (folder listings only)."""
    out: set = set()
    if vdir is None:
        return out
    for layer in LAYERS:
        base = (vdir / layer if layer else vdir) / f"underlying={underlying}"
        if not base.is_dir():
            continue
        with os.scandir(base) as it:
            for e in it:
                if e.name.startswith("date="):
                    try:
                        d = date.fromisoformat(e.name[5:])
                    except ValueError:
                        continue
                    if os.path.exists(os.path.join(e.path, "part.parquet")):
                        out.add(d)
    return out


def summary(store: Path, lake: Optional[Path] = None, today: Optional[date] = None, underlyings=UNDERLYINGS) -> dict:
    """{"store", "tracks": {"1": {"from", "to", "open_days"}, "2": {...}}, "min_coverage", "signals": [per signal and underlying], "backfill":
    signals.backfill_job.progress rows}.  Every registered signal is listed, with zero days when the store has none."""
    store = Path(store)
    today = today or date.today()
    hol = _holidays(lake)
    t1 = open_days(START_DEFAULT, TICK_ERA - timedelta(days=1), hol)
    t2 = open_days(TICK_ERA, today - timedelta(days=1), hol)
    t1s, t2s = set(t1), set(t2)
    pl = plan()
    rows, any_day = [], set()
    for rec in pl.to_dict("records"):
        vdir = _version_dir(store, rec["signal"])
        for u in underlyings:
            days = signal_days(vdir, u)
            any_day |= days
            rows.append((rec, vdir, u, days))
    out = []
    for rec, vdir, u, days in rows:
        d1, d2 = days & t1s, days & t2s
        first, last = (min(days), max(days)) if days else (None, None)
        gaps = sum(1 for d in (t1 + t2) if first and first <= d <= last and d not in days and d in any_day)
        m = eligibility.measure(rec["signal"], d1, t1, START_DEFAULT, underlying=u)
        out.append({"signal": rec["signal"], "family": rec["family"], "grid": rec["grid"], "backfill": rec["backfill"], "how": rec["how"],
                    "underlying": u, "version": vdir.name if vdir else None, "days_track1": len(d1), "days_track2": len(d2),
                    "first_day": str(first) if first else None, "last_day": str(last) if last else None, "gap_days": gaps,
                    "coverage_track1": m["coverage"], "coverage_track1_all_days": round(len(d1) / len(t1), 4) if t1 else None,
                    "eligible_from": m["eligible_from"], "eligible_track1": m["eligible"], "unit": m["unit"],
                    "availability": m["availability"], "why": m["why"],
                    "coverage_track2": round(len(d2) / len(t2), 4) if t2 else None})
    return {"store": str(store), "today": str(today), "min_coverage": min_coverage(),
            "tracks": {"1": {"from": str(t1[0]) if t1 else None, "to": str(t1[-1]) if t1 else None, "open_days": len(t1)},
                       "2": {"from": str(t2[0]) if t2 else None, "to": str(t2[-1]) if t2 else None, "open_days": len(t2)}},
            "signals": out, "backfill": progress(store, today=today)}


def check(store: Path, lake: Optional[Path] = None, today: Optional[date] = None) -> tuple:
    """(status OK/WARN/FAIL, detail): the health line for `python -m signals health` and the daily health report."""
    return verdict(summary(store, lake, today))


def verdict(s: dict) -> tuple:
    """(status, detail) for the health check, from a summary(): FAIL when fewer than half of the backfillable signals (per underlying) reach
    the threshold in Track 1, WARN when any is below it, OK otherwise.  An empty store FAILs: zero coverage is not a pass."""
    m = s["min_coverage"]
    bf_rows = [r for r in s["signals"] if r["backfill"] != "no"]
    rows = [r for r in bf_rows if r.get("availability", "ok") == "ok"]               # inputs not available: not counted (SCRUM-296, D2)
    na = len(bf_rows) - len(rows)
    if not rows:
        return "WARN", "no backfillable signal is registered"
    good = [r for r in rows if (r["coverage_track1"] or 0) >= m]
    low = sorted((r for r in rows if (r["coverage_track1"] or 0) < m), key=lambda r: (r["coverage_track1"] or 0, r["signal"]))
    t1 = s["tracks"]["1"]
    head = (f"Track 1 ({t1['from']} to {t1['to']}): {len(good)} of {len(rows)} backfillable signals (per underlying) have at least "
            f"{m:.0%} of the days they can have" + (f" ({na} with inputs not available)" if na else ""))
    worst = ", ".join(f"{r['signal']} {r['underlying']} {(r['coverage_track1'] or 0):.0%}" for r in low[:4])
    bf = s.get("backfill") or []
    prog = "; ".join(f"{r['underlying']} {r['layer']} {r['done']}/{r['total']} months" + (f" ({len(r['failed'])} failed)" if r["failed"] else "")
                     for r in bf)
    detail = head + (f"; lowest: {worst}" if worst else "") + (f"; backfill: {prog}" if bf else "")
    if not low:
        return "OK", detail
    status = "FAIL" if len(good) < FAIL_SHARE * len(rows) else "WARN"
    return status, detail + ("; build it: python -m signals backfill status (job signal-backfill, 14:00 UTC)" if status == "FAIL" else "")


def newest_report(store: Path, max_rows: int = 400) -> Optional[dict]:
    """The newest weekly coverage report (`python -m signals coverage` writes <store>/reports/coverage_<day>.csv): its day, name and rows.
    A small CSV, read as text; None when there is none."""
    import csv
    rep = Path(store) / "reports"
    files = sorted(rep.glob("coverage_*.csv")) if rep.is_dir() else []
    if not files:
        return None
    f = files[-1]
    with f.open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    return {"name": f.name, "day": f.stem.removeprefix("coverage_"), "rows": rows[:max_rows], "total_rows": len(rows),
            "columns": list(rows[0].keys()) if rows else []}


def viewer(store: Path, lake: Optional[Path] = None, today: Optional[date] = None) -> dict:
    """The Data tab's Signal history (SCRUM-251): summary() plus `backfillable` per row, the health verdict, the newest weekly report, and
    `no_track1` (no backfillable signal has a single Track 1 day: the banner)."""
    s = summary(store, lake, today)
    for r in s["signals"]:
        r["backfillable"] = r["backfill"] != "no"
    status, detail = verdict(s)
    bf = [r for r in s["signals"] if r["backfillable"]]
    s.update(exists=Path(store).is_dir(), verdict={"status": status, "detail": detail},
             no_track1=not any(r["days_track1"] for r in bf),
             counts={"signals": len({r["signal"] for r in s["signals"]}), "backfillable": len({r["signal"] for r in bf}),
                     "at_threshold": sum((r["coverage_track1"] or 0) >= s["min_coverage"] for r in bf), "rows_backfillable": len(bf)},
             report=newest_report(store))
    return s
