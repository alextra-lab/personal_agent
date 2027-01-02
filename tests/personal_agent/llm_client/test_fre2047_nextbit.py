"""FRE-2047 — Nextbit as a picker-only cloud provider: Glimmer, Qwen4 and DeepSeek Flash.

Offline. No test here reaches the network: dispatch tests replace ``httpx.AsyncClient.send`` (the
one method every httpx client sends through, the guarded client included) and assert the request
it caught. The wire facts come from direct calls on 2027-01-02 (the notes on the ticket).

Two addresses, one key:

* the EU address carries Glimmer and Qwen4, and
* the general address carries DeepSeek Flash only (the EU address refuses it).

litellm 1.114.2 does not know the provider (``nextbit/<id>`` fails with "LLM Provider NOT
provided"), so a call dispatches as its OpenAI-compatible provider. The tests below run litellm's
own parameter check and cost code. Only the HTTP send is replaced.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import pytest
import yaml
from pydantic import ValidationError

from personal_agent.config import load_model_config
from personal_agent.config.model_loader import resolve_role_model_key, role_candidates
from personal_agent.error_classification import classify_error
from personal_agent.llm_client import offered_models as om
from personal_agent.llm_client.models import (
    DIALECT_FIELDS,
    DIALECT_VALUE_DOMAINS,
    Dialect,
    ModelConfig,
    Placement,
    landing_accepts_json_schema,
    litellm_model_string,
    synthesis_retains_tools,
)
from personal_agent.llm_client.pricing import register_model_pricing
from personal_agent.llm_client.types import (
    DialectParameterRejected,
    LLMClientError,
    LLMProviderAccountError,
    ModelRole,
)
from personal_agent.security import _guard_request_hook
from personal_agent.telemetry.trace import SystemTraceContext

_REPO = Path(__file__).resolve().parents[3]
_GLIMMER = "muse-glimmer-1.5-nextbit"
_QWEN = "qwen4-35b-nextbit"
_FLASH = "deepseek-v4.1-flash-nextbit"
_EU_KEYS = (_GLIMMER, _QWEN)
_NEW_KEYS = (_GLIMMER, _QWEN, _FLASH)
_SECRET = "pk_test-secret-not-real"
_SESSION_ID = "6f0c2a1e-4b7d-4c53-9a2e-2047a0000001"
_EU_HOST = "eu.api.nextbit256.com"
_GENERAL_HOST = "api.nextbit256.com"
_HOST = {_GLIMMER: _EU_HOST, _QWEN: _EU_HOST, _FLASH: _GENERAL_HOST}
#: The catalog provider that the ledger and the events name. The general address is its own
#: provider, so Flash reads ``nextbit_general``.
_PROVIDER = {_GLIMMER: "nextbit", _QWEN: "nextbit", _FLASH: "nextbit_general"}
_WIRE_ID = {_GLIMMER: "muse:glimmer-1.5", _QWEN: "qwen:4-35b", _FLASH: "deepseek:v4.1-flash"}

#: USD per million tokens (input, cached input, output) that the public model list of each address
#: reports (2027-01-02).
_LIST_PRICES: dict[str, tuple[Decimal, Decimal, Decimal]] = {
    _GLIMMER: (Decimal("0.27"), Decimal("0.036"), Decimal("1.08")),
    _QWEN: (Decimal("0.06"), Decimal("0.003"), Decimal("0.35")),
    _FLASH: (Decimal("0.21"), Decimal("0.004"), Decimal("0.84")),
}


def _expected_cost(input_price: Decimal, cached_price: Decimal, output_price: Decimal) -> Decimal:
    """USD for the canned reply: uncached input, cached input and output, prices per 1M tokens."""
    uncached = _PROMPT_TOKENS - _CACHED_TOKENS
    total = (
        uncached * input_price + _CACHED_TOKENS * cached_price + _COMPLETION_TOKENS * output_price
    )
    return total / Decimal(1_000_000)


_PROMPT_TOKENS = 1_000
_COMPLETION_TOKENS = 200
_CACHED_TOKENS = 640


def _config_dict() -> dict[str, Any]:
    """The real catalog as a plain dict, for a mutated re-validation."""
    return load_model_config().model_dump()


# ── The catalog ────────────────────────────────────────────────────────────


class TestCatalogEntries:
    def test_the_eu_provider_has_the_eu_address_and_the_general_one_has_the_general_address(
        self,
    ) -> None:
        providers = load_model_config().providers
        assert providers["nextbit"].base_url == f"https://{_EU_HOST}/v1"
        assert providers["nextbit_general"].base_url == f"https://{_GENERAL_HOST}/v1"

    @pytest.mark.parametrize("name", ["nextbit", "nextbit_general"])
    def test_both_providers_are_cloud_providers_with_the_one_secret(self, name: str) -> None:
        provider = load_model_config().providers[name]
        assert provider.auth_env == "nextbit_api_key"
        assert provider.placement is Placement.CLOUD
        assert provider.dialect is Dialect.NEXTBIT

    @pytest.mark.parametrize(
        ("key", "provider", "model_id", "quantization"),
        [
            (_GLIMMER, "nextbit", "muse:glimmer-1.5", "fp4"),
            (_QWEN, "nextbit", "qwen:4-35b", "fp4"),
            (_FLASH, "nextbit_general", "deepseek:v4.1-flash", "fp8"),
        ],
    )
    def test_each_model_is_declared_on_its_own_address(
        self, key: str, provider: str, model_id: str, quantization: str
    ) -> None:
        definition = load_model_config().models[key]
        assert definition.provider == provider
        assert definition.id == model_id
        assert definition.context_length == 1_048_576
        assert definition.quantization == quantization
        assert definition.supports_function_calling is True
        # A model-level endpoint would override the provider's address.
        assert definition.endpoint is None

    @pytest.mark.parametrize("key", _EU_KEYS)
    def test_the_menu_text_of_an_eu_model_names_the_provider_and_the_four_bit_version(
        self, key: str
    ) -> None:
        """AC-1: the picker shows the catalog key and this line."""
        summary = load_model_config().models[key].summary
        assert "Nextbit" in summary
        assert "4-bit (fp4)" in summary
        assert "EU address" in summary

    def test_the_menu_text_of_flash_says_that_the_text_can_leave_the_eu(self) -> None:
        summary = load_model_config().models[_FLASH].summary
        assert "Nextbit" in summary
        assert "can leave the EU" in summary
        assert "8-bit (fp8)" in summary

    @pytest.mark.parametrize("key", _NEW_KEYS)
    def test_the_prices_are_the_ones_the_address_reports_cached_input_included(
        self, key: str
    ) -> None:
        definition = load_model_config().models[key]
        in_price, cached_price, out_price = _LIST_PRICES[key]
        assert Decimal(str(definition.input_cost_per_token)) * 1_000_000 == in_price
        assert Decimal(str(definition.output_cost_per_token)) * 1_000_000 == out_price
        assert Decimal(str(definition.cached_input_cost_per_token)) * 1_000_000 == cached_price

    @pytest.mark.parametrize("key", _NEW_KEYS)
    def test_the_role_timeout_is_capped_like_the_other_cloud_picker_entries(self, key: str) -> None:
        definition = load_model_config().models[key]
        assert definition.default_timeout == 180
        assert definition.max_timeout == 180


class TestModes:
    """Modes use only efforts that were measured on Nextbit, and only where they have an effect."""

    @pytest.mark.parametrize(
        ("mode", "effort"),
        [("default", "medium"), ("fast", "low"), ("deep", "high"), ("worker", "low")],
    )
    def test_glimmer_modes(self, mode: str, effort: str) -> None:
        spec = load_model_config().models[_GLIMMER].resolve_mode(mode)
        assert spec.reasoning_effort == effort
        assert (spec.temperature, spec.top_p) == (1.0, 0.95)

    @pytest.mark.parametrize(
        ("mode", "effort", "temperature", "top_p"),
        [
            ("default", "high", 1.0, 0.95),
            ("fast", "low", 1.0, 0.95),
            ("deep", "xhigh", 1.0, 0.95),
            ("worker", "none", 0.7, 0.8),
        ],
    )
    def test_qwen_modes_and_the_thinking_off_mode_is_effort_none(
        self, mode: str, effort: str, temperature: float, top_p: float
    ) -> None:
        spec = load_model_config().models[_QWEN].resolve_mode(mode)
        assert spec.reasoning_effort == effort
        assert (spec.temperature, spec.top_p) == (temperature, top_p)

    @pytest.mark.parametrize(
        ("mode", "effort"), [("default", "high"), ("fast", "low"), ("worker", "low")]
    )
    def test_flash_modes_follow_the_scaleway_entry(self, mode: str, effort: str) -> None:
        models = load_model_config().models
        assert models[_FLASH].resolve_mode(mode).reasoning_effort == effort
        assert models["deepseek-v4.1-flash-scaleway"].resolve_mode(mode).reasoning_effort == effort

    def test_qwen_builds_a_page_at_effort_low_as_the_mac_entry_does(self) -> None:
        """FRE-1928: a page build at effort high spends its tokens on reasoning and is cut off."""
        from personal_agent.orchestrator.constraint_options import artifact_builder_mode

        models = load_model_config().models
        assert artifact_builder_mode(models[_QWEN]) == "builder"
        assert models[_QWEN].resolve_mode("builder").reasoning_effort == "low"
        assert models["qwen4-35b-a3b"].resolve_mode("builder").reasoning_effort == "low"
        # The Mac Glimmer entry has no builder mode, so the Nextbit one has none either.
        assert "builder" not in models["muse-glimmer-1.5"].modes
        assert artifact_builder_mode(models[_GLIMMER]) is None
        assert artifact_builder_mode(models[_FLASH]) is None

    def test_the_efforts_of_each_model_are_narrowed_to_what_was_measured(self) -> None:
        models = load_model_config().models
        assert models[_GLIMMER].reasoning_effort_domain == frozenset({"low", "medium", "high"})
        assert models[_QWEN].reasoning_effort_domain == frozenset({"none", "low", "high", "xhigh"})
        assert models[_FLASH].reasoning_effort_domain == frozenset(
            {"none", "low", "medium", "high"}
        )

    @pytest.mark.parametrize(
        ("key", "mode"),
        [
            (_GLIMMER, {"reasoning_effort": "none"}),  # does not switch Glimmer's reasoning off
            (_GLIMMER, {"reasoning_effort": "xhigh"}),
            (_QWEN, {"reasoning_effort": "medium"}),  # the Mac server answers 500 for it
            (_FLASH, {"reasoning_effort": "xhigh"}),
            (_FLASH, {"reasoning_effort": "max"}),
            (_GLIMMER, {"reasoning_effort": "low", "top_k": 64}),
            (_GLIMMER, {"reasoning_effort": "low", "presence_penalty": 0.5}),
            (_QWEN, {"reasoning_effort": "low", "enable_thinking": False}),
        ],
    )
    def test_a_mode_outside_what_was_measured_is_refused_at_catalog_load(
        self, key: str, mode: dict[str, Any]
    ) -> None:
        data = _config_dict()
        data["models"][key]["modes"]["default"] = mode
        with pytest.raises(ValidationError, match=key):
            ModelConfig.model_validate(data)

    def test_the_dialect_vocabulary_holds_only_fields_with_a_measured_use(self) -> None:
        assert DIALECT_FIELDS[Dialect.NEXTBIT] == frozenset(
            {"reasoning_effort", "temperature", "top_p", "seed"}
        )
        assert DIALECT_VALUE_DOMAINS[Dialect.NEXTBIT]["reasoning_effort"] == frozenset(
            {"none", "low", "medium", "high", "xhigh"}
        )

    def test_synthesis_keeps_its_tools_and_the_landing_is_prose(self) -> None:
        """Measured: `tool_choice: none` beside `tools` gave text and no tool call, on all three."""
        assert synthesis_retains_tools(Dialect.NEXTBIT) is True
        assert landing_accepts_json_schema(Dialect.NEXTBIT) is False


# ── AC-4: the addresses, and the roles ─────────────────────────────────────


class TestAddressesAndRoles:
    def test_only_glimmer_and_qwen_use_the_eu_address_and_only_flash_uses_the_general_one(
        self,
    ) -> None:
        config = load_model_config()
        hosts = {
            key: httpx.URL(config.providers[config.models[key].provider or ""].base_url or "").host
            for key in _NEW_KEYS
        }
        assert hosts == _HOST
        on_general = [
            key for key, model in config.models.items() if model.provider == "nextbit_general"
        ]
        assert on_general == [_FLASH]
        on_eu = [key for key, model in config.models.items() if model.provider == "nextbit"]
        assert on_eu == list(_EU_KEYS)

    def test_no_code_or_config_names_an_address_outside_the_catalog_and_the_price_plan(
        self,
    ) -> None:
        """No fallback from one address to the other can be written in code or config."""
        allowed = {
            _REPO / "config" / "models.yaml",
            _REPO / "config" / "pricing_sources.yaml",
        }
        found: set[Path] = set()
        for root in ("src", "config"):
            for path in (_REPO / root).rglob("*"):
                if not path.is_file() or path.suffix not in {".py", ".yaml", ".yml", ".json"}:
                    continue
                if "nextbit256" in path.read_text(encoding="utf-8", errors="ignore"):
                    found.add(path)
        assert found == allowed, sorted(str(p) for p in found ^ allowed)

    def test_the_catalog_and_the_price_plan_name_no_other_nextbit_address(self) -> None:
        text = (_REPO / "config" / "models.yaml").read_text() + (
            _REPO / "config" / "pricing_sources.yaml"
        ).read_text()
        hosts = set(re.findall(r"https://([a-z0-9.]*nextbit256\.com)", text))
        assert hosts == {_EU_HOST, _GENERAL_HOST}

    def test_no_role_resolves_to_a_new_key(self) -> None:
        """The entries are pickable, not bound. A swap is the owner's decision."""
        roles = yaml.safe_load((_REPO / "config" / "model_roles.yaml").read_text())["bindings"]
        resolved = {role: resolve_role_model_key(role) for role in roles}
        assert not {r: k for r, k in resolved.items() if k in _NEW_KEYS}, resolved

    def test_no_role_binding_names_a_new_key_or_a_nextbit_provider(self) -> None:
        text = (_REPO / "config" / "model_roles.yaml").read_text()
        for key in _NEW_KEYS:
            assert key not in text
        assert "nextbit" not in text

    def test_the_bindings_of_the_roles_are_unchanged(self) -> None:
        """The golden snapshot is the one place that states each role's deployment (FRE-1920).

        This test reads it next to the catalog: a role whose binding or mode moved to a new key
        fails here and in the snapshot test.
        """
        golden = json.loads(
            (_REPO / "tests/personal_agent/config/catalog_snapshot_golden.json").read_text()
        )
        assert not [
            role
            for role, cell in golden["bindings"].items()
            if any(key in json.dumps(cell) for key in _NEW_KEYS)
        ]


