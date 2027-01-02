#!/usr/bin/env bash
# vision-priv (SCRUM-262): the one privileged command of the vision user.  Installed root-owned as /usr/local/sbin/vision-priv by
# deploy/vision/setup.sh, with  /etc/sudoers.d/vision:  vision ALL=(tradestone) NOPASSWD: /usr/local/sbin/vision-priv
#
#   sudo -n -u tradestone /usr/local/sbin/vision-priv <verb> [args]          (runs as tradestone, in the prod checkout)
#
# Fixed verbs; any other verb or argument exits 2.  Vision never passes a command: a job is a NAME from the installed crontab, and
# jobrun runs that crontab line exactly as cron would.
#
#   status [--json]                     jobrun status                                                  read-only
#   cron-check                          jobrun check, no /home/jarvis in the crontab, PATH= and JARVIS=   read-only
#   services                            systemctl --user is-active jarvis-feed jarvis-viewer           read-only
#   stack <job>                         py-spy dump of the job's running process (pid from runs.jsonl)  read-only
#   start <job> [--approved]            jobrun start <job> --by vision       a free job (/etc/vision/free-jobs) outside market hours;
#   stop <job> [--force] [--approved]   jobrun stop <job>                    anything else needs --approved; heavy jobs (signal-backfill,
#                                                                             signal-repair, signals-nightly, expired-backfill) never START
#                                                                             03:40-10:05 UTC
#   restart feed|viewer --approved [--market-hours]    systemctl --user restart jarvis-<x>; refused 03:35-10:10 UTC on weekdays
#                                                      unless --market-hours is also given
#   cron-plan --approved [--template-schedules]        backup, jobrun wrap --add-missing into logs/vision/, diff and sha256
#   cron-apply <sha256> --approved                     installs that proposal if its hash and the crontab it was made from still match,
#                                                      then jobrun check must exit 0 (else the backup goes back)
#   release --approved                                 deploy/release.sh, detached; refused 03:35-10:10 UTC on weekdays
#   rollback --approved                                the previous commit in logs/releases.jsonl, then release.sh with NO_PULL=1
#
# Exit codes: 0 ok, 1 the action failed, 2 usage (unknown verb or argument), 3 needs the owner's go (--approved) or the market is open.
# Every call is appended to logs/vision/actions.jsonl (time, caller, verb, job, approved, exit code).
#
# --approved is reachable only through a prompt the owner answers: the guard (a managed hook vision cannot remove) asks for every command carrying it.
# Test hooks (PRIV_ROOT, PRIV_PY, PRIV_PYSPY, PRIV_FREE_JOBS, PRIV_NOW="<1-7 weekday> <HHMM>") are ignored when called through sudo.
set -u
umask 0002

if [ -n "${SUDO_USER:-}" ]; then
    unset PRIV_ROOT PRIV_PY PRIV_PYSPY PRIV_FREE_JOBS PRIV_NOW
    export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
fi
ROOT="${PRIV_ROOT:-/home/tradestone/JARVIS}"
PY="${PRIV_PY:-$ROOT/.venv/bin/python}"
PYSPY="${PRIV_PYSPY:-$ROOT/.venv/bin/py-spy}"
FREE_JOBS="${PRIV_FREE_JOBS:-/etc/vision/free-jobs}"
export TMPDIR=/var/tmp/pt
XDG_RUNTIME_DIR="/run/user/$(id -u)"
export XDG_RUNTIME_DIR
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
ACTIONS="$ROOT/logs/vision/actions.jsonl"

VERB="${1:-}"
JOB=""
APPROVED=no
CODE=2

record() {
    [[ "$VERB" =~ ^[a-z-]{1,20}$ ]] || VERB="invalid"
    [ -d "$ROOT/logs" ] || return 0                 # no checkout: nothing to record into, and nothing is created
    mkdir -p "$ROOT/logs/vision" 2>/dev/null
    printf '{"at": "%s", "by": "%s", "verb": "%s", "job": "%s", "approved": "%s", "code": %s}\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%S)" "${SUDO_USER:-$(id -un)}" "$VERB" "$JOB" "$APPROVED" "$CODE" >> "$ACTIONS" 2>/dev/null
}
trap record EXIT

finish() { CODE="$1"; exit "$1"; }
usage() { printf 'vision-priv: %s\n' "$*" >&2; finish 2; }
fail() { printf 'vision-priv: %s\n' "$*" >&2; finish 1; }
needs_go() { printf 'vision-priv: %s: needs the owner'"'"'s go (--approved)\n' "$*" >&2; finish 3; }

