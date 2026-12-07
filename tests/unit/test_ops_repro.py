"""python -m ops repro (SCRUM-266): runs in a scratch folder, captures exit code, peak memory and the traceback, refuses in the curfew
and for live jobs.  Real child processes, tiny ones."""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

from ops import repro
from ops import __main__ as ops_main

NOW = datetime(2026, 11, 16, 12, 0)
CRONTAB = """JARVIS=/x
0 1 * * 1-5 cd $JARVIS && python -m data_layer.jobrun run fx --shell 'echo "fx store=$JARVIS_SIGNAL_STORE" >> logs/fx.log && echo done' >> logs/fx-cron.log 2>&1
44 3 * * 1-5 cd $JARVIS && python -m data_layer.jobrun run eng --shell 'python -m signals live' >> logs/eng.log 2>&1
0 2 * * * cd $JARVIS && python -m data_layer.bare >> logs/bare.log 2>&1
"""
JOBS = '[fx]\n[eng]\nbeat = { heartbeat = "live/x.json", every_s = 1 }\n[bare]\n'


@pytest.fixture()
def prod(tmp_path):
    root = tmp_path / "prod"
    (root / "deploy").mkdir(parents=True)
    (root / "deploy/crontab").write_text(CRONTAB)
    (root / "deploy/jobs.toml").write_text(JOBS)
    lake = tmp_path / "lake"
    lake.mkdir()
    return {"root": root, "lake": lake, "scratch": tmp_path / "scratch"}


def run(prod, label, argv, **kw):
    return repro.repro(label, argv, lake=prod["lake"], base=prod["scratch"], now=NOW, refusal=lambda now: None, **kw)


def test_job_body_and_refusals(prod):
    assert repro.job_body("fx", prod["root"]).startswith('echo "fx store=$JARVIS_SIGNAL_STORE" >> logs/fx.log')
    with pytest.raises(repro.ReproError, match="live job"):
        repro.job_body("eng", prod["root"])
    with pytest.raises(repro.ReproError, match="not wrapped"):
        repro.job_body("bare", prod["root"])
    with pytest.raises(repro.ReproError, match="no job"):
        repro.job_body("nope", prod["root"])


def test_job_runs_in_scratch(prod):
    d, rec = run(prod, "fx", ["bash", "-c", repro.job_body("fx", prod["root"])])
    assert d.parent == prod["scratch"] and d.name == "20261116-120000-fx"
    assert rec["exit_code"] == 0 and rec["traceback"] is None and rec["timed_out"] is False
    assert (d / "root/logs/fx.log").read_text().strip() == f"fx store={d / 'store'}"                # relative writes stayed in scratch
    assert rec["written"]["root"]["files"] == 1                                                    # the links to the clone are not counted
    assert (d / "root/deploy").is_symlink() and rec["settings"]["JARVIS_ENV"] == "/dev/null"
    assert rec["settings"]["JARVIS_LAKE"] == str(prod["lake"])
    assert json.loads((d / "repro.json").read_text())["exit_code"] == 0


def test_failure_keeps_the_whole_traceback_and_peak_memory(prod):
    code = "import sys\nx = bytearray(60 * 1024 * 1024)\nx[::4096] = b'y' * len(x[::4096])\nprint('working')\n" \
           "def inner():\n    raise ValueError('boom ' + 'x' * 500)\ninner()\n"
    d, rec = run(prod, "py fail", [sys.executable, "-c", code])
    assert rec["exit_code"] == 1
    assert rec["traceback"].startswith("Traceback (most recent call last):") and "ValueError: boom " + "x" * 500 in rec["traceback"]
    assert rec["peak_rss_mb"] and rec["peak_rss_mb"] >= 60
    assert "working" in (d / "output.log").read_text()
    text = repro.summary(d, rec)
    assert "exit 1" in text and "last traceback" in text


def test_timeout_kills_the_group(prod):
    d, rec = run(prod, "slow", ["bash", "-c", "sleep 30 & sleep 30"], timeout_min=0.02)
    assert rec["timed_out"] and rec["exit_code"] != 0 and rec["wall_s"] < 10
    assert "timed out" in repro.summary(d, rec)


def test_failure_without_traceback_shows_output(prod):
    d, rec = run(prod, "x", ["bash", "-c", "echo nope; exit 4"])
    assert rec["exit_code"] == 4 and "last output" in repro.summary(d, rec) and "nope" in repro.summary(d, rec)


def test_curfew_refuses(prod):
    with pytest.raises(repro.ReproError, match="refused: market session"):
        repro.repro("x", ["true"], lake=prod["lake"], base=prod["scratch"], now=datetime(2026, 11, 16, 5, 0))
    assert not prod["scratch"].exists()


def test_memray_wraps_python_m_only(prod, tmp_path):
    assert repro.with_memray(["python3", "-m", "signals", "run"], tmp_path) == \
        ["python3", "-m", "memray", "run", "--quiet", "-o", str(tmp_path / "memray.bin"), "-m", "signals", "run"]
    with pytest.raises(repro.ReproError):
        repro.with_memray(["bash", "-c", "x"], tmp_path)


def test_memray_file_is_reported(prod, monkeypatch):
    def fake_popen(argv, cwd, **kw):
        Path(argv[argv.index("-o") + 1]).write_text("bin")
        import subprocess
        return subprocess.Popen(["true"], cwd=cwd, **kw)
    d, rec = run(prod, "m", ["python3", "-m", "x"], memray=True, popen=fake_popen)
    assert rec["memray"] == str(d / "memray.bin") and "memray flamegraph" in repro.summary(d, rec)


def test_main(prod, monkeypatch, capsys):
    monkeypatch.setattr(repro, "SCRATCH", prod["scratch"])
    monkeypatch.setattr(repro.curfew, "heavy_refusal", lambda now: None)
    monkeypatch.setenv("JARVIS_LAKE", str(prod["lake"]))
    assert repro.main(["job", "fx", "--root", str(prod["root"])]) == 0
    assert "repro fx: exit 0" in capsys.readouterr().out
    assert repro.main(["cmd", "--", "bash", "-c", "exit 2"]) == 1
    assert repro.main(["job", "eng", "--root", str(prod["root"])]) == 3
    with pytest.raises(SystemExit):
        repro.main(["cmd"])
    monkeypatch.setattr(repro.curfew, "heavy_refusal", lambda now: "busy")
    assert repro.main(["cmd", "--", "true"]) == 3 and "refused: busy" in capsys.readouterr().err
    monkeypatch.setattr(repro, "main", lambda argv: 9)
    assert ops_main.main(["repro", "x"]) == 9


def test_default_lake(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_LAKE", str(tmp_path))
    assert repro.default_lake() == tmp_path
    monkeypatch.delenv("JARVIS_LAKE")
    monkeypatch.setattr(repro, "PROD_ROOT", tmp_path / "absent")
    from data_layer import lake as lake_mod
    assert repro.default_lake() == Path(lake_mod.LAKE_DIR)
