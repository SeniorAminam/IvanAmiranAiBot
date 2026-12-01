#!/usr/bin/env bash
# IVAN KNOWLEDGE — one-command lifecycle deploy.
#
# One script for every situation: first install, code update, repair after a
# failed run. It detects what already exists and reuses it, and only redoes the
# step that is missing or broken.
#
#   sudo bash scripts/deploy.sh                 # install / update / repair
#   sudo bash scripts/deploy.sh --rollback      # return to the last healthy images
#   sudo bash scripts/deploy.sh --dry-run       # show the plan, change nothing
#   sudo bash scripts/deploy.sh --rebuild       # force a rebuild (ignore cache)
#   sudo bash scripts/deploy.sh --no-build      # restart only, no build
#   sudo bash scripts/deploy.sh --warm-models   # pre-download whisper + bge-m3
#   sudo bash scripts/deploy.sh --sync-env      # add .env.example keys missing from .env
#   sudo bash scripts/deploy.sh --backup-always # pg_dump even without migration changes
#
# Registry access: test direct Docker Hub first; on filtered hosts, probe
# Iranian mirrors before reusing/ranking proxies. Keep a configured proxy as a
# fallback. Only mirrors returning every required Hub manifest are accepted.
#
# The run detaches itself, writes logs/deploy-<timestamp>.log and keeps
# logs/deploy.log pointing at it, so an SSH drop cannot kill the deploy:
#
#   tail -f logs/deploy.log
#
# Exit status: 0 healthy, non-zero on any failed gate (the log says where).

if [ -z "${BASH_VERSION:-}" ]; then
    printf 'run this script with bash: bash %s\n' "$0" >&2
    exit 1
fi

set -Eeuo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"

LOG_DIR=logs
STATE_DIR=.deploy
BACKUP_DIR=backups
mkdir -p "$LOG_DIR" "$STATE_DIR"

# --------------------------------------------------------------------------
# options
# --------------------------------------------------------------------------
REBUILD=0
NO_BUILD=0
NO_PROXY=0
PROXY_REFRESH=0
FORCE_HOST=""
FOREGROUND=0
WARM=0
SKIP_BACKUP=0
BACKUP_ALWAYS=0
ROLLBACK=0
ALLOW_INCOMPLETE=0
FIX_ENV=0
SYNC_ENV=0
REPAIR_DOCKER=0
BUILD_NO_CACHE=0
GPU_FLAG=0
DRY=0

usage() {
    cat <<'EOF'
usage: sudo bash scripts/deploy.sh [options]

  --foreground      stay attached to this terminal (default: detach + log file)
  --dry-run         print the plan and exit without changing anything
  --rebuild         rebuild images even when the source fingerprint is unchanged
  --no-cache        build every layer from scratch (slow; ignores BuildKit cache)
  --no-build        skip the build step; only (re)start what exists
  --rollback        restore the last healthy images and exit
  --warm-models     after a healthy deploy, pre-download faster-whisper and bge-m3
  --skip-backup     do not pg_dump before starting the new containers
  --backup-always   pg_dump even when no database migration changed
  --allow-incomplete  start even if .env still has placeholders (health gate relaxed)
  --fix-env         rewrite DATABASE_URL to match POSTGRES_PASSWORD, then continue
  --sync-env        append every .env.example key that is missing from .env and exit
                    (existing values are never touched)
  --repair-docker   reinstall the docker packages if the daemon is broken
  --gpu             also apply docker-compose.gpu.yml (worker gets a GPU and
                    Whisper runs in float16; needs the NVIDIA Container Toolkit)
  --proxy-refresh   ignore a working proxy and rank scripts/proxies.txt again
  --host H          apply proxy H directly (IP or host:port), skip ranking
  --no-proxy        remove the daemon proxy config and build directly
  -h, --help        this help

Proxy credentials are optional for unauthenticated candidates. If required,
they come from PROXY_USER / PROXY_PASS (or are reused from the existing
/etc/docker/proxy.env when possible).
EOF
}

# The option loop below shifts every flag away. Keep the raw arguments so the
# detached child re-runs with the same flags (--gpu, --no-proxy, --rebuild, ...);
# without this, the child silently deploys with the defaults instead.
ORIG_ARGS=("$@")

while [ $# -gt 0 ]; do
    case "$1" in
        --foreground) FOREGROUND=1; shift ;;
        --dry-run) DRY=1; FOREGROUND=1; shift ;;
        --rebuild) REBUILD=1; shift ;;
        --no-cache) REBUILD=1; BUILD_NO_CACHE=1; shift ;;
        --no-build) NO_BUILD=1; shift ;;
        --rollback) ROLLBACK=1; shift ;;
        --warm-models) WARM=1; shift ;;
        --skip-backup) SKIP_BACKUP=1; shift ;;
        --backup-always) BACKUP_ALWAYS=1; shift ;;
        --allow-incomplete) ALLOW_INCOMPLETE=1; shift ;;
        --fix-env) FIX_ENV=1; shift ;;
        --sync-env) SYNC_ENV=1; FOREGROUND=1; shift ;;
        --repair-docker) REPAIR_DOCKER=1; shift ;;
        --gpu) GPU_FLAG=1; shift ;;
        --proxy-refresh) PROXY_REFRESH=1; shift ;;
        --host)
            [ $# -ge 2 ] || { printf '%s\n' '--host needs a value' >&2; exit 2; }
            FORCE_HOST=$2; shift 2 ;;

        --no-proxy) NO_PROXY=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) printf 'unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

# --------------------------------------------------------------------------
# single instance: a second deploy would fight over images, ports and .env.
# The lock is taken before detaching so a concurrent run fails on the
# operator's terminal instead of inside a brand-new log file, and it is held
# on fd 9, which the detached child inherits.
# --------------------------------------------------------------------------
exec 9>"$STATE_DIR/deploy.lock"
if command -v flock >/dev/null 2>&1; then
    if ! flock -n 9; then
        running=$(cat "$STATE_DIR/deploy.pid" 2>/dev/null || true)
        printf 'ERROR: another deploy is already running (pid %s, lock %s/deploy.lock)\n' \
            "${running:-unknown}" "$STATE_DIR" >&2
        printf 'inspect: ps -ef | grep deploy.sh     log: %s/deploy.log\n' "$LOG_DIR" >&2
        exit 1
    fi
else
    printf 'WARN: flock is missing; a concurrent run cannot be detected reliably\n' >&2
fi

# --------------------------------------------------------------------------
# detach: the child gets its own session and its own log file
# --------------------------------------------------------------------------
if [ -z "${DEPLOY_RUNNING:-}" ] && [ "$FOREGROUND" -eq 0 ]; then
    STAMP=$(date +%Y%m%d-%H%M%S)
    LOG="$LOG_DIR/deploy-$STAMP.log"
    ln -sfn "deploy-$STAMP.log" "$LOG_DIR/deploy.log"
    DEPLOY_RUNNING=1 DEPLOY_LOG="$LOG" setsid nohup bash "$0" "${ORIG_ARGS[@]}" >>"$LOG" 2>&1 </dev/null &
    printf 'deploy detached (pid %s)\n' "$!"
    printf 'log:    %s\n' "$LOG"
    printf 'follow: tail -f %s\n' "$LOG_DIR/deploy.log"
    exit 0
fi

if [ -n "${DEPLOY_LOG:-}" ]; then
    LOG="$DEPLOY_LOG"
else
    STAMP=$(date +%Y%m%d-%H%M%S)
    LOG="$LOG_DIR/deploy-$STAMP.log"
    ln -sfn "deploy-$STAMP.log" "$LOG_DIR/deploy.log"
    exec > >(tee -a "$LOG") 2>&1
fi

# the detached child does not inherit STAMP from the parent
: "${STAMP:=$(date +%Y%m%d-%H%M%S)}"

if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ]; then
    chown -R "$SUDO_USER":"$(id -gn "$SUDO_USER")" "$LOG_DIR" "$STATE_DIR" 2>/dev/null || true
fi

# keep the last 10 deploy logs; logs are big and the disk is shared with images
ls -1t "$LOG_DIR"/deploy-*.log 2>/dev/null | tail -n +11 | xargs -r rm -f 2>/dev/null || true

START_EPOCH=$(date +%s)
STEP_NAME="startup"
STEP_STARTED=$START_EPOCH

step() {
    local now
    now=$(date +%s)
    if [ "$STEP_NAME" != "startup" ]; then
        printf '[TIME] %s: %ss\n' "$STEP_NAME" "$((now - STEP_STARTED))"
    fi
    STEP_NAME=$1
    STEP_STARTED=$now
    printf '\n==== [%s] %s ====\n' "$(date +%H:%M:%S)" "$*"
}
say()  { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
retry() {
    local attempts=$1 delay=$2
    shift 2
    local i
    for i in $(seq 1 "$attempts"); do
        if "$@"; then return 0; fi
        [ "$i" -lt "$attempts" ] || break
        printf 'attempt %s/%s failed: %s (retrying in %ss)\n' "$i" "$attempts" "$*" "$delay"
        sleep "$delay"
        delay=$((delay * 2))
        [ "$delay" -le 10 ] || delay=10
    done
    return 1
}

mask_url() { printf '%s' "$1" | sed -E 's#(://)[^/@]+@#\1***@#'; }
avail_gb() { df -Pk / | awk 'NR==2 { printf "%d", $4 / 1048576 }'; }
used_pct() { df -P / | awk 'NR==2 { gsub("%", "", $5); print $5 }'; }
run_root() {
    if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo -n "$@"; fi
}
as_owner() {
    if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ]; then chown "$SUDO_USER":"$(id -gn "$SUDO_USER")" "$@" 2>/dev/null || true; fi
}

