"""Live registry strategies on the paper trader (SCRUM-243), on a synthetic day replayed tick by tick on a simulated clock: the paper trader's
entries and exits are the backtester's (the nightly parity check says so), an archived strategy is not run, market orders fill at the ask and
the bid, an option is never sold to open, and a restart in the middle of the session neither repeats nor loses a trade."""

import json

import pandas as pd
import pytest

from tests.unit.test_backtester import CE, CE_UP, DAYS, FUT, LOT, make_lake, make_signal, minutes
from tests.unit.test_research_agent import research_env  # noqa: F401  (the fixture)
from trading import live, parity, registry
from trading.execution import Order, PaperExecution
from trading.risk import Limits, RiskGate

pytestmark = pytest.mark.usefixtures("research_env")
DAY = DAYS[0]
S = 10**9
INDEX = "NSE_INDEX:Nifty 50"
HALF = 0.05                                                               # half the quoted spread

FUT_CFG = {"name": "fut_trend", "underlying": "NIFTY", "instrument": {"kind": "future", "side": "buy"},
           "entry": {"all": [{"signal": "trend", "column": "z", "op": ">", "value": 1.0}], "window": ["09:15", "15:00"], "max_trades_per_day": 3},
           "exit": {"any": [{"signal": "trend", "column": "z", "op": "<", "value": -1.0}], "stop_loss_pct": 0.001, "flat_at": "15:15"},
           "fills": {"half_spread_fut_bps": 0.0, "half_spread_opt_pct": 0.0}}
OPT_CFG = {"name": "call_hold", "underlying": "NIFTY", "instrument": {"kind": "option", "side": "buy", "right": "CE", "strike": "atm"},
           "entry": {"all": [{"signal": "trend", "column": "z", "op": ">", "value": 1.0}], "window": ["09:15", "15:00"], "max_trades_per_day": 2},
           "exit": {"stop_loss_pct": 0.3, "max_hold_minutes": 12, "flat_at": "15:15"},
           "fills": {"half_spread_fut_bps": 0.0, "half_spread_opt_pct": 0.0}}
SIGNAL = {30: 2.0, 90: -2.0, 200: 2.0, 260: -2.0}


def world(tmp_path):
    make_lake(tmp_path / "lake", step=0.5)
    make_signal(tmp_path / "store", SIGNAL)
    return tmp_path / "lake", tmp_path / "store"


def register(cfg, status="live"):
    e = registry.add(cfg, "test")
    if status == "live":
        registry.set_status(e["id"], "live", "test")
    return e["id"]


class Day:
    """The synthetic session as the bus would bring it: per minute the bar's open, low, high and close as ticks (a quote HALF either side),
    and each final signal row once its known_at has passed."""

    def __init__(self, lake, store):
        bars = pd.read_parquet(lake / "bars" / "interval=1m" / f"date={DAY}" / "bars.parquet")
        self.bars = {s: g.set_index("ts") for s, g in bars.groupby("symbol")}
        sig = pd.read_parquet(store / "signals" / "trend" / "v1" / "underlying=NIFTY" / f"date={DAY}" / "part.parquet")
        self.sig = sig.sort_values("known_at").reset_index(drop=True)
        self.sent = 0

    def ticks(self, desk, ts, field, t_ns):
        rows = []
        for sym in (INDEX, FUT, CE, CE_UP):
            b = self.bars[sym]
            if ts in b.index:
                px = float(b.loc[ts, field])
                rows.append([sym, px, px - HALF, px + HALF, t_ns])
        desk.on_tick_rows(["symbol", "ltp", "bid", "ask", "fts"], rows, t_ns)

    def signals(self, desk, upto_ns):
        rows = []
        while self.sent < len(self.sig) and self.sig["known_at"].iloc[self.sent].value <= upto_ns:
            r = self.sig.iloc[self.sent]
            rows.append(["trend", float(r["z"]), r["ts"].value, r["known_at"].value])
            self.sent += 1
        if rows:
            desk.on_signal_rows({"pub": "signals-NIFTY", "cols": ["signal", "z", "ts", "known_at"], "rows": rows}, upto_ns)


def make_desk(lake, store, clock):
    strats, bad = live.load("NIFTY", DAY, lake)
    ex = PaperExecution(risk=RiskGate(live.limits_from_constraints({}), kill_file=lake / "NO-KILL"), delay_ms=250, day=DAY)
    desk = live.Desk(["NIFTY"], DAY, strats, ex, lake.parent / "logs", skipped=bad, clock=clock)
    desk.start(clock())
    return desk


