#!/usr/bin/env bash
# Rank candidate HTTP proxies for this host: which one can actually reach Docker Hub
# and survive a multi-megabyte transfer. Credentials are never printed.
#
# Read-only by default. --apply writes the docker daemon proxy drop-in and restarts docker.
#
#   PROXY_USER=user PROXY_PASS='p@ss' ./scripts/best_proxy.sh
#   ./scripts/best_proxy.sh -u user -p 'p@ss' -f /tmp/proxies.txt -j 8
#   ./scripts/best_proxy.sh -u user -p 'p@ss' --apply
#
set -uo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
LIST_FILE="$SCRIPT_DIR/proxies.txt"
PROXY_USER=${PROXY_USER:-}
PROXY_PASS=${PROXY_PASS:-}
PORT=${PROXY_PORT:-3128}
TIMEOUT=${PROXY_TIMEOUT:-8}
JOBS=${PROXY_JOBS:-6}
SIZE=${PROXY_BYTES:-8388608}
BULK_URL=${PROXY_BULK_URL:-https://speed.cloudflare.com/__down?bytes=}
NO_PROXY_LIST=${PROXY_NO_PROXY:-"localhost,127.0.0.1,::1"}
APPLY=0
FORCE_HOST=""
TOKEN_URL='https://auth.docker.io/token?service=registry.docker.io&scope=repository:pgvector/pgvector:pull'

usage() {
    cat <<'EOF'
usage: best_proxy.sh [-u USER] [-p PASS] [-f LIST] [-P PORT] [-t SEC] [-j JOBS] [-s BYTES] [--apply]

  -u USER   proxy username (or PROXY_USER)
  -p PASS   proxy password (or PROXY_PASS); special characters are URL-encoded
  -f LIST   file with one proxy per line: IP, IP:PORT or full host:port (default scripts/proxies.txt)
  -P PORT   port(s) for lines without one (default 3128); a comma list such as
            8080,3128,1080,80 tests every listed port for every host
  -t SEC    per-request timeout (default 8)
  -j N      parallel probes (default 6)
  -s BYTES  bulk transfer size (default 8388608 = 8 MiB)
  --host H  skip probing and use H as-is (pair with --apply to reuse a known winner)
  --no-proxy LIST  NO_PROXY value written to the daemon drop-in (or PROXY_NO_PROXY)
  --apply   write the fastest usable proxy into the docker daemon drop-in and restart docker
  -h        this help

Exit status: 0 if at least one usable proxy was found, 1 otherwise.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        -u) PROXY_USER=${2:-}; shift 2 ;;
        -p) PROXY_PASS=${2:-}; shift 2 ;;
        -f) LIST_FILE=${2:-}; shift 2 ;;
        -P) PORT=${2:-3128}; shift 2 ;;
        -t) TIMEOUT=${2:-8}; shift 2 ;;
        -j) JOBS=${2:-6}; shift 2 ;;
        -s) SIZE=${2:-8388608}; shift 2 ;;
        --host) FORCE_HOST=${2:-}; shift 2 ;;
        --no-proxy) NO_PROXY_LIST=${2:-}; shift 2 ;;
        --apply) APPLY=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) printf 'unknown option: %s\n' "$1" >&2; usage; exit 2 ;;
    esac
done

have() { command -v "$1" >/dev/null 2>&1; }
have curl || { printf 'curl is required\n' >&2; exit 2; }
[ -r "$LIST_FILE" ] || { printf 'proxy list not found: %s\n' "$LIST_FILE" >&2; exit 2; }
case "$JOBS" in ''|*[!0-9]*|0) JOBS=1 ;; esac

# Percent-encode a value so 'p@ss:w/rd' stays a valid proxy URL component.
urlencode() {
    local s=$1 out="" c i h
    for ((i = 0; i < ${#s}; i++)); do
        c=${s:i:1}
        case "$c" in
            [A-Za-z0-9.~_-]) out+=$c ;;
            *) printf -v h '%%%02X' "'$c"; out+=$h ;;
        esac
    done
    printf '%s' "$out"
}

proxy_url() {
    local host=$1 hp=$1
    case "$hp" in *:*) ;; *) hp="$host:$PORT" ;; esac
    if [ -n "$PROXY_USER" ]; then
        printf 'http://%s:%s@%s' "$(urlencode "$PROXY_USER")" "$(urlencode "$PROXY_PASS")" "$hp"
    else
        printf 'http://%s' "$hp"
    fi
}

# Never print the password: http://user:***@host:port
masked_url() {
    local host=$1 hp=$1
    case "$hp" in *:*) ;; *) hp="$host:$PORT" ;; esac
    if [ -n "$PROXY_USER" ]; then
        printf 'http://%s:***@%s' "$PROXY_USER" "$hp"
    else
        printf 'http://%s' "$hp"
    fi
}