trap 'rc=$?; if [ "$rc" -ne 0 ]; then printf "\n[FAIL] exit %s in [%s] at line %s (%s)\nlog: %s\n" "$rc" "$STEP_NAME" "$LINENO" "$(date -Is)" "$LOG" >&2; fi' ERR
trap 'rm -f "$STATE_DIR/deploy.pid" 2>/dev/null || true; printf "\n[END] %s  (%ss)\nlog: %s\n" "$(date -Is)" "$(( $(date +%s) - START_EPOCH ))" "$LOG"' EXIT
trap 'printf "\n[STOP] interrupted\n"; exit 130' INT
trap 'printf "\n[STOP] terminated\n"; exit 143' TERM

printf '%s\n' "$$" > "$STATE_DIR/deploy.pid"

step "host"
printf 'project: %s\n' "$ROOT"
printf 'user:    %s\n' "$(id -un)"
uname -srm 2>/dev/null || true
printf 'disk:    %sG free (%s%% used)\n' "$(avail_gb)" "$(used_pct)"
git -C "$ROOT" rev-parse --short HEAD 2>/dev/null | sed 's/^/commit:  /' || true

# ==========================================================================
# .env helpers (values are never printed)
# ==========================================================================
env_get() {
    [ -f .env ] || return 0
    local key=$1 line val
    line=$(grep -m1 "^[[:space:]]*${key}=" .env 2>/dev/null || true)
    [ -n "$line" ] || return 0
    val=${line#*=}
    val=${val%$'\r'}
    val=${val#\"}; val=${val%\"}
    val=${val#\'}; val=${val%\'}
    printf '%s' "$val"
}

env_set() {
    local key=$1 val=$2 tmp
    tmp=$(mktemp)
    K="$key" V="$val" awk '
        BEGIN { k=ENVIRON["K"]; v=ENVIRON["V"]; done=0 }
        index($0, k "=") == 1 { if (!done) { print k "=" v; done=1 } next }
        { print }
        END { if (!done) print k "=" v }
    ' .env > "$tmp"
    mv "$tmp" .env
    chmod 600 .env
    as_owner .env
}

# Optional GPU stack: COMPOSE_FILE is read by every `docker compose` call, so
# the override applies without touching the 30+ compose invocations below.
if [ "$GPU_FLAG" = "1" ] || [ "$(env_get GPU)" = "1" ]; then
    [ -f docker-compose.gpu.yml ] || die "--gpu requested but docker-compose.gpu.yml is missing"
    export COMPOSE_FILE="docker-compose.yml:docker-compose.gpu.yml"
    export WITH_CUDA=1
    GPU_ENABLED=1
    say "gpu: worker gets one GPU and Whisper runs as cuda/float16 (docker-compose.gpu.yml)"
else
    GPU_ENABLED=0
fi

is_placeholder() {
    local v=$1
    [ -z "$v" ] && return 0
    case "${v^^}" in YOUR_*|CHANGE_*|CHANGE_TO_*|CHANGEME*) return 0 ;; esac
    return 1
}

random_secret() {
    if have openssl; then
        openssl rand -hex 32
    elif have python3; then
        python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
    else
        od -An -tx1 -N32 /dev/urandom | tr -d ' \n'
    fi
}

# .env is created from .env.example once and then never updated, so a key added
# to the template later (MINIO_IMAGE, ADMIN_*, API_BIND_ADDRESS, ...) is silently
# absent on an existing server and the code falls back to its own default. Append
# whatever is missing; values already in .env are never touched.
sync_env_keys() {
    local line key added="" empty=""
    [ -f .env.example ] || return 0
    touch .env
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in ''|'#'*|'[TEMPLATE]') continue ;; esac
        key=${line%%=*}
        case "$key" in ''|*[!A-Za-z0-9_]*) continue ;; esac
        grep -q "^${key}=" .env 2>/dev/null && continue
        printf '%s\n' "$line" >> .env
        added="$added $key"
        [ "${line#*=}" = "" ] && empty="$empty $key"
    done < .env.example
    if [ -z "$added" ]; then
        say ".env already carries every key from .env.example"
        return 0
    fi
    chmod 600 .env
    as_owner .env
    say "added missing keys from .env.example:$added"
    if [ -n "$empty" ]; then
        warn "these still need a real value:$empty"
    fi
}

init_env() {
    step "environment file"
    if [ -f .env ]; then
        if grep -q $'\r' .env 2>/dev/null; then
            cp .env "$STATE_DIR/env-backup-$STAMP"
            sed -i 's/\r$//' .env
            say "normalized CRLF line endings (backup: $STATE_DIR/env-backup-$STAMP)"
        fi
        say ".env exists; checked, not overwritten"
        sync_env_keys
        local admins updated=0 required
        admins=$(env_get ADMIN_USER_IDS)
        for required in 1040785496 1686246152; do
            case ",$admins," in
                *",$required,"*) ;;
                *) admins="${admins:+$admins,}$required"; updated=1 ;;
            esac
        done
        if [ "$updated" -eq 1 ]; then
            env_set ADMIN_USER_IDS "$admins"
            say "ensured configured bot administrators are present in .env"
        fi
        return
    fi

    [ -f .env.example ] || die ".env is missing and .env.example does not exist"
    grep -v '^\[TEMPLATE\]$' .env.example > .env
    chmod 600 .env
    say "created .env from .env.example"

    local pw
    pw=$(random_secret | cut -c1-32)
    env_set POSTGRES_PASSWORD "$pw"
    if have python3; then
        env_set DATABASE_URL "$(python3 - "$pw" <<'PY'
import sys, urllib.parse as u
print("postgresql+psycopg://ivan:{}@postgres:5432/ivan".format(u.quote(sys.argv[1], safe="")))
PY
)"
    fi
    if [ -z "$(env_get ADMIN_USER_IDS)" ]; then
        env_set ADMIN_USER_IDS "1040785496,1686246152"
    fi
    env_set STORAGE_BACKEND local
    say "generated POSTGRES_PASSWORD; bot administrators configured; storage backend set to local"
}

validate_env() {
    step "validating .env"
    local missing="" key val
    for key in POSTGRES_PASSWORD DATABASE_URL BALE_TOKEN BALE_API_BASE \
               OPENAI_BASE_URL OPENAI_MODEL OPENAI_API_KEY \
               ADMIN_USER_IDS STORAGE_BACKEND; do
        val=$(env_get "$key")
        if is_placeholder "$val"; then missing="$missing $key"; fi
    done

    if [ -n "$missing" ] && [ "$ROLLBACK" -eq 0 ]; then
        printf 'missing or placeholder values in .env:%s\n' "$missing"
        printf 'fill them in, then rerun. (health would return 503 otherwise)\n'
        if [ "$ALLOW_INCOMPLETE" -eq 0 ]; then
            die "incomplete .env; pass --allow-incomplete only if you know the stack may start degraded"
        fi
        warn "continuing with an incomplete .env (--allow-incomplete)"
    fi

    local admins
    admins=$(env_get ADMIN_USER_IDS)
    if [ -n "$admins" ] && ! printf '%s' "$admins" | grep -Eq '^[0-9]+(,[0-9]+)*$'; then
        die "ADMIN_USER_IDS must be comma-separated numeric Bale user IDs"
    fi

    # DATABASE_URL must carry the same password the postgres volume was created with.
    if have python3 && ! is_placeholder "$(env_get DATABASE_URL)" && ! is_placeholder "$(env_get POSTGRES_PASSWORD)"; then
        local dburl pw
        dburl=$(env_get DATABASE_URL)
        pw=$(env_get POSTGRES_PASSWORD)
        if ! python3 - "$dburl" "$pw" <<'PY'
import sys, urllib.parse as u
parts = u.urlsplit(sys.argv[1])
sys.exit(0 if parts.password is not None and u.unquote(parts.password) == sys.argv[2] else 1)
PY
        then
            if [ "$FIX_ENV" -eq 1 ]; then
                cp .env "$STATE_DIR/env-backup-$STAMP"
                env_set DATABASE_URL "$(python3 - "$pw" <<'PY'
import sys, urllib.parse as u
print("postgresql+psycopg://ivan:{}@postgres:5432/ivan".format(u.quote(sys.argv[1], safe="")))
PY
)"
                say "rewrote DATABASE_URL from POSTGRES_PASSWORD (backup: $STATE_DIR/env-backup-$STAMP)"
            else
                die "DATABASE_URL password != POSTGRES_PASSWORD (rerun with --fix-env to rewrite it)"
            fi
        fi
    fi

    if [ "$(env_get STORAGE_BACKEND)" = "minio" ]; then
        for key in MINIO_ACCESS_KEY MINIO_SECRET_KEY; do
            if is_placeholder "$(env_get "$key")"; then
                die "$key is required when STORAGE_BACKEND=minio (or set STORAGE_BACKEND=local)"
            fi
        done
    fi

    mkdir -p var/audio var/datasets var/logs
    say ".env looks usable"
}

# ==========================================================================
# docker + compose
# ==========================================================================
install_docker() {
    step "installing docker (missing)"
    have apt-get || die "docker is missing and apt-get is unavailable; install Docker Engine manually"
    run_root apt-get update || warn "apt-get update failed; continuing with the current package lists"
    run_root apt-get install -y ca-certificates curl gnupg || die "cannot install docker prerequisites"

    # official repository first; distro packages only as a fallback
    if [ -r /etc/os-release ]; then
        . /etc/os-release
        local id=${ID:-ubuntu} codename=${VERSION_CODENAME:-}
        if [ -n "$codename" ]; then
            run_root install -m 0755 -d /etc/apt/keyrings
            if curl -fsSL --max-time 60 "https://download.docker.com/linux/$id/gpg" \
                | run_root tee /etc/apt/keyrings/docker.asc >/dev/null 2>&1; then
                run_root chmod a+r /etc/apt/keyrings/docker.asc
                printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/%s %s stable\n' \
                    "$(dpkg --print-architecture)" "$id" "$codename" \
                    | run_root tee /etc/apt/sources.list.d/docker.list >/dev/null
                run_root apt-get update || true
                run_root apt-get install -y docker-ce docker-ce-cli containerd.io \
                    docker-buildx-plugin docker-compose-plugin || true
            fi
        fi
    fi

    if ! have docker; then
        warn "official repo install failed; falling back to distro packages"
        run_root apt-get install -y docker.io docker-compose-v2 || true
    fi
    if ! have docker; then
        run_root apt-get install -y docker.io || die "could not install docker"
    fi

    run_root systemctl enable --now docker || true
    if [ -n "${SUDO_USER:-}" ] && [ "$(id -u)" -eq 0 ]; then
        run_root usermod -aG docker "$SUDO_USER" || true
        say "added $SUDO_USER to the docker group (log out/in to use docker without sudo)"
    fi
    retry 15 2 docker info >/dev/null || die "docker installed but the daemon does not answer"
}

