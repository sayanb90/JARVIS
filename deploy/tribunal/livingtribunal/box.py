"""One command, as one user, in a sandbox that the operating system enforces.

Every agent turn and every task script goes through here: a transient systemd service with a read-only system, no new privileges (nothing
in it can become another user), its own /tmp and its own process list, a memory and a time limit.  What it may write is listed by path.
The caller is root; nothing in here runs a shell.
"""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

START = "/usr/bin/systemd-run"
ALWAYS = ("ProtectSystem=strict", "NoNewPrivileges=yes", "CapabilityBoundingSet=", "RestrictSUIDSGID=yes", "PrivateTmp=yes", "PrivatePIDs=yes",
          "MemorySwapMax=0", "TasksMax=512", "CPUQuota=150%", "CPUWeight=20", "IOWeight=20", "UMask=0022")
SHARED_TMP = ("/tmp", "/var/tmp")               # PrivateTmp puts empty folders over these
SOCKETS = ("/run/user", "/run/dbus")            # through these, a user's own service manager would start things outside the box


@dataclass(frozen=True)
class Spec:
    user: str
    argv: tuple
    minutes: float
    cwd: str = "/"
    memory: str = "5G"
    write: tuple = ()                           # the only paths it can write, /tmp apart
    hide: tuple = ()                            # paths it cannot open at all
    bind: tuple = ()                            # (source, target) pairs, read-only
    homes: str = "read-only"                    # ProtectHome: read-only, or tmpfs (nobody's home exists)
    network: bool = True
    env: dict = field(default_factory=dict)
    env_file: str | None = None                 # read by systemd as root: a token never stands on a command line


@dataclass(frozen=True)
class Result:
    code: int
    out: str
    err: str
    seconds: float

    @property
    def ok(self) -> bool:
        return self.code == 0


def _in_tmp(p: str) -> bool:
    """Such a folder does not exist in the box unless the real one is bound into it; ReadWritePaths alone then stops the start (exit 226)."""
    return any(str(p).startswith(t + "/") for t in SHARED_TMP)


def command(spec: Spec) -> list[str]:
    for p in (*spec.write, *spec.hide, *(x for pair in spec.bind for x in pair)):
        if not str(p).startswith("/") or any(c in str(p) for c in " :\n\"'\\%"):
            raise ValueError(f"a path the sandbox cannot take: {p!r}")
    if not str(spec.argv[0]).startswith("/"):   # systemd would look it up in its own folders, not in the PATH of spec.env
        raise ValueError(f"the program needs its full path: {spec.argv[0]!r}")
    props = [*ALWAYS, f"ProtectHome={spec.homes}", f"MemoryMax={spec.memory}", f"RuntimeMaxSec={int(spec.minutes * 60)}",
             *(["PrivateNetwork=yes"] if not spec.network else []),
             *(f"BindPaths={p}:{p}" if _in_tmp(p) else f"ReadWritePaths={p}" for p in spec.write),
             *(f"InaccessiblePaths=-{p}" for p in (*SOCKETS, *spec.hide)),
             *(f"BindReadOnlyPaths={a}:{b}" for a, b in spec.bind),
             *([f"EnvironmentFile={spec.env_file}"] if spec.env_file else [])]
    return [START, "--quiet", "--wait", "--pipe", "--collect", "--service-type=exec", "--expand-environment=no",
            f"--uid={spec.user}", f"--working-directory={spec.cwd}", *(a for p in props for a in ("-p", p)),
            *(f"--setenv={k}={v}" for k, v in sorted(spec.env.items())), "--", *map(str, spec.argv)]


def run(spec: Spec, stdin: str = "") -> Result:
    t0 = time.monotonic()
    try:
        p = subprocess.run(command(spec), input=stdin, capture_output=True, text=True, errors="replace", timeout=spec.minutes * 60 + 90)
    except subprocess.TimeoutExpired as e:      # systemd ends the service itself at RuntimeMaxSec; this is for a systemd that hangs
        out = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return Result(124, out, "no answer from the sandbox in time", time.monotonic() - t0)
    except OSError as e:
        return Result(127, "", f"{type(e).__name__}: {e}", time.monotonic() - t0)
    return Result(p.returncode, p.stdout, p.stderr, time.monotonic() - t0)


def secret_files(shared: Path) -> tuple:
    """The settings files with keys next to the shared data, backups included.  An odd name is not skipped: command() then refuses to run."""
    return tuple(sorted(str(p) for p in Path(shared).glob(".env*")))
