"""FRE-2029: the compressor binds Glimmer in its ``worker`` mode, and the call keeps that mode.

``compress_turns`` builds its client from a deployment key, so the mode of the binding is lost
unless the call site passes it. These tests read the real ``config/model_roles.yaml`` and
``config/models.yaml``. The wire tests drive the public function ``compress_turns`` and the within-turn
function ``compact_turn_in_place`` through the real factory door, the real client and the real
``litellm.acompletion()``. They stub only the HTTP transport, so no request leaves the process
(``tests/personal_agent/llm_client/wire_harness.py``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import AbstractContextManager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import structlog

from personal_agent.config import resolve_role_model_key, settings
from personal_agent.config.model_loader import load_model_config
from personal_agent.llm_client.models import ModelConfig
from personal_agent.orchestrator import context_compressor
from personal_agent.orchestrator.context_compressor import (
    _COMPRESSOR_SYSTEM_PROMPT,
    FALLBACK_MARKER,
    WITHIN_TURN_SUMMARY_MAX_TOKENS,
    _compressor_system_prompt,
    _format_messages_for_compression,
    compress_turns,
    summarize_middle,
)
from personal_agent.orchestrator.within_session_compression import compact_turn_in_place
from tests.personal_agent.llm_client.wire_harness import _sse_reply, wire_env

KEY = "muse-glimmer-1.5"
#: Simulated seconds per real second in the timeout tests: a 65 s answer takes 0.65 s.
_CLOCK_SCALE = 100.0

_MIDDLE: list[dict[str, Any]] = [
    {"role": "user", "content": "Which port does the gateway use?"},
    {"role": "assistant", "content": "The gateway listens on port 9001."},
]


@pytest.fixture(scope="module")
def catalog() -> ModelConfig:
    """The real catalog and bindings."""
    return load_model_config()


@pytest.fixture(autouse=True)
def _no_transport_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_max_retries", 0)


def _spy_get_client() -> tuple[MagicMock, AbstractContextManager[Any]]:
    """Patch the factory door of the compressor; the stub client answers with a summary."""
    client = MagicMock()
    client.respond = AsyncMock(return_value={"content": "## Conversation Summary\n- ok"})
    patcher = patch(
        "personal_agent.orchestrator.context_compressor.get_llm_client_for_key",
        return_value=client,
    )
    return client, patcher


class TestTheBinding:
    """AC-1: the binding, read from the real files."""

    def test_the_compressor_binds_glimmer_in_the_worker_mode(self, catalog: ModelConfig) -> None:
        """The binding names Glimmer and the worker mode (effort low)."""
        binding = catalog.roles["compressor"]
        assert binding.deployment == KEY
        assert binding.mode == "worker"
        assert resolve_role_model_key("compressor") == KEY
        assert catalog.models[KEY].modes["worker"].reasoning_effort == "low"

    @pytest.mark.asyncio
    async def test_compress_turns_calls_glimmer_at_effort_low_on_the_wire(
        self, catalog: ModelConfig
    ) -> None:
        """AC-1 and AC-5: the public function, the real client, the serialized body."""
        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            summary = await compress_turns(
                _MIDDLE, trace_id="t-fre2029", max_output_tokens=WITHIN_TURN_SUMMARY_MAX_TOKENS
            )

        assert summary.endswith("ok")
        assert len(bodies) == 1
        body = bodies[0]
        assert body["model"] == "unsloth/muse-glimmer-1.5-ud-iq4-xs"
        assert body["reasoning_effort"] == "low"
        # The wire is the measured one (FRE-2021): effort low, top_p 0.95, top_k 64, the call-site
        # temperature 0.2 (the dialect accepts it and it wins over the mode's 1.0), and the cap.
        assert {k: v for k, v in body.items() if k != "messages"} == {
            "model": "unsloth/muse-glimmer-1.5-ud-iq4-xs",
            "max_tokens": 1500,
            "reasoning_effort": "low",
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0.2,
            "top_k": 64,
            "top_p": 0.95,
        }
        assert body["messages"] == [
            {"role": "system", "content": _compressor_system_prompt(1500)},
            {"role": "user", "content": _format_messages_for_compression(_MIDDLE)},
        ]

    @pytest.mark.asyncio
    async def test_the_default_cap_call_has_the_same_sampler_and_effort(
        self, catalog: ModelConfig
    ) -> None:
        """The default cap (320) keeps the same effort and sampler."""
        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            await compress_turns(_MIDDLE, trace_id="t-fre2029")

        body = bodies[0]
        assert body["max_tokens"] == 320
        assert (body["reasoning_effort"], body["temperature"]) == ("low", 0.2)
        assert body["messages"][0] == {"role": "system", "content": _COMPRESSOR_SYSTEM_PROMPT}


class TestTheModeOfTheBindingReachesTheClient:
    """AC-2: a test that fails when the mode of the binding is lost on the way."""

    @pytest.mark.asyncio
    async def test_the_factory_gets_the_mode_of_the_binding(self, catalog: ModelConfig) -> None:
        """The call site passes the mode of the binding to the factory."""
        client, patcher = _spy_get_client()
        with patcher as get_client:
            await compress_turns(_MIDDLE, trace_id="t")

        assert get_client.call_args.args == (KEY,)
        assert get_client.call_args.kwargs["mode"] == catalog.roles["compressor"].mode == "worker"
        assert get_client.call_args.kwargs["budget_role"] == "main_inference"

    @pytest.mark.asyncio
    async def test_the_measured_call_site_temperature_is_passed(self) -> None:
        """The call carries temperature 0.2, the value of the measured call (FRE-2021)."""
        client, patcher = _spy_get_client()
        with patcher:
            await compress_turns(_MIDDLE, trace_id="t")

        assert client.respond.await_args.kwargs["temperature"] == 0.2

    @pytest.mark.asyncio
    async def test_a_binding_without_a_mode_passes_none(
        self, catalog: ModelConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The way back to a deployment with no mode (`{ deployment: gpt-5.4-mini }`) still works."""
        modeless = catalog.model_copy(
            update={
                "roles": {
                    **catalog.roles,
                    "compressor": catalog.roles["compressor"].model_copy(update={"mode": None}),
                }
            }
        )
        monkeypatch.setattr(context_compressor, "load_model_config", lambda: modeless)
        client, patcher = _spy_get_client()
        with patcher as get_client:
            await compress_turns(_MIDDLE, trace_id="t")

        assert get_client.call_args.kwargs["mode"] is None

    @pytest.mark.asyncio
    async def test_a_lost_mode_changes_the_wire(self, catalog: ModelConfig) -> None:
        """What the call-site test above protects: with no mode the effort is `medium`."""
        from personal_agent.llm_client.factory import get_llm_client_for_key
        from personal_agent.llm_client.types import ModelRole
        from tests._helpers.trace import make_test_ctx

        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            client = get_llm_client_for_key(KEY, budget_role="main_inference")
            await client.respond(
                role=ModelRole.COMPRESSOR,
                messages=[{"role": "user", "content": "hi"}],
                trace_ctx=make_test_ctx("fre2029"),
            )

        assert bodies[0]["reasoning_effort"] == "medium"


