"""Engine v2 (SCRUM-201): the per-tick chain state reproduces the batch chain on every bucket, the numpy smile and ATM reproduce the
pandas ones, and replaying a day through the operator engine gives the pandas runner's rows for every live signal."""

import numpy as np
import pandas as pd
import pytest

from signals.engine import surface
from signals.engine.core import OperatorEngine, replay as engine_replay
from signals.engine.state import Session, td_ns
from signals.framework import Context
from signals.live_runner import LiveRunner, live_signal_ids, replay as runner_replay
from signals.synthetic import make_raw
from tests.unit.test_live_runner import split_day, trim

TICK = ("ltp", "vol_today", "oi", "bid", "ask", "bid_qty", "ask_qty", "iv", "delta", "gamma")


@pytest.fixture(scope="module")
def day():
    return split_day(make_raw())


def _cut(ticks, d, minutes):
    t = ticks.copy()
    t["fts"] = pd.to_datetime(t["fts"])
    return t[t["fts"] < d + pd.Timedelta(hours=3, minutes=45 + minutes)].sort_values("fts", kind="stable")


def same_frames(a: pd.DataFrame, b: pd.DataFrame, keys, rtol=1e-9) -> list:
    """Columns that differ between two frames (rows matched on `keys`); NaN equals NaN."""
    a = a.sort_values(keys, kind="stable").reset_index(drop=True)
    b = b.sort_values(keys, kind="stable").reset_index(drop=True)
    assert len(a) == len(b), (len(a), len(b))
    assert set(a.columns) == set(b.columns), set(a.columns) ^ set(b.columns)
    bad = []
    for c in a.columns:
        x, y = a[c], b[c]
        if pd.api.types.is_numeric_dtype(x) and pd.api.types.is_numeric_dtype(y):
            ok = np.isclose(x.astype(float), y.astype(float), rtol=rtol, atol=1e-12) | (x.isna() & y.isna())
        else:
            ok = (x.astype(str) == y.astype(str)) | (x.isna() & y.isna())
        if not ok.all():
            bad.append(c)
    return bad


def session_chains(hist, t, bucket):
    """Feed ticks into a Session in event-time order, closing each bucket before a later tick; the chains of every bucket."""
    s = Session("NIFTY", hist["contracts"], t["fts"].min().normalize(), cadences=(bucket,), rates=hist.get("rates"))
    td = td_ns(bucket)
    tsn = t["fts"].to_numpy(dtype="datetime64[ns]").astype(np.int64)
    out = {"bar": [], "live": [], "smile": []}
    cur = None

    def close(upto):
        nonlocal cur
        while cur + td <= upto:
            bk = s.close(bucket, cur)
            for k in ("bar", "live"):
                ch = bk.chain(k)
                if len(ch):
                    out[k].append(ch.frame(s.options))
                    if k == "bar":
                        rows = surface.smile_rows(s.options, ch)
                        out["smile"].append((ch.frame(s.options), surface.frames(rows, surface.atm_row(rows))))
            cur += td

    for i, row in enumerate(t.itertuples(index=False)):
        x = int(tsn[i])
        cur = x - x % td if cur is None else cur
        close(x)
        s.apply(row.symbol, x, **{c: getattr(row, c) for c in TICK})
    close(cur + td)
    return out


@pytest.mark.parametrize("bucket,minutes", [("1min", 40), ("10s", 12), ("1s", 3)])
def test_chain_state_equals_the_batch_chain(day, bucket, minutes):
    hist, ticks, d = day
    t = _cut(ticks, d, minutes)
    r = LiveRunner("NIFTY", trim(hist), bucket=bucket, ids=["pcr_near", "pcr_full"])
    for _, g in t.groupby(t["fts"].dt.floor("5min")):
        r.ingest(g)
        r.cycle()
    r.watermark = r.watermark.floor(bucket) + pd.Timedelta(bucket)
    r.cycle()
    got = session_chains(hist, t, bucket)
    for kind, ref in (("bar", r.chain), ("live", r.chain_live)):
        g = pd.concat(got[kind], ignore_index=True)
        assert len(g) > 100
        assert list(g.columns) == list(ref.columns)
        assert same_frames(ref, g, ["ts", "expiry", "strike", "cp"], rtol=1e-12) == [], kind


def test_numpy_smile_and_atm_equal_pandas(day):
    hist, ticks, d = day
    got = session_chains(hist, _cut(ticks, d, 30), "1min")
    assert len(got["smile"]) > 20
    for fr, (sm, at) in got["smile"]:
        c = Context("NIFTY", {}, cache={"chain": fr})
        assert same_frames(c.get("smile")[list(sm.columns)], sm, ["ts", "expiry"], rtol=1e-12) == []
        assert same_frames(c.get("atm")[list(at.columns)], at, ["ts"], rtol=1e-12) == []


def _compare(ref, got, ids):
    bad = {}
    for sid in ids:
        a = ref[ref["signal"] == sid].dropna(axis=1, how="all")
        b = got[got["signal"] == sid].dropna(axis=1, how="all")
        if sid == "opening_flow":                      # its class columns appear when a class occurs; absent means 0
            a, b = a.fillna(0), b.fillna(0)
            cols = sorted(set(a.columns) | set(b.columns))
            a, b = a.reindex(columns=cols, fill_value=0), b.reindex(columns=cols, fill_value=0)
        if len(a) != len(b):
            bad[sid] = ("rows", len(a), len(b))
            continue
        if not len(a):
            continue
        keys = [k for k in ("ts", "known_at", "expiry", "symbol", "strike", "cp", "snap", "date") if k in a.columns]
        diff = same_frames(a, b, keys)
        if diff:
            bad[sid] = diff
    return bad


@pytest.fixture(scope="module")
def replayed_1min(day):
    hist, ticks, d = day
    t = _cut(ticks, d, 35)
    vsd = Context("NIFTY", hist).get("volume_slot_daily")
    ids = live_signal_ids()
    ref = runner_replay("NIFTY", trim(hist), t, bucket="1min", step="5min", ids=ids, volume_slot_daily=vsd)
    got = engine_replay("NIFTY", trim(hist), t, {s: "1min" for s in ids}, step="5min", volume_slot_daily=vsd)
    return ref, got, ids


def test_engine_v2_equals_the_runner_for_every_live_signal(replayed_1min):
    ref, got, ids = replayed_1min
    assert len(got) == len(ref) > 1000
    assert len(set(got["signal"])) >= 25
    assert _compare(ref, got, ids) == {}


def test_engine_v2_sub_minute_parity(day):
    hist, ticks, d = day
    t = _cut(ticks, d, 8)
    ids = ["book_pressure", "fut_ofi", "signed_flow", "pcr_full", "rr25", "pin_full", "term_slope", "cp_iv_gap", "gex", "skew"]
    ref = runner_replay("NIFTY", trim(hist), t, bucket="10s", step="1min", ids=ids)
    got = engine_replay("NIFTY", trim(hist), t, {s: "10s" for s in ids}, step="1min")
    assert len(got) == len(ref) > 100
    assert _compare(ref, got, ids) == {}


def test_late_ticks_are_counted_and_dropped(day):
    hist, ticks, d = day
    t = _cut(ticks, d, 6)
    eng = OperatorEngine("NIFTY", trim(hist), {"pcr_full": "1min"}, d)
    eng.on_ticks(t[t["fts"] < d + pd.Timedelta(hours=3, minutes=50)])
    eng.on_ticks(t[t["fts"] >= d + pd.Timedelta(hours=3, minutes=50)])
    n = eng.late
    eng.on_ticks(t[t["fts"] < d + pd.Timedelta(hours=3, minutes=47)].head(5))      # buckets already closed
    assert eng.late == n + 5