TMP=$(mktemp -d) || exit 1
trap 'rm -rf "$TMP"' EXIT
RESULTS="$TMP/results"
: >"$RESULTS"

# A host usually listens on only one of several proxy ports, so -P accepts a list
# ("3128,8080,1080,80,7890") and the list file is expanded into host:port pairs.
case "$PORT" in
    *[!0-9]*)
        EXPANDED="$TMP/proxies-expanded.txt"
        : >"$EXPANDED"
        while IFS= read -r line; do
            host=${line%%#*}
            host=$(printf '%s' "$host" | tr -d '[:space:]')
            [ -n "$host" ] || continue
            case "$host" in
                *:*) printf '%s\n' "$host" >>"$EXPANDED"; continue ;;
            esac
            for port in ${PORT//,/ }; do
                case "$port" in ''|*[!0-9]*) continue ;; esac
                printf '%s:%s\n' "$host" "$port" >>"$EXPANDED"
            done
        done <"$LIST_FILE"
        LIST_FILE="$EXPANDED"
        ;;
esac

probe() {
    local host=$1 url a_out a_code a_ms b_code c_out c_bytes c_time state speed
    url=$(proxy_url "$host")

    # 1) Docker Hub auth: the exact call that blocked the pulls.
    a_out=$(curl -sS -o /dev/null -m "$TIMEOUT" -w '%{http_code} %{time_total}' \
        -x "$url" "$TOKEN_URL" 2>/dev/null)
    a_code=${a_out%% *}
    case "$a_code" in ''|*[!0-9]*) a_code=000 ;; esac
    a_ms=$(awk -v t="${a_out##* }" 'BEGIN { printf "%d", (t + 0) * 1000 }' 2>/dev/null)
    case "$a_ms" in ''|*[!0-9]*) a_ms=0 ;; esac

    # Fail fast: dead candidates should not spend 40 seconds on an 8 MiB body.
    if [ "$a_code" != 200 ]; then
        printf '%s|%s|%s|000|0|0.00|auth_fail|%s\n' \
            "$host" "$a_code" "$a_ms" "$(masked_url "$host")" >>"$RESULTS"
        return 0
    fi

    # 2) Registry path: 401 (anonymous) is the healthy answer.
    b_code=$(curl -sS -o /dev/null -m "$TIMEOUT" -w '%{http_code}' \
        -x "$url" 'https://registry-1.docker.io/v2/' 2>/dev/null)
    case "$b_code" in ''|*[!0-9]*) b_code=000 ;; esac

    if [ "$b_code" != 401 ]; then
        printf '%s|%s|%s|%s|0|0.00|registry_fail|%s\n' \
            "$host" "$a_code" "$a_ms" "$b_code" "$(masked_url "$host")" >>"$RESULTS"
        return 0
    fi

    # 3) Bulk transfer: catches proxies that drop large bodies ("short read ... EOF").
    c_out=$(curl -sS -o /dev/null -m 40 -w '%{size_download} %{time_total}' \
        -x "$url" "${BULK_URL}${SIZE}" 2>/dev/null)
    c_bytes=${c_out%% *}
    case "$c_bytes" in ''|*[!0-9]*) c_bytes=0 ;; esac
    c_time=${c_out##* }
    speed=$(awk -v b="$c_bytes" -v t="$c_time" 'BEGIN { if (t + 0 > 0) printf "%.2f", (b / 1048576) / t; else print "0.00" }' 2>/dev/null)
    case "$speed" in ''|*[!0-9.]*) speed="0.00" ;; esac

    if [ "$a_code" != 200 ]; then
        state=auth_fail
    elif [ "$b_code" != 401 ]; then
        state=registry_fail
    elif [ "$c_bytes" -le 0 ]; then
        state=no_bulk
    elif [ "$c_bytes" -lt $((SIZE * 98 / 100)) ]; then
        state=truncated
    else
        state=ok
    fi

    printf '%s|%s|%s|%s|%s|%s|%s|%s\n' \
        "$host" "$a_code" "$a_ms" "$b_code" "$c_bytes" "$speed" "$state" \
        "$(masked_url "$host")" >>"$RESULTS"
}

printf '=== proxy ranking for Docker Hub ===\n'
printf 'list:   %s\n' "$LIST_FILE"
printf 'auth:   %s\n' "$TOKEN_URL"
printf 'bulk:   %s%s bytes\n' "$BULK_URL" "$SIZE"
printf 'jobs:   %s   timeout: %ss\n\n' "$JOBS" "$TIMEOUT"

COUNT=0
if [ -n "$FORCE_HOST" ]; then
    BEST_HOST=$FORCE_HOST
    DEGRADED=0
    printf 'forced: %s (probing skipped)\n' "$(masked_url "$BEST_HOST")"
    printf 'RESULT: forced proxy %s\n\n' "$(masked_url "$BEST_HOST")"