# ── AC-1: the picker ───────────────────────────────────────────────────────


class TestPicker:
    @staticmethod
    def _candidates(*, key_set: bool) -> list[str]:
        config = load_model_config()
        up = {"nextbit", "nextbit_general"} if key_set else set()
        availability = {
            name: name not in {"nextbit", "nextbit_general"} or name in up
            for name in config.providers
        }
        return role_candidates(
            "primary", config, availability, served_model_ids={"slm_local": frozenset()}
        )

    def test_all_three_models_list_when_the_key_is_set(self) -> None:
        assert set(_NEW_KEYS) <= set(self._candidates(key_set=True))

    def test_none_lists_when_the_key_is_unset(self) -> None:
        assert not set(_NEW_KEYS) & set(self._candidates(key_set=False))

    @pytest.mark.asyncio
    async def test_availability_follows_the_one_secret_setting(self) -> None:
        from personal_agent.llm_client.provider_health import is_provider_available

        providers = load_model_config().providers
        for name in ("nextbit", "nextbit_general"):
            assert await is_provider_available(providers[name], MagicMock(nextbit_api_key=_SECRET))
            assert not await is_provider_available(providers[name], MagicMock(nextbit_api_key=None))

    def test_the_key_is_a_hidden_secret_setting_and_env_example_names_it(self) -> None:
        from personal_agent.config.setting_classes import READ_ONLY_SETTINGS
        from personal_agent.service.settings_menu_groups import _BY_GROUP

        assert "secret" in READ_ONLY_SETTINGS["nextbit_api_key"]
        assert "nextbit_api_key" in _BY_GROUP["secrets"]
        assert "AGENT_NEXTBIT_API_KEY" in (_REPO / ".env.example").read_text()

    def test_a_model_that_its_own_address_no_longer_lists_is_dropped(self) -> None:
        om.clear_offered_models()
        try:
            config = load_model_config()
            om.record_cloud_list("nextbit", {"qwen:4-35b"})
            assert om.is_cloud_model_listed(_QWEN, config)
            assert not om.is_cloud_model_listed(_GLIMMER, config)
            # The general address was never read: its entry stays (fail open).
            assert om.is_cloud_model_listed(_FLASH, config)
        finally:
            om.clear_offered_models()

    @pytest.mark.asyncio
    async def test_each_address_is_read_for_its_own_list_with_the_bearer_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[httpx.Request] = []

        async def _send(
            self: httpx.AsyncClient, request: httpx.Request, **kw: Any
        ) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"data": [{"id": "x"}]}, request=request)

        om.clear_offered_models()
        try:
            with patch.object(httpx.AsyncClient, "send", _send):
                await om.refresh_cloud_lists(
                    load_model_config(),
                    MagicMock(
                        nextbit_api_key=_SECRET,
                        scaleway_secret_key=None,
                        anthropic_api_key=None,
                        openai_api_key=None,
                    ),
                )
        finally:
            om.clear_offered_models()
        nextbit = {r.url.host: r for r in seen if "nextbit" in r.url.host}
        assert set(nextbit) == {_EU_HOST, _GENERAL_HOST}
        for request in nextbit.values():
            assert request.url.path == "/v1/models"
            assert request.headers["authorization"] == f"Bearer {_SECRET}"


