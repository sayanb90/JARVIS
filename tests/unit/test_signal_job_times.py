"""The times of the nightly signals, the signal backfill and the signal repair in deploy/crontab keep clear of each other and of the agents'
sessions."""
import json
import re
from pathlib import Path

from data_layer import cronwrap
from data_layer.jobrun import parse_crontab
from ops.curfew import HEAVY_RUNNING
from signals import backfill_job, repair_job

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = (REPO / "deploy/crontab").read_text()
JOBS = {j.name: j for j in parse_crontab(TEMPLATE)}


def start(name):
    s = JOBS[name].schedule
    return min(s.hour) * 60 + min(s.minute)


def days(name):
    return set(JOBS[name].schedule.dow)


def number(name, option):
    return re.search(rf"{option} (\S+)", JOBS[name].command).group(1)


def test_every_day_has_one_backfill_and_one_repair():
    for job in ("signal-backfill", "signal-repair"):
        assert days(job) == {1, 2, 3, 4, 5} and days(f"{job}-weekend") == {0, 6}


def test_on_weekdays_the_repair_starts_after_the_nightly_and_all_end_before_the_evidence_job():
    nightly, evidence = start("signals-nightly"), start("research-evidence")
    assert nightly < start("signal-backfill") < start("signal-repair") and repair_job.BUSY_UTC[1] <= start("signal-repair")
    assert repair_job.BUSY_UTC[1] - nightly >= 120                                       # the nightly takes up to two hours
    assert backfill_job.EVENING_END_UTC < evidence
    h, m = number("signal-repair", "--until").split(":")
    assert int(h) * 60 + int(m) < evidence


def test_on_weekends_they_end_before_the_agents_session():
    first = min(int(s[:2]) * 60 + int(s[3:]) for s in json.loads((REPO / "deploy/tribunal/config.json").read_text())["slots"])
    assert start("signal-backfill-weekend") + int(number("signal-backfill-weekend", "--max-minutes")) < first
    h, m = number("signal-repair-weekend", "--until").split(":")
    assert start("signal-repair-weekend") < int(h) * 60 + int(m) < first


def test_the_heavy_lists_know_the_weekend_runs():
    names = {"signal-backfill", "signal-backfill-weekend", "signal-repair", "signal-repair-weekend"}
    assert set(HEAVY_RUNNING) == names
    priv = re.search(r'^HEAVY_JOBS="(.*)"', (REPO / "deploy/vision/priv.sh").read_text(), re.M).group(1).split()
    assert names < set(priv)


def test_installing_the_template_over_the_old_times_gives_no_drift():
    old = []
    for line in TEMPLATE.splitlines():
        if "-weekend --shell" in line:
            continue
        for name, was in (("signals-nightly", "15 12 * * 1-5"), ("signal-backfill", "0 14 * * *"), ("signal-repair", "30 14 * * *")):
            if f"jobrun run {name} " in line:
                line = was + "  " + line.split(None, 5)[5]
        old.append(line)
    text, rep = cronwrap.wrap("\n".join(old) + "\n", TEMPLATE, add_missing=True, template_schedules=True)
    assert sorted(rep.added) == ["signal-backfill-weekend", "signal-repair-weekend"]
    assert sorted(rep.schedules_taken) == ["signal-backfill", "signal-repair", "signals-nightly"]
    assert not cronwrap.check(text, TEMPLATE).drift
