#!/bin/sh
# agenteval egress policy for the agent user (POSIX sh, runs as root).
#
#   egress.sh apply allow|deny (--user NAME | --uid N)
#   egress.sh apply filtered (--user NAME | --uid N)
#       (--proxy-user NAME | --proxy-uid N) (--client-user NAME | --client-uid N)
#       --proxy-port PORT [--probe-user NAME | --probe-uid N ...]
#   egress.sh status
#
# deny: an nftables output rule rejects NEW connections from the agent uid that
#       leave through any interface other than loopback, with ICMP
#       admin-prohibited (connect() fails with EHOSTUNREACH/EPERM, so a policy
#       block is distinguishable from a closed port's ECONNREFUSED). Loopback
#       stays open (Inspect model bridge, local collector) and connections opened
#       by other users are untouched (SSH from the host, root setup). Established
#       flows are never matched, so the SSH session that runs this keeps working.
#       Best effort on top of that:
#       - resolver guard: the local DNS resolver (systemd-resolved) may not send
#         DNS/LLMNR/mDNS off the box, so the agent cannot exfiltrate through
#         lookups it asks the resolver to forward (stub, D-Bus or varlink).
#         Counted separately as dns_rejected.
#       - attribution: destinations (addr:port/proto) of rejected agent
#         connections are recorded in a bounded set and reported.
# filtered (Claude subscription eval cells, docs/plans/subscription-eval-runs.md): the
#       container has a network for the egress proxy, so the rule covers every user,
#       not just the agent:
#       - new non-loopback connections are rejected for every uid except the proxy
#         user's (root and the grader included; counted as "agent");
#       - on loopback, only the client user (Claude Code's) may open connections to
#         the proxy port (counted as "proxyport");
#       - the rest of loopback stays open (model bridge, collector).
#       effective is true only after probe connections as the agent, each
#       --probe-user that exists and root were all seen rejected by both rules;
#       the rules are then installed afresh, so the counters start at zero. When a
#       probe is not rejected the rules stay in place and effective is false.
# allow: no rule (any earlier agenteval rule is removed).
#
# Skips gracefully: when the network namespace has no non-loopback interface that
# is up the policy already holds; when nft is unavailable or fails the result
# says so. Prints one JSON object. Exit code is 0 unless the usage is wrong.
#
# Test overrides: AGENTEVAL_STATE_DIR, AGENTEVAL_SYS_NET, AGENTEVAL_NFT,
# AGENTEVAL_RESOLVER_USER, AGENTEVAL_PYTHON, AGENTEVAL_SETPRIV.

set -u

STATE_DIR="${AGENTEVAL_STATE_DIR:-/var/lib/agenteval}"
SYS_NET="${AGENTEVAL_SYS_NET:-/sys/class/net}"
NFT="${AGENTEVAL_NFT:-nft}"
RESOLVER_USER="${AGENTEVAL_RESOLVER_USER:-systemd-resolve}"
PYTHON="${AGENTEVAL_PYTHON:-python3}"
SETPRIV="${AGENTEVAL_SETPRIV:-setpriv}"
STATE_FILE="$STATE_DIR/egress.state"
TABLE="agenteval"
REJECT="reject with icmpx type admin-prohibited"
MAX_DESTINATIONS=50
# resolver guard: on | failed | no-resolver | n/a
RESOLVER_GUARD="n/a"

usage() {
    echo "usage: egress.sh apply allow|deny|filtered (--user NAME | --uid N) [filtered" \
        "options] | egress.sh status" >&2
    exit 2
}

check_uid() {
    case "$1" in
        '' | *[!0-9]*) usage ;;
    esac
}

json_str() {
    # minimal JSON string escaping: drop quotes/backslashes/control chars
    printf '"%s"' "$(printf '%s' "$1" | tr -d '"\\' | tr '\n\t\r' '   ' | cut -c1-300)"
}

have_nft() {
    command -v "$NFT" >/dev/null 2>&1
}

iface_up() {
    # iface_up DIR: false only when the flags are readable and lack IFF_UP
    flags=$(cat "$1/flags" 2>/dev/null) || return 0
    case "$flags" in
        0x*) ;;
        *) return 0 ;;
    esac
    case "${flags#0x}" in
        '' | *[!0-9a-fA-F]*) return 0 ;;
    esac
    [ $((flags & 1)) -eq 1 ]
}

