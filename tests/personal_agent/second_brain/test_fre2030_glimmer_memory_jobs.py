"""FRE-2030: the fact extraction and the session summary call Glimmer in the mode of their binding.

``extract_entities_and_relationships`` builds its client from a deployment key, so the mode of the
binding is lost unless the call site passes it. These tests read the real ``config/model_roles.yaml``
and ``config/models.yaml``. The wire tests drive the public functions through the real factory door,
the real client and the real ``litellm.acompletion()``. They stub only the HTTP transport, so no
request leaves the process (``tests/personal_agent/llm_client/wire_harness.py``).

The wire that FRE-2019 measured: reasoning effort low, temperature 1.0, top_p 0.95, top_k 64, a
system message and a user message, no tools, no response format, the output cap of the deployment
(16,384), streaming. The wire here is the one of the ``splash_glimmer`` dialect. The runner of that
study differed in three ways that this test does not settle (the PR body lists them for master): it
put the effort in ``chat_template_kwargs`` (the dialect sends it at the top level), it used the id
``meta-models/muse-glimmer-1.5`` (the catalog id is ``unsloth/muse-glimmer-1.5-ud-iq4-xs``), and it
also sent ``cache_prompt``, ``min_p`` 0.0, ``repetition_penalty`` 1.0 and ``return_progress``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from tests.personal_agent.llm_client.wire_harness import wire_env

from personal_agent.config import resolve_role_model_key, settings
from personal_agent.config.model_loader import load_model_config
from personal_agent.llm_client import InferenceSlotTimeout
from personal_agent.llm_client.models import ModelConfig, Placement
from personal_agent.llm_client.types import LLMConnectionError, LLMServerError
from personal_agent.second_brain import entity_extraction
from personal_agent.second_brain.entity_extraction import (
    _EXTRACTION_SYSTEM_PROMPT,
    ExtractionUnavailable,
    _build_extraction_prompt,
    default_extraction_summary,
    extract_entities_and_relationships,
)

KEY = "muse-glimmer-1.5"
_USER = "I moved to Lyon last spring and I work at a small bakery."
_ASSISTANT = "Lyon is a good city for food."


@pytest.fixture(scope="module")
def catalog() -> ModelConfig:
    """The real catalog and bindings."""
    return load_model_config()


@pytest.fixture(autouse=True)
def _no_transport_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_max_retries", 0)


class TestTheBindings:
    """The two roles bind Glimmer in the mode that the measurements support."""

    @pytest.mark.parametrize("role", ["entity_extraction", "session_summary"])
    def test_the_role_binds_glimmer_in_the_worker_mode(
        self, catalog: ModelConfig, role: str
    ) -> None:
        """Both bindings name Glimmer and the worker mode (effort low), read from the real files."""
        binding = catalog.roles[role]
        assert binding.deployment == KEY
        assert binding.mode == "worker"
        assert resolve_role_model_key(role) == KEY
        assert catalog.placement_of(KEY) is Placement.LOCAL
        worker = catalog.models[KEY].modes["worker"]
        assert (worker.reasoning_effort, worker.temperature, worker.top_p, worker.top_k) == (
            "low",
            1.0,
            0.95,
            64,
        )


class TestTheExtractionWire:
    """AC-4: the call of the extraction, as the serialized body that leaves the process."""

    @pytest.mark.asyncio
    async def test_extraction_calls_glimmer_with_the_measured_request(
        self, catalog: ModelConfig
    ) -> None:
        """The public function, the real client: effort low, the Glimmer sampler, no extras."""
        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            await extract_entities_and_relationships(_USER, _ASSISTANT, trace_id="t-fre2030")

        assert len(bodies) == 1
        body = bodies[0]
        assert {k: v for k, v in body.items() if k != "messages"} == {
            "model": "unsloth/muse-glimmer-1.5-ud-iq4-xs",
            "max_tokens": 16384,
            "reasoning_effort": "low",
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 1.0,
            "top_k": 64,
            "top_p": 0.95,
        }
        assert body["messages"] == [
            {"role": "system", "content": _EXTRACTION_SYSTEM_PROMPT},
            {"role": "user", "content": _build_extraction_prompt(_USER, _ASSISTANT)},
        ]

    @pytest.mark.asyncio
    async def test_the_factory_gets_the_mode_of_the_binding(self, catalog: ModelConfig) -> None:
        """The call site passes the mode of the binding, the budget lane and a background rank."""
        client = MagicMock()
        client.respond = AsyncMock(return_value={"content": "{}"})
        with patch(
            "personal_agent.llm_client.factory.get_llm_client_for_key", return_value=client
        ) as get_client:
            await extract_entities_and_relationships(_USER, _ASSISTANT)

        assert get_client.call_args.args == (KEY,)
        assert get_client.call_args.kwargs == {"budget_role": "entity_extraction", "mode": "worker"}
        kwargs = client.respond.await_args.kwargs
        from personal_agent.llm_client.concurrency import InferencePriority

        assert kwargs["priority"] is InferencePriority.BACKGROUND
        assert kwargs["max_retries"] == 0
        assert (kwargs["temperature"], kwargs["reasoning_effort"]) == (1.0, "low")

    @pytest.mark.asyncio
    async def test_a_lost_mode_would_change_the_wire(self, catalog: ModelConfig) -> None:
        """What the test above protects: with no mode the effort is `medium`."""
        from tests._helpers.trace import make_test_ctx

        from personal_agent.llm_client.factory import get_llm_client_for_key
        from personal_agent.llm_client.types import ModelRole

        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            client = get_llm_client_for_key(KEY, budget_role="entity_extraction")
            await client.respond(
                role=ModelRole.ENTITY_EXTRACTION,
                messages=[{"role": "user", "content": "hi"}],
                trace_ctx=make_test_ctx("fre2030"),
            )

        assert bodies[0]["reasoning_effort"] == "medium"

    @pytest.mark.asyncio
    async def test_a_binding_without_a_mode_still_works(
        self, catalog: ModelConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The way back (`{ deployment: gpt-5.4-mini }`) passes no mode, and the cloud call is as before."""
        modeless = catalog.model_copy(
            update={
                "roles": {
                    **catalog.roles,
                    "entity_extraction": catalog.roles["entity_extraction"].model_copy(
                        update={"deployment": "gpt-5.4-mini", "mode": None}
                    ),
                }
            }
        )
        monkeypatch.setattr(entity_extraction, "load_model_config", lambda: modeless)
        monkeypatch.setattr(
            entity_extraction, "resolve_role_model_key", lambda role, **_: "gpt-5.4-mini"
        )
        client = MagicMock()
        client.respond = AsyncMock(return_value={"content": "{}"})
        with patch(
            "personal_agent.llm_client.factory.get_llm_client_for_key", return_value=client
        ) as get_client:
            await extract_entities_and_relationships(_USER, _ASSISTANT)

        assert get_client.call_args.kwargs == {"budget_role": "entity_extraction", "mode": None}
        kwargs = client.respond.await_args.kwargs
        assert kwargs["temperature"] == 0.0  # the FRE-758 pin of the paid deployment
        assert "priority" not in kwargs and "max_retries" not in kwargs  # cloud: as before


