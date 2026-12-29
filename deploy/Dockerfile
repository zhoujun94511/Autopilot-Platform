# Multi-stage production Dockerfile for AutoPilot Platform
# Build from repository root:
#   docker build -f deploy/Dockerfile -t autopilot-platform:latest .

# ---------- Stage 1: Build Vite Frontend ----------
FROM node:20-alpine AS frontend-builder

WORKDIR /src/autopilot_platform/frontend

COPY autopilot_platform/frontend/package.json autopilot_platform/frontend/package-lock.json* ./
RUN npm ci --no-audit --no-fund

COPY autopilot_platform/frontend/ ./
RUN npm run build

# ---------- Stage 2: Python 3.12 Slim Runtime ----------
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MC_DATA_DIR=/var/lib/autopilot-platform \
    MC_PLATFORM_LOGS_DIR=/var/log/autopilot-platform \
    MC_HOST=0.0.0.0 \
    MC_PORT=8000

WORKDIR /app

# Create unprivileged runtime user and writable data/log directories
RUN groupadd --system --gid 10001 autopilot \
    && useradd --system --uid 10001 --gid autopilot --home-dir /app --shell /usr/sbin/nologin autopilot \
    && mkdir -p /var/lib/autopilot-platform /var/log/autopilot-platform \
    && chown -R autopilot:autopilot /var/lib/autopilot-platform /var/log/autopilot-platform

COPY pyproject.toml LICENSE.txt alembic.ini ./
COPY alembic/ ./alembic/
COPY contracts/ ./contracts/
COPY autopilot_platform/ ./autopilot_platform/
COPY --from=frontend-builder /src/autopilot_platform/frontend/dist ./autopilot_platform/frontend/dist

RUN pip install --no-cache-dir ".[pg,s3]" \
    && chown -R autopilot:autopilot /app

USER autopilot

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); code = r.status; r.close(); sys.exit(0 if code == 200 else 1)"]

CMD ["uvicorn", "autopilot_platform.platform.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
