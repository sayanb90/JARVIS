"""The cadence study (SCRUM-364): its values equal the engine's and the batch functions' at every width, its measures match hand counts, its method
finds a planted advantage and nothing in noise, and the results stay closed until the checks passed."""

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from analytics import black76
from backtester import testset
from research import cadence, cadence_tape as tape
from research.__main__ import main
from research.cadence_tape import NS, Quotes, SessionData
from signals.framework import REGISTRY, Context
from signals.synthetic import make_raw
from tests.unit.test_live_runner import split_day, trim

MINUTES = 6


@pytest.fixture(autouse=True)
def research_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")
    monkeypatch.delenv("JARVIS_AGENT_RUN", raising=False)


# ---------------------------------------------------------------------------------------------- a dense tape in a lake
def dense_ticks(contracts: pd.DataFrame, day: pd.Timestamp, spot0: float, seed: int = 5) -> tuple:
    """(option and future ticks, index ticks): a quote every second or so per contract, trades at the bid, the ask and the mid, empty quotes, missing
    levels, OI steps, and a second future that ticks when the front one does not."""
    rng = np.random.default_rng(seed)
    n = MINUTES * 60
    path = spot0 * np.exp(np.cumsum(rng.normal(0, 4e-5, n)))
    t0 = day + pd.Timedelta(hours=3, minutes=45)
    index = pd.DataFrame({"fts": t0 + pd.to_timedelta(np.arange(n) + 0.25, unit="s"), "ltp": path, "symbol": "NSE_INDEX:Nifty 50"})
    out = []
    for c in contracts.itertuples():
        fut = c.instrument_type == "FUT"
        s = np.sort(rng.uniform(0, n, int(n / (1.4 if fut else rng.choice([0.7, 1.5, 9.0])))))
        years = (pd.Timestamp(c.expiry) + pd.Timedelta(hours=10) - t0) / pd.Timedelta(days=365)
        f = path[s.astype(int)] * np.exp(0.065 * years)
        fair = f if fut else black76.price(c.instrument_type == "CE", f, c.strike, np.full(len(s), years), np.full(len(s), 0.14), 0.065)
        half = np.maximum(0.05, np.round(fair * rng.choice([1e-4, 2e-4, 4e-4] if fut else [2e-3, 5e-3], len(s)) / 0.05) * 0.05)
        mid = np.round(fair / 0.05) * 0.05
        bid, ask = np.maximum(mid - half, 0.0), mid + half
        ltp = np.where(rng.random(len(s)) < 0.3, mid, np.where(rng.random(len(s)) < 0.5, bid, ask))
        ltp = np.where(ltp > 0, ltp, 0.05)
        gone = rng.random(len(s)) < 0.02
        lots = rng.choice([1, 3, 12, 40], len(s))
        d = {"ts": t0 + pd.to_timedelta(np.round(s, 3) - 0.1, unit="s"), "fts": t0 + pd.to_timedelta(np.round(s, 3), unit="s"),
             "rts": t0 + pd.to_timedelta(s + 0.2, unit="s") + pd.to_timedelta(np.arange(len(s)), unit="ns") * 1000, "symbol": c.symbol, "ltp": ltp,
             "vol_today": (rng.random(len(s)) < 0.5).cumsum() * int(c.lot_size), "ltq": lots * int(c.lot_size), "bid": np.where(gone, np.nan, bid),
             "ask": np.where(gone, np.nan, ask), "bid_qty": rng.integers(0, 30, len(s)) * float(c.lot_size), "ask_qty": rng.integers(1, 30, len(s)) * float(c.lot_size),
             "oi": 1e5 + (rng.integers(-1, 2, len(s)) * int(c.lot_size)).cumsum(), "iv": 0.14, "delta": 0.5, "gamma": 0.001}
        for i in range(2, 6):
            d[f"bid{i}"], d[f"ask{i}"] = bid - 0.05 * (i - 1), ask + 0.05 * (i - 1)
            d[f"bid{i}_qty"], d[f"ask{i}_qty"] = (rng.integers(0, 60, len(s)) * float(c.lot_size) for _ in range(2))
        df = pd.DataFrame(d)
        if fut and c.expiry == min(x.expiry for x in contracts.itertuples() if x.instrument_type == "FUT"):
            sec = s % 60
            df = df[(sec < 20) | (sec > 24)]                             # the front future is silent for four seconds a minute
        out.append(df)
    return pd.concat(out, ignore_index=True), index


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    hist, _, day = split_day(make_raw())
    hist = trim(hist)
    c = hist["contracts"]
    exp = pd.to_datetime(c["expiry"])
    futs = c[(c["instrument_type"] == "FUT") & (exp >= day)].sort_values("expiry").head(2)
    opts = c[c["instrument_type"].isin(["CE", "PE"]) & (exp >= day)]
    opts = opts[opts["expiry"].isin(sorted(opts["expiry"].unique())[:2])]
    ticks, index = dense_ticks(pd.concat([futs, opts]), day, float(opts["strike"].median()))
    lake = tmp_path_factory.mktemp("cadence") / "lake"
    for seg, df in (("fo", ticks.sort_values(["symbol", "fts"])), ("eq", index)):
        f = lake / "ticks" / f"segment={seg}" / f"date={day.date()}"
        f.mkdir(parents=True)
        df.to_parquet(f / "ticks.parquet", index=False)
    s = tape.session(lake, "NIFTY", day.date(), contracts=c, rates=hist.get("rates") if hist.get("rates") is not None else pd.DataFrame(), rows_per_read=3000)
    return {"lake": lake, "day": day, "hist": hist, "s": s, "ticks": ticks}


