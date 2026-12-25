"""SCRUM-318: a lake read whose listed segment file is compacted away before DuckDB opens it lists the folder again and retries.

On 12 Dec 2026 the expired-options backfill compacted BANKNIFTY's August 2025 bar folders (seg-*.parquet merged into bars.parquet, then
deleted) while the signal backfill was reading them, and the month failed with a missing file."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from data_layer import tick_store
from signals import lakeio

DAY = date(2025, 8, 4)


def _bars(minutes: range, close: float) -> pd.DataFrame:
    ts = pd.Timestamp("2025-08-04 03:45") + pd.to_timedelta(list(minutes), unit="min")
    return pd.DataFrame({"ts": ts, "symbol": "NIFTYBANK", "open": close, "high": close, "low": close, "close": close,
                         "volume": 0, "oi": pd.array([None] * len(ts), dtype="Int64")})


def _lake(tmp_path: Path) -> Path:
    folder = tmp_path / "bars" / "interval=1m" / f"date={DAY}"
    folder.mkdir(parents=True)
    _bars(range(0, 10), 100.0).to_parquet(folder / "bars.parquet", index=False)
    _bars(range(5, 15), 101.0).to_parquet(folder / "seg-000000000000001-1.parquet", index=False)     # overlaps minutes 5-9
    return tmp_path


def _read(lake: Path) -> pd.DataFrame:
    return lakeio.read_bars(lake, DAY, DAY, "symbol = ?", ["NIFTYBANK"])


def test_a_segment_compacted_between_listing_and_read_is_read_from_the_merged_file(tmp_path, monkeypatch, caplog):
    lake = _lake(tmp_path)
    real = lakeio._day_files
    calls = {"n": 0}

    def stale_listing(base, d0, d1, skip=()):
        out = real(base, d0, d1)
        if base.parent.name == "bars" and calls["n"] == 0:
            calls["n"] += 1
            tick_store.compact_day("1m", DAY, lake)      # the other writer runs between our listing and our read
        return out

    monkeypatch.setattr(lakeio, "_day_files", stale_listing)
    got = _read(lake)
    assert not list((lake / "bars" / "interval=1m" / f"date={DAY}").glob("seg-*"))      # the segment really vanished
    monkeypatch.setattr(lakeio, "_day_files", real)
    want = _read(lake)
    pd.testing.assert_frame_equal(got.reset_index(drop=True), want.reset_index(drop=True))
    assert len(got) == 15 and not got.duplicated(["symbol", "ts"]).any()
    assert "vanished before the read" in caplog.text and "seg-000000000000001-1.parquet" in caplog.text


def test_a_file_missing_on_every_listing_is_raised_after_the_last_attempt(tmp_path, monkeypatch):
    lake = _lake(tmp_path)
    calls = {"n": 0}

    def always_gone(base, d0, d1, skip=()):
        calls["n"] += 1
        return [str(base / f"date={DAY}" / "seg-gone.parquet")] if base.parent.name == "bars" else []

    monkeypatch.setattr(lakeio, "_day_files", always_gone)
    with pytest.raises(duckdb.IOException):
        _read(lake)
    assert calls["n"] == 2 * lakeio.READ_ATTEMPTS           # two listings (vendor bars, our bars) per attempt


def test_a_read_error_with_every_file_present_is_not_retried(tmp_path, monkeypatch):
    lake = _lake(tmp_path)
    (lake / "bars" / "interval=1m" / f"date={DAY}" / "bars.parquet").write_bytes(b"not a parquet file")
    real = lakeio._day_files
    calls = {"n": 0}

    def counting(base, d0, d1, skip=()):
        calls["n"] += 1
        return real(base, d0, d1)

    monkeypatch.setattr(lakeio, "_day_files", counting)
    with pytest.raises(duckdb.Error):
        _read(lake)
    assert calls["n"] == 2                                   # one attempt only


def test_ticks_and_option_minutes_retry_the_same_way(tmp_path, monkeypatch):
    folder = tmp_path / "ticks" / "segment=fo" / f"date={DAY}"
    folder.mkdir(parents=True)
    ticks = pd.DataFrame({"ts": pd.to_datetime(["2025-08-04 03:45:01", "2025-08-04 03:45:30"]), "symbol": "BANKNIFTY_55000_CE_X",
                          "ltp": [10.0, 11.0], "vol_today": [100, 150]})
    ticks.to_parquet(folder / "ticks.parquet", index=False)
    gone = str(folder / "seg-gone.parquet")
    real = lakeio._day_files
    calls = {"n": 0}

    def once_stale(base, d0, d1, skip=()):
        out = real(base, d0, d1)
        if base.name == "segment=fo":
            calls["n"] += 1
            if calls["n"] in (1, 3):                         # the first listing of each reader names a file already compacted away
                out = out + [gone]
        return out

    monkeypatch.setattr(lakeio, "_day_files", once_stale)
    t = lakeio.read_ticks(tmp_path, DAY, DAY, "symbol = ?", ["BANKNIFTY_55000_CE_X"])
    assert len(t) == 2
    m = lakeio.read_option_minutes(tmp_path, DAY, ["BANKNIFTY_55000_CE_X"])
    assert len(m) == 1 and m["close"].iloc[0] == 11.0
    assert calls["n"] == 4