# ── AC-2, AC-3 and AC-4 on the wire ────────────────────────────────────────


def _chat_body(model: str) -> dict[str, Any]:
    """A Nextbit-shaped reply: the reasoning field of each model and the usage details measured."""
    message: dict[str, Any] = {"role": "assistant", "content": "Lyon is sunny."}
    if model.startswith("deepseek"):
        message["reasoning_content"] = "The user asks about Lyon."
    else:
        message["reasoning"] = "The user asks about Lyon."
    return {
        "id": "chatcmpl-fre2047",
        "object": "chat.completion",
        "created": 1798800000,
        "model": model,
        "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
        "usage": {
            "prompt_tokens": _PROMPT_TOKENS,
            "completion_tokens": _COMPLETION_TOKENS,
            "total_tokens": _PROMPT_TOKENS + _COMPLETION_TOKENS,
            "prompt_tokens_details": {"cached_tokens": _CACHED_TOKENS, "created_cache_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 6},
        },
    }


@dataclass
class _Sent:
    request: httpx.Request
    guarded: bool


@pytest.fixture
def _caught() -> Iterator[list[_Sent]]:
    """Answer every httpx send offline; record what was sent and by which client."""
    caught: list[_Sent] = []

    async def _fake_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
    ) -> httpx.Response:
        hooks = self.event_hooks.get("request", [])
        guarded = any(getattr(hook, "func", None) is _guard_request_hook for hook in hooks)
        caught.append(_Sent(request, guarded))
        body = json.loads(request.content)
        return httpx.Response(200, json=_chat_body(body["model"]), request=request)

    with patch.object(httpx.AsyncClient, "send", _fake_send):
        yield caught


