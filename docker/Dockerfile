# syntax=docker/dockerfile:1.7

# ==============================================================================
# Stage 1: Builder — resolve & compile Python dependencies with uv
# ==============================================================================
FROM python:3.14-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# git + ca-certificates are required by uv to fetch git-sourced dependencies
# (gosmart-clinical-nlu, gosmart-models) pinned in uv.lock.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Install third-party & git dependencies first for better layer caching
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

# Copy project source and install gosmart-dictionary-service non-editably
COPY README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable


# ==============================================================================
# Stage 2: Runtime — minimal, non-root production image
# ==============================================================================
FROM python:3.14-slim-bookworm AS runtime

ARG APP_VERSION=0.3.0
ARG VCS_REF=unknown

LABEL org.opencontainers.image.title="GoSmart Dictionary Service" \
      org.opencontainers.image.description="Terminology dictionary and ontology graph service backed by Neo4j and Genkit" \
      org.opencontainers.image.url="https://github.com/gosmart-health/gosmart-dictionary-service" \
      org.opencontainers.image.source="https://github.com/gosmart-health/gosmart-dictionary-service" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.licenses="Apache-2.0"

RUN groupadd --gid 1000 gosmart \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash gosmart

WORKDIR /app

# Copy compiled virtual environment and trained NLU model bundle
COPY --from=builder --chown=gosmart:gosmart /app/.venv /app/.venv
COPY --chown=gosmart:gosmart nlu_models /app/nlu_models

RUN mkdir -p /app/logs \
    && chown -R gosmart:gosmart /app/logs

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GOSMART_DS_HOST=0.0.0.0 \
    GOSMART_DS_PORT=8081 \
    GOSMART_DS_RELOAD=false \
    GOSMART_DS_NLU_MODEL_PATH=/app/nlu_models/intent_models.zip \
    GOSMART_DS_LOG_DIR=/app/logs

USER gosmart

EXPOSE 8081

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"GOSMART_DS_PORT\", \"8081\")}/api/v1/health', timeout=4)"]

ENTRYPOINT ["gosmart-ds"]
CMD ["serve"]