def test_reorder_window_puts_a_slightly_late_tick_in_its_bucket(day):
    hist, ticks, d = day
    t = _cut(ticks, d, 4)
    a = engine_replay("NIFTY", trim(hist), t, {"book_pressure": "10s"}, step="1min")
    eng = OperatorEngine("NIFTY", trim(hist), {"book_pressure": "10s"}, d, reorder_ms=5000)
    shuffled = t.sample(frac=1.0, random_state=3)                        # arrival order scrambled within each batch
    parts = [eng.on_ticks(g) for _, g in shuffled.groupby(pd.to_datetime(shuffled["fts"]).dt.floor("1min"), sort=True)]
    b = pd.concat(parts + [eng.finish()], ignore_index=True)
    assert eng.late == 0
    assert _compare(a, b, ["book_pressure"]) == {}


def dense_ticks(ticks: pd.DataFrame, copies: int = 5, seed: int = 11) -> pd.DataFrame:
    """The synthetic day has one tick per contract a minute; add `copies` later ticks per tick inside the same minute (quotes, sizes,
    OI and prints moved a little, some block-sized prints), so sub-minute buckets see several updates and quiet ones."""
    rng = np.random.default_rng(seed)
    t = ticks.copy()
    t["fts"] = pd.to_datetime(t["fts"])
    o = t[t["symbol"].str.startswith("NIFTY_")]
    parts = [t]
    for j in range(1, copies + 1):
        c = o.copy()
        c["fts"] = c["fts"] + pd.to_timedelta(rng.integers(1, 29, len(c)), unit="s") + pd.Timedelta(milliseconds=j)
        step = rng.choice([-1, 0, 1], len(c)) * 0.05
        for col in ("bid", "ask"):
            c[col] = c[col] + step
        c["ltp"] = np.where(rng.random(len(c)) < 0.5, c["bid"], c["ask"])
        c.loc[rng.random(len(c)) < 0.2, "ltp"] = np.nan                      # quote-only updates
        c["bid_qty"] = rng.integers(65, 6500, len(c))
        c["ask_qty"] = rng.integers(65, 6500, len(c))
        c["vol_today"] = c["vol_today"] + 65 * j
        c["oi"] = c["oi"] + rng.integers(-300, 300, len(c))
        c["ltq"] = np.where(rng.random(len(c)) < 0.02, 65 * 120, c["ltq"])     # block-sized prints now and then
        parts.append(c)
    out = pd.concat(parts, ignore_index=True)
    out["ts"] = out["fts"]
    return out.sort_values("fts", kind="stable").reset_index(drop=True)


@pytest.mark.parametrize("bucket,minutes", [("1min", 12), ("10s", 6), ("1s", 2)])
def test_native_operators_equal_the_whole_day_batch(day, bucket, minutes):
    """On dense ticks the native operators equal the batch functions run on the whole day at once.  (The windowed adapter does not
    always: its Lee-Ready tick rule forgets the last price change at the window edge; the native operators remember the session.)"""
    from signals.engine.operators import NATIVE
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, minutes)
    ids = list(NATIVE)
    r = LiveRunner("NIFTY", trim(hist), bucket=bucket, ids=ids, tick_window=pd.Timedelta(days=1), windowed=False)
    r.ingest(t)
    r.watermark = r.watermark.floor(bucket) + pd.Timedelta(bucket)
    a = r.cycle()
    b = engine_replay("NIFTY", trim(hist), t, {s: bucket for s in ids}, step="1min")
    assert len(a) == len(b) > 50
    assert set(a["signal"]) == set(b["signal"])
    assert {"opening_flow", "depth_features", "signed_flow"} <= set(b["signal"])
    if bucket != "1s":            # a two-minute 1 s window may hold no block print or adjacent quoted bucket
        assert {"block_prints", "fair_value_gap"} <= set(b["signal"])
    assert _compare(a, b, ids) == {}


def test_session_loop_closes_buckets_stores_rows_publishes_provisional_and_beats(day, tmp_path):
    import json
    from signals.engine.core import run, write_heartbeat
    from signals.options.stream import read_live
    hist, ticks, d = day
    t = _cut(ticks, d, 6)
    parts = iter([g for _, g in t.groupby(t["fts"].dt.floor("10s"))])
    now = {"t": d + pd.Timedelta(hours=3, minutes=45)}

    class Src:                                     # each poll: the next 10 s of ticks; the wall clock follows them by 200 ms
        def poll(self, timeout_ms=0):
            g = next(parts, None)
            if g is None:
                now["t"] += pd.Timedelta(seconds=30)
                return pd.DataFrame()
            now["t"] = g["fts"].max() + pd.Timedelta(milliseconds=200)
            return g

    def clock():
        return now["t"]

    class Pub:
        sent = []

        def publish(self, topic, cols, rows):
            self.sent.append((topic, cols, rows))

    eng = OperatorEngine("NIFTY", trim(hist), {"book_pressure": "10s", "pcr_full": "1min"}, d)
    hb = tmp_path / "live" / "engine-NIFTY.heartbeat.json"
    pub = Pub()
    stats = run([eng], Src(), d + pd.Timedelta(hours=3, minutes=53), publisher=pub, store=tmp_path, tick_ms=1, clock=clock,
                heartbeat=write_heartbeat(hb), status_s=0)
    assert stats["rows"] > 0 and stats["provisional"] > 0
    topics = {tp for tp, _, _ in pub.sent}
    assert topics == {"signal", "provisional"}
    sig = [(c, r) for tp, c, r in pub.sent if tp == "signal"]
    assert all({"t_vendor", "t_recv", "t_emit"} <= set(c) for c, _ in sig)          # latency stamps on the bus
    stored = read_live(tmp_path, d.date())
    assert len(stored) and "t_emit" not in stored.columns                          # ...but not in the store
    doc = json.loads(hb.read_text())
    assert doc["engines"]["NIFTY"]["buckets"]["10s"] > 10
    last = doc["engines"]["NIFTY"]["last_status"]
    assert last["underlying"] == "NIFTY" and last["groups"]["10s"]["signals"] == 1 and last["fallbacks"] == []


def test_health_reads_the_engine_heartbeat(tmp_path):
    import json
    from signals.health import engine_checks
    d = pd.Timestamp("2026-11-16")
    (tmp_path / "live").mkdir()
    f = tmp_path / "live" / "engine-NIFTY.heartbeat.json"
    f.write_text(json.dumps({"at": "2026-11-16 09:59:58", "engines": {"NIFTY": {"buckets": {"1s": 22000, "10s": 2200}, "late": 3,
                                                                                  "ticks": 900000}}}))
    assert [c.status for c in engine_checks(tmp_path, d.date())] == ["OK"]
    f.write_text(json.dumps({"at": "2026-11-16 05:10:00", "engines": {"NIFTY": {"buckets": {"1s": 100}, "late": 0, "ticks": 10}}}))
    assert [c.status for c in engine_checks(tmp_path, d.date())] == ["FAIL"]                # stopped mid-session
    f.write_text(json.dumps({"at": "2026-11-16 09:59:58", "engines": {"NIFTY": {"buckets": {"1s": 22000, "10s": 2200}, "late": 0,
                                                                                  "ticks": 900000, "fallbacks": [["1s", "10s", 11, "x"]]}}}))
    (c,) = engine_checks(tmp_path, d.date())
    assert c.status == "WARN" and "coarser cadence" in c.detail
    f.unlink()
    assert [c.status for c in engine_checks(tmp_path, d.date())] == ["WARN"]


