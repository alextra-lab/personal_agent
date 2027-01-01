"""Isolation from the production stores, applied before any Seshat import (FRE-375, FRE-2040).

The lab never writes to Postgres, Elasticsearch, Neo4j or the Captain's Log. A run sets the
test environment and the test addresses here, and the import of Seshat comes after. An
environment variable beats a ``.env`` file in the settings of Seshat, so this also protects a
run that starts in the production tree.

The address of the model server is not set here. A real run takes it from the ``--server``
argument, and the lab sends its requests itself.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlparse

# The placeholder has a reserved top-level domain, so that it can never resolve.
_PLACEHOLDER_SLM = "http://lab-placeholder.invalid"
_PROD_POSTGRES_PORT = 5432
_TEST_DB = "postgresql+asyncpg://agent:lab_placeholder@localhost:5433/personal_agent"

_FORCED: dict[str, str] = {
    "APP_ENV": "test",
    "APP_LOG_LEVEL": "ERROR",
    "AGENT_SUBSTRATE_PROFILE": "test",
    "AGENT_NEO4J_URI": "bolt://localhost:7688",
    "AGENT_ELASTICSEARCH_URL": "http://localhost:9201",
    "AGENT_ELASTICSEARCH_INDEX_PREFIX": "agent-logs-test",
    "AGENT_CAPTAINS_LOG_INDEX_PREFIX": "agent-captains-test",
    "AGENT_SLM_BASE_URL": _PLACEHOLDER_SLM,
    "AGENT_DATABASE_URL": _TEST_DB,
    "AGENT_DATABASE_ADMIN_URL": _TEST_DB,
    "AGENT_SYSGRAPH_DATABASE_URL": _TEST_DB,
    "AGENT_PROMPT_DEBUG_CAPTURE_ENABLED": "false",
    "AGENT_PREFIX_WARMUP_ENABLED": "false",
    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    "LITELLM_MODE": "PRODUCTION",
}


class IsolationError(RuntimeError):
    """The process could hit a production store."""


def apply(log_dir: Path | None = None) -> None:
    """Force the test environment, unless Seshat is already imported.

    When ``personal_agent.config`` is already loaded (a test run, where the conftest set the
    test environment), the values stay as they are and :func:`assert_isolated` checks them.

    Args:
        log_dir: Where Seshat may write its own logs. ``None`` leaves the setting alone.
    """
    if "personal_agent.config" in sys.modules:
        assert_isolated()
        return
    os.environ.update(_FORCED)
    if log_dir is not None:
        os.environ["AGENT_LOG_DIR"] = str(log_dir)


def assert_isolated() -> None:
    """Fail when the loaded settings point at a production substrate.

    Raises:
        IsolationError: The environment is not ``test`` or an address is a production one.
    """
    from personal_agent.config import settings  # noqa: PLC0415

    if settings.environment.value != "test":
        raise IsolationError("the lab runs only with the test environment")
    for name, port in (
        (str(settings.neo4j_uri), "7687"),
        (str(settings.elasticsearch_url), "9200"),
    ):
        if name.endswith(":" + port):
            raise IsolationError("a production store address is set")
    for database in (
        settings.database_url,
        settings.database_admin_url,
        settings.sysgraph_database_url,
    ):
        if urlparse(database).port == _PROD_POSTGRES_PORT:
            raise IsolationError("a production database address is set")
