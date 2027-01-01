"""The dead-feed alert (data_layer/watch.py, data_layer/alerts.py; SCRUM-143)."""
import logging
import os
from datetime import datetime, timedelta, timezone

import pytest

from data_layer import alerts, market_calendar, watch

OPEN_DAY = datetime(2026, 12, 15)                   # a Tuesday
HOLIDAY = datetime(2026, 12, 25)                    # a Friday
TOPIC = "https://ntfy.example/very-secret-topic"


def ms(t: datetime) -> int:
    return int(t.replace(tzinfo=timezone.utc).timestamp() * 1000)


def special(day: datetime, start: datetime, end: datetime) -> dict:
    return {"date": f"{day:%Y-%m-%d}", "description": "special", "holiday_type": "SPECIAL_TIMING", "closed_exchanges": [],
            "open_exchanges": ["NSE", "NFO"],
            "timings": [{"exchange": x, "start_time": ms(start), "end_time": ms(end)} for x in ("NSE", "NFO")]}


class World:
    def __init__(self, tmp):
        self.lake, self.state, self.sent, self.result = tmp / "lake", tmp / "logs" / "feed-watch.json", [], alerts.SENT
        self.calendar()

    def calendar(self, *extra):
        market_calendar.save([{"date": "2026-12-25", "description": "Christmas", "holiday_type": "TRADING_HOLIDAY",
                               "closed_exchanges": ["NSE", "NFO"], "open_exchanges": [], "timings": []}, *extra],
                             self.lake, now=datetime(2026, 12, 14))

    def write(self, at, *segments):
        for seg in segments or ("eq", "fo"):
            d = self.lake / "ticks" / f"segment={seg}" / f"date={at:%Y-%m-%d}"
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"seg-{ms(at)}-1.parquet"
            f.touch()
            os.utime(f, (ms(at) / 1000,) * 2)

    def deliver(self, title, message, priority="default", tags=()):
        self.sent.append((title, message))
        return self.result

    def check(self, now, **kw):
        return watch.check(now, self.lake, self.state, self.deliver, **kw)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def at(day, h, m, s=0):
    return day + timedelta(hours=h, minutes=m, seconds=s)


def test_good_day_sends_nothing(world):
    for m in range(3 * 60 + 30, 10 * 60 + 30):                         # every minute from before the open to after the close
        now = OPEN_DAY + timedelta(minutes=m)
        if 3 * 60 + 40 <= m < 10 * 60 + 5:
            world.write(now - timedelta(seconds=10))
        res = world.check(now)
        assert res["eq"] == res["fo"] == ("ok" if 3 * 60 + 45 <= m < 10 * 60 else "closed")
    assert world.sent == []


@pytest.mark.parametrize("day", [HOLIDAY, datetime(2026, 12, 19)])      # a holiday and a Saturday
def test_closed_day_sends_nothing(world, day):
    for h in range(24):
        assert world.check(at(day, h, 30)) == {"eq": "closed", "fo": "closed"}
    assert world.sent == []


def test_dead_feed_alerts_once_and_recovery_once(world):
    world.write(at(OPEN_DAY, 5, 0))
    for m in range(0, 30):
        world.check(at(OPEN_DAY, 5, m))
    assert len(world.sent) == 1
    title, text = world.sent[0]
    assert "dead" in title and "equity" in text and "F&O" in text and "05:00:00" in text
    for m in range(30, 60):
        world.write(at(OPEN_DAY, 5, m))
        world.check(at(OPEN_DAY, 5, m, 10))
    assert len(world.sent) == 2
    assert "back" in world.sent[1][0]
    for m in range(0, 10):                                            # a second outage is a new one
        world.check(at(OPEN_DAY, 6, m))
    assert len(world.sent) == 3


@pytest.mark.parametrize("dead,alive,name,other", [("eq", "fo", "equity", "F&O"), ("fo", "eq", "F&O", "equity")])
def test_one_segment_dies_alone(world, dead, alive, name, other):
    world.write(at(OPEN_DAY, 5, 0))
    world.write(at(OPEN_DAY, 5, 9), alive)
    res = world.check(at(OPEN_DAY, 5, 10))
    assert res == {dead: "dead", alive: "ok"}
    assert len(world.sent) == 1 and name in world.sent[0][1] and other not in world.sent[0][1]