now_dow_hhmm() { if [ -n "${PRIV_NOW:-}" ]; then printf '%s\n' "$PRIV_NOW"; else date -u '+%u %H%M'; fi; }
# in_window START END: true on a weekday when START <= HHMM < END (UTC)
in_window() {
    local dow hhmm
    read -r dow hhmm < <(now_dow_hhmm)
    hhmm=$((10#$hhmm))
    [ "$dow" -le 5 ] && [ "$hhmm" -ge "$1" ] && [ "$hhmm" -lt "$2" ]
}
market_hours() { in_window 340 1005; }          # = ops/curfew.py SESSION_UTC: no job control without a go
release_hours() { in_window 335 1010; }         # = deploy/release.sh's own refusal
# Heavy jobs never START in market hours, even with the go (AGENTS.md: the box has 4 cores and 16 GB; the feeds and engines come first).
# Stopping one is allowed with the go: a runaway backfill in the session is exactly what to stop.
HEAVY_JOBS="signal-backfill signal-backfill-weekend signal-repair signal-repair-weekend signals-nightly expired-backfill"
is_heavy() { case " $HEAVY_JOBS " in *" $1 "*) return 0;; esac; return 1; }

valid_job() { [[ "$1" =~ ^[a-z0-9][a-z0-9-]{0,63}$ ]] || usage "not a job name: '$1'"; }
is_free() { grep -qxF -- "$1" < <(sed -e 's/#.*//' -e 's/[[:space:]]//g' "$FREE_JOBS" 2>/dev/null); }

cd "$ROOT" 2>/dev/null || fail "no checkout at $ROOT"
{ [ -f "$PY" ] && [ -x "$PY" ]; } || fail "$PY not found"
[ $# -ge 1 ] || usage "no verb (status, cron-check, services, stack, start, stop, restart, cron-plan, cron-apply, release, rollback)"
shift

# ---------------------------------------------------------------- arguments: every verb takes exactly what it lists, nothing else
FORCE=no; JSON=no; TEMPLATE=no; MARKET=no; ARG=""
parse_flags() {     # parse_flags "<allowed flags>" args...
    local allowed=" $1 "; shift
    for a in "$@"; do
        case "$allowed" in *" $a "*) ;; *) usage "$VERB does not take '$a'";; esac
        case "$a" in
            --approved) APPROVED=yes;; --force) FORCE=yes;; --json) JSON=yes;;
            --template-schedules) TEMPLATE=yes;; --market-hours) MARKET=yes;;
        esac
    done
}
take_one() {        # take_one <what> args...: the verb's one positional argument must be there
    local what="$1"; shift
    [ $# -ge 1 ] || usage "$VERB needs a $what"
}

case "$VERB" in
    status)     parse_flags "--json" "$@";;
    cron-check|services) parse_flags "" "$@";;
    stack)      take_one job "$@"; JOB="$1"; valid_job "$JOB"; shift; parse_flags "" "$@";;
    start)      take_one job "$@"; JOB="$1"; valid_job "$JOB"; shift; parse_flags "--approved" "$@";;
    stop)       take_one job "$@"; JOB="$1"; valid_job "$JOB"; shift; parse_flags "--approved --force" "$@";;
    restart)    take_one service "$@"; ARG="$1"; JOB="$1"; shift; parse_flags "--approved --market-hours" "$@"
                case "$ARG" in feed|viewer) ;; *) usage "restart takes feed or viewer, not '$ARG'";; esac;;
    cron-plan)  parse_flags "--approved --template-schedules" "$@";;
    cron-apply) take_one sha256 "$@"; ARG="$1"; shift; parse_flags "--approved" "$@"
                [[ "$ARG" =~ ^[0-9a-f]{64}$ ]] || usage "cron-apply needs the 64-character sha256 that cron-plan printed";;
    release|rollback) parse_flags "--approved" "$@";;
    *)          usage "unknown verb '$VERB'";;
esac

# ---------------------------------------------------------------- the verbs
open_pid() {        # the pid of the job's open run, from runs.jsonl only
    "$PY" - "$1" <<'EOF'
import sys
from data_layer import jobrun
runs = [r for r in jobrun._pair(jobrun.load_runs()).get(sys.argv[1], []) if r["end"] is None and r["pid"]]
print(runs[-1]["pid"] if runs else "")
EOF
}

proposal_dir="$ROOT/logs/vision"
latest_file="$proposal_dir/crontab-proposed.latest"

case "$VERB" in
status)
    if [ "$JSON" = yes ]; then "$PY" -m data_layer.jobrun status --json; else "$PY" -m data_layer.jobrun status; fi
    # jobrun status exits 1 when a job is failed or late: that is news, not a failure of this verb
    finish 0;;

