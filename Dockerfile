# =============================================================================
# Sightline — Dockerfile (multi-stage, ARM64 production + local dev)
# =============================================================================
# Build: docker build -t sightline:latest .
# Run:   docker compose up -d

# ── Stage 1: Builder ─────────────────────────────────────────────────────────
FROM python:3.12-slim AS builder

# Install build deps only (will not be in final image)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl sqlite3 build-essential gcc g++ \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

# Install uv (for uvx — arxiv MCP server)
RUN curl -LsSf https://astral.sh/uv/install.sh | sh && \
    ln -sf /root/.local/bin/uvx /usr/local/bin/uvx && \
    ln -sf /root/.local/bin/uv /usr/local/bin/uv

# Install Python dependencies (system-wide)
COPY requirements.txt .
# Install CPU-only torch first to avoid 4.5 GB nvidia CUDA packages
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu || true
RUN pip install --no-cache-dir -r requirements.txt

# Pre-install MCP server packages (avoids 30-60s cold start on first use)
RUN uvx --no-cache arxiv-mcp-server --help 2>/dev/null || true
RUN npx -y @modelcontextprotocol/server-sequential-thinking --help 2>/dev/null || true
RUN npx -y @brave/brave-search-mcp-server --help 2>/dev/null || true

# ── Stage 2: Runtime ─────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

# Install runtime-only packages (no build-essential/gcc)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl sqlite3 ca-certificates \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

# Copy uv/uvx from builder
COPY --from=builder /usr/local/bin/uvx /usr/local/bin/uvx
COPY --from=builder /usr/local/bin/uv /usr/local/bin/uv

# Copy installed Python packages from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Set working directory
WORKDIR /app

# Install npm deps BEFORE copying code — package.json/lock changes are rare,
# so this layer stays cached across deploys (avoids re-running npm install
# on every commit; the pip layer above is already keyed on requirements.txt).
COPY package.json package-lock.json ./
RUN npm install --no-audit --no-fund

# Copy application code
COPY . .

# ── Frontend production build (esbuild minify + content hash) ──────────────
RUN node scripts/build-frontend.js && \
    rm -rf node_modules

# Environment defaults (overridden by docker-compose env_file)
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    ORT_LOGGING_LEVEL=3 \
    TF_CPP_MIN_LOG_LEVEL=3 \
    ORT_TENSORRT_ENGINE_CACHE_ENABLE=0 \
    UV_CACHE_DIR=/tmp/uv-cache \
    npm_config_cache=/tmp/npm-cache \
    HOME=/tmp \
    CONTAINER_MODE=true

# Expose Flask port
EXPOSE 5001
# MCP sibling service (Caddy routes /mcp here)
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=30s \
    CMD curl -sf http://localhost:5001/api/health || exit 1

# Run with gunicorn (python -m for reliable module resolution)
CMD ["python", "-m", "gunicorn", "-c", "deploy/gunicorn.conf.py", "server:app"]