@pytest.mark.parametrize("cadence_, seconds", [("1s", 1), ("10s", 10), ("1min", 60)])
def test_every_column_equals_the_live_engine(world, monkeypatch, cadence_, seconds):
    import signals.live_runner as lr
    monkeypatch.setattr(lr, "history_for", lambda *a, **k: world["hist"])
    s = world["s"]
    frames = cadence.engine_rows(world["lake"], "NIFTY", world["day"].date(), cadence_, s.symbols)
    got = cadence.agreement(s, seconds, frames)
    assert len(got) == 12
    assert {k: (v["rows_on_both"], v["equal"]) for k, v in got.items()} == {k: (1.0, 1.0) for k in got}
    assert got["fair_value_gap.buy_edge (opt)"]["ours"] > 20


def test_the_stored_rows_are_checked_by_the_formula_they_were_made_with(world, monkeypatch):
    """The study's sessions were stored as fair_value_gap v2 (SCRUM-367): check 1 compares that column by the old formula, the study reads the new."""
    s = world["s"]
    o = s.opt[1]
    assert (o["buy_edge"][o["edge_row"] & o["edge_row_v2"]] != o["buy_edge_v2"][o["edge_row"] & o["edge_row_v2"]]).any()
    assert np.array_equal(s.rows(1, "buy_edge", 1)[1], o["buy_edge"][o["edge_row"] & (o["code"] == 1)], equal_nan=True)
    k = o["edge_row_v2"]
    old = pd.DataFrame({"known_at": pd.to_datetime(o["known_at"][k]), "symbol": np.array(s.symbols, dtype=object)[o["code"][k]], "buy_edge": o["buy_edge_v2"][k]})
    name = "fair_value_gap.buy_edge (opt)"
    assert cadence.agreement(s, 1, {"fair_value_gap": old}, edge="_v2")[name]["passed"] and not cadence.agreement(s, 1, {"fair_value_gap": old})[name]["passed"]
    seen = {}
    monkeypatch.setattr(cadence, "_loaded", lambda u, d: s)
    monkeypatch.setattr(cadence, "stored_rows", lambda *a: {"fair_value_gap": old})
    monkeypatch.setattr(cadence, "agreement", lambda *a, edge="": seen.setdefault("edge", edge) and {})
    cadence.check_values("stored", None, None, "NIFTY", [date(2026, 11, 4)])
    assert seen["edge"] == "_v2"