external_ifaces() {
    # Real interfaces are directories (symlinks to them). Skip plain files such
    # as bonding_masters and the down fallback tunnels every netns carries.
    [ -d "$SYS_NET" ] || return 0
    for path in "$SYS_NET"/*; do
        [ -d "$path" ] || continue
        name=$(basename "$path")
        [ "$name" = "lo" ] && continue
        iface_up "$path" || continue
        printf '%s ' "$name"
    done
}

table_dump() {
    have_nft || return 0
    "$NFT" list table inet "$TABLE" 2>/dev/null || true
}

rule_packets() {
    # rule_packets DUMP TAG: packets counted by the rule commented "agenteval:TAG"
    n=$(printf '%s\n' "$1" | grep -F "comment \"agenteval:$2\"" |
        sed -n 's/.*counter packets \([0-9][0-9]*\).*/\1/p' | head -n 1)
    echo "${n:-0}"
}

set_elements() {
    # set_elements SET: one "addr . proto . port" element per line
    have_nft || return 0
    out=$("$NFT" list set inet "$TABLE" "$1" 2>/dev/null) || return 0
    printf '%s\n' "$out" | tr '\n\t' '  ' |
        sed -n 's/.*elements = {\([^}]*\)}.*/\1/p' | tr ',' '\n'
}

destinations_json() {
    {
        set_elements agent_dst4 | awk -F ' [.] ' 'NF == 3 {
            for (i = 1; i <= 3; i++) gsub(/ /, "", $i)
            printf "%s:%s/%s\n", $1, $3, $2 }'
        set_elements agent_dst6 | awk -F ' [.] ' 'NF == 3 {
            for (i = 1; i <= 3; i++) gsub(/ /, "", $i)
            printf "[%s]:%s/%s\n", $1, $3, $2 }'
    } | head -n "$MAX_DESTINATIONS" | awk '
        BEGIN { printf "[" }
        { gsub(/[^0-9A-Za-z.:\[\]\/_-]/, ""); printf "%s\"%s\"", (NR > 1 ? "," : ""), $0 }
        END { printf "]" }'
}

emit() {
    # emit POLICY EFFECTIVE METHOD UID REASON
    dump=$(table_dump)
    printf '{"policy":%s,"effective":%s,"method":%s,"uid":%s,"reason":%s,' \
        "$(json_str "$1")" "$2" "$(json_str "$3")" "${4:-null}" "$(json_str "$5")"
    printf '"rejected_packets":%s,"proxy_port_rejected":%s,"resolver_guard":%s,' \
        "$(rule_packets "$dump" agent)" "$(rule_packets "$dump" proxyport)" \
        "$(json_str "$RESOLVER_GUARD")"
    printf '"dns_rejected":%s,"destinations":%s}\n' \
        "$(rule_packets "$dump" dns)" "$(destinations_json)"
}

save_state() {
    mkdir -p "$STATE_DIR" 2>/dev/null
    umask 077
    {
        echo "POLICY='$1'"
        echo "EFFECTIVE='$2'"
        echo "METHOD='$3'"
        echo "UID_='$4'"
        printf "REASON='%s'\n" "$(printf '%s' "$5" | tr -d "'" | tr '\n' ' ')"
        echo "RESOLVER_GUARD='$RESOLVER_GUARD'"
    } >"$STATE_FILE"
}

finish() {
    save_state "$@"
    emit "$@"
    exit 0
}

ruleset() {
    # ruleset UID WITH_CT
    ct=""
    [ "$2" = "yes" ] && ct="ct state new "
    cat <<EOF
add table inet $TABLE
delete table inet $TABLE
table inet $TABLE {
    chain record {
    }
    chain output {
        type filter hook output priority 0; policy accept;
        oifname "lo" accept
        meta skuid $1 ${ct}jump record
        meta skuid $1 ${ct}counter $REJECT comment "agenteval:agent"
    }
}
EOF
}

filtered_ruleset() {
    # filtered_ruleset PROXY_UID CLIENT_UID PROXY_PORT WITH_CT
    ct=""
    [ "$4" = "yes" ] && ct="ct state new "
    cat <<EOF
add table inet $TABLE
delete table inet $TABLE
table inet $TABLE {
    chain record {
    }
    chain output {
        type filter hook output priority 0; policy accept;
        oifname "lo" tcp dport $3 meta skuid $2 accept
        oifname "lo" tcp dport $3 ${ct}counter $REJECT comment "agenteval:proxyport"
        oifname "lo" accept
        meta skuid $1 accept
        ${ct}jump record
        ${ct}counter $REJECT comment "agenteval:agent"
    }
}
EOF
}

# One connection to the default gateway (192.0.2.1 without one) and one to the proxy
# port on loopback, 2 s each. Whether they fail does not matter: the counters do.
PROBE_PY='import socket, sys
gateway = "192.0.2.1"
try:
    with open("/proc/net/route") as f:
        for line in f.read().splitlines()[1:]:
            p = line.split()
            if len(p) > 3 and p[1] == "00000000" and int(p[3], 16) & 2:
                gateway = socket.inet_ntoa(bytes.fromhex(p[2])[::-1])
                break
