"""Is the live feed still writing ticks?  One phone alert when it stops in market hours, one when it is back (SCRUM-143).

  python -m data_layer.watch              # one check of both segments; meant to be run every minute
  python -m data_layer.watch --dry-run    # log what would be sent; send nothing and remember nothing

The equity feed and the F&O feed are judged apart, by the newest file in lake/ticks/segment=eq|fo/date=TODAY (the feeds write one about
every 15 s while ticks arrive, and none when no tick arrives).  A segment is dead when nothing was written for STALE_S, counted from the
open at the earliest.  Segments that change in the same check share one message.

Open days come from data_layer.market_calendar; an unknown day is watched, and the alert says the calendar could not confirm it.  On a
special day the hours are the exchange's listed ones, as far as the feeds run then (03:45-10:00 UTC): an evening session is not watched.

What was alerted is kept in logs/feed-watch.json, so each check can be its own process.  An alert that could not be sent is tried again at
the next check.  A feed still dead on the next trading day is alerted again that day.

Not seen here: one of the two F&O shards dying while the other writes (they share a folder), and a feed that reconnects again and again
and stores the same last prices each time (it does write files).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from . import alerts, lake as lake_mod, market_calendar, tick_store
from .ticks import SESSION_CLOSE_UTC, SESSION_OPEN_UTC

log = logging.getLogger(__name__)

STALE_S = 180
NAMES = {"eq": "equity", "fo": "F&O"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)


def state_path() -> Path:
    return lake_mod.ROOT / "logs" / "feed-watch.json"


def load_state(path: Path) -> dict:
    """{segment: {"day", "since"}} of the segments an alert went out for; {} when there is no readable file."""
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in state.items() if k in NAMES and isinstance(v, dict)} if isinstance(state, dict) else {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)


def watch_hours(day: market_calendar.Day, exchange: str, cal: Optional[dict]) -> Optional[tuple[datetime, datetime]]:
    """The hours (UTC) in which `exchange` should give ticks on `day`; None when it is closed or trades only while the feeds do not run."""
    if not day.expects_data:
        return None
    start, end = datetime.combine(day.day, SESSION_OPEN_UTC), datetime.combine(day.day, SESSION_CLOSE_UTC)
    if day.state == "special":
        for h in (cal or {}).get("holidays", []):
            if h.get("date") != day.day.isoformat() or h.get("holiday_type") != "SPECIAL_TIMING":
                continue
            for t in h.get("timings") or []:
                if isinstance(t, dict) and str(t.get("exchange")).upper() == exchange and t.get("start_time") and t.get("end_time"):
                    start, end = max(start, _utc(t["start_time"] / 1000)), min(end, _utc(t["end_time"] / 1000))
    return (start, end) if start < end else None


def newest_write(lake_dir: Path, day: date, segment: str) -> Optional[datetime]:
    """When the newest tick file of this segment was written.  The older layout's shared folder is left out: it cannot tell the two apart."""
    newest = None
    for f in tick_store.segment_folder(lake_dir, day, segment).glob("*.parquet"):
        try:
            m = f.stat().st_mtime
        except FileNotFoundError:                                     # compaction removed it between the listing and here
            continue
        newest = m if newest is None else max(newest, m)
    return None if newest is None else _utc(newest)


def check(now: Optional[datetime] = None, lake_dir: Optional[Path] = None, state_file: Optional[Path] = None,
          deliver: Callable = alerts.deliver, dry_run: bool = False) -> dict:
    """One check.  Returns {segment: "closed" | "waiting" | "ok" | "dead"}, plus "failed": True when an alert could not be sent."""
    now, lake_dir, state_file = now or utcnow(), lake_dir or lake_mod.LAKE_DIR, state_file or state_path()
    today, cal, state = now.date(), market_calendar.load(lake_dir), load_state(state_file)
    out: dict = {}
    dead, back, died, recovered = [], [], {}, []
    unconfirmed = ""
    for seg, name in NAMES.items():
        exchange = market_calendar.EXCHANGE_OF_SEGMENT[seg]
        day = market_calendar.status(today, exchange, cal, today)
        hours = watch_hours(day, exchange, cal)
        if hours is None or not hours[0] <= now < hours[1]:
            out[seg] = "closed"
            continue
        newest = newest_write(lake_dir, today, seg)
        silent = (now - max(newest or hours[0], hours[0])).total_seconds()
        if silent > STALE_S:
            out[seg] = "dead"
            if state.get(seg, {}).get("day") != today.isoformat():
                last = f"last tick file {newest:%H:%M:%S} UTC" if newest else "no tick file today"
                dead.append(f"{name}: no ticks for {silent / 60:.0f} min ({last})")
                died[seg] = {"day": today.isoformat(), "since": (newest or hours[0]).isoformat(timespec="seconds")}
                if day.state == "unknown":
                    unconfirmed = "\nThe market calendar cannot confirm that today is a trading day."
        elif newest is None or (now - newest).total_seconds() > STALE_S:
            out[seg] = "waiting"                                      # just after the open: too early to call it dead, or back
        else:
            out[seg] = "ok"
            if seg in state:
                back.append(f"{name}: ticks are back (silent since {state[seg].get('since', '?')} UTC)")
                recovered.append(seg)

    send = (lambda title, text, *a: log.info("dry run, would send: %s: %s", title, text)) if dry_run else deliver
    changed = False
    if dead:
        if send("JARVIS: feed is dead", "\n".join(dead) + unconfirmed, "urgent", ("rotating_light",)) == alerts.FAILED:
            out["failed"] = True
        else:
            state.update(died)
            changed = True
    if back:
        if send("JARVIS: feed is back", "\n".join(back), "default", ("white_check_mark",)) == alerts.FAILED:
            out["failed"] = True
        else:
            for seg in recovered:
                del state[seg]
            changed = True
    if changed and not dry_run:
        save_state(state_file, state)
    return out


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="alert once when the live feed stops writing ticks, and once when it is back")
    ap.add_argument("--dry-run", action="store_true", help="log what would be sent; send nothing and remember nothing")
    ap.add_argument("--lake", type=Path, default=None, help="lake folder (default: this checkout's)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    res = check(lake_dir=a.lake, dry_run=a.dry_run)
    log.info("feed watch: %s", ", ".join(f"{NAMES[s]} {res[s]}" for s in NAMES))
    return 1 if res.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
