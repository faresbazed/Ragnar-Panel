#!/usr/bin/env bash
# =====================================================================
# Ragnar SlowDNS setup - the Ragnar-VPS-Management-Panel SlowDNS,
# integrated into this panel's environment (2026-11-13).
#
# Everything functional is that panel's code, kept intact:
#   * turbo-v4 patched dnstt-server build (core/slowdns-patch.py):
#     Adaptive EDNS packing with a fixed, retransmission-safe packet size,
#     turbotunnel QueueSize = 2048 (RemoteMap capped at 1024 entries),
#     smux buffers 4 MB stream / 16 MB session,
#     KCP SetNoDelay(1, 10, 2, 1) + SetWindowSize(2048, 2048) +
#     SetACKNoDelay(true) + SetWriteDelay(false), 16 MB UDP socket buffers,
#     16 sharded sendLoop workers (4096 query queue), fast-path sendLoop
#   * their sysctl UDP buffer step, their NAT cleanup/assert block
#     (IPv4 + IPv6), their Cloudflare API auto-provisioning,
#     their systemd unit shape (-mtu, NAT ExecStartPre)
#   * MTU modes (core/slowdns-mtu.go, -mtu-mode):
#       auto      per-client, sized from the client's own EDNS budget,
#                 fixed for the session (default)
#       stable    every packet fits a 512-byte DNS response
#       adaptive  start at 512, probe the path and grow up to MTU
#       fixed     size packets for MTU from the start
#     adaptive and fixed also answer DNS over TCP 53, so a resolver that
#     stops accepting large responses can still fetch packets in flight
# What integration changed (plumbing only, no behaviour change):
#   * config lives in THIS panel's settings.json (keys: ns,
#     slowdns_mtu, slowdns_mtu_mode, slowdns_resolver, slowdns_target) and keys in
#     $RAGNAR_DIR/slowdns/; the other panel's files in
#     /etc/vps-panel/slowdns/ are mirrored on every run so both
#     layouts always agree (same keypair everywhere).
#   * their sshd_config rewrite step is NOT run here - this panel
#     manages its SSH config itself (both target boxes already carry
#     the same effective values from the verbatim install).
#   * keep the operator's saved settings across upgrades and rebuilds.
#
# Usage: slowdns-setup.sh [NS] [CF_TOKEN] [MTU] [RESOLVER] [TARGET] [MTU_MODE]
# (same argument order as the other panel's ragnar-slowdns-setup;
# empty arguments keep the values stored in settings.json)
# =====================================================================
set -uo pipefail

BASE="${RAGNAR_DIR:-/etc/ragnar}"
SD_DIR="$BASE/slowdns"
THEIR_DIR="/etc/vps-panel/slowdns"
BIN=/usr/local/bin/dnstt-server
MARKER="$SD_DIR/.turbo_kcp_patched"
TURBO_VERSION="turbo-v4.6"
BUILD_LOG=/tmp/ragnar-slowdns-build.log
UNIT=/etc/systemd/system/slowdns.service
mkdir -p "$SD_DIR" "$THEIR_DIR" || exit 1
exec 8>"$SD_DIR/.setup.lock" || exit 1
flock -n 8 || { echo "[slowdns-setup] setup already in progress" >&2; exit 1; }

# The SlowDNS binary and unit may also be used by the sister panel. Snapshot
# them once so uninstall can restore the pre-Ragnar version rather than
# deleting shared components.
if [ -r "$BASE/core/install-state.sh" ]; then
    . "$BASE/core/install-state.sh"
    ragnar_state_init || { echo "[slowdns-setup] cannot create installer state directory" >&2; exit 1; }
    ragnar_backup_file "$BIN" || { echo "[slowdns-setup] cannot preserve existing dnstt-server" >&2; exit 1; }
    ragnar_backup_file "$UNIT" || {
        echo "[slowdns-setup] cannot preserve existing SlowDNS service" >&2; exit 1;
    }
    for file in server.key server.pub .turbo_kcp_patched nameserver mtu mtu_mode dns_resolver target_port; do
        ragnar_backup_file "$THEIR_DIR/$file" || {
            echo "[slowdns-setup] cannot preserve shared SlowDNS file: $file" >&2; exit 1;
        }
    done
