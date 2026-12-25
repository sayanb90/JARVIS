"""The option speed study (SCRUM-381): its trades and scores match hand counts, the verdict follows the agreed rule at every limit, a planted 1 s
advantage is found and noise is not, the width never shows the gains, and the result stays closed until the checks passed and 20 sessions are there."""

import json
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from analytics import black76
from backtester import testset
from research import cadence as cd, cadence_tape as tape, option_speed as sp
from research.__main__ import main
from research.cadence_tape import NS, Quotes, SessionData
from signals.engine.state import YEAR_NS
from signals.options.stream import MONTHS

MON = {i: m for m, i in MONTHS.items()}
MICRO, DEPTH, EDGE = (n for n, _ in sp.SIGNALS)


@pytest.fixture(autouse=True)
def research_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")
    monkeypatch.setenv("JARVIS_LAKE", str(tmp_path / "lake"))
    monkeypatch.delenv("JARVIS_AGENT_RUN", raising=False)


def fake_session(u: str, day: date, seed: int = 0) -> SessionData:
    """A front future on a random walk and a call and a put at 24000 priced off it, quotes every second; the signals are zeros."""
    rng = np.random.default_rng([seed, day.toordinal(), cd.UNDERLYINGS.index(u)])
    d0, n = pd.Timestamp(day).value, 375 * 60
    t = d0 + cd.OPEN + np.arange(n) * NS
    px = 24000 * np.exp(np.cumsum(rng.normal(0, 3e-5, n)))
    end = day + timedelta(days=5)
    tail = f"{end.day:02d}_{MON[end.month]}_{end.year % 100}"
    s = SessionData(u, day, True, [f"{u}_FUT_{tail}", f"{u}_24000_CE_{tail}", f"{u}_24000_PE_{tail}"], np.array([np.nan, 24000.0, 24000.0]),
                    np.array([False, True, False]), np.full(3, 65.0), t, px)
    years = (sp.expiry_ns(s.symbols[1]) - t) / YEAR_NS
    size = np.full(n, 650.0)
    s.quotes = [Quotes(t, px - 1, px + 1, size, size)]
    for call in (True, False):
        p = black76.price(np.full(n, call), px, np.full(n, 24000.0), years, np.full(n, 0.12), np.full(n, sp.RATE))
        s.quotes.append(Quotes(t, p - 0.1, p + 0.1, size, size))
    for c in tape.CADENCES:
        s.fut[c] = {}
        k = d0 + cd.OPEN + np.arange(1, n // c + 1) * c * NS
        s.opt[c] = {"code": np.repeat(np.arange(1, 3), len(k)), "known_at": np.tile(k, 2), "edge_row": np.ones(2 * len(k), dtype=bool),
                    **{x: np.zeros(2 * len(k)) for x in tape.OPT_COLUMNS}}
    return s


DAY = date(2026, 12, 24)
NEW = [d.date() for d in pd.bdate_range("2026-12-24", periods=45)]


@pytest.fixture(scope="module")
def one():
    return fake_session("NIFTY", DAY)


# ---------------------------------------------------------------------------------------------- one trade by hand
def test_the_delta_is_what_the_option_gains_per_point_of_the_future(one):
    at = np.array([cd.moments(one)[i] for i in (900, 100, 500)])
    got = sp.future_deltas(one, {1: [at[:2], at[1:]], 2: [at], 3: [at[:0]]})
    assert set(got) == {1, 2} and np.array_equal(got[1][0], np.sort(at))
    f = sp.mid(one.quotes[0], np.sort(at))
    years = (sp.expiry_ns(one.symbols[1]) - np.sort(at)) / YEAR_NS
    for k, call in ((1, True), (2, False)):
        px = lambda x: black76.price(np.full(3, call), x, np.full(3, 24000.0), years, np.full(3, 0.12), np.full(3, sp.RATE))
        assert got[k][1] == pytest.approx((px(f + 1) - px(f - 1)) / 2, abs=1e-3)
    assert (got[1][1] > 0.2).all() and (got[2][1] < -0.2).all()


def test_the_expiry_is_read_from_the_name():
    assert pd.Timestamp(sp.expiry_ns("NIFTY_25100_CE_29_DEC_26")) == pd.Timestamp("2026-12-29 10:00")


def test_a_score_counts_the_first_minute_in_full_and_takes_later_index_moves_out():
    n = 3 * 3600
    day = pd.Timestamp(DAY).value
    t = day + cd.FROM + np.arange(n) * NS
    fut = np.full(n, 24000.0)
    fut[30:] += 10                                                             # an index move inside the first minute ...
    fut[300:] += 50                                                            # ... and one after it
    opt = 100 + 0.5 * (fut - 24000)
    opt[400:] += 3                                                             # and something of the option's own
    q = lambda x, h: Quotes(t, x - h, x + h, np.full(n, 65.0), np.full(n, 65.0))
    s = SessionData("NIFTY", DAY, True, ["F", "A"], np.array([np.nan, 24000.0]), np.array([False, True]), np.full(2, 65.0), t, fut, quotes=[q(fut, 1), q(opt, 0.5)])
    got = sp.scores(s, 1, t[:1], 2, np.array([0.5]))
    assert got["ask"][0] == 100.5
    assert got["after_1_min"][0] == pytest.approx(1e4 * (105 - 100.5) / 100)
    assert got["score"][0] == pytest.approx(1e4 * (105 + 3 - 100.5) / 100)      # the 50 points after minute 1 are out, the 10 before are in
    assert got["after_10_min_index_left_in"][0] == pytest.approx(1e4 * (133 - 100.5) / 100)
    assert got["net_after_2_hours"][0] == pytest.approx(cd.net(s.quotes[1], "opt", 1, t[:1] + 2 * NS, t[:1] + 7202 * NS, 65.0)[0])
    late = sp.scores(s, 1, t[:1], 30, np.array([0.5]))
    assert late["ask"][0] == 105.5                                             # by hand: the move of second 30 is paid for


def test_each_speed_buys_once_a_block_when_the_signal_moves_into_its_fifth(one):
    start = pd.Timestamp(DAY).value + cd.FROM
    t = start + np.arange(-10, 3000) * NS
    v = np.zeros(len(t))
    at = lambda sec: sec + 10
    v[at(-5):at(20)] = 2                                                       # already in before the start: no entry
    for a, b in ((40, 45), (60, 70), (700, 710), (1290, 1400)):
        v[at(a):at(b)] = 2
    e, block = sp.entries(t, v, 1.0, one, 1)
    edge = 600 - 37                                                            # contract 1 starts its blocks 37 s earlier
    assert ((e - start) // NS).tolist() == [40, 700, 1290] and block.tolist() == [0, 1, 2] and 40 < edge < 700
    assert len(sp.entries(t, np.full(len(t), np.nan), 1.0, one, 1)[0]) == 0
    far = SessionData(**{**one.__dict__, "strike": np.array([np.nan, 30000.0, 24000.0])})
    assert len(sp.entries(t, v, 1.0, far, 1)[0]) == 0                          # more than 1 % from the index
    hole = np.r_[np.arange(0, 50), np.arange(400, 450)]
    assert len(sp.entries(start + hole * NS, np.full(100, 2.0), 1.0, one, 1)[0]) == 1       # one block: the value after a gap is new, but the block is used
    late = pd.Timestamp(DAY).value + sp.LAST + np.arange(1, 50) * NS
    assert len(sp.entries(late, np.full(49, 2.0), 1.0, one, 1)[0]) == 0


def test_blocks_both_speeds_use_give_the_entry_price_alone():
    a = {"id": np.array([1, 2, 5]), "ask": np.array([100.0, 100.0, 50.0]), "score": np.array([1.0, 2.0, 30.0])}
    b = {"id": np.array([1, 2, 7]), "ask": np.array([101.0, 100.0, 50.0]), "score": np.array([1.0, 2.0, -4.0])}
    got = sp._matched(a, b)
    assert got["entry_bp"] == pytest.approx(1e4 / 101 / 2) and (got["both"], got["only_faster"], got["only_slower"]) == (2, 1, 1)
    assert got["score_only_faster"] == 30 and got["score_only_slower"] == -4


def test_the_checks_two_speeds_give_the_same_numbers_as_all_four(one):
    days = NEW[:7]
    st = [sp.Study(), sp.Study((sp.FAST, sp.SLOW))]
    for i, d in enumerate(days):
        s = fake_session("NIFTY", d)
        for x in st:
            x.add(s, cd.random_values(1, s), i >= 5)
    a, b = st
    assert len(a.rows) == len(b.rows) == 2 and len(a.rows[0]["mean"]) == 2 * len(b.rows[0]["mean"])
    assert all(a.rows[1]["mean"][k] == pytest.approx(v, nan_ok=True) for k, v in b.rows[1]["mean"].items())
    assert min(b.rows[1]["trades"].values()) > 20
    with pytest.raises(cd.Refused, match="cut-offs"):
        sp.Study().add(one)


# ---------------------------------------------------------------------------------------------- the rule
def rows_of(gain, sessions=20, noise=4.0):
    rng = np.random.default_rng(0)
    out = []
    for u, name in enumerate(cd.UNDERLYINGS):
        for i in range(sessions):
            mean = {(n, d, c): dict.fromkeys(sp.MEASURES, float(rng.normal(0, noise) + (gain(u, i) if c == sp.FAST else 0))) for n, d in sp.QUESTIONS for c in sp.SPEEDS}
            out.append({"day": f"d{i:02d}", "underlying": name, "mean": mean, "trades": dict.fromkeys(mean, 9),
                        "matched": {(n, d, a, b): sp._matched(*[{"id": np.arange(3), "ask": np.ones(3), "score": np.ones(3)}] * 2) for n, d in sp.QUESTIONS for a, b in sp.PAIRS}})
    return out


def calls(gain, **k):
    lines = sp.judge(rows_of(gain, **k), draws=1000)
    assert len(lines) == 6
    return [sorted({x["verdict"][str(m)] for x in lines}) for m in sp.LIMITS]


def test_the_verdict_is_given_at_each_limit():
    ok, need, open_ = ["10 s is enough"], ["1 s is needed"], ["not settled"]
    assert calls(lambda u, i: 0.0) == [ok] * 4
    assert calls(lambda u, i: 35.0) == [need, need, ok, ok]
    assert calls(lambda u, i: 200.0) == [need] * 4
    assert calls(lambda u, i: -50.0) == [ok] * 4                                # 1 s is worse: 10 s is enough
    assert calls(lambda u, i: 100.0 if u else -10.0) == [open_, open_, ok, ok]   # one index only: 45 on average
    assert calls(lambda u, i: 80.0 if i > 9 else -5.0)[0] == open_                # one half only
    assert calls(lambda u, i: 0.0, noise=60.0)[0] == open_


def test_the_edges_of_the_rule():
    assert sp.verdict(1, 9.9, True, 10) == "10 s is enough"                     # above zero, but too small to matter
    assert sp.verdict(0.1, 10, True, 10) == "1 s is needed" and sp.verdict(0.1, 10, False, 10) == sp.verdict(-0.1, 10, True, 10) == "not settled"


def test_storage_follows_the_deciding_limit():
    line = lambda n, d, v: {"signal": n, "delay": d, "verdict": {"10": v, "100": "10 s is enough"}}
    lines = [line(MICRO, 2, "10 s is enough"), line(MICRO, 30, "10 s is enough"), line(DEPTH, 2, "10 s is enough"), line(DEPTH, 30, "1 s is needed"),
             line(EDGE, 2, "10 s is enough"), line(EDGE, 30, "not settled")]
    assert sp.storage(lines) == {MICRO: "can move to 10 s", DEPTH: "stays at 1 s", EDGE: "stays at 1 s; the owner decides"}
    assert set(sp.storage(lines, 100).values()) == {"can move to 10 s"}


def test_the_width_says_nothing_about_the_gains():
    a, b = sp.width(rows_of(lambda u, i: 0.0), draws=1000), sp.width(rows_of(lambda u, i: 300.0), draws=1000)
    assert a == b and set(a) == {"sessions", "half_width_bp", "answers_at"}
    assert a["answers_at"] == {"10": True, "20": True, "50": True, "100": True}
    assert sp.width(rows_of(lambda u, i: 0.0, noise=30.0), draws=1000)["answers_at"] == {"10": False, "20": False, "50": True, "100": True}


# ---------------------------------------------------------------------------------------------- the sessions
def test_a_session_with_holes_or_without_the_book_is_left_out(one):
    assert sp.gaps(one) == {"future": 0, "options": 0} and sp.unusable(one) is None
    cut = lambda q, m: Quotes(*(x[m * 60:] for x in (q.t, q.bid, q.ask, q.bid_qty, q.ask_qty)))
    less = lambda f, o: SessionData(**{**one.__dict__, "quotes": [cut(one.quotes[0], f), cut(one.quotes[1], o), cut(one.quotes[2], o + 5)]})
    assert sp.unusable(less(15, 15)) is None                                   # exactly 15 minutes are allowed
    assert "future 16, options 0" in sp.unusable(less(16, 0)) and "options 16" in sp.unusable(less(0, 16))
    assert "book" in sp.unusable(SessionData(**{**one.__dict__, "has_book": False}))


@pytest.fixture
def study(monkeypatch):
    """Made-up sessions behind the extract command; the calendar ends where `study["until"]` says."""
    st = {"until": NEW[19], "broken": {}, "read": []}
    monkeypatch.setattr(sp, "calendar", lambda lake, until=None: [d for d in NEW if d <= st["until"]])
    monkeypatch.setattr(sp, "HISTORY", cd.SESSIONS[-6:])

    def session(lake, u, d, **k):
        st["read"].append((u, d))
        if d in st["broken"]:
            raise FileNotFoundError(st["broken"][d])
        return fake_session(u, d)
    monkeypatch.setattr(tape, "session", session)
    monkeypatch.setattr(tape, "save", lambda s, f, stamp: (f.parent.mkdir(parents=True, exist_ok=True), f.write_text(stamp)))
    monkeypatch.setattr(tape, "stamp_of", lambda f: f.read_text())
    monkeypatch.setattr(tape, "load", lambda f: fake_session(f.stem.split("_")[0], date.fromisoformat(f.stem.split("_")[1])))
    monkeypatch.setattr("signals.lakeio.read_contracts", lambda *a: None)
    monkeypatch.setattr("signals.lakeio.read_rates", lambda *a: None)
    monkeypatch.setattr(cd, "DRAWS", 1000)
    st["extract"] = lambda: sp.extract("lake", cd.UNDERLYINGS, [*sp.HISTORY, *sp.calendar(None)], log=lambda m: None)
    return st


def test_a_day_without_ticks_is_left_out_for_both_indexes_and_tried_again(study):
    study["until"], study["broken"] = NEW[3], {NEW[1]: "no ticks"}
    got = study["extract"]()
    assert got["usable"] == 3 and got["left_out"] == {str(NEW[1]): "NIFTY: no ticks; BANKNIFTY: no ticks"} and got["missing"] == []
    study["read"].clear()
    study["broken"] = {}
    assert study["extract"]()["usable"] == 4 and study["read"] == [("NIFTY", NEW[1]), ("BANKNIFTY", NEW[1])]
    study["until"] = NEW[4]
    assert sp.sessions(None)["missing"] == [NEW[4]]


def test_the_first_look_takes_the_first_twenty_in_order(study):
    study["until"], study["broken"] = NEW[21], {NEW[2]: "no ticks"}
    with pytest.raises(cd.Refused, match="0 of 20 sessions are ready; not extracted yet"):
        sp._look(None, 20)
    study["extract"]()
    assert sp._look(None, 20) == [d for d in NEW[:21] if d != NEW[2]]
    cd.session_file("NIFTY", NEW[5]).unlink()
    with pytest.raises(cd.Refused, match=f"not extracted yet: {NEW[5]}"):
        sp._look(None, 20)


def test_the_result_opens_once_after_the_checks_on_twenty_sessions(study, tmp_path, monkeypatch):
    with pytest.raises(cd.Refused, match="the result stays closed: checks"):
        sp.run(None)
    doc = {n: {"passed": True, "code": sp.study_stamp()} for n in sp.CHECKS}
    sp._write("checks.json", {**doc, "engine": {"passed": True, "code": "older"}})
    with pytest.raises(cd.Refused, match="engine.*other code"):
        sp.run(None)
    sp._write("checks.json", doc)
    study["until"] = NEW[18]
    study["extract"]()
    with pytest.raises(cd.Refused, match="19 of 20"):
        sp.run(None)
    study["until"] = NEW[25]
    study["extract"]()
    monkeypatch.setattr(cd, "_changed", lambda s, change, col, k, c: (s.rows(c, col, k)[0], cd.random_values(5, s)("opt", col, k, c, *s.rows(c, col, k))))
    wide = {"sessions": 20, "half_width_bp": {"x": 40.0}, "answers_at": {"10": False}}
    with monkeypatch.context() as m:
        m.setattr(sp, "width", lambda rows: wide)
        with pytest.raises(cd.Refused, match="too noisy.*opens at 40: 26 of 40"):
            sp.run(None)
        study["until"] = NEW[-1]
        study["extract"]()
        m.setattr(sp, "judge", lambda rows: pytest.fail(f"{len(rows)} rows"))
        with pytest.raises(pytest.fail.Exception, match="80 rows"):             # both indexes, 40 sessions
            sp.run(None)
    monkeypatch.setattr(sp, "width", lambda rows: {**wide, "answers_at": {"10": True}})
    out = sp.run(None)
    doc = json.loads((tmp_path / "research" / "option_speed" / "result.json").read_text())
    assert doc["sessions"] == [str(d) for d in NEW[:20]] and len(doc["main"]) == 6 and set(doc["storage_at_each_limit"]) == {"10", "20", "50", "100"}
    assert set(out["storage"]) == {MICRO, DEPTH, EDGE} and doc["limits_bp"] == [10, 20, 50, 100] and doc["buying_only"]
    assert len(doc["shown"]["own"]) == 24 and {x["measure"] for x in doc["shown"]["other_comparisons"]} == set(sp.MEASURES)
    assert "run `option-speed extract` first" in doc["already_seen"]["not_shown"]                  # most old files are missing here, the result opens all the same
    assert "6 questions" in (tmp_path / "research" / "journal.md").read_text()
    with pytest.raises(cd.Refused, match="has been run"):
        sp.run(None)


def test_the_old_sessions_are_shown_without_a_verdict(study, monkeypatch):
    monkeypatch.setattr(sp, "_studies", lambda h, d, changes, log=None: (study.update(span=(h, d)), [rows_of(lambda u, i: 50.0, sessions=26)])[1])
    got = sp.already_seen()
    assert study["span"] == (cd.SESSIONS[:5], cd.SESSIONS[5:]) and "decides nothing" in got["note"]
    assert len(got["gains"]) == 6 and all(x["gain_bp"] > 40 and "verdict" not in x for x in got["gains"])


# ---------------------------------------------------------------------------------------------- the checks
def test_a_planted_advantage_is_found_and_a_small_one_and_noise_are_not(study):
    study["extract"]()
    got = sp.check_planted(None)
    assert got["found"] and got["others_called"] == [] and got["planted_gain_bp"] > 10 and got["passed"]
    assert sp._checks()["planted"] == "passed"


def test_random_signals_win_nothing_and_a_rehearsal_does_not_count(study, monkeypatch):
    study["extract"]()
    got = sp.check_random(None, runs=2)
    assert got["passed"] and got["runs_with_a_false_win"] == 0 and got["share_10_s_is_enough"]["100"] == 1.0 and sp._checks()["random"] == "passed"
    sp._write("checks.json", {})
    monkeypatch.setattr(sp, "_studies", lambda h, d, changes, *a, **k: (study.update(span=(h, d)), [rows_of(lambda u, i: 0.0) for _ in changes])[1])
    assert sp.check_random(None, runs=1, rehearse=True)["rehearsal"] and sp._checks()["random"] == "not run"
    assert study["span"] == (cd.SESSIONS[:-20], cd.SESSIONS[-20:]) and len(study["span"][0]) >= cd.MIN_BEFORE


def test_the_values_are_checked_against_the_stored_rows(tmp_path, monkeypatch):
    def session(u, d):
        s = fake_session(u, d)
        for col in ("micro_rel", "depth_imb", "buy_edge"):
            s.opt[1][col] = np.random.default_rng(1).normal(size=len(s.opt[1]["code"]))
        return s
    monkeypatch.setattr(sp, "_loaded", session)

    def store(d, wrong=None):
        s = session("NIFTY", d)
        o = s.opt[1]
        for sid, col in sp.SOURCES.values():
            f = tmp_path / "signals" / sid / "v3" / "intraday" / "bucket=1s" / "underlying=NIFTY" / f"date={d}" / "part.parquet"
            f.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame({"known_at": pd.to_datetime(o["known_at"]), "symbol": np.array(s.symbols, dtype=object)[o["code"]],
                          col: o[col] + (sid == wrong)}).to_parquet(f, index=False)
    for d in NEW[:3]:
        store(d)
    got = sp.check_values("stored", None, tmp_path, "NIFTY", NEW[:3])
    assert len(sp.SOURCES) == 3 and all(x["passed"] for x in got["sessions"].values()) and not got["passed"]            # BANKNIFTY is still to come
    store(NEW[0], wrong="fair_value_gap")
    bad = sp.check_values("stored", None, tmp_path, "NIFTY", NEW[:1])["sessions"][f"NIFTY {NEW[0]}"]
    assert not bad["passed"] and [k for k, v in bad["columns"].items() if not v["passed"]] == ["fair_value_gap.buy_edge (opt)"]
    before = sp._read("checks.json")
    with pytest.raises(cd.Refused, match="no rows of book_pressure, depth_features, fair_value_gap in its current version"):
        sp.check_values("stored", None, tmp_path, "NIFTY", NEW[5:6])
    assert sp._read("checks.json") == before                                   # nothing to compare is not a failed comparison


# ---------------------------------------------------------------------------------------------- the command
def test_the_calendar_starts_on_24_december_and_skips_holidays(tmp_path):
    from data_layer import market_calendar as mc
    mc.save([{"date": "2026-12-25", "holiday_type": "TRADING_HOLIDAY", "closed_exchanges": ["NSE"], "description": "Christmas"}], tmp_path)
    assert sp.calendar(tmp_path, date(2026, 12, 29)) == [date(2026, 12, 24), date(2026, 12, 28), date(2026, 12, 29)]
    assert len(sp.HISTORY) == 20 and max(sp.HISTORY) < sp.FIRST


def test_the_command_refuses_the_test_set_other_days_the_agent_and_the_session(capsys, monkeypatch):
    def call(*argv):
        rc = main(["option-speed", *argv])
        return rc, json.loads(capsys.readouterr().out)
    rc, out = call("status")
    assert rc == 0 and out["checks"] == dict.fromkeys(sp.CHECKS, "not run") and out["limits_bp"] == [10, 20, 50, 100] and out["result"] is None
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(testset.FILE))                # the repository's own sealed period
    rc, out = call("extract", "--days", "2026-07-01")
    assert rc == 2 and "sealed test set" in out["error"]
    rc, out = call("extract", "--days", "2026-11-16")
    assert rc == 2 and "not a session of the study" in out["error"]
    rc, out = call("check", "--what", "stored", "--underlying", "NIFTY", "--days", str(cd.SESSIONS[-1]))
    assert rc == 2 and "from 2026-12-24 on" in out["error"]
    rc, out = call("run")
    assert rc == 2 and "stays closed" in out["error"]
    monkeypatch.setenv("JARVIS_AGENT_RUN", "r1")
    assert call("run")[0] == 2
    monkeypatch.delenv("JARVIS_AGENT_RUN")
    monkeypatch.delenv("JARVIS_RESEARCH_FORCE")
    from research import tools
    monkeypatch.setattr(tools, "_now", lambda: datetime(2026, 12, 24, 6, 0, tzinfo=timezone.utc))
    rc, out = call("width")
    assert rc == 2 and "market session" in out["error"]
