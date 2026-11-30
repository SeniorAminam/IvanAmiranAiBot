#!/usr/bin/env bash
# Put the embedding and STT models on disk, so the containers never download
# at request time.
#
# On this network huggingface.co answers but its file CDN (cdn-lfs*.hf.co and
# the Xet bridge) is filtered: metadata arrives, weights do not — the lazy
# download inside the containers stalls for five minutes and then dies with
# "Can't load the model". Two ways out, tried in this order:
#
#   1. an HF-compatible mirror that serves the weight files too
#      -> HF_ENDPOINT=<mirror> in .env, models keep their repo ids;
#   2. the ModelScope copy of the same weights, fetched file by file into
#      ./model-cache and referenced by path
#      -> EMBEDDING_MODEL/STT_MODEL become /root/.cache/huggingface/... paths.
#
#   scripts/fetch_models.sh                      probe, persist, download, restart
#   scripts/fetch_models.sh --check              probe only
#   scripts/fetch_models.sh --no-pull            probe + persist, no download
#   scripts/fetch_models.sh --source modelscope  skip the HF probe
#
# The docker socket and ./model-cache belong to root on a stock install, so the
# script re-runs itself through sudo when the current user cannot use them.
#
# Exit status: 0 on success, 1 when nothing works or a model will not load.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

ORIG_ARGS=("$@")
CHECK_ONLY=0
NO_PULL=0
SOURCE=auto
while [ "$#" -gt 0 ]; do
    case "$1" in
        --check)   CHECK_ONLY=1 ;;
        --no-pull) NO_PULL=1 ;;
        --source)
            shift || { printf 'option --source needs a value\n' >&2; exit 1; }
            case "${1:-}" in
                hf|modelscope|auto) SOURCE=$1 ;;
                *) printf 'unknown source: %s (use hf, modelscope or auto)\n' "${1:-}" >&2; exit 1 ;;
            esac
            ;;
        -h|--help) sed -n '2,/^set -/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) printf 'unknown argument: %s\n' "$1" >&2; exit 1 ;;
    esac
    shift
done

# On a stock install the docker socket belongs to root and ./model-cache was
# created root-owned by the containers, so an unprivileged run dies with
# "mkdir: Permission denied" halfway through the download. Find that out once,
# up front, and re-run the whole script through sudo.
needs_root=0
if [ "$CHECK_ONLY" -eq 0 ]; then
    if ! command -v docker >/dev/null 2>&1; then
        printf 'docker is not installed\n' >&2
        exit 1
    fi
    if ! docker info >/dev/null 2>&1; then
        needs_root=1
    elif [ -d "$ROOT/model-cache" ] && [ ! -w "$ROOT/model-cache" ]; then
        needs_root=1
    fi
fi
if [ "$needs_root" -eq 1 ] && [ "$(id -u)" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
        printf 'docker or ./model-cache needs root here; re-running with sudo\n'
        exec sudo bash "${BASH_SOURCE[0]}" "${ORIG_ARGS[@]}"
    fi
    printf 'cannot use docker or write ./model-cache without root; run this as root\n' >&2
    exit 1
fi

EMBED_MODEL_ID="BAAI/bge-m3"
STT_MODEL_ID="Systran/faster-whisper-medium"
STT_SHORT="medium"
# Where ./model-cache is mounted inside api/worker/poller (docker-compose.yml).
CACHE_MOUNT="/root/.cache/huggingface"
EMBED_HOST_DIR="$ROOT/model-cache/bge-m3"
STT_HOST_DIR="$ROOT/model-cache/faster-whisper-medium"

# What SentenceTransformer needs to build the bge-m3 pipeline. The ColBERT and
# sparse heads (colbert_linear.pt, sparse_linear.pt) and the onnx/ export are
# only used by other retrieval modes, so they are not downloaded.
EMBED_FILES=(
    "config.json"
    "config_sentence_transformers.json"
    "sentence_bert_config.json"
    "modules.json"
    "tokenizer.json"
    "tokenizer_config.json"
    "special_tokens_map.json"
    "sentencepiece.bpe.model"
    "1_Pooling/config.json"
    "pytorch_model.bin"
)
# faster-whisper (ctranslate2) model directory.
STT_FILES=("config.json" "model.bin" "tokenizer.json" "vocabulary.txt")

PROBE_PATH="$EMBED_MODEL_ID/resolve/main/config.json"
WEIGHT_PATH="$EMBED_MODEL_ID/resolve/main/pytorch_model.bin"
HF_CANDIDATES=(
    "https://mirror.rasanegaar.com/hf"
    "https://hf-mirror.com"
    "https://aifasthub.com"
    "https://huggingface.co"
)
MS_API="https://modelscope.cn/api/v1/models"

say() { printf '%s\n' "$*"; }

env_get() {
    [ -f .env ] || return 0
    sed -n "s/^$1=//p" .env | tail -1 | tr -d '\r' || true
}

# A mirror counts only when the metadata file AND a chunk of the real weight
# file arrive: the API and the CDN that serves weights are filtered separately,
# and that split is exactly what breaks the lazy download.
probe_hf() {
    local endpoint=$1 head code size secs wcode wsize
    head=$(curl -sIL -m 20 -o /dev/null -w '%{http_code}' "$endpoint/$PROBE_PATH" 2>/dev/null || true)
    read -r code size secs < <(
        curl -sL -m 25 -o /dev/null -w '%{http_code} %{size_download} %{time_total}' \
            "$endpoint/$PROBE_PATH" 2>/dev/null || echo '000 0 0'
    )
    head=${head:-000}
    if [ "$code" != "200" ] || [ "${size:-0}" -lt 100 ]; then
        printf '  %-38s HEAD=%s GET=%s bytes=%s -> no\n' "$endpoint" "$head" "$code" "$size"
        return 1
    fi
    # 8MB of the embedding weights: proves the CDN path, not just the API path.
    read -r wcode wsize < <(
        curl -sL -m 60 -r 0-8388607 -o /dev/null -w '%{http_code} %{size_download}' \
            "$endpoint/$WEIGHT_PATH" 2>/dev/null || echo '000 0'
    )
    printf '  %-38s GET=%s bytes=%s weights=%s %sB -> ' \
        "$endpoint" "$code" "$size" "$wcode" "$wsize"
    case "$wcode" in
        206|200) [ "${wsize:-0}" -gt 1000000 ] && { printf 'yes\n'; return 0; } ;;
        404|416) printf 'yes (range unsupported)\n'; return 0 ;;
    esac
    printf 'no\n'
    return 1
}

