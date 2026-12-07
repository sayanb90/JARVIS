"""python -m ops repro: re-run a job's code from this checkout against prod's data, writing only to a scratch folder (SCRUM-266).

  python -m ops repro job <name> [--timeout 60] [--memray]       # a cron job's own command (its --shell body in deploy/crontab)
  python -m ops repro cmd [--timeout 60] [--memray] -- <argv...> # any command, e.g.  -- python -m signals run --from 2026-11-03

Used to see a failure happen again, and then to check a fix on a branch, before a PR.  Each run gets its own folder
/var/tmp/vision/repro/<UTC time>-<label>/ with:
  repro.json     the command, the settings it ran with, exit code, wall time, peak memory (getrusage of the children), the last traceback
  output.log     everything the command printed
  root/          JARVIS_ROOT and the working directory of the run: logs and anything else written "into the repo" land here
                 (deploy/, data/ and .venv/ in it are links to this checkout's)
  store/         JARVIS_SIGNAL_STORE for the run: every signal output lands here
  memray.bin     with --memray (python -m commands only): the allocation profile; `python -m memray flamegraph memray.bin` draws it
The code is this checkout's (a branch with a fix), the lake is prod's, read in place (JARVIS_LAKE; Vision can read it, not write it, so a
job that writes the lake fails on a permission error rather than changing prod).  JARVIS_ENV=/dev/null: no tokens, so a job that calls
Upstox fails at login.  Jobs with a live beat in deploy/jobs.toml (feeds, engines, paper trader) are refused: they belong to the session.

Heavy: refused during the market session (03:40-10:05 UTC on weekdays), while signal-backfill runs, or under 6 GB available (ops/curfew.py;
the guard hook says the same; the user slice caps memory at 6 GB).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ops import curfew

SCRATCH = Path("/var/tmp/vision/repro")
PROD_ROOT = Path("/home/tradestone/JARVIS")
TRACE_LINES = 200
CLONE = Path(__file__).resolve().parents[1]


class ReproError(Exception):
    """A repro that cannot start, with a message for the user."""


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def job_body(name: str, root: Path) -> str:
    """The --shell body of a job in `root`'s deploy/crontab (else this checkout's), as cron would run it.  Live-beat jobs are refused."""
    from data_layer import jobrun, jobwatch
    jobs = jobrun.load_crontab(root) or jobrun.load_crontab(CLONE)
    job = next((j for j in jobs if j.name == name), None)
    if job is None:
        raise ReproError(f"no job {name!r} in deploy/crontab")
    reg = jobwatch.registry(root) or jobwatch.registry(CLONE)
    if isinstance(reg.get(name), dict) and reg[name].get("beat"):
        raise ReproError(f"{name} is a live job (it has a beat in deploy/jobs.toml): not reproduced outside the session")
    m = re.search(r"--shell\s+'(.*)'\s*(?:>>?.*)?$", job.command)
    if not m:
        raise ReproError(f"{name}'s cron line is not wrapped (--shell '...'): nothing to reproduce")
    return m.group(1)


def last_traceback(text: str) -> Optional[str]:
    i = text.rfind("Traceback (most recent call last):")
    if i < 0:
        return None
    return "\n".join(text[i:].splitlines()[:TRACE_LINES])


def run_dir(label: str, base: Path = SCRATCH, now: Optional[datetime] = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", label)[:60].strip("-") or "run"
    d = base / f"{(now or _now()):%Y%m%d-%H%M%S}-{safe}"
    for sub in ("root/logs", "store", "tmp"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    for name in ("deploy", "data", ".venv"):                    # a job body's relative paths (deploy/..., data/..., .venv/bin/python) resolve
        if (CLONE / name).exists() and not (d / "root" / name).exists():
            (d / "root" / name).symlink_to(CLONE / name)
    return d


def child_env(d: Path, lake: Path, base: Optional[dict] = None) -> dict:
    env = dict(os.environ if base is None else base)
    env.update({"JARVIS_ROOT": str(d / "root"), "JARVIS": str(CLONE), "JARVIS_LAKE": str(lake), "JARVIS_SIGNAL_STORE": str(d / "store"),
                "JARVIS_ENV": "/dev/null", "TMPDIR": str(d / "tmp"), "PYTHONPATH": str(CLONE), "JARVIS_LIVE_ORDERS": "0",
                "PATH": f"{CLONE / '.venv/bin'}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}"})
    return env


def with_memray(argv: list[str], d: Path) -> list[str]:
    """`python -m mod args` -> `python -m memray run -o <d>/memray.bin -m mod args`."""
    if len(argv) >= 3 and Path(argv[0]).name.startswith("python") and argv[1] == "-m":
        return [argv[0], "-m", "memray", "run", "--quiet", "-o", str(d / "memray.bin"), "-m", *argv[2:]]
    raise ReproError("--memray needs a `python -m <module> ...` command")


def execute(argv: list[str], d: Path, env: dict, timeout_s: float, popen=subprocess.Popen) -> dict:
    """Run argv in its own process group, output into d/output.log; kill the group at the timeout."""
    t0 = time.monotonic()
    timed_out = False
    with open(d / "output.log", "wb") as out:
        p = popen(argv, cwd=str(d / "root"), env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        while True:                     # os.wait4: this child's own peak RSS (with the descendants it waited for), not this process's history
            pid, status, usage = os.wait4(p.pid, os.WNOHANG)
            if pid:
                break
            if not timed_out and time.monotonic() - t0 > timeout_s:
                timed_out = True
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(0.05)
        code = os.waitstatus_to_exitcode(status)
        p.returncode = code             # reaped here, so Popen must not wait for it again
    text = (d / "output.log").read_text(errors="replace")
    return {"exit_code": code, "timed_out": timed_out, "wall_s": round(time.monotonic() - t0, 1),
            "peak_rss_mb": round(usage.ru_maxrss / 1024, 1), "traceback": last_traceback(text),
            "output_tail": "\n".join(text.splitlines()[-40:])}


def written(d: Path) -> dict:
    out = {}
    for sub in ("store", "root"):
        files = [Path(dp) / n for dp, _, names in os.walk(d / sub) for n in names              # os.walk does not enter the links
             if not (Path(dp) / n).is_symlink()]
        out[sub] = {"files": len(files), "bytes": sum(p.stat().st_size for p in files)}
    return out


def repro(label: str, argv: list[str], *, lake: Path, timeout_min: float = 60, memray: bool = False, base: Path = SCRATCH,
          now: Optional[datetime] = None, refusal=None, popen=subprocess.Popen) -> tuple[Path, dict]:
    now = now or _now()
    why = (refusal or curfew.heavy_refusal)(now)
    if why:
        raise ReproError(f"refused: {why}")
    d = run_dir(label, base, now)
    if memray:
        argv = with_memray(argv, d)
    env = child_env(d, lake)
    rec = {"label": label, "command": argv, "started": now.isoformat(timespec="seconds"), "code_from": str(CLONE),
           "settings": {k: env[k] for k in ("JARVIS_ROOT", "JARVIS_LAKE", "JARVIS_SIGNAL_STORE", "JARVIS_ENV", "TMPDIR")}}
    rec.update(execute(argv, d, env, timeout_min * 60, popen))
    rec["written"] = written(d)
    if memray and (d / "memray.bin").exists():
        rec["memray"] = str(d / "memray.bin")
    (d / "repro.json").write_text(json.dumps(rec, indent=1) + "\n")
    return d, rec


def summary(d: Path, rec: dict) -> str:
    lines = [f"repro {rec['label']}: exit {rec['exit_code']}" + (" (timed out, killed)" if rec["timed_out"] else "")
             + f" in {rec['wall_s']} s, peak {rec['peak_rss_mb']} MB", f"  folder {d}",
             f"  wrote {rec['written']['store']['files']} file(s) to its store, {rec['written']['root']['files']} under its root"]
    if rec.get("traceback"):
        lines += ["  last traceback:"] + ["    " + x for x in rec["traceback"].splitlines()[-25:]]
    elif rec["exit_code"]:
        lines += ["  last output:"] + ["    " + x for x in rec["output_tail"].splitlines()[-15:]]
    if rec.get("memray"):
        lines.append(f"  memray: python -m memray flamegraph {rec['memray']}")
    return "\n".join(lines)


def default_lake() -> Path:
    from data_layer import lake as lake_mod
    if os.environ.get("JARVIS_LAKE"):
        return Path(os.environ["JARVIS_LAKE"])
    return PROD_ROOT / "lake" if (PROD_ROOT / "lake").is_dir() else Path(lake_mod.LAKE_DIR)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ops repro", description="re-run a job's code against prod data, writing to scratch only")
    sub = ap.add_subparsers(dest="what", required=True)
    for name in ("job", "cmd"):
        p = sub.add_parser(name)
        if name == "job":
            p.add_argument("name")
        p.add_argument("--timeout", type=float, default=60, help="minutes (default 60); the process group is killed after it")
        p.add_argument("--memray", action="store_true", help="profile allocations (python -m commands)")
        p.add_argument("--root", default=str(PROD_ROOT), help="whose deploy/crontab names the job (default the prod checkout)")
        if name == "cmd":
            p.add_argument("argv", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    try:
        if a.what == "job":
            label, cmd = a.name, ["bash", "-c", job_body(a.name, Path(a.root))]
        else:
            cmd = a.argv[1:] if a.argv[:1] == ["--"] else a.argv
            if not cmd:
                ap.error("cmd needs a command after --")
            label = " ".join(Path(x).name for x in cmd[:4])
        d, rec = repro(label, cmd, lake=default_lake(), timeout_min=a.timeout, memray=a.memray)
    except ReproError as e:
        print(f"ops repro: {e}", file=sys.stderr)
        return 3
    print(summary(d, rec))
    return 0 if rec["exit_code"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
