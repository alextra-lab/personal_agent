"""FRE-674 -- migration 0062: sessions.visibility.

Two ephemeral schemas in the test-stack Postgres: schema A holds ``sessions`` from ``init.sql``;
schema B holds the statement without the column (the shape before 0062), then the migration.
Both must have the same columns and checks. The migration is idempotent, it makes every
existing conversation private, and the database refuses a null and any value but the two.
Skips if the test stack is not running (``make test-infra-up``).
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn
from tests.migrations.test_0034_sessions_seshat_effort_migration import (
    _CHECKS_SQL,
    _COLUMNS_SQL,
    init_sql_sessions_statement,
    pre_0062_statement,
)

pytestmark = pytest.mark.integration

_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "docker"
    / "postgres"
    / "migrations"
    / "0062_sessions_visibility.sql"
)


@pytest_asyncio.fixture
async def two_schemas():
    """Yield ``(conn, schema_a, schema_b)``; drop both at teardown."""
    dsn = _normalize_asyncpg_dsn(settings.database_admin_url)
    suffix = uuid4().hex[:8]
    schema_a, schema_b = f"mig674_init_{suffix}", f"mig674_chain_{suffix}"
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


async def _shape(conn: asyncpg.Connection, schema: str) -> tuple[list[object], list[object]]:
    columns = [tuple(r.values()) for r in await conn.fetch(_COLUMNS_SQL, schema)]
    checks = [tuple(r.values()) for r in await conn.fetch(_CHECKS_SQL, schema)]
    return columns, checks


@pytest.mark.asyncio
async def test_migration_matches_init_sql(two_schemas) -> None:
    conn, schema_a, schema_b = two_schemas
    await conn.execute(f"SET search_path TO {schema_a}")
    await conn.execute(init_sql_sessions_statement())
    await conn.execute(f"SET search_path TO {schema_b}")
    await conn.execute(pre_0062_statement())
    await conn.execute(_MIGRATION.read_text())
    # init.sql is the state after every migration, so the column that came later (0067) is added too.
    await conn.execute((_MIGRATION.parent / "0067_sessions_outline.sql").read_text())

    from_init = await _shape(conn, schema_a)
    assert await _shape(conn, schema_b) == from_init
    column = next(row for row in from_init[0] if row[0] == "visibility")
    assert column[1:5] == ("character varying", "varchar", 16, "NO")
    assert "private" in str(column[5])


@pytest.mark.asyncio
async def test_migration_is_idempotent_and_makes_old_conversations_private(two_schemas) -> None:
    conn, _schema_a, schema_b = two_schemas
    await conn.execute(f"SET search_path TO {schema_b}")
    await conn.execute(pre_0062_statement())
    await conn.execute("INSERT INTO sessions (user_id) VALUES (gen_random_uuid())")
    await conn.execute(_MIGRATION.read_text())
    before = await _shape(conn, schema_b)
    await conn.execute(_MIGRATION.read_text())
    assert await _shape(conn, schema_b) == before
    assert await conn.fetchval("SELECT visibility FROM sessions") == "private"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "public", "private:x", ""])
async def test_the_database_refuses_a_null_and_any_other_value(two_schemas, value) -> None:
    conn, _schema_a, schema_b = two_schemas
    await conn.execute(f"SET search_path TO {schema_b}")
    await conn.execute(pre_0062_statement())
    await conn.execute(_MIGRATION.read_text())
    expected = asyncpg.NotNullViolationError if value is None else asyncpg.CheckViolationError
    with pytest.raises(expected):
        await conn.execute(
            "INSERT INTO sessions (user_id, visibility) VALUES (gen_random_uuid(), $1)", value
        )
    # The two good values, as the negative twin of the refusals above.
    for good in ("private", "group"):
        await conn.execute(
            "INSERT INTO sessions (user_id, visibility) VALUES (gen_random_uuid(), $1)", good
        )
