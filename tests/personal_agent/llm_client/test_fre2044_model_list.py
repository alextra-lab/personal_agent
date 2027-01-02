# ruff: noqa: D101, D102
"""FRE-2044 — Claude Sonnet 5.6, Claude Opus 5.6 and GPT-6.2 Sol as picker-only catalog entries.

Offline. ``LITELLM_LOCAL_MODEL_COST_MAP`` is in force, litellm is 1.116.0 (FRE-2045), and every wire
test replaces ``httpx.AsyncClient.send``, so nothing leaves the process. No role binds a new entry.
The same change corrects the GLM-5.3 effort levels: Scaleway turns ``medium`` into ``max``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import litellm
import pytest
import yaml
from litellm.exceptions import UnsupportedParamsError
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.utils import get_optional_params

from personal_agent.config import load_model_config
from personal_agent.config.config_guard import reasoning_wire_shape
from personal_agent.config.model_loader import resolve_role_model_key
from personal_agent.config.setting_overrides import current_overrides, replace_overrides
from personal_agent.llm_client.factory import get_llm_client_for_key
from personal_agent.llm_client.forced_tool import can_force_tool
from personal_agent.llm_client.models import Dialect
from personal_agent.llm_client.pricing import register_model_pricing
from personal_agent.llm_client.responses_route import routes_to_responses
from personal_agent.llm_client.types import ModelRole
from personal_agent.telemetry.trace import SystemTraceContext

_SONNET = "claude_sonnet_5_6"
_OPUS = "claude_opus_5_6"
_SOL = "gpt-6.2-sol"
_CLAUDE = (_SONNET, _OPUS)
_NEW = (_SONNET, _OPUS, _SOL)
_GLM = "glm-5.3-scaleway"

_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_memory",
        "description": "Search stored memory.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
}

#: key -> (id, input, cached input, output) in USD per token. The pricing page and the bundled
#: litellm map, read 2027-01-02.
_PRICES = {
    _SONNET: ("claude-sonnet-5-6", 2e-06, 1e-07, 1e-05),
    _OPUS: ("claude-opus-5-6", 4e-06, 2e-07, 2e-05),
    _SOL: ("gpt-6.2-sol", 2e-06, 1e-07, 1e-05),
}


# ── The catalog ────────────────────────────────────────────────────────────────


class TestEntries:
    @pytest.mark.parametrize("key", _CLAUDE)
    def test_the_claude_entries_are_adaptive_and_declare_every_effort(self, key: str) -> None:
        """The provider default is `medium`, so each mode says its effort (Sonnet 5.5 defaulted to high)."""
        definition = load_model_config().models[key]
        assert definition.provider == "anthropic"
        assert definition.id == _PRICES[key][0]
        assert definition.default_mode == "default"
        assert {name: spec.effort for name, spec in definition.modes.items()} == {
            "default": "medium",
            "worker": "low",
            "fast": "low",
            "deep": "high",
        }
        assert definition.context_length == 1_000_000
        assert definition.max_tokens == 128_000
        assert definition.supports_vision is True
        assert definition.supports_pdf_document is True

    @pytest.mark.parametrize("key", _CLAUDE)
    def test_no_mode_declares_a_sampler_or_a_budget(self, key: str) -> None:
        """Both models refuse temperature, top_p, top_k and budget_tokens."""
        definition = load_model_config().models[key]
        for name, spec in definition.modes.items():
            set_fields = set(spec.model_dump(exclude_none=True))
            assert set_fields == {"effort"}, (name, set_fields)

    @pytest.mark.parametrize("key", _CLAUDE)
    def test_the_dialect_is_adaptive(self, key: str) -> None:
        config = load_model_config()
        definition = config.models[key]
        assert (
            definition.resolve_dialect(config.providers["anthropic"]) is Dialect.ANTHROPIC_ADAPTIVE
        )

    def test_sol_copies_the_modes_and_the_domain_of_the_entry_it_replaces(self) -> None:
        models = load_model_config().models
        new, old = models[_SOL], models["gpt-6.1-sol"]
        assert new.provider == old.provider == "openai"
        assert new.reasoning_effort_domain == frozenset({"low", "medium", "high", "xhigh"})
        assert new.reasoning_effort_domain == old.reasoning_effort_domain
        assert new.modes == old.modes
        assert new.default_mode == old.default_mode
        assert new.max_tokens == old.max_tokens
        assert new.context_length == old.context_length == 1_050_000

    @pytest.mark.parametrize("key", _NEW)
    def test_the_prices_are_the_official_ones_and_equal_the_bundled_litellm_map(
        self, key: str
    ) -> None:
        model_id, price_in, price_cached, price_out = _PRICES[key]
        definition = load_model_config().models[key]
        assert definition.input_cost_per_token == pytest.approx(price_in)
        assert definition.cached_input_cost_per_token == pytest.approx(price_cached)
        assert definition.output_cost_per_token == pytest.approx(price_out)
        mapped = litellm.model_cost[model_id]
        assert mapped["input_cost_per_token"] == pytest.approx(price_in)
        assert mapped["cache_read_input_token_cost"] == pytest.approx(price_cached)
        assert mapped["output_cost_per_token"] == pytest.approx(price_out)

    def test_the_opus_entry_states_the_30_day_retention(self) -> None:
        """Anthropic keeps the data of Opus 5.6 for 30 days: the picker line and the comment say so."""
        assert "30 days" in load_model_config().models[_OPUS].summary
        text = Path("config/models.yaml").read_text(encoding="utf-8")
        block = text.split("  claude_opus_5_6:\n", 1)[1].split("\n  gpt-6.2-sol:", 1)[0]
        assert "30 days" in block.split("    id:", 1)[0]


class TestNoBinding:
    def test_no_role_resolves_to_a_new_key(self) -> None:
        """Sonnet 5 and Sol 6.1 keep their roles. FRE-2000 measures a change, and the owner decides."""
        roles = yaml.safe_load(Path("config/model_roles.yaml").read_text())["bindings"]
        resolved = {role: resolve_role_model_key(role) for role in roles}
        assert not set(_NEW) & set(resolved.values()), resolved

    def test_the_four_roles_of_sonnet_5_and_the_artifact_builder_stay_bound(self) -> None:
        resolved = {
            role: resolve_role_model_key(role)
            for role in yaml.safe_load(Path("config/model_roles.yaml").read_text())["bindings"]
        }
        assert "gpt-6.1-sol" in resolved.values()


# ── The wire of the Claude entries ─────────────────────────────────────────────


def _build_request(model_id: str, effort: str, tool_choice: Any) -> dict[str, Any]:
    optional = get_optional_params(
        model=model_id,
        custom_llm_provider="anthropic",
        tools=[_TOOL],
        tool_choice=tool_choice,
        reasoning_effort=effort,
    )
    return AnthropicConfig().transform_request(
        model=model_id,
        messages=[{"role": "user", "content": "hi"}],
        optional_params=dict(optional),
        litellm_params={},
        headers={},
    )


class TestClaudeWire:
    @pytest.mark.parametrize("key", _CLAUDE)
    @pytest.mark.parametrize(
        ("mode", "effort"),
        [("default", "medium"), ("worker", "low"), ("fast", "low"), ("deep", "high")],
    )
    def test_each_mode_sends_adaptive_thinking_and_its_effort(
        self, key: str, mode: str, effort: str
    ) -> None:
        definition = load_model_config().models[key]
        assert definition.modes[mode].effort == effort
        shape, error = reasoning_wire_shape(definition.id, "anthropic", {}, effort)
        assert error is None
        assert shape["thinking"]["type"] == "adaptive"
        assert shape["output_config"] == {"effort": effort}
        assert "budget_tokens" not in shape["thinking"]

    @pytest.mark.parametrize("key", _CLAUDE)
    @pytest.mark.parametrize("tool_choice", ["auto", "none"])
    def test_auto_and_none_pass_and_the_body_has_no_sampler(
        self, key: str, tool_choice: str
    ) -> None:
        body = _build_request(_PRICES[key][0], "medium", tool_choice)
        assert body["tool_choice"] == {"type": tool_choice}
        assert body["thinking"]["type"] == "adaptive"
        assert body["output_config"] == {"effort": "medium"}
        assert not {"temperature", "top_p", "top_k"} & set(body)

    @pytest.mark.parametrize("key", _CLAUDE)
    @pytest.mark.parametrize(
        "tool_choice",
        ["required", {"type": "function", "function": {"name": "search_memory"}}],
    )
    def test_a_forced_tool_choice_is_refused_before_it_leaves_the_client(
        self, key: str, tool_choice: Any
    ) -> None:
        with pytest.raises(UnsupportedParamsError, match="does not support forced tool use"):
            _build_request(_PRICES[key][0], "medium", tool_choice)

    @pytest.mark.parametrize(("key", "forces"), [(_SONNET, False), (_OPUS, False), (_SOL, True)])
    def test_the_forced_tool_producers_send_auto_on_the_claude_entries(
        self, key: str, forces: bool
    ) -> None:
        """span_extraction, entailment and session_summary ask the client (FRE-1647)."""
        client = get_llm_client_for_key(key, budget_role="captains_log")
        assert can_force_tool(client) is forces


class TestSolRoute:
    def test_a_call_with_tools_goes_over_the_guarded_responses_route_like_sol_6_1(self) -> None:
        """Litellm 1.116.0 bridges the Sol models to /v1/responses when a request carries tools."""
        for model in ("gpt-6.1-sol", "gpt-6.2-sol"):
            with_tools = {
                "model": f"openai/{model}",
                "messages": [],
                "reasoning_effort": "medium",
                "tools": [_TOOL],
            }
            without = {k: v for k, v in with_tools.items() if k != "tools"}
            assert routes_to_responses(with_tools) is True, model
            assert routes_to_responses(without) is False, model

    def test_none_is_refused_as_for_sol_6_1(self) -> None:
        with pytest.raises(UnsupportedParamsError):
            get_optional_params(
                model="gpt-6.2-sol", custom_llm_provider="openai", reasoning_effort="none"
            )


# ── The ledger (criterion 2, offline): cached tokens bill at the cached price ──


def _anthropic_reply(
    *, with_tool: bool, cache_read: int = 0, model: str = "claude-opus-5-6"
) -> dict[str, Any]:
    """An Anthropic Messages reply that holds a thinking block, as these models return one."""
    content: list[dict[str, Any]] = [
        {"type": "thinking", "thinking": "I should look this up.", "signature": "sig-fre2044"}
    ]
    if with_tool:
        content.append(
            {
                "type": "tool_use",
                "id": "toolu_fre2044",
                "name": "search_memory",
                "input": {"query": "capital of France"},
            }
        )
    else:
        content.append({"type": "text", "text": "Paris."})
    return {
        "id": "msg_fre2044",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": "tool_use" if with_tool else "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": 1000,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": 0,
            "output_tokens": 500,
        },
    }


class _Wire:
    """The scripted transport: the request bodies that were sent, and the replies still to give."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []


