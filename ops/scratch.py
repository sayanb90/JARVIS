"""Clear Vision's finished test folders (SCRUM-432).

    python -m ops.scratch [--apply]         # without --apply it only says what would go

pytest keeps the files of its last runs in `pytest-of-<user>/`.  Vision runs parts of the suite side by side, each with its own folder
under TMPDIR (/var/tmp/pt-vision), and nothing removed them: on 2 Jan 2027 they held 10.7 GB.  The after-close routine clears them.

Removed: folders named `pytest-of-<user>`, at most DEPTH levels below TEST_ROOT, in which nothing changed for KEEP_DAYS days.  Folders left
empty by that go too.  Never looked at: folders of a running Claude session (KEEP_PREFIX), anything owned by another user, links, and
everything with another name.
"""
from __future__ import annotations

import argparse
import getpass
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

TEST_ROOT = Path("/var/tmp/pt-vision")
KEEP_DAYS = 3
DEPTH = 3
KEEP_PREFIX = ("claude-", "cc-")            # Claude Code's own temporary folders live in the same TMPDIR


def _usage(folder: Path) -> tuple[float, int]:
    """(newest change, bytes on disk) of everything under folder, links not followed.  Raises OSError when a part cannot be read."""
    def fail(exc):
        raise exc
    newest, size = folder.lstat().st_mtime, 0
    for d, dirs, files in os.walk(folder, onerror=fail):
        for name in dirs + files:
            st = os.lstat(os.path.join(d, name))
            newest, size = max(newest, st.st_mtime), size + st.st_blocks * 512
    return newest, size


def _candidates(root: Path, name: str, depth: int = DEPTH) -> list[Path]:
    out: list[Path] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return out
    for p in entries:
        if p.is_symlink() or not p.is_dir() or p.name.startswith(KEEP_PREFIX):
            continue
        if p.name == name:
            out.append(p)
        elif depth > 1:
            out += _candidates(p, name, depth - 1)
    return out


def clean(root: Path = TEST_ROOT, keep_days: float = KEEP_DAYS, apply: bool = False, now: Optional[float] = None,
          user: Optional[str] = None) -> dict:
    """{"folders", "gb", "errors"}: the finished test folders that went (or, without `apply`, would go)."""
    now = time.time() if now is None else now
    root, n, size, errors = Path(root), 0, 0, []
    for p in _candidates(root, f"pytest-of-{user or getpass.getuser()}"):
        try:
            if p.lstat().st_uid != os.getuid():
                continue
            newest, used = _usage(p)
            if now - newest < keep_days * 86400:
                continue
            if apply:
                shutil.rmtree(p)
                for parent in p.parents:                                    # the folder of that run, when nothing else is in it
                    if parent == root or root not in parent.parents or any(parent.iterdir()):
                        break
                    parent.rmdir()
        except OSError as exc:
            errors.append(f"{p}: {exc.strerror or exc}")
            continue
        n, size = n + 1, size + used
    return {"folders": n, "gb": size / 1e9, "errors": errors}


def to_text(r: dict, apply: bool) -> str:
    text = f"test folders: {r['folders']} {'removed' if apply else 'would be removed'} ({r['gb']:.1f} GB)"
    return "\n".join([text] + [f"  could not clear {e}" for e in r["errors"]])


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ops.scratch", description="clear Vision's finished test folders")
    ap.add_argument("--apply", action="store_true", help="remove them (default: only say what would go)")
    a = ap.parse_args(argv)
    r = clean(apply=a.apply)
    print(to_text(r, a.apply))
    return 1 if r["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
