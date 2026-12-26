"""
Only the strikes that could have been known at the time (SCRUM-400).

The expired-options backfill (data_layer/upstox/backfill.py) runs after a contract has expired and stores the strikes around the index's
low and high over the contract's whole window.  So on an early day the stored strikes already lean towards where the index went later, and a
signal that reads strikes away from the money sees some of the future.  Measured on 26 Dec 2026, NIFTY, Sep 2024 to May 2026: pcr_near.pcr_vol
against the next 5 minutes scored t -3.75 on every stored strike and -0.85 on the knowable ones; amihud.k 4.83 and 0.74.

The lake keeps everything.  The reader (signals.lakeio.load_raw) passes the option minutes through knowable_strikes, which applies the
backfill's own rule with the index's range UP TO THAT MINUTE: a strike enters when the index has come within STEPS strikes of it, and stays.
A row at minute t therefore depends on index prices up to t only.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

import numpy as np
import pandas as pd

from data_layer.upstox.backfill import option_window_days
from signals.options.core import parse_option

# Strikes each side of the index's range that the stored history holds for every expiry, measured on 26 Dec 2026 (NIFTY: 5 to Oct 2026,
# 10 from Nov 2026; BANKNIFTY: 10).  It must never exceed what the backfill fetched: a strike further out is stored only when the index later
# moved towards it, which is the look-ahead itself.  The same width for all dates keeps old and new days comparable.
STEPS = {"NIFTY": 5, "BANKNIFTY": 10}
DEFAULT_STEPS = 5
LISTED_STEP = {"NIFTY": 50.0, "BANKNIFTY": 100.0}      # the gap between listed strikes, for an expiry with too few strikes to show it

log = logging.getLogger(__name__)


def range_from(underlying: str, option_from: date) -> date:
    """The first index day needed to place the strikes of any option minute from `option_from` on."""
    return option_from - timedelta(days=option_window_days(underlying, None))


def _step(strikes: np.ndarray, underlying: str) -> float:
    """The usual gap between the strikes of one expiry (as backfill.strike_band), the smaller one on a tie."""
    gaps, n = np.unique(np.diff(np.unique(strikes)), return_counts=True)
    return float(gaps[np.argmax(n)]) if n.sum() >= 2 else LISTED_STEP.get(underlying, 50.0)


def knowable_strikes(opt: pd.DataFrame, index_1m: pd.DataFrame, underlying: str) -> pd.DataFrame:
    """The rows of `opt` (ts, symbol, ...) whose strike lies within STEPS strikes of the range the index had covered by that minute, counted
    from the first day of the contract's window.  `index_1m` must start at range_from(underlying, first option day); an option minute with no
    index price before it in the window is dropped, as the backfill skips a contract whose strikes it cannot place."""
    if opt is None or not len(opt):
        return opt
    n = STEPS.get(underlying, DEFAULT_STEPS)
    code, symbols = pd.factorize(opt["symbol"])
    parsed = [parse_option(s) for s in symbols]
    strike = np.array([p[1] if p else np.nan for p in parsed], dtype=float)
    expiry = np.array([p[3].toordinal() if p else 0 for p in parsed])
    ix = index_1m.assign(ts=pd.to_datetime(index_1m["ts"])).dropna(subset=["low", "high"]).sort_values("ts")
    its = ix["ts"].to_numpy().astype("datetime64[us]")
    low, high = ix["low"].to_numpy(dtype=float), ix["high"].to_numpy(dtype=float)
    ts = pd.to_datetime(opt["ts"]).to_numpy().astype("datetime64[us]")
    row_expiry, row_strike = expiry[code], strike[code]
    keep, blind = np.zeros(len(opt), dtype=bool), 0
    for e in np.unique(expiry[expiry > 0]):
        rows = np.flatnonzero(row_expiry == e)
        start = np.datetime64(date.fromordinal(int(e)) - timedelta(days=option_window_days(underlying, None)), "us")
        i0 = int(np.searchsorted(its, start))
        pos = np.searchsorted(its, ts[rows], side="right") - 1 - i0     # the index minute of the option's own bar, or the last one before
        seen = pos >= 0
        blind += int((~seen).sum())
        if not seen.any():
            continue
        lo, hi = np.minimum.accumulate(low[i0:])[pos[seen]], np.maximum.accumulate(high[i0:])[pos[seen]]
        step, k = _step(strike[expiry == e], underlying), row_strike[rows[seen]]
        keep[rows[seen]] = (k >= (np.floor(lo / step) - n) * step) & (k <= (np.ceil(hi / step) + n) * step)
    if blind:
        log.warning("%s: %d option minutes dropped, no index price before them in the contract's window", underlying, blind)
    return opt[keep].reset_index(drop=True)