def test_stored_rows_are_read_with_and_without_a_symbol(world, tmp_path):
    """The nightly stores the signals with one row a second with an empty symbol column (type null); those rows are the front future's."""
    s = world["s"]
    t, v = s.fut[1]["ofi_norm"]
    o = s.opt[1]
    names = np.array(s.symbols, dtype=object)[o["code"]]
    frames = {"fut_ofi": pd.DataFrame({"known_at": pd.to_datetime(t), "ofi_norm": v, "symbol": None}),
              "spread_gate": pd.DataFrame({"known_at": pd.to_datetime(o["known_at"]), "rel_spread": o["rel_spread"], "symbol": names})}
    frames["spread_gate"] = pd.concat([frames["spread_gate"], frames["spread_gate"].head(3).assign(symbol="ANOTHER_24000_CE")])
    for sid, df in frames.items():
        f = tmp_path / "signals" / sid / "v1" / "intraday" / "bucket=1s" / f"underlying={s.underlying}" / f"date={s.day}" / "part.parquet"
        f.parent.mkdir(parents=True)
        df.to_parquet(f, index=False)
    got = cadence.stored_rows(tmp_path, s.underlying, s.day, s.symbols)
    assert set(got) == set(frames) and "symbol" not in got["fut_ofi"] and "ANOTHER_24000_CE" not in set(got["spread_gate"]["symbol"])
    a = cadence.agreement(s, 1, got)
    assert a["fut_ofi.ofi_norm (fut)"]["passed"] and a["spread_gate.rel_spread (opt)"]["passed"]


def test_five_seconds_equal_the_batch_functions(world):
    raw = {"ticks_fo": world["ticks"].sort_values("rts"), "contracts": world["hist"]["contracts"], "rates": world["hist"].get("rates")}
    ctx = Context("NIFTY", raw, bucket="5s")
    frames = {sid: REGISTRY[sid][1](ctx, REGISTRY[sid][0].params) for sid in cadence.SIGNAL_IDS}
    got = cadence.agreement(world["s"], 5, frames)
    assert len(got) == 12
    assert {k: (v["rows_on_both"], v["equal"]) for k, v in got.items()} == {k: (1.0, 1.0) for k in got}


def test_a_session_survives_its_file(world, tmp_path):
    s = world["s"]
    tape.save(s, tmp_path / "x.npz", "stamp")
    r = tape.load(tmp_path / "x.npz")
    assert tape.stamp_of(tmp_path / "x.npz") == "stamp"
    assert r.symbols == s.symbols and r.has_book and len(r.quotes) == len(s.quotes) == len(s.symbols)
    for c in tape.CADENCES:
        for k in s.fut[c]:
            assert np.array_equal(r.fut[c][k][0], s.fut[c][k][0]) and np.allclose(r.fut[c][k][1], s.fut[c][k][1], rtol=1e-6, equal_nan=True)
        assert np.array_equal(r.opt[c]["known_at"], s.opt[c]["known_at"]) and np.allclose(r.opt[c]["illiq"], s.opt[c]["illiq"], rtol=1e-6, equal_nan=True)
    assert np.array_equal(r.quotes[3].ask, s.quotes[3].ask)


