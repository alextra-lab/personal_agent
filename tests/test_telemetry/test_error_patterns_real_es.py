"""get_error_patterns on documents of the real shape, in the test Elasticsearch (FRE-1173).

The mock tests of ``get_error_patterns`` handed it buckets and a ``field_caps`` answer that
named a field ``event``. The log writer stores the event name under ``event_type`` and never
writes ``event`` (the index template still maps it, so ``field_caps`` lists it and the field
guard of FRE-1108 passed). The composite aggregation grouped on ``event`` and dropped every
document, so the monitor returned a confident zero.

This test writes its documents with the real writer (``ElasticsearchLogger.log_event``), into an
index that has the mappings of ``docker/elasticsearch/index-template.json``, and runs the real
query against it. Nothing in the query is mocked.
"""

from __future__ import annotations

import json
import pathlib
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from elasticsearch import AsyncElasticsearch

from personal_agent.telemetry.error_monitor import WARNING_EVENT_ALLOWLIST
from personal_agent.telemetry.es_logger import ElasticsearchLogger
from personal_agent.telemetry.queries import TelemetryQueries

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_TEMPLATE = pathlib.Path("docker/elasticsearch/index-template.json")
_ALLOWED_WARNING = sorted(WARNING_EVENT_ALLOWLIST)[0]


@pytest_asyncio.fixture
async def es_setup() -> AsyncIterator[tuple[ElasticsearchLogger, TelemetryQueries, str]]:
    """A private index family with the production mappings, and a logger and a query on it."""
    client = AsyncElasticsearch("http://localhost:9201")
    try:
        await client.info()
    except Exception:
        await client.close()
        pytest.skip("Elasticsearch not reachable on port 9201")

    prefix = f"agent-logs-fre1173-{uuid.uuid4().hex[:8]}"
    index = f"{prefix}-2026-12"
    template = json.loads(_TEMPLATE.read_text(encoding="utf-8"))["template"]
    await client.indices.create(
        index=index,
        mappings=template["mappings"],
        settings={"number_of_shards": 1, "number_of_replicas": 0},
    )
    es_logger = ElasticsearchLogger()
    es_logger.client = client
    queries = TelemetryQueries(es_client=client)
    queries._logs_index_prefix = prefix
    try:
        yield es_logger, queries, index
    finally:
        await client.indices.delete(index=index, ignore_unavailable=True)
        await client.close()


async def _write(
    es_logger: ElasticsearchLogger,
    index: str,
    event_type: str,
    level: str,
    count: int,
    **fields: object,
) -> None:
    """Write ``count`` documents of one event with the real writer."""
    for n in range(count):
        await es_logger.log_event(
            event_type,
            {"level": level, "component": "tools.fetch_url", **fields},
            trace_id=f"trace-{event_type}-{n}",
            index=index,
        )


async def test_clusters_are_found_on_real_documents(
    es_setup: tuple[ElasticsearchLogger, TelemetryQueries, str],
) -> None:
    """Errors and allow-listed warnings cluster by event_type; everything else stays out."""
    es_logger, queries, index = es_setup
    # Two qualifying clusters: one error with an exception type, one allow-listed warning.
    await _write(
        es_logger,
        index,
        "fetch_url_timeout",
        "ERROR",
        6,
        error_type="TimeoutError",
        error="read timed out",
    )
    await _write(es_logger, index, _ALLOWED_WARNING, "WARNING", 5)
    # Four documents that must not form a cluster.
    await _write(es_logger, index, "fetch_url_slow", "ERROR", 3)  # below the minimum
    await _write(es_logger, index, "some_other_warning", "WARNING", 6)  # not on the allow-list
    await _write(es_logger, index, "fetch_url_ok", "INFO", 6)  # not an error
    await _write(es_logger, index, "probe_failure", "ERROR", 6, probe_turn=True)  # a probe turn
    await es_logger.client.indices.refresh(index=index)  # type: ignore[union-attr]

    clusters = await queries.get_error_patterns(
        window_hours=24, min_occurrences=5, warning_allowlist=WARNING_EVENT_ALLOWLIST
    )

    found = {(c.event_name, c.level, c.error_type, c.occurrences) for c in clusters}
    assert found == {
        ("fetch_url_timeout", "ERROR", "TimeoutError", 6),
        (_ALLOWED_WARNING, "WARNING", "<no_exc>", 5),
    }
    error_cluster = next(c for c in clusters if c.level == "ERROR")
    assert error_cluster.component == "tools.fetch_url"
    assert error_cluster.sample_messages == ("read timed out",)
    assert len(error_cluster.sample_trace_ids) == 5
