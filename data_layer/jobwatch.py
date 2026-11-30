"""
What the Jobs tab shows beside a job's runs (SCRUM-220): its heartbeat in milliseconds, what it wrote, and a check, from small files only.

Read per job, as deploy/jobs.toml says:
  heartbeat   a file under the signal store the process rewrites (the engines: every 250 ms): age in ms, lag, ticks, errors
  log beat    the newest progress line of the job's log (the feeds: every 15 s; the paper trader: every 60 s): age in ms and its counters
  written     the newest log line matching the job's `written` regex
  pace        today's ticks so far (the feeds' counters) against the median of the last 20 sessions at this time of day, from
              lake/reference/tick_stats/<newest>/summary.json (written by data_layer.tick_stats after the close)
Only the last 64 KB of a log is read, never tick or signal data, so this costs the viewer next to nothing; the admin route caches it for 15 s.
"""

from __future__ import annotations

import json
import re
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

TAIL_BYTES = 65536
_TS = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})(?:[,.](\d{1,6}))?")
_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,.]\d+)?\s+(?:[A-Z]+\s+)?(?:[\w.]+\s+)?(?:[A-Z]+\s+)?")
SESSION_UTC = (3 * 60 + 45, 10 * 60)
PACE_WARN = 0.7


def registry(root: Path) -> dict:
    try:
        with open(Path(root) / "deploy" / "jobs.toml", "rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def tail_lines(path: Path, max_bytes: int = TAIL_BYTES) -> list:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = data.splitlines()
    return lines[1:] if size > max_bytes else lines                 # the first line of a cut tail is partial


def _line_time(line: str) -> Optional[datetime]:
    m = _TS.match(line)
    if not m:
        return None
    t = datetime.fromisoformat(m.group(1).replace(" ", "T"))
    if m.group(2):
        t = t.replace(microsecond=int(m.group(2).ljust(6, "0")[:6]))
    return t.replace(tzinfo=timezone.utc)


def fmt_ms(ms: Optional[float]) -> str:
    if ms is None:
        return "–"
    ms = max(0, int(round(ms)))
    if ms < 60_000:
        return f"{ms:,} ms"
    if ms < 3_600_000:
        return f"{ms / 60_000:.1f} min"
    return f"{ms / 3_600_000:.1f} h"


def in_session(now: datetime) -> bool:
    m = now.hour * 60 + now.minute
    return now.weekday() < 5 and SESSION_UTC[0] <= m < SESSION_UTC[1]


def _heartbeat(store: Path, rel: str, now: datetime) -> dict:
    p = Path(store) / rel
    try:
        doc = json.loads(p.read_text())
        at = datetime.fromisoformat(str(doc["at"]).replace(" ", "T"))
    except (OSError, ValueError, KeyError):
        return {}
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    eng = next(iter(doc.get("engines", {}).values()), {}) or {}
    lag = eng.get("lag_s")
    counters = {"ticks": eng.get("ticks"), "late": eng.get("late"), "errors": eng.get("errors"),
                "lag_ms": None if lag is None else int(round(lag * 1000))}
    text = " · ".join(x for x in (f"lag {fmt_ms(counters['lag_ms'])}" if lag is not None else "",
                                  f"{counters['ticks']:,} ticks" if counters["ticks"] is not None else "",
                                  f"errors {counters['errors']}" if counters["errors"] is not None else "") if x)
    return {"at": at, "counters": counters, "text": text}


def _log_beat(lines: list, pattern: str) -> dict:
    rx = re.compile(pattern)
    for line in reversed(lines):
        m = rx.search(line)
        if m:
            at = _line_time(line)
            if at is None:
                continue
            counters = {k: int(v) for k, v in m.groupdict().items() if v is not None and v.isdigit()}
            return {"at": at, "counters": counters, "text": " · ".join(f"{k} {v:,}" for k, v in counters.items())}
    return {}


def _written(lines: list, pattern: str) -> dict:
    rx = re.compile(pattern)
    for line in reversed(lines):
        if rx.search(line):
            text = _PREFIX.sub("", line).strip()
            return {"text": text[:200] + ("…" if len(text) > 200 else ""), "at": _line_time(line)}
    return {}


def latest_summary(lake: Path) -> Optional[dict]:
    from data_layer.tick_stats import latest_summary as ls
    return ls(lake)


def annotate(states: list, root: Path, store: Path, lake: Path, now: Optional[datetime] = None) -> list:
    """Each job state (jobrun.State) as a dict with beat, written and check fields."""
    now = now or datetime.now(timezone.utc)
    reg = registry(root)
    default_written = reg.get("defaults", {}).get("written", r"(?i)\bdone\b")
    summary = latest_summary(lake)
    pace_jobs: dict = {}
    for name, r in reg.items():
        if isinstance(r, dict) and r.get("pace"):
            pace_jobs.setdefault(r["pace"], []).append(name)
    session = in_session(now)
    slot = (now.hour * 60 + now.minute - SESSION_UTC[0]) // 5
    out = []
    for st in states:
        d = st.as_dict() if hasattr(st, "as_dict") else dict(st)
        r = reg.get(d["name"], {}) if isinstance(reg.get(d["name"]), dict) else {}
        lines = tail_lines(Path(root) / d["log"]) if d.get("log") else []
        beat = {}
        b = r.get("beat") or {}
        if b.get("heartbeat"):
            beat = _heartbeat(store, b["heartbeat"], now)
        elif b.get("log"):
            beat = _log_beat(lines, b["log"])
        d["beat_ms"] = int((now - beat["at"]).total_seconds() * 1000) if beat.get("at") else None
        d["beat_text"] = beat.get("text", "")
        d["beat_counters"] = beat.get("counters", {})
        w = _written(lines, r.get("written", default_written)) if lines else {}
        d["written"], d["written_at"] = w.get("text", ""), (w["at"].strftime("%Y-%m-%d %H:%M:%S") if w.get("at") else None)
        tag, why = "", ""
        if d["state"] in ("failed", "lost"):
            tag, why = "FAIL", "the last run " + ("exited with an error" if d["state"] == "failed" else "never reported an end")
        elif d["state"] == "late":
            tag, why = "WARN", "should have started and did not"
        if b and session and d["state"] == "running" and not tag:
            limit_ms = max(10_000, 4000 * float(b.get("every_s", 15)))
            if d["beat_ms"] is None:
                tag, why = "WARN", "no heartbeat found"
            elif d["beat_ms"] > limit_ms:
                tag, why = "WARN", f"no beat for {fmt_ms(d['beat_ms'])} (expected every {fmt_ms(1000 * float(b.get('every_s', 15)))})"
        seg = r.get("pace")
        d["pace_seg"] = seg
        if seg and session and not tag and summary and 0 <= slot:
            prof = (summary.get("profile") or {}).get(seg) or (summary.get("profile_today") or {}).get(seg)
            ticks = d["beat_counters"].get("ticks")
            if prof and ticks is not None and slot >= 3:                 # after the first 15 minutes
                expected = prof[min(slot, len(prof) - 1)] / max(1, len(pace_jobs.get(seg, [])))
                share = ticks / expected if expected else None
                d["pace"] = None if share is None else round(share, 3)
                if share is not None and share < PACE_WARN:
                    tag, why = "WARN", f"{share:.0%} of the usual ticks by this time of day"
                elif share is not None:
                    tag, why = "PASS", f"{share:.0%} of the usual ticks by this time of day"
        if not tag and d["state"] in ("ok", "running"):
            tag, why = "PASS", "running, beating" if d["state"] == "running" and b else "last run ok"
        d["check_tag"], d["check_text"] = tag, why
        out.append(d)
    return out


def data_health(lake: Path, jobs: list, now: Optional[datetime] = None) -> dict:
    """The Data health panel: the newest tick_stats summary (the last session against the 20 before it, slow and missing instruments) and, in the
    session, today's ticks so far (the feeds' own counters) against the usual cumulative ticks at this time of day."""
    now = now or datetime.now(timezone.utc)
    s = latest_summary(lake)
    pace = {}
    if s and in_session(now):
        slot = (now.hour * 60 + now.minute - SESSION_UTC[0]) // 5
        for seg in ("fo", "eq"):
            prof = (s.get("profile") or {}).get(seg) or (s.get("profile_today") or {}).get(seg)
            counts = [j["beat_counters"]["ticks"] for j in jobs if j.get("pace_seg") == seg and (j.get("beat_counters") or {}).get("ticks") is not None]
            if prof and counts and slot >= 0:
                exp = prof[min(slot, len(prof) - 1)]
                total = int(sum(counts))
                pace[seg] = {"ticks": total, "expected": exp, "share": round(total / exp, 3) if exp else None}
    return {"summary": s, "pace": pace, "now": now.strftime("%Y-%m-%d %H:%M:%S")}
