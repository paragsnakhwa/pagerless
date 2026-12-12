"""The operations a plan's steps run, against a service's ``/admin`` API over HTTP.

Every mutation carries three headers:

- ``Idempotency-Key``: the step's key, fixed when the run was created
  (``<run id>:<step index>:<step name>``, plus ``:undo`` for its compensation). A resend
  after a crash or a lost answer reuses it, so the target applies the change once.
- ``X-Pagerless-Run`` and ``X-Pagerless-Step``: who sent it. They don't affect behaviour;
  the target's effects ledger records them so the chaos test can count duplicates even
  when keys are turned off.

``send_keys=False`` drops the key: the unsafe baseline the chaos test compares against.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from pagerless_triage.execution.plans import Op
from pagerless_triage.execution.retry import PermanentError, RetryableError

JSON = dict[str, Any]


@dataclass(frozen=True)
class CallContext:
    run_id: str
    step: str
    key: str
    """Idempotency key for this call."""


def classify(r: httpx.Response) -> None:
    """Raise the right error for a failed response; return for 2xx."""
    if r.is_success:
        return
    msg = f"{r.request.method} {r.request.url.path} -> {r.status_code} {r.text[:200]}"
    if r.status_code in (408, 409, 425, 429) or r.status_code >= 500:
        raise RetryableError(msg)
    raise PermanentError(msg)


class Target:
    """HTTP access to the services' admin APIs, one method per ``Op``."""

    def __init__(
        self,
        services: Mapping[str, str],
        client: httpx.AsyncClient | None = None,
        send_keys: bool = True,
        verify_timeout_s: float = 10.0,
        verify_interval_s: float = 0.2,
        request_timeout_s: float = 10.0,
    ) -> None:
        self._services = {k: v.rstrip("/") for k, v in services.items()}
        self._client = client or httpx.AsyncClient(timeout=request_timeout_s)
        self.send_keys = send_keys
        self._verify_timeout_s = verify_timeout_s
        self._verify_interval_s = verify_interval_s

    async def aclose(self) -> None:
        await self._client.aclose()

    def _base(self, service: str) -> str:
        try:
            return self._services[service]
        except KeyError:
            raise PermanentError(f"unknown service {service!r}") from None

    async def _get(self, service: str, path: str, **params: Any) -> Any:
        try:
            r = await self._client.get(f"{self._base(service)}{path}", params=params)
        except httpx.HTTPError as e:  # connection refused, timeout, reset
            raise RetryableError(f"GET {path}: {type(e).__name__}: {e}") from e
        classify(r)
        return r.json()

    async def _post(self, service: str, path: str, body: JSON | None, ctx: CallContext) -> JSON:
        headers = {"X-Pagerless-Run": ctx.run_id, "X-Pagerless-Step": ctx.step}
        if self.send_keys:
            headers["Idempotency-Key"] = ctx.key
        try:
            r = await self._client.post(f"{self._base(service)}{path}", json=body, headers=headers)
        except httpx.HTTPError as e:
            # The request may or may not have arrived. Retrying is safe only with a key.
            raise RetryableError(f"POST {path}: {type(e).__name__}: {e}") from e
        classify(r)
        out: JSON = r.json()
        out["replayed"] = r.headers.get("Idempotent-Replayed") == "true"
        return out

    async def run(self, op: Op, args: JSON, ctx: CallContext) -> JSON:
        s = str(args["service"])
        if op == "read_status":
            status: JSON = await self._get(s, "/admin/status")
            return status
        if op == "resolve_rollback":
            return await self._resolve_rollback(s, str(args["deploy"]))
        if op == "set_config":
            body = {"version": args["version"], "reason": args.get("reason", "")}
            return await self._post(s, "/admin/config", body, ctx)
        if op == "freeze":
            return await self._post(s, "/admin/freeze", {"frozen": bool(args["frozen"])}, ctx)
        if op == "restart":
            return await self._post(s, "/admin/restart", None, ctx)
        if op == "terminate_transaction":
            return await self._post(s, "/admin/transactions/terminate", None, ctx)
        if op == "scale":
            return await self._post(s, "/admin/scale", {"replicas": int(args["replicas"])}, ctx)
        if op == "page":
            body = {"summary": str(args["summary"]), "severity": args.get("severity", "high")}
            return await self._post(s, "/admin/pages", body, ctx)
        if op == "verify":
            return await self._verify(
                s, dict(args.get("expect", {})), bool(args.get("ready", True))
            )
        raise PermanentError(f"unknown op {op!r}")  # pragma: no cover

    async def _resolve_rollback(self, service: str, deploy: str) -> JSON:
        """The version that was live before ``deploy``."""
        deploys: list[JSON] = await self._get(service, "/admin/deploys", since_s=30 * 86400)
        ids = [d["id"] for d in deploys]
        if deploy not in ids:
            raise PermanentError(f"no deploy {deploy!r} for {service}; known: {ids[-5:]}")
        i = ids.index(deploy)
        if i == 0:
            raise PermanentError(f"{deploy} is the first deploy; nothing to roll back to")
        return {
            "deploy": deploy,
            "from_version": deploys[i]["version"],
            "to_version": deploys[i - 1]["version"],
        }

    async def _verify(self, service: str, expect: JSON, ready: bool) -> JSON:
        """Poll the service status until it matches ``expect`` (and is ready), or fail."""
        deadline = time.monotonic() + self._verify_timeout_s
        last: JSON | str = "no answer"
        while True:
            try:
                status: JSON = await self._get(service, "/admin/status")
                last = status
                ok = all(status.get(k) == v for k, v in expect.items())
                if ok and (not ready or status.get("ready")):
                    return {"ok": True, "status": status}
            except RetryableError as e:
                last = str(e)
            if time.monotonic() >= deadline:
                raise PermanentError(
                    f"verify failed after {self._verify_timeout_s:.0f}s: expected {expect}"
                    f"{' and ready' if ready else ''}, last {last}"
                )
            await asyncio.sleep(self._verify_interval_s)
