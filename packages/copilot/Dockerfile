# syntax=docker/dockerfile:1
# Build from the repo root: docker build -f packages/copilot/Dockerfile .
# Keyword search only (no torch, no index to build): what the Kubernetes deployment runs.
# The full hybrid + rerank pipeline needs `--extra models` and a built index (see README).
FROM python:3.12-slim AS build
RUN pip install --no-cache-dir uv==0.11.32
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages ./packages
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --package pagerless-copilot --no-editable

FROM python:3.12-slim
COPY --from=build /app/.venv /app/.venv
COPY corpus /app/corpus
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PAGERLESS_CORPUS_DIR=/app/corpus
USER nobody
EXPOSE 8100
CMD ["python", "-m", "pagerless_copilot", "serve", "--mode", "bm25", "--host", "0.0.0.0", "--port", "8100"]