@pytest.fixture
def _refused() -> Iterator[list[_Sent]]:
    """Answer every httpx send with the status in ``_refused.status`` (default 403)."""
    caught: list[_Sent] = []
    _refused_status[0] = 403

    async def _fake_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
    ) -> httpx.Response:
        caught.append(_Sent(request, True))
        status = _refused_status[0]
        body = {"error": {"message": "Invalid or inactive API key", "type": "authentication_error"}}
        return httpx.Response(status, json=body, request=request)

    with patch.object(httpx.AsyncClient, "send", _fake_send):
        yield caught


_refused_status: list[int] = [403]


async def _respond(
    model_key: str, *, mode: str | None = None, **call: Any
) -> tuple[MagicMock, AsyncMock, MagicMock]:
    """Dispatch through the trusted-key door. Only the gate, the tracker and the emitter are mocked.

    ``litellm.completion_cost`` is NOT patched: AC-3 needs the real cost that the registered prices
    produce.
    """
    from personal_agent.llm_client.factory import get_llm_client_for_key

    register_model_pricing(load_model_config())
    gate = MagicMock()
    gate.reserve = AsyncMock(return_value="res-fre2047")
    gate.commit = AsyncMock()
    gate.refund = AsyncMock()
    tracker = AsyncMock()
    completed = MagicMock()
    client = get_llm_client_for_key(model_key, budget_role="captains_log", mode=mode)
    with (
        patch("personal_agent.cost_gate.get_default_gate", return_value=gate),
        patch("personal_agent.cost_gate.load_budget_config", return_value=MagicMock()),
        patch(
            "personal_agent.llm_client.cost_estimator.estimate_reservation_for_call",
            return_value=Decimal("0.01"),
        ),
        patch(
            "personal_agent.llm_client.cost_tracker.get_cost_tracker_service", return_value=tracker
        ),
        patch("personal_agent.llm_client.litellm_client.emit_model_call_completed", completed),
        patch(
            "personal_agent.config.settings.get_settings",
            return_value=MagicMock(nextbit_api_key=_SECRET),
        ),
    ):
        await client.respond(
            role=ModelRole.PRIMARY,
            messages=[{"role": "user", "content": "what is the weather in Lyon?"}],
            **call,
            # A session id is required: without one the client skips the ledger row.
            trace_ctx=SystemTraceContext.new("fre2047", session_id=_SESSION_ID),
        )
    return gate, tracker, completed


