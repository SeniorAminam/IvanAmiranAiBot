#!/usr/bin/env bash
# READ-ONLY audit. Inspects the host and the running stack and prints a report.
# It writes nothing, installs nothing, restarts nothing and prunes nothing;
# the only file it creates is its own log under logs/.
#
#   bash scripts/audit.sh              # full report
#   bash scripts/audit.sh --no-probe   # skip the 2 network probe requests
#
# Sections: 1) every proxy setting on the machine  2) docker/host readiness
#           3) services  4) database  5) python/ML packages  6) models on disk
#           7) config keys  8) GPU   ->  summary of problems.
set -uo pipefail

cd "$(dirname "$0")/.."
LOG_DIR=logs
mkdir -p "$LOG_DIR"
STAMP=$(date +%Y%m%d-%H%M%S)
LOG="$LOG_DIR/audit-$STAMP.log"
ln -sfn "audit-$STAMP.log" "$LOG_DIR/audit.log"
exec > >(tee -a "$LOG") 2>&1

PROBE=1
[ "${1:-}" = "--no-probe" ] && PROBE=0

PROBLEMS=()
PROXY_HITS=0
problem() { PROBLEMS+=("$*"); printf '  [!] %s\n' "$*"; }
ok()      { printf '  [ok] %s\n' "$*"; }
hdr()     { printf '\n\n=========== %s ===========\n' "$*"; }
mask()    { sed -E 's#([A-Za-z][A-Za-z0-9+.-]*://)[^/@[:space:]]+@#\1***@#g'; }

running() { docker compose ps --status running --services 2>/dev/null | grep -qx "$1"; }
cexec()   { local svc=$1; shift; running "$svc" || { printf '  (%s is not running; skipped)\n' "$svc"; return 1; }; docker compose exec -T "$svc" "$@"; }

printf 'IVAN KNOWLEDGE — read-only audit\n'
printf 'host: %s   time: %s\n' "$(uname -n 2>/dev/null || echo unknown)" "$(date -Is)"
printf 'cwd:  %s\n' "$PWD"

# ===========================================================================
# 1. PROXIES EVERYWHERE
# ===========================================================================
hdr "1. proxy configuration on this machine"

printf '\n-- shell environment --\n'
ENVPROXY=$(env | grep -iE '(^|_)(http|https|ftp|all|no)_?proxy=' | mask)
if [ -n "$ENVPROXY" ]; then
    printf '%s\n' "$ENVPROXY" | sed 's/^/  [set] /'
    PROXY_HITS=$((PROXY_HITS + 1))
else
    echo '  (none in this shell)'
fi

printf '\n-- config files --\n'
scan() {
    local f
    for f in "$@"; do
        [ -f "$f" ] || continue
        local hits
        hits=$(grep -ni 'proxy' "$f" 2>/dev/null | mask)
        if [ -n "$hits" ]; then
            printf '  [set] %s\n' "$f"
            printf '%s\n' "$hits" | sed 's/^/        /'
            PROXY_HITS=$((PROXY_HITS + 1))
        fi
    done
}
scan /etc/environment \
     /etc/profile.d/*.sh \
     /etc/apt/apt.conf /etc/apt/apt.conf.d/* \
     /etc/wgetrc /etc/curlrc "$HOME/.curlrc" \
     /etc/gitconfig "$HOME/.gitconfig" \
     /etc/pip.conf "$HOME/.pip/pip.conf" "$HOME/.config/pip/pip.conf" \
     "$HOME/.npmrc" "$HOME/.yarnrc" \
     "$HOME/.docker/config.json" /etc/docker/daemon.json \
     /etc/default/docker
[ "$PROXY_HITS" -eq 0 ] && echo '  (no proxy lines found in the files above)'

printf '\n-- systemd docker drop-ins --\n'
FOUND_DROPIN=0
for f in /etc/systemd/system/docker.service.d/*.conf; do
    [ -f "$f" ] || continue
    FOUND_DROPIN=1
    printf '  %s\n' "$f"
    sed 's/^/        /' "$f" | mask
    PROXY_HITS=$((PROXY_HITS + 1))
done
[ "$FOUND_DROPIN" -eq 0 ] && echo '  (no drop-ins)'
if command -v systemctl >/dev/null 2>&1; then
    SC=$(systemctl show docker --property=Environment --value 2>/dev/null | mask)
    [ -n "$SC" ] && printf '  systemctl Environment: %s\n' "$SC"
fi

printf '\n-- docker daemon as it reports itself --\n'
DPROXY_LINES=$(docker info 2>/dev/null | grep -iE '^ *(HTTP Proxy|HTTPS Proxy|No Proxy|Proxy):' | sed 's/^ *//' | mask)
if [ -n "$DPROXY_LINES" ]; then
    printf '%s\n' "$DPROXY_LINES" | sed 's/^/  [set] /'