ms_url() {
    printf '%s/%s/repo?Revision=master&FilePath=%s' "$MS_API" "$1" "$2"
}

# model-cache may be root-owned from an earlier container run; fall back to
# sudo rather than failing every single file.
ensure_dir() {
    local dir=$1
    [ -d "$dir" ] && return 0
    mkdir -p "$dir" 2>/dev/null && return 0
    say "  creating $dir with sudo (owned by root)"
    sudo mkdir -p "$dir" && sudo chown "$(id -u):$(id -g)" "$ROOT/model-cache" "$dir"
}

probe_modelscope() {
    local wcode wsize
    read -r wcode wsize < <(
        curl -sL -m 60 -r 0-1048575 -o /dev/null -w '%{http_code} %{size_download}' \
            "$(ms_url "$EMBED_MODEL_ID" pytorch_model.bin)" 2>/dev/null || echo '000 0'
    )
    printf '  %-38s weights=%s %sB -> ' "modelscope.cn" "${wcode:-000}" "${wsize:-0}"
    case "${wcode:-000}" in
        200|206) [ "${wsize:-0}" -gt 1000000 ] && { printf 'yes\n'; return 0; } ;;
    esac
    printf 'no\n'
    return 1
}

# Download one file of a ModelScope repo. Partial transfers are kept as *.part
# and resumed, so a dropped connection does not restart a 2GB file.
ms_fetch() {
    local repo=$1 path=$2 dest=$3 tmp args
    tmp="$dest.part"
    ensure_dir "$(dirname "$dest")"
    if [ -s "$dest" ]; then
        say "  have    $path ($(du -h "$dest" 2>/dev/null | cut -f1))"
        return 0
    fi
    say "  get     $path"
    args=(-fL --connect-timeout 20 --retry 5 --retry-delay 3 --retry-all-errors
          --speed-limit 2048 --speed-time 300 -o "$tmp" -w '  ...     %{size_download} bytes in %{time_total}s\n')
    if [ -s "$tmp" ]; then args+=(-C -); fi
    if ! curl "${args[@]}" "$(ms_url "$repo" "$path")"; then
        say "  FAILED  $path (partial kept, re-run to resume)"
        return 1
    fi
    mv -f "$tmp" "$dest"
}

set_env_key() {
    local key=$1 value=$2
    touch .env
    if grep -q "^${key}=" .env; then
        sed -i "s|^${key}=.*|${key}=${value}|" .env
    else
        printf '%s=%s\n' "$key" "$value" >> .env
    fi
}

# Xet transfers go to a separate filtered host; force plain HTTP downloads.
XET_FLAG=1
CHOSEN=""
USE_MS=0

say "probing model sources (metadata + 8MB of weights)"
if [ "$SOURCE" != "modelscope" ]; then
    for endpoint in "${HF_CANDIDATES[@]}"; do
        if probe_hf "$endpoint"; then CHOSEN=$endpoint; break; fi
    done
fi
if [ -z "$CHOSEN" ] && [ "$SOURCE" != "hf" ]; then
    if probe_modelscope; then USE_MS=1; fi
fi

if [ -z "$CHOSEN" ] && [ "$USE_MS" -eq 0 ]; then
    say ""
    say "no source delivered a real weight file."
    say "try a specific mirror: HF_ENDPOINT=<url> bash scripts/fetch_models.sh --no-pull"
    exit 1
fi
say ""

if [ "$USE_MS" -eq 1 ]; then
    say "source: ModelScope (files are downloaded into ./model-cache)"
    say "  embedding: $EMBED_MODEL_ID -> $EMBED_HOST_DIR"
    say "  stt:       $STT_MODEL_ID -> $STT_HOST_DIR"
