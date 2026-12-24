# ruff: noqa: D101, D102, D103
"""Migration 0048 and its init.sql mirror (FRE-1831). The text tests need no database.

The live tests run on the test stack (migration 0048 applied) as ``grafana_ro``, the role of the
Grafana Postgres datasource, and as the broker's role.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url

from personal_agent.config import settings
from personal_agent.config.config_guard import repo_root
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn

_MIGRATION = "docker/postgres/migrations/0048_dev_job_telemetry.sql"
_VIEWS = ("dev_job_overview", "dev_job_call_overview", "dev_job_check_steps")


def _sql(path: str) -> str:
    text = (repo_root() / path).read_text()
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))


def _view_bodies(text: str) -> dict[str, str]:
    found = re.findall(r"CREATE OR REPLACE VIEW (\w+) AS(.*?);", text, flags=re.S)
    return {name: " ".join(body.split()) for name, body in found}


class TestMigrationText:
    def test_is_a_transaction_and_idempotent(self) -> None:
        text = _sql(_MIGRATION)
        assert "BEGIN;" in text and text.rstrip().endswith("COMMIT;")
        assert text.count("ADD COLUMN IF NOT EXISTS") == 5
        assert text.count("CREATE OR REPLACE VIEW") == 3

    def test_names_its_deploy_order_and_admin_credential(self) -> None:
        text = (repo_root() / _MIGRATION).read_text()
        assert "DEPLOY ORDER" in text
        assert "AGENT_DATABASE_ADMIN_URL" in text

    def test_it_says_that_it_must_run_when_no_job_is_active(self) -> None:
        """N6: ``ALTER TABLE dev_jobs`` waits behind the row lock of a fenced job."""
        text = (repo_root() / _MIGRATION).read_text()
        assert "WHEN TO RUN" in text
        assert "no coding-agent job is active" in text
        assert "row lock" in text

    def test_grafana_gets_the_views_and_no_table_and_the_broker_gets_nothing(self) -> None:
        text = _sql(_MIGRATION)
        grants = re.findall(r"GRANT[^;]*;", text)
        assert grants == [
            "GRANT SELECT ON dev_job_overview, dev_job_call_overview, dev_job_check_steps "
            "TO grafana_ro;"
        ]
        assert "seshat_dev_broker" not in text  # table-grain grants cover the new column

    def test_the_views_expose_no_task_text_user_or_output(self) -> None:
        for name, body in _view_bodies(_sql(_MIGRATION)).items():
            for column in (
                "task_text",
                "user_id",
                "session_id",
                "repo",
                "messages",
                "failure_reason",
            ):
                assert column not in body, (name, column)
        # `check_result` is read for the step names and flags only, never selected as a column.
        assert "SELECT id AS job_id, kind" in _view_bodies(_sql(_MIGRATION))["dev_job_overview"]

    def test_init_sql_mirrors_the_migration(self) -> None:
        migration, init = _sql(_MIGRATION), _sql("docker/postgres/init.sql")
        # broker_overrides is the view of 0057 (FRE-1988), checked in tests/migrations.
        init_views = {k: v for k, v in _view_bodies(init).items() if k != "broker_overrides"}
        assert init_views == {k: v for k, v in _view_bodies(migration).items()}, (
            "the views of init.sql differ from the migration"
        )
        assert (
            "GRANT SELECT ON dev_job_overview, dev_job_call_overview, dev_job_check_steps "
            "TO grafana_ro;" in init
        )
        for column in (
            "cached_tokens",
            "phase_seconds",
            "agent_test_runs",
            "agent_test_failures",
            "agent_test_unknown",
        ):
            assert column in init


def _dsn(role: str, password: str) -> str:
    url = make_url(_normalize_asyncpg_dsn(settings.database_url))
    return url.set(username=role, password=password).render_as_string(hide_password=False)


@pytest_asyncio.fixture
async def grafana_pool() -> AsyncIterator[asyncpg.Pool]:
    pool = await asyncpg.create_pool(
        _dsn("grafana_ro", "grafana_ro_dev_password"), min_size=1, max_size=2
    )
    assert pool is not None
    try:
        yield pool
    finally:
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
class TestLive:
    async def test_grafana_reads_the_views(self, grafana_pool: asyncpg.Pool) -> None:
        for view in _VIEWS:
            await grafana_pool.fetch(f"SELECT * FROM {view} LIMIT 1")  # noqa: S608

    @pytest.mark.parametrize("table", ["dev_jobs", "dev_job_calls"])
    async def test_grafana_cannot_read_the_tables(
        self, grafana_pool: asyncpg.Pool, table: str
    ) -> None:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await grafana_pool.fetch(f"SELECT * FROM {table} LIMIT 1")  # noqa: S608

    async def test_the_check_steps_view_lists_one_row_per_step(
        self, grafana_pool: asyncpg.Pool
    ) -> None:
        admin = await asyncpg.connect(_normalize_asyncpg_dsn(settings.database_admin_url))
        job_id = uuid4()
        try:
            await admin.execute(
                """
                INSERT INTO dev_jobs (id, user_id, session_id, trace_id, approval_request_id, mode,
                                      task_text, model_id, state, created_at, ended_at, check_result)
                VALUES ($1, $2, $3, $4, $5, 'build', 'secret task', 'm', 'succeeded', $6, $6,
                        '{"steps": [{"name": "fetch", "passed": true, "messages": ["out"]},
                                    {"name": "repo_tests", "passed": false, "messages": []}]}')
                """,
                job_id,
                uuid4(),
                uuid4(),
                uuid4(),
                f"fre1831-test-{job_id}",
                datetime(2026, 12, 6, tzinfo=timezone.utc),
            )
            rows = await grafana_pool.fetch(
                "SELECT step_no, step, passed FROM dev_job_check_steps WHERE job_id = $1 "
                "ORDER BY step_no",
                job_id,
            )
            columns = await grafana_pool.fetchrow("SELECT * FROM dev_job_overview LIMIT 1")
        finally:
            await admin.execute("DELETE FROM dev_jobs WHERE id = $1", job_id)
            await admin.close()

        assert [(r["step_no"], r["step"], r["passed"]) for r in rows] == [
            (1, "fetch", True),
            (2, "repo_tests", False),
        ]
        assert columns is not None
        assert "task_text" not in columns.keys()
