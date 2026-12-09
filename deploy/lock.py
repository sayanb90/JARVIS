"""The dependency lock (SCRUM-280): requirements.lock pins every package, transitive ones and the test tools included, for the
interpreter prod runs (Python 3.14 on Linux).  CI and deploy/release.sh both install it, so CI tests the packages prod runs.

requirements.txt and requirements-dev.txt stay the files people edit (minimums, and caps such as opentelemetry-api<1.46); this script
turns them into the lock.  It needs no extra tool: pip resolves without installing (`pip install --dry-run --report`).

  python deploy/lock.py                  # re-resolve, keeping every current pin that still fits (a new package gets its newest version)
  python deploy/lock.py --upgrade        # re-resolve from scratch: the newest versions inside the bounds
  python deploy/lock.py --seed FREEZE    # keep the versions of a `pip freeze` file where they fit (the first lock: prod's venv)
  python deploy/lock.py --check          # exit 1 when the lock misses a requirement or breaks one of its bounds (no network)

Run it with the interpreter prod runs (the repository's .venv on the VPS); the header records which one resolved the lock.
"""
from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "requirements.lock"
INPUTS = (ROOT / "requirements.txt", ROOT / "requirements-dev.txt")


def requirements(paths=INPUTS) -> list[Requirement]:
    """Every requirement named in the input files (`-r` includes are the other input file, already listed)."""
    out = []
    for p in paths:
        for line in Path(p).read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if line and not line.startswith("-"):
                out.append(Requirement(line))
    return out


def read_pins(path: Path) -> dict[str, str]:
    """name -> version of every `name==version` line (a lock or a pip freeze file)."""
    pins = {}
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "==" in line and not line.startswith("-"):
            name, version = line.split("==", 1)
            pins[canonicalize_name(name.split("[", 1)[0])] = version.split(";", 1)[0].strip()
    return pins


def problems(reqs: list[Requirement], pins: dict[str, str]) -> list[str]:
    """What is wrong with `pins` against `reqs`: a requirement with no pin, or a pin outside the requirement's bounds."""
    out = []
    for r in reqs:
        if r.marker is not None and not r.marker.evaluate():
            continue
        v = pins.get(canonicalize_name(r.name))
        if v is None:
            out.append(f"{r.name}: required by the inputs but not in the lock")
        elif r.specifier and not r.specifier.contains(v, prereleases=True):
            out.append(f"{r.name}: the lock pins {v}, outside {r.specifier}")
    return out


def resolve(constraints: dict[str, str]) -> dict[str, str]:
    """The full set pip would install from the inputs on this interpreter, preferring the versions in `constraints` that still fit."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        cmd = [sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed", "--quiet", "--report", str(report),
               "-r", str(INPUTS[1])]
        if constraints:
            # a pin that no longer fits an input's bound is dropped, not forced: the inputs win.  Pins of packages nothing needs any
            # more are ignored by pip.
            reqs = requirements()
            keep = {n: v for n, v in constraints.items() if not problems([r for r in reqs if canonicalize_name(r.name) == n], {n: v})}
            cons = Path(tmp) / "constraints.txt"
            cons.write_text("".join(f"{n}=={v}\n" for n, v in sorted(keep.items())))
            cmd += ["-c", str(cons)]
        if subprocess.run(cmd).returncode != 0:
            raise SystemExit("pip could not resolve the inputs with the current pins: run with --upgrade, or relax a bound")
        data = json.loads(report.read_text())
    return {canonicalize_name(i["metadata"]["name"]): i["metadata"]["version"] for i in data["install"]}


def render(pins: dict[str, str], how: str) -> str:
    head = [
        "# requirements.lock: every package CI and the VPS install, pinned (SCRUM-280).  Do not edit by hand: change",
        "# requirements.txt or requirements-dev.txt, then regenerate with the interpreter prod runs:",
        "#   .venv/bin/python deploy/lock.py            (keeps current pins; --upgrade for the newest versions)",
        f"# resolved by {how} on Python {platform.python_version()} ({sys.platform}, {platform.machine()})",
        "",
    ]
    return "\n".join(head + [f"{n}=={v}" for n, v in sorted(pins.items())]) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python deploy/lock.py", description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--upgrade", action="store_true", help="ignore the current pins")
    g.add_argument("--seed", type=Path, help="a pip freeze file whose versions are kept where they fit")
    g.add_argument("--check", action="store_true", help="only check the lock against the inputs (no network)")
    a = ap.parse_args(argv)
    if a.check:
        bad = problems(requirements(), read_pins(LOCK)) if LOCK.exists() else [f"{LOCK.name} does not exist"]
        print("\n".join(bad) if bad else f"{LOCK.name}: every requirement pinned inside its bounds")
        return 1 if bad else 0
    current = {} if a.upgrade else read_pins(a.seed) if a.seed else read_pins(LOCK) if LOCK.exists() else {}
    pins = resolve(current)
    bad = problems(requirements(), pins)
    if bad:
        print("\n".join(bad), file=sys.stderr)
        return 1
    how = "deploy/lock.py --upgrade" if a.upgrade else f"deploy/lock.py --seed {a.seed.name}" if a.seed else "deploy/lock.py"
    LOCK.write_text(render(pins, how))
    print(f"{LOCK.name}: {len(pins)} packages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
