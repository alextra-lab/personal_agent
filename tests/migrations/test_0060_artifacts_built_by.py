# ruff: noqa: D103
"""FRE-1999 -- migration 0060: ``artifacts.built_by``, the models that built a page, in order.

The upgrade path runs in a scratch database of the test-stack Postgres. The checks:

* a row that exists before the migration reads as an empty list (an old page shows no model);
* the column takes an ordered list, and a new row without a value gets the empty list;
* 0060 is idempotent, and ``init.sql`` holds the same column definition as the migration.

Marker: ``integration``. Skips cleanly if the test stack is not running (``make test-infra-up``).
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

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_DOCKER_DIR = Path(__file__).resolve().parents[2] / "docker" / "postgres"
_MIGRATION = _DOCKER_DIR / "migrations" / "0060_artifacts_built_by.sql"
_OLD_TABLE = """
    CREATE TABLE artifacts (id UUID PRIMARY KEY, slug TEXT NULL);
    INSERT INTO artifacts (id, slug) VALUES (gen_random_uuid(), 'old-page');
"""


@pytest_asyncio.fixture
async def scratch() -> AsyncIterator[asyncpg.Connection]:
    """Yield a connection to a scratch database that holds an old row and has had 0060 run."""
    admin_dsn = _normalize_asyncpg_dsn(settings.database_admin_url)
    name = f"fre1999_mig_{uuid4().hex[:8]}"
    try:
        admin = await asyncpg.connect(admin_dsn, timeout=5)
    except Exception as exc:  # noqa: BLE001 - environment guard
        pytest.skip(f"test-stack Postgres unavailable ({exc}); run `make test-infra-up`")
    await admin.execute(f'CREATE DATABASE "{name}" OWNER agent')
    conn = await asyncpg.connect(admin_dsn.rsplit("/", 1)[0] + f"/{name}", timeout=5)
    try:
        await conn.execute(_OLD_TABLE)
        await conn.execute(_MIGRATION.read_text())
        yield conn
    finally:
        await conn.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


async def test_an_old_row_reads_as_an_empty_list(scratch: asyncpg.Connection) -> None:
    assert await scratch.fetchval("SELECT built_by FROM artifacts WHERE slug = 'old-page'") == []


async def test_the_column_keeps_the_order_and_defaults_to_empty(
    scratch: asyncpg.Connection,
) -> None:
    await scratch.execute(
        "INSERT INTO artifacts (id, slug, built_by) VALUES (gen_random_uuid(), 'a', ARRAY['m1', 'm2'])"
    )
    await scratch.execute("INSERT INTO artifacts (id, slug) VALUES (gen_random_uuid(), 'b')")
    assert await scratch.fetchval("SELECT built_by FROM artifacts WHERE slug = 'a'") == ["m1", "m2"]
    assert await scratch.fetchval("SELECT built_by FROM artifacts WHERE slug = 'b'") == []


async def test_the_migration_is_idempotent(scratch: asyncpg.Connection) -> None:
    await scratch.execute(_MIGRATION.read_text())
    assert await scratch.fetchval("SELECT count(*) FROM artifacts") == 1


def _column_statement(text: str) -> str:
    match = re.search(r"built_by\s+TEXT\[\][^,;\n]*", text)
    assert match is not None, "the column is not defined"
    return " ".join(match.group(0).split())


async def test_init_sql_holds_the_same_column() -> None:
    init = (_DOCKER_DIR / "init.sql").read_text()
    assert _column_statement(init) == _column_statement(_MIGRATION.read_text())
