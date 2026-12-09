"""ops journal and ops logs, and the Vision skill's references (SCRUM-267)."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ops import journal, logs
from ops import __main__ as ops_main

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / ".claude/skills/vision/SKILL.md"
TOKEN = "eyJ" + "a1B2c3D4e5F6g7H8i9J0" * 4


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("VISION_HOME", str(tmp_path / "v"))
    return tmp_path / "v"


def test_journal_add_and_list(home, capsys):
    assert ops_main.main(["journal", "list"]) == 0 and "no entries" in capsys.readouterr().out
    assert journal.main(["add", "--symptom", f"job x failed, token={TOKEN}", "--cause", "input missing", "--fix",
                         "https://github.com/o/r/pull/7", "--tags", "jobs, input,"]) == 0
    journal.add(journal.journal_path(), now=datetime(2026, 12, 1, tzinfo=timezone.utc), symptom="disk full", cause="old spill")
    recs = journal.entries(home / "incidents.jsonl")
    assert len(recs) == 2 and recs[0]["tags"] == ["jobs", "input"]
    assert TOKEN not in json.dumps(recs) and "[hidden]" in recs[0]["symptom"]
    assert recs[0]["fix"] == "https://github.com/o/r/pull/7"
    capsys.readouterr()
    journal.main(["list", "--grep", "DISK"])
    out = capsys.readouterr().out
    assert "disk full" in out and "job x" not in out
    journal.main(["list", "--grep", "nothing-like-this"])
    assert "matching" in capsys.readouterr().out
    with open(home / "incidents.jsonl", "a") as f:
        f.write("torn{\n[1]\n")
    assert len(journal.entries(home / "incidents.jsonl")) == 2


def test_journal_needs_symptom_and_cause(home, capsys):
    assert journal.main(["add", "--symptom", "x"]) == 2
    assert "--symptom and --cause" in capsys.readouterr().err


def test_journal_default_home(monkeypatch, tmp_path):
    monkeypatch.delenv("VISION_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert journal.journal_path() == tmp_path / ".vision/incidents.jsonl"


@pytest.fixture()
def prod(tmp_path):
    root = tmp_path / "prod"
    (root / "deploy").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / "deploy/crontab").write_text(
        "0 1 * * * cd $JARVIS && python -m data_layer.jobrun run fx --shell 'x' >> logs/fx.log 2>&1\n"
        "0 2 * * * cd $JARVIS && python -m data_layer.jobrun run quiet --shell 'y'\n")
    (root / "logs/fx.log").write_text("".join(f"line {i}\n" for i in range(50)) + f"Authorization: Bearer {TOKEN}\nTraceback: boom\n")
    return root


def test_logs_tail_is_redacted(prod, capsys):
    assert logs.main(["fx", "--lines", "3", "--root", str(prod)]) == 0
    out = capsys.readouterr().out
    assert TOKEN not in out and "Traceback: boom" in out and "line 10" not in out


@pytest.mark.parametrize("job, msg", [("nope", "no job"), ("quiet", "writes no log")])
def test_logs_refusals(prod, capsys, job, msg):
    assert logs.main([job, "--root", str(prod)]) == 1
    assert msg in capsys.readouterr().err


def test_logs_missing_file(prod, capsys):
    (prod / "logs/fx.log").unlink()
    assert logs.main(["fx", "--root", str(prod)]) == 1


def test_logs_shows_every_log_a_jobs_line_writes(prod, capsys):
    """SCRUM-278: yf-pillars' second command writes logs/yf-completeness.log; its daily exit 1 was invisible in `ops logs yf-pillars`."""
    with (prod / "deploy/crontab").open("a") as f:
        f.write("0 2 * * * cd $JARVIS && python -m data_layer.jobrun run yf-pillars --shell 'python -m data_layer.yf_pillars build >> "
                "logs/yf-pillars.log 2>&1 && python -m data_layer.yf_fundamentals check >> logs/yf-completeness.log 2>&1'\n")
    (prod / "logs/yf-pillars.log").write_text("built 225\n")
    (prod / "logs/yf-completeness.log").write_text("JP: 187 of 225 complete (0.831) < 0.9\n")
    assert logs.main(["yf-pillars", "--root", str(prod)]) == 0
    out = capsys.readouterr().out
    assert out.index("== logs/yf-pillars.log ==") < out.index("built 225") < out.index("== logs/yf-completeness.log ==") < out.index("0.831")
    assert logs.main(["yf-pillars", "--log", "logs/yf-completeness.log", "--root", str(prod)]) == 0
    out = capsys.readouterr().out
    assert "0.831" in out and "built 225" not in out and "==" not in out
    assert logs.main(["yf-pillars", "--log", "logs/other.log", "--root", str(prod)]) == 1
    assert "not logs/other.log" in capsys.readouterr().err
    (prod / "logs/yf-completeness.log").unlink()
    assert logs.main(["yf-pillars", "--root", str(prod)]) == 1                           # one missing: the other is still shown
    cap = capsys.readouterr()
    assert "built 225" in cap.out and "yf-completeness.log" in cap.err


def test_jobrun_records_every_log_of_a_line():
    from data_layer import jobrun
    (j,) = jobrun.parse_crontab("0 2 * * * cd $JARVIS && a >> logs/a.log 2>&1 && b >> $JARVIS/logs/b.log 2>&1; c >> logs/a.log\n")
    assert j.log == "logs/a.log" and j.logs == ("logs/a.log", "logs/b.log")


def test_skill_names_only_real_commands():
    text = SKILL.read_text()
    assert text.startswith("---\nname: vision\ndescription: ")
    ops_cmds = set(re.findall(r"python -m ops (\w+)", text))
    assert ops_cmds <= set(ops_main.COMMANDS) and ops_cmds == set(ops_main.COMMANDS)
    priv = REPO / "deploy/vision/priv.sh"
    verbs = set(re.findall(r"vision-priv (?:<verb>|([a-z-]+))", text)) - {""}
    case_verbs = set(re.findall(r"^    ([a-z|-]+)\)", priv.read_text(), re.M))
    known = {v for x in case_verbs for v in x.split("|")}
    assert verbs and verbs <= known, verbs - known
    assert (REPO / ".claude/skills/vision/drills.md").exists()
    assert (REPO / "deploy/postrelease_check.sh").exists()
