# syntax=docker/dockerfile:1
# Build from the repo root: docker build -f packages/triage/Dockerfile .
FROM python:3.12-slim AS build
RUN pip install --no-cache-dir uv==0.11.32
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages ./packages
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --package pagerless-triage --extra copilot --no-editable

FROM python:3.12-slim
COPY --from=build /app/.venv /app/.venv
# search_runbooks builds its BM25 index from the corpus on the first query (about a second).
COPY corpus /app/corpus
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PAGERLESS_CORPUS_DIR=/app/corpus
USER nobody
EXPOSE 8080
CMD ["pagerless-triage", "webhook", "--port", "8080"]
