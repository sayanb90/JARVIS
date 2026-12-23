#!/usr/bin/env python3
"""PreToolUse guard for Vision's Bash commands (SCRUM-261).  Installed root-owned at /usr/local/lib/vision/guard.py, with ops/curfew.py
copied next to it as curfew.py, and run by the managed settings (deploy/vision/managed-settings.json) before every Bash command:

    /usr/bin/python3 -I /usr/local/lib/vision/guard.py --prod      (the PreToolUse JSON on stdin)

It is the second fence.  The first is the OS: vision is its own unix user with read-only ACLs on prod, and its only sudo is the
vision-priv wrapper.  Prefix rules in settings can be got round (`bash -c ...`, quotes, `env X=`), so this hook reads the whole command:

  1. deny   anything on the never list, wherever it appears in the command (raw text, and again with quotes and backslashes removed);
  2. ask    a vision-priv verb that needs the owner's go (cron-plan, cron-apply, release, rollback, restart, or any `--approved`);
  3. deny   a heavy command (backfill, replay, nightly, check-day, ops repro, a `**` glob over lake/ticks, the full test suite) during the
            market session 03:40-10:05 UTC on weekdays, while tradestone's signal-backfill or signal-repair runs, or with under 6 GB available;
  4. wrap   any other command that runs Python, pytest or DuckDB at low CPU and I/O priority (`updatedInput`: nice and ionice).  There
            is no per-command systemd scope: Claude Code checks deny rules against the REWRITTEN command (so the settings' own
            `systemd-run` deny refused every wrapped call, 7 Dec 2026).
            The user slice (MemoryHigh 5G, MemoryMax 6G, no swap) is the memory ceiling;
  5. nothing for the rest: the settings' allow / ask / deny rules decide.

Output is the documented hook JSON (hookSpecificOutput.permissionDecision / permissionDecisionReason / updatedInput) on stdout, exit 0.
An error inside the guard denies the command; the settings also set onFailure "block" for a crash or a timeout.

The managed settings are box-wide: Claude Code reads /etc/claude-code/managed-settings.json for EVERY user, tradestone included
(7 Dec 2026: Vision's env, rules and sandbox there broke the owner's own Claude).  So that file holds only this hook, and with --prod the
guard does nothing for any user other than vision.  Vision's rules and env are in its own settings (deploy/vision/settings.json, root-owned
and immutable).  Claude Code's own sandbox is off for vision (8 Dec 2026: Ubuntu's bwrap-userns-restrict profile stops its seccomp helper),
so this guard and the OS user are what stand between Vision and prod.

Test hooks: VISION_NOW (ISO time, UTC), VISION_MEMINFO, VISION_RUNS (jobrun runs.jsonl), VISION_PROC (/proc root), VISION_GUARD_LOG.
Without --prod they replace the real values.  With --prod (the installed hook) they can only add a refusal, never remove one: the real
clock, /proc/meminfo and prod runs.jsonl are always checked too, so setting VISION_NOW cannot lift the curfew.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pwd
import re
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path

PRIV = "/usr/local/sbin/vision-priv"
OPS_USER = "vision"             # the guard acts only for this user (the managed hook runs for everyone)
SVC_USER = "tradestone"         # sudoers grants vision the wrapper as this user only; callers must say -u (sudo-rs has no runas_default)
FREE_VERBS = ("status", "cron-check", "services", "stack", "start", "stop")     # the wrapper itself refuses non-free jobs without --approved
GO_VERBS = ("cron-plan", "cron-apply", "release", "rollback", "restart")        # always the owner's go
PROD_LOG = Path("/var/tmp/vision/guard.log")
WRAP_PREFIX = "nice -n 15 ionice -c3 bash -c "

_B = r"(?<![\w./-])"           # start of a command word: not inside a longer name or path
_E = r"(?![\w.-])"             # end of a command word
_SEG = r"[^;&|\n]*"            # the rest of one simple command

# (name, regex, reason).  Every Bash entry of the settings' deny list has a rule here (tests/unit/test_vision_guard.py checks it).
DENY: list[tuple[str, str, str]] = [
    ("sudo", _B + r"(sudo|doas|pkexec|runuser)" + _E,
     f"the only sudo Vision has is `sudo -n -u {SVC_USER} {PRIV} <verb> [args]`, ALONE in the call: no pipe, redirect, `&&` or `;`. "
     "One call, one wrapper verb: that is what the permission rules and the audit log see. Filter the output in a second call"),
    ("crontab", _B + r"crontab" + _E, "crontab changes go through `vision-priv cron-plan` / `cron-apply` with the owner's go"),
    ("systemctl", _B + r"systemctl" + _E + r"(?!\s+--user\s+(status|show|is-active|is-failed|list-units|list-timers|cat)\b)",
     "systemctl only as `systemctl --user status|show|is-active|...`; services restart through `vision-priv restart` with the owner's go"),
    ("systemd-run", _B + r"systemd-run" + _E, "a transient systemd unit would run outside Vision's limits and the guard's view"),
    ("kill", _B + r"(kill|pkill|killall)" + _E, "jobs stop through `vision-priv stop <job>`; Vision never signals a process itself"),
    ("detach", _B + r"(tmux|screen|ssh|busctl|dbus-send)" + _E, "tmux, screen, ssh and D-Bus would run a command outside the guard's view"),
    ("trading-strategies", r"trading\s+strategies", "putting a strategy live is the owner's step (`python -m trading strategies`)"),
    ("live-orders", r"JARVIS_LIVE_ORDERS", "JARVIS_LIVE_ORDERS is never set, read or mentioned by an agent"),
    ("backfill-rss", r"JARVIS_BACKFILL_MAX_RSS_GB", "the backfill memory cap is never raised by an agent"),
    ("data-backfill-apply", r"data-backfill\.sh\b.*--apply", "deploy/data-backfill.sh --apply is the owner's (it can load a month of ticks)"),
    ("release-sh", r"(?:^|[;&|(`]|\b(?:bash|sh|zsh|exec|source|nohup|setsid|env|time|nice|ionice|timeout)\b)\s*(?:\S+=\S*\s+|-\w+\s+)*\S*release\.sh\b",
     "a release runs only through `vision-priv release`, with the owner's go"),
    ("push-master", r"\bgit\b" + _SEG + r"\bpush\b" + _SEG + r"[\s:+](refs/heads/)?(master|main)\b",
     "nothing is pushed to master: open a draft PR from a SCRUM-<n> branch"),
    ("push-wide", r"\bgit\b" + _SEG + r"\bpush\b" + _SEG + r"\s--(mirror|all|delete|tags)\b", "push one branch at a time, never --mirror/--all/--delete"),
    ("gh-merge", r"\bgh\s+pr\s+(merge|review)\b", "merging and approving PRs is the owner's"),
    ("gh-api-merge", r"\bgh\s+api\b" + _SEG + r"(merge|reviews|rulesets|protection|collaborators)",
     "merging, reviews and repository settings are the owner's"),
    ("api-merge", r"api\.github\.com" + _SEG + r"(merge|reviews|rulesets|protection)", "merging, reviews and repository settings are the owner's"),
    ("secrets", r"/home/tradestone(/JARVIS)?/\.env|(?<![\w.-])\.env(?![\w-])(?!\.example)|\.git-credentials|\.netrc|gh\s+auth\s+token|"
                r"\.config/gh/hosts\.yml|\.credentials\.json|id_(rsa|ed25519)|notify\.json",
     "secrets are never read: prod's .env, tokens, keys and the alert config stay unread (JARVIS_ENV is /dev/null for Vision)"),
    ("prod-write", r"(>>?|\btee\b(\s+-a)?)\s*['\"]?/home/tradestone|\b(rm|mv|chmod|chown|chgrp|setfacl|truncate|ln|touch|shred|unlink|rmdir|mkdir)\b"
                   + _SEG + r"/home/tradestone|\bsed\b" + _SEG + r"\s-i" + _SEG + r"/home/tradestone",
     "the prod checkout is read-only for Vision: change it through a PR"),
    ("prod-git", r"\bgit\s+-C\s+['\"]?/home/tradestone\S*\s+(checkout|switch|pull|stash|reset|clean|commit|push|merge|rebase|restore|am|apply|fetch|gc)\b|"
                 r"\bcd\s+['\"]?/home/tradestone/JARVIS\S*\s*(&&|;)\s*git\s+(checkout|switch|pull|stash|reset|clean|commit|push|merge|rebase|restore)\b",
     "never change git state in the prod checkout: Vision works in ~/JARVIS-dev"),
    ("eval", _B + r"eval" + _E + r"|\bbase64\s+(-d|--decode)\b[^;&]*\|\s*(ba|z|da)?sh\b|\b(curl|wget)\b[^;&]*\|\s*(ba|z|da)?sh\b",
     "no eval and no decoded or downloaded scripts piped into a shell: write the script to scratch and run it by name"),
    ("claude-settings", r"\.claude/settings", "Claude Code settings are the owner's: Vision never writes a settings file, in any directory "
     "(reading one is allowed with cat, head, tail, ls, lsattr, stat, getfacl, jq, grep, rg, wc, diff, sha256sum or md5sum alone: "
     "no redirect, tee, pipe into anything else, or command substitution)"),
    ("chattr", _B + r"chattr" + _E, "file attributes (the settings' immutable flag) are root's"),
    ("no-permissions", r"--dangerously-skip-permissions|--permission-mode\s+bypass", "permission checks are never turned off"),
]

HINT = " (if the words are only in a message or a search pattern, put them in a file: git commit -F, gh pr create --body-file, grep -f)"

_PRIV_CALL = re.compile(r"\s*sudo\s+-n\s+-u\s+" + re.escape(SVC_USER) + r"\s+" + re.escape(PRIV) + r"\s+(?P<verb>[a-z][a-z-]*)(?P<args>(?:\s+[\w.:=@/+-]+)*)\s*")

_RUNS_CODE = re.compile(r"(?:^|[\s;&|(`'\"])(?:\S*/)?(python3?(?:\.\d+)?|pytest|duckdb)(?=[\s'\"]|$)")
HEAVY: list[tuple[str, str]] = [
    ("signals backfill run", r"\bsignals\s+backfill\s+run\b"),
    ("signals repair run", r"\bsignals\s+repair\s+run\b"),
    ("signals run", r"\bsignals\s+run\b"),
    ("every bucket", r"--every-bucket\b"),
    ("replay", _B + r"replay" + _E),
    ("nightly", r"\bsignals\s+nightly\b"),
    ("check-day", r"\bcheck-day\b"),
    ("ops repro", r"\bops\s+repro\b"),
    ("tick glob", r"lake/ticks\S*\*\*|\*\*\S*lake/ticks"),
]
_PYTEST = re.compile(r"(?:^|[\s;&|(])(?:\S*/)?pytest(?=\s|$)|-m\s+pytest\b")
_TEST_TARGET = re.compile(r"(\S+\.py\b|::|(?:^|\s)-k\s|(?:^|\s)tests/\S+)")


def variants(command: str) -> list[str]:
    """The command as written, and with quotes and backslashes removed and spaces collapsed (`k'i'll`, `\\kill`, `"crontab"`)."""
    flat = re.sub(r"\s+", " ", re.sub(r"\$?['\"\\]", "", command))
    return [command, flat] if flat != command else [command]


# SCRUM-279: Vision may look at a settings file (on 9 Dec 2026 it could not run `lsattr ~/.claude/settings.json` to check the immutable
# flag).  A command naming .claude/settings passes the [claude-settings] rule only when every simple command in it is one of these,
# with no redirection and no command or process substitution.  Commands that can write or run others (sed, awk, sort -o, uniq, find,
# xargs, tee, rg --pre) are not here.  The OS fence is unchanged: the file is root-owned and immutable.
SETTINGS_READERS = ("cat", "head", "tail", "ls", "lsattr", "stat", "getfacl", "jq", "grep", "rg", "wc", "diff", "sha256sum", "md5sum")


def reads_settings_only(command: str) -> bool:
    for t in variants(command):
        if re.search(r"[`<>]|\$\(", t) or re.search(r"(?<![\w-])--pre\b", t):
            return False
        for seg in re.split(r"\|\||&&|[;&|\n]", t):
            words = seg.split()
            if words and words[0].rsplit("/", 1)[-1] not in SETTINGS_READERS:
                return False
    return True


def deny_reason(command: str) -> str | None:
    texts = variants(command)
    for name, rx, reason in DENY:
        if name == "sudo":
            continue
        if name == "claude-settings" and reads_settings_only(command):
            continue
        if any(re.search(rx, t) for t in texts):
            return f"vision guard [{name}]: {reason}{HINT}"
    if any(re.search(DENY[0][1], t) for t in texts):
        m = _PRIV_CALL.fullmatch(command)
        if not m or len(re.findall(DENY[0][1], command)) != 1:
            return f"vision guard [sudo]: {DENY[0][2]}"
        if m.group("verb") not in FREE_VERBS + GO_VERBS:
            return f"vision guard [sudo]: vision-priv has no verb {m.group('verb')!r} (verbs: {', '.join(FREE_VERBS + GO_VERBS)})"
    return None


def ask_reason(command: str) -> str | None:
    m = _PRIV_CALL.fullmatch(command)
    if not m:
        return None
    if m.group("verb") in GO_VERBS:
        return f"vision-priv {m.group('verb')} needs the owner's go"
    if re.search(r"(?:^|\s)--approved\b", m.group("args")):
        return f"vision-priv {m.group('verb')} --approved (a live-path job, signal-backfill, or market hours) needs the owner's go"
    return None


def runs_code(command: str) -> bool:
    return any(_RUNS_CODE.search(t) for t in variants(command))


def heavy_name(command: str) -> str | None:
    if not runs_code(command):
        return None
    texts = variants(command)
    if any(_PYTEST.search(t) for t in texts):                      # a test run is heavy only as the whole suite, whatever -k names
        return None if any(_TEST_TARGET.search(t) for t in texts) else "the full test suite"
    for name, rx in HEAVY:
        if any(re.search(rx, t) for t in texts):
            return name
    return None


def wrapped(command: str) -> str:
    return WRAP_PREFIX + shlex.quote(command)


def _load_curfew(prod: bool):
    here = Path(__file__).resolve().parent
    candidates = [here / "curfew.py"] if prod else [here / "curfew.py", here.parents[1] / "ops" / "curfew.py"]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("vision_curfew", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise FileNotFoundError(f"curfew.py not found next to the guard ({', '.join(map(str, candidates))})")


def _real(curfew) -> dict:
    """The box itself: its clock (naive UTC), memory, tradestone's job records and processes."""
    return {"now": datetime.now(timezone.utc).replace(tzinfo=None), "meminfo": Path("/proc/meminfo"), "runs": curfew.PROD_RUNS,
            "proc": Path("/proc")}


