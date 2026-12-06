# ruff: noqa: D101, D103
# ruff: noqa: D102
"""Migration 0046 and its init.sql mirror: the caps that the broker reads and cannot change.

ADR-0159 Amendment 1, A1.9 (FRE-1826; AC-3 of the ticket, AC-14 of the ADR). The source tests need
no database. The role tests connect to the test stack as ``seshat_dev_broker``, after the migration::

    uv run python <script that runs the file as agent on :5433>
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.config.config_guard import repo_root
from personal_agent.dev_agent.jobs import ACTIVE_STATES

from .conftest import broker_dsn

_MIGRATION = "docker/postgres/migrations/0046_dev_job_budget_steps.sql"


def _read(name: str) -> str:
    return (repo_root() / name).read_text()


def _sql(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))


def _one_active_states(text: str) -> set[str]:
    statement = re.search(r"CREATE UNIQUE INDEX[^;]*dev_jobs_one_active[^;]*;", _sql(text))
    assert statement is not None
    return set(re.findall(r"'([a-z_]+)'", statement.group(0).split("WHERE", 1)[1]))


class TestSource:
    def test_the_migration_is_one_transaction_and_idempotent(self) -> None:
        text = _read(_MIGRATION)
        assert "\nBEGIN;\n" in text
        assert text.rstrip().endswith("COMMIT;")
        for table in ("dev_month_caps", "dev_job_pauses", "dev_job_extensions"):
            assert f"CREATE TABLE IF NOT EXISTS {table} (" in text
        assert "DROP INDEX IF EXISTS dev_jobs_one_active;" in text
        assert "AGENT_DATABASE_ADMIN_URL" in text

    @pytest.mark.parametrize("name", [_MIGRATION, "docker/postgres/init.sql"])
    def test_the_one_job_index_holds_exactly_the_active_states_of_the_code(self, name: str) -> None:
        """A state in the code but not in the index lets a second job start (AC-11 e)."""
        assert _one_active_states(_read(name)) == {state.value for state in ACTIVE_STATES}
        assert "awaiting_budget" in _one_active_states(_read(name))

    @pytest.mark.parametrize("name", [_MIGRATION, "docker/postgres/init.sql"])
    def test_the_state_check_accepts_awaiting_budget(self, name: str) -> None:
        text = _sql(_read(name))
        match = re.search(r"dev_jobs_state_check[^;]*awaiting_budget", text) or re.search(
            r"state\s+TEXT NOT NULL CHECK \(state IN \([^)]*awaiting_budget", text
        )
        assert match is not None

    @pytest.mark.parametrize("name", [_MIGRATION, "docker/postgres/init.sql"])
    def test_no_broker_grant_names_a_cap_column_or_a_gateway_table(self, name: str) -> None:
        grants = [
            line
            for line in re.findall(r"GRANT[^;]*;", _sql(_read(name)), flags=re.S)
            if "seshat_dev_broker" in line
        ]
        joined = " ".join(" ".join(g.split()) for g in grants)
        assert "job_cap_usd" not in joined
        assert "start_cap_usd" not in joined
        assert "dev_job_pauses" not in joined
        assert "dev_job_extensions" not in joined
        month_caps = [g for g in grants if "dev_month_caps" in g]
        assert month_caps
        for grant in month_caps:
            assert " ".join(grant.split()).startswith("GRANT SELECT ON dev_month_caps")


pytestmark_db = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def conn() -> AsyncIterator[asyncpg.Connection]:
    connection = await asyncpg.connect(broker_dsn())
    try:
        yield connection
    finally:
        await connection.close()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        # The caps: the broker reads them and cannot change them (A1.9).
        "UPDATE dev_job_tokens SET job_cap_usd = 1000",
        "UPDATE dev_job_tokens SET start_cap_usd = 1000",
        # The month ceiling: only the gateway writes it.
        "INSERT INTO dev_month_caps (month_start, cap_usd) VALUES ('2099-01-01', 1000)",
        "UPDATE dev_month_caps SET cap_usd = 1000",
        "DELETE FROM dev_month_caps",
        # The pause and the answer: the broker has no grant at all.
        "SELECT 1 FROM dev_job_pauses LIMIT 1",
        "INSERT INTO dev_job_pauses (job_id, step, binding_cap, needed_usd, job_amount_usd,"
        " month_amount_usd, month_start, started_at)"
        " VALUES (gen_random_uuid(), 1, 'job', 1, 5, 0, '2099-01-01', NOW())",
        "SELECT 1 FROM dev_job_extensions LIMIT 1",
        "INSERT INTO dev_job_extensions (job_id, step, decision, job_amount_usd, month_amount_usd,"
        " user_id, created_at) VALUES (gen_random_uuid(), 1, 'extend', 5, 0, gen_random_uuid(),"
        " NOW())",
        "UPDATE dev_jobs SET paused_seconds = 0",
    ],
)
async def test_the_broker_role_is_refused(conn: asyncpg.Connection, query: str) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await conn.execute(query)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_broker_role_reads_the_month_caps_and_writes_the_pause_record(
    conn: asyncpg.Connection,
) -> None:
    await conn.fetch("SELECT month_start, cap_usd FROM dev_month_caps")
    # An UPDATE that matches no row still needs the column grants.
    await conn.execute(
        "UPDATE dev_job_tokens SET status = 'paused', pause_reason = 'budget_step',"
        " pause_job_overflow_usd = 1, pause_month_overflow_usd = 0, pause_month = '2099-01-01',"
        " paused_at = NOW(), updated_at = NOW() WHERE job_id = $1",
        uuid4(),
    )
