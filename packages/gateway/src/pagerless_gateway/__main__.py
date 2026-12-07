"""``uv run pagerless-gateway`` starts the server (env: PAGERLESS_GATEWAY_PORT, default 8090)."""

from __future__ import annotations

import os

import uvicorn

from pagerless_gateway.app import create_app


def main() -> None:
    uvicorn.run(
        create_app(), host=os.environ.get("PAGERLESS_GATEWAY_HOST", "127.0.0.1"),
        port=int(os.environ.get("PAGERLESS_GATEWAY_PORT", "8090")),
    )  # fmt: skip


if __name__ == "__main__":
    main()
