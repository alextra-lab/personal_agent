"""FRE-1804 — the Qwen4-35B-A3B catalog entry sends only thinking controls its template accepts.

The Qwen4 chat template (llama.cpp b13000, UD-Q8_K_XL GGUF) answers HTTP 500 for these
requests: an effort outside ``xhigh``, ``high``, ``low``, ``off``; ``enable_thinking`` false
with an effort other than ``off``; ``enable_thinking`` true with ``off``. The server default
for Qwen4 carries no effort. So the gateway must send the whole control set on every request.

Every wire assertion here reads the **serialized request body** that the real factory door,
the real client and the real ``litellm.acompletion()`` put on the transport. Only the
transport is replaced, by a stub that answers HTTP 500 for each rule above (the pattern of
``test_local_via_litellm.py``). A test that read ``ModeSpec`` would pass with a control that
evaporates in transit.

The one-line swap is checked on a COPY of the real catalog files with exactly the line that
the catalog comment documents, because startup checks only bite on what is bound.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import yaml  # type: ignore[import-untyped]
from pydantic import ValidationError

from personal_agent.config import config_guard
from personal_agent.config.model_loader import load_model_config
from personal_agent.config.seshat_effort import (
    EFFORT_LEVELS,
    effort_spec,
    primary_mode_for,
    reset_current_effort,
    set_current_effort,
)
from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.factory import get_llm_client, get_llm_client_for_key
from personal_agent.llm_client.models import (
    Dialect,
    ModelConfig,
    ModelDefinition,
    ModeSpec,
    Placement,
    ProviderDefinition,
)
from personal_agent.llm_client.types import DialectParameterRejected, ModelRole
from personal_agent.security import DomainGuard
from personal_agent.telemetry.trace import SystemTraceContext

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CATALOG_PATH = _REPO_ROOT / "config" / "models.yaml"
_ROLES_PATH = _REPO_ROOT / "config" / "model_roles.yaml"

QWEN4 = "qwen4-35b-a3b"
FLASH_NEXT = "qwen3.8-flash-next"
QWEN4_MODEL_ID = "unsloth/qwen4-35b-a3b"
LOCAL_BASE_URL = "https://slm.test.example/v1"

#: The effort values the Qwen4 template accepts when thinking is on.
TEMPLATE_EFFORTS = frozenset({"xhigh", "high", "low"})
#: Values that must never reach the wire for this entry, anywhere in the body.
FORBIDDEN_WIRE_VALUES = ("medium", "minimal", "none")

#: The expected wire form of every mode and every Seshat effort level (owner, 2026-12-05).
ON_HIGH = {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "high"}
ON_LOW = {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "low"}
ON_XHIGH = {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "xhigh"}
OFF = {"preserve_thinking": False, "enable_thinking": False}


# ── The stub server: refuses every request that the Qwen4 template refuses ────────────────


def template_refusal(body: dict[str, Any]) -> str | None:
    """Return why the Qwen4 template answers HTTP 500 for this body, or ``None``.

    Also refuses a body with no ``chat_template_kwargs``: the form without a thinking control
    was not measured on b13000, so the gateway must never rely on it.
    """
    kwargs = body.get("chat_template_kwargs")
    if not isinstance(kwargs, dict) or "enable_thinking" not in kwargs:
        return "no explicit enable_thinking (untested form)"
    thinking = kwargs["enable_thinking"]
    effort = kwargs.get("reasoning_effort")
    if effort is not None and effort not in {*TEMPLATE_EFFORTS, "off"}:
        return f"effort {effort!r} is outside xhigh, high, low, off"
    if thinking is True and effort not in TEMPLATE_EFFORTS:
        return f"enable_thinking true with effort {effort!r}"
    if thinking is False and effort not in (None, "off"):
        return f"enable_thinking false with effort {effort!r}"
    return None


def assert_template_safe(body: dict[str, Any]) -> None:
    """The AC-2 rules, read off one serialized request body."""
    assert template_refusal(body) is None, template_refusal(body)
    assert "reasoning_effort" not in body, "the effort travels inside chat_template_kwargs only"
    assert "extra_body" not in body
    wire_text = json.dumps(body)
    for forbidden in FORBIDDEN_WIRE_VALUES:
        assert f'"{forbidden}"' not in wire_text, f"{forbidden!r} reached the wire"


def _sse_reply() -> bytes:
    chunks: list[dict[str, Any]] = [
        {"delta": {"role": "assistant", "content": "ok"}, "finish_reason": None},
        {"delta": {}, "finish_reason": "stop"},
    ]
    lines = [
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": QWEN4_MODEL_ID,
            "choices": [{"index": 0, **chunk}],
        }
        for chunk in chunks
    ]
    usage = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": QWEN4_MODEL_ID,
        "choices": [],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
    }
    payload = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in [*lines, usage])
    return payload + b"data: [DONE]\n\n"


def _permissive_guard() -> DomainGuard:
    guard = DomainGuard(cache_path=Path("telemetry/security/_unused_test_blocklist.json"))
    guard._blocklist = frozenset()
    guard._last_loaded = datetime.now(timezone.utc)
    return guard


@pytest.fixture(autouse=True)
def _clear_guarded_clients() -> Iterator[None]:
    yield
    litellm_client_module._guarded_httpx_clients.clear()
    litellm_client_module._guarded_async_http_handlers.clear()


@contextmanager
def wire_env(catalog: ModelConfig, bodies: list[dict[str, Any]]) -> Iterator[None]:
    """Serve ``catalog`` to the factory and record each body that the transport receives.

    A body that the Qwen4 template refuses gets HTTP 500, as the server does.
    """

    async def _handle(_self: Any, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if template_refusal(body) is not None:
            return httpx.Response(500, json={"error": {"message": "template"}}, request=request)
        return httpx.Response(
            200,
            content=_sse_reply(),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    with ExitStack() as stack:
        for target in (
            "personal_agent.llm_client.factory.load_model_config",
            "personal_agent.config.load_model_config",
            "personal_agent.config.model_loader.load_model_config",
        ):
            stack.enter_context(patch(target, return_value=catalog))
        stack.enter_context(
            patch.object(
                litellm_client_module, "get_domain_guard", return_value=_permissive_guard()
            )
        )
        stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _handle))
        yield


@pytest.fixture(scope="module")
def real_catalog() -> ModelConfig:
    return load_model_config(_CATALOG_PATH)


async def _respond(client: Any, **kwargs: Any) -> None:
    await client.respond(
        role=ModelRole.PRIMARY,
        messages=[{"role": "user", "content": "hello"}],
        trace_ctx=SystemTraceContext.new("fre1804"),
        **kwargs,
    )


async def _send_mode(
    catalog: ModelConfig, mode: str | None, **respond_kwargs: Any
) -> dict[str, Any]:
    """Send one request to the Qwen4 entry with a named mode, through the trusted-config door."""
    bodies: list[dict[str, Any]] = []
    with wire_env(catalog, bodies):
        client = get_llm_client_for_key(QWEN4, budget_role="main_inference", mode=mode)
        await _respond(client, **respond_kwargs)
    assert len(bodies) == 1
    return bodies[0]


async def _send_level(catalog: ModelConfig, level: str, **respond_kwargs: Any) -> dict[str, Any]:
    """Send one request as the executor does: the level's mode, through ``get_llm_client``.

    The executor resolves ``primary_mode_for(role_key)`` and passes it to ``get_llm_client``.
    The user's model selection is the Qwen4 key, as the picker would send it.
    """
    bodies: list[dict[str, Any]] = []
    token = set_current_effort(effort_spec(level))  # type: ignore[arg-type]
    try:
        with wire_env(catalog, bodies):
            client = get_llm_client(
                role_name="primary", selection_key=QWEN4, mode=primary_mode_for(QWEN4)
            )
            await _respond(client, **respond_kwargs)
    finally:
        reset_current_effort(token)
    assert len(bodies) == 1
    return bodies[0]


# ── AC-1: the entry exists, and the dialect is its own ──────────────────────────────────


class TestEntry:
    def test_entry_is_declared_with_the_served_id_on_the_local_provider(
        self, real_catalog: ModelConfig
    ) -> None:
        entry = real_catalog.models[QWEN4]
        assert entry.id == QWEN4_MODEL_ID
        assert entry.provider == "slm_local"
        assert entry.dialect is Dialect.LLAMACPP_QWEN4
        assert real_catalog.placement_of(QWEN4) is Placement.LOCAL

    def test_flash_next_keeps_the_provider_dialect(self, real_catalog: ModelConfig) -> None:
        flash = real_catalog.models[FLASH_NEXT]
        assert flash.dialect is None
        assert flash.resolve_dialect(real_catalog.providers["slm_local"]) is Dialect.LLAMACPP_QWEN

    def test_limits_equal_flash_next(self, real_catalog: ModelConfig) -> None:
        qwen4, flash = real_catalog.models[QWEN4], real_catalog.models[FLASH_NEXT]
        assert qwen4.context_length == flash.context_length == 131072
        # FRE-1834: Qwen4 has its own generation bound, from its own largest call.
        assert (qwen4.max_tokens, flash.max_tokens) == (16384, 12288)
        assert qwen4.max_concurrency == flash.max_concurrency == 3
        assert qwen4.default_timeout == flash.default_timeout

    def test_the_four_modes_and_their_thinking_controls(self, real_catalog: ModelConfig) -> None:
        modes = real_catalog.models[QWEN4].modes
        assert real_catalog.models[QWEN4].default_mode == "default"
        assert {
            name: (spec.enable_thinking, spec.reasoning_effort) for name, spec in modes.items()
        } == {
            "default": (True, "high"),
            "fast": (True, "low"),
            "deep": (True, "xhigh"),
            "worker": (False, None),
            # FRE-1928: the artifact builder's own mode, same controls as `fast`.
            "builder": (True, "low"),
        }

    def test_the_planner_gate_stays_closed(self, real_catalog: ModelConfig) -> None:
        """ADR-0154 D7 admits a planner mode per deployment by a passing probe. None ran here."""
        assert "planner" not in real_catalog.models[QWEN4].modes

    def test_the_primary_is_qwen4(self, real_catalog: ModelConfig) -> None:
        """FRE-1804: the owner moved the primary to Qwen4 on 2026-12-05."""
        assert real_catalog.roles["primary"].deployment == QWEN4


# ── AC-2: the request of each mode, and of each effort level, on the wire ────────────────


class TestWire:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            ("default", ON_HIGH),
            ("fast", ON_LOW),
            ("deep", ON_XHIGH),
            ("worker", OFF),
            ("builder", ON_LOW),
        ],
    )
    async def test_each_mode_sends_exactly_the_tested_form(
        self, real_catalog: ModelConfig, mode: str, expected: dict[str, Any]
    ) -> None:
        body = await _send_mode(real_catalog, mode)
        assert body["chat_template_kwargs"] == expected
        assert_template_safe(body)

    @pytest.mark.asyncio
    async def test_every_declared_mode_is_template_safe(self, real_catalog: ModelConfig) -> None:
        """Iterates the catalog, so a mode added later is checked without a test edit."""
        for mode in real_catalog.models[QWEN4].modes:
            assert_template_safe(await _send_mode(real_catalog, mode))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("level", "expected"),
        [("fast", ON_LOW), ("standard", ON_HIGH), ("deep", ON_XHIGH)],
    )
    async def test_each_seshat_effort_level_sends_exactly_its_form(
        self, real_catalog: ModelConfig, level: str, expected: dict[str, Any]
    ) -> None:
        body = await _send_level(real_catalog, level)
        assert body["chat_template_kwargs"] == expected
        assert_template_safe(body)

    def test_the_levels_are_the_three_that_the_tests_cover(self) -> None:
        assert set(EFFORT_LEVELS) == {"fast", "standard", "deep"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("requested", ["planner", "unknown_mode"])
    async def test_a_mode_the_entry_does_not_declare_falls_back_to_default(
        self, real_catalog: ModelConfig, requested: str
    ) -> None:
        bodies: list[dict[str, Any]] = []
        with wire_env(real_catalog, bodies):
            client = get_llm_client(role_name="primary", selection_key=QWEN4, mode=requested)
            await _respond(client)
        assert bodies[0]["chat_template_kwargs"] == ON_HIGH
        assert_template_safe(bodies[0])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("effort", ["medium", "minimal", "none", "xhigh", "off"])
    async def test_a_call_site_effort_never_reaches_the_wire(
        self, real_catalog: ModelConfig, effort: str
    ) -> None:
        """The local branch reads the mode only. A call-site value must not change the body."""
        for mode, expected in (("default", ON_HIGH), ("worker", OFF)):
            body = await _send_mode(real_catalog, mode, reasoning_effort=effort)
            assert body["chat_template_kwargs"] == expected
            assert_template_safe(body)

    @pytest.mark.asyncio
    async def test_the_serving_keys_of_the_llama_cpp_dialect_still_travel(
        self, real_catalog: ModelConfig
    ) -> None:
        body = await _send_mode(real_catalog, "default")
        assert body["cache_prompt"] is True
        assert body["return_progress"] is True
        assert body["top_k"] == 20
        assert body["model"] == QWEN4_MODEL_ID

    @pytest.mark.asyncio
    async def test_the_stub_refuses_what_the_template_refuses(self) -> None:
        """Seeded negative for the harness: the stub is not a rubber stamp."""
        refused: list[dict[str, Any]] = [
            {"chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "high"}},
            {"chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "off"}},
            {"chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "medium"}},
            {"chat_template_kwargs": {"enable_thinking": True}},
            {"messages": []},
        ]
        for bad in refused:
            assert template_refusal(bad) is not None
        for good in (ON_HIGH, ON_LOW, ON_XHIGH, OFF):
            assert template_refusal({"chat_template_kwargs": good}) is None


# ── The catalog refuses a bad mode at load, and the wire builder refuses one that slipped ──


def _qwen4_catalog(mode_body: dict[str, Any]) -> ModelConfig:
    return ModelConfig(
        providers={
            "slm_local": ProviderDefinition(
                base_url=LOCAL_BASE_URL,
                auth_env=None,
                placement=Placement.LOCAL,
                max_concurrency=3,
                dialect=Dialect.LLAMACPP_QWEN,
            )
        },
        models={
            "q": ModelDefinition(
                id=QWEN4_MODEL_ID,
                provider="slm_local",
                dialect=Dialect.LLAMACPP_QWEN4,
                context_length=131072,
                max_concurrency=3,
                default_timeout=600,
                default_mode="default",
                modes={"default": ModeSpec.model_validate(mode_body)},
            )
        },
    )


class TestLoadRefusesBadModes:
    def test_a_valid_on_and_off_mode_loads(self) -> None:
        _qwen4_catalog({"enable_thinking": True, "reasoning_effort": "high"})
        _qwen4_catalog({"enable_thinking": False})

    @pytest.mark.parametrize(
        "mode_body",
        [
            {"enable_thinking": False, "reasoning_effort": "high"},
            {"enable_thinking": False, "reasoning_effort": "low"},
            {"enable_thinking": True},
            {"enable_thinking": True, "reasoning_effort": "medium"},
            {"enable_thinking": True, "reasoning_effort": "none"},
            {"reasoning_effort": "high"},
            {"temperature": 0.7},
        ],
    )
    def test_a_mode_the_template_refuses_is_refused_at_load(
        self, mode_body: dict[str, Any]
    ) -> None:
        with pytest.raises(ValidationError):
            _qwen4_catalog(mode_body)

    def test_the_plain_llama_cpp_dialect_still_refuses_an_effort(self) -> None:
        """Flash-Next's dialect is unchanged: an effort stays refused there (FRE-1430 F16)."""
        catalog = _qwen4_catalog({"enable_thinking": False})
        provider = catalog.providers["slm_local"]
        with pytest.raises(ValidationError, match="reasoning_effort.*llamacpp_qwen"):
            ModelConfig(
                providers={"slm_local": provider},
                models={
                    "x": ModelDefinition(
                        id="x",
                        provider="slm_local",
                        context_length=8192,
                        max_concurrency=1,
                        default_timeout=60,
                        default_mode="default",
                        modes={"default": ModeSpec(enable_thinking=True, reasoning_effort="high")},
                    )
                },
            )

    @pytest.mark.parametrize(
        "mode",
        [
            ModeSpec.model_construct(enable_thinking=False, reasoning_effort="high"),
            ModeSpec.model_construct(enable_thinking=True, reasoning_effort="medium"),
            ModeSpec.model_construct(enable_thinking=True, reasoning_effort=None),
            ModeSpec.model_construct(enable_thinking=None, reasoning_effort="high"),
        ],
    )
    def test_the_wire_builder_refuses_a_mode_that_skipped_validation(self, mode: ModeSpec) -> None:
        with pytest.raises(DialectParameterRejected):
            litellm_client_module._dialect_params(Dialect.LLAMACPP_QWEN4, mode)


