"""FRE-1816 — which catalog models the pickers may offer.

Offline. A local deployment is offered only when the model server reported its id as served
(the cache the scheduled SLM-health tick fills). A cloud deployment is offered unless a
successfully read provider list lacks its id. Every test stubs the HTTP layer or the cache;
none reaches a network.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from personal_agent.llm_client import offered_models as om
from personal_agent.llm_client.models import (
    ModelConfig,
    ModelDefinition,
    ModeSpec,
    ProviderDefinition,
)

_MODES = {"default": ModeSpec()}


def _model(provider: str, model_id: str) -> ModelDefinition:
    return ModelDefinition(
        id=model_id,
        provider=provider,
        context_length=8192,
        max_concurrency=2,
        default_timeout=30,
        modes=_MODES,
        default_mode="default",
    )


def _config() -> ModelConfig:
    return ModelConfig(
        providers={
            "slm_local": ProviderDefinition(
                placement="local",
                max_concurrency=2,
                dialect="llamacpp_qwen",
                base_url="http://mac.invalid/v1",
            ),
            "scaleway": ProviderDefinition(
                placement="cloud",
                max_concurrency=5,
                dialect="scaleway",
                auth_env="scaleway_secret_key",
                base_url="https://scaleway.invalid/v1",
            ),
            "anthropic": ProviderDefinition(
                placement="cloud",
                max_concurrency=5,
                dialect="anthropic_adaptive",
                auth_env="anthropic_api_key",
            ),
            "openai": ProviderDefinition(
                placement="cloud",
                max_concurrency=5,
                dialect="openai_gpt5",
                auth_env="openai_api_key",
            ),
        },
        models={
            "qwen4": _model("slm_local", "unsloth/qwen4"),
            "qwen3.8": _model("slm_local", "unsloth/qwen3.8"),
            "glm": _model("scaleway", "glm-5.3"),
            "deepseek": _model("scaleway", "deepseek-v4.1-flash"),
            "sonnet": _model("anthropic", "claude-sonnet-5"),
            "gpt": _model("openai", "gpt-6.1-sol"),
        },
        roles={},
    )


_SETTINGS = SimpleNamespace(
    scaleway_secret_key="scw-secret-value",
    anthropic_api_key="ant-secret-value",
    openai_api_key="oai-secret-value",
    slm_health_probe_interval_seconds=300.0,
)


@pytest.fixture(autouse=True)
def _clean_cache() -> Iterator[None]:
    om.clear_offered_models()
    yield
    om.clear_offered_models()


def _stub_http(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.Request]:
    """Route the module's guarded client through a mock transport; return the seen requests."""
    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def _factory(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(om, "create_guarded_http_client", _factory)
    return seen


# ── local: offered only when reported as served ─────────────────────────────────────────


def test_local_model_is_offered_only_when_its_id_is_served() -> None:
    """AC-1: with only Qwen4 served, no other local model is offered."""
    config = _config()
    om.record_local_served("slm_local", {"unsloth/qwen4"})
    assert om.is_model_offered("qwen4", config)
    assert not om.is_model_offered("qwen3.8", config)


def test_local_model_is_not_offered_when_nothing_was_read() -> None:
    """AC-3: no served list (cold start, read failed) fails closed for local models."""
    config = _config()
    assert not om.is_model_offered("qwen4", config)
    om.record_local_served("slm_local", set())
    assert not om.is_model_offered("qwen4", config)


def test_local_served_list_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-3: a served list older than three probe intervals no longer counts."""
    from personal_agent.config import settings as live_settings

    config = _config()
    clock = [1000.0]
    monkeypatch.setattr(om.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(live_settings, "slm_health_probe_interval_seconds", 300.0)
    om.record_local_served("slm_local", {"unsloth/qwen4"})
    clock[0] += 899.0
    assert om.is_model_offered("qwen4", config)
    clock[0] += 2.0
    assert not om.is_model_offered("qwen4", config)


@pytest.mark.asyncio
async def test_refresh_local_served_records_the_reported_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _served(_config: ModelConfig, *, trace_id: str | None = None) -> dict[str, Any]:
        return {"slm_local": frozenset({"unsloth/qwen4"})}

    monkeypatch.setattr(om, "check_local_served_ids", _served)
    config = _config()
    await om.refresh_local_served(config)
    assert om.is_model_offered("qwen4", config)
    assert not om.is_model_offered("qwen3.8", config)


@pytest.mark.asyncio
async def test_refresh_local_served_failure_replaces_a_stale_list_with_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed read (the helper returns an empty set) must not leave the old list standing."""

    async def _unreadable(_config: ModelConfig, *, trace_id: str | None = None) -> dict[str, Any]:
        return {"slm_local": frozenset()}

    monkeypatch.setattr(om, "check_local_served_ids", _unreadable)
    config = _config()
    om.record_local_served("slm_local", {"unsloth/qwen4"})
    await om.refresh_local_served(config)
    assert not om.is_model_offered("qwen4", config)


# ── cloud: dropped only when a successfully read list lacks the id ──────────────────────


def test_cloud_model_missing_from_a_read_list_is_not_offered() -> None:
    """AC-2: a cloud entry that its provider's list lacks does not appear."""
    config = _config()
    om.record_cloud_list("scaleway", {"glm-5.3", "deepseek-v4.1-flash-1017"})
    assert om.is_model_offered("glm", config)
    assert not om.is_model_offered("deepseek", config)


def test_cloud_model_stays_when_its_provider_list_was_never_read() -> None:
    """Fail open: no list, no evidence against the entry."""
    config = _config()
    assert om.is_model_offered("glm", config)
    assert om.is_model_offered("sonnet", config)


def test_listing_one_provider_does_not_touch_another_provider() -> None:
    config = _config()
    om.record_cloud_list("scaleway", {"glm-5.3"})
    assert om.is_model_offered("sonnet", config)
    assert om.is_model_offered("gpt", config)


def test_cloud_listed_check_ignores_local_deployments() -> None:
    """The primary picker already reads the live served ids; the list check leaves local alone."""
    config = _config()
    assert om.is_cloud_model_listed("qwen3.8", config)
    om.record_cloud_list("scaleway", {"glm-5.3"})
    assert not om.is_cloud_model_listed("deepseek", config)


def test_unknown_key_is_not_offered() -> None:
    assert not om.is_model_offered("nope", _config())


@pytest.mark.asyncio
async def test_refresh_cloud_lists_reads_each_provider_with_its_own_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "scaleway.invalid":
            assert request.headers["authorization"] == "Bearer scw-secret-value"
            return httpx.Response(200, json={"data": [{"id": "glm-5.3"}]})
        if host == "api.anthropic.com":
            assert request.headers["x-api-key"] == "ant-secret-value"
            assert request.headers["anthropic-version"] == "2023-06-01"
            return httpx.Response(
                200, json={"data": [{"id": "claude-sonnet-5"}], "has_more": False}
            )
        if host == "api.openai.com":
            assert request.headers["authorization"] == "Bearer oai-secret-value"
            return httpx.Response(200, json={"data": [{"id": "gpt-5.4-mini"}]})
        raise AssertionError(f"unexpected host {host}")

    seen = _stub_http(monkeypatch, _handler)
    config = _config()
    await om.refresh_cloud_lists(config, _SETTINGS)  # type: ignore[arg-type]
    assert {r.url.host for r in seen} == {"scaleway.invalid", "api.anthropic.com", "api.openai.com"}
    assert om.is_model_offered("glm", config)
    assert not om.is_model_offered("deepseek", config)
    assert om.is_model_offered("sonnet", config)
    assert not om.is_model_offered("gpt", config)  # gpt-6.1-sol absent from the stubbed list


@pytest.mark.asyncio
async def test_refresh_cloud_lists_follows_anthropic_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "api.anthropic.com":
            return httpx.Response(500)
        if request.url.params.get("after_id") == "page-1-last":
            return httpx.Response(
                200, json={"data": [{"id": "claude-sonnet-5"}], "has_more": False}
            )
        return httpx.Response(
            200,
            json={"data": [{"id": "claude-haiku-5-5"}], "has_more": True, "last_id": "page-1-last"},
        )

    _stub_http(monkeypatch, _handler)
    config = _config()
    await om.refresh_cloud_lists(config, _SETTINGS)  # type: ignore[arg-type]
    assert om.is_model_offered("sonnet", config)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        pytest.param(lambda r: httpx.Response(503), id="server-error"),
        pytest.param(lambda r: httpx.Response(401, json={"error": "no"}), id="unauthorised"),
        pytest.param(lambda r: httpx.Response(200, text="not json"), id="not-json"),
        pytest.param(lambda r: httpx.Response(200, json={"data": "x"}), id="wrong-shape"),
        pytest.param(lambda r: httpx.Response(200, json={"data": []}), id="empty-list"),
        pytest.param(lambda r: httpx.Response(200, json={"data": [{"name": "x"}]}), id="no-id"),
    ],
)
async def test_unreadable_provider_list_keeps_the_entries(
    monkeypatch: pytest.MonkeyPatch, response: Callable[[httpx.Request], httpx.Response]
) -> None:
    """Seeded failure: a list that cannot be read must not hide the provider's entries."""
    _stub_http(monkeypatch, response)
    config = _config()
    await om.refresh_cloud_lists(config, _SETTINGS)  # type: ignore[arg-type]
    for key in ("glm", "deepseek", "sonnet", "gpt"):
        assert om.is_model_offered(key, config)