def test_health_judges_a_heartbeat_newer_than_the_bars_day_on_its_own_session(tmp_path):
    """SCRUM-275: the bars of day D are written at 22:00 UTC, so the 11:40 health run asks about D-1 while the engines wrote D's heartbeat
    at the close; on 9 Dec 2026 every engine FAILed with "last heartbeat 12-09 10:01, not on 12-08"."""
    import json
    from datetime import datetime
    from signals.health import engine_checks
    (tmp_path / "live").mkdir()
    f = tmp_path / "live" / "engine-NIFTY.heartbeat.json"
    full = {"engines": {"NIFTY": {"buckets": {"1s": 22000, "10s": 2200}, "late": 3, "ticks": 900000}}}
    f.write_text(json.dumps({"at": "2026-12-09 10:01:00", **full}))
    d1, at_1140 = pd.Timestamp("2026-12-08").date(), datetime(2026, 12, 9, 11, 40)
    (c,) = engine_checks(tmp_path, d1, now=at_1140)
    assert c.status == "OK" and "session 2026-12-09" in c.detail
    (c,) = engine_checks(tmp_path, pd.Timestamp("2026-12-09").date(), now=at_1140)
    assert c.status == "OK" and "session" not in c.detail                                   # the same day: worded as before
    f.write_text(json.dumps({"at": "2026-12-07 10:01:00", **full}))
    (c,) = engine_checks(tmp_path, d1, now=at_1140)
    assert c.status == "FAIL" and "not on 2026-12-08" in c.detail                          # older than the day: still a failure
    f.write_text(json.dumps({"at": "2026-12-09 06:00:00", **full}))
    assert [c.status for c in engine_checks(tmp_path, d1, now=at_1140)] == ["FAIL"]       # stopped mid-session on its own day
    (c,) = engine_checks(tmp_path, d1, now=datetime(2026, 12, 9, 6, 0, 30))
    assert c.status == "OK" and "(running)" in c.detail                                     # during the session: a fresh beat is fine
    (c,) = engine_checks(tmp_path, d1, now=datetime(2026, 12, 9, 6, 5))
    assert c.status == "FAIL" and "no heartbeat for 300 s" in c.detail                      # ... a stale one is not


@pytest.mark.parametrize("bucket,minutes", [("1min", 20), ("10s", 6), ("1s", 2)])
def test_native_chain_operators_equal_their_batch_functions(day, bucket, minutes):
    """Every native chain operator against its batch function run on frames cut from the same state (the adapter path)."""
    from signals.engine.chain_ops import CHAIN_NATIVE
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, minutes)
    cad = {s: bucket for s in CHAIN_NATIVE}
    a = engine_replay("NIFTY", trim(hist), t, cad, step="1min", native=())
    b = engine_replay("NIFTY", trim(hist), t, cad, step="1min")
    assert len(a) == len(b) > 50
    assert set(a["signal"]) == set(b["signal"]) and len(set(b["signal"])) >= 14
    assert _compare(a, b, list(CHAIN_NATIVE)) == {}


def test_native_term_slope_off_expiry_day():
    """The synthetic tick day is an expiry (no term slope rows there): the ATM-row operator against the batch on a day-out front."""
    from signals.engine.chain_ops import ChainNatives
    from signals.engine.surface import ATM_COLS
    ts = pd.Timestamp("2026-03-30 05:00")
    row = dict.fromkeys(ATM_COLS, np.nan)
    row.update(ts=ts, expiry=pd.Timestamp("2026-03-31").date(), t=1.4 / 365, atm_iv=0.14, next_expiry=pd.Timestamp("2026-04-07").date(),
               next_t=8.4 / 365, next_atm_iv=0.13, iv_m1=0.15, iv_p1=0.135, iv_m2=0.16, iv_p2=0.13, iv7=0.131, iv7_how="interp")
    td = pd.Timedelta("1min").value
    nat = ChainNatives(["term_slope", "curvature"], td, book=None)
    got = nat.run(ts.value, None, None, row)
    c = Context("NIFTY", {}, bucket="1min", snaps="all", cache={"atm": pd.DataFrame([row])})
    for sid in ("term_slope", "curvature"):
        ref = c.compute(sid).drop(columns=["underlying"])
        g = got[sid][list(ref.columns)]
        assert len(g) == 1 and same_frames(ref, g, ["known_at"]) == []


def test_overrunning_group_moves_to_the_next_coarser_cadence_with_exact_values(day):
    """A 1 s group whose bucket closes take longer than allowed three times in a row moves to 10 s for the rest of the session;
    from its next bucket on, the 10 s values equal an engine configured at 10 s from the start (the state keeps every coarser
    cadence's buckets)."""
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, 4)
    ids = ["book_pressure", "pcr_full"]
    eng = OperatorEngine("NIFTY", trim(hist), {s: "1s" for s in ids}, d)
    assert list(eng.groups) == ["1s", "10s", "1min"] and eng.groups["10s"].ids == []
    eng.groups["1s"].budget_s = 0.0                                      # every close "overruns"
    parts = [eng.on_ticks(g) for _, g in t.groupby(t["fts"].dt.floor("1min"), sort=True)] + [eng.finish()]
    got = pd.concat([p for p in parts if len(p)], ignore_index=True)
    assert len(eng.fallbacks) == 1 and eng.fallbacks[0][:2] == ("1s", "10s") and set(eng.fallbacks[0][2]) == set(ids)
    assert eng.groups["1s"].ids == [] and set(eng.groups["10s"].ids) == set(ids)
    switched = pd.Timestamp(eng.fallbacks[0][3])
    late = got[(got["bucket"] == "10s") & (pd.to_datetime(got["known_at"]) > switched + pd.Timedelta("10s"))]
    assert len(late) > 20 and not len(got[(got["bucket"] == "1s") & (pd.to_datetime(got["known_at"]) > switched + pd.Timedelta("1s"))])
    ref = engine_replay("NIFTY", trim(hist), t, {s: "10s" for s in ids}, step="1min")
    ref = ref[pd.to_datetime(ref["known_at"]) > switched + pd.Timedelta("10s")]
    assert _compare(ref, late, ids) == {}
    st = eng.status(pd.Timestamp(d) + pd.Timedelta(hours=4))
    assert st["fallbacks"] and st["groups"]["10s"]["signals"] == 2


class _SlowClock:
    """core._time with a perf_counter that moves 5 s per call: every bucket close looks like an overrun, as on a loaded machine."""
    def __init__(self):
        import time
        self._t, self.monotonic, self.sleep, self.time_ns = 0.0, time.monotonic, time.sleep, time.time_ns

    def perf_counter(self):
        self._t += 5.0
        return self._t


def test_a_replay_never_falls_back_however_slow_the_machine(day, monkeypatch):
    """SCRUM-246: the overrun fallback is for a live session behind the clock.  A replay (the nightly history, parity tests) keeps every
    signal at its configured cadence even when each bucket close overruns, so stored history does not depend on how busy the box was;
    a live engine on the same clock still falls back."""
    from signals.engine import core
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, 2)
    cad = {s: "1s" for s in ("book_pressure", "pcr_full")}
    normal = engine_replay("NIFTY", trim(hist), t, cad, step="1min")
    monkeypatch.setattr(core, "_time", _SlowClock())
    slow = engine_replay("NIFTY", trim(hist), t, cad, step="1min")
    assert slow.attrs["engine"].fallbacks == [] and set(slow["bucket"]) == {"1s"}
    assert len(slow) == len(normal) > 50 and _compare(normal, slow, list(cad)) == {}
    live = OperatorEngine("NIFTY", trim(hist), cad, d)                    # the live default keeps the protection
    for _, g in t.groupby(t["fts"].dt.floor("1min"), sort=True):
        live.on_ticks(g)
    assert live.fallbacks and live.fallbacks[0][:2] == ("1s", "10s")