fi

say() { echo "[slowdns-setup] $*"; }

# Adopt the other panel's keypair if it exists and ours does not
# (keeps the live SlowDNS identity across the integration).
for f in server.key server.pub; do
    if [ ! -s "$SD_DIR/$f" ] && [ -s "$THEIR_DIR/$f" ]; then
        cp "$THEIR_DIR/$f" "$SD_DIR/$f" || exit 1
    fi
done

CF_TOKEN="${2:-}"
state_helper="$(dirname "${BASH_SOURCE[0]}")/panel-state.py"
changes=("${1:-}" "${3:-}" "${4:-}" "${5:-}" "${6:-}")
profile=$(RAGNAR_DIR="$BASE" python3 "$state_helper" slowdns-profile "${changes[@]}") || exit 1
IFS=$'\x1f' read -r NS MTU RESOLVER TARGET MTU_MODE <<< "$profile"

# Replacing a symlink to /dev/null or an empty unit would unmask it.
if [ -n "$NS" ]; then
    if [[ "$UNIT" -ef /dev/null || ( -e "$UNIT" && ! -s "$UNIT" ) ]]; then
        say "ERROR: refusing to replace masked unit $UNIT"
        exit 1
    fi
fi

# ---------------------------------------------------------------------
# 1. Kernel UDP buffers (only raise floors/ceilings, never lower;
#    dnstt-server sets 16 MB per-socket UDP buffers directly so we do
#    not bloat rmem_default/wmem_default for idle system sockets)
# ---------------------------------------------------------------------
for k in net.core.rmem_max net.core.wmem_max; do
    cur=$(sysctl -n "$k" 2>/dev/null || echo 0)
    if [ "${cur:-0}" -lt 33554432 ]; then
        sysctl -w "$k=33554432" >/dev/null 2>&1 || true
    fi
done
for k in net.ipv4.udp_rmem_min net.ipv4.udp_wmem_min; do
    cur=$(sysctl -n "$k" 2>/dev/null || echo 0)
    if [ "${cur:-0}" -lt 65536 ]; then
        sysctl -w "$k=65536" >/dev/null 2>&1 || true
    fi
done
cur=$(sysctl -n net.core.netdev_max_backlog 2>/dev/null || echo 0)
if [ "${cur:-0}" -lt 16384 ]; then
    sysctl -w net.core.netdev_max_backlog=16384 >/dev/null 2>&1 || true
fi

# SlowDNS core settings (menu: SlowDNS > Core settings). Kernel values the
# user set replace the floors above; the value each one replaced is kept so
# "reset to defaults" can put it back without a reboot.
SYSCTL_BIN=$(command -v sysctl || echo /sbin/sysctl)
CORE_SAVED="$SD_DIR/.core_sysctl_saved"
core_sysctl=$(RAGNAR_DIR="$BASE" python3 "$state_helper" slowdns-core sysctl) || exit 1
core_unit=$(RAGNAR_DIR="$BASE" python3 "$state_helper" slowdns-core unit "$MTU_MODE") || exit 1
IFS=$'\x1f' read -r CORE_FLAGS TCP_FALLBACK <<< "$core_unit"
if [ -n "$NS" ]; then
    if [ -s "$CORE_SAVED" ]; then
        while IFS= read -r line; do
            [ -n "$line" ] || continue
            if [ -z "$core_sysctl" ] || ! grep -q "^${line%% = *} = " <<< "$core_sysctl"; then
                "$SYSCTL_BIN" -w "${line%% = *}=${line#* = }" >/dev/null 2>&1 || true
            else
                kept="${kept:-}$line"$'\n'
            fi
        done < "$CORE_SAVED"
    fi
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        k=${line%% = *}
        if ! grep -q "^$k = " <<< "${kept:-}"; then
            cur=$("$SYSCTL_BIN" -n "$k" 2>/dev/null | tr -s '[:space:]' ' ' | sed 's/ $//')
            [ -z "$cur" ] || kept="${kept:-}$k = $cur"$'\n'
        fi
        "$SYSCTL_BIN" -w "$k=${line#* = }" >/dev/null 2>&1 \
            || say "WARNING: the kernel refused $k = ${line#* = }"
    done <<< "$core_sysctl"
    if [ -n "${kept:-}" ]; then
        printf '%s' "$kept" > "$CORE_SAVED" || exit 1
    else
        rm -f "$CORE_SAVED"
    fi
