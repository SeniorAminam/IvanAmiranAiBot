#!/usr/bin/env bash
# IVAN KNOWLEDGE server readiness check. Read-only; never prints secret values.
set -uo pipefail

OK=0; WARN=0; FAIL=0
ok()   { printf '[OK]   %s\n' "$1"; OK=$((OK+1)); }
warn() { printf '[WARN] %s\n' "$1"; WARN=$((WARN+1)); }
fail() { printf '[FAIL] %s\n' "$1"; FAIL=$((FAIL+1)); }
have() { command -v "$1" >/dev/null 2>&1; }
val()  { sed -n "s/^$1=//p" .env 2>/dev/null | head -1 | tr -d '\r'; }

# Read-only by design: no installs, no file edits, no service restarts.
ROOT=${1:-"$(cd "$(dirname "$0")/.." && pwd)"}
cd "$ROOT" || exit 1
printf '=== IVAN KNOWLEDGE server check ===\n'
printf 'dir: %s\nuser: %s\n' "$PWD" "$(id -un 2>/dev/null || echo unknown)"

# --- OS and resources ---
if have uname; then ok "kernel: $(uname -srm)"; fi
if [ -r /etc/os-release ]; then
    . /etc/os-release
    ok "distro: $PRETTY_NAME"
fi
if have nproc; then ok "cpus: $(nproc)"; fi
if have free; then free -h | awk '/^Mem:/{print "memory: " $2 " total, " $7 " available"}'; fi
if have df; then
    USE=$(df -P / | awk 'NR==2{gsub(/%/,"",$5); print $5}')
    case "$USE" in
        ''|*[!0-9]*) warn "cannot read disk usage ($USE)" ;;
        *) if [ "$USE" -gt 100 ]; then warn "cannot read disk usage (${USE}%)";
           elif [ "$USE" -ge 90 ]; then fail "root filesystem ${USE}% full";
           else ok "root filesystem ${USE}% used"; fi ;;
    esac
fi

# --- GPU ---
if have nvidia-smi; then
    ok "gpu: $(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null | head -1)"
else
    warn "nvidia-smi missing; STT will run on CPU (STT_DEVICE=cpu, STT_COMPUTE_TYPE=int8)"
fi

# --- Docker ---
if have docker; then
    ok "docker: $(docker --version 2>&1)"
    if docker info >/dev/null 2>&1; then
        ok "docker daemon reachable"
        if docker compose version >/dev/null 2>&1; then
            ok "compose: $(docker compose version 2>&1)"
            if docker compose config --quiet >/dev/null 2>&1; then ok "compose config valid"; else fail "compose config invalid"; fi
        else
            fail "docker compose plugin missing"
        fi
    else
        fail "docker daemon unreachable (user not in docker group, or daemon down)"
    fi
else
    fail "docker not installed"
fi

# --- Registry connectivity ---
if have curl; then
    CODE=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 12 https://registry-1.docker.io/v2/ 2>/dev/null || echo 000)
    case "$CODE" in
        200|401) ok "Docker Hub reachable (HTTP $CODE; 401 is normal)" ;;
        403) fail "Docker Hub returns HTTP 403 — registry blocked; use docker login or a registry mirror" ;;
        *) warn "Docker Hub HTTP $CODE" ;;
    esac
else
    warn "curl missing; cannot check registry reachability"
fi

