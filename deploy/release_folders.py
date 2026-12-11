"""Release folders on the VPS (SCRUM-290): every deploy is a folder of its own, and `~/JARVIS` is a symlink switched in one step.

Owner decision 1 of the agent loop design (11 Dec 2026): a job that started before a deploy finishes on the code it started with, and
nothing waits for jobs to end.  A process holds its working directory by inode, so switching the link never changes the code under it.

Layout (BASE is ~/jarvis-releases, LINK is ~/JARVIS; JARVIS_RELEASES and JARVIS_LINK override them):

    BASE/repo/           the git repository (the old checkout, moved here by `migrate`): fetch and `worktree add` only; nothing runs here
    BASE/shared/         what every release shares: .env, .venv, logs/, lake/, store/, data/bars/ ... (the paths git does not track)
    BASE/shared.json     the list of shared paths
    BASE/<sha12>/        one release: `git worktree add --detach`, each shared path a symlink into shared/, and .release.json
    BASE/switches.jsonl  one line per switch of LINK (at, from, to)
    LINK -> BASE/<sha12> the current release.  The crontab, the systemd units, vision-priv and Vision all name LINK, unchanged.

Commands (python3 deploy/release_folders.py ...; standard library only, so the system python3 can run it while .venv moves):

    status                      LINK, its release, the previous one, the folders, the shared paths
    prepare <sha>               build BASE/<sha12> (if it exists it is checked, not rebuilt) and print its path
    switch <folder>             point LINK at <folder>: a symlink made under a temporary name, then renamed over LINK (rename(2) is
                                atomic: LINK always names one whole release)
    deploy <sha>|--latest       prepare, then <folder>/deploy/release.sh with RELEASE_LINK=LINK: its CI gate and smoke tests run in the
                                new folder, and it switches LINK only after they pass (step 2b), then installs the crontab and restarts
    rollback [--to <sha>]       deploy the release before the current one again (or <sha>)
    prune [--keep 5]            remove old folders; never LINK's, the previous one, or one a process has as its working directory
    strays                      paths in the current release that git does not track, not shared and not caches (exit 1 if any)
    migrate [--apply]           one time, from the in-place checkout; a dry run unless --apply.  `migrate --undo [--apply]` reverses it

A path git does not track that appears in a release later (a new file under data/, say) is a "stray": `prepare` moves it into shared/
(a file is hard-linked first and the old path replaced by a symlink in one rename, so the running release never misses it) and adds it to
shared.json, so the new release links it too.  Nothing in shared/ is ever deleted or overwritten here.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Callable, Optional

SEED = (".env", ".venv", "logs", "lake", "store", "data/bars", "data/ohlc", "data/fundamentals")   # always shared when present
CACHE = ("__pycache__", ".pytest_cache", ".coverage", "htmlcov", ".mypy_cache", ".ruff_cache")
MARKER = ".release.json"
NAME = re.compile(r"^[0-9a-f]{12}$")
SHA = re.compile(r"^[0-9a-f]{40}$")
BANNED_ENV = ("JARVIS_LIVE_ORDERS", "FORCE", "ALLOW_NO_CI", "FULL_TESTS")
SESSION = (time(3, 35), time(10, 10))


class ReleaseError(RuntimeError):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_cache(rel: str) -> bool:
    parts = rel.rstrip("/").split("/")
    return any(p in CACHE for p in parts) or rel.endswith(".pyc")


class Releases:
    def __init__(self, base: Path, link: Path, run: Callable = subprocess.run, now: Callable[[], datetime] = _utcnow,
                 proc: Path = Path("/proc")):
        self.base, self.link = Path(base).absolute(), Path(link).absolute()
        self.repo, self.shared = self.base / "repo", self.base / "shared"
        self._run, self.now, self.proc = run, now, Path(proc)

    # ------------------------------------------------------------------ git and records
    def git(self, *args: str, cwd: Optional[Path] = None) -> str:
        p = self._run(["git", *args], cwd=str(cwd or self.repo), capture_output=True, text=True)
        if p.returncode != 0:
            raise ReleaseError(f"git {' '.join(args)}: {(p.stderr or '').strip()[:300]}")
        return p.stdout.strip()

    def shared_paths(self) -> list[str]:
        f = self.base / "shared.json"
        return json.loads(f.read_text())["paths"] if f.exists() else []

    def _save_shared(self, paths: list[str]) -> None:
        tmp = self.base / "shared.json.tmp"
        tmp.write_text(json.dumps({"paths": sorted(set(paths))}, indent=1) + "\n")
        os.replace(tmp, self.base / "shared.json")

    def switches(self) -> list[dict]:
        f = self.base / "switches.jsonl"
        out = []
        for line in f.read_text().splitlines() if f.exists() else []:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    # ------------------------------------------------------------------ what is where
    def folders(self) -> list[Path]:
        """Release folders, oldest prepared first."""
        found = [p for p in self.base.iterdir() if NAME.match(p.name) and (p / MARKER).exists()] if self.base.is_dir() else []
        return sorted(found, key=lambda p: (json.loads((p / MARKER).read_text()).get("prepared_at", ""), p.name))

    def current(self) -> Optional[Path]:
        if not self.link.is_symlink():
            return None
        target = Path(os.readlink(self.link))
        return (target if target.is_absolute() else self.link.parent / target).resolve()

    def previous(self) -> Optional[Path]:
        cur = self.current()
        for rec in reversed(self.switches()):
            if cur is not None and rec.get("to") == cur.name and rec.get("from"):
                p = self.base / rec["from"]
                return p if p.is_dir() else None
        return None

    @staticmethod
    def sha_of(folder: Path) -> str:
        return json.loads((folder / MARKER).read_text())["sha"]

    def _cwds(self):
        """(pid, working directory) of every process we may read (our user's: the ones that matter), this one excepted."""
        for d in self.proc.glob("[0-9]*"):
            if d.name == str(os.getpid()):
                continue
            try:
                yield d.name, Path(os.readlink(d / "cwd"))
            except OSError:
                continue

    def busy_folders(self) -> set[Path]:
        """Release folders some process has as its working directory."""
        base = self.base.resolve()
        return {base / cwd.relative_to(base).parts[0] for _, cwd in self._cwds() if base in cwd.parents}

    # ------------------------------------------------------------------ strays
    def strays(self, folder: Optional[Path] = None) -> list[str]:
        folder = folder or self.current()
        if folder is None:
            return []
        out = self._run(["git", "status", "--porcelain=v1", "-z", "--ignored=matching", "--untracked-files=normal"],
                        cwd=str(folder), capture_output=True, text=True)
        if out.returncode != 0:
            raise ReleaseError(f"git status in {folder}: {out.stderr.strip()[:300]}")
        shared, found = set(self.shared_paths()), []
        for entry in out.stdout.split("\0"):
            if not entry.startswith(("?? ", "!! ")):
                continue
            rel = entry[3:].rstrip("/")
            if rel == MARKER or is_cache(rel) or (rel in shared and (folder / rel).is_symlink()):
                continue
            found.append(rel)
        return sorted(found)

    def adopt(self, folder: Path, rels: list[str]) -> list[str]:
        """Move each stray of a release into shared/ and leave a symlink in its place."""
        for rel in rels:
            src, dst = folder / rel, self.shared / rel
            if dst.exists() or dst.is_symlink():
                raise ReleaseError(f"{rel} is a stray in {folder.name} but shared/{rel} exists already: sort it out by hand")
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = src.with_name(f".{src.name}.adopt-{os.getpid()}")
            if src.is_file() and not src.is_symlink():
                os.link(src, dst)                     # same inode: writers keep writing to the shared file
                os.symlink(dst, tmp)
                os.replace(tmp, src)                  # the path never goes missing
            else:
                os.rename(src, dst)
                os.symlink(dst, src)
        if rels:
            self._save_shared(self.shared_paths() + list(rels))
        return rels

    # ------------------------------------------------------------------ build, switch, deploy
    def prepare(self, sha: str) -> Path:
        full = self.git("rev-parse", "--verify", f"{sha}^{{commit}}")
        dest = self.base / full[:12]
        cur = self.current()
        if cur is not None:
            self.adopt(cur, self.strays(cur))
        if dest.exists():
            self.check_folder(dest, full)
            return dest
        self.git("worktree", "add", "-q", "--detach", str(dest), full)
        hidden = []
        for rel in self.shared_paths():
            target, p = self.shared / rel, dest / rel
            if not (target.exists() or target.is_symlink()):
                continue
            if p.exists() or p.is_symlink():          # a tracked placeholder (data/ohlc/.gitkeep): the shared copy has it too
                hidden += self.git("ls-files", "--", rel, cwd=dest).splitlines()
                shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
            p.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, p)
        if hidden:
            self.git("update-index", "--skip-worktree", "--", *hidden, cwd=dest)
        (dest / MARKER).write_text(json.dumps({"sha": full, "prepared_at": _stamp(self.now())}) + "\n")
        self.check_folder(dest, full)
        return dest

    def check_folder(self, folder: Path, sha: str) -> None:
        if self.sha_of(folder) != sha or self.git("rev-parse", "HEAD", cwd=folder) != sha:
            raise ReleaseError(f"{folder} is not a clean release of {sha[:12]}")
        for rel in self.shared_paths():
            target, p = self.shared / rel, folder / rel
            if (target.exists() or target.is_symlink()) and not (p.is_symlink() and Path(os.readlink(p)) == target):
                raise ReleaseError(f"{folder.name}/{rel} is not the link to shared/{rel}")

    def switch(self, folder: Path) -> dict:
        folder = Path(folder).resolve()
        if folder.parent != self.base.resolve() or not (folder / MARKER).exists():
            raise ReleaseError(f"{folder} is not a release folder under {self.base}")
        if self.link.exists() and not self.link.is_symlink():
            raise ReleaseError(f"{self.link} is a real directory, not a link: run `migrate` first")
        prev = self.current()
        tmp = self.link.with_name(f".{self.link.name}.switch-{os.getpid()}")
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        os.symlink(folder, tmp)
        os.replace(tmp, self.link)                    # rename(2): atomic, LINK never names half a release
        rec = {"at": _stamp(self.now()), "from": prev.name if prev else None, "to": folder.name, "sha": self.sha_of(folder)}
        with open(self.base / "switches.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec

    def latest(self, branch: str = "master") -> str:
        self.git("fetch", "-q", "origin", branch)
        return self.git("rev-parse", f"origin/{branch}")

    def deploy(self, sha: str, env: Optional[dict] = None) -> int:
        dest = self.prepare(sha)
        script = dest / "deploy" / "release.sh"
        if not script.exists() or "RELEASE_LINK" not in script.read_text():
            raise ReleaseError(f"{sha[:12]} predates release folders (its release.sh does not know RELEASE_LINK): not deployed")
        e = {k: v for k, v in (env if env is not None else os.environ).items() if k not in BANNED_ENV}
        e.update(RELEASE_LINK=str(self.link), NO_PULL="1")
        return self._run(["bash", str(script)], cwd=str(dest), env=e).returncode

    def rollback(self, to: Optional[str] = None, env: Optional[dict] = None) -> int:
        if to is None:
            prev = self.previous()
            if prev is None:
                raise ReleaseError("no previous release recorded in switches.jsonl: say which with --to <sha>")
            to = self.sha_of(prev)
        return self.deploy(to, env)

    def prune(self, keep: int = 5) -> list[str]:
        folders = self.folders()
        newest = folders[len(folders) - keep:] if keep > 0 else []
        protect = {p.resolve() for p in (self.current(), self.previous(), *newest) if p is not None} | self.busy_folders()
        removed = []
        for f in folders:
            if f.resolve() in protect:
                continue
            self.remove(f)
            removed.append(f.name)
        return removed

    def remove(self, folder: Path) -> None:
        for rel in self.shared_paths():
            p = folder / rel
            if p.is_symlink():
                p.unlink()
        shared = str(self.shared.resolve())
        for dirpath, dirnames, filenames in os.walk(folder):
            for n in dirnames + filenames:
                p = Path(dirpath) / n
                if p.is_symlink() and os.path.realpath(p).startswith(shared):
                    raise ReleaseError(f"{p} still links into shared/: not removing {folder.name}")
        self.git("worktree", "remove", "--force", str(folder))

    # ------------------------------------------------------------------ one-time migration
    def _refuse_if_live(self, roots: list[Path], force: bool) -> None:
        now = self.now().astimezone(timezone.utc)
        if not force and now.isoweekday() <= 5 and SESSION[0] <= now.time() < SESSION[1]:
            raise ReleaseError("the market is open (03:35-10:10 UTC on weekdays): migrate after 10:10 UTC")
        busy = [f"pid {pid} in {cwd}" for pid, cwd in self._cwds() if any(cwd == r or r in cwd.parents for r in roots)]
        if busy:
            raise ReleaseError("processes are running in the checkout (stop jarvis-feed and jarvis-viewer, wait for jobs): "
                               + "; ".join(busy[:10]))

    def migrate_plan(self) -> tuple[str, list[str]]:
        if self.link.is_symlink():
            raise ReleaseError(f"{self.link} is already a link: migrated")
        if not (self.link / ".git").is_dir():
            raise ReleaseError(f"{self.link} is not a git checkout")
        if self.base.exists() and any(self.base.iterdir()):
            raise ReleaseError(f"{self.base} exists and is not empty")
        if os.stat(self.link).st_dev != os.stat(self.base.parent if not self.base.exists() else self.base).st_dev:
            raise ReleaseError(f"{self.base} is on another filesystem than {self.link}: moves would copy")
        if self.git("status", "--porcelain", "--untracked-files=no", cwd=self.link):
            raise ReleaseError(f"{self.link} has local changes to tracked files")
        sha = self.git("rev-parse", "HEAD", cwd=self.link)
        out = self._run(["git", "status", "--porcelain=v1", "-z", "--ignored=matching", "--untracked-files=normal"],
                        cwd=str(self.link), capture_output=True, text=True).stdout
        seed = [s for s in SEED if (self.link / s).exists() or (self.link / s).is_symlink()]
        found = []
        for entry in out.split("\0"):
            if entry.startswith(("?? ", "!! ")):
                rel = entry[3:].rstrip("/")
                if rel != MARKER and not is_cache(rel) and not any(rel == s or rel.startswith(s + "/") for s in seed):
                    found.append(rel)
        return sha, sorted(set(seed + found))

    def migrate(self, apply: bool = False, force: bool = False, say: Callable[[str], None] = print) -> list[str]:
        sha, paths = self.migrate_plan()
        say(f"release {sha[:12]} of {self.link}; shared paths ({len(paths)}): {', '.join(paths)}")
        steps = [f"mv {self.link} {self.repo}",
                 *[f"mv {self.repo}/{p} {self.shared}/{p}" for p in paths],
                 f"git worktree add --detach {self.base}/{sha[:12]} {sha[:12]}, with each shared path linked",
                 f"ln -s {self.base}/{sha[:12]} {self.link}"]
        for s in steps:
            say(("   " if apply else "   would: ") + s)
        if not apply:
            say("dry run: nothing changed.  Add --apply to do it.")
            return steps
        self._refuse_if_live([self.link.resolve()], force)
        self.base.mkdir(parents=True, exist_ok=True)
        os.rename(self.link, self.repo)
        for rel in paths:
            (self.shared / rel).parent.mkdir(parents=True, exist_ok=True)
            os.rename(self.repo / rel, self.shared / rel)
        self._save_shared(paths)
        self.switch(self.prepare(sha))
        say(f"migrated: {self.link} -> {self.current()}")
        return steps

    def undo(self, apply: bool = False, force: bool = False, say: Callable[[str], None] = print) -> list[str]:
        if not self.link.is_symlink() or not self.repo.is_dir():
            raise ReleaseError(f"{self.link} is not a migrated link (no {self.repo})")
        paths = self.shared_paths()
        steps = [*[f"remove release folder {f.name}" for f in self.folders()], f"rm {self.link} (the link)",
                 *[f"mv {self.shared}/{p} {self.repo}/{p}" for p in paths if (self.shared / p).exists() or (self.shared / p).is_symlink()],
                 f"mv {self.repo} {self.link}"]
        for s in steps:
            say(("   " if apply else "   would: ") + s)
        if not apply:
            say("dry run: nothing changed.  Add --apply to do it.")
            return steps
        self._refuse_if_live([self.base.resolve()], force)
        for f in self.folders():
            self.remove(f)
        self.link.unlink()
        for rel in paths:
            src, dst = self.shared / rel, self.repo / rel
            if not (src.exists() or src.is_symlink()):
                continue
            if dst.exists() and dst.is_dir() and not any(p for p in dst.iterdir() if p.name != ".gitkeep"):
                shutil.rmtree(dst)                    # the tracked placeholder; the shared copy has it too
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
        os.rename(self.repo, self.link)
        self.git("worktree", "prune", cwd=self.link)
        for f in ("shared.json", "switches.jsonl"):
            (self.base / f).unlink(missing_ok=True)
        for d in sorted(self.shared.rglob("*"), key=lambda p: len(p.parts), reverse=True) if self.shared.exists() else []:
            if d.is_dir() and not d.is_symlink() and not any(d.iterdir()):
                d.rmdir()
        for d in (self.shared, self.base):
            if d.exists() and not any(d.iterdir()):
                d.rmdir()
        say(f"undone: {self.link} is a checkout again")
        return steps


def from_env(env: Optional[dict] = None) -> Releases:
    env = os.environ if env is None else env
    home = Path(env.get("HOME") or Path.home())
    return Releases(Path(env.get("JARVIS_RELEASES") or home / "jarvis-releases"), Path(env.get("JARVIS_LINK") or home / "JARVIS"))


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="deploy/release_folders.py", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("strays")
    sp = sub.add_parser("prepare")
    sp.add_argument("sha")
    sw = sub.add_parser("switch")
    sw.add_argument("folder")
    sw.add_argument("--link", help="the link to switch (default JARVIS_LINK or ~/JARVIS); release.sh passes RELEASE_LINK")
    dp = sub.add_parser("deploy")
    dp.add_argument("sha", nargs="?")
    dp.add_argument("--latest", action="store_true", help="fetch origin master and deploy its head")
    rb = sub.add_parser("rollback")
    rb.add_argument("--to")
    pr = sub.add_parser("prune")
    pr.add_argument("--keep", type=int, default=5)
    mg = sub.add_parser("migrate")
    mg.add_argument("--apply", action="store_true")
    mg.add_argument("--undo", action="store_true")
    mg.add_argument("--force", action="store_true", help="allow it in market hours (never needed in practice)")
    a = p.parse_args(argv)
    r = from_env()
    if a.cmd == "switch" and a.link:
        r = Releases(r.base, Path(a.link))
    try:
        if a.cmd == "status":
            cur, prev = r.current(), r.previous()
            print(json.dumps({"link": str(r.link), "current": cur.name if cur else None, "previous": prev.name if prev else None,
                              "folders": [f.name for f in r.folders()], "shared": r.shared_paths()}, indent=1))
            return 0
        if a.cmd == "strays":
            found = r.strays()
            print("\n".join(found) if found else "no strays")
            return 1 if found else 0
        if a.cmd == "prepare":
            print(r.prepare(a.sha))
            return 0
        if a.cmd == "switch":
            rec = r.switch(Path(a.folder))
            print(f"{r.link} -> {rec['to']} (was {rec['from']})")
            return 0
        if a.cmd == "deploy":
            if not a.sha and not a.latest:
                p.error("deploy needs a commit or --latest")
            return r.deploy(r.latest() if a.latest else a.sha)
        if a.cmd == "rollback":
            return r.rollback(a.to)
        if a.cmd == "prune":
            removed = r.prune(a.keep)
            print("removed: " + (", ".join(removed) if removed else "nothing"))
            return 0
        if a.undo:
            r.undo(apply=a.apply, force=a.force)
        else:
            r.migrate(apply=a.apply, force=a.force)
        return 0
    except ReleaseError as e:
        print(f"STOPPED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