fi
# GRO, GSO and TSO on the main interface, with what they were kept the same way.
ETHTOOL_BIN=$(command -v ethtool || echo /usr/sbin/ethtool)
OFFLOAD_SAVED="$SD_DIR/.core_offload_saved"
core_offload=$(RAGNAR_DIR="$BASE" python3 "$state_helper" slowdns-core offload) || exit 1
OFFLOAD_IFACE=$(ip route show default 2>/dev/null | awk '/default/ {for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')
[[ $OFFLOAD_IFACE =~ ^[A-Za-z0-9_.@-]+$ ]] || OFFLOAD_IFACE=
if [ -n "$NS" ] && [ -z "$core_offload" ] && [ -s "$OFFLOAD_SAVED" ]; then
    read -r -a was < "$OFFLOAD_SAVED"
    "$ETHTOOL_BIN" -K "${was[@]}" >/dev/null 2>&1 || true
    rm -f "$OFFLOAD_SAVED"
elif [ -n "$NS" ] && [ -n "$core_offload" ]; then
    if [ -z "$OFFLOAD_IFACE" ] || ! [ -x "$ETHTOOL_BIN" ]; then
        say "WARNING: GRO/GSO not changed: ethtool or the main interface is missing"
        OFFLOAD_IFACE=
    else
        if [ ! -s "$OFFLOAD_SAVED" ]; then
            was=$("$ETHTOOL_BIN" -k "$OFFLOAD_IFACE" 2>/dev/null | awk '
                $1 == "generic-receive-offload:" {printf " gro %s", $2}
                $1 == "generic-segmentation-offload:" {printf " gso %s", $2}
                $1 == "tcp-segmentation-offload:" {printf " tso %s", $2}')
            [ -z "$was" ] || printf '%s%s\n' "$OFFLOAD_IFACE" "$was" > "$OFFLOAD_SAVED" || exit 1
        fi
        "$ETHTOOL_BIN" -K "$OFFLOAD_IFACE" gro "$core_offload" gso "$core_offload" tso "$core_offload" \
            >/dev/null 2>&1 || say "WARNING: $OFFLOAD_IFACE refused GRO/GSO/TSO $core_offload"
    fi
fi
# The unit sets them again at every start, so they survive a reboot.
core_sysctl_prestart() {
    local line
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        printf 'ExecStartPre=-%s -w "%s=%s"\n' "$SYSCTL_BIN" "${line%% = *}" "${line#* = }"
    done <<< "$core_sysctl"
    [ -z "$core_offload" ] || [ -z "$OFFLOAD_IFACE" ] ||
        printf 'ExecStartPre=-%s -K %s gro %s gso %s tso %s\n' "$ETHTOOL_BIN" "$OFFLOAD_IFACE" \
            "$core_offload" "$core_offload" "$core_offload"
}

# ---------------------------------------------------------------------
# Go toolchain (dnstt needs Go >= 1.21)
# ---------------------------------------------------------------------
go_is_new_enough() {
    [ -n "$1" ] || return 1
    local maj min
    maj=$("$1" version 2>/dev/null | sed -E 's/.*go([0-9]+)\.([0-9]+).*/\1/')
    min=$("$1" version 2>/dev/null | sed -E 's/.*go([0-9]+)\.([0-9]+).*/\2/')
    [ "${maj:-0}" -gt 1 ] || { [ "${maj:-0}" -eq 1 ] && [ "${min:-0}" -ge 21 ]; }
}

ensure_go() {
    : >>"$BUILD_LOG"
    local go_bin ga
    go_bin=$(command -v go || true)
    if ! go_is_new_enough "$go_bin" && [ -x /usr/local/go-1.22/bin/go ]; then
        go_bin=/usr/local/go-1.22/bin/go
    fi
    if ! go_is_new_enough "$go_bin" && [ -x /usr/local/lib/ragnar/go1.24.4/bin/go ]; then
        go_bin=/usr/local/lib/ragnar/go1.24.4/bin/go
    fi
    if ! go_is_new_enough "$go_bin"; then
        command -v git >/dev/null 2>&1 || \
            apt-get install -y -q git >>"$BUILD_LOG" 2>&1 || true
        apt-get install -y -q golang-go >>"$BUILD_LOG" 2>&1 || true
        go_bin=$(command -v go || true)
    fi
    if ! go_is_new_enough "$go_bin"; then
        case "$(uname -m)" in aarch64|arm64) ga=arm64 ;; *) ga=amd64 ;; esac
        go_stage=$(mktemp -d /usr/local/lib/.ragnar-go.XXXXXX 2>>"$BUILD_LOG")
        if [ -n "$go_stage" ] && \
           wget -q "https://go.dev/dl/go1.24.4.linux-${ga}.tar.gz" \
                -O "$go_stage/go.tgz" >>"$BUILD_LOG" 2>&1 && \
           tar -C "$go_stage" -xzf "$go_stage/go.tgz" >>"$BUILD_LOG" 2>&1 && \
           mkdir -p /usr/local/lib/ragnar && \
           [ ! -e /usr/local/lib/ragnar/go1.24.4 ] && \
           mv "$go_stage/go" /usr/local/lib/ragnar/go1.24.4; then
            go_bin=/usr/local/lib/ragnar/go1.24.4/bin/go
            if command -v ragnar_mark_installed >/dev/null 2>&1; then
                ragnar_mark_installed go-ragnar-1.24.4 || true
            fi
        fi
        [ -z "$go_stage" ] || rm -rf "$go_stage"
    fi
    go_is_new_enough "$go_bin" && { echo "$go_bin"; return 0; }
    return 1
}