# --- Required images ---
if have docker && docker info >/dev/null 2>&1; then
    REDIS_IMG=$(sed -n 's/^[[:space:]]*image:[[:space:]]*\(.*redis[^[:space:]]*\)[[:space:]]*$/\1/p' docker-compose.yml 2>/dev/null | head -1)
    for IMG in pgvector/pgvector:pg16 "${REDIS_IMG:-redis:7-alpine}"; do
        if docker image inspect "$IMG" >/dev/null 2>&1; then
            ok "image cached: $IMG"
        elif docker manifest inspect "$IMG" >/dev/null 2>&1; then
            ok "image pullable: $IMG"
        else
            fail "image unavailable: $IMG"
        fi
    done
    if [ "$(val STORAGE_BACKEND)" = minio ]; then
        # Ask for the image the stack will really use: MINIO_IMAGE from .env, else the
        # default baked into docker-compose.yml. minio/minio:latest was retired and
        # reporting it missing failed the check even though the cached image was fine.
        MINIO_IMG=$(val MINIO_IMAGE)
        if [ -z "$MINIO_IMG" ]; then
            MINIO_IMG=$(sed -n 's/^[[:space:]]*image:[[:space:]]*\${MINIO_IMAGE:-\([^}]*\)}.*/\1/p' docker-compose.yml 2>/dev/null | head -1)
        fi
        MINIO_IMG=${MINIO_IMG:-pgsty/silo:RELEASE.2026-11-12T00-00-00Z}
        if docker image inspect "$MINIO_IMG" >/dev/null 2>&1; then
            ok "image cached: ${MINIO_IMG%%@*}"
        elif docker manifest inspect "$MINIO_IMG" >/dev/null 2>&1; then
            ok "image pullable: ${MINIO_IMG%%@*}"
        else
            fail "image unavailable: ${MINIO_IMG%%@*}"
        fi
    else
        ok "storage backend is local; MinIO image not required"
    fi
fi

# --- Project files ---
for F in docker-compose.yml Dockerfile requirements.txt requirements-ml.txt worker.py README.md .env .env.example; do
    if [ -e "$F" ]; then ok "file: $F"; else fail "file missing: $F"; fi
done
for D in app scripts tests; do
    if [ -d "$D" ]; then ok "dir: $D"; else fail "dir missing: $D"; fi
done

# --- Environment file (values are never printed) ---
if [ -f .env ]; then
    if [ "$(LC_ALL=C tr -cd '\r' < .env | wc -c)" -gt 0 ]; then
        warn ".env has CRLF line endings; values are normalized for these checks (fix: sed -i 's/\r$//' .env)"
    fi
    MISSING=""
    while IFS= read -r LINE; do
        KEY=${LINE%%=*}
        case "$LINE" in *=*) ;; *) continue ;; esac
        case "$KEY" in ''|\#*) continue ;; esac
        if ! grep -q "^${KEY}=" .env; then MISSING="$MISSING $KEY"; fi
    done < .env.example
    if [ -n "$MISSING" ]; then fail "keys missing from .env:$MISSING"; else ok "all .env.example keys present in .env"; fi

    PLACEHOLDERS=$(grep -E '=(YOUR_|CHANGE_)' .env | cut -d= -f1 | paste -sd, - 2>/dev/null || true)
    if [ -n "$PLACEHOLDERS" ]; then fail "placeholder values in .env: $PLACEHOLDERS"; else ok "no placeholder values in .env"; fi

    DBPW=$(val POSTGRES_PASSWORD)
    URLPW=$(sed -n 's/^DATABASE_URL=.*:\([^@]*\)@.*/\1/p' .env | head -1 | tr -d '\r')
    if [ -n "$DBPW" ] && [ "$DBPW" = "$URLPW" ]; then ok "DATABASE_URL password matches POSTGRES_PASSWORD"; else fail "DATABASE_URL password differs from POSTGRES_PASSWORD"; fi

    HASH=$(val ADMIN_PASSWORD_HASH)
    case "$HASH" in
        pbkdf2_sha256.*.*.*) ok "admin password hash format valid (4 fields)" ;;
        *) fail "ADMIN_PASSWORD_HASH is not a PBKDF2 hash with dot separators" ;;
    esac

    SECRET=$(val ADMIN_SESSION_SECRET)
    if [ "${#SECRET}" -ge 32 ]; then ok "ADMIN_SESSION_SECRET length ${#SECRET}"; else fail "ADMIN_SESSION_SECRET too short"; fi

    STT=$(val STT_DEVICE); CT=$(val STT_COMPUTE_TYPE)
    if [ "$STT" = cuda ] && ! have nvidia-smi; then fail "STT_DEVICE=cuda but no nvidia-smi"; else ok "STT settings: $STT / $CT"; fi
else
    fail ".env missing"
fi

