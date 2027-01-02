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
#                        KEYS (tradestone's authorized_keys: who may log in as tribunal)  OLD_LIST (Vision's TASKS.md, until it has moved)
#                        SYSTEMD_RUN and SYS_PYTHON, only for tests: the two programs of the system that the sandbox needs
#
#   1. an account that only reads: no password, no shell, no home of its own but a folder for Claude Code.  TheLivingTribunal and
#      tradestone's agent think there; what tradestone's agent approves is run by the runner, not by the agent.
#   2. folders under /var/lib/tribunal: messages, jobs, backups, all root's.
#   3. the program, root-owned, under /usr/local/lib/tribunal, with a copy of Claude Code: no agent can change either.
#   4. the settings in /etc/tribunal.  An existing config.json is kept; the token is typed in later (tribunal token).
#   5. the timer, installed but switched off: it does nothing until `sudo tribunal on`.
#   6. the login `tribunal` (SCRUM-426), in which the owner talks to TheLivingTribunal from the desktop app.  SSH key only, no admin rights, no right
#      to write anything of production; its home holds the task list.  It is not the account of the timed sessions, which stays locked.
# It changes no production file, no job of the service user, and nothing of Vision's setup.  The task list is copied from Vision's home once.
set -u
PROD="${PROD:-/home/tradestone/JARVIS}"
SVC_USER="${SVC_USER:-tradestone}"
OPS_USER="${OPS_USER:-vision}"
READER="${READER:-livingtribunal}"
LOGIN=tribunal                                  # fixed: turns.py and login/managed.json name it too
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
LOGIN_HOME="$ETC/home/$LOGIN"
HOOK="$ETC/etc/claude-code/managed-settings.d/tribunal.json"
KEYS="${KEYS:-$(dirname "$PROD")/.ssh/authorized_keys}"
OLD_LIST="${OLD_LIST:-$ETC/home/$OPS_USER/TASKS.md}"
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
    run rm -f "$HOOK"                           # before the program it starts: a hook without its program blocks
    run rm -f "$CROND" "$CMD" "$CONF/config.json" "$CONF/token.env" "$LIB/claude"
    run rm -rf "$LIB/livingtribunal" "$LIB/roles" "$LIB/login"
    [ -n "$ETC" ] || ! id "$LOGIN" >/dev/null 2>&1 || run setfacl -x "u:$LOGIN" "$(dirname "$PROD")"
    say "left as it is: $STATE (messages, reports, backups), the account $READER, and the login $LOGIN with the task list in $LOGIN_HOME"
    exit 0
fi

# ------------------------------------------------------------------------------------------------------------------- checks
section "checks on this server (read-only)"
for f in tribunal cron config.json livingtribunal/cli.py livingtribunal/runner.py roles/vision.md roles/tradestone.md roles/tribunal.md \
         roles/vision-settings.json login/guard.py login/managed.json login/role.md login/settings.json login/limits.conf; do
    [ -f "$SRC/$f" ] || { say "STOPPED: $SRC/$f missing"; exit 1; }
done
[ -f "$REPO/ops/curfew.py" ] || { say "STOPPED: $REPO/ops/curfew.py missing"; exit 1; }
for u in "$SVC_USER" "$OPS_USER"; do id "$u" >/dev/null 2>&1 || { say "STOPPED: the user $u does not exist"; exit 1; }; done
[ -d "$PROD" ] || { say "STOPPED: no checkout at $PROD (set PROD=...)"; exit 1; }
[ -x "$CLAUDE" ] || { say "STOPPED: no Claude Code at $CLAUDE (set CLAUDE=...)"; exit 1; }
[ -x "$SYSTEMD_RUN" ] || { say "STOPPED: no systemd-run: the sandbox needs it"; exit 1; }
"$SYS_PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null || { say "STOPPED: /usr/bin/python3 must be 3.11 or newer"; exit 1; }
if [ ! -s "$LOGIN_HOME/.ssh/authorized_keys" ]; then
    grep -qsE '^[^#]*(ssh-|ecdsa-|sk-)' "$KEYS" || { say "STOPPED: no SSH key in $KEYS: nobody could log in as $LOGIN (set KEYS=...)"; exit 1; }
