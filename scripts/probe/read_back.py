"""Read one probe turn back with read-only credentials (FRE-1888).

Run it as ``make probe-read TRACE=<trace_id>``. It prints one JSON document:

* ``model_call_completed``: the turn's log events from Elasticsearch (``agent-logs-*``).
* ``reported``: one entry for each ``model_call_completed`` event, with ``role``, ``model`` (the
  requested name), ``response_model`` and ``system_fingerprint`` (what the response itself
  reported), and ``inference_server`` (the server that the catalog routes to, FRE-1972). A key
  that the event does not hold is left out (FRE-1910).
* ``route_traces``: the turn's row from Postgres, without the message preview.
* ``api_costs``: the turn's cost rows from Postgres.
* ``joinability_newest``: the newest result of the hourly joinability probe
  (``agent-monitors-joinability-*``, sorted on ``started_at``, which that index has instead of
  ``@timestamp``). A yellow ``three_way_mismatch`` is benign by design.

Credentials, least privilege:

* Elasticsearch: the user ``seshat_tools_ro`` (read on ``agent-*``). The user name is a constant
  here. The superuser is never used.
* Postgres: the role ``grafana_ro``. It has SELECT on ``route_traces`` and ``api_costs`` and
  no grant on ``sessions`` (``docker/postgres/migrations/0025_grafana_readonly_role.sql``).

Both passwords arrive on **stdin**, one per line: the Elasticsearch password first, the
Postgres password second. The Makefile pipes them from ``pass``. They are never in argv or in
the environment, and they are redacted from every message.

Exit codes: 0 every section read; 1 at least one section failed (it holds an ``error`` key);
2 bad arguments or stdin.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import Sequence
from typing import Any, Final, TextIO

import aiohttp
import asyncpg  # type: ignore[import-untyped]

from scripts.probe.credentials import Redactor

ES_USER: Final = "seshat_tools_ro"
PG_USER: Final = "grafana_ro"
_LOG_INDEX: Final = "agent-logs-*"
# ``agent-monitors-joinability-*`` also matches the ``-substrate-`` indices, whose documents copy
# ``started_at`` but hold no ``outcome``. The dated pattern is the one of the Grafana datasource.
_JOINABILITY_INDEX: Final = "agent-monitors-joinability-2*"
_LOG_EVENT_LIMIT: Final = 50
# A column that holds the user's message text. The read-back never prints it.
_HIDDEN_COLUMNS: Final = frozenset({"user_message_preview"})


class ReadBackInputError(Exception):
    """The stdin of the passwords is malformed. The message holds no value."""


def read_passwords(stream: TextIO) -> tuple[str, str]:
    """Read the Elasticsearch and the Postgres password from two lines of ``stream``.

    Args:
        stream: Usually ``sys.stdin``.

    Returns:
        ``(es_password, pg_password)``.

    Raises:
        ReadBackInputError: A line is missing or empty.
    """
    lines = [line.rstrip("\r\n") for line in stream.read().splitlines()]
    if len(lines) < 2 or not lines[0].strip() or not lines[1].strip():
        raise ReadBackInputError(
            "stdin must hold two non-empty lines: the Elasticsearch password, "
            "then the Postgres password"
        )
    return lines[0], lines[1]


def log_events_query(trace_id: str) -> dict[str, Any]:
    """Build the search body for the turn's ``model_call_completed`` events.

    The ``trace_id`` field of ``agent-logs-*`` is a keyword with 32 lowercase hex characters and
    no dashes, so the query uses that form.

    Args:
        trace_id: The turn's trace id, with or without dashes.

    Returns:
        The Elasticsearch request body.
    """
    trace_id = uuid.UUID(trace_id).hex
    return {
        "size": _LOG_EVENT_LIMIT,
        "sort": [{"@timestamp": "asc"}],
        "query": {
            "bool": {
                "filter": [
                    {"match_phrase": {"trace_id": trace_id}},
                    {
                        "bool": {
                            "should": [
                                {"match_phrase": {"event": "model_call_completed"}},
                                {"match_phrase": {"event_type": "model_call_completed"}},
                            ],
                            "minimum_should_match": 1,
                        }
                    },
                ]
            }
        },
    }


def joinability_query() -> dict[str, Any]:
    """Build the search body for the newest joinability result.

    Returns:
        The Elasticsearch request body. It sorts on ``started_at``.
    """
    return {
        "size": 1,
        "query": {"exists": {"field": "outcome"}},
        "sort": [{"started_at": "desc"}],
        "_source": [
            "started_at",
            "outcome",
            "sampled_session_id",
            "orphans",
            "substrate_checks",
        ],
    }


async def _es_search(
    http: aiohttp.ClientSession,
    es_url: str,
    index: str,
    body: dict[str, Any],
    redact: Redactor,
) -> list[dict[str, Any]]:
    async with http.post(
        f"{es_url}/{index}/_search",
        json=body,
        timeout=aiohttp.ClientTimeout(total=30),
    ) as resp:
        text = await resp.text()
        if resp.status != 200:
            # Redact the whole body first. A secret that straddles the cut would leak its start.
            raise RuntimeError(f"Elasticsearch {index}: HTTP {resp.status}: {redact(text)[:200]}")
    hits = json.loads(text).get("hits", {}).get("hits", [])
    return [hit.get("_source", {}) for hit in hits]


async def _pg_rows(conn: Any, table: str, trace_id: str) -> list[dict[str, Any]]:
    # ``table`` is one of two constants of this module, never user input.
    rows = await conn.fetch(
        f"SELECT * FROM {table} WHERE trace_id = $1::uuid ORDER BY id", trace_id
    )  # noqa: S608
    return [{k: v for k, v in dict(r).items() if k not in _HIDDEN_COLUMNS} for r in rows]


async def read_back(
    trace_id: str,
    *,
    es_password: str,
    pg_password: str,
    es_url: str,
    pg_host: str,
    pg_port: int,
    pg_database: str,
    redact: Redactor,
) -> dict[str, Any]:
    """Read every section. A failed section holds ``{"error": ...}`` and does not stop the rest.

    Args:
        trace_id: The turn's trace id (a UUID).
        es_password: Password of ``seshat_tools_ro``.
        pg_password: Password of ``grafana_ro``.
        es_url: Elasticsearch base URL.
        pg_host: Postgres host.
        pg_port: Postgres port.
        pg_database: Postgres database name.
        redact: Redactor that holds both passwords.

    Returns:
        The document to print.
    """
    out: dict[str, Any] = {"trace_id": trace_id}
    auth = aiohttp.BasicAuth(ES_USER, es_password).encode()
    async with aiohttp.ClientSession(headers={"Authorization": auth}) as http:
        for key, index, body, many in (
            ("model_call_completed", _LOG_INDEX, log_events_query(trace_id), True),
            ("joinability_newest", _JOINABILITY_INDEX, joinability_query(), False),
        ):
            try:
                docs = await _es_search(http, es_url.rstrip("/"), index, body, redact)
                out[key] = docs if many else (docs[0] if docs else None)
            except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError) as exc:
                out[key] = {"error": redact(f"{type(exc).__name__}: {exc}")}
    out["reported"] = reported_models(out.get("model_call_completed"))
    try:
        conn = await asyncpg.connect(
            host=pg_host,
            port=pg_port,
            user=PG_USER,
            password=pg_password,
            database=pg_database,
            timeout=10,
        )
        try:
            out["route_traces"] = await _pg_rows(conn, "route_traces", trace_id)
            out["api_costs"] = await _pg_rows(conn, "api_costs", trace_id)
        finally:
            await conn.close()
    except (OSError, TimeoutError, asyncpg.PostgresError) as exc:
        message = {"error": redact(f"{type(exc).__name__}: {exc}")}
        out.setdefault("route_traces", message)
        out.setdefault("api_costs", message)
    return out


_REPORTED_KEYS: Final = (
    "role",
    "model",
    "response_model",
    "system_fingerprint",
    "inference_server",
)


def reported_models(events: Any) -> list[dict[str, Any]]:
    """List the model and engine fields of the stored ``model_call_completed`` events.

    Args:
        events: The ``model_call_completed`` section: a list of events, or an error dict.

    Returns:
        One dict for each event, with the keys of ``_REPORTED_KEYS`` that the event holds.
        Empty when the section failed.
    """
    if not isinstance(events, list):
        return []
    return [
        {k: event[k] for k in _REPORTED_KEYS if event.get(k) not in (None, "")}
        for event in events
        if isinstance(event, dict)
    ]


def has_error(document: dict[str, Any]) -> bool:
    """Return whether any section of ``document`` failed.

    Args:
        document: The result of :func:`read_back`.

    Returns:
        ``True`` when a section holds an ``error`` key.
    """
    return any(isinstance(v, dict) and "error" in v for v in document.values())


def main(argv: Sequence[str] | None = None, *, stdin: TextIO | None = None) -> int:
    """Run the CLI.

    Args:
        argv: Arguments without the program name. ``None`` reads ``sys.argv``.
        stdin: Stream of the two passwords. ``None`` reads ``sys.stdin``.

    Returns:
        0 when every section was read, 1 when one failed, 2 for bad input.
    """
    parser = argparse.ArgumentParser(
        prog="probe-read", description="Read a probe turn back (FRE-1888)."
    )
    parser.add_argument("--trace", required=True, help="The trace id of the turn (a UUID).")
    parser.add_argument("--es-url", default="http://127.0.0.1:9200")
    parser.add_argument("--pg-host", default="127.0.0.1")
    parser.add_argument("--pg-port", type=int, default=5432)
    parser.add_argument("--pg-database", default="personal_agent")
    args = parser.parse_args(argv)
    try:
        trace_id = str(uuid.UUID(args.trace))
        es_password, pg_password = read_passwords(stdin or sys.stdin)
    except (ValueError, ReadBackInputError) as exc:
        print(f"probe-read: {exc}", file=sys.stderr)
        return 2
    document = asyncio.run(
        read_back(
            trace_id,
            es_password=es_password,
            pg_password=pg_password,
            es_url=args.es_url,
            pg_host=args.pg_host,
            pg_port=args.pg_port,
            pg_database=args.pg_database,
            redact=Redactor((es_password, pg_password)),
        )
    )
    print(json.dumps(document, indent=2, default=str, sort_keys=True))
    return 1 if has_error(document) else 0


if __name__ == "__main__":
    sys.exit(main())
