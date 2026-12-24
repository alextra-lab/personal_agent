"""FRE-899 (ADR-0120 T0) -- migration 0049: api_costs.cost_native and cost_currency.

Two ephemeral schemas in the test-stack Postgres:

* schema A holds ``api_costs`` built from the ``CREATE TABLE`` statement in ``init.sql``;
* schema B holds the same statement without the two new columns (the shape before 0049),
  then migration 0049.

The two must have the same columns. Migration 0049 is idempotent, adds nullable columns, and
leaves every existing row with NULL (NULL means the call was billed in USD). Skips cleanly if
the test stack is not running (``make test-infra-up``).
"""

from __future__ import annotations

import re
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn

# FRE-1979: these tests need the test stack (Postgres :5433, Neo4j :7688, Elasticsearch :9201).
# An integration run starts it. A unit run does not, so they are not unit tests.
pytestmark = pytest.mark.integration

_DOCKER_DIR = Path(__file__).resolve().parents[2] / "docker" / "postgres"
_MIGRATION = _DOCKER_DIR / "migrations" / "0049_api_costs_native_cost.sql"

_COLUMNS_SQL = """
    SELECT column_name, data_type, udt_name, character_maximum_length,
           numeric_precision, numeric_scale, is_nullable, column_default
    FROM information_schema.columns
    WHERE table_schema = $1 AND table_name = 'api_costs'
    ORDER BY column_name
"""


def init_sql_api_costs_statement() -> str:
    """Return the ``CREATE TABLE ... api_costs`` statement from ``init.sql``."""
    text = (_DOCKER_DIR / "init.sql").read_text()
    match = re.search(r"CREATE TABLE IF NOT EXISTS api_costs \(.*?\n\);\n", text, flags=re.DOTALL)
    assert match is not None, "api_costs CREATE TABLE not found in init.sql"
    return match.group(0)


def pre_0049_statement() -> str:
    """The init.sql statement without the two FRE-899 columns and their comments."""
    stripped, count = re.subn(
        r",\n(?:\s*--[^\n]*\n)*\s*cost_native [^\n]*\n\s*cost_currency [^\n]*",
        "",
        init_sql_api_costs_statement(),
    )
    assert count == 1, "cost_native and cost_currency not found in the init.sql api_costs statement"
    return stripped


@pytest_asyncio.fixture
async def two_schemas():
    """Yield ``(conn, schema_a, schema_b)``; drop both at teardown."""
    dsn = _normalize_asyncpg_dsn(settings.database_admin_url)
    suffix = uuid4().hex[:8]
    schema_a, schema_b = f"mig899_init_{suffix}", f"mig899_chain_{suffix}"
    try:
        conn = await asyncpg.connect(dsn, timeout=5)
    except Exception as exc:  # pragma: no cover - environment guard
        pytest.skip(f"test-stack Postgres unavailable ({exc}); run `make test-infra-up`")
    try:
        await conn.execute(f"CREATE SCHEMA {schema_a}")
        await conn.execute(f"CREATE SCHEMA {schema_b}")
        yield conn, schema_a, schema_b
    finally:
        await conn.execute("SET search_path TO public")
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema_a} CASCADE")
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema_b} CASCADE")
        await conn.close()


async def _columns(conn: asyncpg.Connection, schema: str) -> list[object]:
    # A serial default names its sequence with the schema: compare without that prefix.
    return [
        tuple(v.replace(f"{schema}.", "") if isinstance(v, str) else v for v in r.values())
        for r in await conn.fetch(_COLUMNS_SQL, schema)
    ]


async def _chain(conn: asyncpg.Connection, schema: str) -> None:
    await conn.execute(f"SET search_path TO {schema}")
    await conn.execute(pre_0049_statement())
    await conn.execute(_MIGRATION.read_text())


@pytest.mark.asyncio
async def test_migration_matches_init_sql(two_schemas) -> None:
    """The migration yields the same columns as the init.sql statement."""
    conn, schema_a, schema_b = two_schemas
    await conn.execute(f"SET search_path TO {schema_a}")
    await conn.execute(init_sql_api_costs_statement())
    await _chain(conn, schema_b)

    from_init = await _columns(conn, schema_a)
    assert await _columns(conn, schema_b) == from_init
    by_name = {row[0]: row for row in from_init}
    # (data_type, udt, char_len, num_precision, num_scale, nullable, default)
    assert by_name["cost_native"][1:] == ("numeric", "numeric", None, 18, 12, "YES", None)
    assert by_name["cost_currency"][1:] == (
        "character varying",
        "varchar",
        3,
        None,
        None,
        "YES",
        None,
    )


@pytest.mark.asyncio
async def test_migration_0049_is_idempotent(two_schemas) -> None:
    """Running the migration twice changes nothing."""
    conn, _schema_a, schema_b = two_schemas
    await _chain(conn, schema_b)
    before = await _columns(conn, schema_b)
    await conn.execute(_MIGRATION.read_text())
    assert await _columns(conn, schema_b) == before


@pytest.mark.asyncio
async def test_existing_rows_keep_null_native_cost(two_schemas) -> None:
    """A row from before the migration keeps NULL (billed in USD)."""
    conn, _schema_a, schema_b = two_schemas
    await conn.execute(f"SET search_path TO {schema_b}")
    await conn.execute(pre_0049_statement())
    await conn.execute(
        "INSERT INTO api_costs (provider, model, cost_usd, trace_id)"
        " VALUES ('anthropic', 'm', 0.5, gen_random_uuid())"
    )
    await conn.execute(_MIGRATION.read_text())
    row = await conn.fetchrow("SELECT cost_usd, cost_native, cost_currency FROM api_costs")
    assert row["cost_native"] is None
    assert row["cost_currency"] is None
    assert float(row["cost_usd"]) == 0.5
