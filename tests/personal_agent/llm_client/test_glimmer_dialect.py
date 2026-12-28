"""FRE-2020: the ``splash_glimmer`` dialect and the ``muse-glimmer-1.5`` catalog entry.

Muse Glimmer 1.5 (UD-IQ4_XS) runs on the Splash server of the owner's Mac, beside Qwen4, behind the
same base URL. The wire form that was measured has the effort at the TOP level of the body
(low, medium, high), temperature 1.0, top_p 0.95 and top_k 64, with streaming and strict tool
definitions. It has no ``chat_template_kwargs``, ``min_p``, penalty, ``cache_prompt`` or
``return_progress``.

Every wire assertion reads the serialized request body that the real factory door, the real
client and the real ``litellm.acompletion()`` put on a stubbed transport. The bodies of the other
local models are pinned in ``test_fre1909_existing_wire_unchanged.py``.

The Glimmer chat template (the fixture of the Splash 1.9.2 sources) renders the
``reasoning_content`` of EVERY assistant message, at every position, as a message to ``self``. It
reads no ``preserve_thinking`` and has no rule about the last user turn. The dialect therefore
sends no key for the reasoning of earlier rounds, and the prompt stays byte-equal when each
assistant message carries the same ``reasoning_content`` in every later request. The replay tests
below send the real client the messages of real orchestrator turns.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]
from pydantic import ValidationError

from personal_agent.config import config_guard, settings
from personal_agent.config.model_loader import load_model_config
from personal_agent.llm_client.litellm_client import (
    _dialect_params,
    declared_chat_template_kwargs,
)
from personal_agent.llm_client.models import (
    DIALECT_FIELDS,
    LANDING_ACCEPTS_JSON_SCHEMA,
    LANDING_SCHEMA_BREAKS_PREFIX_CACHE,
    SYNTHESIS_RETAINS_TOOLS,
    Dialect,
    ModelConfig,
    ModelDefinition,
    ModeSpec,
    Placement,
    ProviderDefinition,
)
from tests.personal_agent.llm_client.wire_harness import send_mode, wire_without_messages

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CATALOG_PATH = _REPO_ROOT / "config" / "models.yaml"

KEY = "muse-glimmer-1.5"
EXPECTED_EFFORT = {"default": "medium", "fast": "low", "deep": "high", "worker": "low"}

#: The whole request body without messages, for each mode, as canonical JSON (sorted keys).
GOLDEN: dict[str, str] = {
    mode: (
        '{"max_tokens": 16384, "model": "unsloth/muse-glimmer-1.5-ud-iq4-xs", '
        f'"reasoning_effort": "{effort}", "stream": true, "stream_options": {{"include_usage": true}}, '
        '"temperature": 1.0, "top_k": 64, "top_p": 0.95}'
    )
    for mode, effort in EXPECTED_EFFORT.items()
}

#: Keys that the llama.cpp dialects send and that this dialect must never send.
_ABSENT_KEYS = (
    "chat_template_kwargs",
    "cache_prompt",
    "return_progress",
    "min_p",
    "repetition_penalty",
    "presence_penalty",
    "frequency_penalty",
    "extra_body",
    "allowed_openai_params",
    "preserve_thinking",
    "enable_thinking",
    "thinking_budget_tokens",
)

_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "Fetch a page.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_note",
            "description": "Read a note.",
            "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}},
        },
    },
]


@pytest.fixture(scope="module")
def real_catalog() -> ModelConfig:
    return load_model_config(_CATALOG_PATH)


def _catalog(mode_body: dict[str, Any], dialect: Dialect = Dialect.SPLASH_GLIMMER) -> ModelConfig:
    return ModelConfig(
        providers={
            "slm_local": ProviderDefinition(
                base_url="https://slm.test.example/v1",
                auth_env=None,
                placement=Placement.LOCAL,
                max_concurrency=3,
                dialect=Dialect.LLAMACPP_QWEN,
            )
        },
        models={
            "m": ModelDefinition(
                id="m",
                provider="slm_local",
                dialect=dialect,
                context_length=8192,
                max_concurrency=1,
                default_timeout=60,
                default_mode="default",
                modes={"default": ModeSpec.model_validate(mode_body)},
            )
        },
    )


class TestEntry:
    def test_entry_is_declared_on_the_qwen4_provider_with_its_own_id_and_dialect(
        self, real_catalog: ModelConfig
    ) -> None:
        entry = real_catalog.models[KEY]
        assert entry.id == "unsloth/muse-glimmer-1.5-ud-iq4-xs"
        assert entry.provider == real_catalog.models["qwen4-35b-a3b"].provider == "slm_local"
        assert entry.dialect is Dialect.SPLASH_GLIMMER
        assert real_catalog.placement_of(KEY) is Placement.LOCAL
        assert entry.endpoint == real_catalog.models["qwen4-35b-a3b"].endpoint

    def test_limits(self, real_catalog: ModelConfig) -> None:
        entry = real_catalog.models[KEY]
        assert entry.context_length == 131072
        assert entry.quantization == "UD-IQ4_XS"
        assert entry.default_mode == "default"
        assert entry.max_concurrency <= real_catalog.providers["slm_local"].max_concurrency

    def test_the_modes_and_their_efforts(self, real_catalog: ModelConfig) -> None:
        modes = real_catalog.models[KEY].modes
        assert {name: spec.reasoning_effort for name, spec in modes.items()} == EXPECTED_EFFORT

    def test_every_mode_carries_the_makers_sampler(self, real_catalog: ModelConfig) -> None:
        for spec in real_catalog.models[KEY].modes.values():
            assert (spec.temperature, spec.top_p, spec.top_k) == (1.0, 0.95, 64)
            assert spec.min_p is None
            assert spec.presence_penalty is None and spec.repeat_penalty is None

    def test_the_entry_is_a_preview_and_takes_pictures(self, real_catalog: ModelConfig) -> None:
        entry = real_catalog.models[KEY]
        assert entry.status == "preview"
        assert entry.supports_vision is True

    def test_the_worker_mode_exists_for_a_sub_agent_that_follows_the_choice(
        self, real_catalog: ModelConfig
    ) -> None:
        """An ``inherit`` sub_agent asks the choice for ``worker``: Glimmer declares it.

        FRE-2028 binds sub_agent to Qwen4, so the mechanism is not read from the file here.
        The test states what stays true if the role binds ``inherit`` again.
        """
        assert real_catalog.roles["sub_agent"].mode == "worker"
        assert "worker" in real_catalog.models[KEY].modes


class TestTheBindings:
    """FRE-2028: Glimmer is the bound primary. Qwen4 is the sub agent. The primary stays open."""

    def test_the_primary_is_glimmer_and_stays_selectable(self, real_catalog: ModelConfig) -> None:
        assert real_catalog.roles["primary"].deployment == KEY
        assert real_catalog.roles["primary"].open is True

    def test_the_sub_agent_is_qwen4_in_the_worker_mode(self, real_catalog: ModelConfig) -> None:
        binding = real_catalog.roles["sub_agent"]
        assert binding.deployment == "qwen4-35b-a3b" and binding.mode == "worker"

    def test_the_picker_offers_it_for_the_primary_when_the_server_serves_it(
        self, real_catalog: ModelConfig
    ) -> None:
        from personal_agent.config.model_loader import is_selectable_binding, role_candidates

        assert is_selectable_binding("primary", KEY, real_catalog)
        served = {"slm_local": {real_catalog.models[KEY].id}}
        offered = role_candidates(
            "primary", real_catalog, {"slm_local": True}, served_model_ids=served
        )
        assert KEY in offered

    def test_the_picker_does_not_offer_it_when_the_server_does_not_serve_it(
        self, real_catalog: ModelConfig
    ) -> None:
        served = {"slm_local": {real_catalog.models["qwen4-35b-a3b"].id}}
        offered = role_candidates_for_primary(real_catalog, served)
        assert "qwen4-35b-a3b" in offered
        assert KEY not in offered


def role_candidates_for_primary(catalog: ModelConfig, served: dict[str, set[str]]) -> list[str]:
    from personal_agent.config.model_loader import role_candidates

    return role_candidates("primary", catalog, {"slm_local": True}, served_model_ids=served)


class TestWire:
    """AC-1: the exact request body of each mode."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", sorted(EXPECTED_EFFORT))
    async def test_each_mode_sends_exactly_the_measured_body(
        self, real_catalog: ModelConfig, mode: str
    ) -> None:
        body = await send_mode(real_catalog, KEY, mode)
        assert wire_without_messages(body) == GOLDEN[mode]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", sorted(EXPECTED_EFFORT))
    async def test_the_effort_is_top_level_and_no_llamacpp_key_travels(
        self, real_catalog: ModelConfig, mode: str
    ) -> None:
        body = await send_mode(real_catalog, KEY, mode)
        assert body["reasoning_effort"] == EXPECTED_EFFORT[mode]
        for key in _ABSENT_KEYS:
            assert key not in body, key

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", sorted(EXPECTED_EFFORT))
    async def test_a_request_with_tools_sends_each_tool_strict_and_nothing_else_changed(
        self, real_catalog: ModelConfig, mode: str
    ) -> None:
        body = await send_mode(real_catalog, KEY, mode, tools=_TOOLS)
        tool_keys = ("tools", "tool_choice", "parallel_tool_calls")
        assert (
            wire_without_messages({k: v for k, v in body.items() if k not in tool_keys})
            == (GOLDEN[mode])
        )
        sent = body["tools"]
        assert [t["function"]["strict"] for t in sent] == [True, True]
        assert [
            {**t, "function": {k: v for k, v in t["function"].items() if k != "strict"}}
            for t in sent
        ] == _TOOLS
        assert body["tool_choice"] == "auto"
        assert body["parallel_tool_calls"] is True

    @pytest.mark.asyncio
    async def test_the_caller_list_of_tools_is_not_changed(self, real_catalog: ModelConfig) -> None:
        before = json.dumps(_TOOLS, sort_keys=True)
        await send_mode(real_catalog, KEY, "default", tools=_TOOLS)
        assert json.dumps(_TOOLS, sort_keys=True) == before

    def test_the_builder_declares_no_chat_template_kwargs_for_it(
        self, real_catalog: ModelConfig
    ) -> None:
        mode = real_catalog.models[KEY].resolve_mode("default")
        assert declared_chat_template_kwargs(Dialect.SPLASH_GLIMMER, mode) is None

    def test_the_param_block_holds_the_effort_and_top_k_in_extra_body_only(
        self, real_catalog: ModelConfig
    ) -> None:
        mode = real_catalog.models[KEY].resolve_mode("deep")
        params = _dialect_params(Dialect.SPLASH_GLIMMER, mode)
        assert params == {
            "extra_body": {"reasoning_effort": "high", "top_k": 64},
            "temperature": 1.0,
            "top_p": 0.95,
        }


