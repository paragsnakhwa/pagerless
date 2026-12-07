# syntax=docker/dockerfile:1
# Build from the repo root: docker build -f packages/gateway/Dockerfile .
# No torch: the semantic cache's bge-small embedder is left out, so run with the cache off
# (the Helm chart does). The same image runs the fake model server and the load generator.
FROM python:3.12-slim AS build
RUN pip install --no-cache-dir uv==0.11.32
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages ./packages
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --package pagerless-gateway --no-editable

FROM python:3.12-slim
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PAGERLESS_GATEWAY_HOST=0.0.0.0
USER nobody
EXPOSE 8090
CMD ["pagerless-gateway"]
