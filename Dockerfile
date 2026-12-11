# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/home/susi \
    PYTHONPATH=/opt/brain-ort-cuda

WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg grep libgomp1 libsndfile1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 susi \
    && useradd --uid 10001 --gid susi --create-home susi \
    && install -d -o susi -g susi /app/data /app/logs /app/state /app/whisper-models /app/vosk-models /app/piper-models /app/chatterbox-voices /home/susi/.cache \
    && chgrp susi /app && chmod 1775 /app

# Resolve the complete application runtime from the same manifest as the checkout.
RUN --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt \
    apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake pkg-config \
    && python -m pip install --prefer-binary -r /tmp/requirements.txt \
    && apt-get purge -y --auto-remove build-essential cmake pkg-config \
    && rm -rf /var/lib/apt/lists/*

# pip builds and installs the project wheel. Build files stay on the temporary mount.
RUN --mount=type=bind,target=/build,rw \
    python -m pip install --no-deps /build && python -m pip check

# Piper requires the CPU-named ONNX distribution. Isolate the CUDA provider's
# package files and match the CUDA ABI of the resolved PyTorch wheel.
RUN if [ "$(dpkg --print-architecture)" = amd64 ]; then \
        cuda_major="$(python -c 'import torch; print((torch.version.cuda or "").split(".")[0])')"; \
        case "$cuda_major" in \
            "") exit 0 ;; \
            12) ort_gpu='onnxruntime-gpu>=1.21,<1.24' ;; \
            13) ort_gpu='onnxruntime-gpu>=1.27,<2' ;; \
            *) echo "Expected a CUDA-capable PyTorch wheel for linux/amd64, found CUDA $cuda_major" >&2; exit 1 ;; \
        esac; \
        python -m pip install --target /opt/brain-ort-cuda "$ort_gpu" --no-deps \
        && python -c "import onnxruntime as ort; assert {'CPUExecutionProvider', 'CUDAExecutionProvider'} <= set(ort.get_available_providers())"; \
    fi

USER 10001:10001
RUN --mount=type=bind,source=scripts/check_install.py,target=/tmp/check_install.py \
    python /tmp/check_install.py --check-terminal \
    && python -c "import sqlite3; assert sqlite3.sqlite_version_info >= (3, 24, 0)" \
    && susi-compute --help >/dev/null \
    && python -c "from susi_brain.system_service import host_utilization; assert all(0 <= p <= 100 for p in host_utilization().values())" \
    && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libmp3lame \
    && test -w /app && test -w /app/state && test -w /app/piper-models && test -w /app/vosk-models && test -w /app/whisper-models && test -w /app/data && test -w /app/logs && test -w /home/susi/.cache

EXPOSE 8042
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8042/api/v1/compute/health/ready', timeout=2).close()"]
CMD ["susi-compute", "--host", "0.0.0.0"]