else
    while IFS= read -r line; do
        host=${line%%#*}
        host=$(printf '%s' "$host" | tr -d '[:space:]')
        [ -n "$host" ] || continue
        COUNT=$((COUNT + 1))
        probe "$host" &
        if [ $((COUNT % JOBS)) -eq 0 ]; then wait; fi
    done <"$LIST_FILE"
    wait

    if [ "$COUNT" -eq 0 ]; then
        printf 'no proxies in %s\n' "$LIST_FILE" >&2
        exit 1
    fi

    rank() {
        awk -F'|' 'BEGIN {
                rank["ok"] = 0; rank["truncated"] = 1; rank["no_bulk"] = 2;
                rank["registry_fail"] = 3; rank["auth_fail"] = 4
            }
            {
                printf "%d %010.2f %08d %s\n", rank[$7], -$6, $3, $0
            }' "$1" | sort -k1,1n -k2,2n -k3,3n | cut -d' ' -f4-
    }

    printf '%-22s %-4s %-6s %-4s %-11s %-7s %s\n' HOST AUTH 'LAT' REG BYTES 'MB/s' STATE
    while IFS='|' read -r host a_code a_ms b_code c_bytes speed state _masked; do
        printf '%-22s %-4s %-6s %-4s %-11s %-7s %s\n' \
            "$host" "$a_code" "$a_ms" "$b_code" "$c_bytes" "$speed" "$state"
    done < <(rank "$RESULTS")

    BEST=$(rank "$RESULTS" | awk -F'|' '$7 == "ok" { print $1; exit }')
    DEGRADED=0
    if [ -z "$BEST" ]; then
        # Nothing passed the bulk check (often the bulk URL itself is blocked by the proxy).
        # Fall back to the fastest proxy that at least authenticated against Docker Hub.
        BEST=$(rank "$RESULTS" | awk -F'|' '$2 == 200 { print $1; exit }')
        [ -n "$BEST" ] && DEGRADED=1
    fi
    BEST_HOST=${BEST%%|*}

    printf '\n'
    if [ -z "$BEST_HOST" ]; then
        printf 'RESULT: no proxy reached Docker Hub at all.\n'
        printf '        Fall back to pulling images from public.ecr.aws and tagging them, or retry later.\n'
        exit 1
    fi

    printf 'RESULT: best proxy %s  (%s)\n' "$BEST_HOST" "$(masked_url "$BEST_HOST")"
    if [ "$DEGRADED" -eq 1 ]; then
        printf 'NOTE:   no proxy passed the bulk-transfer test (the bulk URL may itself be blocked).\n'
        printf '        Ranked by latency only; a pull may still drop mid-download.\n'
    fi
fi

BEST_URL=$(proxy_url "$BEST_HOST")

if [ -z "$BEST_URL" ] || [ "$BEST_URL" = "http://" ]; then
    printf 'no proxy selected; daemon config left untouched\n' >&2
    exit 1
fi

if [ "$APPLY" -eq 1 ]; then
    # Values live in an EnvironmentFile, not in Environment= lines: systemd expands
    # '%' specifiers inside Environment=, so a URL-encoded password ('%40') would be
    # mangled and the daemon would silently come up without a proxy.
    CONF=/etc/systemd/system/docker.service.d/http-proxy.conf
    ENVFILE=/etc/docker/proxy.env
    printf 'writing %s and %s (root required)\n' "$ENVFILE" "$CONF"
    printf 'HTTP_PROXY=%s\nHTTPS_PROXY=%s\nNO_PROXY=%s\n' \
        "$BEST_URL" "$BEST_URL" "$NO_PROXY_LIST" | sudo tee "$ENVFILE" >/dev/null || {
        printf 'failed to write %s\n' "$ENVFILE" >&2
        exit 1
    }
    sudo chmod 600 "$ENVFILE"
    printf '[Service]\nEnvironmentFile=%s\n' "$ENVFILE" | sudo tee "$CONF" >/dev/null || {
        printf 'failed to write %s\n' "$CONF" >&2
        exit 1
    }
    sudo chmod 644 "$CONF"
    sudo systemctl daemon-reload && sudo systemctl restart docker || {
        printf 'failed to restart docker\n' >&2
        exit 1
    }
    # The daemon silently starts without a proxy if the value is malformed, so verify it.
    LIVE=$(docker info 2>/dev/null | sed -n 's/^[[:space:]]*HTTP Proxy:[[:space:]]*//p' | head -1)
    if [ -n "$LIVE" ]; then
        printf 'daemon proxy: %s\n' "$(printf '%s' "$LIVE" | sed 's#//[^@]*@#//***@#')"
    else
        printf 'WARNING: daemon reports no HTTP Proxy after restart.\n' >&2
        printf '         check %s and: sudo journalctl -u docker -n 20 --no-pager\n' "$CONF" >&2
    fi
else
    printf 'to apply it to the docker daemon, rerun with --apply (needs sudo).\n'
fi

printf 'verify with: docker pull pgvector/pgvector:pg16\n'