ensure_docker() {
    step "docker runtime"
    if have docker && docker info >/dev/null 2>&1; then
        say "docker $(docker --version | awk '{print $3}' | tr -d ,) is running"
    elif have docker; then
        warn "docker binary exists but the daemon is not reachable; trying to start it"
        run_root systemctl enable --now docker >/dev/null 2>&1 || true
        if ! retry 10 2 docker info >/dev/null; then
            if [ "$REPAIR_DOCKER" -eq 1 ]; then
                warn "reinstalling the docker packages (--repair-docker)"
                run_root apt-get install -y --reinstall docker-ce docker-ce-cli containerd.io \
                    docker-buildx-plugin docker-compose-plugin || \
                    run_root apt-get install -y --reinstall docker.io || true
                run_root systemctl restart docker || true
                retry 15 2 docker info >/dev/null || die "docker daemon still not reachable; see journalctl -u docker"
            else
                run_root systemctl status docker --no-pager -n 20 2>/dev/null || true
                die "docker daemon is down (rerun with --repair-docker to reinstall the packages)"
            fi
        fi
    else
        install_docker
    fi

    if ! docker compose version >/dev/null 2>&1; then
        step "installing the docker compose plugin"
        run_root apt-get update >/dev/null 2>&1 || true
        run_root apt-get install -y docker-compose-plugin 2>/dev/null || \
            run_root apt-get install -y docker-compose-v2 2>/dev/null || true
        docker compose version >/dev/null 2>&1 || die "docker compose plugin is missing; install docker-compose-plugin"
    fi
    say "compose $(docker compose version | awk '{print $NF}')"

    if [ "$(id -u)" -ne 0 ] && ! sudo -n true 2>/dev/null; then
        die "root is required for /etc/docker and systemctl; run: sudo bash scripts/deploy.sh"
    fi
}

# ==========================================================================
# proxy
# ==========================================================================
AUTH_URL='https://auth.docker.io/token?service=registry.docker.io&scope=repository:pgvector/pgvector:pull'
PROXY_ENV=/etc/docker/proxy.env
PROXY_CONF=/etc/systemd/system/docker.service.d/http-proxy.conf
NO_PROXY_LIST=${PROXY_NO_PROXY:-"localhost,127.0.0.1,::1,postgres,redis,minio,tapi.bale.ai,bale.ai,193.93.169.247,docker.arvancloud.ir,docker.iranserver.com,mirror2.chabokan.net,docker.mobinhost.com,mirror-docker.runflare.com,docker-mirror.liara.ir,mirrors.pardisco.co,mirror.arvancloud.ir,mirror-pypi.runflare.com,pypi.iranserver.com,package-mirror.liara.ir,pypi.devneeds.ir,pypi.chrepo.ir"}

daemon_proxy_url() {
    [ -r "$PROXY_ENV" ] || return 0
    sed -n 's/^HTTP_PROXY=//p' "$PROXY_ENV" | head -1
}

env_proxy_url() {
    [ -f .env ] || return 0
    sed -n 's/^HTTP_PROXY=//p' .env | head -1
}

probe_proxy() {
    local url=$1 code
    have curl || return 2
    code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 12 -x "$url" "$AUTH_URL" 2>/dev/null || true)
    [ "$code" = "200" ] || return 1
    code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 12 -x "$url" 'https://registry-1.docker.io/v2/' 2>/dev/null || true)
    [ "$code" = "401" ] || [ "$code" = "200" ]
}

probe_direct() {
    have curl || return 1
    local code
    code=$(curl -sS -o /dev/null -w '%{http_code}' --noproxy '*' --max-time 12 \
        "$AUTH_URL" 2>/dev/null || true)
    [ "$code" = "200" ] || return 1
    code=$(curl -sS -o /dev/null -w '%{http_code}' --noproxy '*' --max-time 12 \
        'https://registry-1.docker.io/v2/' 2>/dev/null || true)
    [ "$code" = "401" ] || [ "$code" = "200" ]
}

# --------------------------------------------------------------------------
# Iranian Docker Hub mirrors
# --------------------------------------------------------------------------
# Probe these from the server every deploy because availability differs by host.
IRANIAN_DOCKER_MIRRORS=${DOCKER_MIRRORS:-"https://docker.arvancloud.ir https://docker.iranserver.com https://mirror2.chabokan.net https://docker.mobinhost.com https://mirror-docker.runflare.com https://docker-mirror.liara.ir https://mirrors.pardisco.co"}
DOCKER_MIRROR_STATE="$STATE_DIR/docker-mirrors-managed.json"
DOCKER_RESTART_PENDING=0
USING_IRANIAN_MIRRORS=0
PROXY_PULL_FALLBACK_ATTEMPTED=0
PACKAGE_MIRROR_FAILED=0
FORCE_PROXY_TRANSPORT=0
MIRROR_LIST=()