def test_feed_that_never_starts_is_alerted_after_the_open(world):
    assert world.check(at(OPEN_DAY, 3, 47)) == {"eq": "waiting", "fo": "waiting"}
    assert world.sent == []
    world.check(at(OPEN_DAY, 3, 49))
    assert len(world.sent) == 1 and "no tick file today" in world.sent[0][1]


def test_still_dead_next_day_is_alerted_again_and_a_return_is_told(world):
    world.check(at(OPEN_DAY, 5, 0))
    tomorrow = OPEN_DAY + timedelta(days=1)
    world.check(at(tomorrow, 3, 46))                                  # too early to say anything
    assert len(world.sent) == 1
    world.check(at(tomorrow, 5, 0))
    assert len(world.sent) == 2
    world.write(at(tomorrow + timedelta(days=1), 3, 46))
    world.check(at(tomorrow + timedelta(days=1), 3, 46, 10))
    assert len(world.sent) == 3 and "back" in world.sent[2][0]


def test_an_alert_that_failed_is_tried_again(world):
    world.result = alerts.FAILED
    assert world.check(at(OPEN_DAY, 5, 0))["failed"]
    world.result = alerts.SENT
    world.check(at(OPEN_DAY, 5, 1))
    world.check(at(OPEN_DAY, 5, 2))
    assert len(world.sent) == 2


def test_dry_run_sends_and_remembers_nothing(world):
    assert world.check(at(OPEN_DAY, 5, 0), dry_run=True)["eq"] == "dead"
    assert world.sent == [] and not world.state.exists()


def test_unknown_day_is_watched_and_says_so(world):
    market_calendar.calendar_path(world.lake).unlink()
    world.check(at(OPEN_DAY, 5, 0))
    assert len(world.sent) == 1 and "calendar cannot confirm" in world.sent[0][1]


def test_special_day_uses_its_own_hours(world):
    world.calendar(special(OPEN_DAY, at(OPEN_DAY, 5, 0), at(OPEN_DAY, 6, 0)))
    assert world.check(at(OPEN_DAY, 4, 30))["eq"] == "closed"
    assert world.check(at(OPEN_DAY, 5, 1))["eq"] == "waiting"
    assert world.check(at(OPEN_DAY, 5, 10))["eq"] == "dead"
    assert world.check(at(OPEN_DAY, 6, 10))["eq"] == "closed"
    world.calendar(special(OPEN_DAY, at(OPEN_DAY, 12, 30), at(OPEN_DAY, 13, 30)))      # an evening session: the feeds do not run
    assert world.check(at(OPEN_DAY, 13, 0))["eq"] == "closed"


def test_no_topic_logs_would_send(caplog):
    caplog.set_level(logging.INFO)
    assert alerts.deliver("feed is dead", "no ticks", cfg={}) == alerts.WOULD_SEND
    assert "would send: feed is dead: no ticks" in caplog.text


def test_the_topic_never_reaches_the_log(caplog, capsys):
    caplog.set_level(logging.DEBUG)

    def boom(*a):
        raise ValueError(f"unknown url type: {TOPIC}")
    cfg = {"ntfy": TOPIC, "ntfy_token": "tk_hush"}
    seen = []
    assert alerts.deliver("t", "m", cfg=cfg, send=boom) == alerts.FAILED
    assert alerts.deliver("t", "m", cfg=cfg, send=lambda *a: False) == alerts.FAILED
    assert alerts.deliver("t", "m", cfg=cfg, send=lambda *a: seen.append(a) or True) == alerts.SENT
    assert seen[0][:2] == ("m", "t")
    out = caplog.text + "".join(capsys.readouterr())
    assert "very-secret-topic" not in out and "tk_hush" not in out


def test_dead_feed_end_to_end_without_a_topic(world, caplog, monkeypatch, tmp_path):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("VISION_HOME", str(tmp_path / "none"))
    for m in range(5):
        watch.check(at(OPEN_DAY, 5, m), world.lake, world.state)
    assert caplog.text.count("would send") == 1
