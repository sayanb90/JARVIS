# Sourced by deploy/release.sh before its checks (SCRUM-254): export the JARVIS_* settings of the INSTALLED crontab, so the checks see
# the same store, lake and engine settings as the cron jobs.  Without it `signals health` looked for the engine heartbeat under the
# default store (/srv/jarvis-research/store) on a VPS whose store is set in the crontab, and warned falsely (release of 5 Dec 2026).
#
#   source deploy/cron-env.sh            # prints the names it exported (never the values)
#
# Lines are read as NAME=value, never evaluated by the shell; one pair of surrounding quotes is dropped, as cron does.
# JARVIS_LIVE_ORDERS is never exported: the checks place no orders.
_cron_env_names=""
while IFS= read -r _l; do
    _n="${_l%%=*}"; _v="${_l#*=}"
    [ "$_n" = "JARVIS_LIVE_ORDERS" ] && continue
    case "$_v" in \"*\") _v="${_v#\"}"; _v="${_v%\"}" ;; \'*\') _v="${_v#\'}"; _v="${_v%\'}" ;; esac
    export "$_n=$_v"
    _cron_env_names="$_cron_env_names $_n"
done < <(crontab -l 2>/dev/null | grep -E '^JARVIS(_[A-Z0-9_]+)?=')
echo "   settings from the installed crontab:${_cron_env_names:- none}"
unset _l _n _v _cron_env_names