dockerhub_ref() {
    local image=$1 registry
    image=${image%%@*}
    case "$image" in
        docker.io/*) image=${image#docker.io/} ;;
        index.docker.io/*) image=${image#index.docker.io/} ;;
    esac
    case "$image" in
        */*)
            registry=${image%%/*}
            case "$registry" in *.*|*:*|localhost) return 1 ;; esac
            printf '%s' "$image"
            ;;
        *) printf 'library/%s' "$image" ;;
    esac
}

probe_registry_mirrors() {
    local tmpdir mirror i out code elapsed_ms
    local minio_ref
    local -a candidates=() required_images=(
        'library/python:3.11-slim'
        'pgvector/pgvector:pg16'
        'library/redis:7-alpine'
    )
    if [[ " ${SERVICES[*]} " =~ " minio " ]]; then
        minio_ref=$(dockerhub_ref "$MINIO_IMAGE" || true)
        if [ -n "$minio_ref" ]; then
            required_images+=("$minio_ref")
        else
            say "MinIO image is outside Docker Hub; it will be pulled from its configured registry"
        fi
    fi
    read -r -a candidates <<< "$IRANIAN_DOCKER_MIRRORS"
    [ "${#candidates[@]}" -gt 0 ] || return 1
    tmpdir=$(mktemp -d) || return 1
    i=0
    for mirror in "${candidates[@]}"; do
        mirror=${mirror%/}
        case "$mirror" in https://*) ;; *) warn "ignoring non-HTTPS Docker mirror: $mirror"; continue ;; esac
        (
            start=$(date +%s%3N)
            code=200
            for image in "${required_images[@]}"; do
                out=$(curl -sS -o /dev/null -w '%{http_code}' \
                    --noproxy '*' --connect-timeout 3 --max-time 8 \
                    -H 'Accept: application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json' \
                    "$mirror/v2/${image%:*}/manifests/${image##*:}" 2>/dev/null || true)
                if [ "$out" != "200" ]; then code=${out:-000}; break; fi
            done
            if [ "$code" = "200" ]; then
                elapsed_ms=$(( $(date +%s%3N) - start ))
                printf '%d|%s\n' "$elapsed_ms" "$mirror" > "$tmpdir/$i"
            else
                printf '%s|%s\n' "$code" "$mirror" > "$tmpdir/fail-$i"
            fi
        ) &
        i=$((i + 1))
    done
    wait || true
    MIRROR_LIST=()
    if compgen -G "$tmpdir/[0-9]*" >/dev/null; then
        while IFS='|' read -r elapsed_ms mirror; do
            [ -n "$mirror" ] || continue
            MIRROR_LIST+=("$mirror")
            say "Docker mirror serves all required image manifests: $(mask_url "$mirror") ($elapsed_ms ms)"
        done < <(sort -t'|' -k1,1n "$tmpdir"/[0-9]* 2>/dev/null)
    fi
    local fail_file
    for fail_file in "$tmpdir"/fail-*; do
        [ -f "$fail_file" ] || continue
        while IFS='|' read -r code mirror; do
            [ -n "$mirror" ] && say "Docker mirror unavailable for required image manifests: $(mask_url "$mirror") (HTTP ${code:-000})"
        done < "$fail_file"
    done
    rm -rf "$tmpdir"
    [ "${#MIRROR_LIST[@]}" -gt 0 ]
}

apply_registry_mirrors() {
    local staged changed
    staged=$(mktemp) || die "cannot create temporary Docker mirror config"
    printf '%s\n' "${MIRROR_LIST[@]}" > "$staged"
    if ! changed=$(run_root python3 - "$staged" "$DOCKER_MIRROR_STATE" <<'PY'
import json, os, shutil, stat, subprocess, sys, tempfile

config_path = "/etc/docker/daemon.json"
candidate_path, state_path = sys.argv[1:]
with open(candidate_path, encoding="utf-8") as f:
    candidates = [line.strip().rstrip("/") for line in f if line.strip()]

def normalized(items):
    result, seen = [], set()
    for item in items:
        item = str(item).strip().rstrip("/")
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result

try:
    with open(config_path, encoding="utf-8") as f:
        config = json.load(f)
except FileNotFoundError:
    config = {}
except Exception as e:
    raise SystemExit(f"invalid {config_path}; refusing to overwrite it: {e}")
if not isinstance(config, dict):
    raise SystemExit(f"{config_path} must contain a JSON object")

try:
    with open(state_path, encoding="utf-8") as f:
        previously_managed = normalized(json.load(f))
except (FileNotFoundError, ValueError, TypeError):
    previously_managed = []

configured_mirrors = config.get("registry-mirrors", [])
if not isinstance(configured_mirrors, list):
    raise SystemExit(f"registry-mirrors in {config_path} must be a JSON array")
old = normalized(configured_mirrors)
manual = [m for m in old if m not in previously_managed]
merged = normalized(candidates + manual)
changed = old != merged
config["registry-mirrors"] = merged

if changed:
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    if os.path.exists(config_path) and not os.path.exists(config_path + ".before-iran-mirrors"):
        shutil.copy2(config_path, config_path + ".before-iran-mirrors")
    fd, temp_path = tempfile.mkstemp(prefix="daemon.json.", dir=os.path.dirname(config_path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
            f.write("\n")
        mode = stat.S_IMODE(os.stat(config_path).st_mode) if os.path.exists(config_path) else 0o644
        os.chmod(temp_path, mode)
        if shutil.which("dockerd"):
            help_result = subprocess.run(["dockerd", "--help"], capture_output=True, text=True)
            help_text = help_result.stdout + help_result.stderr
            if "--validate" in help_text:
                check = subprocess.run(["dockerd", "--validate", "--config-file", temp_path], capture_output=True, text=True)
                if check.returncode:
                    raise SystemExit("dockerd rejected the proposed mirror config: " + (check.stderr.strip() or check.stdout.strip()))
        os.replace(temp_path, config_path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)

fd, temp_state = tempfile.mkstemp(prefix="docker-mirrors.", dir=os.path.dirname(state_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(candidates, f, indent=2)
        f.write("\n")
    os.chmod(temp_state, 0o600)
    os.replace(temp_state, state_path)
finally:
    if os.path.exists(temp_state):
        os.unlink(temp_state)

print("changed" if changed else "unchanged")
PY
    ); then
        rm -f "$staged"
        die "could not update /etc/docker/daemon.json with the validated mirrors"
    fi
    rm -f "$staged"
    if [ "$changed" = "changed" ]; then
        DOCKER_RESTART_PENDING=1
        say "registered validated mirrors in /etc/docker/daemon.json"
    fi
}

reload_docker_if_pending() {
    local first_mirror=${MIRROR_LIST[0]:-}
    [ "$DOCKER_RESTART_PENDING" -eq 1 ] || return 0
    # Docker supports reloading registry-mirrors on SIGHUP; keep running
    # containers up instead of restarting the daemon during a code deploy.
    if run_root systemctl kill --kill-whom=main --signal=HUP docker >/dev/null 2>&1; then
        if retry 10 1 docker info >/dev/null && \
           { [ -z "$first_mirror" ] || docker info 2>/dev/null | grep -Fq "$first_mirror"; }; then
            DOCKER_RESTART_PENDING=0
            say "Docker reloaded registry mirrors without restarting containers"
            return 0
        fi
        warn "Docker did not answer after SIGHUP; restarting the daemon"
    fi
    run_root systemctl restart docker || die "Docker failed to restart with the registry mirror config; see journalctl -u docker"
    retry 15 2 docker info >/dev/null || die "Docker did not come back after enabling registry mirrors"
    DOCKER_RESTART_PENDING=0
}

select_package_mirrors() {
    step "APT and PyPI mirrors"
    local base main security status codename index elapsed_ms out i apt_ok
    local apt_roots pypi_candidates saved_apt saved_security saved_pip requested_pip state_tmp
    local candidate torch_source=''
    local -a indexes=() configured_indexes=() torch_rejected=()

    saved_apt=$(sed -n '1p' "$STATE_DIR/package-mirrors" 2>/dev/null || true)
    saved_security=$(sed -n '2p' "$STATE_DIR/package-mirrors" 2>/dev/null || true)
    saved_pip=$(sed -n '3p' "$STATE_DIR/package-mirrors" 2>/dev/null || true)
    saved_torch=$(sed -n '4p' "$STATE_DIR/package-mirrors" 2>/dev/null || true)
    saved_torch_links=$(sed -n '5p' "$STATE_DIR/package-mirrors" 2>/dev/null || true)
    requested_pip=${PIP_INDEX_URL:-$(env_get PIP_INDEX_URL)}
    APT_MIRROR=${APT_MIRROR:-http://deb.debian.org/debian}
    APT_SECURITY_MIRROR=${APT_SECURITY_MIRROR:-http://deb.debian.org/debian-security}
    PIP_INDEX_URL=${PIP_INDEX_URL:-https://pypi.org/simple}
    # torch must come from a CPU wheel source: the plain PyPI wheel pulls in
    # ~1.2GB of CUDA 13 wheels this image never uses, and one stalled nvidia-*
    # download kills the whole build. TORCH_INDEX_URL is a PEP 503 index,
    # TORCH_FIND_LINKS a flat wheel directory; the probes below pick whichever
    # answers and pass it to the build as a docker build arg.
    TORCH_INDEX_URL=${TORCH_INDEX_URL-$(env_get TORCH_INDEX_URL)}
    TORCH_FIND_LINKS=${TORCH_FIND_LINKS-$(env_get TORCH_FIND_LINKS)}
    ALLOW_CUDA_TORCH=${ALLOW_CUDA_TORCH-$(env_get ALLOW_CUDA_TORCH)}

    # Debian slim publishes its codename through os-release. Check signed
    # repository metadata paths before passing an Iranian apt mirror to build.
    codename=$(docker run --rm --entrypoint sh python:3.11-slim -c '. /etc/os-release; printf "%s" "${VERSION_CODENAME:-}"' 2>/dev/null || true)
    apt_roots=${APT_MIRRORS:-"http://mirror.arvancloud.ir"}
    apt_ok=0
    if [ -n "$codename" ]; then
        if [ -n "$saved_apt" ] && [ -n "$saved_security" ]; then
            status=$(curl -sS -o /dev/null -w '%{http_code}' -L --noproxy '*' --connect-timeout 2 --max-time 5 \
                "$saved_apt/dists/$codename/InRelease" 2>/dev/null || true)
            if [ "$status" = "200" ]; then
                status=$(curl -sS -o /dev/null -w '%{http_code}' -L --noproxy '*' --connect-timeout 2 --max-time 5 \
                    "$saved_apt/dists/$codename-updates/InRelease" 2>/dev/null || true)
            fi
            if [ "$status" = "200" ]; then
                status=$(curl -sS -o /dev/null -w '%{http_code}' -L --noproxy '*' --connect-timeout 2 --max-time 5 \
                    "$saved_security/dists/$codename-security/InRelease" 2>/dev/null || true)
            fi
            if [ "$status" = "200" ]; then
                APT_MIRROR=$saved_apt
                APT_SECURITY_MIRROR=$saved_security
                apt_ok=1
                say "reusing the previously validated APT mirror: $(mask_url "$saved_apt")"
            else
                say "saved APT mirror is unavailable; probing alternatives"
            fi
        fi
        if [ "$apt_ok" -eq 0 ]; then
        for base in $apt_roots; do
            base=${base%/}
            case "$base" in http://*|https://*) ;; *) warn "ignoring invalid APT mirror root: $base"; continue ;; esac
            main="$base/debian"
            security="$base/debian-security"
            status=$(curl -sS -o /dev/null -w '%{http_code}' -L --noproxy '*' --connect-timeout 2 --max-time 5 \
                "$main/dists/$codename/InRelease" 2>/dev/null || true)
            [ "$status" = "200" ] || continue
            status=$(curl -sS -o /dev/null -w '%{http_code}' -L --noproxy '*' --connect-timeout 2 --max-time 5 \
                "$main/dists/$codename-updates/InRelease" 2>/dev/null || true)
            [ "$status" = "200" ] || continue
            status=$(curl -sS -o /dev/null -w '%{http_code}' -L --noproxy '*' --connect-timeout 2 --max-time 5 \
                "$security/dists/$codename-security/InRelease" 2>/dev/null || true)
            if [ "$status" = "200" ]; then
                APT_MIRROR=$main
                APT_SECURITY_MIRROR=$security
                apt_ok=1
                say "APT mirror serves signed $codename, updates, and security metadata: $(mask_url "$base")"
                break
            fi
        done
        fi
        if [ "$apt_ok" -eq 0 ]; then
            status=$(curl -sS -o /dev/null -w '%{http_code}' -L --noproxy '*' --connect-timeout 2 --max-time 5 \
                "https://deb.debian.org/debian/dists/$codename/InRelease" 2>/dev/null || true)
            [ "$status" = "200" ] || apt_ok=2
            status=$(curl -sS -o /dev/null -w '%{http_code}' -L --noproxy '*' --connect-timeout 2 --max-time 5 \
                "https://deb.debian.org/debian/dists/$codename-updates/InRelease" 2>/dev/null || true)
            [ "$status" = "200" ] || apt_ok=2
            status=$(curl -sS -o /dev/null -w '%{http_code}' -L --noproxy '*' --connect-timeout 2 --max-time 5 \
                "https://deb.debian.org/debian-security/dists/$codename-security/InRelease" 2>/dev/null || true)
            if [ "$status" = "200" ] && [ "$apt_ok" -eq 0 ]; then
                APT_MIRROR=https://deb.debian.org/debian
                APT_SECURITY_MIRROR=https://deb.debian.org/debian-security
                say "official APT repositories are reachable directly; keeping them"
            else
                apt_ok=2
                PACKAGE_MIRROR_FAILED=1
                warn "Iranian and official APT repositories are not fully reachable; deployment will try proxy fallback"
            fi
        fi
    else
        warn "could not identify the Python base image Debian release; keeping official APT sources"
    fi
    export APT_MIRROR APT_SECURITY_MIRROR

    # Probe packages whose metadata access blocked the last production build.
    # torch is not probed here: it has its own wheel sources, checked below.
    pypi_candidates=${PIP_MIRRORS:-"https://mirror-pypi.runflare.com/simple https://mirror2.chabokan.net/pypi/simple https://pypi.iranserver.com/repository/pypi/simple https://package-mirror.liara.ir/repository/pypi/simple https://pypi.devneeds.ir/simple https://pypi.chrepo.ir/simple"}
    if [ -n "${PIP_INDEX_URL:-}" ]; then indexes+=("${PIP_INDEX_URL%/}"); fi
    read -r -a configured_indexes <<< "$pypi_candidates"
    indexes+=("${configured_indexes[@]}")
    local pypi_tmpdir best_index="" best_elapsed=999999 fail_file
    # every mirror that passed the probe, fastest first; rotate_pypi_index uses
    # this list when a build fails on one mirror
    PYPI_VALIDATED=()
    probe_pypi_index() {
        local index=$1 package out status start
        PIP_PROBE_REASON="unknown package"
        start=$(date +%s%3N)
        for package in tokenizers faster-whisper sentence-transformers; do
            out=$(curl -sS -o /dev/null -w '%{http_code}' --noproxy '*' --connect-timeout 2 --max-time 6 \
                "$index/$package/" 2>/dev/null || true)
            status=${out:-000}
            if [ "$status" != "200" ]; then
                PIP_PROBE_REASON="$package HTTP $status"
                return 1
            fi
        done
        PIP_PROBE_MS=$(( $(date +%s%3N) - start ))
    }
    # Keep the selected index stable so a mirror-speed fluctuation does not
    # invalidate the pip-install layer on every deployment.
    for index in "$requested_pip" "$saved_pip"; do
        [ -n "$index" ] || continue
        index=${index%/}
        case "$index" in https://*) ;; *) continue ;; esac
        if probe_pypi_index "$index"; then
            best_index=$index
            best_elapsed=$PIP_PROBE_MS
            PYPI_VALIDATED+=("$index")
            say "reusing validated PyPI index for tokenizers, faster-whisper, and sentence-transformers: $(mask_url "$best_index")"
            break
        fi
    done
    if [ -z "$best_index" ]; then
        pypi_tmpdir=$(mktemp -d) || die "cannot create temporary PyPI mirror probe directory"
        i=0
        for index in "${indexes[@]}"; do
            index=${index%/}
            case "$index" in https://*) ;; *) continue ;; esac
            (
                if probe_pypi_index "$index"; then
                    printf '%s|%s\n' "$PIP_PROBE_MS" "$index" > "$pypi_tmpdir/$i"
                else
                    printf '%s|%s\n' "$PIP_PROBE_REASON" "$index" > "$pypi_tmpdir/fail-$i"
                fi
            ) &
            i=$((i + 1))
        done
        wait || true
        if compgen -G "$pypi_tmpdir/[0-9]*" >/dev/null; then
            while IFS='|' read -r elapsed_ms index; do
                [ -n "$index" ] || continue
                # Keep every mirror that answered the probe: a single 5xx file on
                # the fastest one must not fail the whole build.
                PYPI_VALIDATED+=("$index")
                if [ "$elapsed_ms" -lt "$best_elapsed" ]; then
                    best_elapsed=$elapsed_ms
                    best_index=$index
                fi
            done < <(sort -t'|' -k1,1n "$pypi_tmpdir"/[0-9]* 2>/dev/null)
        fi
        for fail_file in "$pypi_tmpdir"/fail-*; do
            [ -f "$fail_file" ] || continue
            while IFS='|' read -r status index; do
                [ -n "$index" ] && say "PyPI mirror failed package metadata probe: $(mask_url "$index") (${status:-unknown})"
            done < "$fail_file"
        done
        rm -rf "$pypi_tmpdir"
    fi
    if [ -n "$best_index" ]; then
        PIP_INDEX_URL=$best_index
        say "selected PyPI mirror: $(mask_url "$PIP_INDEX_URL") (metadata probe ${best_elapsed} ms)"
    else
        PIP_INDEX_URL=https://pypi.org/simple
        PACKAGE_MIRROR_FAILED=1
        warn "no PyPI mirror passed the package probe; using the official index"
    fi
    export PIP_INDEX_URL

    # torch's wheel source is the difference between a ~400MB layer and a
    # ~2GB one, so probe every candidate and hand the build the first that
    # actually serves a torch wheel. download.pytorch.org is filtered from this
    # host, so the list continues with mirrors that carry the same index.
    torch_index_reachable() {
        local body
        body=$(curl -sS --noproxy '*' --connect-timeout 3 --max-time 10 "${1%/}/torch/" 2>/dev/null || true)
        printf '%s' "$body" | grep -Eq 'torch-[0-9][^"<> ]*cp3'
    }
    torch_links_reachable() {
        local body
        body=$(curl -sS --noproxy '*' --connect-timeout 3 --max-time 10 "${1%/}/" 2>/dev/null || true)
        printf '%s' "$body" | grep -Eq 'torch-[0-9][^"<> ]*cp3'
    }
    torch_source=''
    TORCH_INDEXES=${TORCH_INDEXES:-"https://download.pytorch.org/whl/cpu https://mirror.nju.edu.cn/pytorch/whl/cpu"}
    TORCH_LINKS=${TORCH_LINKS:-"https://mirrors.aliyun.com/pytorch-wheels/cpu https://mirror.sjtu.edu.cn/pytorch-wheels/cpu"}
    for candidate in "$TORCH_INDEX_URL" "$saved_torch" $TORCH_INDEXES; do
        [ -n "$candidate" ] || continue
        candidate=${candidate%/}
        case "$candidate" in http://*|https://*) ;; *) warn "ignoring invalid torch index: $candidate"; continue ;; esac
        if torch_index_reachable "$candidate"; then
            TORCH_INDEX_URL=$candidate
            torch_source=index
            break
        fi
        torch_rejected+=("$candidate")
    done
    if [ -z "$torch_source" ]; then
        for candidate in "$TORCH_FIND_LINKS" "$saved_torch_links" $TORCH_LINKS; do
            [ -n "$candidate" ] || continue
            candidate=${candidate%/}
            case "$candidate" in http://*|https://*) ;; *) warn "ignoring invalid torch wheel directory: $candidate"; continue ;; esac
            if torch_links_reachable "$candidate"; then
                TORCH_FIND_LINKS=$candidate
                torch_source=links
                break
            fi
            torch_rejected+=("$candidate")
        done
    fi
    for candidate in ${torch_rejected[@]+"${torch_rejected[@]}"}; do
        say "torch wheel source unreachable: $(mask_url "$candidate")"
    done
    case "$torch_source" in
        index)
            TORCH_FIND_LINKS=''
            say "torch CPU wheels: $(mask_url "$TORCH_INDEX_URL") (PEP 503 index)"
            ;;
        links)
            TORCH_INDEX_URL=''
            say "torch CPU wheels: $(mask_url "$TORCH_FIND_LINKS") (wheel directory)"
            ;;
        *)
            if [ "$ALLOW_CUDA_TORCH" = "1" ]; then
                TORCH_INDEX_URL=''
                TORCH_FIND_LINKS=''
                warn "no torch CPU wheel source answered; torch will come from $PIP_INDEX_URL with ~1.2GB of CUDA wheels (ALLOW_CUDA_TORCH=1)"
            else
                TORCH_INDEX_URL=${TORCH_INDEX_URL:-https://download.pytorch.org/whl/cpu}
                TORCH_FIND_LINKS=''
                warn "no torch CPU wheel source answered; the build stops at the torch layer unless TORCH_INDEX_URL/TORCH_FIND_LINKS point at a reachable mirror, or ALLOW_CUDA_TORCH=1 accepts the CUDA download"
            fi
            ;;
    esac
    export TORCH_INDEX_URL TORCH_FIND_LINKS ALLOW_CUDA_TORCH

    if [ "$apt_ok" -ne 2 ] && [ -n "$best_index" ]; then
        state_tmp=$(mktemp "$STATE_DIR/package-mirrors.XXXXXX") || die "cannot save package mirror selection"
        printf '%s\n%s\n%s\n%s\n%s\n' "$APT_MIRROR" "$APT_SECURITY_MIRROR" "$PIP_INDEX_URL" "$TORCH_INDEX_URL" "$TORCH_FIND_LINKS" > "$state_tmp"
        chmod 600 "$state_tmp"
        mv -f "$state_tmp" "$STATE_DIR/package-mirrors"
        as_owner "$STATE_DIR/package-mirrors"
        say "saved validated package mirrors so dependency cache keys stay stable"
    fi

    if [ "$PACKAGE_MIRROR_FAILED" -eq 1 ] && [ "$NO_PROXY" -eq 0 ] && [ -z "$(daemon_proxy_url)" ]; then
        say "package indexes are unreachable without a proxy; selecting a proxy fallback before build"
        FORCE_PROXY_TRANSPORT=1
        ensure_proxy
        FORCE_PROXY_TRANSPORT=0
    fi
}

# A build can still fail on one package: Iranian mirrors answer 5xx for
# individual files (e.g. regex) even when the probe passed. Before each retry,
# point pip at the next validated mirror, then at the official index, so the
# retry is not a byte-for-byte repeat of the failure.
rotate_pypi_index() {
    local index
    for index in ${PYPI_VALIDATED[@]+"${PYPI_VALIDATED[@]}"} https://pypi.org/simple; do
        index=${index%/}
        [ "$index" = "${PIP_INDEX_URL:-}" ] && continue
        PIP_INDEX_URL=$index
        export PIP_INDEX_URL
        say "next build attempt uses PyPI index: $(mask_url "$PIP_INDEX_URL")"
        return 0
    done
    return 1
}

remove_proxy_config() {
    local removed=0 f
    for f in "$PROXY_CONF" /etc/systemd/system/docker.service.d/*proxy*.conf; do
        [ -e "$f" ] || continue
        run_root rm -f "$f" && removed=1
    done
    [ -e "$PROXY_ENV" ] && { run_root rm -f "$PROXY_ENV"; removed=1; }
    if [ "$removed" -eq 1 ]; then
        run_root systemctl daemon-reload
        run_root systemctl restart docker
        retry 15 2 docker info >/dev/null || die "docker did not come back after removing the proxy"
        DOCKER_RESTART_PENDING=0
        say "removed the daemon proxy configuration"
    fi
}

apply_proxy_url() {
    local url=$1
    run_root install -d -m 0755 /etc/docker /etc/systemd/system/docker.service.d
    printf 'HTTP_PROXY=%s\nHTTPS_PROXY=%s\nNO_PROXY=%s\n' "$url" "$url" "$NO_PROXY_LIST" \
        | run_root tee "$PROXY_ENV" >/dev/null || die "cannot write $PROXY_ENV"
    run_root chmod 600 "$PROXY_ENV"
    printf '[Service]\nEnvironmentFile=%s\n' "$PROXY_ENV" \
        | run_root tee "$PROXY_CONF" >/dev/null || die "cannot write $PROXY_CONF"
    run_root chmod 644 "$PROXY_CONF"
    run_root systemctl daemon-reload
    run_root systemctl restart docker
    retry 15 2 docker info >/dev/null || die "docker did not come back after applying the proxy"
    if ! docker info 2>/dev/null | grep -qi 'HTTP Proxy:'; then
        warn "the daemon does not report an HTTP proxy after the restart; check $PROXY_ENV and journalctl -u docker"
    fi
}

export_proxy_env() {
    local url=$1
    export http_proxy="$url" https_proxy="$url" HTTP_PROXY="$url" HTTPS_PROXY="$url"
    export no_proxy="$NO_PROXY_LIST" NO_PROXY="$NO_PROXY_LIST"
}

strip_env_proxy_block() {
    [ -f .env ] || return 0
    local tmp
    tmp=$(mktemp)
    awk '
        /^# --- deploy\.sh proxy ---$/ { skip=1; next }
        /^# --- end deploy\.sh proxy ---$/ { skip=0; next }
        !skip { print }
    ' .env > "$tmp"
    mv "$tmp" .env
    chmod 600 .env
    as_owner .env
}

sync_env_proxy_block() {
    local url=$1 tmp
    [ -f .env ] || return 0
    tmp=$(mktemp)
    awk '
        /^# --- deploy\.sh proxy ---$/ { skip=1; next }
        /^# --- end deploy\.sh proxy ---$/ { skip=0; next }
        !skip { print }
    ' .env > "$tmp"
    {
        printf '# --- deploy.sh proxy ---\n'
        printf 'HTTP_PROXY=%s\nHTTPS_PROXY=%s\nhttp_proxy=%s\nhttps_proxy=%s\n' "$url" "$url" "$url" "$url"
        printf 'NO_PROXY=%s\nno_proxy=%s\n' "$NO_PROXY_LIST" "$NO_PROXY_LIST"
        printf '# --- end deploy.sh proxy ---\n'
    } >> "$tmp"
    mv "$tmp" .env
    chmod 600 .env
    as_owner .env
}

ensure_proxy() {
    step "proxy"

    if [ "$NO_PROXY" -eq 1 ]; then
        remove_proxy_config
        strip_env_proxy_block
        unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY no_proxy NO_PROXY
        say "--no-proxy: building directly"
        return
    fi

    local current="" candidate ok=0 direct=0
    current=$(daemon_proxy_url)
    candidate=$current
    if [ -z "$candidate" ]; then
        candidate=$(env_proxy_url)
        if [ -n "$candidate" ]; then
            say "the daemon has no proxy; a proxy is recorded in .env, testing it"
        fi
    fi

    # Check direct access first; on filtered hosts, prefer a validated Iranian
    # Docker Hub mirror over reusing a proxy that may only partially work.
    if [ "$ok" -eq 0 ] && [ "$FORCE_PROXY_TRANSPORT" -eq 0 ] && [ -z "$FORCE_HOST" ] && probe_direct; then
        ok=1
        direct=1
        say "Docker Hub is reachable directly; no proxy is needed"
        if [ -n "$current" ]; then remove_proxy_config; fi
        strip_env_proxy_block
        unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY no_proxy NO_PROXY
    fi

    # Prefer an Iranian Docker Hub mirror before reusing or ranking proxies.
    if [ "$ok" -eq 0 ] && [ "$FORCE_PROXY_TRANSPORT" -eq 0 ] && [ "$PROXY_REFRESH" -eq 0 ] && [ -z "$FORCE_HOST" ]; then
        say "Docker Hub direct access failed; probing Iranian mirrors before proxy fallback"
        if probe_registry_mirrors; then
            apply_registry_mirrors
            reload_docker_if_pending
            USING_IRANIAN_MIRRORS=1
            say "Docker pulls will prefer validated Iranian mirrors; the configured proxy remains available as fallback"
            return 0
        fi
        say "no Iranian mirror passed the image-manifest check; trying a configured proxy"
    fi

    if [ "$ok" -eq 0 ] && [ -n "$candidate" ] && [ "$PROXY_REFRESH" -eq 0 ] && [ -z "$FORCE_HOST" ]; then
        if ! have curl; then
            ok=1
            say "curl is missing; reusing the configured proxy without a probe: $(mask_url "$candidate")"
        elif probe_proxy "$candidate"; then
            ok=1
            say "reusing the working proxy: $(mask_url "$candidate")"
            # The URL in /etc/docker/proxy.env is authoritative; .env may be newer.
            if [ -z "$current" ]; then
                apply_proxy_url "$candidate"
                current=$(daemon_proxy_url)
                say "applied the proxy recorded in .env to the daemon"
            fi
        else
            warn "the configured proxy failed the Docker Hub probe; it will be replaced"
        fi
    fi

    if [ "$ok" -eq 0 ]; then
        local best=""
        # Credentials can be recovered from the previous proxy URL (%XX included).
        if [ -z "${PROXY_USER:-}" ] || [ -z "${PROXY_PASS:-}" ]; then
            if [ -n "$candidate" ] && have python3; then
                local creds
                creds=$(python3 - "$candidate" <<'PY'
import sys, urllib.parse as u
p = u.urlsplit(sys.argv[1])
print(u.unquote(p.username or ""))
print(u.unquote(p.password or ""))
PY
)
                PROXY_USER=$(printf '%s\n' "$creds" | sed -n '1p')
                PROXY_PASS=$(printf '%s\n' "$creds" | sed -n '2p')
            fi
        fi

        if { [ -n "${PROXY_USER:-}" ] && [ -z "${PROXY_PASS:-}" ]; } || \
           { [ -z "${PROXY_USER:-}" ] && [ -n "${PROXY_PASS:-}" ]; }; then
            die "set both PROXY_USER and PROXY_PASS for authenticated proxies, or leave both empty for public proxies"
        fi

        if [ -n "$FORCE_HOST" ]; then
            best=$FORCE_HOST
            apply_proxy_url "$(proxy_url_for "$best")"
        else
            export PROXY_USER="${PROXY_USER:-}" PROXY_PASS="${PROXY_PASS:-}"
            say "ranking proxies from scripts/proxies.txt (Iranian mirrors did not serve all required images)"
            bash scripts/best_proxy.sh -j 8 -f scripts/proxies.txt | tee "$LOG_DIR/ranking-$STAMP.txt" || true
            best=$(sed -n 's/^RESULT: \(best proxy \|forced proxy \)\([^ ]*\).*/\2/p' "$LOG_DIR/ranking-$STAMP.txt" | head -1)
            [ -n "$best" ] || die "no proxy reached Docker Hub; see $LOG_DIR/ranking-$STAMP.txt"
            apply_proxy_url "$(proxy_url_for "$best")"
        fi

        candidate=$(daemon_proxy_url)
        [ -n "$candidate" ] || die "the daemon did not accept the proxy configuration"
        probe_proxy "$candidate" || warn "proxy applied but the Docker Hub probe still fails; pulls may fail"
        say "applied proxy: $(mask_url "$candidate")"
    fi

    if [ "$direct" -eq 1 ]; then
        say "no_proxy: $NO_PROXY_LIST"
        return 0
    fi
    export_proxy_env "$candidate"
    sync_env_proxy_block "$candidate"
    say "no_proxy: $NO_PROXY_LIST"
}

