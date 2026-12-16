#!/bin/bash
# Ragnar watchdog - run every minute by ragnar-watchdog.timer.
# Revives any dead panel service so a crashed backend never takes a
# shared port down with it (HAProxy also health-checks and skips dead
# backends in the meantime).
services=(haproxy xray sing-box ragnar-wsproxy ragnar-landing dropbear zivpn
          udp-custom badvpn-udpgw slowdns ragnar-slowdns-socks ragnar-web)

# is-active succeeds if ANY unit is active. Use the individual states,
# never the aggregate exit code or a misaligned partial response.
mapfile -t states < <(systemctl is-active "${services[@]}" 2>/dev/null)
for i in "${!services[@]}"; do
    svc=${services[i]}
    if (( ${#states[@]} == ${#services[@]} )); then
        state=${states[i]}
    else
        state=$(systemctl is-active "$svc" 2>/dev/null)
    fi

    case "$state" in
        inactive|failed) action=start ;;
        active)
            # Only bounce an active HAProxy confirmed to have lost its listeners.
            [[ $svc == haproxy ]] || continue
            listeners=$(ss -tlnp 2>/dev/null) || continue
            grep -qE ':(80|443)\s.*haproxy' <<< "$listeners" && continue
            action=restart ;;
        *) continue ;;
    esac
    systemctl is-enabled --quiet "$svc" 2>/dev/null || continue
    # Don't replace pending jobs or wait on one backend before recovering another.
    if systemctl "$action" --no-block --job-mode=fail "$svc"; then
        logger -t ragnar-watchdog "queued $action for $svc"
    else
        logger -t ragnar-watchdog "FAILED to queue $action for $svc"
    fi
done
exit 0