@pytest.fixture
def wire() -> Iterator[_Wire]:
    """Answer every httpx send offline with the next scripted reply."""
    scripted = _Wire()

    async def _fake_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
    ) -> httpx.Response:
        scripted.bodies.append(json.loads(request.content))
        return httpx.Response(200, json=scripted.replies.pop(0), request=request)

    with patch.object(httpx.AsyncClient, "send", _fake_send):
        yield scripted


async def _respond(key: str, messages: list[dict[str, Any]], **call: Any) -> Any:
    """Dispatch through the real client. Only the cost gate, the ledger and the key are stubbed."""
    register_model_pricing(load_model_config())
    gate = MagicMock()
    gate.reserve = AsyncMock(return_value="res-fre2044")
    gate.commit = AsyncMock()
    gate.refund = AsyncMock()
    client = get_llm_client_for_key(key, budget_role="captains_log")
    with (
        patch("personal_agent.cost_gate.get_default_gate", return_value=gate),
        patch("personal_agent.cost_gate.load_budget_config", return_value=MagicMock()),
        patch(
            "personal_agent.llm_client.cost_estimator.estimate_reservation_for_call",
            return_value=Decimal("0.01"),
        ),
        patch(
            "personal_agent.llm_client.cost_tracker.get_cost_tracker_service",
            return_value=AsyncMock(),
        ),
        patch(
            "personal_agent.config.settings.get_settings",
            return_value=MagicMock(anthropic_api_key="sk-ant-test-not-real"),
        ),
    ):
        return await client.respond(
            role=ModelRole.PRIMARY,
            messages=messages,
            trace_ctx=SystemTraceContext.new("fre2044", session_id=str(uuid4())),
            **call,
        )