cron-check)
    bad=0
    "$PY" -m data_layer.jobrun check || bad=1
    tab="$(crontab -l 2>/dev/null)" || { echo "FAIL: no installed crontab"; finish 1; }
    n=$(printf '%s\n' "$tab" | grep -c /home/jarvis/)
    if [ "$n" = 0 ]; then echo "ok: no /home/jarvis paths in the crontab"; else echo "FAIL: $n line(s) name /home/jarvis"; bad=1; fi
    j=$(printf '%s\n' "$tab" | grep -E '^JARVIS=' | head -1)
    if [ "$j" = "JARVIS=$ROOT" ]; then echo "ok: $j"; else echo "FAIL: crontab has '${j:-no JARVIS= line}', want JARVIS=$ROOT"; bad=1; fi
    p=$(printf '%s\n' "$tab" | grep -E '^PATH=' | head -1)
    case "$p" in *"$ROOT/.venv/bin"*) echo "ok: PATH= has $ROOT/.venv/bin";; *) echo "FAIL: crontab PATH= does not name $ROOT/.venv/bin"; bad=1;; esac
    names=$(printf '%s\n' "$tab" | grep -oE '^JARVIS_[A-Z0-9_]+' | tr '\n' ' ')
    echo "settings in the crontab (names only): ${names:-none}"
    finish "$bad";;

services)
    bad=0
    for s in jarvis-feed jarvis-viewer; do
        st=$(systemctl --user is-active "$s" 2>/dev/null)
        echo "$s: ${st:-unknown}"
        [ "$st" = active ] || bad=1
    done
    finish "$bad";;

stack)
    pid=$(open_pid "$JOB") || fail "could not read runs.jsonl"
    [ -n "$pid" ] || fail "$JOB has no open run in logs/jobs/runs.jsonl: nothing to inspect"
    [ -d "/proc/$pid" ] || fail "$JOB's recorded pid $pid is not running"
    [ -x "$PYSPY" ] || fail "py-spy is not installed ($PYSPY); it comes with requirements.txt at the next release"
    "$PYSPY" dump --subprocesses --pid "$pid" || fail "py-spy dump failed"
    finish 0;;

start|stop)
    if [ "$VERB" = start ] && is_heavy "$JOB" && market_hours; then
        printf 'vision-priv: %s is heavy: it never starts 03:40-10:05 UTC on weekdays, even with the go\n' "$JOB" >&2; finish 3
    fi
    if market_hours && [ "$APPROVED" != yes ]; then needs_go "$VERB $JOB during market hours (03:40-10:05 UTC)"; fi
    if ! is_free "$JOB" && [ "$APPROVED" != yes ]; then needs_go "$VERB $JOB (not in $FREE_JOBS)"; fi
    if [ "$VERB" = start ]; then
        "$PY" -m data_layer.jobrun start "$JOB" --by vision || finish 1
    elif [ "$FORCE" = yes ]; then
        "$PY" -m data_layer.jobrun stop "$JOB" --force || finish 1
    else
        "$PY" -m data_layer.jobrun stop "$JOB" || finish 1
    fi
    finish 0;;

restart)
    [ "$APPROVED" = yes ] || needs_go "restart $ARG"
    if release_hours && [ "$MARKET" != yes ]; then needs_go "restart $ARG while the market is open (add --market-hours with the go)"; fi
    systemctl --user restart "jarvis-$ARG" || fail "restart of jarvis-$ARG failed"
    sleep "${PRIV_SLEEP:-5}"
    st=$(systemctl --user is-active "jarvis-$ARG")
    echo "jarvis-$ARG: $st"
    [ "$st" = active ] || finish 1
    finish 0;;

cron-plan)
    [ "$APPROVED" = yes ] || needs_go "cron-plan"
    mkdir -p "$proposal_dir" || fail "cannot create $proposal_dir"
    ts=$(date -u +%Y%m%d-%H%M%S)
    backup="$proposal_dir/crontab-backup-$ts"
    proposed="$proposal_dir/crontab-proposed-$ts"
    crontab -l > "$backup" 2>/dev/null || fail "no installed crontab to start from"
    if [ "$TEMPLATE" = yes ]; then
        "$PY" -m data_layer.jobrun wrap --file "$backup" --add-missing --template-schedules > "$proposed" || fail "jobrun wrap failed"
    else
        "$PY" -m data_layer.jobrun wrap --file "$backup" --add-missing > "$proposed" || fail "jobrun wrap failed"
    fi
    if [ "$ROOT" != /home/jarvis/JARVIS ] && grep -q /home/jarvis/ "$proposed"; then fail "the proposal names /home/jarvis ($proposed): not offered"; fi
    printf '%s %s\n' "$proposed" "$backup" > "$latest_file"
    diff -u "$backup" "$proposed"
    echo "proposal: $proposed"
    echo "sha256:   $(sha256sum "$proposed" | cut -d' ' -f1)"
    echo "install it with:  sudo -n -u tradestone /usr/local/sbin/vision-priv cron-apply <that sha256> --approved"
    finish 0;;