_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Return the weather for a city.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]


class TestDispatch:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", _NEW_KEYS)
    async def test_each_request_goes_to_its_own_address_with_the_key_on_a_guarded_client(
        self, key: str, _caught: list[_Sent]
    ) -> None:
        """AC-4 on the wire: Glimmer and Qwen4 reach the EU host, and only Flash the general one."""
        gate, _, _ = await _respond(key)

        assert len(_caught) == 1
        sent = _caught[0]
        assert sent.request.url.host == _HOST[key]
        assert sent.request.url.path == "/v1/chat/completions"
        assert sent.request.headers["authorization"] == f"Bearer {_SECRET}"
        assert sent.guarded, "the egress guard's request hook must ride on the client that sends"
        assert json.loads(sent.request.content)["model"] == _WIRE_ID[key]
        gate.reserve.assert_awaited_once()
        gate.commit.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", _NEW_KEYS)
    async def test_a_refused_address_is_not_retried_on_the_other_one(
        self, key: str, _refused: list[_Sent]
    ) -> None:
        """No fallback between the addresses: one refusal is one request, to one host."""
        _refused_status[0] = 500
        with pytest.raises(LLMClientError):
            await _respond(key)
        assert {sent.request.url.host for sent in _refused} == {_HOST[key]}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("key", "mode", "effort", "temperature", "top_p"),
        [
            (_GLIMMER, None, "medium", 1.0, 0.95),
            (_GLIMMER, "fast", "low", 1.0, 0.95),
            (_QWEN, None, "high", 1.0, 0.95),
            (_QWEN, "worker", "none", 0.7, 0.8),
            (_QWEN, "deep", "xhigh", 1.0, 0.95),
            (_FLASH, None, "high", None, None),
            (_FLASH, "worker", "low", None, None),
        ],
    )
    async def test_the_effort_is_a_top_level_field_and_no_other_lever_is_sent(
        self,
        key: str,
        mode: str | None,
        effort: str,
        temperature: float | None,
        top_p: float | None,
        _caught: list[_Sent],
    ) -> None:
        await _respond(key, mode=mode)

        body = json.loads(_caught[0].request.content)
        assert body["reasoning_effort"] == effort
        assert body.get("temperature") == temperature
        assert body.get("top_p") == top_p
        for absent in (
            "chat_template_kwargs",
            "thinking",
            "extra_body",
            "top_k",
            "min_p",
            "presence_penalty",
            "frequency_penalty",
            "repeat_penalty",
            "cache_prompt",
            "return_progress",
        ):
            assert absent not in body, absent

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", _NEW_KEYS)
    async def test_a_call_site_effort_outside_the_model_domain_is_refused_before_any_request(
        self, key: str, _caught: list[_Sent]
    ) -> None:
        outside = {_GLIMMER: "none", _QWEN: "medium", _FLASH: "xhigh"}[key]
        with pytest.raises(DialectParameterRejected, match=outside):
            await _respond(key, reasoning_effort=outside)
        assert _caught == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", _NEW_KEYS)
    @pytest.mark.parametrize(
        "choice",
        ["auto", "required", "none", {"type": "function", "function": {"name": "get_weather"}}],
        ids=["auto", "required", "none", "named"],
    )
    async def test_tools_and_every_tool_choice_reach_the_wire_through_litellms_own_check(
        self, key: str, choice: str | dict[str, Any], _caught: list[_Sent]
    ) -> None:
        """Measured on the wire: all four choices work on all three models (FRE-2047 notes)."""
        await _respond(key, tools=_TOOLS, tool_choice=choice)

        assert len(_caught) == 1
        body = json.loads(_caught[0].request.content)
        assert body["tools"] == _TOOLS
        assert body["tool_choice"] == choice
        assert "reasoning_effort" in body


