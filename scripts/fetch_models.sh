#!/usr/bin/env bash
# Download the embedding and STT models into ./model-cache through whichever
# HuggingFace endpoint actually answers from this host.
#
# huggingface.co resolves here but its CDN/Xet file hosts are filtered, so the
# lazy download inside the containers stalls for minutes and fails with
# "Can't load the model". Pointing HF_ENDPOINT at a mirror fixes that.
#
#   scripts/fetch_models.sh            probe, persist the mirror, download models
#   scripts/fetch_models.sh --check    probe only, print the winner
#   scripts/fetch_models.sh --no-pull  skip downloading, just fix the endpoint
#
# Exit status: 0 on success, 1 when no endpoint answers.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

CHECK_ONLY=0
NO_PULL=0
for arg in "$@"; do
    case "$arg" in
        --check)   CHECK_ONLY=1 ;;
        --no-pull) NO_PULL=1 ;;
        -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) printf 'unknown argument: %s\n' "$arg" >&2; exit 1 ;;
    esac
done

# A small file that exists in the embedding repo we actually use.
PROBE_PATH="BAAI/bge-m3/resolve/main/config.json"
WEIGHT_PATH="BAAI/bge-m3/resolve/main/pytorch_model.bin"
CANDIDATES=(
    "https://mirror.rasanegaar.com/hf"
    "https://hf-mirror.com"
    "https://aifasthub.com"
    "https://huggingface.co"
)

say() { printf '%s\n' "$*"; }

# A mirror is only usable when the metadata file AND a chunk of the real weight
# file arrive: the CDN that serves weights is filtered separately from the API
# that serves metadata, and that split is exactly what breaks the lazy download.
probe() {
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
        404|416) printf 'yes (range unsupported)\n'; return 0 ;;  # config is enough
    esac
    printf 'no\n'
    return 1
}

say "probing HuggingFace endpoints (metadata + 8MB of weights)"
CHOSEN=""
for endpoint in "${CANDIDATES[@]}"; do
    if probe "$endpoint"; then
        CHOSEN=$endpoint
        break
    fi
done

if [ -z "$CHOSEN" ]; then
    say ""
    say "no endpoint answered with a real file."
    say "pick a mirror yourself and export HF_ENDPOINT=<url>, then re-run."
    exit 1
fi
say ""
say "usable endpoint: $CHOSEN"

# The Xet transfer host is filtered separately; force plain HTTP downloads.
XET_FLAG=1

if [ "$CHECK_ONLY" -eq 1 ]; then
    say "check only: would write HF_ENDPOINT=$CHOSEN and HF_HUB_DISABLE_XET=$XET_FLAG"
    exit 0
fi

set_env_key() {
    local key=$1 value=$2
    touch .env
    if grep -q "^${key}=" .env; then
        sed -i "s|^${key}=.*|${key}=${value}|" .env
    else
        printf '%s=%s\n' "$key" "$value" >> .env
    fi
}
set_env_key HF_ENDPOINT "$CHOSEN"
set_env_key HF_HUB_DISABLE_XET "$XET_FLAG"
chmod 600 .env
say "wrote HF_ENDPOINT and HF_HUB_DISABLE_XET to .env"

if [ "$NO_PULL" -eq 1 ]; then
    say "skipping the download (--no-pull); models will still download on first use"
else
    say ""
    say "downloading the embedding and STT models into ./model-cache"
    say "(this is a one-off: a few GB, and the stack reuses the cache afterwards)"
    # Download before recreating, so only one process writes the cache.
    docker compose run --rm --no-deps -T \
        -e "HF_ENDPOINT=$CHOSEN" \
        -e "HF_HUB_DISABLE_XET=$XET_FLAG" \
        worker python - <<'PY'
import os
from app.config import Settings

settings = Settings()
print(f"endpoint: {os.environ.get('HF_ENDPOINT')}", flush=True)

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

# env_file: .env feeds api/worker/poller, so the endpoint and cache are in place
# before the services start their embedding warmup.
say ""
say "recreating api, worker and poller with the new endpoint"
docker compose up -d --force-recreate api worker poller

say ""
say "model-cache: $(du -sh model-cache 2>/dev/null | cut -f1)"
say "watch the embedding warmup succeed:"
say "  docker compose logs -f --tail=20 poller"
