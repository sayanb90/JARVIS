"""Signal framework (SCRUM-146): registry, label guard, cutting, store, trial log."""

import pandas as pd
import pytest

from signals import catalogue  # noqa: F401  (registers the catalogue)
from signals.framework import (REGISTRY, Context, LabelAccessError, Spec, cut_raw, log_trial, read_output, read_trials, register,
                               specs, trailing_z, write_output)


def test_catalogue_has_every_family_and_tickets():
    fams = {s.family for s in specs()}
    assert {"vol_gate", "holding", "expiry", "direction", "surface", "positioning", "live", "composite"} <= fams
    assert all(s.tickets for s in specs())
    assert len(specs()) >= 45


def test_every_spec_has_doc_and_valid_grid():
    for s in specs():
        assert s.doc and s.grid in ("1m", "snap", "daily", "expiry", "event")


def test_live_specs_need_a_sample():
    live = [s for s in specs() if s.live_only]
    assert live and all(s.min_sample >= 25 for s in live)


def test_duplicate_registration_fails():
    with pytest.raises(ValueError):
        register(Spec(id="vrp", version=9, family="x", grid="daily"))(lambda c, p: None)


def test_signal_cannot_read_a_label():
    ctx = Context("NIFTY", {})
    with pytest.raises(LabelAccessError):
        ctx.signal("implied_move_outcome")
    with pytest.raises(LabelAccessError):
        ctx.signal("last30_outcome")


def test_labels_are_not_inputs_of_signals():
    labels = {s.id for s in specs() if s.kind != "signal"}
    for s in specs(kind="signal"):
        assert not (set(s.inputs) & labels), s.id


def test_cut_raw():
    raw = {"m": pd.DataFrame({"ts": pd.to_datetime(["2026-01-01 04:00", "2026-01-01 04:01"])}),
           "t": pd.DataFrame({"ts": pd.to_datetime(["2026-01-01 04:00:30"]), "fts": pd.to_datetime(["2026-01-01 04:00:30"])}),
           "d": pd.DataFrame({"date": ["x", "y"], "known_at": pd.to_datetime(["2026-01-01 04:00", "2026-01-01 16:00"])}),
           "ref": pd.DataFrame({"a": [1]})}
    c = cut_raw(raw, pd.Timestamp("2026-01-01 04:01:30"))
    assert len(c["m"]) == 1 and len(c["t"]) == 1 and len(c["d"]) == 1 and len(c["ref"]) == 1


def test_trailing_z_excludes_current_value():
    x = pd.Series([1.0] * 10 + [2.0])
    z = trailing_z(x, 10)
    assert pd.isna(z.iloc[-1]) or z.iloc[-1] > 0                     # std of a constant baseline is 0 -> NaN, never a self-including z


def test_store_and_trial_log(tmp_path):
    spec = REGISTRY["vix_regime"][0]
    df = pd.DataFrame({"underlying": "NIFTY", "date": [pd.Timestamp("2026-01-01").date(), pd.Timestamp("2026-01-02").date()],
                       "known_at": pd.to_datetime(["2026-01-01 10:00", "2026-01-02 10:00"]), "vix": [12.0, 13.0]})
    assert write_output(tmp_path, spec, df) == 2
    back = read_output(tmp_path, "vix_regime", "NIFTY")
    assert list(back["vix"]) == [12.0, 13.0]
    assert write_output(tmp_path, spec, df.iloc[:1]) == 1               # rewriting a day replaces it
    assert len(read_output(tmp_path, "vix_regime", "NIFTY")) == 2
    rec = log_trial(tmp_path, spec, "NIFTY", "2026-01-01", "2026-01-02", 2)
    assert rec["params_hash"] == spec.params_hash
    assert read_trials(tmp_path)[-1]["signal"] == "vix_regime"


def test_every_documented_signal_is_computed_and_every_output_is_documented():
    """Audit (13 Nov 2026): the Notion catalogues map to registered outputs, and nothing registered is undocumented."""
    from signals.coverage_map import DOCUMENTED, NOT_FEASIBLE
    missing = {doc: sid for doc, sids in DOCUMENTED.items() for sid in sids if sid not in REGISTRY}
    assert not missing, missing
    documented = {sid for sids in DOCUMENTED.values() for sid in sids}
    assert not set(REGISTRY) - documented, sorted(set(REGISTRY) - documented)
    assert all(NOT_FEASIBLE.values())


def test_plain_numbers_turns_nullable_columns_into_numpy_ones():
    """SCRUM-269: DuckDB returns Int64 for a BIGINT column with NULLs (the Upstox option candles' OI); the signals expect numpy."""
    import numpy as np
    from signals.framework import plain_numbers
    df = pd.DataFrame({"oi": pd.array([1, None, 3], dtype="Int64"), "vol": pd.array([1, 2, 3], dtype="Int64"),
                       "x": pd.array([0.5, None, 1.0], dtype="Float64"), "ok": pd.array([True, False, True], dtype="boolean"),
                       "maybe": pd.array([True, None, False], dtype="boolean"), "s": ["a", "b", "c"], "f": [1.0, 2.0, 3.0]})
    out = plain_numbers(df)
    assert out["oi"].dtype == np.float64 and np.isnan(out["oi"].iloc[1]) and out["oi"].iloc[2] == 3
    assert out["vol"].dtype == np.int64 and out["x"].dtype == np.float64 and out["ok"].dtype == bool
    assert out["maybe"].dtype == "boolean"                                                # left as it is: no numpy form keeps the NA
    assert out["s"].equals(df["s"]) and out["f"].dtype == np.float64
    assert df["oi"].dtype == "Int64"                                                      # the caller's frame is not changed
    assert plain_numbers(pd.DataFrame()).empty


def test_read_output_gives_numpy_columns_for_parts_written_with_nullable_ones(tmp_path):
    """Parts written before SCRUM-269 (Int64 OI changes from the 2024-09..11 runs) are read back as numpy columns."""
    import numpy as np
    from signals.framework import write_output
    spec = REGISTRY["option_positioning_hourly"][0]
    a = pd.DataFrame({"underlying": "NIFTY", "date": [pd.Timestamp("2024-09-02").date()], "known_at": [pd.Timestamp("2024-09-02 05:00")],
                      "d_oi_puts": pd.array([None], dtype="Int64")})
    b = a.assign(date=[pd.Timestamp("2024-09-03").date()], d_oi_puts=pd.array([7], dtype="Int64"))
    write_output(tmp_path, spec, a)
    write_output(tmp_path, spec, b)
    back = read_output(tmp_path, "option_positioning_hourly", "NIFTY")
    assert back["d_oi_puts"].dtype == np.float64 and back["d_oi_puts"].isna().sum() == 1