def test_contracts_lost_from_the_table_are_read_from_their_names(world):
    """The table loses an expired contract when the exchange gives its number to a new one: the chain's sums must not lose its trades."""
    c = world["hist"]["contracts"]
    traded = set(world["ticks"]["symbol"])
    lost = [x for x in c["symbol"] if x in traded and "_FUT_" not in x][::7]
    less = c[~c["symbol"].isin(lost)]
    back = tape.with_lost_contracts(less, "NIFTY", traded).set_index("symbol")
    was = c.drop_duplicates("symbol", keep="last").set_index("symbol")
    assert len(lost) > 3 and all(float(back.at[x, k]) == float(was.at[x, k]) for x in lost for k in ("strike", "lot_size"))
    assert all(back.at[x, "instrument_type"] == was.at[x, "instrument_type"] and pd.Timestamp(back.at[x, "expiry"]) == pd.Timestamp(was.at[x, "expiry"]) for x in lost)
    rates = world["hist"].get("rates") if world["hist"].get("rates") is not None else pd.DataFrame()
    s = tape.session(world["lake"], "NIFTY", world["day"].date(), cadences=(10,), contracts=less, rates=rates, rows_per_read=3000)
    for col in ("delta_flow", "net_open"):
        assert np.array_equal(s.fut[10][col][1], world["s"].fut[10][col][1], equal_nan=True)
    assert s.symbols == world["s"].symbols
    with pytest.raises(ValueError, match="its name does not give one"):
        tape.with_lost_contracts(less, "NIFTY", ["NIFTY_24000_CE_05_JAN_99"])


def test_the_traded_options_are_near_the_money_of_an_expiry_after_the_session(world):
    s = world["s"]
    c = world["hist"]["contracts"].set_index("symbol")
    exp = {c.loc[x, "expiry"] for x in s.symbols[1:]}
    assert len(exp) == 1 and min(exp) > s.day
    assert np.all(np.abs(s.strike[1:] / np.median(s.spot) - 1) < 0.02)


# ---------------------------------------------------------------------------------------------- prices, moments, entries by hand
def flat_quotes(px, t0=0, half=0.5, step=NS):
    px = np.asarray(px, dtype=float)
    n = len(px)
    return Quotes(t0 + np.arange(n) * step, px - half, px + half, np.full(n, 650.0), np.full(n, 650.0))


def test_charges_equal_the_cost_module():
    from trading.costs import fill_cost
    for kind, px in (("opt", 120.0), ("fut", 24000.0), ("fut", 100.0)):
        for side in (1, -1):
            assert cadence.charges(kind, side, np.array([px]), 65)[0] == pytest.approx(fill_cost(kind, side, px, 65).total)


def test_net_buys_at_the_ask_sells_at_the_bid_and_pays_the_charges():
    q = flat_quotes([100.0, 110.0])
    got = cadence.net(q, "opt", 1, np.array([0]), np.array([NS]), 65)
    cost = cadence.charges("opt", 1, np.array([100.5]), 65) + cadence.charges("opt", -1, np.array([109.5]), 65)
    assert got[0] == pytest.approx(1e4 * (9.0 * 65 - cost[0]) / (100.0 * 65))
    short = cadence.net(q, "fut", -1, np.array([0]), np.array([NS]), 65)
    assert short[0] < -1e4 * 11.0 / 100.0                                     # sold at 99.5, bought back at 110.5


def test_an_old_value_and_an_old_quote_are_no_value():
    t, v = np.array([0]), np.array([3.0])
    assert cadence.offered(t, v, np.array([-1, 0, 300 * NS, 301 * NS])).tolist()[1:3] == [3.0, 3.0]
    assert np.isnan(cadence.offered(t, v, np.array([-1, 301 * NS]))).all()
    assert np.isnan(cadence.quote(flat_quotes([10.0]), np.array([61 * NS]))[0]).all()


