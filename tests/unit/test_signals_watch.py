"""Unit tests for signals/watch.py: render() and main(--once)."""
import json

import pandas as pd
import pytest

from signals import watch
from signals.watch import main, render

NOW = pd.Timestamp("2026-11-16 05:00:10")


def _beat(root, at, name="NIFTY"):
    live = root / "live"
    live.mkdir(exist_ok=True)
    doc = {"at": at, "engines": {name: {"buckets": {"1s": 10}, "late": 0, "ticks": 1000, "lag_s": 0.2,
                                        "errors": 0, "fallbacks": []}}}
    (live / f"engine-{name}.heartbeat.json").write_text(json.dumps(doc))


def _engine_line(out, name="NIFTY"):
    return [ln for ln in out.splitlines() if ln.strip().startswith(name)][0]


def test_fresh_heartbeat_is_ok(tmp_path):
    _beat(tmp_path, "2026-11-16 05:00:07")  # 3 s before now
    out = render(tmp_path, tmp_path / "nologs", NOW)
    line = _engine_line(out)
    assert line.rstrip().endswith("OK")
    assert "STALE" not in out


def test_old_heartbeat_is_stale(tmp_path):
    _beat(tmp_path, "2026-11-16 05:00:00")  # 10 s before now
    out = render(tmp_path, tmp_path / "nologs", NOW)
    assert "STALE" in _engine_line(out)


@pytest.mark.parametrize("make_live", [False, True])
def test_no_heartbeat_does_not_raise(tmp_path, make_live):
    store = tmp_path / "store"
    if make_live:
        (store / "live").mkdir(parents=True)
    out = render(store, tmp_path / "nologs", NOW)
    assert "no engine heartbeat in" in out
    assert out.startswith("JARVIS live")


def test_missing_logs_folder_has_no_paper_line(tmp_path):
    _beat(tmp_path, "2026-11-16 05:00:09")
    out = render(tmp_path, tmp_path / "does-not-exist", NOW)
    assert not any(ln.strip().startswith("paper") for ln in out.splitlines())


def test_paper_line_uses_last_status_line(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "paper-nifty.log").write_text(
        "a status paper: signal_rows=1 fills=0\n"
        "something else\n"
        "b status paper: signal_rows=7 fills=2 kill=off\n"
        "trailing noise\n")
    out = render(tmp_path, logs, NOW)
    paper = [ln for ln in out.splitlines() if ln.strip().startswith("paper")][0]
    assert paper.strip().endswith("signal_rows=7 fills=2 kill=off")
    assert "signal_rows=1" not in out


def test_paper_log_without_status_line(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "paper-nifty.log").write_text("starting\nno status here\n")
    out = render(tmp_path, logs, NOW)
    paper = [ln for ln in out.splitlines() if ln.strip().startswith("paper")][0]
    assert "no status line yet" in paper


def test_main_once_prints_one_block(tmp_path, capsys, monkeypatch):
    def _no_sleep(_s):
        raise AssertionError("main --once must not sleep")

    monkeypatch.setattr(watch.time, "sleep", _no_sleep)
    assert main(["--once", "--root", str(tmp_path), "--logs", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert sum(ln.startswith("JARVIS live") for ln in out.splitlines()) == 1
    assert not any(ln == "" for ln in out.rstrip("\n").splitlines())
    assert "no engine heartbeat in" in out