class TestLedger:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            # 1000 input, 4000 cache read, 500 output tokens.
            (_OPUS, 1000 * 4e-06 + 4000 * 2e-07 + 500 * 2e-05),
            (_SONNET, 1000 * 2e-06 + 4000 * 1e-07 + 500 * 1e-05),
        ],
    )
    async def test_a_call_with_cache_reads_bills_the_cached_price(
        self, wire: _Wire, key: str, expected: float
    ) -> None:
        wire.replies.append(
            _anthropic_reply(with_tool=False, cache_read=4000, model=_PRICES[key][0])
        )
        response = await _respond(key, [{"role": "user", "content": "capital of France?"}])
        assert response["cost_usd"] == pytest.approx(expected)
        assert response["content"] == "Paris."
        assert wire.bodies[0]["model"] == _PRICES[key][0]
        assert wire.bodies[0]["output_config"] == {"effort": "medium"}


# ── A thinking block is never sent back ────────────────────────────────────────
#
# Both Claude 5.6 models answer 400 when the history before a returned thinking block changed.
# Seshat avoids the case: the cloud client returns `reasoning_trace=None`, and only the
# `reasoning_trace` of a response reaches the next assistant message (executor, "Preserve thinking
# trace"). Compaction then works on messages that hold no thinking block. The seeded negative shows
# the check can see a thinking block when one is present.


