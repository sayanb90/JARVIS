#!/usr/bin/env bash
# Release the options-signal work (PR #42: SCRUM-146, 148, 173-195) on the VPS in one go, without a Claude session.
#
#   tmux new -s release
#   cd ~/JARVIS && bash deploy/release.sh            # after the PR is merged to master
#
# Steps, in order (everything is also written to logs/release-<day>.log):
#   0. git pull (fast-forward only)                          stops if it fails; NO_PULL=1 skips it (vision-priv rollback releases
#                                                            the commit it checked out)
#   0b. CI on the released commit (SCRUM-281): the `tests`   stops unless GitHub's CI run for HEAD passed, before anything changes;
#      workflow must have passed on HEAD                     ALLOW_NO_CI="<reason>" releases anyway and records the reason
#   1. pip install -r requirements.lock (SCRUM-280: the       stops if it fails, or if the lock no longer covers requirements.txt
#      exact versions CI tested)
#   2. the `release`-marked smoke set (SCRUM-282): imports,  stops if any test fails: nothing on the server has changed yet.
#      entry points, this box's environment (bus paths,      CI ran the whole suite on this commit (step 0b); FULL_TESTS=1 runs
#      disk, temp dirs, crontab, lock) and engine parity     the whole suite here too
#   3. .env: JARVIS_DEPTH5 (default all: the 5-level book stored for futures and options and for equities; owner decision 15 Nov
#      2026; DEPTH5=fo for F&O only), JARVIS_EXPIRED_STRIKES (default 10), JARVIS_LIVE_SIGNALS=1
#      (order-book signals in the feed), JARVIS_TICK_BUS=1 (feeds publish ticks to the in-memory bus; cadences are per signal in
#      signals/cadence.toml) and JARVIS_SIGNAL_ENGINE=operators (engine v2; "runner" falls back to the first engine).  It never sets
#      JARVIS_LIVE_ORDERS: real orders stay off until the owner sets it by hand.  A backup is made
#      first.  DEPTH5=off leaves the depth switch out; STRIKES=15 widens further.
#   4. crontab: the current one is saved to logs/crontab-backup-<time>.txt, then deploy/crontab is installed, rendered for this repository's path (and with the engine
#      settings: store, memory cap, bus).  It adds the second F&O
#      feed connection, the daily NSE/RBI collectors, and the signals health check (11:40 UTC) and nightly run (12:15 UTC).
#      The install time is recorded (python -m data_layer.jobrun mark-installed): from then a job with no run whose time has passed is "late".
#   5. restarts jarvis-feed and jarvis-viewer (new feed and book code; the F&O feed itself starts from cron each morning)
#   6. the scheduler check, the signal input health check on the last session, and the signal list, with the installed crontab's
#      JARVIS_* settings exported first (deploy/cron-env.sh), so the checks read the same store as the jobs
#
# Release folders (SCRUM-290): where the box uses them (~/JARVIS is a link into ~/jarvis-releases), this script is started by
# `deploy/release_folders.py deploy <sha>` inside the new release folder with RELEASE_LINK=~/JARVIS.  Then it does not pull, and between
# the tests and the settings (step 2b) it switches the link to its own folder: nothing the running jobs use changes before the tests
# pass, and a job started earlier finishes on its old folder.  The crontab is rendered for the link, not the folder.  Run by hand in a
# release folder without RELEASE_LINK, it stops.
#
# A release that reaches the end appends its commit to logs/releases.jsonl (vision-priv rollback reads it).
# It refuses to run while the market is open (03:35 to 10:10 UTC, Monday to Friday).  FORCE=1 overrides.  Nothing is deleted.
# The signal history (Track 1) is built by the signal-backfill cron job; its progress:  python -m signals backfill status
# Never run deploy/data-backfill.sh --apply without --only: its signals step loads a month of ticks into memory.
set -u
cd "$(dirname "$0")/.." || exit 1
DAY="$(date -u +%F)"
TAG="${DAY//-/}"
PY="${PY:-.venv/bin/python}"
DEPTH5="${DEPTH5:-all}"
STRIKES="${STRIKES:-10}"
LINK="${RELEASE_LINK:-}"
mkdir -p logs
LOG="logs/release-${TAG}.log"
exec > >(tee -a "$LOG") 2>&1

step() { printf '\n=== %s ===\n' "$*"; }
stop() { printf '\nSTOPPED: %s\n' "$*"; exit 1; }

