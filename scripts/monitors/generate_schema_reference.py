"""Write ``config/schema_reference/telemetry_schema_reference.yaml`` from the live schema (FRE-1897).

Reads Elasticsearch, Postgres, Neo4j and Tempo (read queries only), and the event names of
``telemetry/events.py``. Writes names, types and closed-set values: the rule is in the header of
the file and in ``personal_agent.observability.schema_reference.policy``. Refuses to write when a
store cannot be read (a partial file would delete that store's sources from the reference) or when
the personal-data scan finds anything.

Run it with read-only credentials where you can: the Elasticsearch user of the process
(``AGENT_ELASTICSEARCH_USERNAME`` / ``AGENT_ELASTICSEARCH_PASSWORD``), a Postgres DSN in the
environment variable that ``--pg-dsn-env`` names, and the Neo4j settings.

Exit codes: ``0`` written, ``1`` the personal-data scan failed, ``70`` a store could not be read.

Usage::

    uv run python -m scripts.monitors.generate_schema_reference
    uv run python -m scripts.monitors.generate_schema_reference --pg-dsn-env GRAFANA_RO_DSN
    uv run python -m scripts.monitors.generate_schema_reference --out /tmp/reference.yaml --tempo-url http://tempo:3200
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx

from personal_agent.observability.schema_reference.collect import (
    AsyncElasticsearchReader,
    EsReader,
    Neo4jReader,
    PgReader,
    TempoGet,
    build_reference,
)
from personal_agent.observability.schema_reference.reference import (
    REFERENCE_PATH,
    dump_yaml,
    personal_data_findings,
)

_EX_PROBE_FAILED = 70


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="generate_schema_reference",
        description="Generate the telemetry schema reference from the live schema (FRE-1897).",
    )
    parser.add_argument("--out", type=Path, default=None, help="Output file (default: committed).")
    parser.add_argument(
        "--pg-dsn-env",
        default=None,
        help="Name of the environment variable that holds a Postgres DSN (default: settings).",
    )
    parser.add_argument("--tempo-url", default=None, help="Tempo query URL (default: settings).")
    return parser.parse_args(argv)


async def generate(
    *,
    es: EsReader | None,
    pg: PgReader | None,
    neo4j: Neo4jReader | None,
    tempo: TempoGet | None,
    out: Path | None,
) -> int:
    """Build the reference from the given readers and write it.

    Args:
        es: Elasticsearch reads, or ``None``.
        pg: A Postgres connection, or ``None``.
        neo4j: A Neo4j driver, or ``None``.
        tempo: A Tempo reader, or ``None``.
        out: The file to write, or ``None`` to print the text (for a test).

    Returns:
        The exit code: ``0`` written, ``1`` the personal-data scan failed, ``70`` a store could
        not be read.
    """
    reference, unavailable = await build_reference(es=es, pg=pg, neo4j=neo4j, tempo=tempo)
    if unavailable:
        sys.stderr.write(f"not written: could not read {', '.join(unavailable)}\n")
        return _EX_PROBE_FAILED
    findings = personal_data_findings(reference)
    if findings:
        sys.stderr.write("not written: the personal-data scan found:\n")
        sys.stderr.writelines(f"  {line}\n" for line in findings)
        return 1
    text = dump_yaml(reference)
    if out is None:
        sys.stdout.write(text)
        return 0
    out.write_text(text, encoding="utf-8")
    sys.stderr.write(f"wrote {out} ({len(reference.sources)} sources)\n")
    return 0


async def _run(args: argparse.Namespace) -> int:
    # Clients only here: the module imports stay light for a test.
    import asyncpg  # type: ignore[import-untyped]  # noqa: PLC0415
    from neo4j import AsyncGraphDatabase  # noqa: PLC0415

    from personal_agent.config import settings  # noqa: PLC0415
    from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn  # noqa: PLC0415
    from personal_agent.telemetry.es_client import build_es_client  # noqa: PLC0415

    dsn = os.environ.get(args.pg_dsn_env, "") if args.pg_dsn_env else settings.database_url
    es = build_es_client()
    pg = None
    driver = None
    http = httpx.AsyncClient(base_url=args.tempo_url or settings.tempo_url, timeout=20.0)

    async def tempo_get(path: str) -> dict[str, object]:
        response = await http.get(path)
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else {}

    try:
        try:
            pg = await asyncpg.connect(_normalize_asyncpg_dsn(dsn), timeout=10.0)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"postgres: not reachable ({type(exc).__name__})\n")
        driver = AsyncGraphDatabase.driver(
            settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
        )
        target = args.out or REFERENCE_PATH
        return await generate(
            es=AsyncElasticsearchReader(es), pg=pg, neo4j=driver, tempo=tempo_get, out=target
        )
    finally:
        await es.close()
        await http.aclose()
        if pg is not None:
            await pg.close()
        if driver is not None:
            await driver.close()


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
