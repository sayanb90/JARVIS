"""The signal quality audit (SCRUM-356): each kind of unfit column is named, and a sound one is not."""

import json

import numpy as np
import pandas as pd
import pytest

from research import screen
from research.__main__ import main
from tests.unit.test_backtester import minutes
from tests.unit.test_screen import DAYS, put, world  # noqa: F401  (the synthetic lake fixture)


@pytest.fixture
def audited(world, tmp_path, monkeypatch, capsys):  # noqa: F811
    lake, _ = world
    rng = np.random.default_rng(1)
    px, _ = screen._index_minutes(lake, "NIFTY", DAYS[0], DAYS[-1])
    for i, d in enumerate(DAYS):
        ts = minutes(d)
        n = len(ts)
        good = rng.normal(size=n)
        spiky, inf, gaps = rng.normal(size=n), rng.normal(size=n), rng.normal(size=n)
        spiky[7] = 1e4 if i % 10 == 0 else spiky[7]
        inf[0] = np.inf if i == 3 else inf[0]
        gaps[60:] = np.nan
        put(tmp_path / "signals" / "s" / "v1" / "underlying=NIFTY" / f"date={d}", pd.DataFrame({
            "ts": ts, "known_at": ts + pd.Timedelta(minutes=1), "good": good, "twin": -3 * good + 0.01 * rng.normal(size=n), "spiky": spiky,
            "inf": inf, "gaps": gaps, "flat": 1.0, "drift": rng.normal(size=n) + 0.4 * i, "clock": np.arange(n) + rng.normal(size=n),
            "price": px.loc[px["day"] == d, "close"].to_numpy() + rng.normal(size=n)}))
    monkeypatch.setenv("JARVIS_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("JARVIS_RESEARCH_FORCE", "1")
    assert main(["quality", "--lake", str(lake), "--store", str(tmp_path), "--from", str(DAYS[0]), "--to", str(DAYS[-1])]) == 0
    return json.loads(capsys.readouterr().out)


def test_each_fault_is_named_and_a_sound_column_is_not(audited):
    got = {f: {k.split(".")[1] for k in v} for f, v in audited["flagged"].items()}
    assert got["infinite"] == {"inf"} and got["constant"] == {"flat"} and got["spikes"] == {"spiky"} and got["clock"] == {"clock"}
    assert got["gaps"] == {"gaps"} and "drift" in got["drifts"] and "price" in got["index_level"]
    assert audited["duplicates"] == [["s.good", "s.twin"]]
    assert not any("good" in v for v in got.values())
    assert audited["columns"] == 9 and audited["counts"]["duplicate"] == 2
    t = pd.read_parquet(f"{audited['folder']}/quality.parquet").set_index("key")
    assert t.loc["s.inf", "infinite_values"] == 1 and t.loc["s.gaps", "missing_share"] > 0.8 and t.loc["s.good", "flags"] == "duplicate"


def test_it_reads_no_outcome(monkeypatch, world, tmp_path):  # noqa: F811
    """The audit must not see what the market did next, or picking columns by it would be tuning."""
    from research import quality
    lake, store = world
    monkeypatch.setattr(screen, "_forward", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a forward return was read")))
    out = quality.run(lake, store, "NIFTY", DAYS[0], DAYS[-1], tmp_path / "q", ["planted", "noise"])
    assert out["columns"] == 3 and out["clean"] == 3
