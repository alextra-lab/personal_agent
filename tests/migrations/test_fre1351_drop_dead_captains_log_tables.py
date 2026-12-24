# ruff: noqa: D103
"""FRE-1351 -- the two dead Postgres tables ``captains_log_captures`` / ``captains_log_reflections``.

Nothing ever wrote a row to them. The real Captain's Log store is JSON files on disk plus
Elasticsearch. The same two names are the ``data_type`` names of that store in
``telemetry/lifecycle*.py`` and the scheduler: those stay.

Source tests (no database) guard the text of ``init.sql`` and migration 0056, and that no code in
``src`` or ``scripts`` queries the tables. The integration tests run the migration in a scratch
database of the test stack: it drops empty tables, it refuses when a table has a row, and it can
run twice.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn

_REPO = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO / "docker" / "postgres" / "migrations" / "0056_drop_dead_captains_log_tables.sql"
_TABLES = ("captains_log_captures", "captains_log_reflections")

# The schema as init.sql created it before FRE-1351.
_OLD_SCHEMA = """
CREATE TABLE captains_log_captures (
    id BIGSERIAL PRIMARY KEY,
    trace_id UUID NOT NULL UNIQUE,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    user_message TEXT
);
CREATE INDEX idx_captures_timestamp ON captains_log_captures(timestamp DESC);
CREATE TABLE captains_log_reflections (
    id BIGSERIAL PRIMARY KEY,
    trace_id UUID NOT NULL REFERENCES captains_log_captures(trace_id),
    reflection_timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    rationale TEXT
);
CREATE INDEX idx_reflections_timestamp ON captains_log_reflections(reflection_timestamp DESC);
"""


def _code(path: Path) -> str:
    return "\n".join(
        line for line in path.read_text().splitlines() if not line.lstrip().startswith("--")
    )


def test_init_sql_creates_neither_table_nor_their_indexes() -> None:
    sql = _code(_REPO / "docker" / "postgres" / "init.sql")
    for table in _TABLES:
        assert table not in sql
    assert "idx_captures_timestamp" not in sql
    assert "idx_reflections_timestamp" not in sql


def test_no_grant_in_any_migration_names_the_tables() -> None:
    """Dropping a table drops its grants. 0025 only names the tables in a comment."""
    for path in sorted((_REPO / "docker" / "postgres" / "migrations").glob("*.sql")):
        if path == _MIGRATION:
            continue
        code = _code(path)
        for table in _TABLES:
            assert table not in code, f"{path.name} still names {table} in code"


def test_migration_is_one_transaction_with_a_row_count_guard_and_no_cascade() -> None:
    text = _MIGRATION.read_text()
    code = _code(_MIGRATION)
    assert "\nBEGIN;\n" in text and text.rstrip().endswith("COMMIT;")
    assert "RAISE EXCEPTION" in code
    assert "count(*)" in code.lower()
    assert "CASCADE" not in code.upper()
    # The reflections table has a foreign key to the captures table: drop it first.
    assert code.index("DROP TABLE IF EXISTS captains_log_reflections") < code.index(
        "DROP TABLE IF EXISTS captains_log_captures"
    )
    assert "AGENT_DATABASE_ADMIN_URL" in text
    assert "ON_ERROR_STOP" in text


_SQL_USE = re.compile(
    r"\b(?:FROM|INTO|UPDATE|JOIN|TABLE)\s+(?:public\.)?captains_log_(?:captures|reflections)\b",
    re.IGNORECASE,
)


def test_no_code_queries_the_dropped_tables() -> None:
    """The names stay in src as lifecycle data_type labels. No SQL may use them."""
    hits = []
    for root in ("src", "scripts"):
        for path in (_REPO / root).rglob("*.py"):
            for number, line in enumerate(path.read_text().splitlines(), start=1):
                if _SQL_USE.search(line) or re.search(
                    r'\(\s*"captains_log_(?:captures|reflections)"\s*,\s*"trace_id"', line
                ):
                    hits.append(f"{path.relative_to(_REPO)}:{number}")
    assert hits == []


# --- integration: the migration against a scratch database ----------------------------------


@pytest_asyncio.fixture
async def scratch() -> AsyncIterator[asyncpg.Connection]:
    """Yield a connection, as ``agent``, to a scratch database that holds the old schema."""
    admin_dsn = _normalize_asyncpg_dsn(settings.database_admin_url)
    name = f"fre1351_mig_{uuid4().hex[:8]}"
    try:
        admin = await asyncpg.connect(admin_dsn, timeout=5)
    except Exception as exc:  # noqa: BLE001 - environment guard
        pytest.skip(f"test-stack Postgres unavailable ({exc}); run `make test-infra-up`")
    await admin.execute(f'CREATE DATABASE "{name}" OWNER agent')
    conn = await asyncpg.connect(admin_dsn.rsplit("/", 1)[0] + f"/{name}", timeout=5)
    try:
        await conn.execute(_OLD_SCHEMA)
        yield conn
    finally:
        await conn.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


async def _exists(conn: asyncpg.Connection, table: str) -> bool:
    return bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{table}"))


@pytest.mark.integration
@pytest.mark.asyncio
async def test_migration_drops_both_empty_tables_and_is_idempotent(
    scratch: asyncpg.Connection,
) -> None:
    await scratch.execute(_MIGRATION.read_text())
    for table in _TABLES:
        assert not await _exists(scratch, table)
    await scratch.execute(_MIGRATION.read_text())  # second run: nothing to drop, no error


async def _refused(conn: asyncpg.Connection) -> None:
    with pytest.raises(asyncpg.RaiseError, match="captains_log"):
        await conn.execute(_MIGRATION.read_text())
    await conn.execute("ROLLBACK")  # psql ends the failed transaction the same way at COMMIT
    for table in _TABLES:
        assert await _exists(conn, table), f"{table} must survive a refused migration"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_migration_refuses_when_the_captures_table_has_a_row(
    scratch: asyncpg.Connection,
) -> None:
    await scratch.execute("INSERT INTO captains_log_captures (trace_id) VALUES ($1)", uuid4())
    await _refused(scratch)
    assert await scratch.fetchval("SELECT count(*) FROM captains_log_captures") == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_migration_refuses_when_the_reflections_table_has_a_row(
    scratch: asyncpg.Connection,
) -> None:
    trace = uuid4()
    await scratch.execute("INSERT INTO captains_log_captures (trace_id) VALUES ($1)", trace)
    await scratch.execute("INSERT INTO captains_log_reflections (trace_id) VALUES ($1)", trace)
    await _refused(scratch)
    assert await scratch.fetchval("SELECT count(*) FROM captains_log_reflections") == 1