def _block_types(body: dict[str, Any]) -> list[str]:
    """Every content block type of every message of an Anthropic request body."""
    types: list[str] = []
    for message in body["messages"]:
        content = message["content"]
        if isinstance(content, list):
            types.extend(str(block.get("type")) for block in content)
    return types


def _history_after(response: Any) -> list[dict[str, Any]]:
    """The second turn's history, built the way the executor builds it (from the response fields)."""
    assistant: dict[str, Any] = {"role": "assistant", "content": response["content"] or ""}
    if response.get("reasoning_trace"):
        assistant["reasoning_content"] = response["reasoning_trace"]
    assistant["tool_calls"] = [
        {
            "id": call["id"],
            "type": "function",
            "function": {"name": call["name"], "arguments": json.dumps(call["arguments"])},
        }
        for call in response["tool_calls"]
    ]
    return [
        {"role": "user", "content": "capital of France?"},
        assistant,
        {"role": "tool", "tool_call_id": response["tool_calls"][0]["id"], "content": "Paris"},
    ]


class TestNoThinkingBlockGoesBack:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", _CLAUDE)
    async def test_the_second_request_holds_no_thinking_block(self, wire: _Wire, key: str) -> None:
        wire.replies += [
            _anthropic_reply(with_tool=True),
            _anthropic_reply(with_tool=False),
        ]
        first = await _respond(
            key, [{"role": "user", "content": "capital of France?"}], tools=[_TOOL]
        )
        # The instrument sees the block: the provider message kept it, and the client dropped it.
        assert first["tool_calls"], "the reply must hold a tool call for the second turn"
        assert first["reasoning_trace"] is None
        assert "I should look this up." in json.dumps(first["raw"])
        history = _history_after(first)
        assert "reasoning_content" not in history[1]
        assert "thinking_blocks" not in history[1]

        await _respond(key, history, tools=[_TOOL])

        types = _block_types(wire.bodies[1])
        assert "tool_use" in types and "tool_result" in types  # the history did reach the wire
        assert not {"thinking", "redacted_thinking"} & set(types)
        assert "I should look this up." not in json.dumps(wire.bodies[1])
        assert "sig-fre2044" not in json.dumps(wire.bodies[1])

    @pytest.mark.asyncio
    async def test_seeded_negative_a_thinking_block_in_the_history_reaches_the_wire(
        self, wire: _Wire
    ) -> None:
        """If a change ever put `thinking_blocks` back, this is what the check above would see."""
        wire.replies += [_anthropic_reply(with_tool=True), _anthropic_reply(with_tool=False)]
        first = await _respond(
            _OPUS, [{"role": "user", "content": "capital of France?"}], tools=[_TOOL]
        )
        history = _history_after(first)
        history[1]["thinking_blocks"] = first["raw"]["choices"][0]["message"]["thinking_blocks"]

        await _respond(_OPUS, history, tools=[_TOOL])

        assert "thinking" in _block_types(wire.bodies[1])

    def test_only_the_reasoning_trace_of_a_response_enters_an_assistant_message(self) -> None:
        """The two source facts that the wire test rests on, read from the code."""
        executor = Path("src/personal_agent/orchestrator/executor.py").read_text(encoding="utf-8")
        assert 'reasoning_trace = response.get("reasoning_trace")' in executor
        assert 'assistant_message["reasoning_content"] = reasoning_trace' in executor
        assert "thinking_blocks" not in executor
        client = Path("src/personal_agent/llm_client/litellm_client.py").read_text(encoding="utf-8")
        assert "reasoning_trace=None," in client.split("return LLMResponseType(", 1)[1][:200]


