# ruff: noqa: D103
"""FRE-1252: the trace panel of request_timing picks a recent trace, not a fixed id.

The static tests need no database. The integration test runs the variable's own SQL against a
minimal ``route_traces`` in an ephemeral schema of the test stack.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
import yaml

from personal_agent.config import settings
from personal_agent.config.config_guard import repo_root
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn

_DASHBOARD = repo_root() / "config/grafana/dashboards/request_timing.json"
_COST_BUDGET = repo_root() / "config/grafana/dashboards/cost_budget.json"
_TEMPO_CONFIG = repo_root() / "docker/tempo/tempo.yaml"
_OLD_SAMPLE_TRACE = "1beae1e1b4910d1df9370ca6d882c464"


def _variable() -> dict[str, Any]:
    dashboard = json.loads(_DASHBOARD.read_text())
    (variable,) = [v for v in dashboard["templating"]["list"] if v["name"] == "trace_id"]
    return variable


def _window_days(query: str) -> int:
    match = re.search(r"interval '(\d+) days'", query)
    assert match is not None, "the variable query has no day window"
    return int(match.group(1))


def _tempo_retention_hours() -> int:
    text = _TEMPO_CONFIG.read_text()
    match = re.search(r"block_retention:\s*(\d+)h", text)
    assert match is not None
    return int(match.group(1))


def test_no_dashboard_text_holds_a_fixed_trace_id() -> None:
    text = _DASHBOARD.read_text()
    assert _OLD_SAMPLE_TRACE not in text
    assert not re.search(r'"(?:value|text)": "[0-9a-f]{32}"', text)


def test_the_trace_id_variable_is_a_query_on_the_ledger() -> None:
    variable = _variable()
    assert variable["type"] == "query"
    assert variable["datasource"] == {"type": "grafana-postgresql-datasource", "uid": "pg-ledger"}
    assert "route_traces" in variable["query"]
    assert variable["query"] == variable["definition"]
    assert variable["refresh"] == 1  # on dashboard load: the newest trace at every open
    assert variable["multi"] is False and variable["includeAll"] is False
    assert variable["allowCustomValue"] is True  # a pasted id still works


def test_the_variable_window_stays_inside_the_tempo_retention() -> None:
    assert _window_days(_variable()["query"]) * 24 < _tempo_retention_hours()


def test_the_datasource_exists_in_provisioning() -> None:
    doc = yaml.safe_load(
        (repo_root() / "config/grafana/provisioning/datasources/datasources.yaml").read_text()
    )
    assert "pg-ledger" in {ds["uid"] for ds in doc["datasources"]}


def test_the_waterfall_panel_and_the_cost_budget_link_still_use_the_variable() -> None:
    dashboard = json.loads(_DASHBOARD.read_text())
    (panel,) = [p for p in dashboard["panels"] if p["type"] == "traces"]
    assert [t["query"] for t in panel["targets"]] == ["${trace_id}"]
    assert "var-trace_id=" in _COST_BUDGET.read_text()


@pytest_asyncio.fixture
async def schema_conn():
    """Yield a connection whose search_path holds a minimal ``route_traces``."""
    dsn = _normalize_asyncpg_dsn(settings.database_admin_url)
    schema = f"fre1252_{uuid4().hex[:8]}"
    try:
        conn = await asyncpg.connect(dsn, timeout=5)
    except Exception as exc:  # pragma: no cover - environment guard
        pytest.skip(f"test-stack Postgres unavailable ({exc}); run `make test-infra-up`")
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(f"SET search_path TO {schema}")
        await conn.execute(
            "CREATE TABLE route_traces (trace_id uuid NOT NULL, task_id uuid, "
            "created_at timestamptz NOT NULL)"
        )
        yield conn
    finally:
        await conn.execute("SET search_path TO public")
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()


async def _insert(conn: asyncpg.Connection, age: timedelta, *, task: bool = False) -> str:
    trace_id = uuid4()
    await conn.execute(
        "INSERT INTO route_traces VALUES ($1, $2, $3)",
        trace_id,
        uuid4() if task else None,
        datetime.now(UTC) - age,
    )
    return trace_id.hex


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_query_returns_recent_turn_traces_newest_first(schema_conn) -> None:
    query = _variable()["query"]
    days = _window_days(query)
    newest = await _insert(schema_conn, timedelta(hours=1))
    older = await _insert(schema_conn, timedelta(days=2))
    await _insert(schema_conn, timedelta(minutes=5), task=True)  # a per-task row is not a turn
    await _insert(schema_conn, timedelta(days=days, hours=1))  # outside the Tempo window
    rows = [r[0] for r in await schema_conn.fetch(query)]
    assert rows == [newest, older]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_query_returns_one_readable_hint_when_no_turn_is_recent(schema_conn) -> None:
    query = _variable()["query"]
    await _insert(schema_conn, timedelta(days=_window_days(query), hours=1))
    rows = [r[0] for r in await schema_conn.fetch(query)]
    assert len(rows) == 1
    assert rows[0].startswith("no-turn-in-the-last-")