def test_the_nightly_replay_builds_its_engine_without_the_fallback(monkeypatch, tmp_path):
    from signals.engine import core
    seen = {}

    class Stop(Exception):
        pass

    def spy(*a, **k):
        seen.update(k)
        raise Stop

    monkeypatch.setattr(core, "OperatorEngine", spy)
    monkeypatch.setattr("signals.live_runner.history_for", lambda *a, **k: {})
    monkeypatch.setattr("signals.live_runner.load_baselines", lambda *a, **k: {})
    monkeypatch.setattr("signals.live_runner.slot_volume_history", lambda *a, **k: None)
    with pytest.raises(Stop):
        core.replay_day(tmp_path, tmp_path, "NIFTY", "2026-11-16", {"book_pressure": "1s"}, log=lambda *a: None)
    assert seen.get("fallback") is False


def test_status_line_reports_every_cadence_and_fallbacks(day):
    from signals.engine.core import status_line
    hist, ticks, d = day
    eng = OperatorEngine("NIFTY", trim(hist), {"book_pressure": "1s"}, d)
    eng.on_ticks(_cut(ticks, d, 2))
    line = status_line(eng.status(d + pd.Timedelta(hours=3, minutes=47), missed=3))
    assert line.startswith("status NIFTY: ticks=") and "missed_on_bus=3" in line and "1s[sig=1" in line and "lag=" in line
    assert "FALLBACKS" not in line
    assert "state=" in line and "native=" in line          # where a bucket close goes (mean ms per phase), so the log says what is slow


def test_watch_flags_stale_behind_fallback_and_errors(tmp_path):
    import json
    from signals.watch import render
    (tmp_path / "live").mkdir()
    now = pd.Timestamp("2026-11-16 05:00:10")
    ok = {"at": "2026-11-16 05:00:09.9", "engines": {"NIFTY": {"buckets": {"1s": 4500}, "late": 1, "ticks": 90000, "lag_s": 0.3,
                                                              "errors": 0, "fallbacks": [],
                                                              "last_status": {"rss_mb": 410, "groups": {"1s": {"signals": 27, "mean_ms": 95.0,
                                                                                                              "max_ms": 180.0}}}}}}
    bad = {"at": "2026-11-16 04:59:00", "engines": {"BANKNIFTY": {"buckets": {"1s": 4000}, "late": 900, "ticks": 90000, "lag_s": 12.0,
                                                                 "errors": 2, "fallbacks": [["1s", "10s", 27, "x"]]}}}
    (tmp_path / "live" / "engine-NIFTY.heartbeat.json").write_text(json.dumps(ok))
    (tmp_path / "live" / "engine-BANKNIFTY.heartbeat.json").write_text(json.dumps(bad))
    (tmp_path / "paper-nifty.log").write_text("x status paper: signal_rows=5 fills=0 kill=off\n")
    out = render(tmp_path, tmp_path, now)
    nifty = [ln for ln in out.splitlines() if ln.strip().startswith("NIFTY")][0]
    bank = [ln for ln in out.splitlines() if ln.strip().startswith("BANKNIFTY")][0]
    assert nifty.split()[-1] == "OK" and "1s mean 95.0 / max 180.0 ms" in out
    assert "STALE" in bank and "BEHIND" in bank and "FALLBACK" in bank and "ERRORS 2" in bank and "LATE" in bank
    assert "signal_rows=5" in out


def test_supervise_restarts_after_an_error_and_stops_cleanly():
    from signals.engine.core import supervise
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("boom")
        return {"rows": 1}

    res = supervise(flaky, pd.Timestamp("2099-01-01"), sleep=lambda s: None)
    assert res == {"rows": 1, "restarts": 2} and calls["n"] == 3
    res = supervise(lambda: (_ for _ in ()).throw(MemoryError()), pd.Timestamp("2099-01-01"), max_restarts=2, sleep=lambda s: None)
    assert res["stopped"] == "too many restarts"


# ---------------------------------------------------------------------------------------------- the tick window (16 Nov 2026)
class _RefTickWindow:
    """The first version of TickWindow (a copy of the whole window on every call): the reference for the fast one."""

    def __init__(self, keep):
        self.keep, self.df, self._parts = keep, pd.DataFrame(), []

    def add(self, df):
        if len(df):
            self._parts.append(df)

    def _merge(self):
        if self._parts:
            self.df = pd.concat([self.df] + self._parts, ignore_index=True) if len(self.df) else pd.concat(self._parts, ignore_index=True)
            self._parts = []

    def trim(self, now):
        self._merge()
        if not len(self.df):
            return
        old = self.df["fts"] < now - self.keep
        if old.any():
            self.df = pd.concat([self.df[old].groupby("symbol").tail(1), self.df[~old]], ignore_index=True)

    def window(self, lo, upto):
        self._merge()
        t = self.df
        if not len(t):
            return t
        keep = (t["fts"] >= lo) & (t["fts"] < upto)
        return pd.concat([t[t["fts"] < lo].groupby("symbol").tail(1), t[keep]], ignore_index=True)


def test_tick_window_returns_what_the_whole_window_copy_returned_and_stays_on_the_fast_path():
    import numpy as np
    from signals.engine.core import TickWindow
    rng = np.random.default_rng(7)
    syms = np.array([f"S{i}" for i in range(60)])
    t0 = pd.Timestamp("2026-11-16 03:45")
    keep = pd.Timedelta(minutes=3)
    fast, ref = TickWindow(keep), _RefTickWindow(keep)
    for sec in range(600):                                         # ten minutes of one-second batches
        n = int(rng.integers(0, 40))                               # some empty seconds, some busy ones
        fts = t0 + pd.Timedelta(seconds=sec) + pd.to_timedelta(rng.integers(0, 1_000_000_000, n), unit="ns")
        if sec % 7 == 0 and n:                                     # a batch that arrives out of time order
            fts = fts[::-1]
        df = pd.DataFrame({"symbol": rng.choice(syms, n), "ltp": rng.random(n), "fts": fts})
        fast.add(df)
        ref.add(df.copy())
        now = t0 + pd.Timedelta(seconds=sec + 1)
        for lo, upto in ((now - pd.Timedelta(seconds=1), now),                                   # the 1 s group
                         (now - pd.Timedelta(seconds=2), now - pd.Timedelta(seconds=1)),
                         (now - pd.Timedelta(minutes=1), now),                                  # a coarser group, reaching back
                         (now - pd.Timedelta(minutes=5), now - pd.Timedelta(minutes=4))):       # before the trim point
            a, b = fast.window(lo, upto), ref.window(lo, upto)
            pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True), check_dtype=False)
        fast.trim(now)
        ref.trim(now)
    assert fast.fast > 1000                                        # the one-second windows are served without copying the window
    assert len(fast.big) > 0 and len(fast.chunks) < 40             # the old ticks moved to the big frame; only the last seconds are chunks