# ---------------------------------------------------------------------
# 2. Build the patched dnstt-server (core/slowdns-patch.py;
#    full clone for bamsoftware - its dumb-HTTP git rejects shallow
#    clones - shallow only for the GitHub mirror)
# ---------------------------------------------------------------------
CURRENT_MARKER=$(cat "$MARKER" 2>/dev/null || true)
if [ ! -x "$BIN" ] || [ "$CURRENT_MARKER" != "$TURBO_VERSION" ] || [ "${RAGNAR_SLOWDNS_REBUILD:-0}" = 1 ]; then
    say "Compiling Turbo-v4 dnstt-server (Adaptive EDNS, KCP NoDelay+ACKNoDelay, 2048 Window, 16 Workers, 16MB SMUX/UDP)..."
    GO_BIN=$(ensure_go) || { say "ERROR: no Go >= 1.21 toolchain available - see $BUILD_LOG"; exit 1; }
    TMP=$(mktemp -d -p /var/tmp) || exit 1
    stage=$(mktemp "$BIN.XXXXXX") || { rm -rf "$TMP"; exit 1; }
    trap 'rm -rf "$TMP"; rm -f "$stage"' EXIT
    if ! git clone https://www.bamsoftware.com/git/dnstt.git "$TMP/dnstt" >>"$BUILD_LOG" 2>&1 && \
       ! git clone --depth 1 https://github.com/Mygod/dnstt.git "$TMP/dnstt" >>"$BUILD_LOG" 2>&1; then
        say "ERROR: could not clone dnstt source - see $BUILD_LOG"
        exit 1
    fi
    patch_helper="$(dirname "${BASH_SOURCE[0]}")/slowdns-patch.py"
    if ! python3 "$patch_helper" "$TMP/dnstt" >>"$BUILD_LOG" 2>&1; then
        say "ERROR: dnstt turbo patch failed - see $BUILD_LOG"
        exit 1
    fi
    if (cd "$TMP/dnstt/dnstt-server" && \
        GOPROXY=https://proxy.golang.org,direct CGO_ENABLED=0 \
        "$GO_BIN" build -ldflags="-s -w" -trimpath -o "$stage" .) >>"$BUILD_LOG" 2>&1 &&
        [ -s "$stage" ] && chmod 755 "$stage" && mv -fT "$stage" "$BIN"; then
        printf '%s\n' "$TURBO_VERSION" > "$MARKER" || exit 1
        say "Built $BIN ($TURBO_VERSION)"
    else
        say "ERROR: dnstt-server build failed - see $BUILD_LOG"
        exit 1
    fi
    rm -rf "$TMP"
    trap - EXIT
