"""Fixture readers for the schema-reference tests (FRE-1897). No network, no store."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

#: Two months of ``agent-logs``: ``applied`` clashes (long / boolean), ``details`` is an object in
#: one month and a scalar in the other, ``city`` is a low-cardinality field that is not allow-listed.
ES_MAPPING: dict[str, Any] = {
    "agent-logs-2026-11": {
        "mappings": {
            "properties": {
                "@timestamp": {"type": "date"},
                "event_type": {"type": "keyword"},
                "level": {"type": "keyword"},
                "city": {"type": "keyword"},
                "applied": {"type": "long"},
                "details": {"properties": {"count": {"type": "long"}}},
                "message": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
            }
        }
    },
    "agent-logs-2026-12": {
        "mappings": {
            "properties": {
                "@timestamp": {"type": "date"},
                "event_type": {"type": "keyword"},
                "level": {"type": "keyword"},
                "city": {"type": "keyword"},
                "applied": {"type": "boolean"},
                "details": {"type": "keyword"},
            }
        }
    },
    "agent-monitors-slm-health-2026-12": {
        "mappings": {"properties": {"probed_at": {"type": "date"}, "status": {"type": "keyword"}}}
    },
    "agent-captains-captures-2026-12": {
        "mappings": {"properties": {"outcome": {"type": "keyword"}}}
    },
    "agent-captains-captures-subagents-2026-12": {
        "mappings": {"properties": {"stop_reason": {"type": "keyword"}}}
    },
}

#: (family, field) -> the values that the fake ``terms`` aggregation returns.
ES_VALUES: dict[tuple[str, str], list[str]] = {
    ("agent-logs", "event_type"): [
        "task_started",
        "task_failed",
        "/" + "home" + "/someone/x",
        "a@b.org",
    ],
    ("agent-logs", "level"): ["INFO", "ERROR"],
    ("agent-logs", "city"): ["Paris", "Lyon"],
    ("agent-monitors-slm-health", "status"): ["up", "down"],
    ("agent-captains-captures", "outcome"): ["completed"],
    ("agent-captains-captures-subagents", "stop_reason"): ["cap"],
}


class FakeEs:
    """An ``EsReader`` over fixtures. It records each search."""

    def __init__(self, mapping: Mapping[str, Any] = ES_MAPPING) -> None:
        self.mapping_reply = mapping
        self.searches: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self.values: dict[tuple[str, str], list[str]] = dict(ES_VALUES)

    async def mapping(self, pattern: str) -> Mapping[str, Any]:
        return self.mapping_reply

    async def search(self, indices: Sequence[str], body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.searches.append((tuple(indices), dict(body)))
        family = re.sub(r"-\d{4}-\d{2}$", "", indices[0])
        aggregations: dict[str, Any] = {}
        for name, agg in body["aggs"].items():
            found = self.values.get((family, agg["terms"]["field"]), [])
            aggregations[name] = {"buckets": [{"key": v} for v in found[: agg["terms"]["size"]]]}
        return {"aggregations": aggregations}


PG_COLUMNS = [
    ("api_costs", "provider", "character varying(50)"),
    ("api_costs", "cost_usd", "numeric(18,12)"),
    ("users", "email", "text"),
    ("users", "display_name", "text"),
    ("sessions", "mode", "character varying(20)"),
    ("sessions", "city", "text"),
    ("dev_jobs", "state", "text"),
]
PG_VALUES: dict[tuple[str, str], list[str]] = {
    ("api_costs", "provider"): ["anthropic", "openai"],
    ("users", "display_name"): ["Someone"],
    ("sessions", "mode"): ["NORMAL", "ALERT"],
    ("sessions", "city"): ["Paris"],
}


class FakePg:
    """A ``PgReader`` over fixtures. ``dev_jobs`` raises a privilege error."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def fetch(
        self, query: str, *args: object, timeout: float | None = None
    ) -> list[dict[str, Any]]:
        self.queries.append(query)
        if "pg_class" in query:
            return [{"table_name": t, "column_name": c, "column_type": k} for t, c, k in PG_COLUMNS]
        match = re.search(r'select distinct "(\w+)"::text as v from "(\w+)"', query)
        assert match, query
        column, table = match.groups()
        if table == "dev_jobs":
            raise PermissionError("permission denied")
        return [{"v": v} for v in PG_VALUES.get((table, column), [])[: int(str(args[0]))]]


NEO4J_NODE_ROWS: list[dict[str, Any]] = [
    {
        "nodeLabels": ["Entity", "Person"],
        "propertyName": "entity_type",
        "propertyTypes": ["String"],
    },
    {"nodeLabels": ["Entity"], "propertyName": "entity_type", "propertyTypes": ["String"]},
    {"nodeLabels": ["Entity"], "propertyName": "mention_count", "propertyTypes": ["Long"]},
    {"nodeLabels": ["Location"], "propertyName": "city", "propertyTypes": ["String"]},
    {"nodeLabels": ["Agent"], "propertyName": None, "propertyTypes": None},
]
NEO4J_REL_ROWS: list[dict[str, Any]] = [
    {"relType": ":`USES`", "propertyName": "weight", "propertyTypes": ["Double"]},
    {"relType": ":`NEXT`", "propertyName": None, "propertyTypes": None},
]


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def data(self) -> list[dict[str, Any]]:
        return self._rows


class _Tx:
    def __init__(self, queries: list[str]) -> None:
        self._queries = queries

    async def run(self, query: str, **params: object) -> _Result:
        self._queries.append(query)
        if "nodeTypeProperties" in query:
            return _Result(NEO4J_NODE_ROWS)
        if "relTypeProperties" in query:
            return _Result(NEO4J_REL_ROWS)
        if "n.`entity_type`" in query:
            return _Result([{"v": "Organization"}, {"v": "Person"}])
        raise AssertionError(f"unexpected query: {query}")


class _Session:
    def __init__(self, queries: list[str]) -> None:
        self._queries = queries

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute_read(self, work: Any) -> Any:
        return await work(_Tx(self._queries))


class FakeNeo4j:
    """A ``Neo4jReader`` over fixtures. Only read transactions exist."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def session(self) -> _Session:
        return _Session(self.queries)


TEMPO_TAGS = {
    "scopes": [
        {"name": "intrinsic", "tags": ["name", "kind", "span:duration"]},
        {"name": "resource", "tags": ["service.name"]},
        {"name": "span", "tags": ["personal_agent.kind", "http.status_code", "url.full"]},
    ]
}
TEMPO_VALUES = {
    "/api/v2/search/tag/name/values": [("string", "GET /health"), ("string", "chat")],
    "/api/v2/search/tag/kind/values": [("keyword", "server")],
    "/api/v2/search/tag/resource.service.name/values": [("string", "svc-a"), ("string", "svc-b")],
    "/api/v2/search/tag/span.personal_agent.kind/values": [("string", "system:startup")],
    "/api/v2/search/tag/span.http.status_code/values": [("int", "200"), ("int", "404")],
    "/api/v2/search/tag/span.url.full/values": [("string", "http://example.org/x")],
}


TEMPO_REQUESTS: list[str] = []


async def fake_tempo_get(path: str) -> Mapping[str, Any]:
    """Answer a Tempo path. The query string (the window) is recorded and ignored."""
    TEMPO_REQUESTS.append(path)
    route = path.split("?", 1)[0]
    if route == "/api/v2/search/tags":
        return TEMPO_TAGS
    return {"tagValues": [{"type": t, "value": v} for t, v in TEMPO_VALUES[route]]}
