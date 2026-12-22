"""Run the schema-reference check from the brainstem scheduler (FRE-1897).

Mirrors the delivery-ratio runner: it takes the scheduler's Elasticsearch client, opens short-lived
Postgres, Neo4j and Tempo clients, reads the live schema, compares it with the committed file and
writes one result doc. A store that cannot be read is named in the doc and does not stop the run.
Any failure is logged and swallowed: the scheduler must not crash because a check failed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from personal_agent.config.settings import get_settings
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn
from personal_agent.observability import outage_latch
from personal_agent.observability.schema_reference import policy
from personal_agent.observability.schema_reference.collect import (
    AsyncElasticsearchReader,
    build_reference,
)
from personal_agent.observability.schema_reference.drift import compare
from personal_agent.observability.schema_reference.reference import REFERENCE_PATH, load_reference
from personal_agent.observability.schema_reference.result import (
    SchemaReferenceCheckDoc,
    from_drift,
    unreadable,
)
from personal_agent.observability.schema_reference.sink import write_result
from personal_agent.security import create_guarded_http_client
from personal_agent.telemetry import get_logger
from personal_agent.telemetry.spans import close_root_span, open_root_span
from personal_agent.telemetry.trace import SystemTraceContext
from personal_agent.tools.telemetry_query import ALLOWED_FIELDS

if TYPE_CHECKING:
    from elasticsearch import AsyncElasticsearch
    from opentelemetry.trace import Tracer

log = get_logger(__name__)

_PG_CONNECT_TIMEOUT_SECONDS = 10.0
_TEMPO_TIMEOUT_SECONDS = 20.0


async def run_scheduled_schema_reference_check(
    *,
    es_client: "AsyncElasticsearch | None",
    tracer: "Tracer | None" = None,
    reference_path: Path = REFERENCE_PATH,
) -> SchemaReferenceCheckDoc | None:
    """Run one schema-reference check from the brainstem scheduler.

    Args:
        es_client: The scheduler's open client. The check writes its result there, so a missing
            client means that it cannot run.
        tracer: Tracer for the root span. Defaults to the process-wide tracer.
        reference_path: The committed reference. Tests pass a fixture.

    Returns:
        The result doc, or ``None`` when the check is disabled or has no client. The caller
        advances its last-run time only on a doc.
    """
    settings = get_settings()
    if not settings.schema_reference_check_enabled:
        return None

    span, token, cv_tokens = open_root_span("schema_reference_check", tracer=tracer)
    pg_conn: Any = None
    neo4j_driver: Any = None
    http: httpx.AsyncClient | None = None
    try:
        ctx = SystemTraceContext.new("schema_reference_check")
        if es_client is None:
            # Once per outage, not per retry (FRE-1851).
            if outage_latch.first_miss("schema_reference_check_skipped_no_es_client"):
                log.warning(
                    "schema_reference_check_skipped_no_es_client",
                    trace_id=ctx.trace_id,
                    component="schema_reference",
                )
            return None
        outage_latch.present("schema_reference_check_skipped_no_es_client")
        pg_conn = await _open_pg_conn()
        neo4j_driver = _open_neo4j_driver()
        http = create_guarded_http_client(
            base_url=settings.tempo_url, timeout=_TEMPO_TIMEOUT_SECONDS
        )

        try:
            committed = load_reference(reference_path)
        except Exception as exc:  # noqa: BLE001 - a bad file is a result, not a crash
            log.warning(
                "schema_reference_unreadable",
                error=type(exc).__name__,
                trace_id=ctx.trace_id,
                component="schema_reference",
            )
            doc = unreadable(
                run_at=datetime.now(timezone.utc),
                window_days=policy.WINDOW_DAYS,
                trace_id=ctx.trace_id,
            )
        else:
            live, unavailable = await build_reference(
                es=AsyncElasticsearchReader(es_client),
                pg=pg_conn,
                neo4j=neo4j_driver,
                tempo=_tempo_get(http),
                window_days=committed.window_days,
            )
            drift = compare(committed, live, unavailable=unavailable, allowed_fields=ALLOWED_FIELDS)
            doc = from_drift(
                drift,
                run_at=datetime.now(timezone.utc),
                window_days=committed.window_days,
                trace_id=ctx.trace_id,
            )
        log.info(
            "schema_reference_check_completed",
            status=doc.status,
            drift_count=doc.drift_count,
            type_clash_count=doc.type_clash_count,
            unavailable=list(doc.unavailable),
            trace_id=ctx.trace_id,
            component="schema_reference",
        )
        try:
            await write_result(es_client, doc, prefix=settings.schema_reference_check_index_prefix)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "schema_reference_es_write_failed",
                error=str(exc),
                trace_id=ctx.trace_id,
                component="schema_reference",
            )
        return doc
    finally:
        try:
            await _close(pg_conn, neo4j_driver, http)
        finally:
            close_root_span(span, token, cv_tokens)


def _tempo_get(client: httpx.AsyncClient) -> Callable[[str], Awaitable[Mapping[str, Any]]]:
    """Return a reader of the Tempo query API over an open client."""

    async def get(path: str) -> Mapping[str, Any]:
        response = await client.get(path)
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else {}

    return get


async def _open_pg_conn() -> Any | None:
    """Open a short-lived asyncpg connection, or return ``None`` when it fails."""
    settings = get_settings()
    try:
        import asyncpg  # type: ignore[import-untyped]  # noqa: PLC0415

        dsn = _normalize_asyncpg_dsn(settings.database_url)
        return await asyncpg.connect(dsn, timeout=_PG_CONNECT_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "schema_reference_pg_connect_failed",
            error=type(exc).__name__,
            component="schema_reference",
        )
        return None


def _open_neo4j_driver() -> Any | None:
    """Open a Neo4j driver, or return ``None`` when it fails."""
    settings = get_settings()
    try:
        from neo4j import AsyncGraphDatabase  # noqa: PLC0415

        return AsyncGraphDatabase.driver(
            settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "schema_reference_neo4j_open_failed",
            error=type(exc).__name__,
            component="schema_reference",
        )
        return None


async def _close(pg_conn: Any, neo4j_driver: Any, http: httpx.AsyncClient | None) -> None:
    """Close each client on its own, so one failure does not leak the others."""
    for name, closer in (
        ("pg", pg_conn.close if pg_conn is not None else None),
        ("neo4j", neo4j_driver.close if neo4j_driver is not None else None),
        ("tempo", http.aclose if http is not None else None),
    ):
        if closer is None:
            continue
        try:
            await closer()
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "schema_reference_close_failed",
                client=name,
                error=type(exc).__name__,
                component="schema_reference",
            )