fi

# ---------------------------------------------------------------------
# 3. Keypair (generate once, preserve forever) + mirror their layout
# ---------------------------------------------------------------------
if [ ! -s "$SD_DIR/server.key" ] || [ ! -s "$SD_DIR/server.pub" ] || [ "${RAGNAR_SLOWDNS_ROTATE:-0}" = 1 ]; then
    pair=$(mktemp -d "$SD_DIR/.keys.XXXXXX") || exit 1
    trap 'rm -rf "$pair"' EXIT
    "$BIN" -gen-key -privkey-file "$pair/server.key" -pubkey-file "$pair/server.pub" &&
        [ -s "$pair/server.key" ] && [ -s "$pair/server.pub" ] &&
        chmod 600 "$pair/server.key" &&
        mv -fT "$pair/server.key" "$SD_DIR/server.key" &&
        mv -fT "$pair/server.pub" "$SD_DIR/server.pub" || {
            say "ERROR: key generation failed"; exit 1;
        }
    rmdir "$pair"
    trap - EXIT
fi
chmod 600 "$SD_DIR/server.key" || exit 1
for f in server.key server.pub; do
    if ! cmp -s "$SD_DIR/$f" "$THEIR_DIR/$f"; then
        mirror=$(mktemp "$THEIR_DIR/.$f.XXXXXX") || exit 1
        mode=644; [ "$f" != server.key ] || mode=600
        if ! { install -m "$mode" "$SD_DIR/$f" "$mirror" && mv -fT "$mirror" "$THEIR_DIR/$f"; }; then
            rm -f "$mirror"; exit 1
        fi
    fi
done
chmod 600 "$THEIR_DIR/server.key" || exit 1
[ -f "$MARKER" ] && cp "$MARKER" "$THEIR_DIR/.turbo_kcp_patched" 2>/dev/null || true
printf '%s\n' "$NS" > "$THEIR_DIR/nameserver"
printf '%s\n' "$MTU" > "$THEIR_DIR/mtu"
printf '%s\n' "$MTU_MODE" > "$THEIR_DIR/mtu_mode"
printf '%s\n' "$RESOLVER" > "$THEIR_DIR/dns_resolver"
printf '%s\n' "$TARGET" > "$THEIR_DIR/target_port"
RAGNAR_DIR="$BASE" python3 "$state_helper" slowdns-key "$SD_DIR/server.pub" "${changes[@]}" || exit 1

