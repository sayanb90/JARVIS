"""The signal runner end to end on a lake-shaped directory (SCRUM-146, 173): reader, two passes, store, trial log, IV gate."""

from datetime import date, timedelta
from pathlib import Path

import pytest

from signals.__main__ import main, run, validate_iv
from signals.framework import read_output, read_trials, specs
from signals.lakeio import load_raw
from tests.signals_helpers import write_fake_lake


@pytest.fixture(scope="module")
def lake(tmp_path_factory):
    d = tmp_path_factory.mktemp("lake")
    write_fake_lake(d)
    return d


def test_reader(lake):
    raw = load_raw(lake, "NIFTY", date(2026, 3, 1), date(2026, 3, 31), option_from=date(2026, 3, 20))
    assert len(raw["index_1m"]) and len(raw["vix_1m"]) and len(raw["fut_1m"]) and len(raw["opt_1m"])
    assert raw["opt_1m"]["ts"].min().date() >= date(2026, 3, 20)
    assert len(raw["ticks_fo"]) and len(raw["contracts"]) and len(raw["participant"])
    assert raw["opt_1m"]["symbol"].str.match(r"^NIFTY_\d").all()


def test_run_writes_every_signal(lake, tmp_path):
    stats = run(lake, tmp_path, "NIFTY", date(2026, 3, 1), date(2026, 3, 31), log=lambda *a: None)
    assert set(stats) == {s.id for s in specs()}
    assert len(read_output(tmp_path, "vrp", "NIFTY")) > 0
    assert len(read_output(tmp_path, "gex", "NIFTY")) > 0
    assert len(read_output(tmp_path, "buy_permission", "NIFTY")) > 0
    assert (tmp_path / "derived" / "atm").is_dir() and (tmp_path / "derived" / "option_chain").is_dir()
    assert len(read_trials(tmp_path)) == len(specs())


def test_the_history_backfill_runs_on_a_lake_whose_oi_has_missing_minutes(tmp_path_factory):
    """SCRUM-269: on the VPS the option candles' OI is a BIGINT with NULLs, DuckDB gives pandas Int64, and from 2024-09 (the first month
    with option candles) every history month failed in manipulation_flag with TypeError on int(NA).  The synthetic lake had float OI."""
    import numpy as np
    from signals.backfill_job import _run_history
    lake = tmp_path_factory.mktemp("lake_nullable_oi")
    write_fake_lake(lake, nullable_oi=True)
    raw = load_raw(lake, "NIFTY", date(2026, 3, 1), date(2026, 3, 31), ticks=False)
    assert raw["opt_1m"]["oi"].dtype == np.float64 and raw["opt_1m"]["oi"].isna().any()
    root = tmp_path_factory.mktemp("store_nullable_oi")
    stats = _run_history(lake, root, "NIFTY", date(2026, 3, 1), date(2026, 3, 31))
    assert stats["manipulation_flag"] > 0 and stats["option_positioning_hourly"] > 0 and stats["gex"] > 0
    assert read_output(root, "manipulation_flag", "NIFTY")["n_conditions"].notna().all()


def test_a_short_run_reads_the_betas_of_earlier_sessions_from_the_store(lake, tmp_path):
    """SCRUM-413: residual_iv looks back over 20 sessions and a run loads 3 days before its first one, so the older betas come from the store."""
    import pandas as pd
    from signals.__main__ import CANDLE_LAYER, run_every_bucket
    quiet, day, ids = lambda *a: None, date(2026, 3, 31), ["residual_iv"]
    whole, short, empty = tmp_path / "whole", tmp_path / "short", tmp_path / "empty"
    run(lake, whole, "NIFTY", date(2026, 3, 1), day, ids=["spot_vol_beta", "residual_iv"], log=quiet)
    want = read_output(whole, "residual_iv", "NIFTY")
    want = want[want["date"] == day].reset_index(drop=True)
    assert len(want) and want["beta_prev"].notna().all()
    run(lake, short, "NIFTY", date(2026, 3, 1), date(2026, 3, 30), ids=["spot_vol_beta"], log=quiet)
    run(lake, short, "NIFTY", day, day, ids=ids, log=quiet)
    pd.testing.assert_frame_equal(read_output(short, "residual_iv", "NIFTY"), want)
    assert run_every_bucket(lake, short, "NIFTY", day, day, ids=ids, log=quiet)["residual_iv"] > 100
    got = pd.read_parquet(next((short / "signals" / "residual_iv").glob(f"v*/{CANDLE_LAYER}/underlying=NIFTY/date={day}/part.parquet")))
    got = got[got["known_at"].isin(want["known_at"])]
    assert len(got) == len(want) and set(got["beta_prev"]) == set(want["beta_prev"])
    run(lake, empty, "NIFTY", day, day, ids=ids, log=quiet)                     # nothing stored yet: fewer than ten betas, no row
    assert read_output(empty, "residual_iv", "NIFTY").empty


