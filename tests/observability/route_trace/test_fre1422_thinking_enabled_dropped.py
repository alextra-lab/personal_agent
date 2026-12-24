# ruff: noqa: D103
"""FRE-1422: route_traces.thinking_enabled is gone from the code, init.sql and the migration.

No database is needed. The column was always NULL. The stored effort level replaced it.
"""

from __future__ import annotations

import dataclasses
import re

from personal_agent.config.config_guard import repo_root
from personal_agent.observability.route_trace.types import RouteTraceRow

_MIGRATION = "docker/postgres/migrations/0055_route_traces_drop_thinking_enabled.sql"


def _sql(name: str) -> str:
    text = (repo_root() / name).read_text()
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))


def test_the_row_type_has_no_thinking_enabled_field() -> None:
    assert "thinking_enabled" not in {f.name for f in dataclasses.fields(RouteTraceRow)}


def test_init_sql_route_traces_has_no_thinking_enabled_column() -> None:
    table = re.search(
        r"CREATE TABLE IF NOT EXISTS route_traces \((.*?)\n\);",
        _sql("docker/postgres/init.sql"),
        re.S,
    )
    assert table is not None
    assert "thinking_enabled" not in table.group(1)
    assert "seshat_effort" in table.group(1)


def test_the_migration_drops_the_column_once_and_is_idempotent() -> None:
    text = _sql(_MIGRATION)
    assert text.count("ALTER TABLE route_traces DROP COLUMN IF EXISTS thinking_enabled;") == 1


def test_the_migration_is_one_transaction_and_names_its_deploy_order_and_credential() -> None:
    text = (repo_root() / _MIGRATION).read_text()
    assert "\nBEGIN;\n" in text and text.rstrip().endswith("COMMIT;")
    assert "FIRST, then apply this migration" in text
    assert "AGENT_DATABASE_ADMIN_URL" in text