# ── The one-line swap, on a copy of the real files ──────────────────────────────────────


_BINDING_LINE = re.compile(
    r"^(  primary:\s+\{ deployment: )(?:qwen3\.8-flash-next|qwen4-35b-a3b)(, open: true \})$", re.M
)


def _swapped_root(tmp_path: Path) -> Path:
    """Copy both catalog files and make the one-line change that the catalog comment documents."""
    (tmp_path / "config").mkdir()
    shutil.copy(_CATALOG_PATH, tmp_path / "config" / "models.yaml")
    text = _ROLES_PATH.read_text()
    swapped, count = _BINDING_LINE.subn(rf"\1{QWEN4}\2", text)
    assert count == 1, "the primary binding line is not the one that the catalog comment names"
    (tmp_path / "config" / "model_roles.yaml").write_text(swapped)
    return tmp_path


def _catalog_at(root: Path) -> ModelConfig:
    models = yaml.safe_load((root / "config" / "models.yaml").read_text())
    roles = yaml.safe_load((root / "config" / "model_roles.yaml").read_text())
    return ModelConfig.model_validate({**models, "roles": roles["bindings"]})


class TestOneLineSwap:
    def test_the_catalog_comment_names_the_start_and_the_revert_lines(self) -> None:
        """The comment's two lines are the real binding line, and the swapped copy of it."""
        text = _CATALOG_PATH.read_text()
        comment = text[text.index("Qwen4-35B-A3B (FRE-1804)") : text.index(f"\n  {QWEN4}:")]
        quoted = [
            line.split("#", 1)[1].strip()
            for line in comment.splitlines()
            if "primary:" in line and "deployment:" in line
        ]
        real_line = next(
            line.strip()
            for line in _ROLES_PATH.read_text().splitlines()
            if line.startswith("  primary:")
        )
        # FRE-1804: the primary is bound to Qwen4 since 2026-12-05, so the real line is START.
        assert quoted == [real_line, real_line.replace(QWEN4, FLASH_NEXT)]

    def test_the_swapped_files_load_and_pass_the_startup_checks(self, tmp_path: Path) -> None:
        root = _swapped_root(tmp_path)
        catalog = _catalog_at(root)
        assert catalog.roles["primary"].deployment == QWEN4
        assert catalog.roles["sub_agent"].deployment == "inherit"
        assert catalog.roles["sub_agent"].mode == "worker"
        assert config_guard.check_reasoning_declaration(root) == []
        assert (
            config_guard.check_dangling_model_references(root, config_guard.load_matrix(root)) == []
        )

    def test_the_unswapped_files_pass_the_same_checks(self) -> None:
        assert config_guard.check_reasoning_declaration(_REPO_ROOT) == []

    @pytest.mark.asyncio
    async def test_the_swapped_primary_and_its_helpers_send_template_safe_bodies(
        self, tmp_path: Path
    ) -> None:
        catalog = _catalog_at(_swapped_root(tmp_path))
        bodies: list[dict[str, Any]] = []
        with wire_env(catalog, bodies):
            primary = get_llm_client(role_name="primary")
            await _respond(primary)
            helper = get_llm_client(role_name="sub_agent")
            await _respond(helper)
        assert [b["chat_template_kwargs"] for b in bodies] == [ON_HIGH, OFF]
        for body in bodies:
            assert_template_safe(body)