def _contexts(env: dict, prod: bool, curfew) -> list[dict]:
    real = _real(curfew)
    over = dict(real)
    if env.get("VISION_NOW"):
        over["now"] = datetime.fromisoformat(env["VISION_NOW"].replace("Z", "+00:00")).replace(tzinfo=None)
    for key, var in (("meminfo", "VISION_MEMINFO"), ("runs", "VISION_RUNS"), ("proc", "VISION_PROC")):
        if env.get(var):
            over[key] = Path(env[var])
    if not prod:
        return [over]
    return [real, over] if over != real else [real]                 # in prod an override adds a check; the real one always runs


def decide(payload: dict, env: dict | None = None, prod: bool = False, curfew=None) -> dict | None:
    """The hookSpecificOutput for one PreToolUse call, or None to leave the decision to the settings."""
    env = os.environ if env is None else env
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = dict(payload.get("tool_input") or {})
    command = str(tool_input.get("command") or "")
    out = {"hookEventName": "PreToolUse"}
    reason = deny_reason(command)
    if reason:
        return {**out, "permissionDecision": "deny", "permissionDecisionReason": reason}
    reason = ask_reason(command)
    if reason:
        return {**out, "permissionDecision": "ask", "permissionDecisionReason": reason}
    heavy = heavy_name(command)
    if heavy:
        curfew = curfew or _load_curfew(prod)
        for ctx in _contexts(env, prod, curfew):
            why = curfew.heavy_refusal(ctx["now"], runs=ctx["runs"], meminfo=ctx["meminfo"], proc=ctx["proc"])
            if why:
                return {**out, "permissionDecision": "deny", "permissionDecisionReason": f"vision guard [heavy: {heavy}]: {why}"}
    if runs_code(command):
        tool_input["command"] = wrapped(command)
        return {**out, "permissionDecision": "allow", "updatedInput": tool_input,
                "permissionDecisionReason": "vision guard: run at low CPU and I/O priority (the user slice caps memory at 6 GB)"}
    return None


def _log(path: Path | None, payload: dict, result: dict | None) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "session": payload.get("session_id"),
               "command": str((payload.get("tool_input") or {}).get("command", ""))[:2000],
               "decision": (result or {}).get("permissionDecision", "none"), "reason": (result or {}).get("permissionDecisionReason", "")}
        with open(path, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass                                                        # a full disk must not turn into "allow": the decision stands


def _whoami() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def main(argv: list[str] | None = None, stdin=None, stdout=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    prod = "--prod" in argv
    if prod and _whoami() != OPS_USER:
        return 0                                                    # another user's Claude (tradestone's own): no decision, no log
    payload: dict = {}
    try:
        payload = json.loads(stdin.read() or "{}")
        result = decide(payload, prod=prod)
    except Exception as e:                                          # noqa: BLE001 - any failure denies
        result = {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                  "permissionDecisionReason": f"vision guard error, command refused: {type(e).__name__}: {e}"}
    log = PROD_LOG if prod else (Path(os.environ["VISION_GUARD_LOG"]) if os.environ.get("VISION_GUARD_LOG") else None)
    _log(log, payload, result)
    if result is not None:
        stdout.write(json.dumps({"hookSpecificOutput": result}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