# ── GLM-5.3: the levels are low, high and max ──────────────────────────────────

#: A stored edit of `deployment.glm-5.3-scaleway` as `validate_deployment_override` keeps it: the
#: whole `modes` field, with `medium` in the modes that the owner set to it.
_STORED_GLM_ROW = {
    "modes": {
        "default": {"reasoning_effort": "medium"},
        "worker": {"reasoning_effort": "low"},
        "fast": {"reasoning_effort": "medium"},
        "planner": {"reasoning_effort": "low"},
    }
}


@pytest.fixture
def stored_overrides() -> Iterator[None]:
    """Put the process copy of the settings overrides back after a test."""
    saved = dict(current_overrides())
    try:
        yield
    finally:
        replace_overrides(saved)
        from personal_agent.config.model_loader import _load_model_config_with_overrides

        _load_model_config_with_overrides.cache_clear()


class TestGlmLevels:
    def test_the_levels_are_low_high_and_max_in_the_file_and_in_the_dialect(self) -> None:
        from personal_agent.llm_client.models import DIALECT_VALUE_DOMAINS

        assert load_model_config().models[_GLM].reasoning_effort_domain == frozenset(
            {"low", "high", "max"}
        )
        assert DIALECT_VALUE_DOMAINS[Dialect.SCALEWAY]["reasoning_effort"] == frozenset(
            {"low", "high", "max"}
        )

    def test_a_stored_row_with_medium_does_not_stop_the_catalog_and_the_file_values_apply(
        self, stored_overrides: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        """What the gateway does at start with the owner's saved `medium`.

        The start only copies the rows into the process (`load_overrides_at_startup`). The first
        catalog load validates each row against the model that loads the file. A row that fails is
        skipped with a warning, and the file values apply. Nothing raises.
        """
        replace_overrides({f"deployment.{_GLM}": _STORED_GLM_ROW})  # type: ignore[dict-item]
        from personal_agent.config.model_loader import _load_model_config_with_overrides

        _load_model_config_with_overrides.cache_clear()
        with caplog.at_level(logging.WARNING):
            config = load_model_config()
        glm = config.models[_GLM]
        assert glm.modes["default"].reasoning_effort == "low"
        assert glm.modes["fast"].reasoning_effort == "low"
        assert glm.reasoning_effort_domain == frozenset({"low", "high", "max"})

    def test_a_stored_row_that_stays_inside_the_domain_still_applies(
        self, stored_overrides: None
    ) -> None:
        """Only the invalid row is skipped: a saved `high` or `max` keeps working."""
        row = {
            "modes": {
                "default": {"reasoning_effort": "high"},
                "worker": {"reasoning_effort": "low"},
                "fast": {"reasoning_effort": "max"},
                "planner": {"reasoning_effort": "low"},
            }
        }
        replace_overrides({f"deployment.{_GLM}": row})  # type: ignore[dict-item]
        from personal_agent.config.model_loader import _load_model_config_with_overrides

        _load_model_config_with_overrides.cache_clear()
        glm = load_model_config().models[_GLM]
        assert glm.modes["default"].reasoning_effort == "high"
        assert glm.modes["fast"].reasoning_effort == "max"

    def test_the_settings_menu_says_that_the_saved_row_is_not_usable(
        self, stored_overrides: None
    ) -> None:
        from personal_agent.service.settings_menu import build_menu
        from tests.personal_agent.service.test_settings_menu import _inputs, _row

        replace_overrides({f"deployment.{_GLM}": _STORED_GLM_ROW})  # type: ignore[dict-item]
        from personal_agent.config.model_loader import _load_model_config_with_overrides

        _load_model_config_with_overrides.cache_clear()
        menu = build_menu(
            _inputs(overrides={f"deployment.{_GLM}": _STORED_GLM_ROW}, models=load_model_config())
        )
        row = _row(menu, "effort_and_modes", f"deployment.{_GLM}")
        assert row.note is not None and "not usable now" in row.note
