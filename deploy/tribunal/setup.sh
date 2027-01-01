#!/usr/bin/env bash
# Set up TheLivingTribunal on the VPS: the timed sessions of Vision and tradestone (SCRUM-416).  Same shape as deploy/vision/setup.sh.
#
#   sudo bash deploy/tribunal/setup.sh                    # DRY RUN: checks the server, prints every command; changes nothing
#   sudo bash deploy/tribunal/setup.sh --apply            # does it; the timer stays OFF
#   sudo bash deploy/tribunal/setup.sh --remove           # DRY RUN of the rollback: timer, command, code and settings
#   sudo bash deploy/tribunal/setup.sh --remove --apply   # does the rollback (messages, backups and the account stay)
#
# Options (environment): PROD (/home/tradestone/JARVIS)  SVC_USER (tradestone)  OPS_USER (vision)  READER (livingtribunal)
#                        CLAUDE (tradestone's Claude Code)  ETC (/), only for tests: every system path is written under it
#                        SYSTEMD_RUN and SYS_PYTHON, only for tests: the two programs of the system that the sandbox needs
#
#   1. an account that only reads: no password, no shell, no home of its own but a folder for Claude Code.  TheLivingTribunal and
#      tradestone's agent think there; what tradestone's agent approves is run by the runner, not by the agent.
#   2. folders under /var/lib/tribunal: messages, jobs, backups, all root's.
#   3. the program, root-owned, under /usr/local/lib/tribunal, with a copy of Claude Code: no agent can change either.
#   4. the settings in /etc/tribunal.  An existing config.json is kept; the token is typed in later (tribunal token).
#   5. the timer, installed but switched off: it does nothing until `sudo tribunal on`.
# It changes no production file, no job of the service user, and nothing of Vision's setup.
set -u
PROD="${PROD:-/home/tradestone/JARVIS}"
SVC_USER="${SVC_USER:-tradestone}"
OPS_USER="${OPS_USER:-vision}"
READER="${READER:-livingtribunal}"
ETC="${ETC:-}"
ETC="${ETC%/}"
REPO="${REPO:-$(cd "$(dirname "$0")/../.." && pwd)}"
CLAUDE="${CLAUDE:-$(dirname "$PROD")/.local/bin/claude}"
SYSTEMD_RUN="${SYSTEMD_RUN:-/usr/bin/systemd-run}"
SYS_PYTHON="${SYS_PYTHON:-/usr/bin/python3}"
SRC="$REPO/deploy/tribunal"
STATE="$ETC/var/lib/tribunal"
LIB="$ETC/usr/local/lib/tribunal"
CMD="$ETC/usr/local/sbin/tribunal"
CONF="$ETC/etc/tribunal"
CROND="$ETC/etc/cron.d/tribunal"
APPLY=0
REMOVE=0
for a in "$@"; do
    case "$a" in
        --apply) APPLY=1;;
        --remove) REMOVE=1;;
        *) printf 'unknown option %s (use --apply, --remove)\n' "$a"; exit 2;;
    esac
done

say()  { printf '%s\n' "$*"; }
section() { printf '\n=== %s ===\n' "$*"; }
run()  { if [ "$APPLY" = 1 ]; then printf '+'; printf ' %q' "$@"; printf '\n'; "$@" || { say "FAILED: $*"; exit 1; }; else printf 'would run:'; printf ' %q' "$@"; printf '\n'; fi; }

if [ "$APPLY" = 1 ] && [ "$(id -u)" != "0" ] && [ -z "$ETC" ]; then
    say "STOPPED: --apply needs root (sudo bash deploy/tribunal/setup.sh --apply)"; exit 1