class TestWireStartHash:
    """The effort is written into the system block, so a change of it moves the start hash."""

    @pytest.mark.asyncio
    async def test_a_new_effort_changes_the_hash_and_the_same_effort_does_not(
        self, real_catalog: ModelConfig
    ) -> None:
        from personal_agent.llm_client.factory import get_llm_client_for_key
        from tests.personal_agent.llm_client.wire_harness import wire_env

        hashes: dict[str, str] = {}
        with wire_env(real_catalog, [], real_catalog.models[KEY].id):
            for mode in ("default", "fast", "worker"):
                client = get_llm_client_for_key(KEY, budget_role="main_inference", mode=mode)
                hashes[mode] = client.wire_start_hash(
                    messages=[{"role": "user", "content": "hello"}],
                    system_prompt="You are a helper.",
                    tools=_TOOLS,
                    trace_id="t-fre2020",
                )
        assert hashes["default"] != hashes["fast"]
        assert hashes["fast"] == hashes["worker"]  # both effort low, same sampler


class TestLoaderAndGuard:
    def test_the_dialect_accepts_only_what_the_measured_body_holds(self) -> None:
        assert DIALECT_FIELDS[Dialect.SPLASH_GLIMMER] == {
            "reasoning_effort",
            "temperature",
            "top_p",
            "top_k",
            "seed",
        }

    @pytest.mark.parametrize("effort", ["none", "xhigh", "max"])
    def test_an_effort_outside_the_measured_three_is_refused(self, effort: str) -> None:
        with pytest.raises((ValidationError, ValueError), match="domain"):
            _catalog({"reasoning_effort": effort})

    @pytest.mark.parametrize("effort", ["low", "medium", "high"])
    def test_the_measured_efforts_load(self, effort: str) -> None:
        assert _catalog({"reasoning_effort": effort, "top_k": 64}).models["m"].modes["default"]

    def test_a_mode_with_no_effort_is_refused(self) -> None:
        with pytest.raises((ValidationError, ValueError), match="must set reasoning_effort"):
            _catalog({"temperature": 1.0})

    @pytest.mark.parametrize(
        "field", [{"min_p": 0.1}, {"presence_penalty": 0.5}, {"repeat_penalty": 1.1}]
    )
    def test_a_sampler_that_the_measured_body_lacks_is_refused(self, field: dict[str, Any]) -> None:
        with pytest.raises((ValidationError, ValueError), match="does not accept"):
            _catalog({"reasoning_effort": "low", **field})

    def test_a_thinking_switch_is_refused(self) -> None:
        with pytest.raises((ValidationError, ValueError), match="does not accept"):
            _catalog({"reasoning_effort": "low", "enable_thinking": True})

    def test_the_dispatch_tables_have_a_row_for_it(self) -> None:
        assert SYNTHESIS_RETAINS_TOOLS[Dialect.SPLASH_GLIMMER] is True
        assert LANDING_ACCEPTS_JSON_SCHEMA[Dialect.SPLASH_GLIMMER] is False
        assert LANDING_SCHEMA_BREAKS_PREFIX_CACHE[Dialect.SPLASH_GLIMMER] is False

    def test_the_reasoning_guard_reads_the_effort_as_the_declaration(self) -> None:
        catalog = yaml.safe_load(_CATALOG_PATH.read_text())
        projected = config_guard._project_default_mode(catalog["models"][KEY])
        assert projected["_dialect_thinking_declared"] is True
        assert projected["reasoning_effort"] == "medium"

    def test_the_real_repo_passes_the_reasoning_guard_with_the_entry_in_it(self) -> None:
        """The entry is reachable through the open primary role, so the guard reads it."""
        assert config_guard.check_reasoning_declaration(_REPO_ROOT, verify_wire=False) == []