@pytest.mark.asyncio
async def test_transport_error_keeps_the_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    _stub_http(monkeypatch, _boom)
    config = _config()
    await om.refresh_cloud_lists(config, _SETTINGS)  # type: ignore[arg-type]
    assert om.is_model_offered("deepseek", config)


@pytest.mark.asyncio
async def test_a_failed_refresh_keeps_the_last_good_list(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    om.record_cloud_list("scaleway", {"glm-5.3"})
    _stub_http(monkeypatch, lambda r: httpx.Response(503))
    await om.refresh_cloud_lists(config, _SETTINGS)  # type: ignore[arg-type]
    assert not om.is_model_offered("deepseek", config)
    assert om.is_model_offered("glm", config)


@pytest.mark.asyncio
async def test_provider_without_a_credential_is_not_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _stub_http(monkeypatch, lambda r: httpx.Response(200, json={"data": [{"id": "x"}]}))
    no_keys = SimpleNamespace(scaleway_secret_key=None, anthropic_api_key=None, openai_api_key=None)
    await om.refresh_cloud_lists(_config(), no_keys)  # type: ignore[arg-type]
    assert seen == []


@pytest.mark.asyncio
async def test_secret_never_reaches_the_log(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_http(monkeypatch, lambda r: httpx.Response(401, json={"error": "bad key"}))
    await om.refresh_cloud_lists(_config(), _SETTINGS)  # type: ignore[arg-type]
    out = capsys.readouterr()
    assert "secret-value" not in out.out + out.err


# ── the scheduled SLM-health tick fills the local list ──────────────────────────────────


@pytest.mark.asyncio
async def test_the_scheduled_probe_tick_records_the_served_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from personal_agent.config import load_model_config
    from personal_agent.observability.slm_health import scheduler_runner
    from personal_agent.observability.slm_health.snapshot import SlmHealthSnapshot

    settings = MagicMock()
    settings.slm_health_probe_enabled = True
    settings.slm_thinking_canary_enabled = False
    settings.slm_health_generation_check_enabled = False
    settings.resolved_slm_base_url = "https://slm.test.example"
    settings.resolved_slm_health_url = "https://slm.test.example/health"
    settings.slm_gpu_util_degraded_pct = 95.0
    settings.slm_queue_depth_degraded = 4
    snap = SlmHealthSnapshot(
        status="up", reachable=True, probed_at=datetime.now(timezone.utc), trace_id="t"
    )

    async def _served(_config: ModelConfig, *, trace_id: str | None = None) -> dict[str, Any]:
        return {"slm_local": frozenset({"unsloth/qwen4-35b-a3b"})}

    monkeypatch.setattr(scheduler_runner, "get_settings", lambda: settings)
    monkeypatch.setattr(scheduler_runner, "probe_slm_health", AsyncMock(return_value=snap))
    monkeypatch.setattr(om, "check_local_served_ids", _served)
    await scheduler_runner.run_scheduled_slm_health_probe(es_client=None)

    config = load_model_config()
    assert om.is_model_offered("qwen4-35b-a3b", config)
    assert not om.is_model_offered("qwen3.8-flash-next", config)