def test_provisional_values_follow_their_own_interval_and_the_loop_reports_where_its_time_goes(day, tmp_path, caplog):
    """17 Nov 2026: provisional values (a copy of every operator's state) ran at every 250 ms timer step and cost about half a core.  They now
    have their own interval (JARVIS_SIGNAL_PROVISIONAL_MS, 2000 ms by default), and each status interval logs the share of the loop's time
    in waiting, applying ticks, closing buckets, provisional values, publishing and writing."""
    import logging
    from signals.engine.core import provisional_ms, run
    hist, ticks, d = day
    t = _cut(ticks, d, 4)

    def go(prov_ms):
        parts = iter([g for _, g in t.groupby(t["fts"].dt.floor("10s"))])
        now = {"t": d + pd.Timedelta(hours=3, minutes=45)}

        class Src:
            def poll(self, timeout_ms=0):
                g = next(parts, None)
                if g is None:
                    now["t"] += pd.Timedelta(seconds=30)
                    return pd.DataFrame()
                now["t"] = g["fts"].max() + pd.Timedelta(milliseconds=200)
                return g

        eng = OperatorEngine("NIFTY", trim(hist), {"book_pressure": "10s", "pcr_full": "1min"}, d)
        return run([eng], Src(), d + pd.Timedelta(hours=3, minutes=50), tick_ms=1, clock=lambda: now["t"], status_s=0, prov_ms=prov_ms)

    assert provisional_ms({}) == 2000 and provisional_ms({"JARVIS_SIGNAL_PROVISIONAL_MS": "250"}) == 250
    with caplog.at_level(logging.INFO, logger="signals.engine"):
        every_step = go(None)["provisional"]
    assert every_step > 0
    assert go(10 ** 9)["provisional"] < every_step                      # a long interval: far fewer provisional computations
    loop = [r.message for r in caplog.records if r.message.startswith("status loop:")]
    assert loop and all(k in loop[0] for k in ("poll=", "apply=", "advance=", "provisional=", "publish=", "write="))


# ---------------------------------------------------------------------------------------------- vectorised reductions (17 Nov 2026)
def test_grouped_reductions_equal_the_per_symbol_helpers():
    """Grouped (last, mean, median, sum per symbol in one numpy pass) gives what the per-symbol loops gave: the loops cost about 200 ms of
    every 1 s bucket close on the live feed, with 300 contracts ticking a second."""
    from signals.engine import operators as op
    rng = np.random.default_rng(3)
    n = 400
    syms = rng.choice([f"S{i:02d}" for i in range(37)], n)
    codes, code = np.unique(syms, return_inverse=True)

    class T:                                                   # the parts of TapeTable that Grouped reads
        pass

    tp = T()
    tp.code, tp.codes, tp.n = code, codes, n
    tp.in_b = rng.random(n) < 0.9
    a = rng.normal(size=n)
    a[rng.random(n) < 0.3] = np.nan                            # NaN-heavy: some symbols have no value at all
    a[code == 5] = np.nan
    mask = rng.random(n) < 0.8
    g = op.Grouped(tp, mask)
    ref = op.TapeTable.groups(tp, mask) if False else None     # (TapeTable.groups is a method of the real table: rebuilt below)
    idx = np.flatnonzero(mask & tp.in_b)
    order = np.lexsort((idx, code[idx]))
    idx = idx[order]
    cut = np.flatnonzero(np.diff(code[idx])) + 1
    groups = [(codes[code[s[0]]], s) for s in np.split(idx, cut)]
    assert list(g.syms) == [s for s, _ in groups] and g.n == len(groups)
    for fn, helper in ((g.last, op._last), (g.mean, op._mean), (g.median, op._median)):
        want = np.array([helper(a, rows) for _, rows in groups])
        np.testing.assert_allclose(fn(a), want, rtol=1e-12, atol=0, equal_nan=True)
    np.testing.assert_allclose(g.sum(a), np.array([op._sum(a, rows) for _, rows in groups]), rtol=1e-12, equal_nan=True)
    assert op.Grouped(tp, np.zeros(n, bool)).n == 0


def test_signal_rows_by_column_equal_the_row_by_row_version():
    import datetime as dt
    from signals.engine.runner import signal_rows
    from data_layer.bus import to_ns

    def old(df):                                               # the first version, row by row
        rows = []
        for rec in df.itertuples(index=False):
            row = []
            for v in rec:
                if isinstance(v, (pd.Timestamp, dt.datetime)):
                    row.append(to_ns(v))
                elif isinstance(v, dt.date):
                    row.append(v.isoformat())
                elif v is None or (isinstance(v, float) and v != v):
                    row.append(None)
                elif hasattr(v, "item"):
                    row.append(v.item())
                else:
                    row.append(v if isinstance(v, (int, float, str, bool)) else str(v))
            rows.append(row)
        return list(df.columns), rows

    df = pd.DataFrame({"ts": pd.to_datetime(["2026-11-17 03:45:00.123456789", "2026-11-17 03:45:01.000000000"]),
                       "known_at": pd.to_datetime(["2026-11-17 03:45:01.000000", "2026-11-17 03:45:02.000000"]).as_unit("us"),
                       "symbol": ["NIFTY_24000_CE", "NIFTY_24000_PE"], "expiry": [dt.date(2026, 11, 17), dt.date(2026, 11, 24)],
                       "strike": [24000.0, np.nan], "n": [3, 4], "flag": [True, False], "mix": [1, "a"], "maybe": [None, 2.5]})
    assert signal_rows(df) == old(df)
    assert signal_rows(df.iloc[:0]) == (list(df.columns), [])


def test_write_rows_accepts_a_frame_and_a_list_of_dicts(tmp_path):
    from signals.options.stream import read_live, write_rows
    rows = [{"ts": pd.Timestamp("2026-11-17 03:45:00"), "signal": "x", "v": 1.5}, {"ts": pd.Timestamp("2026-11-17 03:45:01"), "signal": "x", "v": 2.5}]
    assert write_rows(pd.DataFrame(rows), tmp_path, prefix="a") == 2 and write_rows(rows, tmp_path, prefix="b") == 2
    assert write_rows(pd.DataFrame(), tmp_path) == 0 and write_rows([], tmp_path) == 0
    assert len(read_live(tmp_path, pd.Timestamp("2026-11-17").date())) == 4


def test_stack_sampler_reports_where_the_engine_thread_spends_its_time():
    import time
    from signals.engine.sampler import StackSampler

    def inner_work():
        t = time.perf_counter()
        x = 0
        while time.perf_counter() - t < 0.4:
            x += sum(i * i for i in range(200))
        return x

    def outer():
        return inner_work()

    sm = StackSampler(interval=0.005).start()
    outer()
    sm.stop()                                                              # waits for the sampler thread: no sample can land after this
    lines = sm.report()
    text = "\n".join(lines)
    assert lines[0].startswith("profile:") and "samples" in lines[0]
    assert "inner_work" in text and "outer" in text                        # the cumulative line names the functions we were inside
    assert sm.report(reset=False)[0] == "profile: no samples"              # the report reset the counters


def test_engine_gives_the_same_rows_with_object_strings_as_with_arrow_strings(day):
    """pandas 3 keeps text in Arrow arrays; the engine switches to object strings (use_object_strings) because every selection, sort and concat
    of its per-bucket frames is then about a third faster.  The rows must not change."""
    from signals.engine.core import replay, use_object_strings
    hist, ticks, d = day
    t = _cut(ticks, d, 4)
    ids = {"book_pressure": "10s", "illiquidity": "10s", "spread_gate": "10s", "depth_features": "10s", "pcr_full": "1min", "skew": "1min"}
    with pd.option_context("future.infer_string", True):
        a = replay("NIFTY", trim(hist), t, ids, step="1min")
    with pd.option_context("future.infer_string", False):
        assert use_object_strings({}) is True
        b = replay("NIFTY", trim(hist), t, ids, step="1min")
    assert len(a) == len(b) > 0
    pd.testing.assert_frame_equal(a.sort_values(["signal", "bucket", "known_at"] + [c for c in ("symbol", "expiry", "strike", "cp") if c in a.columns]).reset_index(drop=True).astype(object),
                                  b.sort_values(["signal", "bucket", "known_at"] + [c for c in ("symbol", "expiry", "strike", "cp") if c in b.columns]).reset_index(drop=True).astype(object),
                                  check_dtype=False, check_like=True, check_column_type=False, check_index_type=False)
    assert use_object_strings({"JARVIS_OBJECT_STRINGS": "0"}) is False