class TestTheTimeLimits:
    """AC-3: 120 s inside a turn, and an answer after 60 s is used."""

    @pytest.mark.asyncio
    async def test_the_within_turn_call_has_120_seconds(self) -> None:
        """A compaction inside a turn waits 120 s for the model."""
        client, patcher = _spy_get_client()
        with patcher:
            await compress_turns(
                _MIDDLE, trace_id="t", max_output_tokens=WITHIN_TURN_SUMMARY_MAX_TOKENS
            )

        assert client.respond.await_args.kwargs["timeout_s"] == 120.0

    @pytest.mark.asyncio
    async def test_the_default_cap_call_has_a_limit_that_glimmer_can_meet(self) -> None:
        """The callers with the default cap send a history, not a pre-passed turn: 120 s as well."""
        client, patcher = _spy_get_client()
        with patcher:
            await compress_turns(_MIDDLE, trace_id="t")
            await summarize_middle(_MIDDLE, trace_id="t")

        assert [c.kwargs["timeout_s"] for c in client.respond.await_args_list] == [120.0, 120.0]

    @staticmethod
    def _slow_transport(simulated_seconds: float) -> Iterator[Any]:
        """Yield patches: a server that answers after ``simulated_seconds``, on a fast clock.

        The wall-clock budget of the client (``asyncio.timeout``) and the server delay both run
        ``_CLOCK_SCALE`` times faster, so the test keeps the ratio and takes a second.
        """
        real_timeout = asyncio.timeout

        def scaled_timeout(delay: float | None) -> Any:
            return real_timeout(None if delay is None else delay / _CLOCK_SCALE)

        async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(simulated_seconds / _CLOCK_SCALE)
            return httpx.Response(
                200,
                content=_sse_reply("m"),
                headers={"content-type": "text/event-stream"},
                request=request,
            )

        yield patch("asyncio.timeout", scaled_timeout)
        yield patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle)

    @pytest.mark.asyncio
    async def test_an_answer_after_65_seconds_is_used(self, catalog: ModelConfig) -> None:
        """The real client waits long enough: a summary after 65 s is used."""
        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            patches = list(self._slow_transport(65.0))
            with patches[0], patches[1]:
                summary = await compress_turns(
                    _MIDDLE, trace_id="t", max_output_tokens=WITHIN_TURN_SUMMARY_MAX_TOKENS
                )

        assert summary != FALLBACK_MARKER

    @pytest.mark.asyncio
    async def test_an_answer_after_130_seconds_is_the_fallback_with_the_cause(
        self, catalog: ModelConfig
    ) -> None:
        """A summary after 130 s is too late: the fallback marker, and the cause is logged."""
        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            patches = list(self._slow_transport(130.0))
            with structlog.testing.capture_logs() as logs, patches[0], patches[1]:
                summary = await compress_turns(
                    _MIDDLE, trace_id="t", max_output_tokens=WITHIN_TURN_SUMMARY_MAX_TOKENS
                )

        assert summary == FALLBACK_MARKER
        failed = [e for e in logs if e["event"] == "context_compression_failed"]
        assert [e["cause"] for e in failed] == ["timeout"]


