"""The data audit and the signal screen (SCRUM-235) on a synthetic lake: a planted signal is found (q < 0.05) and its near-copy is clustered with it,
pure noise is not significant, a gappy signal's missing days and stale runs are counted, the statistics are right, and the CLI caches and refuses
the test set."""

import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from research import screen
from research.__main__ import main
from signals.options.core import INDEX_SYMBOL, VIX_SYMBOL
from tests.unit.test_backtester import minutes


def weekdays(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = weekdays(date(2026, 1, 5), 30)
H = 15


def put(folder, df):
    folder.mkdir(parents=True, exist_ok=True)
    df.to_parquet(folder / "part.parquet", index=False)


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    root = tmp_path_factory.mktemp("screen")
    lake, store = root / "lake", root / "store"
    rng = np.random.default_rng(11)
    for i, d in enumerate(DAYS):
        ts = minutes(d)
        px = 24000 * np.exp(np.cumsum(rng.normal(0, 4e-4, len(ts))))
        vix = np.full(len(ts), 12.0 + i % 7)
        bars = pd.concat([pd.DataFrame({"ts": ts, "symbol": s, "open": p, "high": p, "low": p, "close": p, "volume": 100, "oi": 0})
                          for s, p in ((INDEX_SYMBOL["NIFTY"], px), (VIX_SYMBOL, vix))])
        f = lake / "bars" / "interval=1m" / f"date={d}"
        f.mkdir(parents=True)
        bars.to_parquet(f / "bars.parquet", index=False)
        fwd = np.full(len(ts), np.nan)
        fwd[:-H] = (px[H:] / px[:-H] - 1) * 1e4
        edge = np.where(np.isfinite(fwd), fwd, 0) + rng.normal(0, 12, len(ts))      # the value known at the bar's close predicts the next 15 min
        known = ts + pd.Timedelta(minutes=1)
        put(store / "signals" / "planted" / "v1" / "underlying=NIFTY" / f"date={d}", pd.DataFrame({"ts": ts, "known_at": known, "edge": edge}))
        put(store / "signals" / "twin" / "v1" / "underlying=NIFTY" / f"date={d}",
            pd.DataFrame({"ts": ts, "known_at": known, "edge2": 2 * edge + rng.normal(0, 1, len(ts))}))
        put(store / "signals" / "noise" / "v2" / "underlying=NIFTY" / f"date={d}",
            pd.DataFrame({"ts": ts, "known_at": known, "a": rng.normal(size=len(ts)), "b": rng.normal(size=len(ts))}))
        if i % 2 == 0:                                                                    # every other day only, and stuck after 13:00 IST
            g = rng.normal(size=len(ts))
            g[225:] = g[224]
            put(store / "signals" / "gappy" / "v1" / "intraday" / "bucket=1m" / "underlying=NIFTY" / f"date={d}",
                pd.DataFrame({"ts": ts, "known_at": ts + pd.Timedelta(minutes=2), "g": g}))
    inst = lake / "instruments"
    inst.mkdir()
    pd.DataFrame([{"symbol": "NIFTY_FUT_27_JAN_26", "underlying": "NIFTY", "instrument_type": "FUT", "strike": np.nan, "expiry": "2026-01-27",
                   "lot_size": 75}]).to_parquet(inst / "fo_expired.parquet", index=False)
    return lake, store


@pytest.fixture(scope="module")
def result(world):
    lake, store = world
    return screen.screen(lake, store, "NIFTY", DAYS[0], DAYS[-1])


def test_newey_west_and_benjamini_hochberg():
    rng = np.random.default_rng(1)
    x = rng.normal(size=4000)
    assert screen.newey_west_se(x, lags=0) == pytest.approx(x.std() / np.sqrt(len(x)), rel=1e-3)
    ar = np.zeros(4000)
    for i in range(1, len(ar)):
        ar[i] = 0.8 * ar[i - 1] + x[i]
    assert screen.newey_west_se(ar) > 2 * ar.std() / np.sqrt(len(ar))                           # autocorrelation widens the error
    q = screen.bh_qvalues([0.01, 0.04, 0.03, 0.2, np.nan])
    assert q[:4] == pytest.approx([0.04, 0.16 / 3, 0.16 / 3, 0.2]) and np.isnan(q[4])                  # m = 4; NaN is not a test
    assert screen.p_two_sided(1.959964) == pytest.approx(0.05, abs=1e-5)
    for t, df in ((2.045230, 29), (12.706205, 1), (2.570582, 5), (1.983972, 100)):                 # Student's t critical values at 5 %
        assert screen.p_two_sided(t, df) == pytest.approx(0.05, abs=1e-6)
    assert screen.p_two_sided(3.659595, 29) == pytest.approx(0.001, abs=1e-6)


def test_the_session_ic_test_is_calibrated_on_pure_noise(world):
    """Over many pure-noise columns about 5 % have p < 0.05: the error of the session ICs is not too small (Newey-West alone gave 11 %)."""
    lake, _ = world
    px, _ = screen._index_minutes(lake, "NIFTY", DAYS[0], DAYS[-1])
    day, rng, ps = px["day"].to_numpy(), np.random.default_rng(3), []
    for h in (5, 30, "close"):
        f = screen._forward(px, h)
        ps += [screen._row(screen._session_ics(day, rng.normal(size=len(px)), f))["p"] for _ in range(150)]
    share = float(np.mean(np.array(ps) < 0.05))
    assert 0.02 <= share <= 0.08, share


def test_the_planted_signal_is_found_and_noise_is_not(result):
    t = result["tests"]
    hit = t[(t["key"] == "planted.edge") & (t["horizon"] == "15m")].iloc[0]
    assert hit["q"] < 0.05 and hit["t"] > 5 and hit["ic_mean"] > 0.2 and hit["sessions"] == len(DAYS)
    assert hit["month_sign_stability"] == 1.0 and hit["net_edge_bps"] > 0 and 0 < hit["turnover"] < 1 and hit["tracks"] == "1"
    noise = t[t["signal"] == "noise"]
    assert len(noise) == 10 and (noise["q"] > 0.05).all()
    assert set(t["horizon"]) == {"5m", "15m", "30m", "60m", "close"}


def test_regimes_clusters_and_capture_sensitivity(result):
    reg = result["regimes"]
    r = reg[(reg["key"] == "planted.edge") & (reg["horizon"] == "15m")]
    assert set(r["regime"]) == {"expiry", "vix_tercile", "time_of_day"}
    assert set(r[r["regime"] == "time_of_day"]["value"]) == {"open", "mid", "late"}
    assert r[r["regime"] == "expiry"].set_index("value")["sessions"].to_dict() == {"expiry": 1, "other": len(DAYS) - 1}
    assert ["planted.edge", "twin.edge2"] in result["clusters"] and not any("noise.a" in c for c in result["clusters"])
    s = result["sensitivity"]
    p = s[s["key"] == "planted.edge"]
    assert len(p) == 9 and set(p["horizon"]) == {"15m"}
    base = p[(p["cadence_min"] == 1) & (p["smoothing_min"] == 1)]["ic_mean"].iloc[0]
    slow = p[(p["cadence_min"] == 15) & (p["smoothing_min"] == 1)]["ic_mean"].iloc[0]
    assert base > slow + 0.05                                                    # a 15-minute edge refreshed every 15 minutes loses most of it


def test_the_summary_is_small_and_leads_with_the_planted_signal(result, tmp_path):
    s = screen.summary(result)
    blob = json.dumps(s, default=str)
    assert len(blob) < 200_000 and s["significant_q05"] >= 2 and s["sessions"] == len(DAYS)
    assert s["strongest"][0]["key"] in ("planted.edge", "twin.edge2") and "regimes" in s["strongest"][0]
    flag = next(f for f in s["capture_flags"] if f["key"] == "planted.edge")
    assert any("fades when refreshed every 15 min" in r for r in flag["readings"]) and any("smoothing" in r for r in flag["readings"])
    assert not any(f["key"].startswith("noise") for f in s["capture_flags"])
    folder = screen.write(result, "screen", tmp_path / "out")
    assert {p.name for p in folder.iterdir()} == {"tests.parquet", "regimes.parquet", "sensitivity.parquet", "summary.json", "written.txt"}


def test_the_audit_counts_gaps_stale_runs_and_delays(world):
    lake, store = world
    a = screen.audit(lake, store, "NIFTY", DAYS[0], DAYS[-1])
    sig = {s["signal"]: s for s in a["signals"]}
    assert set(sig) == {"planted", "twin", "noise", "gappy"} and a["trading_days"] == len(DAYS)
    g = sig["gappy"]
    assert g["gap_days"] == len(DAYS) // 2 and g["days_with_data"] == len(DAYS) // 2 and g["first_gaps"][0] == str(DAYS[1])
    assert g["unchanged_share"] == pytest.approx(150 / 375, abs=0.01) and g["lag_median_s"] == 120.0 and g["coverage"] == 1.0
    p = sig["planted"]
    assert p["gap_days"] == 0 and p["unchanged_share"] == 0 and p["lag_median_s"] == 60.0 and p["days_track1"] == len(DAYS)
    ds = {d["dataset"]: d for d in a["datasets"]}
    assert ds["bars/interval=1m"]["days"] == len(DAYS) and ds["bars/interval=1m"]["first_day"] == str(DAYS[0])


def test_the_cli_caches_each_range_and_refuses_the_test_set(world, tmp_path, capsys, monkeypatch):
    lake, store = world
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")
    common = ["--lake", str(lake), "--store", str(store), "--from", str(DAYS[0]), "--to", str(DAYS[-1])]
    assert main(["screen", *common, "--signals", "planted,noise"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["cached"] is False and first["strongest"][0]["key"] == "planted.edge"
    assert main(["screen", *common, "--signals", "planted,noise"]) == 0
    assert json.loads(capsys.readouterr().out)["cached"] is True
    assert main(["audit", *common]) == 0
    au = json.loads(capsys.readouterr().out)
    assert "per_day" not in au and len(au["signals"]) == 4 and (tmp_path / "research" / "survey" / "audit").is_dir()
    ts = tmp_path / "testset.toml"
    ts.write_text(f"[test_set]\nstart = {DAYS[10]}\nend = {DAYS[12]}\n")
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(ts))
    assert main(["screen", *common]) == 2 and "sealed test set" in json.loads(capsys.readouterr().out)["error"]
    assert main(["audit", "--lake", str(lake), "--store", str(store), "--to", str(DAYS[9])]) == 0      # --from defaults to 2024 (Track 1)
    capsys.readouterr()
    from datetime import datetime, timezone
    from research import tools
    monkeypatch.delenv("JARVIS_RESEARCH_FORCE")
    monkeypatch.setattr(tools, "_now", lambda: datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc))              # a Monday, 10:30 IST
    for cmd in ("audit", "screen"):
        assert main([cmd, "--lake", str(lake), "--store", str(store), "--to", str(DAYS[9]), "--refresh"]) == 2
        assert "market session" in json.loads(capsys.readouterr().out)["error"]


def test_the_summary_stays_under_200_kb_for_a_full_catalogue():
    """400 signal columns x 5 horizons, every one with regimes, sensitivity and clusters: the summary is bounded by construction."""
    rng = np.random.default_rng(0)
    keys = [f"sig{i // 4}.col_with_a_long_name_{i % 4}" for i in range(400)]
    hs = ["5m", "15m", "30m", "60m", "close"]
    tests = pd.DataFrame([{"signal": k.split(".")[0], "column": k.split(".")[1], "key": k, "horizon": h, "sessions": 600,
                           "ic_mean": rng.normal(0, .02), "ic_se": .005, "t": rng.normal(0, 3), "p": rng.uniform(), "month_sign_stability": .6,
                           "spread_bps": 1.0, "spread_se_bps": .3, "net_edge_bps": -1.5, "turnover": .3, "tracks": "1+2"} for k in keys for h in hs])
    tests["q"] = screen.bh_qvalues(tests["p"].to_numpy())
    regimes = pd.DataFrame([{"key": k, "horizon": h, "regime": r, "value": v, "sessions": 200, "ic_mean": .01, "ic_se": .004, "t": 2.5} for k in keys for h in hs
                            for r, vs in (("expiry", ("expiry", "other")), ("vix_tercile", ("low", "mid", "high")),
                                          ("time_of_day", ("open", "mid", "late"))) for v in vs])
    sens = pd.DataFrame([{"key": k, "horizon": "15m", "cadence_min": c, "smoothing_min": w, "sessions": 600, "ic_mean": .05 + .01 * w - .01 * c,
                          "ic_se": .002} for k in keys for c in screen.CADENCES for w in screen.SMOOTHING])
    res = {"underlying": "NIFTY", "from": "2024-01-01", "to": "2026-05-31", "sessions": 600, "cost_bps": 2.5, "tests": tests, "regimes": regimes,
           "sensitivity": sens, "clusters": [keys[i:i + 4] for i in range(0, 400, 4)]}
    s = screen.summary(res)
    assert s["tests"] == 2000 and len(json.dumps(s, default=str)) < 200_000


def test_signal_values_keeps_a_signal_column_named_t(monkeypatch):
    """A signal may output a column called `t` (implied_move's time to expiry). It must come back under its own name, not collide with the
    decision grid (the research-evidence job failed with KeyError: 't')."""
    ka = pd.date_range("2026-01-05 03:46", periods=5, freq="1min")
    raw = pd.DataFrame({"known_at": ka, "t": [0.1, 0.2, 0.3, 0.4, 0.5], "straddle": [10.0, 11.0, 12.0, 13.0, 14.0]})
    monkeypatch.setattr(screen, "read_all", lambda *a, **k: raw)
    grid = pd.Series(ka + pd.Timedelta(seconds=30))
    out = screen.signal_values(None, "implied_move", "NIFTY", DAYS[0], DAYS[0], grid)
    assert sorted(out) == ["straddle", "t"]
    assert out["t"].tolist() == [0.1, 0.2, 0.3, 0.4, 0.5]
    assert out["straddle"].tolist() == [10.0, 11.0, 12.0, 13.0, 14.0]
