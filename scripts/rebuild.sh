#!/usr/bin/env bash
# Detached, resumable rebuild. The process separates itself from the terminal,
# so an SSH drop / closed window cannot kill the build.
#
#   bash scripts/rebuild.sh                # build api+worker+poller, then up -d, then health
#   bash scripts/rebuild.sh worker         # only the named services
#   bash scripts/rebuild.sh --foreground   # stay attached (default is detached)
#
# Everything is written to logs/rebuild-<timestamp>.log; logs/rebuild.log always
# points at the newest run:
#
#   tail -f logs/rebuild.log
#
# Re-running is safe: Docker's layer cache makes finished steps instant, and each
# service is retried with a cache prune if the network drops mid-build.
set -Eeuo pipefail

cd "$(dirname "$0")/.."

LOG_DIR=logs
mkdir -p "$LOG_DIR"

FOREGROUND=0
SERVICES=()
for arg in "$@"; do
    case "$arg" in
        --foreground) FOREGROUND=1 ;;
        -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
        -*) printf 'unknown option: %s\n' "$arg" >&2; exit 2 ;;
        *) SERVICES+=("$arg") ;;
    esac
done
[ ${#SERVICES[@]} -gt 0 ] || SERVICES=(api worker poller)

# ---------------------------------------------------------------------------
# 0. detach: the child gets its own session and its own log file
# ---------------------------------------------------------------------------
if [ -z "${REBUILD_RUNNING:-}" ] && [ "$FOREGROUND" -eq 0 ]; then
    STAMP=$(date +%Y%m%d-%H%M%S)
    LOG="$LOG_DIR/rebuild-$STAMP.log"
    ln -sfn "rebuild-$STAMP.log" "$LOG_DIR/rebuild.log"
    REBUILD_RUNNING=1 REBUILD_LOG="$LOG" setsid nohup bash "$0" "$@" >>"$LOG" 2>&1 </dev/null &
    printf 'rebuild detached (pid %s), services: %s\n' "$!" "${SERVICES[*]}"
    printf 'log:    %s\n' "$LOG"
    printf 'follow: tail -f %s\n' "$LOG_DIR/rebuild.log"
    exit 0
fi

LOG=${REBUILD_LOG:-}
if [ -z "$LOG" ]; then
    STAMP=$(date +%Y%m%d-%H%M%S)
    LOG="$LOG_DIR/rebuild-$STAMP.log"
    ln -sfn "rebuild-$STAMP.log" "$LOG_DIR/rebuild.log"
    # foreground run: keep the terminal output *and* a file
    exec > >(tee -a "$LOG") 2>&1
fi

step() { printf '\n==== %s  %s ====\n' "$(date +%H:%M:%S)" "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
trap 'rc=$?; printf "\n[FAIL] exit %s at line %s (%s)\nlog: %s\n" "$rc" "$LINENO" "$(date -Is)" "$LOG" >&2' ERR
trap 'printf "\n[END] %s\n" "$(date -Is)"' EXIT

avail_gb() { df -BG --output=avail / | tail -1 | tr -dc '0-9'; }

step "rebuild start"
printf 'pid: %s  cwd: %s\n' "$$" "$PWD"
uname -srm
df -h /
docker --version
docker compose version

# ---------------------------------------------------------------------------
# 1. proxy: take it from the running daemon (set by deploy.sh / best_proxy.sh),
#    fall back to the managed block in .env, and hand it to the build.
# ---------------------------------------------------------------------------
step "proxy"
PROXY_URL=${REBUILD_PROXY_URL:-}
if [ -z "$PROXY_URL" ]; then
    PROXY_URL=$(docker info 2>/dev/null | sed -n 's/^[[:space:]]*HTTP Proxy:[[:space:]]*//p' | head -1)
fi
if [ -z "$PROXY_URL" ] && [ -f .env ]; then
    PROXY_URL=$(sed -n 's/^HTTP_PROXY=//p' .env | head -1)
fi
if [ -n "$PROXY_URL" ] && [ "$PROXY_URL" != "<nil>" ]; then
    NO_PROXY_LIST=$(docker info 2>/dev/null | sed -n 's/^[[:space:]]*No Proxy:[[:space:]]*//p' | head -1)
    [ -n "$NO_PROXY_LIST" ] || NO_PROXY_LIST="localhost,127.0.0.1,::1,postgres,redis,minio,tapi.bale.ai,bale.ai,193.93.169.247"
    export http_proxy=$PROXY_URL https_proxy=$PROXY_URL HTTP_PROXY=$PROXY_URL HTTPS_PROXY=$PROXY_URL
    export no_proxy=$NO_PROXY_LIST NO_PROXY=$NO_PROXY_LIST
    echo "using proxy: $PROXY_URL"
    echo "no_proxy:    $NO_PROXY_LIST"
else
    echo "no proxy configured; building directly"
fi

# ---------------------------------------------------------------------------
# 2. disk
# ---------------------------------------------------------------------------
step "disk"
echo "available: $(avail_gb)G"
if [ "$(avail_gb)" -lt 12 ]; then
    echo "reclaiming build cache / dangling images"
    docker builder prune -af >/dev/null 2>&1 || true
    docker image prune -f >/dev/null 2>&1 || true
fi
AVAIL=$(avail_gb)
echo "available after cleanup: ${AVAIL}G"
[ "$AVAIL" -ge 6 ] || die "only ${AVAIL}G free on /; free space before rebuilding"

# ---------------------------------------------------------------------------
# 3. build each service, retried and resumable
# ---------------------------------------------------------------------------
step "building: ${SERVICES[*]}"
for svc in "${SERVICES[@]}"; do
    echo "--- $svc (free: $(avail_gb)G) ---"
    built=0
    for attempt in 1 2 3 4; do
        if docker compose build "$svc"; then
            built=1
            break
        fi
        if [ "$attempt" -lt 4 ]; then
            echo "$svc: attempt $attempt failed; pruning and retrying in 30s"
            docker builder prune -f >/dev/null 2>&1 || true
            sleep 30
            [ "$(avail_gb)" -ge 6 ] || die "out of disk while building $svc (free: $(avail_gb)G)"
        fi
    done
    [ "$built" -eq 1 ] || die "$svc failed to build after 4 attempts"
    echo "$svc: built"
done

# ---------------------------------------------------------------------------
# 4. start (compose recreates only what changed) + health
# ---------------------------------------------------------------------------
step "starting: ${SERVICES[*]}"
docker compose up -d "${SERVICES[@]}"
docker compose ps

step "waiting for /health"
healthy=0
for i in $(seq 1 60); do
    if curl -fsS --noproxy '*' --max-time 5 http://127.0.0.1:8000/health; then
        echo
        healthy=1
        break
    fi
    [ "$i" -eq 60 ] || sleep 5
done

if [ "$healthy" -ne 1 ]; then
    echo "api did not answer /health after 5 minutes"
    docker compose ps
    docker compose logs --tail=80 api || true
    die "health check failed"
fi

docker compose ps
step "done"
printf 'log file: %s\n' "$LOG"
printf 'follow it with: tail -f %s\n' "$LOG_DIR/rebuild.log"
