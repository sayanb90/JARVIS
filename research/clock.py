"""
How a signal is scored (SCRUM-354): against the same clock time on earlier sessions, one score per session.

Until 22 Dec 2026 a session's score was the rank correlation, within that session, between a value and the return that followed.  That rewards
anything that moves with the price: after the highest price of a session the later return is lower by construction, whatever the market does.  On
simulated random prices a plain price level scored -0.51 at 60 minutes and -1.00 to the close; on the real NIFTY it scored -0.54 and -0.97, at the
top of the screen.

The score now, for session d and clock minute m:
  z(d, m)  where the value stands among the values of the same minute m on the LOOKBACK sessions before d: its percentile, mapped to mean 0 and
           variance 1 over a uniform percentile (-1.73 ... +1.73)
  y(d, m)  the forward return over its own typical size at minute m on those earlier sessions (capped at +-CLIP); a target that is a size, not a
           direction (|move|, move against implied), is centred on its earlier mean at that minute first
  score(d) the mean over the session's minutes of z(d, m) * y(d, m)

Its mean over sessions is close to a rank correlation taken across days.  Why random prices score zero: z and the scale of y are fixed before the
return starts, and the next return of a random price has mean zero given everything before it, so every term has mean zero.  The return is therefore
NOT centred on its past mean: that mean moves with the price level and would bring a small bias back.  Comparing a minute only with the same minute
of other days also removes the clock itself: a value that just grows through the session (cumulative volume, minutes to the close) earns nothing for
it.  Nothing after d is read, so a session's score never changes later.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

LOOKBACK = 60                  # earlier sessions a minute is compared with
MIN_HISTORY = 10               # fewer earlier values at that minute: no score
MIN_SAMPLES = 20               # scored minutes a session needs
CLIP = 4.0


class Clock:
    """Sessions x clock minutes for one set of index minutes: `day` and `minute` (of the day) per row."""

    def __init__(self, day, minute, lookback: int = LOOKBACK, min_history: int = MIN_HISTORY, min_samples: int = MIN_SAMPLES):
        self.di, days = pd.factorize(np.asarray(day), sort=True)
        self.mi, minutes = pd.factorize(np.asarray(minute), sort=True)
        self.days, self.shape = list(days), (len(days), len(minutes))
        self.minutes = np.asarray(minutes)
        self.lookback, self.min_history, self.min_samples = lookback, min_history, min_samples

    def grid(self, v) -> np.ndarray:
        out = np.full(self.shape, np.nan)
        out[self.di, self.mi] = np.asarray(v, dtype=float)
        out[~np.isfinite(out)] = np.nan
        return out

    def rank(self, v) -> np.ndarray:
        """z: each value's standing among the same minute's values of the earlier sessions; none where every one of those is the same value
        (a constant column, or one that only tells the time, says nothing about this session)."""
        g = self.grid(v)
        z = np.full(self.shape, np.nan)
        for d in range(self.min_history, self.shape[0]):
            if not np.isfinite(g[d]).any():
                continue
            past = g[max(0, d - self.lookback):d]
            n = np.isfinite(past).sum(axis=0)
            with np.errstate(invalid="ignore", divide="ignore"):
                same = (past == g[d]).sum(axis=0)
                pct = ((past < g[d]).sum(axis=0) + 0.5 * same) / n
            z[d] = np.where((n >= self.min_history) & (same < n) & np.isfinite(g[d]), (2 * pct - 1) * np.sqrt(3.0), np.nan)
        return z

    def outcome(self, y, centre: bool = False) -> np.ndarray:
        """y: the forward outcome over its typical size on the earlier sessions; `centre` for a target that is a size, not a direction."""
        g = self.grid(y)
        out = np.full(self.shape, np.nan)
        for d in range(self.min_history, self.shape[0]):
            past = g[max(0, d - self.lookback):d]
            ok = np.isfinite(past)
            n = ok.sum(axis=0)
            p = np.where(ok, past, 0.0)
            with np.errstate(invalid="ignore", divide="ignore"):
                mean = p.sum(axis=0) / n if centre else np.zeros(self.shape[1])
                size = np.sqrt((np.where(ok, past - mean, 0.0) ** 2).sum(axis=0) / n)
                r = (g[d] - mean) / size
            out[d] = np.where((n >= self.min_history) & (size > 0), np.clip(r, -CLIP, CLIP), np.nan)
        return out

    def scores(self, z: np.ndarray, y: np.ndarray, minutes=None) -> pd.Series:
        """One score per session (index: the day); `minutes`: a mask over self.minutes."""
        x = z * y
        if minutes is not None:
            x = x[:, minutes]
        ok = np.isfinite(x)
        n = ok.sum(axis=1)
        keep = n >= self.min_samples
        with np.errstate(invalid="ignore", divide="ignore"):
            m = np.where(ok, x, 0.0).sum(axis=1) / n
        return pd.Series(m[keep], index=[d for d, k in zip(self.days, keep) if k], dtype=float)

    def score(self, v, y, centre: bool = False) -> pd.Series:
        return self.scores(self.rank(v), self.outcome(y, centre))
