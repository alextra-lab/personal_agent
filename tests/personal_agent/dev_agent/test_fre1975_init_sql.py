# ruff: noqa: D101, D102, D103
"""Migration 0054 and its init.sql mirror: the program table of a Rust job (FRE-1975).

No database is needed. The table must be in both files with the same columns and checks, so that a
fresh install and a migrated install agree. The migration must name its deploy order and credential.
"""

from __future__ import annotations

import re

import pytest

from personal_agent.config.config_guard import repo_root

_MIGRATION = "docker/postgres/migrations/0054_dev_job_programs.sql"


def _sql(name: str) -> str:
    text = (repo_root() / name).read_text()
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))


def _table(sql: str) -> str:
    found = re.search(r"CREATE TABLE IF NOT EXISTS dev_job_programs \((.*?)\n\);", sql, re.S)
    assert found is not None
    return re.sub(r"\s+", " ", found.group(1)).strip()


def test_init_sql_and_the_migration_define_the_same_table() -> None:
    assert _table(_sql("docker/postgres/init.sql")) == _table(_sql(_MIGRATION))


def test_the_table_has_a_key_for_each_job_and_system_and_goes_with_the_job() -> None:
    table = _table(_sql(_MIGRATION))
    assert "PRIMARY KEY (job_id, system)" in table
    assert "REFERENCES dev_jobs (id) ON DELETE CASCADE" in table


def test_the_table_stores_no_storage_key_and_no_file_content() -> None:
    table = _table(_sql(_MIGRATION))
    assert "r2_key" not in table and "BYTEA" not in table.upper()


@pytest.mark.parametrize("column", ["system", "file_name", "size_bytes", "sha256", "libc_floor"])
def test_every_value_that_reaches_a_header_or_the_card_has_a_check(column: str) -> None:
    table = _table(_sql(_MIGRATION))
    line = re.search(rf"{column} [^,]*?CHECK \(.*?\)(?:,| PRIMARY)", table)
    assert line is not None, column


def test_the_migration_is_one_transaction_and_names_its_deploy_order_and_credential() -> None:
    text = (repo_root() / _MIGRATION).read_text()
    assert "\nBEGIN;\n" in text and text.rstrip().endswith("COMMIT;")
    assert "BEFORE the gateway image" in text
    assert "AGENT_DATABASE_ADMIN_URL" in text
    assert "CREATE TABLE IF NOT EXISTS" in text


def test_the_broker_role_gets_no_grant_on_the_table() -> None:
    for name in ("docker/postgres/init.sql", _MIGRATION):
        assert not re.search(r"GRANT[^;]*dev_job_programs[^;]*seshat_dev_broker", _sql(name))
        assert not re.search(r"GRANT[^;]*dev_job_programs[^;]*grafana_ro", _sql(name))
