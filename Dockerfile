FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c AS base
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp \
    OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
    PATH="/app/.venv/bin:${PATH}"

FROM base AS dependencies
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=0
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache \
    && uv pip check \
    && python -c "import hydra, numpy, onnxruntime, psycopg, tokenizers"

FROM dependencies AS tests
ENV RUFF_CACHE_DIR=/tmp/ruff
RUN uv sync --locked --no-cache
COPY . .
USER 10001:10001

FROM base AS app
RUN mkdir -p /models/bge-m3 && chown -R 10001:10001 /models
COPY --from=dependencies /app/.venv /app/.venv
COPY . .
USER 10001:10001
