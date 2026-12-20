"""Persist :class:`SchemaReferenceCheckDoc` instances to Elasticsearch (FRE-1897).

Index name: ``<prefix>-YYYY-MM`` (monthly, FRE-543 convention). The document id is a fresh UUID, so
each run is one document. The caller swallows any raised ``elasticsearch.ApiError``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from personal_agent.observability.schema_reference.result import SchemaReferenceCheckDoc
from personal_agent.telemetry import get_logger

if TYPE_CHECKING:
    from elasticsearch import AsyncElasticsearch

log = get_logger(__name__)


def index_name_for(doc: SchemaReferenceCheckDoc, *, prefix: str) -> str:
    """Compute the monthly index name for a result doc.

    Args:
        doc: The result doc to store.
        prefix: Index prefix (``agent-monitors-schema-reference``).

    Returns:
        The prefix and the UTC month of the run, ``YYYY-MM``.
    """
    return f"{prefix}-{doc.run_at.strftime('%Y-%m')}"


async def write_result(
    es: "AsyncElasticsearch", doc: SchemaReferenceCheckDoc, *, prefix: str
) -> None:
    """Write one result doc to Elasticsearch.

    Args:
        es: Connected client.
        doc: The doc to store.
        prefix: Index prefix from settings.

    Raises:
        elasticsearch.ApiError: The index operation failed.
    """
    doc_id = str(uuid.uuid4())
    index = index_name_for(doc, prefix=prefix)
    await es.index(index=index, id=doc_id, document=doc.model_dump(mode="json"))
    log.info(
        "schema_reference_result_indexed",
        index=index,
        doc_id=doc_id,
        status=doc.status,
        trace_id=doc.trace_id,
        component="schema_reference",
    )


async def newest_run_at(es: "AsyncElasticsearch", *, prefix: str) -> datetime | None:
    """Read the ``run_at`` of the newest result doc (read-only).

    Args:
        es: Connected client.
        prefix: Index prefix from settings.

    Returns:
        The newest run time (UTC), or ``None`` when no index or no doc exists: the check never
        ran.

    Raises:
        elasticsearch.ApiError: The search failed.
    """
    reply = await es.search(
        index=f"{prefix}-*",
        size=1,
        sort=[{"run_at": {"order": "desc", "unmapped_type": "date"}}],
        source_includes=["run_at"],
        ignore_unavailable=True,
        allow_no_indices=True,
    )
    hits = reply["hits"]["hits"]
    if not hits:
        return None
    raw = hits[0].get("_source", {}).get("run_at")
    if not isinstance(raw, str):
        return None
    parsed = datetime.fromisoformat(raw)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