class TestBrokerAndDrops:
    def test_the_broker_drops_a_call_site_temperature_for_it(self) -> None:
        from unittest.mock import MagicMock

        from personal_agent.dev_broker.dispatch import refuses_temperature

        client = MagicMock()
        client.dialect_for_role.return_value = Dialect.SPLASH_GLIMMER
        assert refuses_temperature(client) is True

    def test_the_template_never_drops_the_reasoning_so_a_mid_turn_take_may_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        from personal_agent.orchestrator import executor as ex

        client = MagicMock()
        client.placement = Placement.LOCAL
        client.model_def = _catalog({"reasoning_effort": "medium"}).models["m"]
        client.dialect_for_role = MagicMock(return_value=Dialect.SPLASH_GLIMMER)
        for keep in (True, False):
            monkeypatch.setattr(settings, "conversation_keep_tool_results", keep)
            assert ex._template_drops_reasoning(client) is False


# ── AC-3: the earlier messages repeat byte for byte ───────────────────────────────────────

_THOUGHT = "I will read the next page and compare it with the first. " * 30


@pytest.fixture
def _kept_results() -> Iterator[None]:
    keep, limit = (
        settings.conversation_keep_tool_results,
        settings.conversation_history_limit_tokens,
    )
    settings.conversation_keep_tool_results = True
    settings.conversation_history_limit_tokens = 200_000
    try:
        yield
    finally:
        settings.conversation_keep_tool_results = keep
        settings.conversation_history_limit_tokens = limit


