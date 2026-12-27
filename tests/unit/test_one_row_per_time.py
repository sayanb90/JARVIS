"""A signal with several rows at one time is read as one value with a stated meaning, never as whichever row came last."""

from datetime import date

import pandas as pd
import pytest

import signals.catalogue  # noqa: F401 -- registers every signal
from backtester import data
from backtester.data import day_columns, one_row_per_time, read_day, read_signal
from research import evidence, screen
from signals.framework import Context, output_dir, specs, write_output
from signals.synthetic import make_raw
from tests.unit.test_screen import put

D = date(2026, 12, 1)
T = pd.Timestamp("2026-12-01 04:00")


def store(tmp_path, sid, rows):
    df = pd.DataFrame(rows).assign(underlying="NIFTY")
    folder = tmp_path / "signals" / sid / "v1" / "underlying=NIFTY" / f"date={D}"
    put(folder, df)
    return folder / "part.parquet"


@pytest.fixture(scope="module")
def outputs(tmp_path_factory):
    """Every registered signal on the synthetic market, written the way the store holds it."""
    root = tmp_path_factory.mktemp("store")
    ctx = Context("NIFTY", make_raw())
    for s in specs():
        write_output(root, s, ctx.compute(s.id))
    return root


def test_every_registered_signal_is_read_at_one_row_per_time(outputs):
    """A new signal with several rows at one time and no symbol fails here until its reading is defined."""
    seen, several = 0, []
    for s in specs():
        files = sorted(output_dir(outputs, s, "NIFTY", D).parent.glob("date=*/part.parquet"))
        for f in files[-3:]:
            df = read_day(f)
            if "symbol" in df.columns and df["symbol"].notna().any():
                continue                                                       # reduced to the front future, or the median, by the reader
            seen += 1
            if df[data._time_key(df)].duplicated().any():
                several.append(s.id)
    assert seen > 50 and not several


def test_the_reading_table_names_the_signals_it_changes(outputs):
    """READING (what makes the caches start again) lists every signal of the synthetic market whose rows are reduced, participants apart."""
    changed = set()
    for s in specs():
        for f in sorted(output_dir(outputs, s, "NIFTY", D).parent.glob("date=*/part.parquet"))[-3:]:
            raw = pd.read_parquet(f)
            if data.PARTICIPANT not in raw.columns and len(read_day(f)) < len(raw):
                changed.add(s.id)
    assert changed and changed <= set(data.READING)


def test_contracts_of_one_time_are_read_as_their_median_in_any_order(tmp_path):
    rows = [{"known_at": T, "date": D, "expiry": "2026-12-08", "strike": 24000.0 + 100 * i, "cp": "C", "amihud": x}
            for i, x in enumerate([1.0, 9.0, 2.0])]
    for i, order in enumerate((rows, rows[::-1])):
        store(tmp_path / str(i), "amihud", order)
        assert read_signal(tmp_path / str(i), "amihud", "NIFTY", D, D, "amihud")["value"].tolist() == [2.0]
        assert screen.read_all(tmp_path / str(i), "amihud", "NIFTY", D, D)["amihud"].tolist() == [2.0]


def test_each_moneyness_group_has_its_own_column_and_the_bare_one_is_refused(tmp_path):
    f = store(tmp_path, "option_volume", [{"known_at": T, "date": D, "group": g, "rel_volume": x} for g, x in (("atm", 1.5), ("otm_put_side", 3.0))])
    assert {"rel_volume_atm", "rel_volume_otm_put_side"} == set(day_columns(f))
    assert read_signal(tmp_path, "option_volume", "NIFTY", D, D, "rel_volume_atm")["value"].tolist() == [1.5]
    assert not len(read_signal(tmp_path, "option_volume", "NIFTY", D, D, "rel_volume"))


def test_overnight_and_intraday_returns_are_not_one_series(tmp_path):
    rows = [{"known_at": T + pd.Timedelta(hours=h), "date": D, "leg": leg, "expiry": "2026-12-08", "strike": k, "cp": "C", "ret": x}
            for h, leg, k, x in ((0, "overnight", 1.0, 0.1), (0, "overnight", 2.0, 0.3), (6, "intraday", 1.0, -0.2), (6, "intraday", 2.0, -0.4))]
    f = store(tmp_path, "day_night_returns", rows)
    df = read_day(f).sort_values("known_at")
    assert len(df) == 2
    assert df["ret_overnight"].iloc[0] == pytest.approx(0.2) and pd.isna(df["ret_overnight"].iloc[1])
    assert pd.isna(df["ret_intraday"].iloc[0]) and df["ret_intraday"].iloc[1] == pytest.approx(-0.3)