def test_a_process_can_compute_only_some_cadences_with_names_of_its_own(day, tmp_path):
    """17 Nov 2026: the five one-minute signals close in 2.6 to 5 s on the live feed and one loop reads no ticks meanwhile (5-10% of the ticks late).
    signals live --cadences 1min runs them in a process of their own; the 1 s process keeps the plain names (signals-NIFTY, engine-NIFTY...)."""
    import signals.cadence as cm
    from signals.engine.core import live_signal_ids
    assert cm.parse_only(None) is None and cm.parse_only("") is None
    assert cm.parse_only("1min") == ["1min"] and cm.parse_only("10s, 1s") == ["1s", "10s"]
    with pytest.raises(ValueError):
        cm.parse_only("5s")
    full = cm.load(live_signal_ids(), env={})
    fast, slow = cm.only(full, ["1s", "10s"]), cm.only(full, ["1min"])
    assert fast and slow and not (set(fast) & set(slow)) and set(fast) | set(slow) == set(full)     # every signal in exactly one process
    assert set(slow.values()) == {"1min"} and "1min" not in set(fast.values())
    assert cm.tag(["1s", "10s"]) == "" and cm.tag(None) == "" and cm.tag(["1min"]) == "-1min"      # only the one-minute process has its own names
    from data_layer import bus
    assert bus.signal_names(("NIFTY",)) == ["signals-NIFTY", "signals-NIFTY-1min"]                 # the viewer listens to both
    # an engine built from the one-minute signals alone: only the one-minute group exists, and it closes buckets
    hist, ticks, d = day
    eng = OperatorEngine("NIFTY", trim(hist), {s: "1min" for s in list(slow)[:2]}, d)
    assert list(eng.groups) == ["1min"]
    eng.on_ticks(_cut(ticks, d, 3))
    assert eng.groups["1min"].buckets >= 1


def test_an_engine_without_adapters_keeps_a_short_tick_window_and_the_status_names_the_slowest_signals(day):
    """17 Nov 2026: only the adapters (a batch function on frames) read ticks further back than the bucket; the native operators carry their own
    state.  The 1 s process (no adapter) therefore keeps a few buckets of ticks, not the 12 minutes of the chain signals' lookbacks; the one-minute
    process (adapters) keeps its long window.  The status line names the slowest adapter signals of the interval."""
    from signals.engine.core import live_signal_ids, status_line
    import signals.cadence as cm
    hist, ticks, d = day
    full = cm.load(live_signal_ids(), env={})
    fast = OperatorEngine("NIFTY", trim(hist), cm.only(full, ["1s", "10s"]), d)
    slow = OperatorEngine("NIFTY", trim(hist), cm.only(full, ["1min"]), d)
    assert not any(g.windows for g in fast.groups.values()) and fast.ticks.keep <= pd.Timedelta(seconds=60)
    assert any(g.windows for g in slow.groups.values()) and slow.ticks.keep >= pd.Timedelta(minutes=2)
    slow.on_ticks(_cut(ticks, d, 4))
    st = slow.status(d + pd.Timedelta(hours=3, minutes=50))
    g = st["groups"]["1min"]
    assert g["closed"] >= 1 and g.get("signal_ms") and all(k in full for k in g["signal_ms"])         # slowest adapters of the interval
    assert "slowest:" in status_line(st)


def test_the_one_minute_process_does_not_keep_ticks_and_its_rows_are_unchanged(day):
    """17 Nov 2026: none of the five one-minute signals reads ticks (their inputs are the futures, ATM, chain and index frames), yet their process
    copied a 7-minute window of ticks per lookback group at every close (about 2 of the 3.4 s).  Now it keeps and copies none; the rows are the
    ones of an engine that has every signal (which keeps ticks)."""
    from signals.engine.core import live_signal_ids, replay
    import signals.cadence as cm
    hist, ticks, d = day
    t = _cut(ticks, d, 12)
    full = cm.load(live_signal_ids(), env={})
    slow = cm.only(full, ["1min"])
    ref = replay("NIFTY", trim(hist), t, full, step="1min")
    got = replay("NIFTY", trim(hist), t, slow, step="1min")
    eng_slow, eng_full = got.attrs["engine"], ref.attrs["engine"]
    assert eng_slow.reads_ticks is False and eng_full.reads_ticks is True
    assert len(eng_slow.ticks.df) == 0 and len(eng_full.ticks.df) > 0              # nothing was kept for the process that never reads it
    assert len(got) > 0 and _compare(ref, got, sorted(slow)) == {}


def test_an_engine_started_from_saved_anchors_gives_the_rows_of_one_that_computed_them(day, tmp_path):
    """17 Nov 2026: the pre-open job saves what the engines computed at their start (400 days of history, HAR, profiles, ATM of the last session,
    volume baseline); an engine loads the tables instead.  Its rows must be the same, and a saved set that does not fit (other day, other
    signals, other signal versions, damaged) must not be used."""
    import json
    from signals import anchors as an
    from signals.engine.core import Anchors, replay
    hist, ticks, d = day
    t = _cut(ticks, d, 6)
    h = trim(hist)
    cad = {"book_pressure": "10s", "pcr_full": "1min", "skew": "1min", "gex": "10s", "term_slope": "1min", "volume_burst": "1min",
           "noise_band": "1min", "vrp": "1min", "spread_gate": "10s"}
    ids = sorted(cad)
    vsd = Context("NIFTY", hist).get("volume_slot_daily")
    anc = Anchors("NIFTY", h, d, ids, volume_slot_daily=vsd)
    groups = {"10s": [s for s in ids if cad[s] == "10s"], "1min": [s for s in ids if cad[s] == "1min"]}
    an.save(anc, {}, tmp_path, d, ids, list(groups), history_through="2026-03-30", log=lambda *a: None)
    meta = json.loads((an.folder(tmp_path, d, "NIFTY") / "manifest.json").read_text())
    assert meta["day"] == str(d.date()) and meta["ids"] == ids and meta["history_through"] == "2026-03-30"
    loaded = an.load(tmp_path, d, "NIFTY", ids, list(groups))
    assert loaded is not None
    anc2, base = loaded
    ref = replay("NIFTY", h, t, cad, step="1min", volume_slot_daily=vsd)
    got = replay("NIFTY", anc2.hist, t, cad, step="1min", anchors=anc2, baselines=base)
    assert len(ref) == len(got) > 50
    assert _compare(ref, got, ids) == {}
    # a subset of the saved signals and cadences is fine; other days, signals, schema, versions or a damaged folder are refused
    assert an.load(tmp_path, d, "NIFTY", ids[:3], ["10s"]) is not None
    assert an.load(tmp_path, d + pd.Timedelta(days=1), "NIFTY", ids, list(groups)) is None
    assert an.load(tmp_path, d, "BANKNIFTY", ids, list(groups)) is None
    assert an.load(tmp_path, d, "NIFTY", ids + ["fair_straddle"], list(groups)) is None
    assert an.load(tmp_path, d, "NIFTY", ids, ["1s"]) is None
    mp = an.folder(tmp_path, d, "NIFTY") / "manifest.json"
    for change in ({"schema": 99}, {"versions": {**meta["versions"], "gex": 99}}):
        mp.write_text(json.dumps({**meta, **change}))
        assert an.load(tmp_path, d, "NIFTY", ids, list(groups)) is None
    mp.write_text(json.dumps(meta))
    (an.folder(tmp_path, d, "NIFTY") / "contract_table.parquet").write_bytes(b"not parquet")
    assert an.load(tmp_path, d, "NIFTY", ids, list(groups)) is None


