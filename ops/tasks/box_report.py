"""Task script: writes how much disk the data uses, by folder, to store/reports/box-<date>.json.

The first task of the agent sessions (SCRUM-416), chosen because it is harmless: it reads sizes and adds one small file.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def _dirs() -> tuple[Path, Path]:
    return Path(os.environ["JARVIS_LAKE"]), Path(os.environ["JARVIS_SIGNAL_STORE"])


def _today() -> str:
    return f"{datetime.now(timezone.utc):%Y-%m-%d}"


def _report() -> Path:
    return _dirs()[1] / "reports" / f"box-{_today()}.json"


def plan() -> dict:
    return {"writes": ["store/reports"], "minutes": 20, "heavy": False,
            "text": f"adds one small file, reports/box-{_today()}.json; changes nothing else"}


def apply() -> None:
    sizes, errors = {}, 0
    for root in _dirs():
        folders = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
        if not folders:
            continue
        p = subprocess.run(["nice", "-n", "19", "du", "-skx", "--", *map(str, folders)], capture_output=True, text=True)
        errors += len(p.stderr.splitlines())                             # a folder it could not read makes its size too small
        for line in p.stdout.splitlines():
            kb, folder = line.split("\t", 1)
            sizes[f"{root.name}/{Path(folder).name}"] = round(int(kb) / 1024 ** 2, 3)
    disk = shutil.disk_usage(_dirs()[1])
    report = {"date": _today(), "unread": errors, "free_gb": round(disk.free / 1024 ** 3, 1), "total_gb": round(disk.total / 1024 ** 3, 1),
              "folders_gb": dict(sorted(sizes.items(), key=lambda kv: -kv[1]))}
    tmp = _report().with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=1))
    os.replace(tmp, _report())


def check() -> str:
    newest = max((_dirs()[1] / "reports").glob("box-*.json"))          # not today's name: the run may cross midnight
    d = json.loads(newest.read_text())
    if not d["folders_gb"] or not 0 < d["free_gb"] < d["total_gb"]:
        raise ValueError(f"{newest.name} has no sizes in it")
    top = ", ".join(f"{k} {v:.1f} GB" for k, v in list(d["folders_gb"].items())[:3])
    return f"{d['free_gb']} of {d['total_gb']} GB free; {len(d['folders_gb'])} folders, {d['unread']} could not be read in full; largest: {top}"