fi
if [ ! -e "$LOGIN_HOME/TASKS.md" ]; then
    { [ -f "$OLD_LIST" ] && [ ! -L "$OLD_LIST" ]; } || { say "STOPPED: no task list at $OLD_LIST (set OLD_LIST=...)"; exit 1; }
fi
[ -n "$ETC" ] || command -v setfacl >/dev/null || { say "STOPPED: setfacl is missing (apt-get install acl)"; exit 1; }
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
run install -d -m 0755 "${ROOT_OWNER[@]}" "$STATE/inbox"
for u in "$OPS_USER" "$SVC_USER"; do            # each agent's reports for TheLivingTribunal
    name=vision; [ "$u" = "$OPS_USER" ] || name=tradestone
    if [ -n "$ETC" ]; then run install -d -m 0755 "$STATE/inbox/$name"; else run install -d -m 0755 -o "$u" -g "$u" "$STATE/inbox/$name"; fi
done
if [ -n "$ETC" ]; then run install -d -m 0700 "$STATE/home"; else run install -d -m 0700 -o "$READER" -g "$READER" "$STATE/home"; fi

# ------------------------------------------------------------------------------------------------------------------- 3. program
section "3. the program and its copy of Claude Code"
run install -d -m 0755 "${ROOT_OWNER[@]}" "$LIB" "$LIB/livingtribunal" "$LIB/roles" "$LIB/login"
for f in "$SRC"/livingtribunal/*.py; do run install -m 0644 "${ROOT_OWNER[@]}" "$f" "$LIB/livingtribunal/"; done
run install -m 0644 "${ROOT_OWNER[@]}" "$REPO/ops/curfew.py" "$LIB/livingtribunal/curfew.py"
for f in vision.md tradestone.md tribunal.md vision-settings.json; do run install -m 0644 "${ROOT_OWNER[@]}" "$SRC/roles/$f" "$LIB/roles/"; done
run install -m 0644 "${ROOT_OWNER[@]}" "$SRC/login/guard.py" "$LIB/login/"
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

# ------------------------------------------------------------------------------------------------------------------- 6. the login
section "6. the login $LOGIN"
LOGIN_OWNER=(-o "$LOGIN" -g "$LOGIN")
[ -n "$ETC" ] && LOGIN_OWNER=()
if id "$LOGIN" >/dev/null 2>&1; then
    say "ok: it exists; groups: $(id -nG "$LOGIN")"
    [ "$(id -nG "$LOGIN")" = "$LOGIN" ] || { say "STOPPED: $LOGIN is in other groups; it must be in none"; exit 1; }
else
    run useradd --create-home --user-group --home-dir "/home/$LOGIN" --shell /bin/bash --comment "TheLivingTribunal, the owner's login" "$LOGIN"
fi
[ -n "$ETC" ] || run passwd --quiet --lock "$LOGIN"                # no password: only an SSH key opens it
run install -d -m 0750 "${LOGIN_OWNER[@]}" "$LOGIN_HOME"
run install -d -m 0700 "${LOGIN_OWNER[@]}" "$LOGIN_HOME/.ssh" "$LOGIN_HOME/.claude"
if [ -s "$LOGIN_HOME/.ssh/authorized_keys" ]; then
    say "ok: its SSH keys are kept"
else
    say "the keys that will open it, from $KEYS:"
    ssh-keygen -lf "$KEYS" 2>/dev/null | sed 's/^/  /'
    run install -m 0600 "${LOGIN_OWNER[@]}" "$KEYS" "$LOGIN_HOME/.ssh/authorized_keys"
fi
run install -m 0644 "${LOGIN_OWNER[@]}" "$SRC/login/role.md" "$LOGIN_HOME/.claude/CLAUDE.md"
if [ -e "$LOGIN_HOME/.claude/settings.json" ]; then say "ok: its Claude settings are kept"
else run install -m 0644 "${LOGIN_OWNER[@]}" "$SRC/login/settings.json" "$LOGIN_HOME/.claude/settings.json"; fi
if [ -e "$LOGIN_HOME/TASKS.md" ]; then say "ok: the task list is there already and is kept"
else run install -m 0644 "${LOGIN_OWNER[@]}" "$OLD_LIST" "$LOGIN_HOME/TASKS.md"; fi
if [ -z "$ETC" ]; then
    run setfacl -m "u:$LOGIN:--x" "$(dirname "$PROD")"             # to pass through to what every user may read there; no more
    run setfacl -m "u:$OPS_USER:--x" -m "u:$SVC_USER:--x" "$LOGIN_HOME"    # the other two read the task list
    UID_L=$(id -u "$LOGIN" 2>/dev/null || echo "UID-OF-$LOGIN")
    run install -D -m 0644 "${ROOT_OWNER[@]}" "$SRC/login/limits.conf" "/etc/systemd/system/user-$UID_L.slice.d/50-tribunal.conf"
    run systemctl daemon-reload
fi
# Every user's Claude reads this folder, and refuses to start when it cannot: so its mode is set, whatever the umask is.
run install -d -m 0755 "${ROOT_OWNER[@]}" "$(dirname "$HOOK")"
run install -m 0644 "${ROOT_OWNER[@]}" "$SRC/login/managed.json" "$HOOK"

if [ "$APPLY" = 1 ] && [ -z "$ETC" ]; then
    section "checks of the login"
    BAD=0
    as()   { runuser -u "$1" -- "${@:2}"; }
    must() { if "${@:2}" >/dev/null 2>&1; then say "ok: $1"; else say "FAIL: not true: $1"; BAD=1; fi; }
    never() { if "${@:2}" >/dev/null 2>&1; then say "FAIL: not true: $1"; BAD=1; else say "ok: $1"; fi; }
    must "it reads the code" as "$LOGIN" test -r "$PROD/AGENTS.md"
    must "it reads the logs" as "$LOGIN" test -r "$PROD/logs/jobs/runs.jsonl"
    must "it writes the task list" as "$LOGIN" test -w "$LOGIN_HOME/TASKS.md"
    for d in "$PROD" "$PROD/lake" "$PROD/store" "$PROD/logs" "$STATE" "$STATE/messages" "$LIB"; do
        never "it cannot write $d" as "$LOGIN" test -w "$d"
    done
    for f in "$PROD"/.env* "$PROD"/logs/../.env* "$CONF/token.env" "/home/$OPS_USER/.ssh" "$(dirname "$PROD")/.ssh"; do
        [ ! -e "$f" ] || [ "${f##*/}" = .env.example ] || never "it cannot read $f" as "$LOGIN" test -r "$f"
    done
    never "it has no admin rights" as "$LOGIN" sudo -n true
    must "Vision reads the task list" as "$OPS_USER" test -r "$LOGIN_HOME/TASKS.md"
    never "Vision cannot change the task list" as "$OPS_USER" test -w "$LOGIN_HOME/TASKS.md"
    for u in "$LOGIN" "$OPS_USER" "$SVC_USER"; do must "$u's Claude can read the hook" as "$u" test -r "$HOOK"; done
    asks() { printf '{"tool_name": "mcp__x__%s"}' "$2" | as "$1" sh -c "$("$SYS_PYTHON" -I -c 'import json, sys
print(json.load(open(sys.argv[1]))["hooks"]["PreToolUse"][0]["hooks"][0]["command"])' "$HOOK")" | grep -q '"deny"'; }
    must "it cannot merge a pull request through a connector" asks "$LOGIN" merge_pull_request
    never "it can write tickets" asks "$LOGIN" createJiraIssue
    never "the hook leaves Vision alone" asks "$OPS_USER" merge_pull_request
    never "the hook leaves $SVC_USER alone" asks "$SVC_USER" merge_pull_request
    [ "$BAD" = 0 ] || { say "STOPPED: fix what failed before you use the login"; exit 1; }
fi

section "the login, in the desktop app"
say "Add SSH connection, host $LOGIN@<this server's address>, folder /home/$LOGIN.  If it asks you to sign in to Claude, do that once."

section "left for you on a new server, in this order"
say "1. claude setup-token          (as yourself; it prints a token)"
say "2. sudo tribunal token         (paste it; it is not shown)"
say "3. sudo tribunal check         (every line must say ok)"
say "4. sudo tribunal trial         (one session with one harmless task; watch it)"
say "5. sudo tribunal on            (the timer: 16:30 and 04:30 IST, two sessions a day)"
say "any time: sudo tribunal status, sudo tribunal off"
[ "$APPLY" = 1 ] || say "This was a dry run: run again with --apply."
exit 0