def replay(lake, store, kill_after=(), kill_before_fill=()):
    """The whole session; at each minute in `kill_after` the process dies (everything in memory is lost) at the end of the minute, in
    `kill_before_fill` right after the minute's decisions are sent and before they fill; a new one starts from the ledgers.  Returns the last
    desk."""
    day = Day(lake, store)
    now = {"t": minutes(DAY)[0].value - 30 * S}
    clock = lambda: now["t"]                                                       # noqa: E731
    desk = make_desk(lake, store, clock)
    for k, ts in enumerate(minutes(DAY)):
        m = ts.value
        for t, field in ((m, "open"),):
            now["t"] = t
            day.ticks(desk, ts, field, t)
        now["t"] = m
        day.signals(desk, m)
        now["t"] = m + 2 * S + 1
        desk.on_clock(now["t"])                                                    # decides the minute that closed at m
        if k in kill_before_fill:
            now["t"] += 100_000_000
            desk = make_desk(lake, store, clock)
        now["t"] = m + 2 * S + 300_000_000
        desk.poll(now["t"])
        for off, field in ((10, "low"), (20, "high"), (50, "close")):
            now["t"] = m + off * S
            day.ticks(desk, ts, field, now["t"])
            now["t"] += 300_000_000
            desk.poll(now["t"])
        if k in kill_after:
            now["t"] = m + 55 * S
            desk = make_desk(lake, store, clock)                                   # a new process: memory gone, ledgers kept
    desk.close()
    return desk


def ledger_trades(sid):
    return [{k: e[k] for k in ("symbol", "direction", "lots", "decided_at", "entry_price", "exit_decided_at", "exit_price", "exit_reason", "net")}
            for e in live.trades(sid, DAY)]


def test_live_strategies_trade_as_the_backtester_and_an_archived_one_is_not_run(tmp_path):
    lake, store = world(tmp_path)
    fut, opt = register(FUT_CFG), register(OPT_CFG)
    arch = register({**FUT_CFG, "name": "archived_one", "entry": {**FUT_CFG["entry"], "max_trades_per_day": 1}}, status="archived")
    desk = replay(lake, store)
    assert {s.id for s in desk.strats} == {fut, opt}
    assert not live.Ledger(arch, DAY).path.exists()
    ft, ot = live.trades(fut, DAY), live.trades(opt, DAY)
    assert [t["exit_reason"] for t in ft] == ["exit signal", "exit signal"] and [t["exit_reason"] for t in ot] == ["time stop", "time stop"]
    assert [t["symbol"] for t in ot] == [CE, CE_UP] and ft[0]["symbol"] == FUT         # the option: the strike at the money when decided
    assert all(t["lots"] >= 1 for t in ft + ot)
    out = parity.run(DAY, lake, store, tmp_path / "logs")
    assert out["strategies"] == 2 and out["mismatched"] == [], json.dumps(out, default=str)[:3000]
    for r in out["results"]:
        assert r["paper_trades"] == r["backtest_trades"] == 2
        assert all(t["match"] and t["entry"]["diff_bps"] is not None for t in r["trades"])
    assert (tmp_path / "logs" / f"paper-parity-{DAY}.json").exists()
    assert parity.health_line(tmp_path / "logs", DAY)[0] == "PASS"


def test_market_orders_fill_at_the_ask_and_the_bid(tmp_path):
    lake, store = world(tmp_path)
    fut = register(FUT_CFG)
    replay(lake, store)
    bars = pd.read_parquet(lake / "bars" / "interval=1m" / f"date={DAY}" / "bars.parquet")
    f = bars[bars["symbol"] == FUT].set_index("ts")
    t = live.trades(fut, DAY)[0]
    entry_bar = pd.Timestamp(t["entry_at"]).floor("min")
    exit_bar = pd.Timestamp(t["exit_at"]).floor("min")
    assert t["entry_price"] == pytest.approx(f.loc[entry_bar, "open"] + HALF)        # bought at the ask
    assert t["exit_price"] == pytest.approx(f.loc[exit_bar, "open"] - HALF)          # sold at the bid
    fills = [e for e in live.Ledger(fut, DAY).read() if e["event"] == "fill"]
    assert [e["side"] for e in fills] == [1, -1, 1, -1]