def test_the_moments_are_random_inside_each_20_seconds_and_the_same_each_time():
    s = SessionData("NIFTY", date(2026, 11, 4), True, ["F"], np.array([np.nan]), np.array([False]), np.array([65.0]), np.array([0]), np.array([1.0]))
    a, b = cadence.moments(s), cadence.moments(s)
    start = pd.Timestamp("2026-11-04 03:50").value
    assert np.array_equal(a, b) and len(a) == 370 * 3
    assert np.array_equal((a - start) // (20 * NS), np.arange(len(a)))
    assert 5 < ((a - start) % (20 * NS) / NS).std() < 6.5                      # uniform over 20 s: 5.8


def test_cut_offs_come_from_five_to_twenty_earlier_sessions():
    c = cadence.CutOffs()
    for i in range(4):
        c.add("k", np.arange(100.0))
    assert c.of("k") is None
    c.add("k", np.arange(100.0))
    assert c.of("k") == pytest.approx((19.8, 79.2))
    for i in range(20):
        c.add("k", np.arange(100.0) + 1000)
    assert c.of("k")[0] > 1000                                                 # the first five are gone


def test_entries_are_matched_on_the_slower_bucket():
    cuts = ((-1.0, 1.0), (-1.0, 1.0))
    t = np.arange(1, 41) * NS
    v = np.zeros(40)
    v[2:12] = 2.0                                                              # known at 3 s to 12 s: the 5 s cadence confirms at 5 s
    v[16] = 2.0                                                                # a flash at 17 s it never sees
    slow = (np.arange(1, 9) * 5 * NS, np.array([2.0, 2.0, 0, 0, 2.0, 0, 0, 0]))  # and an entry at 25 s of its own
    tf, ts = cadence.entries((t, v), slow, cuts, 5, 1, 0, 40 * NS, False)
    assert [(a // NS if a > 0 else a, b // NS if b > 0 else b) for a, b in zip(tf, ts)] == [(3, 5), (17, -1), (-1, 25)]
    q = flat_quotes(1000.0 + np.arange(20000))                                 # one point a second: waiting two seconds costs two points
    g, n, both = cadence.entry_gain(q, "fut", 1, tf, ts, 2, 65.0, 10 ** 15)
    assert n.tolist() == [1, 1, 1]
    assert g[0] == both == pytest.approx(1e4 * 2 / 1005.0)
    assert g[1] == pytest.approx(cadence.net(q, "fut", 1, np.array([19 * NS]), np.array([(19 + 7200) * NS]), 65.0)[0])
    assert g[2] == pytest.approx(-cadence.net(q, "fut", 1, np.array([27 * NS]), np.array([(27 + 7200) * NS]), 65.0)[0])
    assert g[0] > 0 > cadence.entry_gain(q, "fut", -1, tf, ts, 2, 65.0, 10 ** 15)[0][0]       # a seller in a rising market gains by waiting


# ---------------------------------------------------------------------------------------------- the statistics
def test_the_widened_intervals_hold_together_and_are_wider_than_single_ones():
    rng = np.random.default_rng(1)
    hit, crits = 0, []
    for i in range(60):
        x = rng.normal(size=(28, 120))
        x[:7, :40] = np.nan                                                    # the signals with fewer sessions
        mean, se, crit = cadence.simultaneous(x, draws=400, seed=i)
        crits.append(crit)
        hit += bool((np.abs(mean) > crit * se).any())
    assert hit <= 8                                                            # 5 % of 60 is 3
    assert np.median(crits) > 3                                                # one interval alone would use 2.05


def rows_of(gain, sessions=28, noise=0.1, seed=0):
    rng = np.random.default_rng(seed)
    out = []
    for u, name in enumerate(cadence.UNDERLYINGS):
        for i in range(sessions):
            g = gain(u, i)
            base = lambda: [float(x) for x in np.array([g, 0, 0, 0]) + rng.normal(0, noise, 4)]
            out.append({"day": f"d{i:02d}", "underlying": name, "same": {(n, d, h): base() for n in cadence.TRADED for d in cadence.DELAYS for h in cadence.HORIZONS},
                        "entry": {}, "matched": {}, "trades": {}, "cost": {}})
    return out


def test_the_rule_needs_both_indexes_and_both_halves():
    def calls(gain):
        lines = cadence.judge(rows_of(gain), draws=500)
        return {x["verdict"] for x in lines if x["measure"] == "same" and (x["faster"], x["slower"]) == (1, 5)}
    assert calls(lambda u, i: 1.0) == {"faster is better"}
    assert calls(lambda u, i: -1.0) == {"slower is better"}
    assert calls(lambda u, i: 3.0 if u == 0 else -0.5) == {"above zero, not in every half or index"}
    assert calls(lambda u, i: 0.0) == {"no difference found"}


def test_each_signal_gets_a_verdict_per_delay():
    lines = cadence.judge(rows_of(lambda u, i: 1.0), draws=300)
    assert len(lines) == 552
    v = cadence.verdicts(lines)
    assert len(v) == 2 * 12 * 3
    mine = {(x["for"], x["faster"]): x["verdict"] for x in v if x["signal"] == "fut_ofi.ofi_norm"}
    assert mine["algorithmic", 1] == mine["by hand", 1] == "keep the faster" and mine["algorithmic", 10] == "no difference found"


# ---------------------------------------------------------------------------------------------- the whole study on made-up sessions
def fake_session(u: str, day: date, seed: int) -> SessionData:
    """A front future and two options on a random walk, quotes every second; the signals are zeros (the checks replace them)."""
    rng = np.random.default_rng([seed, cadence.UNDERLYINGS.index(u)])
    d0, n = pd.Timestamp(day).value, 375 * 60
    t = d0 + cadence.OPEN + np.arange(n) * NS
    px = 24000 * np.exp(np.cumsum(rng.normal(0, 3e-5, n)))
    strike = np.array([np.nan, 24000.0, 24000.0])
    call = np.array([False, True, False])
    prem = [200 + (0.5 if c else -0.5) * (px - 24000) for c in call[1:]]
    quotes = [Quotes(t, px - 1, px + 1, np.full(n, 650.0), np.full(n, 650.0))]
    quotes += [Quotes(t, np.maximum(p, 5) - 0.1, np.maximum(p, 5) + 0.1, np.full(n, 6500.0), np.full(n, 6500.0)) for p in prem]
    s = SessionData(u, day, True, ["F", "A", "B"], strike, call, np.full(3, 65.0), t, px, quotes=quotes)
    for c in tape.CADENCES:
        k = d0 + cadence.OPEN + np.arange(1, n // c + 1) * c * NS
        s.fut[c] = {x: (k, np.zeros(len(k))) for x in tape.FUT_COLUMNS}
        s.opt[c] = {"code": np.repeat(np.arange(1, 3), len(k)), "known_at": np.tile(k, 2), "edge_row": np.ones(2 * len(k), dtype=bool),
                    **{x: np.zeros(2 * len(k)) for x in tape.OPT_COLUMNS}}
    return s


@pytest.fixture
def small_study(monkeypatch):
    """Made-up sessions instead of the study's files, as many as the real ones: with few the joint interval is far too wide to find anything."""
    days = cadence.SESSIONS
    monkeypatch.setattr(cadence, "SESSIONS", days)
    monkeypatch.setattr(cadence, "_missing", lambda: [])
    monkeypatch.setattr(cadence, "_loaded", lambda u, d: fake_session(u, d, days.index(d)))
    monkeypatch.setattr(cadence, "DRAWS", 500)


def test_a_planted_advantage_is_found_and_nothing_else(small_study):
    got = cadence.check_planted()
    assert got["found"] == {"fut_ofi.ofi_norm": True, "fair_value_gap.buy_edge": True} and got["others_called"] == [] and got["passed"]


def test_noise_wins_nothing_but_pays_for_its_extra_entries(small_study):
    got = cadence.check_random(runs=1)
    assert got["passed"] and got["runs_with_a_false_win"] == 0 and got["entry_comparisons_lost_to_charges"] > 0
    assert {x["kind"] for x in got["smallest_detectable_bp"]} == {"future", "option", "cost"}


def test_random_values_never_read_the_real_ones(monkeypatch):
    s = fake_session("NIFTY", cadence.SESSIONS[0], 1)
    f = cadence.random_values(7, s)
    t = s.fut[10]["mlofi"][0]
    a, b = f("fut", "mlofi", 0, 10, t, np.zeros(len(t))), f("fut", "mlofi", 0, 10, t, np.full(len(t), 9.0))
    assert np.array_equal(a, b) and a.std() > 1
    one = f("fut", "mlofi", 0, 1, s.fut[1]["mlofi"][0], None)
    assert np.array_equal(one[9::10], a)                                       # the same path at every cadence


def test_results_stay_closed_until_the_four_checks_passed_and_open_once(small_study, tmp_path):
    with pytest.raises(cadence.Refused, match="results stay closed"):
        cadence.run()
    doc = {n: {"passed": True, "code": cadence.study_stamp()} for n in cadence.CHECKS}
    cadence._write("checks.json", {**doc, "engine": {"passed": True, "code": "older"}})
    with pytest.raises(cadence.Refused, match="engine.*other code"):
        cadence.run()
    cadence._write("checks.json", doc)
    out = cadence.run()
    assert len(out["verdicts"]) == 72 and {v["verdict"] for v in out["verdicts"]} == {"no difference found"}       # every signal is zero
    assert "552 comparisons" in (tmp_path / "research" / "journal.md").read_text()
    with pytest.raises(cadence.Refused, match="has been run"):
        cadence.run()


def test_the_value_checks_need_enough_sessions_of_both_indexes():
    line = lambda u, d, ok=True: {f"{u} {d}": {"passed": ok}}
    assert not cadence._record("stored", {"sessions": {**line("NIFTY", 1), **line("NIFTY", 2), **line("NIFTY", 3)}})["passed"]
    got = cadence._record("stored", {"sessions": {**line("BANKNIFTY", 1), **line("BANKNIFTY", 2), **line("BANKNIFTY", 3)}})
    assert got["passed"] and len(got["sessions"]) == 6
    assert not cadence._record("stored", {"sessions": line("NIFTY", 4, False)})["passed"]


def test_the_command_refuses_the_test_set_other_days_the_agent_and_the_session(capsys, monkeypatch):
    def call(*argv):
        rc = main(["cadence", *argv])
        return rc, json.loads(capsys.readouterr().out)
    rc, out = call("status")
    assert rc == 0 and out["checks"] == dict.fromkeys(cadence.CHECKS, "not run") and out["comparisons"] == 552
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(testset.FILE))                # the repository's own sealed period
    rc, out = call("extract", "--days", "2026-07-01")
    assert rc == 2 and "sealed test set" in out["error"]
    rc, out = call("extract", "--days", "2026-11-16")
    assert rc == 2 and "not one of the study's" in out["error"]
    rc, out = call("run")
    assert rc == 2 and "results stay closed" in out["error"]
    monkeypatch.setenv("JARVIS_AGENT_RUN", "r1")
    rc, out = call("run")
    assert rc == 2 and "owner's" in out["error"]
    monkeypatch.delenv("JARVIS_AGENT_RUN")
    monkeypatch.delenv("JARVIS_RESEARCH_FORCE")
    from datetime import datetime, timezone
    from research import tools
    monkeypatch.setattr(tools, "_now", lambda: datetime(2026, 12, 24, 6, 0, tzinfo=timezone.utc))
    rc, out = call("run")
    assert rc == 2 and "market session" in out["error"]


def test_the_session_list_is_the_frozen_one():
    assert len(cadence.SESSIONS) == 31 and cadence.SESSIONS[0] == date(2026, 11, 6) and cadence.SESSIONS[-1] == date(2026, 12, 23)
    assert not {date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 10), date(2026, 11, 16), date(2026, 11, 24)} & set(cadence.SESSIONS)
    assert sum(d >= date(2026, 11, 17) for d in cadence.SESSIONS) == 26 and all(d.weekday() < 5 for d in cadence.SESSIONS)