dow=$(date -u +%u)
hhmm=$((10#$(date -u +%H%M)))
if [ "${FORCE:-0}" != "1" ] && [ "$dow" -le 5 ] && [ "$hhmm" -ge 335 ] && [ "$hhmm" -lt 1010 ]; then
    stop "the market is open ($(date -u +%H:%M) UTC); restarting the feed now would lose ticks. Run after 10:10 UTC, or FORCE=1."
fi
if [ -f .release.json ] && [ -z "$LINK" ]; then
    stop "this is a release folder: deploy with  python3 deploy/release_folders.py deploy <sha>  (it sets RELEASE_LINK)"
fi
[ -x "$PY" ] || stop "$PY not found: run this from the repository with its virtual environment"
echo "release started $(date -u '+%F %H:%M:%S') UTC"
echo "server: $(nproc) CPUs, $(free -m | awk '/^Mem:/{print $2" MB RAM, "$7" MB available"}')"

step "0. update the code"
if [ -n "$LINK" ]; then
    echo "release folder $(pwd -P): releasing its commit as it is (RELEASE_LINK=$LINK switches after the tests)"
elif [ "${NO_PULL:-0}" = "1" ]; then
    echo "NO_PULL=1: releasing the checked-out commit as it is (vision-priv rollback)"
else
    git pull --ff-only || stop "git pull failed"
fi
git log --oneline -1

step "0b. CI on this commit"
SHA="$(git rev-parse HEAD)"
CI_NOTE="null"
if [ -n "${ALLOW_NO_CI:-}" ]; then
    echo "ALLOW_NO_CI: releasing $SHA without checking CI. Reason: $ALLOW_NO_CI"
    CI_NOTE="$($PY -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$ALLOW_NO_CI")"
else
    $PY deploy/ci_gate.py "$SHA" || stop "CI is not green for $SHA (see the line above): merge only green commits, or ALLOW_NO_CI=\"<reason>\""
fi

step "1. dependencies"
$PY deploy/lock.py --check || stop "requirements.lock does not match requirements*.txt: regenerate it (python deploy/lock.py) in a PR"
$PY -m pip install -q -r requirements.lock || stop "pip install failed"

if [ "${FULL_TESTS:-0}" = "1" ]; then
    step "2. tests: the whole suite (FULL_TESTS=1)"
    $PY -m pytest -q -p no:cacheprovider || stop "tests failed: nothing was changed on the server"
else
    step "2. tests: the release smoke set (pytest -m release; FULL_TESTS=1 runs everything)"
    $PY -m pytest -q -p no:cacheprovider -m release || stop "release tests failed: nothing was changed on the server"
fi

if [ -n "$LINK" ]; then
    step "2b. switch $LINK to this release"
    $PY deploy/release_folders.py switch "$(pwd -P)" --link "$LINK" || stop "could not switch $LINK: the previous release is still live"
fi

step "3. settings in .env"
pairs="JARVIS_EXPIRED_STRIKES=${STRIKES} JARVIS_LIVE_SIGNALS=1 JARVIS_TICK_BUS=1 JARVIS_SIGNAL_ENGINE=operators"
[ "$DEPTH5" != "off" ] && pairs="$pairs JARVIS_DEPTH5=${DEPTH5}"
# shellcheck disable=SC2086
$PY -m data_layer.envfile set $pairs || stop "could not update .env"

step "4. crontab"
crontab -l > "logs/crontab-backup-$(date -u +%Y%m%d-%H%M%S).txt" 2>/dev/null || true
# deploy/crontab is written for /home/jarvis/JARVIS; installed as it is on another user's checkout every job failed at `cd $JARVIS`
# (16 Nov 2026).  So it is rendered for this repository's path first, and the release stops if the old path is still in it.
ROOT="${LINK:-$(pwd)}"                                    # release folders: the link the jobs cd into, never the folder
RENDERED="logs/crontab-rendered-$(date -u +%Y%m%d-%H%M%S).txt"
sed "s#/home/jarvis/JARVIS#${ROOT}#g" deploy/crontab > "$RENDERED" || stop "could not render deploy/crontab"
if [ "$ROOT" != "/home/jarvis/JARVIS" ] && grep -q "/home/jarvis" "$RENDERED"; then
    stop "the rendered crontab still names /home/jarvis ($RENDERED): not installed"
fi
crontab "$RENDERED" || stop "crontab install failed (the previous one is saved in logs/)"
$PY -m data_layer.jobrun mark-installed --by release.sh || echo "   WARN: the crontab install time was not recorded (jobs with no run stay 'never')"
crontab -l | grep -c -E '^[0-9*]' | xargs -I{} echo "{} cron lines installed"
crontab -l | grep -E '^(JARVIS|PATH)' | sed 's/^/   installed: /'

step "5. restart jarvis-feed and jarvis-viewer"
systemctl --user restart jarvis-feed
systemctl --user restart jarvis-viewer
sleep 5
echo "jarvis-feed: $(systemctl --user is-active jarvis-feed)   jarvis-viewer: $(systemctl --user is-active jarvis-viewer)"

step "6. checks"
source deploy/cron-env.sh
$PY -m data_layer.cron_check | tee "logs/cron-check-${TAG}-release.txt"
$PY -m signals health | tee "logs/signals-health-${TAG}-release.txt"
$PY -m signals list | tail -n +1 | wc -l | xargs -I{} echo "{} signal outputs registered"

step "done"
# the commit released, for `vision-priv rollback` (SCRUM-262): it goes back to the one before the newest line here
printf '{"at": "%s", "commit": "%s", "dir": "%s", "no_pull": %s, "full_tests": %s, "allow_no_ci": %s}\n' "$(date -u +%Y-%m-%dT%H:%M:%S)" \
    "$(git rev-parse HEAD)" "$(pwd -P)" "$([ "${NO_PULL:-0}" = "1" ] && echo true || echo false)" \
    "$([ "${FULL_TESTS:-0}" = "1" ] && echo true || echo false)" "$CI_NOTE" >> logs/releases.jsonl
echo "finished $(date -u '+%F %H:%M:%S') UTC.  Signal history progress:  $PY -m signals backfill status"
echo "The F&O feed starts with two connections and the 5-level book at the next session (cron, 03:40 UTC)."
echo "Engine v2 and the paper trader start from cron at 03:44 / 03:45 UTC; after the session:  $PY -m signals latency \$(date -u +%F)"
echo "After that session:  $PY -m data_layer.tick_store size \$(date -u +%F) --segment fo"
