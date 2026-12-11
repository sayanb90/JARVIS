"""Is a vendored copy of the loop intact?  `python -m devkit_loop.vendorcheck <.devkit/loop dir>` exits 0 when every file listed in
VERSION.json has its recorded checksum and no unlisted .py file sits in the package."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def problems(loop_dir: Path) -> list[str]:
    loop_dir = Path(loop_dir)
    try:
        meta = json.loads((loop_dir / "VERSION.json").read_text())
    except (FileNotFoundError, ValueError) as e:
        return [f"VERSION.json missing or unreadable: {e}"]
    out = []
    files = meta.get("files", {})
    for rel, digest in sorted(files.items()):
        p = loop_dir / rel
        if not p.exists():
            out.append(f"missing: {rel}")
        elif sha256(p) != digest:
            out.append(f"changed: {rel} (re-vendor from dev-kit instead of editing the copy)")
    for p in sorted((loop_dir / "devkit_loop").glob("*.py")):
        rel = p.relative_to(loop_dir).as_posix()
        if rel not in files:
            out.append(f"not from dev-kit: {rel}")
    return out


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    found = problems(Path(argv[0]) if argv else Path(__file__).resolve().parent.parent)
    for line in found:
        print(line)
    print("vendored loop: OK" if not found else f"vendored loop: {len(found)} problem(s)")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
