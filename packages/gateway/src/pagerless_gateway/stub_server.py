"""A fake model server with an OpenAI-compatible API, for the Kubernetes load test.

    python -m pagerless_gateway.stub_server --port 8000 --latency 0.3

It answers ``POST /v1/chat/completions`` after a fixed delay, like a model that never runs
out of capacity, so a load test through the Gateway measures the Gateway (and how many
replicas it has), not a model or a free-tier quota. It costs nothing and needs no GPU. The
same ``StubBackend`` drives the in-process load tests in ``loadtest.py``.
"""

from __future__ import annotations

import argparse
import time
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel

from pagerless_core import ChatMessage, Role
from pagerless_gateway.config import BackendSpec
from pagerless_gateway.stub import StubBackend


class _Message(BaseModel):
    role: Role
    content: str


class _ChatRequest(BaseModel):
    model: str
    messages: list[_Message]
    max_tokens: int = 256
    temperature: float = 0.0


def create_app(latency_s: float = 0.3, output_tokens: int = 120) -> FastAPI:
    spec = BackendSpec(name="model-stub", kind="openai-compat", model_id="model-stub")
    stub = StubBackend(spec, latency_s=latency_s, output_tokens=output_tokens)
    app = FastAPI(title="Pagerless model stub")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/chat/completions")
    async def chat(req: _ChatRequest) -> dict[str, Any]:
        messages = [ChatMessage(role=m.role, content=m.content) for m in req.messages]
        c = await stub.complete(messages, max_tokens=req.max_tokens, temperature=req.temperature)
        return {
            "id": f"stub-{stub.calls}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": req.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": c.text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": c.input_tokens,
                "completion_tokens": c.output_tokens,
                "total_tokens": c.input_tokens + c.output_tokens,
            },
        }

    return app


def main() -> None:  # pragma: no cover - CLI
    import uvicorn

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--latency", type=float, default=0.3, help="seconds per answer")
    ap.add_argument("--output-tokens", type=int, default=120)
    args = ap.parse_args()
    app = create_app(args.latency, args.output_tokens)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
