"""The test set (SCRUM-234, was "the holdout"): a closed, sealed window; ranges on either side of it are open; legacy files and trial-log lines still
read; the word "holdout" is gone from everything a person or the agent reads."""

import json
import re
from datetime import date

import pytest

from backtester import sweep, testset

D = date.fromisoformat


def declare(tmp_path, text):
    p = tmp_path / "testset.toml"
    p.write_text(text)
    return p


def test_the_repo_declares_track_1s_test_set_as_june_to_october_2026():
    ts = testset.load(testset.FILE)
    assert (ts.start, ts.end, ts.declared) == (D("2026-06-01"), D("2026-10-31"), D("2026-12-04"))
    assert testset.TRACK2_FROM == D("2026-11-03") and not ts.contains(testset.TRACK2_FROM)        # the whole tick era is open


def test_track_2_starts_with_the_tick_era_of_the_signal_backfill():
    from signals.backfill_job import TICK_ERA
    assert testset.TRACK2_FROM == TICK_ERA
    assert testset.track(D("2026-11-02")) == 1 and testset.track(D("2026-11-03")) == 2


def test_check_refuses_any_overlap_and_allows_both_sides(tmp_path):
    p = declare(tmp_path, "[test_set]\nstart = 2026-06-01\nend = 2026-10-31\n")
    allowed = [(D("2024-01-01"), D("2026-05-31")), (D("2026-11-01"), D("2026-12-04")), (D("2026-05-31"), D("2026-05-31")),
               (D("2026-11-01"), D("2026-11-01"))]
    refused = [(D("2026-05-31"), D("2026-06-01")), (D("2026-10-31"), D("2026-11-01")), (D("2026-06-01"), D("2026-06-01")),
               (D("2026-10-31"), D("2026-10-31")), (D("2026-07-01"), D("2026-08-01")), (D("2024-01-01"), D("2026-12-04"))]
    for d0, d1 in allowed:
        assert testset.check(d0, d1, p=p).end == D("2026-10-31")
    for d0, d1 in refused:
        with pytest.raises(testset.Sealed, match="sealed test set"):
            testset.check(d0, d1, p=p)
        assert testset.check(d0, d1, final=True, p=p) is not None                                  # a promotion decision may
    with pytest.raises(testset.Sealed, match="end on 2026-05-31 or earlier or start on 2026-11-01 or later"):
        testset.check(D("2024-01-01"), D("2026-12-04"), p=p)


def test_open_spans_are_the_range_without_the_test_set(tmp_path):
    ts = testset.load(declare(tmp_path, "[test_set]\nstart = 2026-06-01\nend = 2026-10-31\n"))
    assert testset.open_spans(D("2024-01-01"), D("2026-12-04"), ts) == [(D("2024-01-01"), D("2026-05-31")), (D("2026-11-01"), D("2026-12-04"))]
    assert testset.open_spans(D("2026-07-01"), D("2026-12-04"), ts) == [(D("2026-11-01"), D("2026-12-04"))]
    assert testset.open_spans(D("2026-07-01"), D("2026-08-01"), ts) == []
    assert testset.open_spans(D("2026-07-01"), D("2026-08-01"), ts, final=True) == [(D("2026-07-01"), D("2026-08-01"))]
    assert testset.open_spans(D("2024-01-01"), D("2024-02-01"), None) == [(D("2024-01-01"), D("2024-02-01"))]


def test_a_test_set_needs_an_end_and_an_end_after_its_start(tmp_path):
    with pytest.raises(ValueError, match="needs an `end`"):
        testset.load(declare(tmp_path, "[test_set]\nstart = 2026-06-01\n"))
    with pytest.raises(ValueError, match="before its start"):
        testset.load(declare(tmp_path, "[test_set]\nstart = 2026-06-01\nend = 2026-05-01\n"))
    assert testset.load(tmp_path / "missing.toml") is None


def test_a_holdout_file_from_before_scrum_234_still_seals_every_day_from_its_start(tmp_path, monkeypatch):
    p = tmp_path / "holdout.toml"
    p.write_text("[holdout]\nstart = 2026-06-01\n")
    monkeypatch.delenv("JARVIS_TEST_SET_FILE", raising=False)
    monkeypatch.setenv("JARVIS_HOLDOUT_FILE", str(p))                                              # the old variable is still read
    assert testset.path() == p and testset.load().start == D("2026-06-01")
    with pytest.raises(testset.Sealed):
        testset.check(D("2026-11-01"), D("2026-12-04"))
    assert testset.open_spans(D("2026-01-01"), D("2026-12-04"), testset.load()) == [(D("2026-01-01"), D("2026-05-31"))]


def test_old_holdout_lines_in_the_trial_log_read_as_test(tmp_path):
    log = tmp_path / "trials.jsonl"
    sweep.log_trial(log, {"kind": "holdout", "command": "run", "holdout_start": "2026-06-01"})
    sweep.log_trial(log, {"kind": "backtest", "strategy": "s"})
    old, other = sweep.read_trials(log)
    assert old["kind"] == "test" and old["test_start"] == "2026-06-01" and "holdout_start" not in old and other["kind"] == "backtest"
    testset.record_use(log, "walkforward", "s", D("2026-06-01"), D("2026-10-31"), testset.TestSet(D("2026-06-01"), D("2026-10-31")))
    new = sweep.read_trials(log)[-1]
    assert new["kind"] == "test" and new["test_end"] == "2026-10-31"
    assert '"holdout"' not in log.read_text().splitlines()[-1]


# ---------------------------------------------------------------------------------------------- nothing a person or the agent reads says "holdout"
def _helps(main, argv0):
    out = []
    for argv in [["--help"]] + [[c, "--help"] for c in argv0]:
        try:
            main(argv)
        except SystemExit:
            pass
    return out


def test_no_user_facing_text_says_holdout(capsys, tmp_path, monkeypatch):
    from backtester.__main__ import main as bt_main
    from research.__main__ import main as rs_main
    for main, cmds in ((bt_main, ["run", "check", "sweep", "walkforward", "test-set", "spreads"]),
                       (rs_main, ["signals", "signal-stats", "trials", "backtest", "sweep", "walkforward", "validate", "agent-run"])):
        _helps(main, cmds)
    helps = capsys.readouterr().out
    assert "test set" in helps and "validation" in helps
    monkeypatch.setenv("JARVIS_TEST_SET_FILE", str(testset.FILE))
    from research import agent
    brief = agent.prompt("2026-12-05", 40)
    assert "2026-06-01 to 2026-10-31" in brief and "Track 2" in brief and "{{" not in brief
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    files = {p: p.read_text() for p in (repo / "research/agent/prompt.md", repo / "webapp/static/index.html", repo / "webapp/static/app.js",
                                        repo / "webapp/research_view.py", repo / "backtester/report.py")}
    for name, text in [("help", helps), ("brief", brief), *((str(p), t) for p, t in files.items())]:
        assert not re.search(r"hold-?out", text, re.I), name
    assert json.dumps(testset.TestSet(D("2026-06-01"), D("2026-10-31")).describe())