class TestTheSummaryWire:
    """AC-4: the summary call reads the mode of its binding (already wired by FRE-1907)."""

    @pytest.mark.asyncio
    async def test_summary_calls_glimmer_at_effort_low_with_the_sampler_of_the_mode(
        self, catalog: ModelConfig
    ) -> None:
        """The real ``_call_model``, the real client: model, effort, sampler and output cap."""
        from personal_agent.second_brain.session_summary import _MAX_OUTPUT_TOKENS, _call_model

        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            await _call_model("prompt", role_name=KEY, provider="slm_local", session_id="s-1")

        assert len(bodies) == 1
        body = bodies[0]
        assert body["model"] == "unsloth/muse-glimmer-1.5-ud-iq4-xs"
        assert body["reasoning_effort"] == "low"
        assert (body["temperature"], body["top_p"], body["top_k"]) == (1.0, 0.95, 64)
        assert body["max_tokens"] == _MAX_OUTPUT_TOKENS
        assert body["stream"] is True


class TestAServerThatDoesNotAnswer:
    """AC-6 (Mac off, model not loaded): a signal for the consolidator, not a fallback result."""

    @staticmethod
    def _transport(handle: Any) -> Any:
        return patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle)

    @pytest.mark.asyncio
    async def test_a_server_that_is_off_raises_extraction_unavailable(
        self, catalog: ModelConfig
    ) -> None:
        """A refused connection is not a fault of the capture."""

        async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("the model server is off", request=request)

        with wire_env(catalog, [], catalog.models[KEY].id), self._transport(handle):
            with pytest.raises(ExtractionUnavailable) as raised:
                await extract_entities_and_relationships(_USER, _ASSISTANT)

        assert isinstance(raised.value.__cause__, LLMConnectionError)

    @pytest.mark.asyncio
    async def test_a_tunnel_without_an_origin_raises_extraction_unavailable(
        self, catalog: ModelConfig
    ) -> None:
        """The tunnel answers 502 when the Mac sleeps: the same case."""

        async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, text="bad gateway", request=request)

        with wire_env(catalog, [], catalog.models[KEY].id), self._transport(handle):
            with pytest.raises(ExtractionUnavailable):
                await extract_entities_and_relationships(_USER, _ASSISTANT)

    @pytest.mark.asyncio
    async def test_a_tunnel_error_530_raises_extraction_unavailable(
        self, catalog: ModelConfig
    ) -> None:
        """FRE-2041: the tunnel answers 530 (error 1033) when the Mac is off for days: the same case.

        The 52x family ended at 529 before, so a 530 was a counted attempt and, after five, a stub
        Turn with no facts.
        """

        async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
            return httpx.Response(530, text="error code: 1033", request=request)

        with wire_env(catalog, [], catalog.models[KEY].id), self._transport(handle):
            with pytest.raises(ExtractionUnavailable) as raised:
                await extract_entities_and_relationships(_USER, _ASSISTANT)

        assert isinstance(raised.value.__cause__, LLMServerError)

    @pytest.mark.asyncio
    async def test_a_model_that_is_not_loaded_raises_extraction_unavailable(
        self, catalog: ModelConfig
    ) -> None:
        """HTTP 404 `model_not_found` (the model is not loaded) is the same case."""

        async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                404,
                json={"error": {"code": "model_not_found", "message": "model_not_found"}},
                request=request,
            )

        with wire_env(catalog, [], catalog.models[KEY].id), self._transport(handle):
            with pytest.raises(ExtractionUnavailable):
                await extract_entities_and_relationships(_USER, _ASSISTANT)

    @pytest.mark.asyncio
    async def test_a_plain_500_is_a_counted_fallback(self, catalog: ModelConfig) -> None:
        """A server that answers 500 to this one request is a fault of the capture, not of the Mac.

        If it were "unavailable", a capture that crashes the server would never be counted and
        never get its stub Turn, and every pass would stop in front of it for ever.
        """

        async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="template error", request=request)

        with wire_env(catalog, [], catalog.models[KEY].id), self._transport(handle):
            result = await extract_entities_and_relationships(_USER, _ASSISTANT)

        assert result["summary"] == default_extraction_summary(_USER)

    @pytest.mark.asyncio
    async def test_the_error_class_reaches_the_call_stats_sink(self, catalog: ModelConfig) -> None:
        """The eval harnesses still learn the class of an error when they run on the local path."""

        async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("the model server is off", request=request)

        sink: list[dict[str, Any]] = []
        with wire_env(catalog, [], catalog.models[KEY].id), self._transport(handle):
            with pytest.raises(ExtractionUnavailable):
                await extract_entities_and_relationships(_USER, _ASSISTANT, call_stats_sink=sink)

        assert [row["error_class"] for row in sink] == ["LLMConnectionError"]

    @pytest.mark.asyncio
    async def test_no_free_slot_raises_extraction_unavailable(self, catalog: ModelConfig) -> None:
        """A wait for a slot that ran out means the Mac is busy: the capture stays open."""
        client = MagicMock()
        client.respond = AsyncMock(side_effect=InferenceSlotTimeout("no slot"))
        with patch("personal_agent.llm_client.factory.get_llm_client_for_key", return_value=client):
            with pytest.raises(ExtractionUnavailable):
                await extract_entities_and_relationships(_USER, _ASSISTANT)

    @pytest.mark.asyncio
    async def test_text_that_is_not_json_is_still_a_counted_fallback(
        self, catalog: ModelConfig
    ) -> None:
        """A reply that the parser rejects is a fault of this call: the fallback, as before."""
        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies, catalog.models[KEY].id):
            result = await extract_entities_and_relationships(_USER, _ASSISTANT)

        assert result["entities"] == []
        assert result["summary"] == default_extraction_summary(_USER)

    @pytest.mark.asyncio
    async def test_a_cloud_deployment_keeps_the_fallback(
        self, catalog: ModelConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only a local deployment raises: gpt-5.4-mini that fails gives the fallback and a count."""
        monkeypatch.setattr(
            entity_extraction, "resolve_role_model_key", lambda role, **_: "gpt-5.4-mini"
        )
        client = MagicMock()
        client.respond = AsyncMock(side_effect=LLMConnectionError("down"))
        with patch("personal_agent.llm_client.factory.get_llm_client_for_key", return_value=client):
            result = await extract_entities_and_relationships(_USER, _ASSISTANT)

        assert result["summary"] == default_extraction_summary(_USER)