fi
if [ "$APPLY" = 1 ]; then
    read -r DOW HHMM < <(if [ -n "${SETUP_NOW:-}" ]; then printf '%s\n' "$SETUP_NOW"; else date -u '+%u %H%M'; fi)
    if [ "$DOW" -le 5 ] && [ $((10#$HHMM)) -ge 335 ] && [ $((10#$HHMM)) -lt 1010 ]; then
        say "STOPPED: market hours (09:05-15:40 IST on weekdays); run --apply after 15:40 IST"; exit 1
    fi
    say "APPLYING changes"
else
    say "DRY RUN: nothing is changed. Run again with --apply to do it."
fi
ROOT_OWNER=(-o root -g root)
[ -n "$ETC" ] && ROOT_OWNER=()                 # a test's fake root belongs to the test

# ------------------------------------------------------------------------------------------------------------------- rollback
if [ "$REMOVE" = 1 ]; then
    section "remove the timer, the command, the code and the settings"
    run rm -f "$CROND" "$CMD" "$CONF/config.json" "$CONF/token.env" "$LIB/claude"
    run rm -rf "$LIB/livingtribunal" "$LIB/roles"
    say "left as it is: $STATE (messages, reports, backups) and the account $READER"
    exit 0
fi

# ------------------------------------------------------------------------------------------------------------------- checks
section "checks on this server (read-only)"
for f in tribunal cron config.json livingtribunal/cli.py livingtribunal/runner.py roles/vision.md roles/tradestone.md roles/tribunal.md roles/vision-settings.json; do
    [ -f "$SRC/$f" ] || { say "STOPPED: $SRC/$f missing"; exit 1; }
done
[ -f "$REPO/ops/curfew.py" ] || { say "STOPPED: $REPO/ops/curfew.py missing"; exit 1; }
for u in "$SVC_USER" "$OPS_USER"; do id "$u" >/dev/null 2>&1 || { say "STOPPED: the user $u does not exist"; exit 1; }; done
[ -d "$PROD" ] || { say "STOPPED: no checkout at $PROD (set PROD=...)"; exit 1; }
[ -x "$CLAUDE" ] || { say "STOPPED: no Claude Code at $CLAUDE (set CLAUDE=...)"; exit 1; }
[ -x "$SYSTEMD_RUN" ] || { say "STOPPED: no systemd-run: the sandbox needs it"; exit 1; }
"$SYS_PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null || { say "STOPPED: /usr/bin/python3 must be 3.11 or newer"; exit 1; }
say "ok: production $PROD, users $SVC_USER and $OPS_USER, Claude Code $CLAUDE"

# ------------------------------------------------------------------------------------------------------------------- 1. account
section "1. the read-only account $READER"
if id "$READER" >/dev/null 2>&1; then
    say "ok: it exists; groups: $(id -nG "$READER")"
    [ "$(id -nG "$READER")" = "$READER" ] || { say "STOPPED: $READER is in other groups; it must be in none"; exit 1; }
else
    run useradd --system --user-group --no-create-home --home-dir /var/lib/tribunal/home --shell /usr/sbin/nologin --comment "JARVIS agents, read-only" "$READER"
fi

# ------------------------------------------------------------------------------------------------------------------- 2. folders
section "2. folders"
run install -d -m 0755 "${ROOT_OWNER[@]}" "$STATE" "$STATE/messages" "$STATE/jobs" "$STATE/desk" "$STATE/desk/code" "$STATE/desk/logs"
run install -d -m 0700 "${ROOT_OWNER[@]}" "$STATE/backup"
if [ -n "$ETC" ]; then run install -d -m 0700 "$STATE/home"; else run install -d -m 0700 -o "$READER" -g "$READER" "$STATE/home"; fi

# ------------------------------------------------------------------------------------------------------------------- 3. program
section "3. the program and its copy of Claude Code"
run install -d -m 0755 "${ROOT_OWNER[@]}" "$LIB" "$LIB/livingtribunal" "$LIB/roles"
for f in "$SRC"/livingtribunal/*.py; do run install -m 0644 "${ROOT_OWNER[@]}" "$f" "$LIB/livingtribunal/"; done
run install -m 0644 "${ROOT_OWNER[@]}" "$REPO/ops/curfew.py" "$LIB/livingtribunal/curfew.py"
for f in vision.md tradestone.md tribunal.md vision-settings.json; do run install -m 0644 "${ROOT_OWNER[@]}" "$SRC/roles/$f" "$LIB/roles/"; done
run install -m 0755 "${ROOT_OWNER[@]}" "$CLAUDE" "$LIB/claude"
run install -D -m 0755 "${ROOT_OWNER[@]}" "$SRC/tribunal" "$CMD"

# ------------------------------------------------------------------------------------------------------------------- 4. settings
section "4. settings"
run install -d -m 0755 "${ROOT_OWNER[@]}" "$CONF"
if [ -f "$CONF/config.json" ]; then say "ok: $CONF/config.json is kept as it is"; else run install -m 0644 "${ROOT_OWNER[@]}" "$SRC/config.json" "$CONF/config.json"; fi
if [ -f "$CONF/token.env" ]; then say "ok: the token file is kept"; else run install -m 0600 "${ROOT_OWNER[@]}" /dev/null "$CONF/token.env"; fi

# ------------------------------------------------------------------------------------------------------------------- 5. timer
section "5. the timer (it stays OFF until: sudo tribunal on)"
run install -D -m 0644 "${ROOT_OWNER[@]}" "$SRC/cron" "$CROND"

section "left for you, in this order"
say "1. claude setup-token          (as yourself; it prints a token)"
say "2. sudo tribunal token         (paste it; it is not shown)"
say "3. sudo tribunal check         (every line must say ok)"
say "4. sudo tribunal trial         (one session with one harmless task; watch it)"
say "5. sudo tribunal on            (the timer: 01:15 IST, one session a day)"
say "any time: sudo tribunal status, sudo tribunal off"
[ "$APPLY" = 1 ] || say "This was a dry run: run again with --apply."
exit 0
