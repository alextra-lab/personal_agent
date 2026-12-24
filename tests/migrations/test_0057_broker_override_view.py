# ruff: noqa: D103
"""FRE-1988 -- migration 0057: the broker reads the owner's price and cap overrides.

The upgrade path runs in a scratch database of the test-stack Postgres, as in 0042. The checks:

* the broker's role reads the ``deployment.*`` and ``cap.*`` rows through ``broker_overrides``;
* it still cannot read ``settings_overrides``, and it cannot read any other row through the view
  (a ``setting.*`` or ``tool.*`` row, which can hold a hidden value);
* it cannot write through the view;
* 0057 is idempotent, and the view statement of ``init.sql`` is the one of the migration.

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
_MIGRATION = _DOCKER_DIR / "migrations" / "0057_broker_override_view.sql"
_TABLE = """
    CREATE TABLE settings_overrides (parameter TEXT PRIMARY KEY, value JSONB NOT NULL);
    INSERT INTO settings_overrides VALUES
        ('deployment.glm-5.3-scaleway', '{"input_cost_per_token_eur": 0.000009}'),
        ('cap.daily.primary', '1.5'),
        ('setting.some_secret_field', '"hidden"'),
        ('tool.run_python', '"deny"');
"""


@pytest_asyncio.fixture
async def scratch() -> AsyncIterator[asyncpg.Connection]:
    """Yield a connection, as ``agent``, to a scratch database that 0057 has run in."""
    admin_dsn = _normalize_asyncpg_dsn(settings.database_admin_url)
    name = f"fre1988_mig_{uuid4().hex[:8]}"
    try:
        admin = await asyncpg.connect(admin_dsn, timeout=5)
    except Exception as exc:  # noqa: BLE001 - environment guard
        pytest.skip(f"test-stack Postgres unavailable ({exc}); run `make test-infra-up`")
    found = await admin.fetchval(
        "SELECT count(*) FROM pg_roles WHERE rolname = 'seshat_dev_broker'"
    )
    if not found:
        await admin.close()
        pytest.skip("test-stack Postgres lacks the role seshat_dev_broker")
    await admin.execute(f'CREATE DATABASE "{name}" OWNER agent')
    conn = await asyncpg.connect(admin_dsn.rsplit("/", 1)[0] + f"/{name}", timeout=5)
    try:
        await conn.execute("SET ROLE agent")
        await conn.execute(_TABLE)
        await conn.execute(_MIGRATION.read_text())
        yield conn
    finally:
        await conn.close()
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


async def test_the_broker_reads_the_two_families_and_no_other_row(
    scratch: asyncpg.Connection,
) -> None:
    await scratch.execute("SET ROLE seshat_dev_broker")
    rows = await scratch.fetch("SELECT parameter FROM broker_overrides ORDER BY parameter")
    assert [r["parameter"] for r in rows] == ["cap.daily.primary", "deployment.glm-5.3-scaleway"]


async def test_the_broker_still_cannot_read_the_table(scratch: asyncpg.Connection) -> None:
    await scratch.execute("SET ROLE seshat_dev_broker")
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await scratch.fetch("SELECT parameter FROM settings_overrides")


async def test_the_broker_cannot_write_through_the_view(scratch: asyncpg.Connection) -> None:
    await scratch.execute("SET ROLE seshat_dev_broker")
    for statement in (
        "INSERT INTO broker_overrides (parameter, value) VALUES ('cap.daily.primary', '99')",
        "UPDATE broker_overrides SET value = '99'",
        "DELETE FROM broker_overrides",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await scratch.execute(statement)


async def test_the_migration_is_idempotent(scratch: asyncpg.Connection) -> None:
    await scratch.execute(_MIGRATION.read_text())
    await scratch.execute("SET ROLE seshat_dev_broker")
    assert await scratch.fetchval("SELECT count(*) FROM broker_overrides") == 2


def _view_statement(path: Path) -> str:
    match = re.search(
        r"CREATE OR REPLACE VIEW broker_overrides AS.*?;\n", path.read_text(), re.DOTALL
    )
    assert match is not None, f"the view is not in {path.name}"
    return " ".join(match.group(0).split())


async def test_init_sql_holds_the_same_view_and_grant() -> None:
    assert _view_statement(_DOCKER_DIR / "init.sql") == _view_statement(_MIGRATION)
    assert (
        "GRANT SELECT ON broker_overrides TO seshat_dev_broker;"
        in (_DOCKER_DIR / "init.sql").read_text()
    )