# --- Models on disk and how they are fetched ---
# huggingface.co resolves here but its file CDN is filtered, so a lazy download
# stalls for minutes and the first embedding/STT load fails. A model is either a
# local path inside ./model-cache or a repo id behind HF_ENDPOINT. Keep it visible.
if [ -d model-cache ]; then
    WEIGHTS=$(find model-cache -maxdepth 3 \( -name 'pytorch_model.bin' -o -name 'model.safetensors' -o -name 'model.bin' \) 2>/dev/null | wc -l | tr -dc '0-9')
    if [ "${WEIGHTS:-0}" -gt 0 ]; then
        ok "model files on disk: $(du -sh model-cache 2>/dev/null | cut -f1), ${WEIGHTS} weight file(s)"
    else
        warn "no weight files in ./model-cache; run: bash scripts/fetch_models.sh"
    fi
    INC=$(find model-cache \( -name '*.incomplete' -o -name '*.part' \) 2>/dev/null | wc -l | tr -dc '0-9')
    if [ "${INC:-0}" -gt 0 ]; then warn "${INC} unfinished model download(s); re-run: bash scripts/fetch_models.sh"; fi
else
    warn "no model cache yet (first use downloads); pre-warm with: bash scripts/fetch_models.sh"
fi

# /root/.cache/huggingface is where ./model-cache is mounted in the containers.
host_path() {
    case "$1" in
        /root/.cache/huggingface/*) printf 'model-cache/%s' "${1#/root/.cache/huggingface/}" ;;
        *) printf '%s' "$1" ;;
    esac
}
EMBMOD=$(val EMBEDDING_MODEL)
STTMOD=$(val STT_MODEL)
case "$EMBMOD" in
    /*)
        EMBHOST=$(host_path "$EMBMOD")
        if [ -s "$EMBHOST/pytorch_model.bin" ] || [ -s "$EMBHOST/model.safetensors" ]; then
            ok "embedding model on disk: $EMBHOST ($(du -sh "$EMBHOST" 2>/dev/null | cut -f1))"
        else
            fail "embedding model path has no weights: $EMBHOST — run: bash scripts/fetch_models.sh"
        fi
        ;;
    *)
        HFM=$(val HF_ENDPOINT)
        if [ -z "$HFM" ]; then
            warn "EMBEDDING_MODEL=$EMBMOD is a repo id and HF_ENDPOINT is unset; the download will stall — run: bash scripts/fetch_models.sh"
        elif have curl; then
            CODE=$(curl -sIL -m 8 -o /dev/null -w '%{http_code}' "$HFM/$EMBMOD/resolve/main/config.json" 2>/dev/null || true)
            if [ "$CODE" = 200 ]; then ok "model mirror answers: $HFM"; else warn "model mirror $HFM returned ${CODE:-timeout}"; fi
        fi
        ;;
    esac
case "$STTMOD" in
    /*)
        STTHOST=$(host_path "$STTMOD")
        if [ -s "$STTHOST/model.bin" ]; then
            ok "stt model on disk: $STTHOST ($(du -sh "$STTHOST" 2>/dev/null | cut -f1))"
        else
            fail "stt model path has no weights: $STTHOST — run: bash scripts/fetch_models.sh"
        fi
        ;;
    *) warn "STT_MODEL=$STTMOD is a repo id; it downloads on the first voice message" ;;
esac

# --- Filesystem permissions and port ---
if [ -w . ]; then ok "project directory writable by $(id -un)"; else fail "project directory not writable (owner: $(stat -c %U . 2>/dev/null || echo unknown))"; fi
if [ -d var ]; then
    if [ -w var ]; then ok "var/ writable"; else fail "var/ not writable"; fi
else
    GROUP=$(id -gn 2>/dev/null || id -g)
    warn "var/ missing; create it before compose: mkdir -p var && chown $(id -un):$GROUP var"
fi
if have ss; then
    if ss -ltn 2>/dev/null | grep -q ':8000 '; then warn "port 8000 already in use"; else ok "port 8000 free"; fi
fi

# --- Host Python (only needed for generating an admin hash) ---
if have python3; then ok "python3: $(python3 --version 2>&1 | awk '{print $2}')"; else warn "python3 missing on host (only needed to generate an admin hash)"; fi

printf '\n=== summary: OK=%s WARN=%s FAIL=%s ===\n' "$OK" "$WARN" "$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
