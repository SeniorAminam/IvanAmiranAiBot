FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

ARG APT_MIRROR=http://deb.debian.org/debian
ARG APT_SECURITY_MIRROR=http://deb.debian.org/debian-security
ARG PIP_INDEX_URL=https://pypi.org/simple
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
RUN pip install --index-url "$PIP_INDEX_URL" --retries 5 --timeout 60 \
        --no-cache-dir -r requirements.txt -r requirements-ml.txt && \
    if [ "$WITH_CUDA" = "1" ]; then \
        pip install --index-url "$PIP_INDEX_URL" --retries 5 --timeout 60 \
            --no-cache-dir -r requirements-gpu.txt; \
    fi

# Faster-whisper (CTranslate2) dlopen()s cuBLAS/cuDNN from the pip wheels above;
# without this path it fails with "libcudnn_ops.so.9: cannot open shared object".
ENV LD_LIBRARY_PATH=/usr/local/lib/python3.11/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.11/site-packages/nvidia/cudnn/lib:/usr/local/lib/python3.11/site-packages/nvidia/cuda_runtime/lib

COPY . .
RUN mkdir -p /app/var/audio /app/var/datasets /app/var/logs
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
