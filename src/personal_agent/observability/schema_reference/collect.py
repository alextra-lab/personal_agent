"""Read the live schema of each source and build a :class:`SchemaReference` (FRE-1897).

Every reader takes a small client protocol, so a test passes a fake with a fixture reply. The
readers only read: a mapping read, a catalog read, a schema procedure, a tag search, and a bounded
``terms`` / ``DISTINCT`` query on fields of the allow-list (``policy.CLOSED_SET_FIELDS``).
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import quote

from personal_agent.observability.schema_reference import policy
from personal_agent.observability.schema_reference.reference import (
    FieldSpec,
    SchemaReference,
    SourceKind,
    SourceSpec,
)
from personal_agent.telemetry import get_logger

if TYPE_CHECKING:
    from elasticsearch import AsyncElasticsearch

log = get_logger(__name__)

_PG_TIMEOUT_S = 30.0
_TEMPO_MAX_TAGS = 150
_INDEX_SUFFIX = re.compile(r"-\d{4}[-.]\d{2}(?:[-.]\d{2})?$")
_EVENT_NAME = re.compile(r"[a-z][a-z0-9_]*")


class EsReader(Protocol):
    """The two Elasticsearch reads that the reference needs."""

    async def mapping(self, pattern: str) -> Mapping[str, Any]:
        """Return the ``_mapping`` reply of the indices that match ``pattern``."""
        ...

    async def search(self, indices: Sequence[str], body: Mapping[str, Any]) -> Mapping[str, Any]:
        """Run one ``size: 0`` search on the named indices and return the reply."""
        ...


class PgReader(Protocol):
    """The one Postgres read that the reference needs (an ``asyncpg`` connection fits)."""

    async def fetch(self, query: str, *args: object, timeout: float | None = None) -> Sequence[Any]:
        """Run a read query and return its rows."""
        ...


class Neo4jReader(Protocol):
    """The Neo4j driver: only ``session()`` is used, and only for read transactions."""

    def session(self) -> Any:
        """Open an async session."""
        ...


TempoGet = Callable[[str], Awaitable[Mapping[str, Any]]]
"""Given a path on the Tempo query API, return the decoded JSON reply."""


class AsyncElasticsearchReader:
    """Adapt an ``AsyncElasticsearch`` client to :class:`EsReader`."""

    def __init__(self, client: "AsyncElasticsearch") -> None:
        """Wrap a client.

        Args:
            client: An open client. The caller owns it.
        """
        self._client = client

    async def mapping(self, pattern: str) -> Mapping[str, Any]:
        """Return the ``_mapping`` reply of the indices that match ``pattern``."""
        reply = await self._client.indices.get_mapping(index=pattern, ignore_unavailable=True)
        return dict(reply.body)

    async def search(self, indices: Sequence[str], body: Mapping[str, Any]) -> Mapping[str, Any]:
        """Run one search on the named indices and return the reply."""
        reply = await self._client.search(index=list(indices), ignore_unavailable=True, **body)
        return dict(reply.body)


def _screen_names(types: Mapping[str, str]) -> tuple[dict[str, str], int]:
    """Drop the names that look like personal data and count them."""
    kept = {name: kind for name, kind in types.items() if policy.name_rejection(name) is None}
    return kept, len(types) - len(kept)


def _spec(type_name: str, values: tuple[tuple[str, ...], int, bool] | None) -> FieldSpec:
    """Build a field spec from a type and the screened values of the field, if it has any."""
    if values is None:
        return FieldSpec(type=type_name)
    kept, dropped, over_cap = values
    if over_cap:
        return FieldSpec(type=type_name, values_omitted="over_cap")
    return FieldSpec(type=type_name, values=kept, values_dropped=dropped)


def _closed_set(
    field: str, raw: Sequence[str], *, cap: int | None = None
) -> tuple[tuple[str, ...], int, bool]:
    """Screen the values of one allow-listed field: ``(kept, dropped, over_cap)``."""
    limit = cap if cap is not None else policy.value_cap(field.rsplit(".", 1)[-1])
    if len(raw) > limit:
        return (), 0, True
    kept, dropped = policy.screen_values(raw)
    return kept, dropped, False


# ---------------------------------------------------------------------------
# Elasticsearch
# ---------------------------------------------------------------------------


def family_of(index: str) -> str:
    """Return the index family of a monthly or daily index name.

    Args:
        index: For example ``agent-logs-2026-12`` or ``agent-captains-captures-2026.12.01``.

    Returns:
        The name without its date suffix.
    """
    return _INDEX_SUFFIX.sub("", index)


def mapping_types(mapping_reply: Mapping[str, Any]) -> dict[str, dict[str, set[str]]]:
    """Collect the field types of each index family from a ``_mapping`` reply.

    An object field counts as a field of type ``object`` (``nested`` for a nested field), so an
    object in one index and a scalar in another shows as a clash. Multi-fields (``x.keyword``) are
    left out.

    Args:
        mapping_reply: The decoded reply, index name to ``{"mappings": {...}}``.

    Returns:
        Family to field path to the set of types that the family's indices give it.
    """
    families: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    def walk(properties: object, prefix: str, found: dict[str, set[str]]) -> None:
        if not isinstance(properties, dict):
            return
        for name, spec in properties.items():
            if not isinstance(spec, dict):
                continue
            path = f"{prefix}{name}"
            if "properties" in spec:
                found[path].add(str(spec.get("type", "object")))
                walk(spec["properties"], f"{path}.", found)
            elif "type" in spec:
                found[path].add(str(spec["type"]))

    for index, entry in mapping_reply.items():
        mappings = entry.get("mappings") if isinstance(entry, dict) else None
        if isinstance(mappings, dict):
            walk(mappings.get("properties"), "", families[family_of(index)])
    return {family: dict(paths) for family, paths in families.items()}


async def _es_values(
    reader: EsReader,
    indices: Sequence[str],
    fields: Sequence[str],
    *,
    windowed: bool,
    window_days: int,
) -> dict[str, list[str]]:
    """Read the distinct values of keyword fields, one more than the cap of each."""
    if not fields:
        return {}
    body: dict[str, Any] = {
        "size": 0,
        "track_total_hits": False,
        "timeout": "30s",
        "aggs": {
            f"f{number}": {
                "terms": {"field": field, "size": policy.value_cap(field.rsplit(".", 1)[-1]) + 1}
            }
            for number, field in enumerate(fields)
        },
    }
    if windowed:
        body["query"] = {"range": {"@timestamp": {"gte": f"now-{window_days}d"}}}
    reply = await reader.search(indices, body)
    aggregations = reply.get("aggregations") or {}
    values: dict[str, list[str]] = {}
    for number, field in enumerate(fields):
        buckets = (aggregations.get(f"f{number}") or {}).get("buckets") or []
        values[field] = [str(bucket["key"]) for bucket in buckets]
    return values


async def build_es_sources(reader: EsReader, *, window_days: int) -> dict[str, SourceSpec]:
    """Build the Elasticsearch sources: one per index family of ``agent-*``.

    Args:
        reader: The Elasticsearch reads.
        window_days: Window of the closed-set values of the windowed families.

    Returns:
        Source id (``elasticsearch/<family>``) to its spec.
    """
    reply = {
        index: mapping
        for index, mapping in (await reader.mapping("agent-*")).items()
        if family_of(index) not in policy.EXCLUDED_FAMILIES
    }
    indices_of: dict[str, list[str]] = defaultdict(list)
    for index in reply:
        indices_of[family_of(index)].append(index)
    sources: dict[str, SourceSpec] = {}
    for family, paths in sorted(mapping_types(reply).items()):
        source_id = f"elasticsearch/{family}"
        types, fields_dropped = _screen_names({p: "|".join(sorted(t)) for p, t in paths.items()})
        listed = sorted(
            field
            for field in policy.CLOSED_SET_FIELDS.get(source_id, frozenset())
            if types.get(field) == "keyword"
        )
        raw = await _es_values(
            reader,
            sorted(indices_of[family]),
            listed,
            windowed=family in policy.WINDOWED_FAMILIES,
            window_days=window_days,
        )
        sources[source_id] = SourceSpec(
            kind="elasticsearch",
            fields={
                name: _spec(kind, _closed_set(name, raw[name]) if name in raw else None)
                for name, kind in sorted(types.items())
            },
            fields_dropped=fields_dropped,
        )
    return sources


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------

_PG_COLUMNS = """
select c.relname as table_name, a.attname as column_name,
       format_type(a.atttypid, a.atttypmod) as column_type
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
join pg_attribute a on a.attrelid = c.oid
where n.nspname = 'public' and c.relkind in ('r', 'p') and a.attnum > 0 and not a.attisdropped
order by c.relname, a.attnum
"""


def _quote_pg(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


async def build_postgres_sources(reader: PgReader) -> dict[str, SourceSpec]:
    """Build the Postgres sources: one per table of the ``public`` schema.

    Args:
        reader: A Postgres connection.

    Returns:
        Source id (``postgres/<table>``) to its spec.
    """
    rows = await reader.fetch(_PG_COLUMNS, timeout=_PG_TIMEOUT_S)
    tables: dict[str, dict[str, str]] = defaultdict(dict)
    for row in rows:
        tables[row["table_name"]][row["column_name"]] = row["column_type"]
    sources: dict[str, SourceSpec] = {}
    for table, columns in sorted(tables.items()):
        source_id = f"postgres/{table}"
        if policy.name_rejection(table) is not None:
            continue
        types, fields_dropped = _screen_names(columns)
        fields: dict[str, FieldSpec] = {}
        for column, kind in sorted(types.items()):
            values = None
            if column in policy.CLOSED_SET_FIELDS.get(source_id, frozenset()):
                limit = policy.value_cap(column)
                try:
                    found = await reader.fetch(
                        f"select distinct {_quote_pg(column)}::text as v "
                        f"from {_quote_pg(table)} where {_quote_pg(column)} is not null limit $1",
                        limit + 1,
                        timeout=_PG_TIMEOUT_S,
                    )
                except Exception as exc:  # noqa: BLE001 - one unreadable table keeps its names
                    log.warning(
                        "schema_reference_values_unreadable",
                        source=source_id,
                        error=type(exc).__name__,
                    )
                    fields[column] = FieldSpec(type=kind, values_omitted="unreadable")
                    continue
                values = _closed_set(column, [str(r["v"]) for r in found])
            fields[column] = _spec(kind, values)
        sources[source_id] = SourceSpec(
            kind="postgres", fields=fields, fields_dropped=fields_dropped
        )
    return sources


# ---------------------------------------------------------------------------
# Neo4j
# ---------------------------------------------------------------------------

_NODE_PROPERTIES = (
    "CALL db.schema.nodeTypeProperties() "
    "YIELD nodeLabels, propertyName, propertyTypes RETURN nodeLabels, propertyName, propertyTypes"
)
_REL_PROPERTIES = (
    "CALL db.schema.relTypeProperties() "
    "YIELD relType, propertyName, propertyTypes RETURN relType, propertyName, propertyTypes"
)


async def _neo4j_read(driver: Neo4jReader, query: str, **params: object) -> list[dict[str, Any]]:
    """Run one query in a read transaction."""

    async def work(tx: Any) -> list[dict[str, Any]]:
        result = await tx.run(query, **params)
        return list(await result.data())

    async with driver.session() as session:
        return list(await session.execute_read(work))


def _quote_cypher(identifier: str) -> str:
    return "`" + identifier.replace("`", "``") + "`"


async def build_neo4j_sources(driver: Neo4jReader) -> dict[str, SourceSpec]:
    """Build the Neo4j sources: one per node label and one per relationship type.

    Args:
        driver: A Neo4j driver.

    Returns:
        Source id (``neo4j/node/<Label>`` or ``neo4j/relationship/<TYPE>``) to its spec.
    """
    properties: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for row in await _neo4j_read(driver, _NODE_PROPERTIES):
        for label in row["nodeLabels"]:
            node = properties[f"neo4j/node/{label}"]  # a label without properties still counts
            if row["propertyName"] is not None:
                node[row["propertyName"]].update(row["propertyTypes"] or [])
    for row in await _neo4j_read(driver, _REL_PROPERTIES):
        rel_type = str(row["relType"]).lstrip(":").strip("`")
        relationship = properties[f"neo4j/relationship/{rel_type}"]
        if row["propertyName"] is not None:
            relationship[row["propertyName"]].update(row["propertyTypes"] or [])
    sources: dict[str, SourceSpec] = {}
    for source_id, props in sorted(properties.items()):
        if policy.name_rejection(source_id.rsplit("/", 1)[-1]) is not None:
            continue
        types, fields_dropped = _screen_names({p: "|".join(sorted(t)) for p, t in props.items()})
        fields: dict[str, FieldSpec] = {}
        for prop, kind in sorted(types.items()):
            values = None
            if prop in policy.CLOSED_SET_FIELDS.get(source_id, frozenset()):
                label = source_id.rsplit("/", 1)[-1]
                rows = await _neo4j_read(
                    driver,
                    f"MATCH (n:{_quote_cypher(label)}) WHERE n.{_quote_cypher(prop)} IS NOT NULL "
                    f"RETURN DISTINCT toString(n.{_quote_cypher(prop)}) AS v LIMIT $limit",
                    limit=policy.value_cap(prop) + 1,
                )
                values = _closed_set(prop, [str(r["v"]) for r in rows])
            fields[prop] = _spec(kind, values)
        sources[source_id] = SourceSpec(kind="neo4j", fields=fields, fields_dropped=fields_dropped)
    return sources


# ---------------------------------------------------------------------------
# Tempo
# ---------------------------------------------------------------------------


def tempo_tag_names(tags_reply: Mapping[str, Any]) -> list[str]:
    """Turn a ``/api/v2/search/tags`` reply into TraceQL attribute names.

    Intrinsic names stay bare (``name``, ``kind``). Other names get their scope
    (``span.http.method``). Names with a colon (``span:duration``) are left out: they are aliases.

    Args:
        tags_reply: The decoded reply.

    Returns:
        The sorted names.
    """
    names: set[str] = set()
    for scope in tags_reply.get("scopes") or []:
        scope_name = str(scope.get("name", ""))
        for tag in scope.get("tags") or []:
            if ":" in str(tag):
                continue
            names.add(str(tag) if scope_name == "intrinsic" else f"{scope_name}.{tag}")
    return sorted(names)


async def build_tempo_sources(
    get: TempoGet, *, window_days: int = policy.TEMPO_WINDOW_DAYS, now: float | None = None
) -> dict[str, SourceSpec]:
    """Build the Tempo source: the attributes of the spans, with their types.

    Tempo's tag search reads only the recent blocks unless it gets a window, so the reads pass
    ``start`` and ``end``. The window stays under the retention of the store.

    Args:
        get: Reads a path of the Tempo query API.
        window_days: Days of spans that the tag search covers.
        now: The clock, in Unix seconds. Defaults to the current time.

    Returns:
        ``{"tempo/span": spec}``.
    """
    end = int(now if now is not None else time.time())
    window = f"start={end - window_days * 86400}&end={end}"
    names = tempo_tag_names(await get(f"/api/v2/search/tags?{window}"))[:_TEMPO_MAX_TAGS]
    listed = policy.CLOSED_SET_FIELDS.get("tempo/span", frozenset())
    kept, fields_dropped = _screen_names(dict.fromkeys(names, ""))
    fields: dict[str, FieldSpec] = {}
    for name in sorted(kept):
        reply = await get(f"/api/v2/search/tag/{quote(name, safe='.')}/values?{window}")
        entries = [e for e in reply.get("tagValues") or [] if isinstance(e, dict)]
        kinds = sorted({str(e.get("type", "")) for e in entries if e.get("type")})
        values = None
        if name in listed:
            values = _closed_set(name, [str(e.get("value", "")) for e in entries])
        fields[name] = _spec("|".join(kinds) or "unknown", values)
    return {"tempo/span": SourceSpec(kind="tempo", fields=fields, fields_dropped=fields_dropped)}


# ---------------------------------------------------------------------------
# The code, and the whole reference
# ---------------------------------------------------------------------------


def event_names_in_code() -> tuple[str, ...]:
    """Return the string constants of ``telemetry/events.py`` that look like event names.

    Returns:
        The sorted values.
    """
    from personal_agent.telemetry import events  # noqa: PLC0415

    return tuple(
        sorted(
            {
                value
                for name, value in vars(events).items()
                if name.isupper() and isinstance(value, str) and _EVENT_NAME.fullmatch(value)
            }
        )
    )


async def build_reference(
    *,
    es: EsReader | None,
    pg: PgReader | None,
    neo4j: Neo4jReader | None,
    tempo: TempoGet | None,
    window_days: int = policy.WINDOW_DAYS,
) -> tuple[SchemaReference, tuple[SourceKind, ...]]:
    """Read every source that has a client and build the reference.

    A reader that fails or has no client does not stop the others. Its kind is returned in the
    second value, so the caller does not report its sources as gone.

    Args:
        es: Elasticsearch reads, or ``None``.
        pg: A Postgres connection, or ``None``.
        neo4j: A Neo4j driver, or ``None``.
        tempo: A Tempo reader, or ``None``.
        window_days: Window of the closed-set values.

    Returns:
        The reference, and the kinds that could not be read.
    """
    sources: dict[str, SourceSpec] = {}
    unavailable: list[SourceKind] = []
    steps: list[tuple[SourceKind, Callable[[], Awaitable[dict[str, SourceSpec]]] | None]] = [
        ("elasticsearch", (lambda: build_es_sources(es, window_days=window_days)) if es else None),
        ("postgres", (lambda: build_postgres_sources(pg)) if pg else None),
        ("neo4j", (lambda: build_neo4j_sources(neo4j)) if neo4j else None),
        ("tempo", (lambda: build_tempo_sources(tempo)) if tempo else None),
    ]
    for kind, step in steps:
        if step is None:
            unavailable.append(kind)
            continue
        try:
            sources.update(await step())
        except Exception as exc:  # noqa: BLE001 - one unreadable store must not stop the others
            # The class name only: the message of a driver error can carry a host name.
            log.warning(
                "schema_reference_source_unreadable", source_kind=kind, error=type(exc).__name__
            )
            unavailable.append(kind)
    reference = SchemaReference(
        window_days=window_days, event_names_in_code=event_names_in_code(), sources=sources
    )
    return reference, tuple(unavailable)
