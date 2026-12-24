# ruff: noqa: D101, D102, D103
"""Migration 0053 and its init.sql mirror: the deleted-on date of a job's repo (FRE-1976).

No database is needed. The column must be in both files, nullable, with no default, so that the
old gateway image runs on with it present and a delete can leave a row unmarked.
"""

from __future__ import annotations

import re

import pytest

from personal_agent.config.config_guard import repo_root

_MIGRATION = "docker/postgres/migrations/0053_dev_jobs_repo_deleted_at.sql"


def _sql(name: str) -> str:
    text = (repo_root() / name).read_text()
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))


def test_init_sql_has_the_column_nullable_with_no_default() -> None:
    table = re.search(
        r"CREATE TABLE IF NOT EXISTS dev_jobs \((.*?)\n\);", _sql("docker/postgres/init.sql"), re.S
    )
    assert table is not None
    line = next(ln for ln in table.group(1).splitlines() if "repo_deleted_at" in ln)
    assert re.fullmatch(r"\s*repo_deleted_at\s+TIMESTAMPTZ,", line), line


def test_the_migration_adds_the_same_column_once_and_is_idempotent() -> None:
    text = _sql(_MIGRATION)
    assert text.count("ADD COLUMN IF NOT EXISTS repo_deleted_at TIMESTAMPTZ;") == 1
    assert "NOT NULL" not in text and "DEFAULT" not in text


def test_the_migration_is_one_transaction_and_names_its_deploy_order_and_credential() -> None:
    text = (repo_root() / _MIGRATION).read_text()
    assert "\nBEGIN;\n" in text and text.rstrip().endswith("COMMIT;")
    assert "BEFORE the gateway image" in text
    assert "AGENT_DATABASE_ADMIN_URL" in text


@pytest.mark.parametrize("name", ["dev_job_overview", "dev_job_check_steps"])
def test_the_grafana_views_do_not_read_the_column(name: str) -> None:
    """The views list their columns, so the new column reaches no dashboard by accident."""
    view = re.search(rf"VIEW {name} AS(.*?);", _sql("docker/postgres/init.sql"), re.S)
    assert view is not None
    assert "repo_deleted_at" not in view.group(1)