def test_store_inside_lake_is_refused(lake):
    with pytest.raises(SystemExit):
        run(lake, lake / "store", "NIFTY", date(2026, 3, 1), date(2026, 3, 31), log=lambda *a: None)


def test_validate_iv(lake, tmp_path):
    res = validate_iv(lake, tmp_path, "NIFTY", date(2026, 3, 27), date(2026, 3, 31))
    assert res["pass"] and res["n"] > 1000
    assert any(Path(tmp_path, "reports").glob("iv_gate_NIFTY_*.json"))


def test_cli_list(capsys):
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "vrp" in out and "rr25" in out


def test_the_iv_gate_per_expiry_in_duckdb_equals_the_whole_session_in_pandas(lake, monkeypatch):
    """SCRUM-257: on 6 Dec 2026 one NIFTY session of ticks (~10 M rows) took the backfill past its 6 GB cap inside the gate.  The
    per-expiry version, with the ticks reduced to option-minutes in DuckDB, must give the same comparison rows as the whole session."""
    import pandas as pd
    import signals.__main__ as sm
    from signals import lakeio
    from signals.framework import Context
    from signals.options.validate import compare_iv
    days = sm.gate_days(lake, date(2026, 3, 1), date(2026, 3, 31), 3)
    assert days
    wholes = {d: compare_iv(Context("NIFTY", load_raw(lake, "NIFTY", d - timedelta(days=5), d, option_from=d))) for d in days}   # the old way
    cts = {d: load_raw(lake, "NIFTY", d, d, ticks=False, stocks=False)["contracts"].set_index("symbol") for d in days}
    reads = []
    real = lakeio.read_option_minutes
    monkeypatch.setattr(lakeio, "read_option_minutes", lambda lk, d, syms, con=None: reads.append((d, list(syms))) or real(lk, d, syms, con))
    monkeypatch.setattr(lakeio, "read_ticks", lambda *a, **k: pytest.fail("the gate must not load ticks into pandas"))
    keys = ["ts", "expiry", "strike", "cp"]
    for day in days:
        whole, ct = wholes[day], cts[day]
        reads.clear()
        new = sm.iv_rows_of_day(lake, "NIFTY", day)
        assert len(whole) > 100
        pd.testing.assert_frame_equal(new.sort_values(keys).reset_index(drop=True)[list(whole.columns)],
                                      whole.sort_values(keys).reset_index(drop=True), check_dtype=False)
        assert len(reads) > 1 and all(d == day for d, _ in reads)                                     # that session only, in pieces
        assert all(ct.loc[syms, "expiry"].nunique() == 1 for _, syms in reads)                         # one expiry per read


def test_the_duckdb_option_minutes_equal_chain_lives_pandas_rows(lake):
    """The rows read_option_minutes builds in DuckDB are the rows chain_live aggregates in pandas, value for value."""
    import pandas as pd
    from signals import lakeio
    from signals.framework import Context
    from signals.options import live
    day = date(2026, 3, 31)
    raw = load_raw(lake, "NIFTY", day, day, option_from=day)
    seen = {}
    real = live.chain_of_minutes
    live.chain_of_minutes = lambda ctx, agg: seen.setdefault("agg", agg) is None or real(ctx, agg)
    try:
        Context("NIFTY", raw).get("chain_live")
    finally:
        live.chain_of_minutes = real
    pandas_rows = seen["agg"].sort_values(["ts", "symbol"]).reset_index(drop=True)
    duck = lakeio.read_option_minutes(lake, day, sorted(pandas_rows["symbol"].unique()))
    assert len(pandas_rows) > 1000
    pd.testing.assert_frame_equal(duck.reset_index(drop=True), pandas_rows[list(duck.columns)], check_dtype=False)
