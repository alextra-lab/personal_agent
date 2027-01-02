"""FRE-2048: the four roles that read whole conversations never reach Nextbit.

Each test sets the health verdict to ``down`` in the real cache, then runs the real call path of one
role. Only ``LiteLLMClient.respond`` is replaced: it records the client that the path built
(``model_key``, ``provider``, ``fallback_from``) and returns a canned reply. The factory, the role
resolution and the call site run as in production. No model is called.

The lane ``main_inference`` is shared by ``primary`` and ``compressor``, and ``get_llm_client_for_key``
has no role, so the lane and the door are no permission check. The test of each role proves that the
client of the call names the local deployment that the role binds.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from personal_agent.config import load_model_config, resolve_role_model_key
from personal_agent.config import settings as live_settings
from personal_agent.llm_client.litellm_client import LiteLLMClient
from personal_agent.llm_client.models import Placement
from personal_agent.observability.slm_health.cache import clear_cache, set_cached_snapshot
from personal_agent.observability.slm_health.snapshot import SlmHealthSnapshot


@pytest.fixture(autouse=True)
def _mac_is_down(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The Mac is confirmed down (two observations) and the hosted credential is set."""
    clear_cache()
    monkeypatch.setattr(live_settings, "nextbit_api_key", "pk_test-not-a-real-key")
    for n in (1, 2):
        assert set_cached_snapshot(
            SlmHealthSnapshot(
                status="down",
                reachable=False,
                probed_at=datetime.now(UTC),
                trace_id=f"fre2048-private-{n}",
                observed_monotonic=time.monotonic() + n * 1e-6,
            )
        )
    yield
    clear_cache()


@pytest.fixture
def seen() -> Iterator[list[LiteLLMClient]]:
    """Record each client that calls ``respond``; answer with an empty text reply."""
    clients: list[LiteLLMClient] = []

    async def _respond(self: LiteLLMClient, *args: Any, **kwargs: Any) -> dict[str, Any]:
        clients.append(self)
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [],
            "reasoning_trace": None,
            "usage": {},
            "response_id": None,
            "raw": {},
            "finish_reason": "stop",
        }

    with patch.object(LiteLLMClient, "respond", _respond):
        yield clients


def _assert_stays_on_the_mac(clients: list[LiteLLMClient], role: str) -> None:
    bound = resolve_role_model_key(role)
    assert clients, f"the path of {role} built no client"
    config = load_model_config()
    assert config.placement_of(bound) is Placement.LOCAL  # the premise: the role binds a Mac entry
    assert config.models[bound].fallback is not None  # ... that has a fallback to refuse
    for client in clients:
        assert client.model_key == bound
        assert client.provider == config.models[bound].provider
        assert client.placement is Placement.LOCAL
        assert client.fallback_from is None
        assert "nextbit" not in client.model_key


def test_the_compressor_stays_on_the_mac(seen: list[LiteLLMClient]) -> None:
    import asyncio

    from personal_agent.orchestrator.context_compressor import compress_turns

    asyncio.run(
        compress_turns(
            [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"}],
            trace_id="fre2048-compressor",
        )
    )
    _assert_stays_on_the_mac(seen, "compressor")


def test_the_session_summary_stays_on_the_mac(seen: list[LiteLLMClient]) -> None:
    import asyncio

    from personal_agent.second_brain import session_summary

    asyncio.run(
        session_summary._call_model(
            "a prompt",
            role_name=resolve_role_model_key("session_summary"),
            provider=load_model_config().models[resolve_role_model_key("session_summary")].provider,
            session_id=str(uuid4()),
        )
    )
    _assert_stays_on_the_mac(seen, "session_summary")


def test_the_session_summary_entry_point_stays_on_the_mac(seen: list[LiteLLMClient]) -> None:
    """The entry point resolves the role itself, then calls ``_call_model``."""
    import asyncio

    from personal_agent.second_brain.session_summary import (
        MIN_TURNS_FOR_DIGEST,
        generate_session_digest,
    )

    capture = SimpleNamespace(
        user_message="hello",
        assistant_response="hi",
        timestamp=datetime.now(UTC),
        trace_id=str(uuid4()),
        tools_used=[],
        outcome="completed",
        duration_ms=1,
    )
    with patch("personal_agent.second_brain.session_summary.build_prompt", return_value="a prompt"):
        asyncio.run(
            generate_session_digest(
                [capture] * max(MIN_TURNS_FOR_DIGEST, 1),  # type: ignore[list-item]
                session_id=str(uuid4()),
                ended_at=datetime.now(UTC),
            )
        )
    _assert_stays_on_the_mac(seen, "session_summary")


def test_the_entity_extraction_stays_on_the_mac(seen: list[LiteLLMClient]) -> None:
    import asyncio

    from personal_agent.second_brain.entity_extraction import extract_entities_and_relationships

    asyncio.run(
        extract_entities_and_relationships(
            "I live in Lyon.", "Lyon is a city.", trace_id="fre2048-extraction"
        )
    )
    _assert_stays_on_the_mac(seen, "entity_extraction")


def test_the_captains_log_reflection_stays_on_the_mac(seen: list[LiteLLMClient]) -> None:
    import asyncio

    from personal_agent.captains_log import reflection

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(reflection, "_fetch_trace_events", AsyncMock(return_value=[]))
        )
        stack.enter_context(patch.object(reflection, "_apply_read_before_emit", AsyncMock()))
        try:
            asyncio.run(
                reflection.generate_reflection_entry(
                    user_message="hi",
                    trace_id="trace-fre2048",
                    steps_count=1,
                    final_state="COMPLETED",
                    reply_length=5,
                    session_id=str(uuid4()),
                    eval_mode=True,
                )
            )
        except Exception:  # noqa: BLE001 - the canned reply is no reflection; only the client counts
            pass
    _assert_stays_on_the_mac(seen, "captains_log")


def test_the_premise_the_four_roles_are_off_in_the_catalog() -> None:
    config = load_model_config()
    for role in ("compressor", "session_summary", "entity_extraction", "captains_log"):
        assert config.roles[role].fallback is False
