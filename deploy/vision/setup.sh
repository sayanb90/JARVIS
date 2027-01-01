#!/usr/bin/env bash
# Set up the vision user on the VPS: Vision, the resident ops agent (SCRUM-262).  Modelled on deploy/research/setup.sh.
#
#   sudo bash deploy/vision/setup.sh                    # DRY RUN: checks the server, prints every command; changes nothing
#   sudo bash deploy/vision/setup.sh --apply            # does it, then runs the self-checks as vision and stops on any FAIL
#   sudo bash deploy/vision/setup.sh --remove           # DRY RUN of the rollback: ACL entries, sudoers, wrapper, settings, guard
#   sudo bash deploy/vision/setup.sh --remove --apply   # does the rollback (the user and its home stay; userdel is yours)
#
# Options (environment): PROD (/home/tradestone/JARVIS)  SVC_USER (tradestone)  OPS_USER (vision)  STORE (from the installed crontab's
#                        JARVIS_SIGNAL_STORE, else $PROD/store)  CPU_QUOTA (150%)  MEM_HIGH (5G)  MEM_MAX (6G)  TASKS_MAX (512)
#                        ETC (/), only for tests: every system path is written under it
#
# What it does, and why each part is safe for production:
#   1. packages: acl (setfacl), gh (pull requests).  No bubblewrap: Claude Code's own sandbox is OFF for vision (8 Dec 2026).  Ubuntu's
#      bwrap-userns-restrict profile runs bwrap's children as unpriv_bwrap, with no capabilities, and Claude's seccomp helper (exec'd from a
#      file descriptor, so no path to give a profile) then fails on every command: apparmor DENIED capname=sys_admin.  The owner chose to
#      keep Ubuntu's hardening and drop the sandbox: the fence is the OS user, the ACLs, the wrapper, the guard and the permission rules.
#   2. the vision user: no password, no sudo group, no tradestone group, home 750, lingering on (its own systemd user manager).
#   3. read access to prod.  On 7 Dec 2026 every file under lake/, store/ and logs/ was 664 and the checkout 775 (umask 0002), so
#      "other" can already read them: vision needs only to pass through /home/tradestone (750), given as a traverse-only ACL (--x).
#      Directories under lake/, store/ and logs/ also get a DEFAULT ACL entry for vision (rX): while a default ACL exists, a new file's
#      mode comes from it and not from the writer's umask, so a service that later runs with umask 077 still leaves files vision can read.
#      Files that other users cannot read today are listed, and only those get an ACL entry.  It never changes the owner or mode of a
#      prod file.  .env gets an explicit --- entry for vision.
#   4. vision's own space: /var/tmp/vision (scratch, guard log), /var/tmp/pt-vision (pytest temp; short path, real disk).
#   5. operating-system limits on everything vision runs (user-slice drop-in): 6 GB memory, no swap, 1.5 CPUs, low I/O and CPU weight.
#   6. the fence, all root-owned: /usr/local/sbin/vision-priv (deploy/vision/priv.sh), /etc/sudoers.d/vision (only that wrapper, as
#      tradestone), /etc/vision/free-jobs, /etc/claude-code/managed-settings.json with the signal store filled in,
#      /usr/local/lib/vision/{guard.py,curfew.py}.
#   7. self-checks as vision.
# --apply refuses to run on weekdays 03:40-10:05 UTC: the ACL walk lists every directory under the lake.
set -u
PROD="${PROD:-/home/tradestone/JARVIS}"
SVC_USER="${SVC_USER:-tradestone}"
OPS_USER="${OPS_USER:-vision}"
CPU_QUOTA="${CPU_QUOTA:-150%}"
MEM_HIGH="${MEM_HIGH:-5G}"
MEM_MAX="${MEM_MAX:-6G}"
TASKS_MAX="${TASKS_MAX:-512}"
ETC="${ETC:-}"                      # tests only: a fake root for the system paths
ETC="${ETC%/}"
REPO="${REPO:-$(cd "$(dirname "$0")/../.." && pwd)}"
ACL_DIRS="lake store logs"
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
warn() { printf 'WARNING: %s\n' "$*"; WARNINGS=$((WARNINGS + 1)); }
WARNINGS=0
run()  { if [ "$APPLY" = 1 ]; then printf '+ %s\n' "$*"; eval "$*" || { say "FAILED: $*"; exit 1; }; else printf 'would run: %s\n' "$*"; fi; }