else
    echo '  (daemon reports no proxy)'
fi

printf '\n-- what the app containers receive (.env) --\n'
if [ -f .env ]; then
    ENVHITS=$(grep -niE '^[[:space:]]*(export[[:space:]]+)?(http|https|ftp|all|no)_?proxy=' .env 2>/dev/null | mask)
    if [ -n "$ENVHITS" ]; then
        printf '%s\n' "$ENVHITS" | sed 's/^/  [set] /'
        PROXY_HITS=$((PROXY_HITS + 1))
    else
        echo '  (none)'
    fi
    for svc in api worker poller; do
        running "$svc" || continue
        OUT=$(cexec "$svc" printenv 2>/dev/null | grep -iE '^(HTTP_PROXY|HTTPS_PROXY|NO_PROXY|http_proxy|https_proxy|no_proxy)=' | mask)
        [ -n "$OUT" ] && { printf '  in %s:\n' "$svc"; printf '%s\n' "$OUT" | sed 's/^/        /'; }
    done
else
    echo '  no .env file'
fi

if [ "$PROBE" -eq 1 ]; then
    printf '\n-- reachability probe (2 requests, read-only) --\n'
    PURL=$(docker info 2>/dev/null | sed -n 's/^[[:space:]]*HTTP Proxy:[[:space:]]*//p' | head -1)
    [ -n "$PURL" ] || PURL=$(sed -n 's/^HTTP_PROXY=//p' .env 2>/dev/null | head -1)
    if command -v curl >/dev/null 2>&1; then
        if [ -n "$PURL" ] && [ "$PURL" != "<nil>" ]; then
            CODE=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 -x "$PURL" https://registry-1.docker.io/v2/ 2>/dev/null)
            if [ "$CODE" = "401" ] || [ "$CODE" = "200" ]; then
                ok "proxy reaches Docker Hub (HTTP $CODE)"
            else
                problem "proxy $(printf '%s' "$PURL" | mask) did not reach Docker Hub (HTTP ${CODE:-timeout})"
            fi
        else
            echo '  (no proxy configured; nothing to probe)'
        fi
        DCODE=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 --noproxy '*' https://registry-1.docker.io/v2/ 2>/dev/null)
        echo "  direct (no proxy) to Docker Hub: HTTP ${DCODE:-timeout}"
    else
        echo '  curl not installed; probe skipped'
    fi
fi

printf '\n  proxy settings found: %s\n' "$PROXY_HITS"

# ===========================================================================
# 2. HOST + DOCKER
# ===========================================================================
hdr "2. host and docker"
echo '-- versions --'
docker --version 2>/dev/null || problem 'docker is not installed'
docker compose version 2>/dev/null || problem 'docker compose plugin missing'
echo '-- resources --'
free -h 2>/dev/null | sed 's/^/  /'
df -h / | sed 's/^/  /'
AVAIL_GB=$(df -BG --output=avail / 2>/dev/null | tail -1 | tr -dc '0-9')
[ -n "$AVAIL_GB" ] && { [ "$AVAIL_GB" -ge 10 ] && ok "${AVAIL_GB}G free on /" || problem "only ${AVAIL_GB}G free on /"; }
echo '-- docker daemon --'
docker info --format '  server {{.ServerVersion}}  containers {{.Containers}} running {{.ContainersRunning}}  images {{.Images}}  driver {{.Driver}}  storage {{.DockerRootDir}}' 2>/dev/null \
    || problem 'cannot talk to the docker daemon'

if ps -eo args 2>/dev/null | grep -qE 'docker compose build|docker buildx build|docker-compose build'; then
    echo '  note: a build is running right now — the package versions below come from the images the containers are currently running, not from the new build'
fi

echo '-- required images --'
for img in python:3.11-slim pgvector/pgvector:pg16 redis:7-alpine training-api:latest training-worker:latest training-poller:latest; do
    if docker image inspect "$img" >/dev/null 2>&1; then
        ok "$img"
    else
        printf '  [--] %s (missing)\n' "$img"
    fi
done
echo '-- project images (built at) --'
docker images --format '  {{.Repository}}:{{.Tag}}  {{.CreatedSince}}  {{.Size}}' 2>/dev/null | grep -E 'training-|pgvector|redis|python|minio' || true

# ===========================================================================
# 3. SERVICES
# ===========================================================================
hdr "3. compose services"
docker compose ps 2>/dev/null || problem 'docker compose ps failed'