cron-apply)
    [ "$APPROVED" = yes ] || needs_go "cron-apply"
    [ -f "$latest_file" ] || fail "no proposal: run cron-plan first"
    read -r proposed backup < "$latest_file"
    [ -f "$proposed" ] && [ -f "$backup" ] || fail "the proposal or its backup is gone: run cron-plan again"
    have=$(sha256sum "$proposed" | cut -d' ' -f1)
    [ "$have" = "$ARG" ] || fail "sha256 mismatch: the proposal is $have, the go was for $ARG; nothing installed"
    crontab -l 2>/dev/null | cmp -s - "$backup" || fail "the installed crontab changed since cron-plan: run cron-plan again; nothing installed"
    crontab "$proposed" || fail "crontab install failed; the old one is unchanged"
    "$PY" -m data_layer.jobrun mark-installed --by vision-priv || echo "WARN: the install time was not recorded"
    if "$PY" -m data_layer.jobrun check; then
        rm -f "$latest_file"
        echo "installed $proposed; jobrun check: no drift"
        finish 0
    fi
    crontab "$backup" && echo "jobrun check failed: the previous crontab ($backup) is back" >&2
    finish 1;;

release|rollback)
    [ "$APPROVED" = yes ] || needs_go "$VERB"
    if release_hours; then needs_go "$VERB while the market is open (03:35-10:10 UTC on weekdays)"; fi
    [ -f deploy/release.sh ] || fail "deploy/release.sh not found"
    if [ -n "$(git status --porcelain --untracked-files=no)" ]; then fail "the prod checkout has local changes: not touching it"; fi
    launch="logs/release-launch-$(date -u +%Y%m%d-%H%M%S).log"
    if [ -L "$ROOT" ]; then
        # release folders (SCRUM-290): a new folder per release; ~/JARVIS is switched only after its tests pass.  rollback deploys the
        # folder before the current one again.  Nothing is reset in place.
        if [ "$VERB" = rollback ]; then set -- rollback; else set -- deploy --latest; fi
        setsid nohup env JARVIS_LINK="$ROOT" JARVIS_RELEASES="$(dirname "$(readlink -f "$ROOT")")" \
            "$PY" deploy/release_folders.py "$@" > "$launch" 2>&1 < /dev/null &
        echo "release_folders.py $* started, pid $!, output in $ROOT/$launch and logs/release-$(date -u +%Y%m%d).log"
        echo "read the script's own last line, not a tee exit code; then run deploy/postrelease_check.sh"
        finish 0
    fi
    if [ "$VERB" = rollback ]; then
        prev=$("$PY" - <<'EOF'
import json
from pathlib import Path
recs = []
for line in Path("logs/releases.jsonl").read_text().splitlines() if Path("logs/releases.jsonl").exists() else []:
    try:
        rec = json.loads(line)
    except ValueError:
        continue
    if isinstance(rec, dict) and isinstance(rec.get("commit"), str) and len(rec["commit"]) == 40:
        recs.append(rec["commit"])
cur = recs[-1] if recs else None
older = [c for c in recs if c != cur]
print(older[-1] if older else "")
EOF
)
        [ -n "$prev" ] || fail "logs/releases.jsonl has no earlier release to go back to"
        git cat-file -e "$prev^{commit}" 2>/dev/null || fail "commit $prev is not in the prod checkout"
        JOB="${prev:0:12}"
        git checkout -q master && git reset -q --keep "$prev" || fail "could not move master to $prev"
        echo "master is at $(git log --oneline -1); the next release's git pull brings it forward again"
        setsid nohup env NO_PULL=1 bash deploy/release.sh > "$launch" 2>&1 < /dev/null &
    else
        setsid nohup bash deploy/release.sh > "$launch" 2>&1 < /dev/null &
    fi
    echo "release.sh started, pid $!, output in $ROOT/$launch and logs/release-$(date -u +%Y%m%d).log"
    echo "read the script's own last line, not a tee exit code; then run deploy/postrelease_check.sh"
    finish 0;;
esac