# ---------------------------------------------------------------------
# 4. Optional automatic Cloudflare DNS provisioning (their section 4,
#    verbatim logic: creates A record dns.<root> + NS record)
# ---------------------------------------------------------------------
ACTIVE_NS="$NS"
if [ -n "$CF_TOKEN" ] && [ -n "$ACTIVE_NS" ]; then
    VPS_IP=$(curl -fsSL4 --max-time 3 icanhazip.com 2>/dev/null || hostname -I | awk '{print $1}')
    ROOT_DOM=$(echo "${ACTIVE_NS}" | awk -F. '{if (NF>=2) print $(NF-1)"."$NF; else print $0}')
    A_HOST="dns.${ROOT_DOM}"
    echo "Configuring Cloudflare DNS records for SlowDNS: ${ACTIVE_NS} -> ${A_HOST} (${VPS_IP})..."
    ZONE_ID=$(curl -fsSL -H "Authorization: Bearer ${CF_TOKEN}" -H "Content-Type: application/json" \
        "https://api.cloudflare.com/client/v4/zones?name=${ROOT_DOM}" 2>/dev/null | jq -r '.result[0].id // empty' || true)
    if [ -n "${ZONE_ID}" ]; then
        OLD_A=$(curl -fsSL -H "Authorization: Bearer ${CF_TOKEN}" \
            "https://api.cloudflare.com/client/v4/zones/${ZONE_ID}/dns_records?type=A&name=${A_HOST}" 2>/dev/null | jq -r '.result[0].id // empty' || true)
        [ -n "${OLD_A}" ] && curl -fsSL -X DELETE -H "Authorization: Bearer ${CF_TOKEN}" \
            "https://api.cloudflare.com/client/v4/zones/${ZONE_ID}/dns_records/${OLD_A}" >/dev/null 2>&1 || true
        curl -fsSL -X POST -H "Authorization: Bearer ${CF_TOKEN}" -H "Content-Type: application/json" \
            "https://api.cloudflare.com/client/v4/zones/${ZONE_ID}/dns_records" \
            --data "{\"type\":\"A\",\"name\":\"${A_HOST}\",\"content\":\"${VPS_IP}\",\"ttl\":1,\"proxied\":false}" >/dev/null 2>&1 || true
        OLD_NS=$(curl -fsSL -H "Authorization: Bearer ${CF_TOKEN}" \
            "https://api.cloudflare.com/client/v4/zones/${ZONE_ID}/dns_records?type=NS&name=${ACTIVE_NS}" 2>/dev/null | jq -r '.result[0].id // empty' || true)
        [ -n "${OLD_NS}" ] && curl -fsSL -X DELETE -H "Authorization: Bearer ${CF_TOKEN}" \
            "https://api.cloudflare.com/client/v4/zones/${ZONE_ID}/dns_records/${OLD_NS}" >/dev/null 2>&1 || true
        curl -fsSL -X POST -H "Authorization: Bearer ${CF_TOKEN}" -H "Content-Type: application/json" \
            "https://api.cloudflare.com/client/v4/zones/${ZONE_ID}/dns_records" \
            --data "{\"type\":\"NS\",\"name\":\"${ACTIVE_NS}\",\"content\":\"${A_HOST}\",\"ttl\":1}" >/dev/null 2>&1 || true
        echo "Cloudflare DNS records created: A (${A_HOST} -> ${VPS_IP}) and NS (${ACTIVE_NS} -> ${A_HOST})!"
    else
        echo "Warning: Could not find Cloudflare Zone for ${ROOT_DOM}. Verify your API Token has Zone:Read and DNS:Edit."
    fi
fi

if [ -z "$NS" ]; then
    say "Binary and keys are ready, but no nameserver is set."
    say "Set it in the panel menu (SLOWDNS) to start the service."
    exit 0
fi

# ---------------------------------------------------------------------
# 5. UDP 53 -> 5300 redirection. Keep existing equivalent rules (they
#    may belong to the sister panel); add tagged rules only when missing.
# ---------------------------------------------------------------------
FW_COMMENT=ragnar-slowdns
MAIN_IFACE=$(ip route show default 2>/dev/null | awk '/default/ {print $5; exit}')
for fw in iptables ip6tables; do
    command -v "$fw" >/dev/null 2>&1 || continue
    for ports in '5300 53' '53 5300'; do
        read -r from to <<< "$ports"
        while "$fw" -t nat -D PREROUTING -p udp --dport "$from" -j REDIRECT --to-ports "$to" 2>/dev/null; do :; done
        if [ -n "$MAIN_IFACE" ]; then
            while "$fw" -t nat -D PREROUTING -i "$MAIN_IFACE" -p udp --dport "$from" -j REDIRECT --to-ports "$to" 2>/dev/null; do :; done
        fi
    done
done
for port in 53 5300; do
    if ! iptables -C INPUT -p udp --dport "$port" -j ACCEPT 2>/dev/null && \
       ! iptables -C INPUT -p udp --dport "$port" -m comment --comment "$FW_COMMENT" -j ACCEPT 2>/dev/null; then
        iptables -I INPUT -p udp --dport "$port" -m comment --comment "$FW_COMMENT" -j ACCEPT 2>/dev/null || true
    fi
done
if ! iptables -t nat -C PREROUTING ! -d 127.0.0.0/8 -p udp --dport 53 \
        -j REDIRECT --to-ports 5300 2>/dev/null && \
   ! iptables -t nat -C PREROUTING ! -d 127.0.0.0/8 -p udp --dport 53 \
        -m comment --comment "$FW_COMMENT" -j REDIRECT --to-ports 5300 2>/dev/null; then
    iptables -t nat -I PREROUTING ! -d 127.0.0.0/8 -p udp --dport 53 \
        -m comment --comment "$FW_COMMENT" -j REDIRECT --to-ports 5300 2>/dev/null || true