def legs_store(tmp_path, days):
    for d, overnight, intraday in days:
        rows = [{"known_at": pd.Timestamp(d) + t, "date": date.fromisoformat(d), "leg": leg, "expiry": "2026-12-15", "strike": k, "cp": "C", "ret": x}
                for leg, t, x in (("overnight", pd.Timedelta("03:47:00"), overnight), ("intraday", pd.Timedelta("10:00:00"), intraday)) if x is not None
                for k in (1.0, 2.0)]
        put(tmp_path / "signals" / "day_night_returns" / "v1" / "underlying=NIFTY" / f"date={d}", pd.DataFrame(rows).assign(underlying="NIFTY"))


def seen(store, at):
    """(overnight, intraday) as read at one moment by the screen, checked against the backtester's reader."""
    grid = pd.Series([pd.Timestamp(at)])
    d = grid[0].date()
    a = {c: v[0] for c, v in screen.signal_values(store, "day_night_returns", "NIFTY", d, d, grid).items()}
    for c in ("ret_overnight", "ret_intraday"):
        b = data.signal_panel(store, "NIFTY", d, d, [("day_night_returns", c)], grid)[f"day_night_returns.{c}"][0]
        assert a[c] == b or (pd.isna(a[c]) and pd.isna(b))
    return a["ret_overnight"], a["ret_intraday"]


def test_the_intraday_return_is_still_there_the_next_day_and_not_before_it_is_known(tmp_path):
    legs_store(tmp_path, [("2026-12-01", 0.1, -0.1), ("2026-12-02", 0.2, -0.2)])
    assert seen(tmp_path, "2026-12-02 03:46") == (0.1, -0.1)                       # before the open: both of the day before
    assert seen(tmp_path, "2026-12-02 06:00") == (0.2, -0.1)                       # in the session: this night's, and the last whole day's
    assert seen(tmp_path, "2026-12-02 09:59") == (0.2, -0.1)
    assert seen(tmp_path, "2026-12-02 10:00") == (0.2, -0.2)


def test_a_missing_leg_or_session_passes_no_older_value_on(tmp_path):
    legs_store(tmp_path, [("2026-12-01", 0.1, -0.1), ("2026-12-02", 0.2, None), ("2026-12-03", 0.3, -0.3), ("2026-12-10", 0.4, -0.4)])
    o, i = seen(tmp_path, "2026-12-03 06:00")
    assert o == 0.3 and pd.isna(i)                                                 # 2 December has no intraday return: not the one of the 1st
    o, i = seen(tmp_path, "2026-12-10 06:00")
    assert o == 0.4 and pd.isna(i)                                                 # the row before is a week old


def test_a_column_that_only_ends_like_a_leg_is_left_alone():
    assert data.leg_columns(["vrp_intraday", "vrp", "ret_overnight", "ret_intraday"]) == ["ret_overnight", "ret_intraday"]
    assert data.leg_columns(["vrp_intraday", "mibor_overnight"]) == []


def test_a_row_per_expiry_is_read_at_the_nearest_one_and_snapshots_at_the_newest(tmp_path):
    f = store(tmp_path, "rr25", [{"known_at": T, "expiry": e, "rr25": x} for e, x in (("2026-12-15", 2.0), ("2026-12-08", 1.0), ("2026-12-22", 3.0))])
    assert read_day(f)["rr25"].tolist() == [1.0]
    f = store(tmp_path, "implied_move_outcome", [{"known_at": T, "date": d, "snap": s, "expiry": "2026-12-01", "realised_move": x}
                                                 for d, s, x in (("2026-12-01", "09:20", 2.0), ("2026-11-30", "15:15", 1.0), ("2026-12-01", "12:00", 3.0))])
    assert read_day(f)["realised_move"].tolist() == [3.0]


def test_columns_of_other_signals_in_a_shared_live_layer_do_not_matter():
    """The live layers hold every signal's columns: an empty strike, group or leg is not this signal's."""
    df = pd.DataFrame({"known_at": [T, T + pd.Timedelta(minutes=1)], "strike": None, "cp": None, "group": None, "leg": None, "v": [1.0, 2.0], "ok": [True, False]})
    assert one_row_per_time(df) is df


def test_cached_scores_of_the_old_reading_are_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "_cache", lambda u: tmp_path)
    row = {"horizon": "15m", "day": D}
    pd.DataFrame([{"key": "amihud.amihud", "ic": 0.9, **row}]).to_parquet(tmp_path / "signal=amihud.parquet")
    pd.DataFrame([{"key": "amihud.amihud", "ic": 0.1, **row}]).to_parquet(evidence._signal_file(tmp_path, "amihud"))
    pd.DataFrame([{"key": "vrp.vrp", "ic": 0.2, **row}]).to_parquet(evidence._signal_file(tmp_path, "vrp"))
    ics, _ = evidence.sessions("NIFTY", D)
    assert sorted(ics["ic"]) == [0.1, 0.2]