echo
if command -v curl >/dev/null 2>&1; then
    H=$(curl -fsS --noproxy '*' --max-time 5 http://127.0.0.1:8000/health 2>/dev/null)
    if [ -n "$H" ]; then ok "api /health: $H"; else problem 'api /health did not answer on 127.0.0.1:8000'; fi
fi

echo '-- container-side values the app actually uses --'
WHITELIST='STT_MODEL|STT_DEVICE|STT_COMPUTE_TYPE|STT_CONCURRENCY|EMBEDDING_MODEL|EMBEDDING_DIM|STORAGE_BACKEND|OPENAI_MODEL|OPENAI_BASE_URL|RAG_TOP_K|RAG_MIN_SCORE|MESSAGING_ADAPTER'
for svc in worker api; do
    running "$svc" || continue
    printf '  %s:\n' "$svc"
    cexec "$svc" printenv 2>/dev/null | grep -E "^($WHITELIST)=" | sed 's/^/        /' || echo '        (no matching env)'
done

# ===========================================================================
# 4. DATABASE + QUEUE
# ===========================================================================
hdr "4. postgres and redis"
echo '-- extensions --'
EXT=$(cexec postgres psql -U ivan -d ivan -tAc "select extname||' '||extversion from pg_extension order by 1" 2>/dev/null)
if [ -n "$EXT" ]; then
    printf '%s\n' "$EXT" | sed 's/^/  /'
    printf '%s\n' "$EXT" | grep -q '^vector ' && ok 'pgvector extension installed' || problem 'pgvector extension is missing'
else
    problem 'could not read pg_extension (postgres down or wrong credentials)'
fi

echo '-- tables --'
TABLES=$(cexec postgres psql -U ivan -d ivan -tAc "select tablename from pg_tables where schemaname='public' order by 1" 2>/dev/null)
if [ -n "$TABLES" ]; then
    printf '%s\n' "$TABLES" | tr '\n' ' ' | fold -w 100 -s | sed 's/^/  /'
    echo
    for t in users experiences knowledge_chunks processing_jobs dataset_runs; do
        printf '%s\n' "$TABLES" | grep -qx "$t" || problem "table $t is missing"
    done
else
    problem 'could not list tables'
fi

echo '-- row counts / stuck jobs --'
cexec postgres psql -U ivan -d ivan -tAc "
select 'users='||(select count(*) from users)
    ||' experiences='||(select count(*) from experiences)
    ||' knowledge_chunks='||(select count(*) from knowledge_chunks)
    ||' media_files='||(select count(*) from media_files)
    ||' transcripts='||(select count(*) from transcripts)
" 2>/dev/null | sed 's/^/  /'
cexec postgres psql -U ivan -d ivan -tAc \
    "select 'processing_jobs: '||status||'='||count(*) from processing_jobs group by status order by 1" 2>/dev/null | sed 's/^/  /'
cexec postgres psql -U ivan -d ivan -tAc \
    "select 'legacy ids with colon: '||count(*) from processing_jobs where id like '%:%'" 2>/dev/null | sed 's/^/  /'
cexec postgres psql -U ivan -d ivan -tAc \
    "select 'dataset_runs: '||status||'='||count(*) from dataset_runs group by status order by 1" 2>/dev/null | sed 's/^/  /'

echo '-- redis --'
if running redis; then
    cexec redis redis-cli ping 2>/dev/null | sed 's/^/  /'
    cexec redis redis-cli INFO persistence 2>/dev/null | grep -E 'aof_enabled|rdb_last_bgsave_status' | sed 's/^/  /'
    cexec redis redis-cli CONFIG GET maxmemory-policy 2>/dev/null | paste - - 2>/dev/null | sed 's/^/  /'
    cexec redis redis-cli INFO memory 2>/dev/null | grep -E '^used_memory_human|^maxmemory_human' | sed 's/^/  /'
    for q in audio ai; do
        L=$(cexec redis redis-cli LLEN "rq:queue:$q" 2>/dev/null | tr -dc '0-9')
        printf '  queue %-6s %s jobs waiting\n' "$q" "${L:-?}"
    done
    cexec redis redis-cli ZCARD rq:failed 2>/dev/null | sed 's/^/  failed jobs: /'
else
    problem 'redis is not running'
fi

echo '-- worker registration --'
docker compose logs --tail=15 worker 2>/dev/null | grep -iE 'listening|started|error|traceback' | sed 's/^/  /' || true

# ===========================================================================
# 5. PYTHON / ML PACKAGES
# ===========================================================================
hdr "5. python packages inside the image"
if running api; then
    cexec api python - <<'PY' 2>/dev/null || problem 'package introspection failed in api'
import importlib.metadata as md
want = ["fastapi", "uvicorn", "sqlalchemy", "psycopg", "pgvector", "redis", "rq",
        "httpx", "minio", "pydantic", "python-multipart",
        "faster-whisper", "ctranslate2", "sentence-transformers", "torch"]
for name in want:
    try:
        print(f"  {name:22} {md.version(name)}")
    except md.PackageNotFoundError:
        print(f"  {name:22} MISSING")
PY
    echo '-- ffmpeg --'
    cexec api sh -c 'ffmpeg -version 2>/dev/null | head -1' || problem 'ffmpeg is missing in the image'
    echo '-- torch/cuda view inside the container --'
    cexec api python -c "import torch;print(f'  torch {torch.__version__} cuda_build={torch.version.cuda} cuda_available={torch.cuda.is_available()}')" 2>/dev/null \
        || echo '  (torch import failed)'
else
    problem 'api is not running; package audit skipped'
fi

# ===========================================================================
# 6. MODELS ON DISK
# ===========================================================================
hdr "6. model cache (./model-cache)"
if [ -d model-cache ]; then
    echo "  total: $(du -sh model-cache 2>/dev/null | cut -f1)"
    ls -la model-cache 2>/dev/null | sed 's/^/  /'
    if [ -d model-cache/hub ]; then
        for d in model-cache/hub/models--*; do
            [ -d "$d" ] || continue
            printf '  %s  %s\n' "$(du -sh "$d" 2>/dev/null | cut -f1)" "$(basename "$d")"
        done
    fi
    INC=$(find model-cache -name '*.incomplete' 2>/dev/null | wc -l | tr -dc '0-9')
    echo "  incomplete downloads: ${INC:-0}"
    for m in models--Systran--faster-whisper-large-v3 models--BAAI--bge-m3; do
        [ -d "model-cache/hub/$m" ] && ok "$m present" || printf '  [--] %s not downloaded yet (lazy: first use)\n' "$m"
    done
else
    echo '  model-cache/ does not exist yet (models download on first use)'
fi

# ===========================================================================
# 7. CONFIG KEYS (.env) — names and lengths only
# ===========================================================================
hdr "7. .env keys (values never printed)"
if [ -f .env ]; then
    python3 - <<'PY' 2>/dev/null || problem 'could not parse .env'
import os, re
req = ["POSTGRES_PASSWORD", "DATABASE_URL", "BALE_TOKEN", "BALE_API_BASE",
       "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_API_KEY", "ADMIN_USER_IDS",
       "STORAGE_BACKEND", "EMBEDDING_MODEL", "STT_MODEL", "STT_DEVICE"]
vals = {}
for line in open(".env", encoding="utf-8", errors="replace"):
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    vals[k.strip()] = v.strip().strip('"').strip("'")
for key in req:
    v = vals.get(key, "")
    if not v or v.upper().startswith(("YOUR_", "CHANGE_")):
        print(f"  {key:22} MISSING / placeholder")
    else:
        shown = v if key in {"OPENAI_MODEL", "STORAGE_BACKEND", "EMBEDDING_MODEL", "STT_MODEL", "STT_DEVICE"} else f"<set, {len(v)} chars>"
        print(f"  {key:22} {shown}")
PY
    echo "  .env permissions: $(stat -c '%a %U:%G' .env 2>/dev/null)"
else
    problem '.env is missing'
fi

# ===========================================================================
# 8. GPU
# ===========================================================================
hdr "8. GPU"
if command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi --query-gpu=name,memory.total,memory.used,driver_version --format=csv,noheader 2>/dev/null | sed 's/^/  /' \
        || problem 'nvidia-smi present but failed'
    dpkg -l 2>/dev/null | grep -q nvidia-container-toolkit \
        && ok 'nvidia-container-toolkit installed' \
        || printf '  [--] nvidia-container-toolkit not installed (GPU in containers unavailable)\n'
    if running worker; then
        docker inspect "$(docker compose ps -q worker 2>/dev/null)" \
            --format '  worker devices: {{json .HostConfig.DeviceRequests}}' 2>/dev/null
    fi
    if docker info 2>/dev/null | grep -q 'Runtimes:.*nvidia'; then ok 'docker sees the nvidia runtime'; else printf '  [--] docker has no nvidia runtime\n'; fi
else
    printf '  [--] no nvidia-smi on this host (CPU-only)\n'
fi

# ===========================================================================
# SUMMARY
# ===========================================================================
hdr "summary"
printf '  proxy settings found : %s\n' "$PROXY_HITS"
if [ ${#PROBLEMS[@]} -eq 0 ]; then
    ok 'no blocking problems detected'
else
    printf '  problems (%s):\n' "${#PROBLEMS[@]}"
    for p in "${PROBLEMS[@]}"; do printf '    - %s\n' "$p"; done
fi
printf '\n  nothing was changed. log: %s\n' "$LOG"
printf '  re-open it with: less %s\n' "$LOG_DIR/audit.log"
