FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

ARG APT_MIRROR=http://deb.debian.org/debian
ARG APT_SECURITY_MIRROR=http://deb.debian.org/debian-security
ARG PIP_INDEX_URL=https://pypi.org/simple
# torch comes from a CPU wheel source, never from the plain PyPI index: that
# wheel drags in ~1.2GB of CUDA 13 wheels (cuda-toolkit, cudnn-cu13, nccl,
# cusparselt, triton) this image never uses -- Whisper runs on CTranslate2 and
# bge-m3 embeds on CPU -- and a mirror that stalls on one of them kills the
# layer. deploy.sh probes these sources and passes the first reachable one.
# TORCH_INDEX_URL is a PEP 503 index, TORCH_FIND_LINKS a flat wheel directory
# (e.g. https://mirrors.aliyun.com/pytorch-wheels/cpu/). Leaving both empty is
# only allowed with ALLOW_CUDA_TORCH=1.
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
ARG TORCH_FIND_LINKS=
ARG ALLOW_CUDA_TORCH=0
# 1 adds the cuBLAS/cuDNN wheels that faster-whisper needs on a GPU host.
ARG WITH_CUDA=0
RUN for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do \
      [ -f "$f" ] || continue; \
      sed -i \
        -e "s#https\?://deb.debian.org/debian-security#${APT_SECURITY_MIRROR}#g" \
        -e "s#https\?://security.debian.org/debian-security#${APT_SECURITY_MIRROR}#g" \
        -e "s#https\?://deb.debian.org/debian#${APT_MIRROR}#g" \
        "$f"; \
    done && \
    apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg libstdc++6 curl ca-certificates && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-ml.txt requirements-gpu.txt ./
# Iranian PyPI mirrors regularly answer 5xx for a single file; retry a few
# times in-process before failing the whole layer.
RUN set -eu; \
    torch_args=""; \
    if [ -n "$TORCH_INDEX_URL" ]; then torch_args="--index-url $TORCH_INDEX_URL"; fi; \
    if [ -n "$TORCH_FIND_LINKS" ]; then torch_args="$torch_args --no-index --find-links $TORCH_FIND_LINKS"; fi; \
    if [ -z "$torch_args" ] && [ "$ALLOW_CUDA_TORCH" != "1" ]; then \
        echo "ERROR: TORCH_INDEX_URL and TORCH_FIND_LINKS are both empty and ALLOW_CUDA_TORCH is not 1."; \
        echo "       torch would have to come from $PIP_INDEX_URL together with ~1.2GB of CUDA wheels."; \
        exit 1; \
    fi; \
    if [ -n "$torch_args" ]; then \
        if pip install $torch_args --no-deps --retries 2 --timeout 30 \
               --no-cache-dir "torch>=2.3,<3"; then \
            echo "torch wheel from ${TORCH_INDEX_URL:-}$TORCH_FIND_LINKS"; \
        elif [ "$ALLOW_CUDA_TORCH" = "1" ]; then \
            echo "WARN: no CPU torch wheel from ${TORCH_INDEX_URL:-}$TORCH_FIND_LINKS"; \
            echo "WARN: falling back to $PIP_INDEX_URL, which adds ~1.2GB of CUDA wheels"; \
        else \
            echo "ERROR: torch CPU wheels are unreachable from ${TORCH_INDEX_URL:-}$TORCH_FIND_LINKS."; \
            echo "       deploy.sh prints which sources it probed. Fix the mirror, or set"; \
            echo "       ALLOW_CUDA_TORCH=1 in .env to accept the CUDA download."; \
            exit 1; \
        fi; \
        pip install --index-url "$PIP_INDEX_URL" --retries 5 --timeout 60 --no-cache-dir \
            filelock typing-extensions sympy networkx jinja2 fsspec; \
    fi; \
    pip install --index-url "$PIP_INDEX_URL" --retries 5 --timeout 60 \
        --no-cache-dir -r requirements.txt -r requirements-ml.txt && \
    if [ "$WITH_CUDA" = "1" ]; then \
        pip install --index-url "$PIP_INDEX_URL" --retries 5 --timeout 60 \
            --no-cache-dir -r requirements-gpu.txt; \
    fi && \
    python -c 'import torch; print("torch", torch.__version__, "cuda_build", torch.version.cuda)'

# Faster-whisper (CTranslate2) dlopen()s cuBLAS/cuDNN from the pip wheels above;
# without this path it fails with "libcudnn_ops.so.9: cannot open shared object".
ENV LD_LIBRARY_PATH=/usr/local/lib/python3.11/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.11/site-packages/nvidia/cudnn/lib:/usr/local/lib/python3.11/site-packages/nvidia/cuda_runtime/lib

COPY . .
RUN mkdir -p /app/var/audio /app/var/datasets /app/var/logs
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