fi

if command -v ip6tables >/dev/null 2>&1; then
    for port in 53 5300; do
        if ! ip6tables -C INPUT -p udp --dport "$port" -j ACCEPT 2>/dev/null && \
           ! ip6tables -C INPUT -p udp --dport "$port" -m comment --comment "$FW_COMMENT" -j ACCEPT 2>/dev/null; then
            ip6tables -I INPUT -p udp --dport "$port" -m comment --comment "$FW_COMMENT" -j ACCEPT 2>/dev/null || true
        fi
    done
    if ! ip6tables -t nat -C PREROUTING ! -d ::1/128 -p udp --dport 53 \
            -j REDIRECT --to-ports 5300 2>/dev/null && \
       ! ip6tables -t nat -C PREROUTING ! -d ::1/128 -p udp --dport 53 \
            -m comment --comment "$FW_COMMENT" -j REDIRECT --to-ports 5300 2>/dev/null; then
        ip6tables -t nat -I PREROUTING ! -d ::1/128 -p udp --dport 53 \
            -m comment --comment "$FW_COMMENT" -j REDIRECT --to-ports 5300 2>/dev/null || true
    fi
fi

if command -v ufw >/dev/null 2>&1; then
    for port in 53/udp 5300/udp; do
        if ! ufw status 2>/dev/null | awk -v spec="$port" '$1 == spec {found=1} END {exit !found}'; then
            if ufw allow "$port" >/dev/null 2>&1 && [ -n "${RAGNAR_STATE_DIR:-}" ]; then
                printf '%s\n' "$port" >> "$RAGNAR_STATE_DIR/ufw-added"
            fi
        fi
    done
fi

# Stop MasterDnsVPN if it was previously occupying UDP port 53 (theirs)
systemctl stop masterdnsvpn 2>/dev/null || true
systemctl disable masterdnsvpn 2>/dev/null || true