def test_normalise_output_sort_and_the_one_row_fast_path_equal_the_pandas_versions(day):
    """17 Nov 2026: normalise_output builds one frame and orders it with numpy (sort_values took 1.5 ms of a 1 ms signal's output), and an engine
    builds a one-row native output once as the final frame.  Same rows, same order, same dtypes as the pandas chain."""
    from signals.engine.core import Anchors
    from signals.framework import REGISTRY, _sorted, normalise_output
    rng = np.random.default_rng(3)
    ts = pd.Timestamp("2026-03-31 04:00:00")
    n = 120
    syms = np.array([f"S{i:03d}" for i in range(12)])
    df = pd.DataFrame({"ts": ts, "known_at": ts + pd.Timedelta("1s"), "symbol": rng.choice(syms, n),
                       "expiry": rng.choice([pd.Timestamp("2026-04-07").date(), pd.Timestamp("2026-04-14").date()], n),
                       "strike": np.where(rng.random(n) < 0.1, np.nan, rng.choice([100.0, 110.0, 120.0], n)),
                       "cp": rng.choice(["CE", "PE", "FUT"], n), "v": rng.random(n)})
    order = ["ts", "known_at", "expiry", "strike", "cp", "symbol"]
    want = df.sort_values(order).reset_index(drop=True)
    got = _sorted(df, order)
    pd.testing.assert_frame_equal(got, want)
    srt = want.copy()
    assert _sorted(srt, order) is srt                                     # already in order: returned as it is
    df2 = df.assign(known_at=ts + pd.to_timedelta(rng.integers(0, 3, n), unit="s"))
    pd.testing.assert_frame_equal(_sorted(df2, order), df2.sort_values(order).reset_index(drop=True))
    spec = REGISTRY["book_pressure"][0]
    out = normalise_output(spec, df, "NIFTY")
    assert list(out.columns)[:3] == ["underlying", "ts", "known_at"] and (out["underlying"] == "NIFTY").all()
    assert not df.equals(out) and list(df.columns) == ["ts", "known_at", "symbol", "expiry", "strike", "cp", "v"]      # the caller's frame is untouched
    # one-row fast path equals the general path
    hist, ticks, d = day
    t = _cut(ticks, d, 3)
    cad = {"pcr_full": "1s", "gex": "1s", "term_slope": "1s", "book_pressure": "1s"}
    eng = OperatorEngine("NIFTY", trim(hist), cad, d)
    g = eng.groups["1s"]
    one = pd.DataFrame({"ts": [ts], "known_at": [ts + pd.Timedelta("1s")], "a": [1.5], "n": [3]})
    upto = ts + pd.Timedelta("2s")
    fast = eng._emit(g, "book_pressure", one, upto)
    from signals.engine.core import _select
    slow = eng._finish_rows(g, "book_pressure", _select(normalise_output(REGISTRY["book_pressure"][0], one, "NIFTY"), g.since, upto, eng.day, own=True))
    pd.testing.assert_frame_equal(fast, slow)
    assert eng._emit(g, "book_pressure", one.assign(known_at=ts + pd.Timedelta("9s")), upto) is None


@pytest.mark.parametrize("bucket,minutes", [("10s", 5), ("1s", 2)])
def test_vectorised_tape_operators_equal_the_reference_loops_bucket_by_bucket(day, bucket, minutes):
    """SCRUM-205: signed_flow, trade_size_flow, opening_flow, block_prints and fair_value_gap lost their per-symbol loops; Lee-Ready and the OI
    carry too.  The shadow monitor runs the original loops (operators_ref.py) on the same ticks of every bucket: no bucket may differ, and the
    reference must have produced the rows (a comparison of two empty frames proves nothing)."""
    from signals.engine.operators import NATIVE
    from signals.engine.shadow import ShadowParity
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, minutes)
    ids = [s for s in NATIVE]
    eng = OperatorEngine("NIFTY", trim(hist), {s: bucket for s in ids}, d)
    eng.shadow = ShadowParity("NIFTY")
    for _, part in t.groupby(t["fts"].dt.floor("1min"), sort=True):
        eng.on_ticks(part)
    eng.finish()
    sh = eng.shadow
    assert sum(sh.differ.values()) == 0, sh.report()
    for sid in ("signed_flow", "trade_size_flow", "opening_flow"):
        assert sh.ok[sid] > 5, (sid, dict(sh.ok))
    if bucket != "1s":
        assert sh.ok["block_prints"] > 0 and sh.ok["fair_value_gap"] > 0, dict(sh.ok)
    assert "parity ok=" in eng.status(pd.Timestamp(d) + pd.Timedelta(hours=4))["parity"]


