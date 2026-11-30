#!/bin/bash
# Install and update run before the menu or its user preferences are available.
atlas_init() {
    local cols=${COLUMNS:-} size
    if [[ ! $cols =~ ^[1-9][0-9]{0,3}$ ]] && [[ -t 1 ]]; then
        size=$(stty size <&1 2>/dev/null) && cols=${size##* }
    fi
    [[ $cols =~ ^[1-9][0-9]{0,3}$ ]] || cols=72
    ATLAS_WIDTH=$(( cols < 72 ? cols : 72 ))
    A_BADGE='' A_TITLE='' A_DIM='' A_WARN='' A_FAIL='' A_END=''
    if [[ -t 1 && -z ${NO_COLOR:-} && ${TERM:-dumb} != dumb ]]; then
        case "${COLORTERM:-}:${TERM:-}" in
            truecolor:*|24bit:*|*:*-direct)
                A_BADGE=$'\e[1;38;2;17;26;32;48;2;148;226;200m'
                A_TITLE=$'\e[1;38;2;243;241;223;48;2;17;26;32m'
                A_DIM=$'\e[38;2;154;174;181m' ;;
            *) A_BADGE=$'\e[1;30;46m'; A_TITLE=$'\e[1m'; A_DIM=$'\e[2m' ;;
        esac
        A_WARN=$'\e[1;33m' A_FAIL=$'\e[1;31m' A_END=$'\e[0m'
    fi
}

atlas_rule() {
    local line
    printf -v line '%*s' "$ATLAS_WIDTH" ''
    printf '%s%s%s\n' "$A_DIM" "${line// /-}" "$A_END"
}

atlas_header() {
    printf '\n%s + %s %sRAGNAR / SIGNAL ATLAS%s\n' "$A_BADGE" "$A_END" "$A_TITLE" "$A_END"
    printf '    %s\n' "$1"
    atlas_rule
}

atlas_stage() {
    printf '\n%s %s %s / %s%s%s\n' "$A_BADGE" "$1" "$A_END" "$A_TITLE" "$2" "$A_END"
}

atlas_field() {
    local label=$1 value=$2
    if (( ATLAS_WIDTH < 52 || 18 + ${#value} > ATLAS_WIDTH )); then
        printf '    %s%s%s\n      %s\n' "$A_DIM" "$label" "$A_END" "$value"
    else
        printf '    %s%-12s%s  %s\n' "$A_DIM" "$label" "$A_END" "$value"
    fi
}

# A hostname -I fallback can be private on a NAT host. Show it as detected,
# but don't present it as the public panel URL unless the operator supplied it.
atlas_panel_url() {
    python3 - "$1" "$2" <<'PY'
import ipaddress
import sys

domain, detected = sys.argv[1:]
host = domain or "<your-public-address>"
try:
    address = ipaddress.ip_address(domain or detected)
except ValueError:
    pass
else:
    if domain or address.is_global:
        host = f"[{address}]" if address.version == 6 else str(address)
print(f"https://{host}/panel")
PY
}

atlas_event() {
    local color=$A_DIM
    case "$1" in WARN) color=$A_WARN ;; FAIL) color=$A_FAIL ;; DONE) color=$A_BADGE ;; esac
    # Check the actual destination too: a caller may redirect errors to a log.
    if [[ -t 1 ]]; then
        printf '  %s[%s]%s %s\n' "$color" "$1" "$A_END" "$2"
    else
        printf '  [%s] %s\n' "$1" "$2"
    fi
}
