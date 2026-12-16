#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
export ACTION_LOG="$TMP/actions" QUERY_LOG="$TMP/queries" MESSAGES="$TMP/messages"
export ENABLED_UNITS="haproxy xray sing-box zivpn ragnar-web"

systemctl() {
    local action=$1 unit state rc=3
    shift
    case "$action" in
        is-active)
            echo "$*" >> "$QUERY_LOG"
            for unit; do
                if [[ $# -gt 1 && $unit == "${OMIT_FROM_BATCH:-}" ]]; then
                    continue
                fi
                state=inactive
                [[ " $ACTIVE_UNITS " == *" $unit "* ]] && state=active
                case "$unit" in
                    badvpn-udpgw) state=${GATEWAY_STATE:-$state} ;;
                    slowdns) state=${SLOWDNS_STATE:-$state} ;;
                    haproxy) state=${HAPROXY_STATE:-$state} ;;
                esac
                echo "$state"
                [[ $state == active ]] && rc=0
            done
            return "$rc"
            ;;
        is-enabled)
            [[ $1 == --quiet && " $ENABLED_UNITS " == *" $2 "* ]]
            ;;
        start|restart)
            if [[ $1 != --no-block || $2 != --job-mode=fail ]]; then
                echo "unexpected job options: $*" >> "$ACTION_LOG"
                return 1
            fi
            echo "$action $3" >> "$ACTION_LOG"
            [[ $3 != "${REJECT_JOB:-}" ]]
            ;;
        *)
            printf 'Unexpected systemctl action: %s\n' "$action" >&2
            return 1
            ;;
    esac
}

ss() {
    [[ ${SS_ERROR:-0} == 0 ]] || return 1
    [[ ${NO_LISTENER:-0} == 0 ]] || return 0
    printf '%s\n' 'LISTEN 0 4096 0.0.0.0:443 0.0.0.0:* users:(("haproxy",pid=123,fd=4))'
}

logger() { echo "$*" >> "$MESSAGES"; }
export -f systemctl ss logger

check_actions() {
    local scenario=$1 active=$2 expected=$3
    : > "$ACTION_LOG"
    : > "$QUERY_LOG"
    : > "$MESSAGES"
    ACTIVE_UNITS="$active" bash "$ROOT/core/watchdog.sh"
    if ! diff -u <(printf '%s' "$expected") "$ACTION_LOG"; then
        printf 'FAIL: %s\n' "$scenario" >&2
        return 1
    fi
    printf 'PASS: %s\n' "$scenario"
}

check_actions 'partial outage starts only inactive enabled units' \
    'haproxy sing-box zivpn' $'start xray\nstart ragnar-web\n'
check_actions 'no jobs when all enabled units are active' "$ENABLED_UNITS" ''
[[ $(wc -l < "$QUERY_LOG") == 1 ]]

export ENABLED_UNITS="$ENABLED_UNITS badvpn-udpgw slowdns ragnar-slowdns-socks"
GATEWAY_STATE=failed SLOWDNS_STATE=failed REJECT_JOB=badvpn-udpgw \
    check_actions 'rejected gateway job does not block SlowDNS recovery' "$ENABLED_UNITS" \
    $'start badvpn-udpgw\nstart slowdns\n'
grep -q 'FAILED to queue start for badvpn-udpgw' "$MESSAGES"
grep -q 'queued start for slowdns' "$MESSAGES"
for state in activating deactivating reloading unknown; do
    GATEWAY_STATE=$state SLOWDNS_STATE=$state \
        check_actions "leave $state services alone" "$ENABLED_UNITS" ''
done
GATEWAY_STATE=failed OMIT_FROM_BATCH=xray \
    check_actions 'short batch cannot shift the gateway failure to another unit' \
    "$ENABLED_UNITS" $'start badvpn-udpgw\n'
check_actions 'all inactive (nonzero batch status)' '' \
    $'start haproxy\nstart xray\nstart sing-box\nstart zivpn\nstart badvpn-udpgw\nstart slowdns\nstart ragnar-slowdns-socks\nstart ragnar-web\n'
NO_LISTENER=1 check_actions 'lost HAProxy listener' "$ENABLED_UNITS" $'restart haproxy\n'
NO_LISTENER=1 HAPROXY_STATE=activating check_actions 'HAProxy still starting' "$ENABLED_UNITS" ''
NO_LISTENER=1 HAPROXY_STATE=failed check_actions 'single HAProxy recovery' "$ENABLED_UNITS" $'start haproxy\n'
SS_ERROR=1 check_actions 'listener check unavailable' "$ENABLED_UNITS" ''
