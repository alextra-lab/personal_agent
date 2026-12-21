"""FRE-1136: warn at startup when a cache-reset min_run floor can never be met.

``turns_since_reset`` counts the user messages in the working history. The history slice
(``conversation_max_history_messages``) keeps at most ``max // 2`` user messages, and this
turn's own message adds one. A ``cache_reset_min_run_turns_*`` floor above that count makes
the scheduler hold forever with ``below_min_run``. The guard warns and never refuses to load:
the production values can contradict each other today, and a refusal would stop the gateway.
"""

from __future__ import annotations

import importlib
from typing import Any
from unittest.mock import MagicMock

import pytest

from personal_agent.config.env_loader import Environment
from personal_agent.config.settings import AppConfig, warn_unsatisfiable_cache_reset_min_run

# ``personal_agent.config`` shadows its ``settings`` submodule with the singleton.
settings_module = importlib.import_module("personal_agent.config.settings")

EVENT = "cache_reset_min_run_unsatisfiable"

_TEST_SAFE_URLS: dict[str, object] = {
    "environment": Environment.TEST,
    "neo4j_uri": "bolt://localhost:7688",
    "elasticsearch_url": "http://localhost:9201",
    "database_url": "postgresql+asyncpg://agent:pw@localhost:5433/personal_agent_test",
}


def _build(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> tuple[AppConfig, list[Any]]:
    """Build an AppConfig and return it with the guard's warning calls."""
    mock_log = MagicMock()
    monkeypatch.setattr(settings_module, "log", mock_log)
    config = AppConfig.model_validate({**_TEST_SAFE_URLS, **overrides})
    warn_unsatisfiable_cache_reset_min_run(config)
    calls = [c for c in mock_log.warning.call_args_list if c.args and c.args[0] == EVENT]
    return config, calls


def test_contradictory_config_warns_naming_both_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """A local floor of 12 against a 10-message slice (max 6 user turns) warns and still loads."""
    config, calls = _build(
        monkeypatch,
        conversation_max_history_messages=10,
        cache_reset_min_run_turns_local=12,
        cache_reset_min_run_turns_cloud=4,
    )
    assert config.cache_reset_min_run_turns_local == 12  # loaded, not refused
    assert len(calls) == 1
    kw = calls[0].kwargs
    assert kw["conversation_max_history_messages"] == 10
    assert kw["max_user_turns_in_history"] == 6
    assert kw["unsatisfiable"] == {"cache_reset_min_run_turns_local": 12}


def test_both_floors_named_when_both_contradict(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each floor above the reachable count appears in the warning."""
    _, calls = _build(
        monkeypatch,
        conversation_max_history_messages=4,
        cache_reset_min_run_turns_local=12,
        cache_reset_min_run_turns_cloud=4,
    )
    assert calls[0].kwargs["unsatisfiable"] == {
        "cache_reset_min_run_turns_local": 12,
        "cache_reset_min_run_turns_cloud": 4,
    }


def test_consistent_config_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A floor equal to the reachable count is satisfiable, so there is no warning."""
    config, calls = _build(
        monkeypatch,
        conversation_max_history_messages=24,  # 24 // 2 + 1 = 13 reachable user turns
        cache_reset_min_run_turns_local=12,
        cache_reset_min_run_turns_cloud=4,
    )
    assert config.conversation_max_history_messages == 24
    assert calls == []


def test_floor_equal_to_the_reachable_count_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The boundary: 20 messages keep 10 user turns, plus this turn's message is 11."""
    _, calls = _build(
        monkeypatch,
        conversation_max_history_messages=20,
        cache_reset_min_run_turns_local=11,
        cache_reset_min_run_turns_cloud=4,
    )
    assert calls == []


def test_load_app_config_warns_and_still_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real boot path runs the guard, and a contradictory environment still loads."""
    monkeypatch.setattr(settings_module, "load_env_files", lambda: None)
    monkeypatch.setenv("AGENT_CONVERSATION_MAX_HISTORY_MESSAGES", "10")
    monkeypatch.setenv("AGENT_CACHE_RESET_MIN_RUN_TURNS_LOCAL", "12")
    mock_log = MagicMock()
    monkeypatch.setattr(settings_module, "log", mock_log)

    config = settings_module.load_app_config()

    assert config.cache_reset_min_run_turns_local == 12
    events = [c.args[0] for c in mock_log.warning.call_args_list if c.args]
    assert EVENT in events