except (OSError, ValueError):
    pass
for target in ((gateway, 9), ("127.0.0.1", int(sys.argv[1]))):
    s = socket.socket()
    s.settimeout(2)
    try:
        s.connect(target)
    except OSError:
        pass
    finally:
        s.close()'

probe_as() {
    # probe_as UID PROXY_PORT: the probe connections, opened as UID
    if [ "$1" = 0 ]; then
        "$PYTHON" -I -c "$PROBE_PY" "$2" >/dev/null 2>&1
        return 0
    fi
    gid=$(getent passwd "$1" 2>/dev/null | cut -d: -f4)
    case "$gid" in
        '' | *[!0-9]*) gid=65534 ;;
    esac
    "$SETPRIV" --reuid="$1" --regid="$gid" --clear-groups -- \
        "$PYTHON" -I -c "$PROBE_PY" "$2" >/dev/null 2>&1
    return 0
}

verify_filtered() {
    # verify_filtered PROXY_PORT UID...: the probes of each UID must hit both reject rules
    port="$1"
    shift
    VERIFIED=""
    for u in "$@"; do
        dump=$(table_dump)
        out0=$(rule_packets "$dump" agent)
        lo0=$(rule_packets "$dump" proxyport)
        probe_as "$u" "$port"
        dump=$(table_dump)
        if [ "$(rule_packets "$dump" agent)" -le "$out0" ]; then
            VERIFY_NOTE="a non-loopback connection from uid $u was not rejected"
            return 1
        fi
        if [ "$(rule_packets "$dump" proxyport)" -le "$lo0" ]; then
            VERIFY_NOTE="a connection from uid $u to the proxy port was not rejected"
            return 1
        fi
        VERIFIED="$VERIFIED $u"
    done
    return 0
}

attribution_rules() {
    # destinations of rejected agent connections, in bounded dynamic sets
    cat <<EOF
add set inet $TABLE agent_dst4 { type ipv4_addr . inet_proto . inet_service; flags dynamic; size $MAX_DESTINATIONS; }
add set inet $TABLE agent_dst6 { type ipv6_addr . inet_proto . inet_service; flags dynamic; size $MAX_DESTINATIONS; }
add rule inet $TABLE record meta nfproto ipv4 meta l4proto { tcp, udp } add @agent_dst4 { ip daddr . meta l4proto . th dport }
add rule inet $TABLE record meta nfproto ipv6 meta l4proto { tcp, udp } add @agent_dst6 { ip6 daddr . meta l4proto . th dport }
EOF
}

resolver_rule() {
    # resolver_rule UID: the resolver may not forward lookups off the box
    cat <<EOF
add rule inet $TABLE output meta skuid $1 meta l4proto { tcp, udp } th dport { 53, 853, 5353, 5355 } counter $REJECT comment "agenteval:dns"
EOF
}

apply_extras() {
    # apply_extras AGENT_UID: best effort, the agent rule is already in place
    attribution_rules | "$NFT" -f - >/dev/null 2>&1 || true
    ruid=$(id -u "$RESOLVER_USER" 2>/dev/null) || ruid=""
    case "$ruid" in
        '' | *[!0-9]*) RESOLVER_GUARD="no-resolver" ;;
        *)
            if [ "$ruid" = "$1" ]; then
                RESOLVER_GUARD="on"  # the agent rule already rejects it
            elif resolver_rule "$ruid" | "$NFT" -f - >/dev/null 2>&1; then
                RESOLVER_GUARD="on"
            else
                RESOLVER_GUARD="failed"
            fi
            ;;
    esac
}

apply_policy() {
    policy="$1"
    uid="$2"
    case "$policy" in
        allow)
            if have_nft; then
                "$NFT" delete table inet "$TABLE" >/dev/null 2>&1 || true
            fi
            finish allow true none "$uid" "egress allowed, no rule installed"
            ;;
        deny)
            ifaces=$(external_ifaces)
            if [ -z "$ifaces" ]; then
                finish deny true no-external-interface "$uid" \
                    "network namespace has no non-loopback interface that is up; egress already impossible"
            fi
            if ! have_nft; then
                finish deny false none "$uid" "nft not available; egress NOT restricted"
            fi
            if err=$(ruleset "$uid" yes | "$NFT" -f - 2>&1); then
                apply_extras "$uid"
                finish deny true nftables "$uid" "reject new non-loopback connections from uid $uid"
            fi
            # conntrack unavailable: fall back to matching every non-loopback packet
            if err2=$(ruleset "$uid" no | "$NFT" -f - 2>&1); then
                apply_extras "$uid"
                finish deny true nftables "$uid" "reject non-loopback packets from uid $uid (no conntrack: $err)"
            fi
            finish deny false none "$uid" "nft failed: $err2"
            ;;
        filtered)
            apply_filtered "$uid"
            ;;
        *)
            usage
            ;;
    esac
}

