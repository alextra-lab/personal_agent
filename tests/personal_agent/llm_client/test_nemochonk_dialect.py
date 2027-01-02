"""FRE-1909: the ``llamacpp_nemochonk`` dialect and the ``nemochonk`` study entry.

NemoChonk (Mistral 5 Nano Preview) has one control: ``chat_template_kwargs.reasoning_effort``
(low, high, max). It has no ``enable_thinking``. Every wire assertion reads the serialized
request body that the real factory door, the real client and the real ``litellm.acompletion()``
put on a stubbed transport. The Qwen4 and Flash-Next bodies are pinned in
``test_fre1909_existing_wire_unchanged.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]
from pydantic import ValidationError

from personal_agent.config import config_guard
from personal_agent.config.model_loader import load_model_config
from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.models import (
    DIALECT_FIELDS,
    Dialect,
    ModelConfig,
    ModelDefinition,
    ModeSpec,
    Placement,
    ProviderDefinition,
)
from personal_agent.llm_client.types import DialectParameterRejected
from tests.personal_agent.llm_client.wire_harness import send_mode

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CATALOG_PATH = _REPO_ROOT / "config" / "models.yaml"
_ROLES_PATH = _REPO_ROOT / "config" / "model_roles.yaml"

KEY = "nemochonk"
SAMPLERS = {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005}
EXPECTED_EFFORT = {"default": "high", "fast": "low", "deep": "max", "worker": "low"}


@pytest.fixture(scope="module")
def real_catalog() -> ModelConfig:
    return load_model_config(_CATALOG_PATH)


def _catalog(dialect: Dialect, mode_body: dict[str, Any], model_domain: Any = None) -> ModelConfig:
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
                reasoning_effort_domain=model_domain,
            )
        },
    )


class TestEntry:
    def test_entry_is_declared_on_the_qwen4_provider_with_its_own_id_and_dialect(
        self, real_catalog: ModelConfig
    ) -> None:
        entry = real_catalog.models[KEY]
        assert entry.id == "nemochonk"
        assert entry.provider == real_catalog.models["qwen4-35b-a3b"].provider == "slm_local"
        assert entry.dialect is Dialect.LLAMACPP_NEMOCHONK
        assert real_catalog.placement_of(KEY) is Placement.LOCAL
        assert entry.endpoint == real_catalog.models["qwen4-35b-a3b"].endpoint

    def test_limits(self, real_catalog: ModelConfig) -> None:
        entry = real_catalog.models[KEY]
        assert entry.context_length == 131072
        assert entry.quantization == "UD-Q8_K_XL"
        assert entry.max_concurrency == 3
        assert entry.default_mode == "default"

    def test_the_modes_and_their_efforts(self, real_catalog: ModelConfig) -> None:
        modes = real_catalog.models[KEY].modes
        assert {name: spec.reasoning_effort for name, spec in modes.items()} == EXPECTED_EFFORT

    def test_no_role_binds_it(self, real_catalog: ModelConfig) -> None:
        assert KEY not in {binding.deployment for binding in real_catalog.roles.values()}

    def test_the_role_file_does_not_name_it(self) -> None:
        assert KEY not in _ROLES_PATH.read_text()

    def test_no_mode_sets_top_k_or_a_thinking_switch(self, real_catalog: ModelConfig) -> None:
        for spec in real_catalog.models[KEY].modes.values():
            assert spec.top_k is None
            assert spec.enable_thinking is None


class TestWire:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", sorted(EXPECTED_EFFORT))
    async def test_each_mode_sends_exactly_the_effort_and_its_samplers(
        self, real_catalog: ModelConfig, mode: str
    ) -> None:
        body = await send_mode(real_catalog, KEY, mode)
        assert body["chat_template_kwargs"] == {"reasoning_effort": EXPECTED_EFFORT[mode]}
        for name, value in SAMPLERS.items():
            assert body[name] == value
        # A key that the card does not ask for must not travel: top_k is the server's flag.
        for absent in ("top_k", "presence_penalty", "repetition_penalty", "frequency_penalty"):
            assert absent not in body
        wire_text = json.dumps(body)
        for forbidden in ("enable_thinking", "preserve_thinking"):
            assert forbidden not in wire_text
        assert "reasoning_effort" not in {k for k in body if k != "chat_template_kwargs"}

    @pytest.mark.asyncio
    async def test_the_serving_keys_of_the_llama_cpp_dialects_still_travel(
        self, real_catalog: ModelConfig
    ) -> None:
        body = await send_mode(real_catalog, KEY, "default")
        assert body["cache_prompt"] is True
        assert body["return_progress"] is True
        assert body["model"] == "nemochonk"
        assert body["stream"] is True


class TestDomain:
    @pytest.mark.parametrize("effort", ["low", "high", "max"])
    def test_the_three_efforts_load(self, effort: str) -> None:
        _catalog(Dialect.LLAMACPP_NEMOCHONK, {"reasoning_effort": effort})

    @pytest.mark.parametrize("effort", ["none", "medium", "xhigh"])
    def test_an_effort_outside_the_domain_is_refused(self, effort: str) -> None:
        with pytest.raises(ValidationError, match="outside"):
            _catalog(Dialect.LLAMACPP_NEMOCHONK, {"reasoning_effort": effort})

    def test_a_mode_without_an_effort_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="must set reasoning_effort"):
            _catalog(Dialect.LLAMACPP_NEMOCHONK, {"temperature": 1.0})

    @pytest.mark.parametrize(
        "body",
        [
            {"reasoning_effort": "high", "enable_thinking": True},
            {"reasoning_effort": "high", "enable_thinking": False},
            {"reasoning_effort": "high", "top_k": 20},
        ],
    )
    def test_a_field_the_dialect_does_not_accept_is_refused(self, body: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match="does not accept"):
            _catalog(Dialect.LLAMACPP_NEMOCHONK, body)

    def test_the_dialect_has_no_enable_thinking_and_no_top_k_field(self) -> None:
        fields = DIALECT_FIELDS[Dialect.LLAMACPP_NEMOCHONK]
        assert "enable_thinking" not in fields
        assert "top_k" not in fields
        assert "reasoning_effort" in fields

    @pytest.mark.parametrize(
        "dialect",
        [
            Dialect.LLAMACPP_QWEN4,
            Dialect.OVH_QWEN,
            Dialect.OPENAI_GPT5,
            # FRE-2044: `max` is a Scaleway level too (glm-5.3 takes it), so it is not listed here.
            Dialect.LLAMACPP_QWEN,
            Dialect.ANTHROPIC_ADAPTIVE,
            Dialect.ANTHROPIC_BUDGET,
        ],
    )
    def test_max_is_refused_on_every_other_dialect(self, dialect: Dialect) -> None:
        body: dict[str, Any] = {"reasoning_effort": "max"}
        if dialect is Dialect.LLAMACPP_QWEN4:
            body["enable_thinking"] = True
        with pytest.raises(ValidationError):
            _catalog(dialect, body)

    def test_a_model_domain_cannot_widen_a_dialect_to_max(self) -> None:
        with pytest.raises(ValidationError, match="does not narrow"):
            _catalog(
                Dialect.LLAMACPP_QWEN4,
                {"enable_thinking": True, "reasoning_effort": "high"},
                model_domain=frozenset({"high", "max"}),
            )


class TestWireBuilder:
    @pytest.mark.parametrize("effort", ["low", "high", "max"])
    def test_the_builder_sends_the_effort_only(self, effort: str) -> None:
        block = litellm_client_module.declared_chat_template_kwargs(
            Dialect.LLAMACPP_NEMOCHONK,
            ModeSpec(reasoning_effort=effort),  # type: ignore[arg-type]
        )
        assert block == {"reasoning_effort": effort}

    @pytest.mark.parametrize(
        "mode",
        [
            ModeSpec.model_construct(reasoning_effort=None),
            ModeSpec.model_construct(reasoning_effort="medium"),
            ModeSpec.model_construct(reasoning_effort="xhigh"),
            ModeSpec.model_construct(reasoning_effort="none"),
        ],
    )
    def test_the_builder_refuses_a_mode_that_skipped_validation(self, mode: ModeSpec) -> None:
        with pytest.raises(DialectParameterRejected):
            litellm_client_module.declared_chat_template_kwargs(Dialect.LLAMACPP_NEMOCHONK, mode)
        with pytest.raises(DialectParameterRejected):
            litellm_client_module._dialect_params(Dialect.LLAMACPP_NEMOCHONK, mode)

    def test_the_builder_for_qwen4_still_refuses_max(self) -> None:
        mode = ModeSpec.model_construct(enable_thinking=True, reasoning_effort="max")
        with pytest.raises(DialectParameterRejected):
            litellm_client_module.declared_chat_template_kwargs(Dialect.LLAMACPP_QWEN4, mode)


class TestGuard:
    def test_the_config_guard_passes_on_the_real_files(self) -> None:
        """The entry is reachable through an open role's picker, so the guard checks it bare."""
        assert config_guard.check_reasoning_declaration(_REPO_ROOT) == []

    def test_the_guard_run_still_finds_nothing_else(self) -> None:
        findings = [f for f in config_guard.run_all_checks(_REPO_ROOT) if f.severity == "safety"]
        assert findings == []

    def test_the_guard_is_not_blind_to_a_mode_without_an_effort(self, tmp_path: Path) -> None:
        """Seeded negative: a copy of the catalog with the effort removed is reported."""
        (tmp_path / "config").mkdir()
        catalog = yaml.safe_load(_CATALOG_PATH.read_text())
        for mode in catalog["models"][KEY]["modes"].values():
            mode.pop("reasoning_effort")
        (tmp_path / "config" / "models.yaml").write_text(yaml.safe_dump(catalog))
        (tmp_path / "config" / "model_roles.yaml").write_text(_ROLES_PATH.read_text())
        codes = {f.check for f in config_guard.check_reasoning_declaration(tmp_path)}
        assert "reasoning_declaration_missing" in codes