class TestCost:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", _NEW_KEYS)
    async def test_the_ledger_and_the_event_name_nextbit_and_the_cost_prices_cached_input(
        self, key: str, _caught: list[_Sent]
    ) -> None:
        """AC-2 and AC-3: the row and the event name the provider. Cached tokens cost the cache rate.

        The reply reports 1,000 prompt tokens, 640 of them read from the cache. The expected cost
        takes 360 tokens at the input price, 640 at the cached price and 200 at the output price.
        """
        _, tracker, completed = await _respond(key)

        tracker.record_api_call.assert_awaited_once()
        row = tracker.record_api_call.await_args.kwargs
        in_price, cached_price, out_price = _LIST_PRICES[key]
        expected = _expected_cost(in_price, cached_price, out_price)
        full_input = (_PROMPT_TOKENS * in_price + _COMPLETION_TOKENS * out_price) / Decimal(
            1_000_000
        )
        assert expected < full_input  # the test can tell the two prices apart
        provider = _PROVIDER[key]
        assert row["provider"] == provider
        assert row["model"] == f"{provider}/{_WIRE_ID[key]}"
        assert row["cost_usd"] > 0
        assert Decimal(str(row["cost_usd"])) == pytest.approx(expected, abs=Decimal("0.000001"))
        assert Decimal(str(row["cost_usd"])) != pytest.approx(full_input, abs=Decimal("0.000001"))
        assert row["input_tokens"] == _PROMPT_TOKENS
        assert row["output_tokens"] == _COMPLETION_TOKENS
        assert row["cache_read_input_tokens"] == _CACHED_TOKENS

        event = completed.call_args.kwargs
        assert event["provider"] == event["endpoint"] == provider
        assert event["model"] == f"{provider}/{_WIRE_ID[key]}"
        assert event["cache_read_tokens"] == _CACHED_TOKENS
        assert event["input_tokens"] == _PROMPT_TOKENS

    @pytest.mark.parametrize("key", _NEW_KEYS)
    def test_a_streamed_reply_is_priced_the_same_way(self, key: str) -> None:
        """The SDK builds the response from SSE chunks; the cached tokens of the usage chunk count."""
        import asyncio

        from personal_agent.llm_client.cost_estimator import actual_cost_for_response

        register_model_pricing(load_model_config())
        wire_id = _WIRE_ID[key]
        base = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": wire_id}
        chunks = [
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Lyon"}}]},
            {
                **base,
                "choices": [
                    {"index": 0, "delta": {"content": " is sunny."}, "finish_reason": "stop"}
                ],
            },
            {
                **base,
                "choices": [],
                "usage": {
                    "prompt_tokens": _PROMPT_TOKENS,
                    "completion_tokens": _COMPLETION_TOKENS,
                    "total_tokens": _PROMPT_TOKENS + _COMPLETION_TOKENS,
                    "prompt_tokens_details": {"cached_tokens": _CACHED_TOKENS},
                },
            },
        ]
        sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"

        async def _fake_send(
            self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
        ) -> httpx.Response:
            headers = {"content-type": "text/event-stream"}
            return httpx.Response(200, content=sse.encode(), headers=headers, request=request)

        async def _stream() -> Any:
            messages = [{"role": "user", "content": "hi"}]
            stream = await litellm.acompletion(
                model=litellm_model_string(_PROVIDER[key], wire_id),
                api_base="https://nextbit.example.invalid/v1",
                api_key=_SECRET,
                messages=messages,
                stream=True,
                stream_options={"include_usage": True},
            )
            return litellm.stream_chunk_builder([c async for c in stream], messages=messages)

        with patch.object(httpx.AsyncClient, "send", _fake_send):
            response = asyncio.run(_stream())

        in_price, cached_price, out_price = _LIST_PRICES[key]
        cost = actual_cost_for_response(
            response=response, model=litellm_model_string(_PROVIDER[key], wire_id)
        )
        assert cost == pytest.approx(
            _expected_cost(in_price, cached_price, out_price), abs=Decimal("0.000001")
        )

    @pytest.mark.parametrize("key", _NEW_KEYS)
    def test_the_registered_cached_price_is_the_catalog_price(self, key: str) -> None:
        register_model_pricing(load_model_config())
        record = litellm.model_cost[litellm_model_string(_PROVIDER[key], _WIRE_ID[key])]
        _, cached_price, _ = _LIST_PRICES[key]
        assert Decimal(str(record["cache_read_input_token_cost"])) * 1_000_000 == cached_price

    def test_a_model_without_the_field_registers_no_cache_rate(self) -> None:
        """Every other model stays as it was: no `cache_read_input_token_cost` key is added."""
        config = load_model_config()
        without = [
            k
            for k, m in config.models.items()
            if m.input_cost_per_token is not None and m.cached_input_cost_per_token is None
        ]
        assert "deepseek-v4.1-flash-scaleway" in without
        register_model_pricing(config)
        record = litellm.model_cost["scaleway/deepseek-v4.1-flash-1214"]
        assert record.get("cache_read_input_token_cost") in (None, 0, 0.0)

    def test_a_cached_price_above_the_input_price_is_refused(self) -> None:
        data = _config_dict()
        data["models"][_GLIMMER]["cached_input_cost_per_token"] = (
            data["models"][_GLIMMER]["input_cost_per_token"] * 2
        )
        with pytest.raises(ValidationError, match="is above input_cost_per_token"):
            ModelConfig.model_validate(data)

    def test_a_cached_price_without_an_input_price_is_refused(self) -> None:
        data = _config_dict()
        del data["models"][_GLIMMER]["input_cost_per_token"]
        with pytest.raises(ValidationError, match="needs input_cost_per_token"):
            ModelConfig.model_validate(data)

    @pytest.mark.parametrize("key", _NEW_KEYS)
    def test_the_registered_price_is_keyed_by_the_dispatch_string(self, key: str) -> None:
        register_model_pricing(load_model_config())
        in_price, _cached, out_price = _LIST_PRICES[key]
        model = litellm_model_string(load_model_config().models[key].provider or "", _WIRE_ID[key])
        assert model == f"openai/{_WIRE_ID[key]}"
        input_cost, output_cost = litellm.cost_per_token(
            model=model, prompt_tokens=10_000, completion_tokens=10_000
        )
        assert (Decimal(str(input_cost)) * 100, Decimal(str(output_cost)) * 100) == (
            pytest.approx(in_price),
            pytest.approx(out_price),
        )

    def test_the_names_of_the_other_providers_are_unchanged(self) -> None:
        assert litellm_model_string("scaleway", "glm-5.3") == "scaleway/glm-5.3"
        assert litellm_model_string("anthropic", "claude-sonnet-5") == "anthropic/claude-sonnet-5"


