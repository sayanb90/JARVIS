"""python -m ops doctor: one read-only health check of the box, for Vision and for people (SCRUM-264).

  python -m ops doctor [--pre-market | --in-session | --after-close | --post-release] [--json]

One PASS / WARN / FAIL line per check.  Exit 0 when all pass, 1 on any FAIL, 2 on WARN only.  A check that cannot run is a WARN, never a
PASS: "nothing ran, so nothing failed" is not a pass.

  session    is today a trading day (data_layer.market_calendar)
  services   jarvis-feed and jarvis-viewer active (vision-priv services)
  cron       installed crontab matches deploy/crontab, no /home/jarvis, PATH= and JARVIS= right (vision-priv cron-check)
  jobs       every cron job's last run, from logs/jobs/runs.jsonl (data_layer.jobrun + data_layer.jobwatch: failed, lost, late)
  live       in the session: every job with a beat in deploy/jobs.toml is running and beating (engines, feeds, paper trader)
  data       today's ticks (lake/ticks/segment=fo/date=D) exist and are fresh in the session; the live signal table has files
  disk       free space where the lake, the store and /var/tmp are
  memory     MemAvailable, and the five largest processes
  readable   recent files under lake/, store/ and logs/ this user cannot read (a writer that creates 0600 files hides them from Vision)
  audit      Vision's own privileged calls in the last 24 h (logs/vision/actions.jsonl) and the guard's refusals (/var/tmp/vision/guard.log)

It reads small files only (heartbeats, log tails, runs.jsonl, directory listings of today's partitions), never tick or signal data.
Processes are seen through /proc, so it works for a user other than the one running the jobs (os.kill(pid, 0) does not).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

PRIV = "/usr/local/sbin/vision-priv"
SVC_USER = "tradestone"         # the wrapper runs as this user; sudo needs -u (sudo-rs has no runas_default)
PROD_ROOT = Path("/home/tradestone/JARVIS")
GUARD_LOG = Path("/var/tmp/vision/guard.log")
DISK_FAIL_GB, DISK_WARN_GB, DISK_WARN_SHARE = 5.0, 20.0, 0.10
MEM_FAIL_GB, MEM_WARN_GB = 2.0, 4.0
TICKS_STALE_S = 300                     # in the session, today's newest tick file older than this is a FAIL
READABLE_SCAN_MAX = 200_000             # files looked at by the readable check, at most
MODES = {
    "all": ("session", "services", "cron", "jobs", "live", "data", "disk", "memory", "readable", "audit"),
    "pre-market": ("session", "services", "cron", "jobs", "disk", "memory", "readable", "audit"),
    "in-session": ("session", "services", "jobs", "live", "data", "disk", "memory"),
    "after-close": ("session", "services", "cron", "jobs", "data", "disk", "memory", "readable", "audit"),
    "post-release": ("session", "services", "cron", "jobs", "live", "data", "disk", "memory"),
}


@dataclass
class Check:
    name: str
    status: str                         # PASS, WARN or FAIL
    detail: str
    items: list = field(default_factory=list)


@dataclass
class Ctx:
    root: Path                          # the prod checkout (logs/, deploy/ of the running jobs)
    lake: Path
    store: Path
    now: datetime                       # aware, UTC
    proc: Path = Path("/proc")
    meminfo: Path = Path("/proc/meminfo")
    guard_log: Path = GUARD_LOG
    tmp: Path = Path("/var/tmp")
    run: Callable = subprocess.run      # for the vision-priv calls

    @property
    def naive(self) -> datetime:
        return self.now.astimezone(timezone.utc).replace(tzinfo=None)


# ------------------------------------------------------------------------------------------------------------------- helpers
def pid_alive(proc: Path) -> Callable:
    """A pid check through /proc that works across users (a zombie is not alive)."""
    def alive(pid) -> bool:
        try:
            stat = (proc / str(int(pid)) / "stat").read_text()
        except (OSError, TypeError, ValueError):
            return False
        try:
            return stat.rsplit(")", 1)[1].split()[0] != "Z"
        except IndexError:
            return True
    return alive


def _priv(ctx: Ctx, verb: str) -> tuple[Optional[int], str]:
    """(exit code, output) of `sudo -n -u tradestone vision-priv <verb>`, or (None, why) when it could not be called."""
    try:
        r = ctx.run(["sudo", "-n", "-u", SVC_USER, PRIV, verb], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"{type(e).__name__}: {e}"
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


def _session_day(ctx: Ctx):
    from data_layer import market_calendar as mc
    return mc.status(ctx.naive.date(), "NSE", mc.load(ctx.lake), today=ctx.naive.date())


def _job_rows(ctx: Ctx) -> list[dict]:
    from data_layer import jobrun, jobwatch
    jobs = jobrun.load_crontab(ctx.root) or jobrun.load_crontab()       # the prod checkout's deploy/crontab, else this checkout's
    states = jobrun.states(jobs, jobrun.load_runs(ctx.root), now=ctx.naive, root=ctx.root, pid_alive=pid_alive(ctx.proc))
    return jobwatch.annotate(states, ctx.root, ctx.store, ctx.lake, now=ctx.now)


def _in_session(ctx: Ctx) -> bool:
    from data_layer import jobwatch
    return jobwatch.in_session(ctx.now)


# ------------------------------------------------------------------------------------------------------------------- checks
def check_session(ctx: Ctx) -> Check:
    d = _session_day(ctx)
    if d.state == "unknown":
        return Check("session", "WARN", f"{d}: the calendar cannot say; checks assume a trading day")
    return Check("session", "PASS", str(d))


def _priv_check(ctx: Ctx, name: str, verb: str) -> Check:
    code, out = _priv(ctx, verb)
    last = out.splitlines()[-6:] if out else []
    if code == 0:
        return Check(name, "PASS", f"vision-priv {verb}: ok", last)
    if code == 1:
        return Check(name, "FAIL", f"vision-priv {verb} reported a problem", out.splitlines()[-20:])
    return Check(name, "WARN", f"not checked: vision-priv {verb} could not run ({out.splitlines()[-1] if out else code})")


def check_services(ctx: Ctx) -> Check:
    return _priv_check(ctx, "services", "services")


def check_cron(ctx: Ctx) -> Check:
    return _priv_check(ctx, "cron", "cron-check")


def check_jobs(ctx: Ctx) -> Check:
    rows = _job_rows(ctx)
    bad = [f"{r['name']}: {r['state']} ({r['check_text']})" + (f", exit {r['exit_code']}" if r.get("exit_code") not in (None, 0) else "")
           for r in rows if r["state"] in ("failed", "lost", "late")]
    tracked = sum(bool(r.get("last_start")) for r in rows)
    if not tracked:
        return Check("jobs", "WARN", f"no job has a run in {ctx.root / 'logs/jobs/runs.jsonl'}: nothing to judge")
    if bad:
        return Check("jobs", "WARN", f"{len(bad)} of {len(rows)} jobs need attention", bad)
    return Check("jobs", "PASS", f"{len(rows)} jobs, none failed, lost or late")


def check_live(ctx: Ctx) -> Check:
    if not _in_session(ctx):
        return Check("live", "PASS", "not in the session: live processes are not expected")
    if not _session_day(ctx).expects_data:
        return Check("live", "PASS", "not a trading day")
    from data_layer import jobwatch
    reg = jobwatch.registry(ctx.root)
    beat_jobs = {n for n, r in reg.items() if isinstance(r, dict) and r.get("beat")}
    rows = [r for r in _job_rows(ctx) if r["name"] in beat_jobs]
    bad = [f"{r['name']}: {r['state']}" + (f", {r['check_text']}" if r["check_text"] else "")
           for r in rows if r["state"] != "running" or r["check_tag"] in ("WARN", "FAIL")]
    if not rows:
        return Check("live", "WARN", "deploy/jobs.toml names no job with a beat")
    if bad:
        return Check("live", "FAIL", f"{len(bad)} of {len(rows)} live jobs not running or not beating", bad)
    return Check("live", "PASS", f"{len(rows)} live jobs running and beating", [f"{r['name']}: {r['beat_text']}" for r in rows if r["beat_text"]])


def _files(d: Path) -> list[Path]:
    out = []
    for dirpath, _, names in os.walk(d):
        out.extend(Path(dirpath) / n for n in names)
    return out


def check_data(ctx: Ctx) -> Check:
    day = _session_day(ctx)
    if not day.expects_data:
        return Check("data", "PASS", f"{day}: no data expected today")
    m = ctx.naive.hour * 60 + ctx.naive.minute
    if m < 3 * 60 + 50:
        return Check("data", "PASS", "before 03:50 UTC: no ticks expected yet")
    d = ctx.naive.date().isoformat()
    ticks = ctx.lake / "ticks" / "segment=fo" / f"date={d}"
    live = ctx.store / "live" / f"date={d}"
    files = _files(ticks) if ticks.is_dir() else []
    if not files:
        return Check("data", "FAIL", f"no tick files in {ticks}")
    items = [f"ticks: {len(files)} files under {ticks}"]
    newest = max(f.stat().st_mtime for f in files)
    age = ctx.now.timestamp() - newest
    lfiles = _files(live) if live.is_dir() else []
    items.append(f"live signals: {len(lfiles)} files under {live}")
    if _in_session(ctx) and age > TICKS_STALE_S:
        return Check("data", "FAIL", f"newest tick file is {age / 60:.0f} min old in the session", items)
    if not lfiles:
        return Check("data", "WARN", f"ticks are there, but the live signal table {live} has no files", items)
    return Check("data", "PASS", f"today's ticks and live signal rows are there (newest tick file {age:.0f} s old)", items)


def check_disk(ctx: Ctx) -> Check:
    worst, items = "PASS", []
    seen = set()
    for label, p in (("lake", ctx.lake), ("store", ctx.store), ("tmp", ctx.tmp)):
        try:
            u = shutil.disk_usage(p)
            dev = os.stat(p).st_dev
        except OSError as e:
            items.append(f"{label}: {p} unreadable ({e.strerror})")
            worst = "WARN" if worst == "PASS" else worst
            continue
        free = u.free / 1024 ** 3
        share = u.free / u.total if u.total else 0
        tag = "FAIL" if free < DISK_FAIL_GB else "WARN" if free < DISK_WARN_GB or share < DISK_WARN_SHARE else "PASS"
        if dev not in seen or tag != "PASS":
            items.append(f"{label}: {free:.1f} GB free ({share:.0%}) at {p}")
        seen.add(dev)
        if tag == "FAIL" or (tag == "WARN" and worst == "PASS"):
            worst = tag
    return Check("disk", worst, {"PASS": "enough free space", "WARN": "disk getting full", "FAIL": "disk nearly full"}[worst], items)


def _top_rss(proc: Path, n: int = 5) -> list[str]:
    out = []
    for p in proc.glob("[0-9]*"):
        try:
            kb = next(int(x.split()[1]) for x in (p / "status").read_text().splitlines() if x.startswith("VmRSS:"))
            cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except (OSError, StopIteration, ValueError, IndexError):
            continue
        out.append((kb, p.name, cmd))
    return [f"{kb / 1024 ** 2:.2f} GB  pid {pid}  {cmd[:100]}" for kb, pid, cmd in sorted(out, reverse=True)[:n]]


def check_memory(ctx: Ctx) -> Check:
    from ops.curfew import mem_available_gb
    free = mem_available_gb(ctx.meminfo)
    top = _top_rss(ctx.proc)
    if free is None:
        return Check("memory", "WARN", f"MemAvailable unreadable ({ctx.meminfo})", top)
    tag = "FAIL" if free < MEM_FAIL_GB else "WARN" if free < MEM_WARN_GB else "PASS"
    return Check("memory", tag, f"{free:.1f} GB available", top)


def check_readable(ctx: Ctx) -> Check:
    since = ctx.now.timestamp() - 86400
    recent = {(ctx.naive.date() - timedelta(days=k)).isoformat() for k in (0, 1)}
    hidden, seen = [], 0
    for base in (ctx.lake, ctx.store, ctx.root / "logs"):
        if not base.is_dir():
            continue
        for dirpath, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if not (d.startswith("date=") and d[5:15] not in recent)]       # old partitions are not re-read
            for n in names:
                if n.startswith(".env"):
                    continue
                seen += 1
                f = Path(dirpath) / n
                try:
                    if f.stat().st_mtime >= since and not os.access(f, os.R_OK):
                        hidden.append(str(f))
                except OSError:
                    continue
                if seen >= READABLE_SCAN_MAX:
                    break
            if seen >= READABLE_SCAN_MAX:
                break
    if hidden:
        return Check("readable", "WARN", f"{len(hidden)} file(s) written in the last 24 h are unreadable to {_user()}: "
                     "their writer creates them without read access for others (fix: chmod 0644 before the rename, in a PR)", hidden[:20])
    return Check("readable", "PASS", f"all {seen} recent files looked at are readable" + (" (scan capped)" if seen >= READABLE_SCAN_MAX else ""))


def _user() -> str:
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return str(os.getuid())


def _jsonl_since(path: Path, since: datetime) -> list[dict]:
    out = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
            at = datetime.fromisoformat(str(rec.get("at", "")).replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            continue
        at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        if at >= since:
            out.append(rec)
    return out


def check_audit(ctx: Ctx) -> Check:
    since = ctx.now - timedelta(hours=24)
    acts = _jsonl_since(ctx.root / "logs/vision/actions.jsonl", since)
    denies = [r for r in _jsonl_since(ctx.guard_log, since) if r.get("decision") == "deny"]
    items = [f"{r['at']}  {r.get('verb')} {r.get('job', '')}  approved={r.get('approved')}  exit {r.get('code')}" for r in acts[-20:]]
    items += [f"guard refused: {str(r.get('command', ''))[:120]}  ({str(r.get('reason', ''))[:80]})" for r in denies[-10:]]
    failed = [r for r in acts if r.get("code") not in (0, None)]
    return Check("audit", "PASS", f"last 24 h: {len(acts)} vision-priv call(s) ({len(failed)} non-zero), {len(denies)} guard refusal(s)", items)


CHECKS = {"session": check_session, "services": check_services, "cron": check_cron, "jobs": check_jobs, "live": check_live,
          "data": check_data, "disk": check_disk, "memory": check_memory, "readable": check_readable, "audit": check_audit}


def run_checks(ctx: Ctx, mode: str = "all") -> list[Check]:
    out = []
    for name in MODES[mode]:
        try:
            out.append(CHECKS[name](ctx))
        except Exception as e:                                       # noqa: BLE001 - a check that cannot run is a WARN
            out.append(Check(name, "WARN", f"could not run: {type(e).__name__}: {e}"))
    return out


def exit_code(checks: list[Check]) -> int:
    tags = {c.status for c in checks}
    return 1 if "FAIL" in tags else 2 if "WARN" in tags else 0


def render(checks: list[Check], ctx: Ctx, mode: str) -> str:
    lines = [f"ops doctor ({mode})  {ctx.now:%Y-%m-%d %H:%M:%S} UTC  root {ctx.root}"]
    for c in checks:
        lines.append(f"{c.status:<4}  {c.name:<9} {c.detail}")
        lines += [f"            {x}" for x in c.items]
    n = {t: sum(c.status == t for c in checks) for t in ("PASS", "WARN", "FAIL")}
    lines.append(f"{n['PASS']} pass, {n['WARN']} warn, {n['FAIL']} fail")
    return "\n".join(lines)


def default_ctx(now: Optional[datetime] = None) -> Ctx:
    from data_layer import lake as lake_mod
    from signals.__main__ import default_store
    root = Path(os.environ.get("JARVIS_PROD_ROOT") or PROD_ROOT)
    if not root.is_dir():
        root = lake_mod.ROOT
    return Ctx(root=root, lake=Path(lake_mod.LAKE_DIR), store=default_store(), now=now or datetime.now(timezone.utc))


def unset_paths() -> list[str]:
    """Path variables a run from a clone (not the prod checkout itself) must set, so that it reads prod's data."""
    from data_layer import lake as lake_mod
    root = Path(os.environ.get("JARVIS_PROD_ROOT") or PROD_ROOT)
    if not root.is_dir() or lake_mod.ROOT.resolve() == root.resolve():
        return []
    return [v for v in ("JARVIS_LAKE", "JARVIS_SIGNAL_STORE") if not os.environ.get(v)]


def main(argv: Optional[list[str]] = None, ctx: Optional[Ctx] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ops doctor", description="read-only health check of the box")
    g = ap.add_mutually_exclusive_group()
    for m in ("pre-market", "in-session", "after-close", "post-release"):
        g.add_argument(f"--{m}", dest="mode", action="store_const", const=m)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    mode = a.mode or "all"
    if ctx is None:
        missing = unset_paths()
        if missing:
            print(f"ops doctor: {' and '.join(missing)} not set. Run from a clone, the code would read the clone's own empty "
                  "lake or the default store instead of prod's. Set them as /etc/cron.d/vision does.", file=sys.stderr)
            return 2
        ctx = default_ctx()
    checks = run_checks(ctx, mode)
    if a.json:
        print(json.dumps({"mode": mode, "at": ctx.now.isoformat(timespec="seconds"), "exit": exit_code(checks),
                          "checks": [asdict(c) for c in checks]}, indent=1))
    else:
        print(render(checks, ctx, mode))
    return exit_code(checks)


if __name__ == "__main__":
    sys.exit(main())
