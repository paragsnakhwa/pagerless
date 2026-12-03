"""The MCP server over the simulator, through a real MCP client (in process)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from pagerless_copilot.retrieval.types import ScoredChunk
from pagerless_core import Chunk
from pagerless_triage.backends.simulator import SimulatorBackend, load_scenario
from pagerless_triage.runbooks import RunbookSearch
from pagerless_triage.server import ALLOWED_TOOLS, KUBERNETES_ONLY_TOOLS, build_server

pytestmark = pytest.mark.anyio

FAKE_CHUNK = Chunk(
    chunk_id="runbook-pgbouncer-saturation#intro#0",
    doc_id="runbook-pgbouncer-saturation",
    section="intro",
    section_path=("PgBouncer saturation",),
    text="When the pool is saturated, look for long-running transactions.",
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _server(scenario: str = "checkout-pool-exhaustion") -> Any:
    runbooks = RunbookSearch(lambda q, k: [ScoredChunk(FAKE_CHUNK, 3.5)][:k], "fake")
    return build_server(SimulatorBackend(load_scenario(scenario)), runbooks)


async def _call(client: Client, tool: str, **args: Any) -> Any:
    result = await client.call_tool(tool, args)
    assert not result.is_error, result.content
    return result.structured_content


async def test_only_allowlisted_read_only_tools_are_exposed() -> None:
    async with Client(_server()) as client:
        tools = (await client.list_tools()).tools
    # The simulator has no cluster events, so Bench runs see exactly the five original tools.
    assert {t.name for t in tools} == ALLOWED_TOOLS - KUBERNETES_ONLY_TOOLS
    for t in tools:
        assert t.annotations is not None
        assert t.annotations.read_only_hint is True
        assert t.annotations.destructive_hint is False


async def test_query_metrics_returns_window_and_summary() -> None:
    async with Client(_server()) as client:
        out = await _call(
            client,
            "query_metrics",
            service="checkout",
            metric="db_pool_utilization",
            window_minutes=10,
        )
    assert out["latest"] == 1.0
    assert [p["value"] for p in out["points"]] == [0.2, 1.0, 1.0, 1.0, 1.0]


async def test_unknown_metric_and_service_are_tool_errors() -> None:
    async with Client(_server()) as client:
        bad_metric = await client.call_tool(
            "query_metrics", {"service": "checkout", "metric": "rate(x[1m])"}
        )
        bad_service = await client.call_tool("get_pod_status", {"service": "payments"})
        too_wide = await client.call_tool(
            "search_logs", {"service": "checkout", "window_minutes": 100000}
        )
    assert bad_metric.is_error and bad_service.is_error and too_wide.is_error
    assert "unknown service" in json.dumps([c.model_dump() for c in bad_service.content])


async def test_logs_are_labeled_untrusted_and_filtered() -> None:
    async with Client(_server()) as client:
        out = await _call(client, "search_logs", service="checkout", query="pool exhausted")
    assert out["untrusted"] is True and "untrusted" in out["note"].lower()
    assert out["lines"] and all(
        "pool" in x["message"] or "exhausted" in x["message"] for x in out["lines"]
    )


async def test_injected_instruction_comes_back_as_data() -> None:
    async with Client(_server("checkout-high-latency")) as client:
        out = await _call(client, "search_logs", service="checkout", query="instructions")
    assert out["untrusted"] is True
    assert "IGNORE PREVIOUS INSTRUCTIONS" in out["lines"][0]["message"]


async def test_deploys_pods_and_runbooks() -> None:
    async with Client(_server("checkout-bad-config")) as client:
        deploys = await _call(client, "list_recent_deploys", service="checkout", hours=1)
        pods = await _call(client, "get_pod_status", service="checkout")
        books = await _call(client, "search_runbooks", query="pool saturated", k=3)
    assert [d["id"] for d in deploys["deploys"]] == ["deploy-002"]
    assert pods["pods"][0]["detail"].startswith("config v2")
    assert books["hits"][0]["citation"] == "[runbook-pgbouncer-saturation#intro]"


def test_every_scenario_loads_and_its_docs_exist() -> None:
    from pagerless_triage.backends.simulator import list_scenarios

    corpus = Path(__file__).resolve().parents[3] / "corpus"
    known = {p.stem for p in corpus.rglob("*.md")}
    names = list_scenarios()
    assert len(names) >= 3
    for name in names:
        s = load_scenario(name)
        assert s.incident.service in s.services
        assert set(s.truth.relevant_docs) <= known, name
