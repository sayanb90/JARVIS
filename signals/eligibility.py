"""
The days each signal can have (SCRUM-296): one definition for the coverage report (signals/history_coverage.py, the health check, the
Data tab) and the research agent's data check (research.agent.data_check).

Track 1 counted every signal against every open day from 2022-11-01.  Most signals cannot have most of those days, for reasons no job
can fix, so the health check failed and the agent refused for good.  The owner's decisions of 11 Dec 2026:
  D1  a signal's history starts when its inputs exist: expired index options from Sep 2024 (Upstox lists nothing older), index futures
      from Aug 2024.  Index and stock signals keep 2022-11.
  D2  no look-ahead: the index weights exist from 2026-11-16 only, so basket_fair_value, constituent_flow and implied_corr_proxy have no
      Track 1 day; they are "inputs not available", not failures.
Sparse by design: pin is computed on expiry days, fair_straddle on the last session before expiry and expiry day, volume_burst on the
minutes with a burst.  They are measured by month: each month their inputs exist must have at least one day.  NO_SOURCE lists the months the
vendor has no usable contracts for (checked on the VPS, 22 Dec 2026, SCRUM-334): they are not expected.

A signal's start is the latest start of the inputs it needs, following inputs that are other signals.  OPTIONAL_INPUTS lists the inputs a
signal uses when present but does without (measured on the store, 11 Dec 2026: vol_of_vol has every day from 2022 through VIX alone).
Only names are used: no file is read here.
"""

from __future__ import annotations

from datetime import date
from typing import Iterable, Optional

TRACK1_FROM = date(2022, 11, 1)              # signals.backfill_job.START_DEFAULT (not imported: that module imports pandas)

INPUT_FROM = {"options": date(2024, 9, 1), "futures": date(2024, 8, 1), "weights": date(2026, 11, 16)}
INPUT_WHY = {"options": "expired index options exist from Sep 2024 only (Upstox)",
             "futures": "expired index futures exist from Aug 2024 only (Upstox)",
             "weights": "index weights exist from 2026-11-16 only (no look-ahead, decision D2)"}
BASE_INPUTS = {"chain": "options", "atm": "options", "atm_snaps": "options", "volume_slot_daily": "options",
               "fut_front": "futures", "weights": "weights"}
OPTIONAL_INPUTS = {"vol_of_vol": {"atm_snaps"},                                   # VIX alone covers every day
                   "manipulation_flag": {"constituent_flow", "option_positioning_hourly", "expiry_inverted_v"},
                   "last30_momentum": {"fut_front"}, "last30_outcome": {"fut_front"}, "noise_band": {"fut_front"},
                   "expiry_inverted_v": {"stocks_1m"}}
SPARSE = {"pin": "computed on expiry days only", "fair_straddle": "computed on the last session before expiry and on expiry day",
          "volume_burst": "only minutes with a volume burst"}

NO_SOURCE = {("fair_straddle", "BANKNIFTY"): {
    (2024, 9): "Upstox lists no BANKNIFTY expiry in Sep 2024 (the first is 1 Oct 2024)",
    (2024, 12): "only 13 contracts of the 24 Dec 2024 expiry have candles, with no call and put at the money"}}


def _registry() -> dict:
    import signals.catalogue  # noqa: F401 -- registers every signal
    from signals.framework import REGISTRY
    return REGISTRY


def needs(sid: str, _seen: tuple = ()) -> set:
    """The input families ("options", "futures", "weights") a signal cannot do without, through the signals it reads."""
    reg = _registry()
    if sid not in reg:
        return set()
    out: set = set()
    for name in reg[sid][0].inputs:
        if name in OPTIONAL_INPUTS.get(sid, ()):
            continue
        if name in BASE_INPUTS:
            out.add(BASE_INPUTS[name])
        elif name in reg and name not in _seen:
            out |= needs(name, _seen + (sid,))
    return out


def eligible_from(sid: str, start: date = TRACK1_FROM) -> date:
    """The first day a signal can have: the latest start of the inputs it needs, never before `start`."""
    return max([start] + [INPUT_FROM[k] for k in needs(sid)])


def why(sid: str) -> Optional[str]:
    """Why a signal starts after Track 1 does (None when it does not)."""
    late = sorted(needs(sid), key=lambda k: INPUT_FROM[k], reverse=True)
    return INPUT_WHY[late[0]] if late else None


def measure(sid: str, days: set, open_days: Iterable[date], start: date = TRACK1_FROM,
            underlying: Optional[str] = None) -> dict:
    """A signal's days against the open days it can have: {"eligible_from", "eligible", "covered", "coverage", "unit" (days or months),
    "availability" ("ok" or "inputs not available"), "why"}.  coverage is None when it can have none of `open_days`."""
    first = eligible_from(sid, start)
    elig = [d for d in open_days if d >= first]
    out = {"eligible_from": str(first), "unit": "months" if sid in SPARSE else "days", "why": why(sid)}
    if sid in SPARSE:
        out["why"] = SPARSE[sid] + (f"; {out['why']}" if out["why"] else "")
    if not elig:
        return {**out, "eligible": 0, "covered": 0, "coverage": None, "availability": "inputs not available"}
    if sid in SPARSE:
        gone = NO_SOURCE.get((sid, underlying), {})
        months = {(d.year, d.month) for d in elig} - set(gone)
        if gone:
            out["why"] += "; not expected: " + "; ".join(f"{y}-{m:02d} ({w})" for (y, m), w in sorted(gone.items()))
        if not months:
            return {**out, "eligible": 0, "covered": 0, "coverage": None, "availability": "inputs not available"}
        have = {(d.year, d.month) for d in days if d >= first} & months
        n, k = len(months), len(have)
    else:
        e = set(elig)
        n, k = len(e), len(e & set(days))
    return {**out, "eligible": n, "covered": k, "coverage": round(k / n, 4), "availability": "ok"}