class TestAModelThatIsNotServed:
    """AC-4: the present fallback, a log line with the cause, and the turn goes on."""

    @staticmethod
    def _down_transport() -> Any:
        async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("the model server is off", request=request)

        return patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle)

    @pytest.mark.asyncio
    async def test_compress_turns_returns_the_marker_and_logs_the_cause(
        self, catalog: ModelConfig
    ) -> None:
        """A server that is off gives the marker and one log line with the cause."""
        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            with structlog.testing.capture_logs() as logs, self._down_transport():
                summary = await compress_turns(_MIDDLE, trace_id="t-down")

        assert summary == FALLBACK_MARKER
        failed = [e for e in logs if e["event"] == "context_compression_failed"]
        assert len(failed) == 1
        assert failed[0]["cause"] == "llm_error"
        assert failed[0]["trace_id"] == "t-down"

    @pytest.mark.asyncio
    async def test_a_model_that_the_server_does_not_serve_gives_the_same_fallback(
        self, catalog: ModelConfig
    ) -> None:
        """The server is up and answers HTTP 404 for the model id: the marker and the cause."""

        async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                404, json={"error": {"message": "model not found"}}, request=request
            )

        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            with (
                structlog.testing.capture_logs() as logs,
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle),
            ):
                summary = await compress_turns(_MIDDLE, trace_id="t-404")

        assert summary == FALLBACK_MARKER
        failed = [e for e in logs if e["event"] == "context_compression_failed"]
        assert len(failed) == 1
        assert failed[0]["cause"] == "llm_error"
        assert failed[0]["trace_id"] == "t-404"

    @pytest.mark.asyncio
    async def test_the_turn_goes_on_with_shortened_results_and_no_summary(
        self, catalog: ModelConfig
    ) -> None:
        """The compaction of a turn keeps going: shortened results, no summary, no raise."""

        def round_(i: int) -> list[dict[str, Any]]:
            call = {"id": f"c{i}", "type": "function", "function": {"name": "r", "arguments": "{}"}}
            return [
                {"role": "assistant", "content": f"step {i}", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": f"c{i}", "name": "r", "content": "word " * 4000},
            ]

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Research it."},
        ]
        for i in range(6):
            messages.extend(round_(i))

        bodies: list[dict[str, Any]] = []
        with (
            wire_env(catalog, bodies, catalog.models[KEY].id),
            self._down_transport(),
            patch(
                "personal_agent.orchestrator.within_session_compression.record_compression",
                AsyncMock(),
            ),
        ):
            result = await compact_turn_in_place(
                messages, trace_id="t", session_id="s", tail_tokens=3_000
            )

        assert result is not None
        assert result.summarised is False
        assert "Earlier in this turn" not in json.dumps(result.messages[:3])
        # The newest exchange stays word for word; the older results became descriptors.
        assert result.messages[-1]["content"] == "word " * 4000
        assert any('"_replaced": true' in str(m.get("content")) for m in result.messages)
