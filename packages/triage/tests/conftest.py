"""Postgres for the durable-execution tests.

``PAGERLESS_TEST_PG_DSN`` if set (CI uses a Postgres service container); otherwise a
throwaway local cluster if ``initdb`` is installed; otherwise those tests are skipped.
Each test gets its own schema, so tests don't see each other's runs.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest

from pagerless_triage.execution.pg import find_pg_bin, temporary_postgres
from pagerless_triage.execution.store import ActionStore


@pytest.fixture(scope="session")
def pg_dsn() -> Iterator[str]:
    if dsn := os.environ.get("PAGERLESS_TEST_PG_DSN"):
        yield dsn
        return
    if find_pg_bin() is None:
        pytest.skip("no Postgres: set PAGERLESS_TEST_PG_DSN or install postgresql")
    with temporary_postgres(port=54331) as dsn:
        yield dsn


@pytest.fixture
async def store(pg_dsn: str) -> AsyncIterator[ActionStore]:
    schema = f"t_{uuid.uuid4().hex[:10]}"
    s = await ActionStore.connect(pg_dsn, schema=schema)
    await s.migrate()
    yield s
    await s.close()