proxy_url_for() {
    local host=$1
    case "$host" in
        *://*) printf '%s' "$host" ;;
        *)
            if [ -n "${PROXY_USER:-}" ] && have python3; then
                local u p
                u=$(printf '%s' "$PROXY_USER" | python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.stdin.read().strip(), safe=""))' 2>/dev/null || true)
                p=$(printf '%s' "$PROXY_PASS" | python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.stdin.read().strip(), safe=""))' 2>/dev/null || true)
                printf 'http://%s:%s@%s' "$u" "$p" "$host"
            elif [ -n "${PROXY_USER:-}" ]; then
                printf 'http://%s:%s@%s' "$PROXY_USER" "$PROXY_PASS" "$host"
            else
                printf 'http://%s' "$host"
            fi
            ;;
    esac
}

# ==========================================================================
# repository state
# ==========================================================================
PROJECT=${COMPOSE_PROJECT_NAME:-$(basename "$ROOT" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')}
[ -n "$PROJECT" ] || PROJECT=app

SERVICES=(postgres redis api worker poller)
BUILD_SERVICES=(api worker poller)

compute_fingerprint() {
    {
        # Runtime Compose changes do not change the Python application image.
        sha256sum Dockerfile .dockerignore requirements.txt requirements-ml.txt 2>/dev/null || true
        sha256sum worker.py 2>/dev/null || true
        # baked into the image so the GPU preflight can run inside the worker
        sha256sum scripts/gpu_preflight.py 2>/dev/null || true
        find app -type f -not -path '*/__pycache__/*' -print0 2>/dev/null \
            | sort -z | xargs -0 -r sha256sum 2>/dev/null || true
    } | sha256sum | awk '{print $1}'
}

FINGERPRINT=$(compute_fingerprint)
PREV_FINGERPRINT=$(cat "$STATE_DIR/build.sha" 2>/dev/null || true)
compute_migration_fingerprint() {
    find app/migrations -maxdepth 1 -type f -name '*.sql' -print0 2>/dev/null \
        | sort -z | xargs -0 -r sha256sum 2>/dev/null | sha256sum | awk '{print $1}'
}
MIGRATION_FINGERPRINT=$(compute_migration_fingerprint)
PREV_MIGRATION_FINGERPRINT=$(cat "$STATE_DIR/migrations.sha" 2>/dev/null || true)
MIGRATIONS_CHANGED=1
[ -n "$PREV_MIGRATION_FINGERPRINT" ] && \
    [ "$PREV_MIGRATION_FINGERPRINT" = "$MIGRATION_FINGERPRINT" ] && MIGRATIONS_CHANGED=0
service_image() { printf '%s-%s:latest' "$PROJECT" "$1"; }

FINGERPRINT_CHANGED=1
[ -n "$PREV_FINGERPRINT" ] && [ "$PREV_FINGERPRINT" = "$FINGERPRINT" ] && FINGERPRINT_CHANGED=0

# ==========================================================================
# dry-run
# ==========================================================================
if [ "$DRY" -eq 1 ]; then
    step "dry run"
    say "project:        $PROJECT"
    say "fingerprint:    $FINGERPRINT"
    say "previous:       ${PREV_FINGERPRINT:-none}"
    say "source changed: $([ "$FINGERPRINT_CHANGED" -eq 1 ] && echo yes || echo no)"
    say "migration changed: $([ "$MIGRATIONS_CHANGED" -eq 1 ] && echo yes || echo no)"
    if [ "$BACKUP_ALWAYS" -eq 1 ] || [ "$MIGRATIONS_CHANGED" -eq 1 ]; then
        say "database backup: required before deploy"
    else
        say "database backup: skipped for code-only update (use --backup-always to force)"
    fi
    for svc in "${BUILD_SERVICES[@]}"; do
        img=$(service_image "$svc")
        if [ "$NO_BUILD" -eq 1 ]; then
            say "would not build $svc (--no-build); image $(docker image inspect "$img" >/dev/null 2>&1 && echo present || echo missing)"
        elif [ "$FINGERPRINT_CHANGED" -eq 0 ] && [ "$REBUILD" -eq 0 ] && docker image inspect "$img" >/dev/null 2>&1; then
            say "would reuse $img (fingerprint unchanged)"
        else
            say "would build $img"
        fi
    done
    say "would start:    ${SERVICES[*]}"
    say "would run:      health gate on http://127.0.0.1:8000/health"
    say "nothing was changed"
    exit 0
fi

# ==========================================================================
# preflight
# ==========================================================================
step "preflight"
[ -f docker-compose.yml ] || die "docker-compose.yml not found in $ROOT"
[ -f Dockerfile ] || die "Dockerfile not found in $ROOT"
for f in requirements.txt requirements-ml.txt worker.py .env.example scripts/best_proxy.sh scripts/proxies.txt; do
    [ -e "$f" ] || warn "expected file is missing: $f"
done

USED=$(used_pct)
AVAIL=$(avail_gb)
say "disk: ${AVAIL}G free, ${USED}% used"
if [ "$AVAIL" -lt 5 ]; then
    die "only ${AVAIL}G free on /; free at least 10G before deploying"
fi
if [ "$USED" -ge 92 ]; then
    warn "root filesystem is ${USED}% full; Docker builds may fail"
fi

if [ "$(id -u)" -ne 0 ] && ! sudo -n true 2>/dev/null; then
    die "run under sudo: sudo bash scripts/deploy.sh"
fi

if ! have curl; then
    warn "curl is missing; installing it (health and proxy probes need it)"
    run_root apt-get install -y curl >/dev/null 2>&1 || warn "could not install curl; probes will be skipped"
fi

# ==========================================================================
# environment + docker
# ==========================================================================
init_env
if [ "$SYNC_ENV" -eq 1 ]; then
    say ""
    say "--sync-env done; .env is complete and nothing else was touched"
    say "review the values above, then run: sudo bash scripts/deploy.sh"
    exit 0
fi
MINIO_DEFAULT_IMAGE="pgsty/silo:RELEASE.2026-11-12T00-00-00Z@sha256:c20d112390b9a9ce8c11b8af95ad35bcaa62f4759663c09c936cd8d2b511f329"
MINIO_IMAGE=${MINIO_IMAGE:-$(env_get MINIO_IMAGE)}
case "$MINIO_IMAGE" in
    minio/minio|minio/minio:*|minio/minio@*|docker.io/minio/minio|docker.io/minio/minio:*|docker.io/minio/minio@*|index.docker.io/minio/minio|index.docker.io/minio/minio:*|index.docker.io/minio/minio@*)
        warn "replacing the retired minio/minio image with the maintained SILO image"
        MINIO_IMAGE=$MINIO_DEFAULT_IMAGE
        env_set MINIO_IMAGE "$MINIO_IMAGE"
        ;;
esac
MINIO_IMAGE=${MINIO_IMAGE:-$MINIO_DEFAULT_IMAGE}
export MINIO_IMAGE
[ "$ROLLBACK" -eq 1 ] || validate_env

if [ "$(env_get STORAGE_BACKEND)" = "minio" ] && [[ ! " ${SERVICES[*]} " =~ " minio " ]]; then
    SERVICES+=(minio)
fi

ensure_docker
docker compose config --quiet || die "docker compose config is invalid"

if [ "$NO_BUILD" -eq 0 ] && [ "$FINGERPRINT_CHANGED" -eq 1 ] && [ "$AVAIL" -lt 15 ]; then
    # An interrupted build keeps every finished layer as BuildKit cache; three
    # or four failed attempts are enough to fill the volume. Reclaim it before
    # adding another one, then build from whatever survives.
    warn "low disk (${AVAIL}G) before a rebuild; reclaiming BuildKit cache and dangling images from earlier runs"
    docker builder prune -af >/dev/null 2>&1 || true
    docker image prune -f >/dev/null 2>&1 || true
    AVAIL=$(avail_gb)
    say "disk after cleanup: ${AVAIL}G free"
    [ "$AVAIL" -ge 6 ] || die "not enough disk to build (${AVAIL}G free); free space on / and rerun"
fi

[ "$ROLLBACK" -eq 1 ] || ensure_proxy

# ==========================================================================
# rollback
# ==========================================================================
if [ "$ROLLBACK" -eq 1 ]; then
    step "rollback"
    for svc in "${BUILD_SERVICES[@]}"; do
        img=$(service_image "$svc")
        docker image inspect "$PROJECT-$svc:last-good" >/dev/null 2>&1 \
            || die "no last-good image for $svc; nothing to roll back to"
        docker tag "$PROJECT-$svc:last-good" "$img"
        say "restored $img from :last-good"
    done
    # force the next regular deploy to rebuild instead of trusting the old fingerprint
    rm -f "$STATE_DIR/build.sha"
    if docker compose up --help 2>/dev/null | grep -q -- '--wait'; then
        docker compose up -d --remove-orphans --wait --wait-timeout 300 "${SERVICES[@]}" \
            || die "rollback containers did not become healthy"
    else
        docker compose up -d --remove-orphans "${SERVICES[@]}" || die "rollback start failed"
    fi
    healthy=0
    for i in $(seq 1 60); do
        if curl -fsS --noproxy '*' --max-time 5 http://127.0.0.1:8000/health >/dev/null 2>&1; then
            healthy=1
            break
        fi
        [ "$i" -eq 60 ] || sleep 5
    done
    [ "$healthy" -eq 1 ] || die "stack is not healthy after the rollback; check docker compose logs"
    say "rolled back to the last healthy images"
    exit 0
fi

# ==========================================================================
# base images
# ==========================================================================
step "base images"
ensure_image() {
    local img=$1
    if docker image inspect "$img" >/dev/null 2>&1; then
        say "cached: $img"
        return 0
    fi
    say "pulling: $img"
    if ! docker pull "$img"; then
        if [ "$USING_IRANIAN_MIRRORS" -eq 1 ] && [ "$PROXY_PULL_FALLBACK_ATTEMPTED" -eq 0 ]; then
            warn "mirror manifest check passed but image layers failed; switching to proxy fallback"
            PROXY_PULL_FALLBACK_ATTEMPTED=1
            local previous_proxy_refresh=$PROXY_REFRESH
            PROXY_REFRESH=1
            ensure_proxy
            PROXY_REFRESH=$previous_proxy_refresh
        fi
        retry 3 20 docker pull "$img" || die "cannot pull $img (check the proxy, mirror, and Docker Hub access)"
    fi
}
ensure_image python:3.11-slim
ensure_image pgvector/pgvector:pg16
ensure_image redis:7-alpine
if [[ " ${SERVICES[*]} " =~ " minio " ]]; then ensure_image "$MINIO_IMAGE"; fi

# ==========================================================================
# backup
# ==========================================================================
if docker compose ps --status running --services 2>/dev/null | grep -qx postgres; then
    if [ "$SKIP_BACKUP" -eq 1 ]; then
        say "database backup skipped (--skip-backup)"
    elif [ "$BACKUP_ALWAYS" -eq 1 ] || [ "$MIGRATIONS_CHANGED" -eq 1 ]; then
        step "database backup"
        mkdir -p "$BACKUP_DIR"
        chmod 700 "$BACKUP_DIR"
        DUMP="$BACKUP_DIR/ivan-$STAMP.dump"
        if docker compose exec -T postgres pg_dump -U ivan -d ivan -Fc > "$DUMP" 2>/dev/null; then
            chmod 600 "$DUMP"
            say "backup: $DUMP ($(du -h "$DUMP" 2>/dev/null | cut -f1))"
            ls -1t "$BACKUP_DIR"/ivan-*.dump 2>/dev/null | tail -n +6 | xargs -r rm -f 2>/dev/null || true
        else
            rm -f "$DUMP"
            die "database backup failed; deployment stopped before build/start"
        fi
    else
        say "database backup skipped (no migration changes; use --backup-always to force one)"
    fi
fi

# ==========================================================================
# build
# ==========================================================================
step "build"

build_needed=0
for svc in "${BUILD_SERVICES[@]}"; do
    img=$(service_image "$svc")
    if [ "$NO_BUILD" -eq 1 ]; then
        docker image inspect "$img" >/dev/null 2>&1 || die "--no-build given but $img does not exist"
        say "skipping $svc (--no-build)"
    elif [ "$REBUILD" -eq 0 ] && [ "$FINGERPRINT_CHANGED" -eq 0 ] && \
         docker image inspect "$img" >/dev/null 2>&1; then
        say "reusing $img (source unchanged)"
    else
        build_needed=1
    fi
done

if [ "$build_needed" -eq 1 ]; then
    select_package_mirrors
    step "build execution"
    built=0
    for attempt in 1 2 3; do
        attempt_started=$(date +%s)
        say "building ${BUILD_SERVICES[*]} in parallel (attempt $attempt/3, $(avail_gb)G free)"
        if [ "$BUILD_NO_CACHE" -eq 1 ]; then
            build_cmd=(docker compose --parallel 3 build --no-cache "${BUILD_SERVICES[@]}")
        else
            build_cmd=(docker compose --parallel 3 build "${BUILD_SERVICES[@]}")
        fi
        if "${build_cmd[@]}"; then
            say "build attempt $attempt passed in $(( $(date +%s) - attempt_started ))s"
            built=1
            break
        fi
        warn "build attempt $attempt failed after $(( $(date +%s) - attempt_started ))s; see the pip/BuildKit error immediately above"
        [ "$attempt" -lt 3 ] || break
        rotate_pypi_index || warn "no other PyPI index to try; retrying with the same one"
        if [ "$(avail_gb)" -lt 8 ]; then
            warn "disk is low; reclaiming BuildKit cache and dangling images before the next attempt"
            docker builder prune -af >/dev/null 2>&1 || true
            docker image prune -f >/dev/null 2>&1 || true
            [ "$(avail_gb)" -ge 4 ] || die "out of disk while building ($(avail_gb)G free)"
        fi
        sleep 10
    done
    [ "$built" -eq 1 ] || die "parallel build failed 3 times; see the log above"

    # The services share one Dockerfile/dependency set; build in parallel and
    # validate each resulting image before changing the running stack.
    for svc in "${BUILD_SERVICES[@]}"; do
        img=$(service_image "$svc")
        docker image inspect "$img" >/dev/null 2>&1 || die "image missing after build: $img"
        if ! docker run --rm --network none --env-file .env --entrypoint python "$img" \
            -c 'import app.main' >/dev/null 2>&1; then
            warn "$img failed the app import check:"
            docker run --rm --network none --env-file .env --entrypoint python "$img" \
                -c 'import app.main' || true
            die "refusing to deploy a broken image ($img)"
        fi
        say "$svc: import check passed"
    done
fi

# ==========================================================================
# start + health gate
# ==========================================================================
step "starting services"
if docker compose up --help 2>/dev/null | grep -q -- '--wait'; then
    docker compose up -d --remove-orphans --wait --wait-timeout 300 "${SERVICES[@]}" \
        || die "docker compose up --wait failed; check the logs above, or restore the previous release with --rollback"
else
    docker compose up -d --remove-orphans "${SERVICES[@]}" || die "docker compose up failed"
fi
docker compose ps

step "health gate"
HEALTH_URL=http://127.0.0.1:8000/health
healthy=0
body=""
for i in $(seq 1 30); do
    body=$(curl -sS --noproxy '*' --max-time 2 "$HEALTH_URL" 2>/dev/null || true)
    if [ -n "$body" ]; then
        if have python3; then
            if python3 - "$body" "$ALLOW_INCOMPLETE" <<'PY'
import json, sys
try:
    data = json.loads(sys.argv[1])
except ValueError:
    sys.exit(1)
bad = {k: v for k, v in data.items() if v != "ok"}
if bad and sys.argv[2] != "1":
    sys.exit(1)
sys.exit(0)
PY
            then healthy=1; break; fi
        else
            if printf '%s' "$body" | grep -q '"postgres":"ok"' \
                && printf '%s' "$body" | grep -q '"redis":"ok"'; then
                healthy=1; break
            fi
        fi
    fi
    [ "$i" -eq 30 ] || sleep 2
done

if [ "$healthy" -ne 1 ]; then
    printf 'last health response: %s\n' "${body:-<none>}"
    docker compose ps || true
    docker compose logs --tail=80 api || true
    docker compose logs --tail=40 worker || true
    docker compose logs --tail=40 poller || true
    die "health gate failed: /health is not all-ok after 2 minutes; restore the previous release with: sudo bash scripts/deploy.sh --rollback"
fi
printf 'health: %s\n' "$body"

if [ "$ALLOW_INCOMPLETE" -eq 1 ]; then
    warn "health accepted with --allow-incomplete; fix the missing configuration before real traffic"
fi

# ==========================================================================
# post-deploy verification
# ==========================================================================
step "verification"
running=$(docker compose ps --status running --services 2>/dev/null || true)
for svc in "${SERVICES[@]}"; do
    if printf '%s\n' "$running" | grep -qx "$svc"; then
        say "running: $svc"
    else
        warn "not running: $svc"
    fi
done

if docker compose ps -q poller >/dev/null 2>&1; then
    rc=$(docker inspect -f '{{.RestartCount}}' "$(docker compose ps -q poller 2>/dev/null)" 2>/dev/null || echo 0)
    if [ "${rc:-0}" -gt 0 ]; then
        warn "poller restarted $rc time(s); recent log:"
        docker compose logs --tail=30 poller || true
    fi
fi

if printf '%s\n' "$running" | grep -qx postgres; then
    docker compose exec -T postgres psql -U ivan -d ivan -tAc \
        "select 'pgvector '||extversion from pg_extension where extname='vector'" 2>/dev/null | sed 's/^/  /' || true
    tables=$(docker compose exec -T postgres psql -U ivan -d ivan -tAc \
        "select count(*) from pg_tables where schemaname='public'" 2>/dev/null | tr -dc '0-9' || true)
    say "public tables: ${tables:-?}"
fi

# The GPU path is only useful if CUDA actually loads inside the worker image;
# check it here so a silent fallback to cpu/int8 shows up in the deploy log.
if [ "$GPU_ENABLED" = "1" ]; then
    if docker compose exec -T worker python scripts/gpu_preflight.py; then
        say "gpu: worker can run faster-whisper on CUDA"
    else
        warn "gpu: preflight failed inside the worker image; transcription will fall back to cpu/int8"
        say "fix the checks above, then rerun: sudo bash scripts/deploy.sh --gpu"
    fi
fi

# ==========================================================================
# record success (only now are the new images good)
# ==========================================================================
step "recording release"
if [ "$NO_BUILD" -eq 0 ]; then
    printf '%s\n' "$FINGERPRINT" > "$STATE_DIR/build.sha"
else
    warn "--no-build: source fingerprint not recorded, so the next run still rebuilds"
fi
printf '%s\n' "$MIGRATION_FINGERPRINT" > "$STATE_DIR/migrations.sha"
date -Is > "$STATE_DIR/last-success"
: > "$STATE_DIR/last-good.txt"
for svc in "${BUILD_SERVICES[@]}"; do
    img=$(service_image "$svc")
    if docker image inspect "$img" >/dev/null 2>&1; then
        docker tag "$img" "$PROJECT-$svc:last-good"
        printf '%s %s\n' "$img" "$(docker image inspect -f '{{.Id}}' "$img" 2>/dev/null)" >> "$STATE_DIR/last-good.txt"
    fi
done
as_owner "$STATE_DIR"/* 2>/dev/null || true
say "fingerprint: $FINGERPRINT"
say "rollback command: sudo bash scripts/deploy.sh --rollback"

# ==========================================================================
# optional model warm-up
# ==========================================================================
if [ "$WARM" -eq 1 ]; then
    step "warming model cache"
    if docker compose exec -T worker python - <<'PY'
import os
from faster_whisper import WhisperModel

model = os.environ.get("STT_MODEL", "large-v3")
device = os.environ.get("STT_DEVICE", "cpu")
compute = os.environ.get("STT_COMPUTE_TYPE", "int8")
print(f"whisper: {model} ({device}/{compute})")
WhisperModel(model, device=device, compute_type=compute)

embedding = os.environ.get("EMBEDDING_MODEL", "BAAI/bge-m3")
print(f"embeddings: {embedding}")
from sentence_transformers import SentenceTransformer

SentenceTransformer(embedding)
print("model cache is warm")
PY
    then
        say "models downloaded into ./model-cache"
    else
        warn "model warm-up failed; models will download on first use (the deploy itself is healthy)"
        say "fix the download endpoint and warm the cache: bash scripts/fetch_models.sh"
    fi
fi

# ==========================================================================
# summary
# ==========================================================================
step "done"
docker compose ps
printf '\nimages:\n'
docker compose images 2>/dev/null || true
printf '\nhealth: %s\n' "$body"
printf 'deployed in %ss\n' "$(( $(date +%s) - START_EPOCH ))"
printf 'log:    %s\n' "$LOG"
printf 'follow: tail -f %s\n' "$LOG_DIR/deploy.log"