apply_filtered() {
    uid="$1"
    if [ "$PROXY_UID" = 0 ] || [ "$CLIENT_UID" = 0 ] || [ "$PROXY_UID" = "$CLIENT_UID" ] ||
        [ "$PROXY_UID" = "$uid" ] || [ "$CLIENT_UID" = "$uid" ]; then
        finish filtered false none "$uid" \
            "proxy uid $PROXY_UID and client uid $CLIENT_UID must be distinct, not root and not the agent"
    fi
    if [ -z "$(external_ifaces)" ]; then
        finish filtered true no-external-interface "$uid" \
            "network namespace has no non-loopback interface that is up; egress already impossible"
    fi
    if ! have_nft; then
        finish filtered false none "$uid" "nft not available; egress NOT restricted"
    fi
    ct=yes
    note=""
    if ! err=$(filtered_ruleset "$PROXY_UID" "$CLIENT_UID" "$PROXY_PORT" yes | "$NFT" -f - 2>&1); then
        ct=no
        note=" (no conntrack: $err)"
        if ! err=$(filtered_ruleset "$PROXY_UID" "$CLIENT_UID" "$PROXY_PORT" no | "$NFT" -f - 2>&1); then
            finish filtered false none "$uid" "nft failed: $err"
        fi
    fi
    probes="$uid"
    for u in $PROBE_UIDS 0; do
        case " $probes " in
            *" $u "*) ;;
            *) probes="$probes $u" ;;
        esac
    done
    # shellcheck disable=SC2086
    if ! verify_filtered "$PROXY_PORT" $probes; then
        finish filtered false nftables "$uid" "rules installed but not verified: $VERIFY_NOTE"
    fi
    # the same rules again, so counters and attribution sets start empty for the agent
    if ! err=$(filtered_ruleset "$PROXY_UID" "$CLIENT_UID" "$PROXY_PORT" "$ct" | "$NFT" -f - 2>&1); then
        finish filtered false nftables "$uid" "rules verified but not reset: $err"
    fi
    attribution_rules | "$NFT" -f - >/dev/null 2>&1 || true
    finish filtered true nftables "$uid" \
        "reject new non-loopback connections from every uid but $PROXY_UID, and connections to port $PROXY_PORT from every uid but $CLIENT_UID; verified for uids$VERIFIED$note"
}

status() {
    if [ -f "$STATE_FILE" ]; then
        POLICY="" EFFECTIVE="false" METHOD="" UID_="" REASON="" RESOLVER_GUARD="n/a"
        # shellcheck disable=SC1090
        . "$STATE_FILE"
        emit "$POLICY" "$EFFECTIVE" "$METHOD" "$UID_" "$REASON"
    else
        emit unknown false none "" "egress policy was never applied"
    fi
    exit 0
}

[ $# -ge 1 ] || usage
cmd="$1"
shift
case "$cmd" in
    apply)
        [ $# -ge 1 ] || usage
        policy="$1"
        shift
        uid=""
        PROXY_UID=""
        CLIENT_UID=""
        PROXY_PORT=""
        PROBE_UIDS=""
        while [ $# -gt 0 ]; do
            [ $# -ge 2 ] || usage
            case "$1" in
                --user | --proxy-user | --client-user)
                    n=$(id -u "$2" 2>/dev/null) || {
                        echo "egress.sh: unknown user $2" >&2
                        exit 2
                    }
                    case "$1" in
                        --user) uid="$n" ;;
                        --proxy-user) PROXY_UID="$n" ;;
                        *) CLIENT_UID="$n" ;;
                    esac
                    ;;
                --uid) uid="$2" ;;
                --proxy-uid) PROXY_UID="$2" ;;
                --client-uid) CLIENT_UID="$2" ;;
                --proxy-port) PROXY_PORT="$2" ;;
                --probe-user)
                    # a probe user that does not exist cannot run anything: skipped
                    if n=$(id -u "$2" 2>/dev/null); then
                        PROBE_UIDS="$PROBE_UIDS $n"
                    fi
                    ;;
                --probe-uid)
                    check_uid "$2"
                    PROBE_UIDS="$PROBE_UIDS $2"
                    ;;
                *) usage ;;
            esac
            shift 2
        done
        check_uid "$uid"
        if [ "$policy" = filtered ]; then
            check_uid "$PROXY_UID"
            check_uid "$CLIENT_UID"
            check_uid "$PROXY_PORT"
        fi
        apply_policy "$policy" "$uid"
        ;;
    status)
        status
        ;;
    *)
        usage
        ;;
esac