@pytest.mark.parametrize("bucket,minutes", [("1min", 12), ("10s", 6), ("1s", 2)])
def test_fair_value_gap_never_reads_the_next_months_future(day, bucket, minutes):
    """SCRUM-367: with no tick of the front future in a bucket, v2 took the next month's price, and every call (or put) looked underpriced for one
    bucket.  The next month's ticks, however far away their price, must not change a row; the front one's last known price stands."""
    from signals.engine.operators_ref import ReferenceNatives
    from signals.options.core import parse_future
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, minutes)
    c = hist["contracts"]
    fut = c[(c["instrument_type"] == "FUT") & (pd.to_datetime(c["expiry"]) >= d)].sort_values("expiry")
    front, later = fut["symbol"].iloc[0], fut["symbol"].iloc[1]
    assert parse_future(front) and parse_future(later)
    td = pd.Timedelta(bucket)
    n = (t["fts"] - d) // td
    quiet = (t["symbol"] == front) & (n % 3 == 1)                          # the front future misses every third bucket
    base = t[~quiet & (t["symbol"] != later)]
    other = t[t["symbol"] == front].copy()                                 # the next month ticks in every bucket, 300 points higher
    other["symbol"] = later
    for col in [x for x in ("ltp", "bid", "ask") if x in other.columns]:
        other[col] += 300.0
    both = pd.concat([base, other], ignore_index=True).sort_values("fts", kind="stable")
    ids = {"fair_value_gap": bucket}
    want, got = (engine_replay("NIFTY", trim(hist), x, ids, step="1min") for x in (base, both))
    assert len(want) and same_frames(want, got, ["ts", "symbol"]) == []
    assert (((pd.to_datetime(got["ts"]) - d) // td) % 3 == 1).any()        # the quiet buckets have rows, at the front's last known price
    r = LiveRunner("NIFTY", trim(hist), bucket=bucket, ids=list(ids), tick_window=pd.Timedelta(days=1), windowed=False)
    r.ingest(both)
    r.watermark = r.watermark.floor(bucket) + td
    assert _compare(r.cycle(), got, list(ids)) == {}
    from signals.engine import operators
    assert ReferenceNatives._front_microprice is operators.Natives._front_microprice


def test_shadow_compare_finds_differences_and_ignores_rounding():
    from signals.engine.shadow import compare
    a = pd.DataFrame({"x": [1.0, 2.0, np.nan], "s": ["a", "b", None], "n": [1, 2, 3]})
    assert compare(a, a.copy()) is None
    assert compare(a, a.assign(x=a["x"] * (1 + 1e-12))) is None                  # last-bit differences of a sum in another order
    d = compare(a, a.assign(x=[1.0, 2.1, np.nan]))
    assert d["what"] == "x" and d["at"] == 1 and d["gap"] > 0.04
    assert compare(a, a.assign(s=["a", "c", None]))["what"] == "s"
    assert compare(a, a.iloc[:2])["what"] == "rows"
    assert compare(a, a.drop(columns="n"))["what"] == "columns"
    assert compare(a, a.assign(x=[1.0, 2.0, 3.0]))["what"] == "x"                  # NaN against a number
    assert compare(pd.DataFrame(), pd.DataFrame()) is None


def test_per_contract_native_outputs_are_ordered_by_rank_exactly_as_the_general_path_sorts_them(day, monkeypatch):
    """SCRUM-205: a per-contract native output (book_pressure, illiquidity, spread_gate, depth_features, fair_value_gap, ...) is put in the order
    (expiry, strike, call before put, symbol) by the rank of its contracts instead of a sort of text and dates.  The final rows must be the same
    frames, row for row and dtype for dtype, as the general path (normalise_output, select, finish) gives."""
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, 3)
    ids = ["book_pressure", "illiquidity", "spread_gate", "depth_features", "fair_value_gap", "block_prints", "signed_flow"]
    fast = engine_replay("NIFTY", trim(hist), t, {s: "10s" for s in ids}, step="1min")
    monkeypatch.setattr(OperatorEngine, "_emit_many", lambda self, *a, **k: False)
    slow = engine_replay("NIFTY", trim(hist), t, {s: "10s" for s in ids}, step="1min")
    assert len(fast) == len(slow) > 100
    assert {"book_pressure", "depth_features"} <= set(fast["signal"])
    for sid in set(fast["signal"]):
        a = fast[fast["signal"] == sid].dropna(axis=1, how="all").reset_index(drop=True)
        b = slow[slow["signal"] == sid].dropna(axis=1, how="all").reset_index(drop=True)
        pd.testing.assert_frame_equal(a, b, check_dtype=False, check_like=True, obj=sid)


# -- spread_gate's z against the 20-session baseline (it was empty in every live row until SCRUM-366) ------------------------------------
def _spread_history(hist, ticks, d, bucket, store, factors=(1.0, 1.3, 0.8, 1.1)):
    """The batch rows of the day, and earlier sessions made from them (each with another spread level) written as the nightly writes them."""
    r = LiveRunner("NIFTY", trim(hist), bucket=bucket, ids=["spread_gate"], tick_window=pd.Timedelta(days=1), windowed=False)
    r.ingest(ticks)
    r.watermark = r.watermark.floor(bucket) + pd.Timedelta(bucket)
    today = r.cycle()
    parts = []
    for i, f in enumerate(factors):
        p = today.assign(ts=today["ts"] - pd.Timedelta(days=len(factors) - i), rel_spread=today["rel_spread"] * f, z=np.nan)
        out = store / "signals" / "spread_gate" / "v1" / f"intraday/bucket={'1m' if bucket == '1min' else bucket}" / "underlying=NIFTY" / \
            f"date={p['ts'].iloc[0].date()}"
        out.mkdir(parents=True)
        p.to_parquet(out / "part.parquet", index=False)
        parts.append(p)
    return today, parts


@pytest.mark.parametrize("bucket,minutes", [("1min", 20), ("10s", 6), ("1s", 2)])
def test_spread_gate_z_equals_the_batch_formula_over_the_stored_sessions(day, bucket, minutes, tmp_path):
    from signals.live_runner import load_baselines
    from signals.options.live import spread_z
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, minutes)
    today, parts = _spread_history(hist, t, d, bucket, tmp_path)
    want = spread_z(pd.concat(parts + [today], ignore_index=True)[["ts", "symbol", "k", "rel_spread"]].rename(columns={"ts": "minute"}), 20)
    want = want[want["day"] == d].rename(columns={"minute": "ts"})[["ts", "symbol", "z"]]
    base = {bucket: load_baselines(tmp_path, "NIFTY", d.date(), ["spread_gate", "book_pressure"], bucket)}
    assert set(base[bucket]) == {"spread_gate"}
    got = engine_replay("NIFTY", trim(hist), t, {"spread_gate": bucket, "book_pressure": bucket}, step="1min", baselines=base)
    got = got[got["signal"] == "spread_gate"]
    assert got["z"].notna().sum() > 50 and got["z"].abs().max() > 0
    assert same_frames(want, got[["ts", "symbol", "z"]], ["ts", "symbol"]) == []
    plain = engine_replay("NIFTY", trim(hist), t, {"spread_gate": bucket}, step="1min")          # no baseline: the other columns are the same
    assert plain["z"].isna().all()
    assert same_frames(plain.drop(columns="z"), got.drop(columns="z").dropna(axis=1, how="all")[plain.drop(columns="z").columns], ["ts", "symbol"]) == []


def test_spread_baseline_reads_only_earlier_sessions_and_needs_three(day, tmp_path):
    from signals.live_runner import load_baselines
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, 3)
    _spread_history(hist, t, d, "1min", tmp_path)
    get = lambda x: load_baselines(tmp_path, "NIFTY", x.date(), ["spread_gate"], "1min").get("spread_gate")      # noqa: E731
    full = get(d)
    assert len(full) and list(full.columns) == ["slot", "band", "base_mean", "base_std"] and full["band"].between(0, 8).all()
    assert get(d - pd.Timedelta(days=1)) is not None and get(d - pd.Timedelta(days=2)) is None                  # three sessions before it, then two
    root = tmp_path / "signals" / "spread_gate" / "v1" / "intraday" / "bucket=1m" / "underlying=NIFTY"
    later = root / f"date={d.date()}"                                                                      # the day itself, already stored
    later.mkdir()
    pd.read_parquet(next(root.glob("date=*/part.parquet"))).assign(rel_spread=9.0).to_parquet(later / "part.parquet")
    pd.testing.assert_frame_equal(get(d), full)
    (sorted(root.glob("date=*/part.parquet"))[0]).write_bytes(b"not parquet")                               # left out, the other three remain
    assert get(d) is not None and not get(d)["base_mean"].equals(full["base_mean"])


def test_spread_baseline_survives_the_saved_anchors_and_a_fallback(day, tmp_path):
    from signals import anchors as an
    from signals.engine.core import Anchors
    from signals.live_runner import load_baselines
    hist, ticks, d = day
    t = _cut(dense_ticks(ticks), d, 4)
    _spread_history(hist, t, d, "1s", tmp_path)
    base = {"1s": load_baselines(tmp_path, "NIFTY", d.date(), ["spread_gate"], "1s")}
    h = trim(hist)
    an.save(Anchors("NIFTY", h, d, ["spread_gate"]), base, tmp_path, d, ["spread_gate"], ["1s"], log=lambda *a: None)
    anc, loaded = an.load(tmp_path, d, "NIFTY", ["spread_gate"], ["1s"])
    pd.testing.assert_frame_equal(loaded["1s"]["spread_gate"], base["1s"]["spread_gate"])
    eng = OperatorEngine("NIFTY", anc.hist, {"spread_gate": "1s"}, d, baselines=loaded, anchors=anc)
    assert eng.baselines == {"1s": {}}                                            # not applied a second time to the finished rows
    eng.groups["1s"].budget_s = 0.0                                               # every close "overruns": the group moves to 10 s
    parts = [eng.on_ticks(g) for _, g in t.groupby(t["fts"].dt.floor("1min"), sort=True)] + [eng.finish()]
    got = pd.concat([p for p in parts if len(p)], ignore_index=True)
    assert eng.fallbacks and got.loc[got["bucket"] == "1s", "z"].notna().any() and got.loc[got["bucket"] == "10s", "z"].notna().any()