# ── AC-5: a wrong key or an empty credit ───────────────────────────────────


class TestRefusedKey:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", _NEW_KEYS)
    @pytest.mark.parametrize("status", [401, 402, 403])
    async def test_a_refusal_of_the_key_or_the_credit_is_a_named_error(
        self, key: str, status: int, _refused: list[_Sent]
    ) -> None:
        _refused_status[0] = status
        with pytest.raises(LLMProviderAccountError) as caught:
            await _respond(key)
        assert caught.value.status == status
        assert {sent.request.url.host for sent in _refused} == {_HOST[key]}

    @pytest.mark.parametrize("status", [401, 402, 403])
    def test_the_owner_reads_what_to_check_and_no_secret_and_no_address(self, status: int) -> None:
        error = LLMProviderAccountError("Nextbit", status)

        classified = classify_error(error)

        assert classified.category == "provider_account"
        assert "Nextbit" in classified.reason
        assert f"HTTP {status}" in classified.reason
        assert "API key" in classified.reason and "credit" in classified.reason
        assert "model picker" in classified.next_step
        assert classified.actions == ("stop",)
        text = f"{classified.reason} {classified.next_step} {error}"
        assert _SECRET not in text and "nextbit256" not in text

    @pytest.mark.parametrize("snapshot_status", ["down", "degraded"])
    def test_the_reason_of_the_local_server_is_not_added_to_a_refused_key(
        self, snapshot_status: str
    ) -> None:
        """With the Mac server down, a Nextbit refusal must not read "SLM unreachable"."""
        import personal_agent.observability.slm_health.cache as cache_mod
        from personal_agent.llm_client.types import LLMTimeout
        from personal_agent.orchestrator.executor import _with_slm_health_hint

        snap = MagicMock()
        snap.status = snapshot_status
        snap.degrade_reason.return_value = "SLM unreachable"
        snap.observed_monotonic = __import__("time").monotonic()
        ctx = MagicMock(trace_id="t-fre2047", session_id=_SESSION_ID)
        cache_mod._cached_snapshot = snap
        try:
            refused = classify_error(LLMProviderAccountError("Nextbit", 403))
            assert _with_slm_health_hint(LLMProviderAccountError("Nextbit", 403), refused, ctx) == (
                refused
            )
            # The hint still works for a failure of the local server.
            timeout = classify_error(LLMTimeout("timed out"))
            hinted = _with_slm_health_hint(LLMTimeout("timed out"), timeout, ctx)
            assert "[SLM unreachable]" in hinted.reason
        finally:
            cache_mod._cached_snapshot = None

    @pytest.mark.asyncio
    async def test_a_server_error_stays_a_generic_client_error(self, _refused: list[_Sent]) -> None:
        _refused_status[0] = 500
        with pytest.raises(LLMClientError) as caught:
            await _respond(_GLIMMER)
        assert not isinstance(caught.value, LLMProviderAccountError)

    @pytest.mark.asyncio
    async def test_another_providers_403_is_not_mapped(self, _refused: list[_Sent]) -> None:
        """Only Nextbit's refusal was measured, so only Nextbit's is mapped."""
        from personal_agent.llm_client.litellm_client import _provider_account_error

        class _Forbidden(Exception):
            status_code = 403

        assert _provider_account_error(_Forbidden(), "scaleway") is None
        assert isinstance(_provider_account_error(_Forbidden(), "nextbit"), LLMProviderAccountError)