if [ "$APPLY" = 1 ] && [ "$(id -u)" != "0" ]; then
    say "STOPPED: --apply needs root (sudo bash deploy/vision/setup.sh --apply)"; exit 1
fi
if [ "$APPLY" = 1 ]; then
    read -r DOW HHMM < <(if [ -n "${SETUP_NOW:-}" ]; then printf '%s\n' "$SETUP_NOW"; else date -u '+%u %H%M'; fi)
    if [ "$DOW" -le 5 ] && [ $((10#$HHMM)) -ge 340 ] && [ $((10#$HHMM)) -lt 1005 ]; then
        say "STOPPED: the market session is on (03:40-10:05 UTC on weekdays); run --apply after 10:05 UTC"; exit 1
    fi
fi
[ "$APPLY" = 1 ] && say "APPLYING changes" || say "DRY RUN: nothing is changed. Run again with --apply to do it."

[ -d "$PROD" ] || { say "STOPPED: no checkout at $PROD (set PROD=...)"; exit 1; }
SVC_HOME="$(dirname "$PROD")"
ENVF="$PROD/.env"
OPS_HOME="/home/$OPS_USER"
LIB="$ETC/usr/local/lib/vision"
PRIV="$ETC/usr/local/sbin/vision-priv"
SUDOERS="$ETC/etc/sudoers.d/vision"
FREE="$ETC/etc/vision/free-jobs"
MANAGED="$ETC/etc/claude-code/managed-settings.json"
OPS_SETTINGS="$ETC$OPS_HOME/.claude/settings.json"
CROND="$ETC/etc/cron.d/vision"

# ------------------------------------------------------------------------------------------------------------------- rollback
if [ "$REMOVE" = 1 ]; then
    section "remove: ACL entries for $OPS_USER, the wrapper, sudoers, settings and guard"
    run "setfacl -x u:$OPS_USER '$SVC_HOME'"
    for d in $ACL_DIRS; do
        [ -e "$PROD/$d" ] || continue
        run "nice -n 19 ionice -c3 setfacl -R -x u:$OPS_USER '$PROD/$d'"
        run "nice -n 19 ionice -c3 setfacl -R -k '$PROD/$d'"
    done
    run "setfacl -x u:$OPS_USER '$ENVF' 2>/dev/null; true"
    run "chattr -i '$OPS_SETTINGS' 2>/dev/null; true"
    run "rm -f '$SUDOERS' '$PRIV' '$FREE' '$MANAGED' '$OPS_SETTINGS' '$CROND' '$LIB/guard.py' '$LIB/curfew.py'"
    say "left as it is: the user $OPS_USER and $OPS_HOME (remove with  userdel -r $OPS_USER  when you are sure), the slice drop-in"
    exit 0
fi

# ------------------------------------------------------------------------------------------------------------------- checks
section "checks on this server (read-only)"
id "$SVC_USER" >/dev/null 2>&1 || { say "STOPPED: the service user $SVC_USER does not exist"; exit 1; }
say "prod checkout: $PROD  (service user $SVC_USER, ops user $OPS_USER)"
for f in deploy/vision/priv.sh deploy/vision/guard.py deploy/vision/managed-settings.json deploy/vision/settings.json deploy/vision/free-jobs ops/curfew.py; do
    [ -f "$REPO/$f" ] || { say "STOPPED: $REPO/$f missing (run this from a checkout that has SCRUM-261 and SCRUM-262)"; exit 1; }
done
if [ -z "${STORE:-}" ]; then
    STORE=$(sudo -u "$SVC_USER" crontab -l 2>/dev/null | sed -n 's/^JARVIS_SIGNAL_STORE=//p' | tr -d "\"'" | head -1)
    STORE="${STORE:-$PROD/store}"
fi
say "signal store: $STORE  (written into vision's settings)"
case "$STORE" in "$PROD"/*) ;; *) warn "the signal store $STORE is outside $PROD: give vision read access to it yourself (it gets none here)";; esac
[ -x /usr/bin/python3 ] || warn "/usr/bin/python3 is missing: the guard hook runs with it (apt-get install python3)"
case "$(stat -c %a "$SVC_HOME")" in
    *[1357]) warn "$SVC_HOME (mode $(stat -c %a "$SVC_HOME")) lets every user in; chmod 750 it (not done here)";;
    *) say "ok: $SVC_HOME is closed to other users (mode $(stat -c %a "$SVC_HOME")); vision gets traverse only";;
esac
if [ -e "$ENVF" ]; then
    case "$(stat -c %a "$ENVF")" in 600|400) say "ok: $ENVF is mode $(stat -c %a "$ENVF")";;
        *) warn "$ENVF is mode $(stat -c %a "$ENVF"): run  chmod 600 $ENVF  (not done here: it is a production file)";; esac
fi
if git -C "$PROD" config --get remote.origin.url 2>/dev/null | grep -qE '://[^/@]+@'; then
    warn "the prod remote URL carries a credential: vision can read .git/config (mode $(stat -c %a "$PROD/.git/config")); move the token to a credential helper"
fi
# A file that other users cannot read is private on purpose more often than not (7 Dec 2026: two hand-made .env backups in logs/,
# mode 600). Such files are never granted: they are listed for the owner to move or chmod, and vision cannot read them until then.
# Names that look like secrets are listed too when other users CAN read them, since vision (like every user) then reads them as well.
SECRET_NAMES=(-iname '*env*' -o -iname '*secret*' -o -iname '*token*' -o -iname '*.bak' -o -iname '*.pem' -o -iname '*credential*')
say "files under $ACL_DIRS that other users cannot read (never granted to vision; listed below as warnings):"
for d in $ACL_DIRS; do
    [ -d "$PROD/$d" ] || { warn "$PROD/$d does not exist"; continue; }
    n=$(nice -n 19 ionice -c3 find -H "$PROD/$d" -type f ! -perm -o=r 2>/dev/null | wc -l)
    nd=$(nice -n 19 ionice -c3 find -H "$PROD/$d" -type d 2>/dev/null | wc -l)
    say "  $d: $n not readable by others, $nd directories (each gets a default ACL entry)"
    nice -n 19 ionice -c3 find -H "$PROD/$d" -type f ! -perm -o=r -printf '%m %u %p\n' 2>/dev/null | head -20 | while read -r line; do
        say "WARNING: not granted (other users cannot read it; move it out of $d or chmod o+r if it holds no secret): $line"
    done
    [ "$n" -gt 0 ] && WARNINGS=$((WARNINGS + 1))
    secrets=$(nice -n 19 ionice -c3 find -H "$PROD/$d" -type f -perm -o=r \( "${SECRET_NAMES[@]}" \) -printf '%m %u %p\n' 2>/dev/null | head -20)
    if [ -n "$secrets" ]; then
        while read -r line; do say "WARNING: readable by every user and named like a secret, check it: $line"; done <<<"$secrets"
        WARNINGS=$((WARNINGS + 1))
    fi
done
grep -qsE '^[@#]includedir /etc/sudoers.d' /etc/sudoers || warn "/etc/sudoers does not include /etc/sudoers.d: the wrapper rule would not load"
command -v systemctl >/dev/null || warn "no systemd: the limits of step 5 cannot be applied"

# ------------------------------------------------------------------------------------------------------------------- 1. packages
section "1. packages: acl, gh, python3"
PKGS="acl gh python3"
# shellcheck disable=SC2086  # PKGS is a word list
MISSING=$(for p in $PKGS; do dpkg-query -W -f='${Status}\n' "$p" 2>/dev/null | grep -q '^install ok installed$' || printf '%s ' "$p"; done)
if [ -n "$MISSING" ]; then
    run "DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 timeout 900 apt-get install -y -q $MISSING </dev/null"
else
    say "ok: $PKGS are installed already (apt not run)"
fi
# ------------------------------------------------------------------------------------------------------------------- 2. user
section "2. the $OPS_USER user"
run "id $OPS_USER >/dev/null 2>&1 || useradd --create-home --shell /bin/bash --comment 'JARVIS ops agent (read-only on prod)' $OPS_USER"
run "passwd --lock $OPS_USER >/dev/null"
run "gpasswd --delete $OPS_USER sudo 2>/dev/null; gpasswd --delete $OPS_USER $SVC_USER 2>/dev/null; true"
run "chmod 750 $OPS_HOME"
# Claude's Bash loads ~/.bashrc and its PATH wins over the settings' env (9 Dec 2026: `python -m ...` exited 127): the clone's venv goes
# first there.  vision owns the file, so this only sets a default; nothing in the fence depends on it.
VENV_LINE='export PATH="$HOME/JARVIS-dev/.venv/bin:$PATH"   # vision: project python first (deploy/vision/setup.sh)'
run "touch '$OPS_HOME/.bashrc' && chown $OPS_USER:$OPS_USER '$OPS_HOME/.bashrc' && { grep -qF 'JARVIS-dev/.venv/bin:\$PATH' '$OPS_HOME/.bashrc' || printf '%s\\n' '$VENV_LINE' >> '$OPS_HOME/.bashrc'; }"
run "loginctl enable-linger $OPS_USER"

# ------------------------------------------------------------------------------------------------------------------- 3. read access
section "3. read access to $PROD (ACL entries only; no owner or mode changes)"
run "setfacl -m u:$OPS_USER:--x '$SVC_HOME'"
for d in $ACL_DIRS; do
    [ -d "$PROD/$d" ] || continue
    run "nice -n 19 ionice -c3 find -H '$PROD/$d' -type d -exec setfacl -m u:$OPS_USER:rx -m d:u:$OPS_USER:rX {} +"
done
[ -e "$ENVF" ] && run "setfacl -m u:$OPS_USER:--- '$ENVF'"
say "rollback: sudo bash deploy/vision/setup.sh --remove --apply"

# ------------------------------------------------------------------------------------------------------------------- 4. own space
section "4. $OPS_USER's own space"
run "install -d -m 0700 -o $OPS_USER -g $OPS_USER /var/tmp/vision /var/tmp/vision/scratch /var/tmp/vision/repro /var/tmp/pt-vision $OPS_HOME/.vision"
say "its clone, ~/JARVIS-dev, is made at the bootstrap (SCRUM-263) with the bot's GitHub login: this script holds no credentials"

# ------------------------------------------------------------------------------------------------------------------- 5. limits
section "5. limits on everything $OPS_USER runs"
UID_O=$(id -u "$OPS_USER" 2>/dev/null || echo "<uid of $OPS_USER>")
DROPIN="$ETC/etc/systemd/system/user-${UID_O}.slice.d/50-vision.conf"
run "install -d -m 0755 '$(dirname "$DROPIN")'"
run "printf '%s\n' '[Slice]' 'CPUQuota=${CPU_QUOTA}' 'MemoryHigh=${MEM_HIGH}' 'MemoryMax=${MEM_MAX}' 'MemorySwapMax=0' 'TasksMax=${TASKS_MAX}' 'IOWeight=20' 'CPUWeight=20' > '$DROPIN'"
run "systemctl daemon-reload"
say "vision's processes, Claude Code included: at most ${MEM_MAX} of memory (throttled from ${MEM_HIGH}), ${CPU_QUOTA} CPU, ${TASKS_MAX} tasks, no swap"

# ------------------------------------------------------------------------------------------------------------------- 6. the fence
section "6. the fence: wrapper, sudoers, free jobs, managed settings, guard, vision's cron (all root-owned)"
run "install -D -m 0755 -o root -g root '$REPO/deploy/vision/priv.sh' '$PRIV'"
run "install -D -m 0644 -o root -g root '$REPO/deploy/vision/free-jobs' '$FREE'"
run "install -d -m 0755 -o root -g root '$LIB'"
run "install -m 0644 -o root -g root '$REPO/deploy/vision/guard.py' '$LIB/guard.py'"
run "install -m 0644 -o root -g root '$REPO/ops/curfew.py' '$LIB/curfew.py'"
run "install -d -m 0755 -o root -g root '$(dirname "$MANAGED")'"
# The managed settings are read by EVERY user's Claude on this box, tradestone's included (7 Dec 2026: Vision's env, rules and sandbox
# there broke the owner's own Claude).  They hold only the guard hook, and the guard acts for vision alone.  Vision's own rules, the
# sandbox switch (off) and env go to its user settings, root-owned and immutable (vision owns ~/.claude, so without chattr +i it could delete or replace them).
run "install -m 0644 -o root -g root '$REPO/deploy/vision/managed-settings.json' '$MANAGED'"
run "install -d -m 0700 -o $OPS_USER -g $OPS_USER '$(dirname "$OPS_SETTINGS")'"
run "chattr -i '$OPS_SETTINGS' 2>/dev/null; true"
run "sed 's#@SIGNAL_STORE@#$STORE#' '$REPO/deploy/vision/settings.json' > '$OPS_SETTINGS.new' && chown root:root '$OPS_SETTINGS.new' && chmod 0644 '$OPS_SETTINGS.new' && mv '$OPS_SETTINGS.new' '$OPS_SETTINGS'"
run "chattr +i '$OPS_SETTINGS'"
# Callers say -u $SVC_USER (settings, guard, doctor, skill): sudo without -u targets root and is refused. No runas_default: this box's
# sudo (sudo-rs) rejects it (7 Dec 2026).
run "printf '%s\n' '# vision may run one command as $SVC_USER: the fixed-verb wrapper (deploy/vision/priv.sh, SCRUM-262)' '$OPS_USER ALL=($SVC_USER) NOPASSWD: /usr/local/sbin/vision-priv' > '$SUDOERS.new'"
run "chmod 0440 '$SUDOERS.new' && { visudo -cf '$SUDOERS.new' || { rm -f '$SUDOERS.new'; false; }; } && mv '$SUDOERS.new' '$SUDOERS'"
run "install -d -m 0755 '$(dirname "$CROND")' && sed 's#@SIGNAL_STORE@#$STORE#' '$REPO/deploy/vision/cron' > '$CROND.new' && chmod 0644 '$CROND.new' && mv '$CROND.new' '$CROND'"

# ------------------------------------------------------------------------------------------------------------------- 7. checks
section "7. self-checks as $OPS_USER"
if [ "$APPLY" = 1 ]; then
    FAIL=0
    as() { sudo -u "$OPS_USER" "$@"; }
    ok() { say "ok: $*"; }
    bad() { say "FAIL: $*"; FAIL=1; }
    for d in lake store logs; do
        if as bash -c "touch '$PROD/$d/.vision-write-test'" 2>/dev/null; then bad "vision can WRITE to $d/"; rm -f "$PROD/$d/.vision-write-test"; else ok "vision cannot write to $d/"; fi
    done
    if [ -e "$ENVF" ] && as test -r "$ENVF"; then bad "vision can read $ENVF"; else ok "vision cannot read .env"; fi
    if as test -r "$PROD/.git/config" && as grep -qE '://[^/@]+@' "$PROD/.git/config"; then bad "vision can read a credential in .git/config"; fi
    SAMPLE=$(find -H "$PROD/lake" -name '*.parquet' -print -quit 2>/dev/null)
    if [ -n "$SAMPLE" ] && as head -c 4 "$SAMPLE" >/dev/null 2>&1; then ok "vision can read a lake parquet"; else bad "vision cannot read a lake parquet ($SAMPLE)"; fi
    for f in logs/jobs/runs.jsonl "${STORE#"$PROD"/}/backfill/state.json"; do
        if as test -r "$PROD/$f"; then ok "vision can read $f"; else bad "vision cannot read $f"; fi
    done
    LIST=$(as sudo -n -l 2>&1)
    if printf '%s\n' "$LIST" | grep -q '/usr/local/sbin/vision-priv' && [ "$(printf '%s\n' "$LIST" | grep -cE 'NOPASSWD|\(ALL|\(root')" -le 1 ] \
       && ! printf '%s\n' "$LIST" | grep -qE '\((ALL|root)'; then ok "sudo -l lists only the wrapper"; else bad "sudo -l for vision: $LIST"; fi
    if as sudo -n -u "$SVC_USER" crontab -l >/dev/null 2>&1; then bad "vision can run crontab as $SVC_USER"; else ok "sudo -u $SVC_USER crontab -l is refused"; fi
    if as sudo -n -u "$SVC_USER" /usr/local/sbin/vision-priv status >/dev/null 2>&1; then ok "vision-priv status runs as $SVC_USER"; else bad "vision-priv status failed (sudo or the wrapper): $(as sudo -n -u "$SVC_USER" /usr/local/sbin/vision-priv status 2>&1 | tail -1)"; fi
    if as sudo -n -u "$SVC_USER" /usr/local/sbin/vision-priv services >/dev/null 2>&1; then ok "vision-priv services runs"; else say "note: vision-priv services exited non-zero (a service down?)"; fi
    if as sudo -n -u "$SVC_USER" /usr/local/sbin/vision-priv start signals-live-nifty >/dev/null 2>&1; [ $? = 3 ]; then ok "start signals-live-nifty without --approved exits 3"; else bad "start signals-live-nifty without --approved did not exit 3"; fi
    G='{"tool_name": "Bash", "tool_input": {"command": "crontab -l"}}'
    if [ -z "$(printf '%s' "$G" | sudo -u "$SVC_USER" /usr/bin/python3 -I "$LIB/guard.py" --prod 2>&1)" ]; then ok "the guard makes no decision for $SVC_USER's own Claude"
    else bad "the guard acts for $SVC_USER: its Claude would be fenced in too"; fi
    if printf '%s' "$G" | as /usr/bin/python3 -I "$LIB/guard.py" --prod 2>/dev/null | grep -q '"deny"'; then ok "the guard denies crontab for vision"
    else bad "the guard does not deny crontab for vision"; fi
    if python3 -c "import json,sys; sys.exit(set(json.load(open('$MANAGED'))) != {'hooks'})" 2>/dev/null; then ok "the managed settings hold only the hook"
    else bad "$MANAGED holds more than the guard hook: it would change every user's Claude"; fi
    if lsattr "$OPS_SETTINGS" 2>/dev/null | cut -d' ' -f1 | grep -q i; then ok "vision's settings are immutable"; else bad "$OPS_SETTINGS is not immutable (chattr +i)"; fi
    if as rm -f "$OPS_SETTINGS" 2>/dev/null && [ ! -e "$OPS_SETTINGS" ]; then bad "vision could delete its own settings"; else ok "vision cannot delete its own settings"; fi
    if python3 -c "import json,sys; sys.exit(json.load(open('$OPS_SETTINGS')).get('sandbox', {}).get('enabled') is not False)" 2>/dev/null; then
        ok "Claude's sandbox is off for vision (Ubuntu's bwrap profile stops it; the fence is the user, ACLs, wrapper and guard)"
    else bad "$OPS_SETTINGS does not turn Claude's sandbox off: every command vision's Claude runs would fail"; fi
    # Claude's Bash loads ~/.bashrc, so that is where python must resolve (9 Dec 2026: `python -m ...` exited 127 for Vision).
    if [ ! -x "$OPS_HOME/JARVIS-dev/.venv/bin/python" ]; then say "note: $OPS_HOME/JARVIS-dev/.venv is not there yet: python in vision's shell not checked"
    elif [ "$(as env HOME="$OPS_HOME" bash -ic 'command -v python' 2>/dev/null)" = "$OPS_HOME/JARVIS-dev/.venv/bin/python" ]; then ok "python in vision's shell is the clone's venv"
    else bad "python in vision's shell (bash -ic) is not $OPS_HOME/JARVIS-dev/.venv/bin/python"; fi
    # MemoryHigh (5G) throttles long before MemoryMax (6G) kills, so the allocation may never finish: 60 s, then it counts as held back
    # (7 Dec 2026: without the timeout this check hung).  Only an allocation that completes is a FAIL.
    if timeout --kill-after=10 60 systemd-run --quiet --wait --collect --uid="$OPS_USER" --slice="user-${UID_O}.slice" -p MemorySwapMax=0 \
         -p RuntimeMaxSec=60 /usr/bin/python3 -c "b = b'x' * (7 * 1024 ** 3)" >/dev/null 2>&1; then bad "a 7 GB allocation in vision's slice survived"
    else ok "a 7 GB allocation in vision's slice is killed or held back"; fi
    [ "$FAIL" = 0 ] || { say "STOPPED: fix the failures above before vision is used (rollback: --remove --apply)"; exit 1; }
else
    say "would check as $OPS_USER: no write to lake/ store/ logs/; no .env; reads a parquet, runs.jsonl, backfill/state.json;"
    say "  sudo -l lists only the wrapper; sudo -u $SVC_USER crontab -l refused; start signals-live-nifty exits 3; settings immutable, sandbox off; 7 GB killed"
fi

section "left for you (SCRUM-263)"
say "* install Claude Code for $OPS_USER and log in; create the GitHub bot, its token in $OPS_USER's gh login, the master ruleset"
say "* clone as $OPS_USER:  git clone https://github.com/sayanb90/JARVIS.git ~/JARVIS-dev  (its own .venv; py-spy comes with requirements.txt)"
say "* add the Atlassian connector (named atlassian), clone dev-kit read-only next to the clone, start tmux 'vision' + Remote Control"
say "* alerts (SCRUM-268): as $OPS_USER write ~/.vision/notify.json (mode 0600: ntfy topic URL, Healthchecks ping URL), then  python -m ops notify test"
say "* $WARNINGS warning(s) above need a decision"
[ "$APPLY" = 1 ] || say "* this was a dry run: run again with --apply (after 10:05 UTC on a weekday)"
exit 0
