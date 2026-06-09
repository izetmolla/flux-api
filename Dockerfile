# ═══════════════════════════════════════════════════════════════════════════════
# FLUX.1 Image Generation API
# Base: NVIDIA CUDA 12.4 + cuDNN + Ubuntu 22.04
# GPU:  NVIDIA GB10 Grace Blackwell (DGX Spark) — also works on RTX 30/40/50xx
#
# Directory layout inside the container:
#   /app              — application source code (read-only after build)
#   /data/images      — generated images        (bind-mounted from host)
#   /data/models      — HuggingFace model cache (bind-mounted from host)
#   /data/loras       — optional LoRA weights   (bind-mounted from host, ro)
#   /data/logs        — application logs        (bind-mounted from host)
# ═══════════════════════════════════════════════════════════════════════════════
FROM nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04

# ── Build-time arguments (overridable with --build-arg) ───────────────────────
ARG PYTHON_VERSION=3.11
ARG UID=1000
ARG GID=1000

# ── Environment ───────────────────────────────────────────────────────────────
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FLUX_IN_DOCKER=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # HuggingFace — points to the host-mounted model directory
    HF_HOME=/data/models \
    HF_HUB_CACHE=/data/models \
    TRANSFORMERS_CACHE=/data/models \
    # CUDA tuning for Blackwell
    CUDA_MODULE_LOADING=LAZY \
    TORCH_CUDNN_V8_API_ENABLED=1

# ── System packages ───────────────────────────────────────────────────────────
RUN apt-get update && apt-get install -y --no-install-recommends \
        python${PYTHON_VERSION} \
        python${PYTHON_VERSION}-dev \
        python${PYTHON_VERSION}-venv \
        python3-pip \
        # Image I/O
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
        # Networking / utilities
        curl \
        wget \
        git \
        # ZIP / archive support
        zip \
        unzip \
        gosu \
    && rm -rf /var/lib/apt/lists/*

# ── Set Python 3.11 as default ────────────────────────────────────────────────
RUN update-alternatives --install /usr/bin/python  python  /usr/bin/python${PYTHON_VERSION} 1 \
 && update-alternatives --install /usr/bin/python3 python3 /usr/bin/python${PYTHON_VERSION} 1 \
 && update-alternatives --install /usr/bin/pip     pip     /usr/bin/pip3                    1

# ── Non-root user (matches host UID/GID to avoid permission issues) ───────────
RUN groupadd -g ${GID} appuser \
 && useradd  -u ${UID} -g ${GID} -m -s /bin/bash appuser

# ── Working directory ─────────────────────────────────────────────────────────
WORKDIR /app

# ── Python dependencies (installed as root for system-wide availability) ──────
COPY requirements.txt .
# PyTorch cu130 — required for NVIDIA GB10 (Blackwell sm_121) on DGX Spark.
# cu124 builds only ship sm_50–sm_90 kernels and hang or fall back to CPU on GB10.
RUN pip install --upgrade pip \
 && pip install --no-cache-dir \
      torch==2.10.0+cu130 \
      --index-url https://download.pytorch.org/whl/cu130 \
 && pip install --no-cache-dir -r requirements.txt

# ── Application source ────────────────────────────────────────────────────────
COPY app/ ./app/
COPY run.sh ./run.sh
RUN chmod +x /app/run.sh

# ── Swagger UI assets (self-hosted — avoids blank /docs when CDN is unreachable)
RUN mkdir -p /app/static \
 && curl -fsSL -o /app/static/swagger-ui-bundle.js \
      https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.9.0/swagger-ui-bundle.js \
 && curl -fsSL -o /app/static/swagger-ui.css \
      https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.9.0/swagger-ui.css

# ── Data directories
#    These are ONLY created so the container starts cleanly if the host
#    bind mounts are missing. At runtime they are always replaced by the
#    actual host directories declared in docker-compose.yml.
# ─────────────────────────────────────────────────────────────────────────────
RUN mkdir -p \
        /data/images \
        /data/models \
        /data/loras \
        /data/logs \
 && chown -R appuser:appuser /app /data

# ── Entrypoint (fixes bind-mount permissions, then drops to appuser) ─────────
COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

# ── Port ──────────────────────────────────────────────────────────────────────
EXPOSE 8000

# ── Healthcheck ───────────────────────────────────────────────────────────────
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=5 \
    CMD curl -f http://localhost:8000/health || exit 1

# Entrypoint runs as root; gosu drops to HOST_UID:HOST_GID before CMD.
ENTRYPOINT ["/docker-entrypoint.sh"]

# workers=1: FLUX pipeline is not safe to share across worker processes.
CMD ["uvicorn", "app.main:app", \
     "--host",       "0.0.0.0", \
     "--port",       "8000",    \
     "--workers",    "1",       \
     "--log-level",  "info",    \
     "--access-log"]
