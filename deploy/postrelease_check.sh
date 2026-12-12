#!/usr/bin/env bash
# After a release (SCRUM-265): did it finish, and is the box as it should be?  Read-only.  Run by Vision (as vision, from its clone) after
# `vision-priv release`, or by a person on the VPS.
#
#   bash deploy/postrelease_check.sh [release-log]        # default: the newest logs/release-<day>.log of the prod checkout
#
# Exit code = the number of checks that failed (0: all passed), at most 125.  Checks:
#   1. the release log's latest attempt (from its last "release started" line; release.sh appends every attempt of the day to one file)
#      reached "=== done ===" and has no STOPPED: line (read the script's own last line, never tee's code)
#   2. vision-priv cron-check: no /home/jarvis in the crontab, PATH= and JARVIS= name the checkout, jobrun check exits 0
#   3. vision-priv services: jarvis-feed and jarvis-viewer active
#   4. logs/jobs/installed.json (jobrun mark-installed, written by release.sh) is from today
#   5. python -m ops doctor --post-release: no FAIL (a WARN is printed, not counted)
#
# Options (environment): PROD_ROOT (/home/tradestone/JARVIS)   PRIV (sudo -n -u tradestone /usr/local/sbin/vision-priv)   PY (python3)
#                        TODAY (date -u +%F; tests only)
set -u
PROD_ROOT="${PROD_ROOT:-/home/tradestone/JARVIS}"
PRIV="${PRIV:-sudo -n -u tradestone /usr/local/sbin/vision-priv}"
PY="${PY:-python3}"
TODAY="${TODAY:-$(date -u +%F)}"
cd "$(dirname "$0")/.." || exit 125
FAILED=0
pass() { printf 'PASS  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*"; FAILED=$((FAILED + 1)); }
indent() { sed 's/^/      /'; }

# 1. the release log
LOG="${1:-}"
if [ -z "$LOG" ]; then
    for f in "$PROD_ROOT"/logs/release-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9].log; do   # glob order is sorted: the last is the newest
        [ -f "$f" ] && LOG="$f"
    done
fi
if [ -z "$LOG" ] || [ ! -r "$LOG" ]; then
    fail "release log: none found (${LOG:-$PROD_ROOT/logs/release-<day>.log})"
else
    # only the latest attempt: on 12 Dec 2026 a release stopped at 17:31 and the rollback finished, but its STOPPED: line, earlier in the
    # same day's log, failed the rollback's check, and would have failed every release until midnight UTC (SCRUM-328).  A refusal before
    # "release started" (market hours, release folder) still counts: it lands after the previous attempt's start.  No such line (older
    # logs): the whole file.
    attempt=$(awk '/^release started /{buf=""} {buf = buf $0 "\n"} END{printf "%s", buf}' "$LOG")
    last_step=$(printf '%s' "$attempt" | grep -E '^=== .* ===$' | tail -1)
    stopped=$(printf '%s' "$attempt" | grep -E '^STOPPED:' | tail -1)
    if [ -n "$stopped" ]; then
        fail "release log $LOG: $stopped"
    elif [ "$last_step" != "=== done ===" ]; then
        fail "release log $LOG: last step is '${last_step:-none}', not '=== done ===' (still running, or killed)"
    else
        pass "release log $LOG: reached '=== done ==='"
    fi
fi

# 2 and 3. through the wrapper
for verb in cron-check services; do
    # shellcheck disable=SC2086
    out=$($PRIV $verb 2>&1); code=$?
    if [ "$code" = 0 ]; then
        pass "vision-priv $verb"
    else
        fail "vision-priv $verb (exit $code)"
    fi
    printf '%s\n' "$out" | tail -12 | indent
done

# 4. the crontab install time
at=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["at"])' "$PROD_ROOT/logs/jobs/installed.json" 2>/dev/null)
case "$at" in
    "$TODAY"T*) pass "crontab installed today ($at)";;
    "") fail "logs/jobs/installed.json missing or unreadable: release.sh records the install with jobrun mark-installed";;
    *) fail "crontab install time is $at, not today ($TODAY): step 4 of the release did not finish";;
esac

# 5. ops doctor
out=$(JARVIS_PROD_ROOT="$PROD_ROOT" "$PY" -m ops doctor --post-release 2>&1); code=$?
case "$code" in
    0) pass "ops doctor --post-release";;
    2) pass "ops doctor --post-release (warnings below, not counted)";;
    *) fail "ops doctor --post-release (exit $code)";;
esac
printf '%s\n' "$out" | grep -E '^(WARN|FAIL)|^ {12}' | head -30 | indent

echo
if [ "$FAILED" = 0 ]; then echo "post-release check: all passed"; else echo "post-release check: $FAILED check(s) failed"; fi
[ "$FAILED" -gt 125 ] && FAILED=125
exit "$FAILED"