# ---------------------------------------------------------------------
# 6. systemd unit (their shape, this panel's key path)
# ---------------------------------------------------------------------
# The unit must call iptables by absolute path, but that path differs by
# distro: /sbin/iptables on Ubuntu, /usr/sbin/iptables on Debian (where
# /sbin/iptables simply does not exist and systemd silently skips the
# ExecStartPre lines). Resolve it here instead of hardcoding one distro.
IPTABLES_BIN=$(command -v iptables || echo /usr/sbin/iptables)
IP6TABLES_BIN=$(command -v ip6tables || true)
firewall_prestart() {
    local fw loopback port rule proto protos=udp
    # Only the modes that can send more than a query allows need the TCP retry path.
    [ "$TCP_FALLBACK" != yes ] || protos="udp tcp"
    for fw in "$IPTABLES_BIN" "$IP6TABLES_BIN"; do
        [ -n "$fw" ] || continue
        loopback=127.0.0.0/8
        [ "$fw" = "$IP6TABLES_BIN" ] && loopback=::1/128
        # Escape systemd specifiers and environment expansion in executable paths.
        fw=${fw//%/%%}
        fw=${fw//\$/\$\$}
        for proto in $protos; do for port in 53 5300 redirect; do
            if [ "$port" = redirect ]; then
                rule="-t nat %s PREROUTING ! -d $loopback -p $proto --dport 53 %s -j REDIRECT --to-ports 5300"
            else
                rule="%s INPUT -p $proto --dport $port %s -j ACCEPT"
            fi
            printf 'ExecStartPre=-/bin/sh -c "\x27%s\x27 %s || \x27%s\x27 %s || \x27%s\x27 %s"\n' \
                "$fw" "$(printf -- "$rule" -C '')" \
                "$fw" "$(printf -- "$rule" -C '-m comment --comment ragnar-slowdns')" \
                "$fw" "$(printf -- "$rule" -I '-m comment --comment ragnar-slowdns')"
        done; done
        # Without the TCP fallback, answers go over UDP only: hand TCP 53 back.
        [ "$TCP_FALLBACK" != yes ] || continue
        rule="-t nat -D PREROUTING ! -d $loopback -p tcp --dport 53 -m comment --comment ragnar-slowdns -j REDIRECT --to-ports 5300"
        printf 'ExecStartPre=-/bin/sh -c "while \x27%s\x27 %s 2>/dev/null; do :; done"\n' "$fw" "$rule"
    done
}
# Publish complete units only. Invalidate the last successful apply before
# replacing a unit so a failed reload cannot turn the next run into a no-op.
write_unit() {
    local unit=$1 stamp=$2 tmp
    tmp=$(mktemp "$unit.XXXXXX") || return 1
    if ! cat > "$tmp"; then
        rm -f "$tmp"; return 1
    fi
    if cmp -s "$tmp" "$unit"; then
        rm -f "$tmp"
    elif [ -L "$unit" ]; then
        say "ERROR: linked unit differs from generated configuration: $unit"
        rm -f "$tmp"; return 1
    elif ! { chmod 644 "$tmp" && rm -f "$stamp" && mv -fT "$tmp" "$unit"; }; then
        rm -f "$tmp"; return 1
    fi
}

# 'start' is idempotent for active services and recovers an inactive one.
# Include executable and key contents: their paths can stay the same.
apply_service() {
    local service=$1 stamp=$2 digest action=restart
    shift 2
    digest=$(sha256sum "$@" | sha256sum) || return 1
    if [[ -f "$stamp" && $(<"$stamp") == "$digest" ]]; then
        action=start
    else
        rm -f "$stamp" || return 1
    fi
    systemctl enable "$service" >/dev/null || return 1
    systemctl "$action" "$service" || return 1
    systemctl is-active --quiet "$service" || return 1
    if [ "$action" = restart ]; then
        printf '%s\n' "$digest" > "$stamp" || return 1
    fi
}

MAIN_STAMP="$SD_DIR/.slowdns-applied"
write_unit "$UNIT" "$MAIN_STAMP" <<EOF || exit 1
[Unit]
Description=Ragnar Turbo SlowDNS (DNSTT) Server (UDP 53 -> 5300 -> 127.0.0.1:${TARGET}, MTU ${MTU} ${MTU_MODE})
After=network.target ssh.service dropbear.service

[Service]
Type=simple
LimitNOFILE=1000000
$(firewall_prestart)
$(core_sysctl_prestart)
ExecStart=$BIN -udp :5300 -mtu ${MTU} -mtu-mode ${MTU_MODE}${CORE_FLAGS:+ $CORE_FLAGS} -privkey-file $SD_DIR/server.key ${NS} 127.0.0.1:${TARGET}
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload || { say "ERROR: cannot reload systemd units"; exit 1; }
apply_service slowdns "$MAIN_STAMP" "$UNIT" "$BIN" "$SD_DIR/server.key" || {
    say "ERROR: cannot activate SlowDNS"; exit 1;
}
SOCKS_UNIT=/etc/systemd/system/ragnar-slowdns-socks.service
rm -f "$SD_DIR/.socks-applied" "$BASE/core/slowdns-socks.py"
if { [ -n "${RAGNAR_STATE_DIR:-}" ] && [ -e "$RAGNAR_STATE_DIR/registered$SOCKS_UNIT" ]; } ||
   { [ -f "$SOCKS_UNIT" ] && [ ! -L "$SOCKS_UNIT" ] && grep -Fq 'slowdns-socks.py' "$SOCKS_UNIT" 2>/dev/null; }; then
    if command -v ragnar_backup_file >/dev/null 2>&1; then
        ragnar_backup_file "$SOCKS_UNIT" || true
    fi
    systemctl stop ragnar-slowdns-socks >/dev/null 2>&1 || true
    systemctl disable ragnar-slowdns-socks >/dev/null 2>&1 || true
    if [ -f "$SOCKS_UNIT" ] && [ ! -L "$SOCKS_UNIT" ]; then
        rm -f "$SOCKS_UNIT"
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
fi
say "SlowDNS running: NS ${NS}, MTU ${MTU} (${MTU_MODE}), resolver ${RESOLVER}, target 127.0.0.1:${TARGET}"