#: The message keys that the Glimmer template reads (the Splash 1.9.2 fixture of the template).
#: ``timestamp`` is read only with ``render_timestamp``, which Seshat never sends.
_TEMPLATE_KEYS = (
    "role",
    "content",
    "name",
    "reasoning_content",
    "reasoning",
    "recipient",
    "end_turn",
    "render_timestamp",
)


def _wire_messages(body: dict[str, Any]) -> list[str]:
    """The messages of a wire body, each as canonical JSON of what the Glimmer template reads.

    The template renders no tool call id. It reads ``tool_call_id`` only to find the name of a
    result that has no ``name`` of its own, and a stored result keeps its name. The stored ids are
    rewritten between turns, so they are left out here, as in the FRE-1990 flow test. The keys
    that no template line reads (the trace id of a stored row, for one) are left out too.
    """
    out: list[str] = []
    for message in body["messages"]:
        assert "render_timestamp" not in message
        if message["role"] == "tool":
            assert message.get("name"), "a result must carry its tool name"
        projected: dict[str, Any] = {k: message[k] for k in _TEMPLATE_KEYS if k in message}
        if message.get("tool_calls"):
            projected["tool_calls"] = [c["function"] for c in message["tool_calls"]]
        out.append(json.dumps(projected, sort_keys=True))
    return out