else
    say "source: HF-compatible mirror $CHOSEN"
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
    if [ "$USE_MS" -eq 1 ]; then
        say "check only: would download both models and point EMBEDDING_MODEL/STT_MODEL at ./model-cache"
    else
        say "check only: would write HF_ENDPOINT=$CHOSEN and HF_HUB_DISABLE_XET=$XET_FLAG"
    fi
    exit 0
fi

if [ "$USE_MS" -eq 1 ]; then
    set_env_key EMBEDDING_MODEL "$CACHE_MOUNT/bge-m3"
    set_env_key STT_MODEL "$CACHE_MOUNT/faster-whisper-medium"
else
    set_env_key HF_ENDPOINT "$CHOSEN"
    set_env_key HF_HUB_DISABLE_XET "$XET_FLAG"
    # A previous run may have pinned local paths; put the repo ids back.
    case "$(env_get EMBEDDING_MODEL)" in
        "$CACHE_MOUNT"/*) set_env_key EMBEDDING_MODEL "$EMBED_MODEL_ID" ;;
    esac
    case "$(env_get STT_MODEL)" in
        "$CACHE_MOUNT"/*) set_env_key STT_MODEL "$STT_SHORT" ;;
    esac
fi
# Running through sudo would otherwise leave .env owned by root; keep it in the
# caller's hands so the next unprivileged edit still works.
if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_UID:-}" ]; then
    chown "$SUDO_UID:${SUDO_GID:-$SUDO_UID}" .env 2>/dev/null || true
fi
chmod 600 .env
say ""
say "updated .env (EMBEDDING_MODEL=$(env_get EMBEDDING_MODEL), STT_MODEL=$(env_get STT_MODEL))"

if [ "$NO_PULL" -eq 1 ]; then
    say "skipping the download (--no-pull)"
else
    say ""
    if [ "$USE_MS" -eq 1 ]; then
        say "downloading model files (a one-off; a few GB, the stack reuses the cache)"
        FAILED=0
        for file in "${EMBED_FILES[@]}"; do
            ms_fetch "$EMBED_MODEL_ID" "$file" "$EMBED_HOST_DIR/$file" || FAILED=1
        done
        for file in "${STT_FILES[@]}"; do
            ms_fetch "$STT_MODEL_ID" "$file" "$STT_HOST_DIR/$file" || FAILED=1
        done
        if [ "$FAILED" -ne 0 ]; then
            say ""
            say "some files did not arrive; re-run this script to resume."
            exit 1
        fi
        # Blobs left behind by the failed HuggingFace attempts; the whole set is
        # local now, so drop them instead of leaving the cache check complaining.
        find model-cache -name '*.incomplete' -delete 2>/dev/null || true
    else
        say "downloading the embedding and STT models through $CHOSEN"
        # Download before recreating, so only one process writes the cache.
        docker compose run --rm --no-deps -T worker python - <<'PY'
from app.config import Settings

settings = Settings()
print(f"embedding model: {settings.embedding_model}", flush=True)
from sentence_transformers import SentenceTransformer

model = SentenceTransformer(settings.embedding_model)
print(f"embedding ready: {model.device}, dim {model.get_sentence_embedding_dimension()}", flush=True)

print(f"stt model: {settings.stt_model}", flush=True)
from faster_whisper import WhisperModel

WhisperModel(settings.stt_model, device="cpu", compute_type="int8")
print("stt ready", flush=True)
PY
    fi

    say ""
    say "verifying that both models load (this is what the containers do at startup)"
    if ! docker compose run --rm --no-deps -T worker python - <<'PY'
from app.config import Settings

settings = Settings()

print(f"embedding: {settings.embedding_model}", flush=True)
from sentence_transformers import SentenceTransformer

model = SentenceTransformer(settings.embedding_model)
dim = model.get_sentence_embedding_dimension()
print(f"embedding ready on {model.device}, dim {dim}", flush=True)
if dim != settings.embedding_dim:
    raise SystemExit(f"EMBEDDING_DIM={settings.embedding_dim} but the model returns {dim}")

print(f"stt: {settings.stt_model}", flush=True)
from faster_whisper import WhisperModel

WhisperModel(settings.stt_model, device="cpu", compute_type="int8")
print("stt ready", flush=True)
PY
    then
        say ""
        say "a model still does not load; nothing was restarted."
        say "re-run with output: bash scripts/fetch_models.sh 2>&1 | tee /tmp/models.log"
        exit 1
    fi
fi

# env_file: .env feeds api/worker/poller, so the endpoint/paths and the cache
# are in place before the services start their embedding warmup.
say ""
say "recreating api, worker and poller with the new model settings"
docker compose up -d --force-recreate api worker poller

say ""
say "model-cache: $(du -sh model-cache 2>/dev/null | cut -f1)"
say "watch the warmup succeed:"
say "  docker compose logs --tail=20 poller | grep -E 'embedding.model.load.(started|completed|failed)'"