@pytest.mark.parametrize("kill_after, kill_before_fill", [((45,), ()), ((31,), ()), ((32, 120, 205), ()), ((), (31,)), ((), (91, 201))])
def test_a_restart_mid_session_neither_repeats_nor_loses_a_trade(tmp_path, kill_after, kill_before_fill):
    lake, store = world(tmp_path / "once")
    fut, opt = register(FUT_CFG), register(OPT_CFG)
    replay(lake, store)
    want = {sid: ledger_trades(sid) for sid in (fut, opt)}
    import os
    os.environ["JARVIS_RESEARCH_DIR"] = str(tmp_path / "restarted" / "research")
    lake2, store2 = world(tmp_path / "restarted")
    assert register(FUT_CFG) == fut and register(OPT_CFG) == opt
    replay(lake2, store2, kill_after=kill_after, kill_before_fill=kill_before_fill)
    for sid in (fut, opt):
        got = ledger_trades(sid)
        assert [(t["decided_at"], t["exit_decided_at"] is not None, t["exit_reason"], t["direction"]) for t in got] == \
            [(t["decided_at"], t["exit_decided_at"] is not None, t["exit_reason"], t["direction"]) for t in want[sid]], sid
        if not kill_before_fill:                     # an order sent again fills at the first quote the new process sees: same trade, other price
            assert [t["net"] for t in got] == pytest.approx([t["net"] for t in want[sid]], abs=1e-6)
        starts = [e for e in live.Ledger(sid, DAY).read() if e["event"] == "start"]
        assert len(starts) == 1 + len(kill_after) + len(kill_before_fill) and starts[1]["resumed"]
        resent = [e for e in live.Ledger(sid, DAY).read() if e["event"] == "cancelled"]
        assert all("sent again" in e["why"] for e in resent)


def test_an_option_is_never_sold_to_open_whoever_sends_it(tmp_path):
    ex = PaperExecution(risk=RiskGate(Limits(), kill_file=tmp_path / "K"), delay_ms=0, day=DAY)
    t0 = minutes(DAY)[30].value
    ex.on_quote(CE, 99.0, 101.0, t0)
    with pytest.raises(RuntimeError, match="option selling"):
        ex.submit(Order(CE, -1, 1, LOT, kind="opt"), t0)
    with pytest.raises(RuntimeError, match="option selling"):
        ex.submit(Order(CE, -1, 1, LOT, kind="fut"), t0)                            # the symbol says option, whatever the order says
    ex.submit(Order(CE, +1, 1, LOT, kind="opt"), t0)
    ex.poll(t0 + S)
    ex.submit(Order(CE, -1, 1, LOT, kind="opt"), t0 + 2 * S)                        # selling what is held, to close: allowed
    with pytest.raises(RuntimeError, match="option selling"):
        ex.submit(Order(CE, -1, 1, LOT, kind="opt"), t0 + 3 * S)                    # ... but not beyond it (the close is still pending)
    ex.submit(Order(FUT, -1, 1, LOT, kind="fut"), t0 + 4 * S)                       # a future may be sold


def test_no_live_strategy_runs_and_places_nothing(tmp_path):
    lake, store = world(tmp_path)
    register(FUT_CFG, status="archived")
    desk = replay(lake, store)
    assert desk.strats == [] and desk.ex.fills == [] and "no live strategies" in desk.status_line()


def test_a_provisional_row_never_decides(tmp_path):
    lake, store = world(tmp_path)
    register(FUT_CFG)
    strats, _ = live.load("NIFTY", DAY, lake)
    ex = PaperExecution(risk=RiskGate(Limits(), kill_file=tmp_path / "K"), delay_ms=0, day=DAY)
    desk = live.Desk(["NIFTY"], DAY, strats, ex, tmp_path / "logs", clock=lambda: 0)
    t = minutes(DAY)[40].value
    desk.on_signal_rows({"pub": "signals-NIFTY", "cols": ["signal", "z", "known_at"], "rows": [["trend", 5.0, t - S]]}, t, topic="provisional")
    assert strats[0].book.row(t) == {}
    desk.on_signal_rows({"pub": "signals-NIFTY", "cols": ["signal", "z", "known_at"], "rows": [["trend", 5.0, t - S]]}, t)
    assert strats[0].book.row(t) == {"trend.z": 5.0}
    assert strats[0].book.row(t - 2 * S) == {}                                     # not known before its known_at
    assert strats[0].book.row(t + 16 * 60 * S) == {}                               # stale after 15 minutes


def test_the_paper_process_has_no_real_order_path_and_no_retired_strategy():
    import inspect
    from trading import paper
    src = inspect.getsource(paper) + inspect.getsource(live) + inspect.getsource(parity)
    assert "UpstoxExecution" not in src and "JARVIS_LIVE_ORDERS" not in src.replace("nothing here reads JARVIS_LIVE_ORDERS", "")
    assert "VrpSkewGate(" not in inspect.getsource(paper.run)