class TestReplayIsByteEqual:
    """AC-3: the second call of a turn and the next turn repeat the earlier messages exactly.

    Two real orchestrator turns on the offline harness (the model and the tools are scripted,
    everything else is the product code). The messages of each request go through the real
    Glimmer client, and the serialized wire messages are compared.
    """

    async def _requests(
        self, catalog: ModelConfig
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        from scripts.eval.fre1990 import offline

        from personal_agent.orchestrator import Orchestrator
        from personal_agent.orchestrator.session_history import load_history, store_turn

        texts = iter(("PAGE ONE " * 300, "PAGE TWO " * 300))
        registry = offline.build_registry({"fetch_url": lambda _args: next(texts)})
        orchestrator = Orchestrator()
        session_id = "fre2020-glimmer-replay"
        rows_0 = [
            offline.history_row("user", "Hello.", "t0"),
            offline.history_row("assistant", "Hello. How can I help?", "t0"),
        ]
        offline.seed_session(orchestrator, session_id, rows_0)
        steps = [
            offline.ScriptedStep(
                calls=(("fetch_url", {"url": f"https://example.org/{n}"}),),
                reasoning=_THOUGHT,
                text="Reading a page." if n == 0 else "",
            )
            for n in range(2)
        ]
        turn_1 = await offline.run_turn(
            orchestrator,
            session_id,
            "Compare the two pages.",
            "t1",
            steps,
            "They differ.",
            registry,
        )
        rows_1 = [
            *rows_0,
            offline.history_row("user", "Compare the two pages.", "t1"),
            offline.history_row("assistant", str(turn_1.result["reply"]), "t1"),
        ]
        exchange = store_turn(
            turn_1.result.get("tool_rounds", ()), "t1", turn_1.result.get("sent_turn")
        )
        assert exchange is not None
        history = load_history(rows_1, [exchange], limit_tokens=200_000).messages
        offline.seed_session(orchestrator, session_id, history)
        turn_2 = await offline.run_turn(
            orchestrator, session_id, "Which is longer?", "t2", [], "ok", registry
        )
        bodies: list[dict[str, Any]] = []
        for request in [*turn_1.requests, turn_2.requests[0]]:
            bodies.append(
                await send_mode(
                    catalog,
                    KEY,
                    "default",
                    messages=request.messages,
                    tools=request.tools,
                    system_prompt=request.system_prompt,
                )
            )
        return bodies[: len(turn_1.requests)], bodies[len(turn_1.requests) :]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("_kept_results")
    async def test_each_call_of_a_turn_extends_the_one_before_it_byte_for_byte(
        self, real_catalog: ModelConfig
    ) -> None:
        turn_1, _ = await self._requests(real_catalog)
        assert len(turn_1) >= 3
        thoughts = [m.get("reasoning_content") for m in turn_1[-1]["messages"]]
        assert any(thoughts), "the scripted reasoning must reach the wire"
        for earlier, later in zip(turn_1, turn_1[1:], strict=False):
            sent = _wire_messages(earlier)
            assert _wire_messages(later)[: len(sent)] == sent
            # The start of the request, the tools and the effort do not move inside a turn.
            assert later["tools"] == earlier["tools"]
            assert later["reasoning_effort"] == earlier["reasoning_effort"]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("_kept_results")
    async def test_the_next_turn_starts_with_every_message_of_the_last_call_of_the_turn_before(
        self, real_catalog: ModelConfig
    ) -> None:
        turn_1, turn_2 = await self._requests(real_catalog)
        last = _wire_messages(turn_1[-1])
        first = _wire_messages(turn_2[0])
        assert first[: len(last)] == last
        assert turn_2[0]["tools"] == turn_1[-1]["tools"]
        # The reasoning of the earlier rounds is still on the wire, in the same messages.
        assert [m.get("reasoning_content") for m in turn_2[0]["messages"][: len(last)]] == [
            m.get("reasoning_content") for m in turn_1[-1]["messages"]
        ]


# ── AC-4: a choice of a model that the server does not serve ───────────────────────────────


class TestModelNotServed:
    """Splash answers HTTP 404 ``model_not_found`` for an id that it does not serve.

    The picker offers the entry only while ``/v1/models`` lists it. A stored choice, or a choice
    made before the model was unloaded, still reaches the server. It must end in a clear message
    and never in the generic failure text.
    """

    @staticmethod
    def _not_found(code: str = "model_not_found") -> Exception:
        import httpx
        from litellm.exceptions import NotFoundError

        request = httpx.Request("POST", "https://slm.test.example/v1/chat/completions")
        response = httpx.Response(
            404,
            request=request,
            json={
                "error": {
                    "message": "model unsloth/muse-glimmer-1.5-ud-iq4-xs not found",
                    "code": code,
                }
            },
        )
        return NotFoundError(
            message=f'{{"error": {{"message": "model not found", "code": "{code}"}}}}',
            model="unsloth/muse-glimmer-1.5-ud-iq4-xs",
            llm_provider="openai",
            response=response,
        )

    def test_a_model_not_found_answer_maps_to_its_own_error(self) -> None:
        from personal_agent.llm_client.litellm_client import _map_local_dispatch_error
        from personal_agent.llm_client.types import LLMModelNotServed

        assert isinstance(_map_local_dispatch_error(self._not_found()), LLMModelNotServed)

    @staticmethod
    def _unavailable(detail: str) -> Exception:
        import httpx
        from litellm.exceptions import ServiceUnavailableError

        request = httpx.Request("POST", "https://slm.test.example/v1/chat/completions")
        return ServiceUnavailableError(
            message=f"OpenAIException - Error code: 503 - {{'detail': \"{detail}\"}}",
            model="unsloth/muse-glimmer-1.5-ud-iq4-xs",
            llm_provider="openai",
            response=httpx.Response(503, request=request, json={"detail": detail}),
        )

    def test_a_disabled_model_maps_to_the_same_error(self) -> None:
        """The router on the Mac answers 503 for a configured model that is switched off (live, 2026-12-28)."""
        from personal_agent.llm_client.litellm_client import _map_local_dispatch_error
        from personal_agent.llm_client.types import LLMModelNotServed, LLMServerError

        mapped = _map_local_dispatch_error(
            self._unavailable(
                "Model 'unsloth/muse-glimmer-1.5-ud-iq4-xs' is configured but currently disabled."
            ),
            "unsloth/muse-glimmer-1.5-ud-iq4-xs",
        )
        assert isinstance(mapped, LLMModelNotServed)
        assert mapped.model_id == "unsloth/muse-glimmer-1.5-ud-iq4-xs"
        # A failed helper stops its siblings only for a server error (sub_agent.py, FRE-1501).
        assert isinstance(mapped, LLMServerError)

    def test_another_503_stays_a_server_error(self) -> None:
        from personal_agent.llm_client.litellm_client import _map_local_dispatch_error
        from personal_agent.llm_client.types import LLMServerError

        assert isinstance(
            _map_local_dispatch_error(self._unavailable("backend is starting")), LLMServerError
        )

    def test_another_404_stays_the_generic_error(self) -> None:
        from personal_agent.llm_client.litellm_client import _map_local_dispatch_error
        from personal_agent.llm_client.types import LLMClientError, LLMModelNotServed

        mapped = _map_local_dispatch_error(self._not_found("not_found"))
        assert isinstance(mapped, LLMClientError) and not isinstance(mapped, LLMModelNotServed)

    def test_the_owner_reads_which_model_is_missing_and_what_to_do(self) -> None:
        from personal_agent.error_classification import classify_error
        from personal_agent.llm_client.types import LLMModelNotServed

        classified = classify_error(LLMModelNotServed("unsloth/muse-glimmer-1.5-ud-iq4-xs"))
        assert classified.category == "model_server"
        assert "not loaded" in classified.reason
        assert "unsloth/muse-glimmer-1.5-ud-iq4-xs" in classified.reason
        assert "another model" in classified.next_step
        assert "retry" in classified.actions

    @pytest.mark.asyncio
    async def test_a_turn_call_for_an_unserved_model_raises_it(
        self, real_catalog: ModelConfig
    ) -> None:
        """The real client, a stubbed 404: the call raises the specific error, with the id."""
        from unittest.mock import patch

        import httpx

        from personal_agent.llm_client import litellm_client as lc
        from personal_agent.llm_client.factory import get_llm_client_for_key
        from personal_agent.llm_client.types import LLMModelNotServed, ModelRole
        from personal_agent.telemetry.trace import SystemTraceContext
        from tests.personal_agent.llm_client.wire_harness import (
            _permissive_guard,
        )

        hits: list[int] = []

        async def _handle(_self: Any, request: httpx.Request) -> httpx.Response:
            hits.append(1)
            return httpx.Response(
                404,
                json={
                    "error": {
                        "message": "model unsloth/muse-glimmer-1.5-ud-iq4-xs not found",
                        "type": "invalid_request_error",
                        "code": "model_not_found",
                    }
                },
                request=request,
            )

        with (
            patch("personal_agent.llm_client.factory.load_model_config", return_value=real_catalog),
            patch("personal_agent.config.load_model_config", return_value=real_catalog),
            patch(
                "personal_agent.config.model_loader.load_model_config", return_value=real_catalog
            ),
            patch.object(lc, "get_domain_guard", return_value=_permissive_guard()),
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _handle),
        ):
            client = get_llm_client_for_key(KEY, budget_role="main_inference", mode="default")
            with pytest.raises(LLMModelNotServed, match="muse-glimmer-1.5"):
                await client.respond(
                    role=ModelRole.PRIMARY,
                    messages=[{"role": "user", "content": "hello"}],
                    trace_ctx=SystemTraceContext.new("fre2020"),
                )
        # A resend cannot find the model, so the call is sent once.
        assert len(hits) == 1
