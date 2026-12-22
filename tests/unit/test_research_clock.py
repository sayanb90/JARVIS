"""The score of a signal (SCRUM-354): random prices predict nothing, so everything made from them must score zero.  The score used until 22 Dec 2026
ranked values within a session and gave a plain price level -0.5 at 60 minutes on random prices, as on the real NIFTY."""

import numpy as np
import pandas as pd
import pytest

from research.clock import CLIP, MIN_HISTORY, Clock

D, N = 300, 125                                            # sessions, 3-minute bars


def t_stat(s):
    return s.mean() / (s.std() / np.sqrt(len(s)))


def make(seed):
    """A random walk (nothing predicts anything), and columns that follow its price or the clock."""
    rng = np.random.default_rng(seed)
    lp = np.cumsum(rng.normal(0, 6e-4, D * N)).reshape(D, N)
    past = np.full((D, N), np.nan)
    past[:, 20:] = lp[:, 20:] - lp[:, :-20]
    cols = {"price": np.exp(lp), "running average": np.cumsum(np.exp(lp), axis=1) / np.arange(1, N + 1), "past hour's return": past,
            "return since the open": lp - lp[:, :1], "cumulative volume": np.cumsum(rng.exponential(size=(D, N)), axis=1)}
    clock = Clock(np.repeat(np.arange(D), N), np.tile(np.arange(N), D))
    return clock, lp, {k: v.ravel() for k, v in cols.items()}, rng


@pytest.fixture(scope="module")
def market():
    return make(12)


def ahead(lp, h):
    f = np.full(lp.shape, np.nan)
    if h == "close":
        f[:, :-1] = lp[:, -1:] - lp[:, :-1]
    else:
        f[:, :-h] = lp[:, h:] - lp[:, :-h]
    return f.ravel()


def within_session(lp, v, f):
    """The old score: rank correlation inside each session."""
    x = pd.DataFrame({"d": np.repeat(np.arange(D), N), "v": v, "f": f}).dropna()
    return x.groupby("d").apply(lambda g: g["v"].rank().corr(g["f"].rank()), include_groups=False)


@pytest.mark.parametrize("h", [10, 20, 40, 60, "close"])          # 30, 60, 120, 180 minutes and the close
def test_random_prices_score_zero(h):
    """Over several random markets, so that one lucky market neither hides a bias nor invents one."""
    got: dict = {}
    for seed in range(8):
        clock, lp, cols, _ = make(seed)
        f = ahead(lp, h)
        up, size = clock.outcome(f), clock.outcome(np.abs(f), centre=True)
        for name, v in cols.items():
            z = clock.rank(v)
            for kind, y in (("direction", up), ("size of the move", size)):
                s = clock.scores(z, y)
                assert len(s) == D - MIN_HISTORY
                got.setdefault((name, kind), []).append((s.mean(), t_stat(s)))
    for k, v in got.items():
        mean, t = np.mean(v, axis=0)
        assert abs(mean) < 0.05 and abs(t) * np.sqrt(len(v)) < 4, (k, h, mean, t)


def test_the_old_score_did_not():
    """Why it was replaced: the same random prices, ranked within the session."""
    lp = np.cumsum(np.random.default_rng(12).normal(0, 6e-4, D * N)).reshape(D, N)
    s = within_session(lp, np.exp(lp).ravel(), ahead(lp, 20))
    assert s.mean() < -0.4 and t_stat(s) < -20


def test_a_real_edge_is_found_and_a_value_of_the_clock_alone_is_not_scored(market):
    clock, lp, _, rng = market
    f = ahead(lp, 20)
    v = np.nan_to_num(f) / np.nanstd(f) * 0.3 + rng.normal(size=D * N)     # knows a little of the next hour
    s = clock.score(v, f)
    assert s.mean() > 0.15 and t_stat(s) > 10
    assert len(clock.score(np.tile(np.arange(N, dtype=float), D), f)) == 0


def test_a_daily_value_is_scored_and_only_earlier_sessions_are_used(market):
    clock, lp, _, rng = market
    f = ahead(lp, 20)
    drift = np.nanmean(f.reshape(D, N), axis=1)
    daily = np.repeat(drift / drift.std() + 0.5 * rng.normal(size=D), N)   # one value a day: a within-session rank could not score it at all
    s = clock.score(daily, f)
    assert len(s) == D - MIN_HISTORY and t_stat(s) > 5
    v2, f2 = daily.copy(), f.copy()
    v2[200 * N:], f2[200 * N:] = 99.0, 1.0                                  # everything from session 200 on changes
    s2 = clock.score(v2, f2)
    pd.testing.assert_series_equal(s[s.index < 200], s2[s2.index < 200])


def test_missing_and_infinite_values_are_left_out():
    clock = Clock(np.repeat(np.arange(20), 30), np.tile(np.arange(30), 20))
    rng = np.random.default_rng(0)
    v, f = rng.normal(size=600), rng.normal(size=600)
    v[15 * 30:16 * 30] = np.inf
    v[16 * 30:16 * 30 + 15] = np.nan                                        # 15 of 30 minutes left: fewer than a session needs
    s = clock.score(v, f)
    assert list(s.index) == [10, 11, 12, 13, 14, 17, 18, 19] and np.isfinite(s).all()
    f[18 * 30] = 1e9
    assert np.nanmax(np.abs(clock.outcome(f))) == CLIP                      # one wild minute cannot carry a session
