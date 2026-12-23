"""FRE-1972: the model call names the inference server that the catalog routes it to.

``inference_server`` is configuration (the provider entry's ``server``). ``system_fingerprint`` is
what the server reported. They are two fields, and configuration never fills the reported one.
A call that the other server answered gives one warning. A missing report is unknown, not a mismatch.
"""

# ruff: noqa: D103

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from personal_agent.config import load_model_config
from personal_agent.llm_client.inference_server import (
    mismatched_server,
    server_of_fingerprint,
)
from personal_agent.llm_client.models import Placement, ProviderDefinition
from personal_agent.llm_client.prompt_identity import derive_fallback_prompt_identity
from personal_agent.llm_client.telemetry import emit_model_call_completed
from personal_agent.telemetry.trace import SystemTraceContext

LLAMACPP_BUILD = "b400-cecd421"
SPLASH_BUILD = "splash-1.9.1-4250b866"


def _provider(**extra: Any) -> ProviderDefinition:
    return ProviderDefinition(placement=Placement.LOCAL, max_concurrency=3, **extra)


def test_a_local_provider_can_name_its_server() -> None:
    assert _provider(server="splash").server == "splash"
    assert _provider(server="llama.cpp").server == "llama.cpp"
    assert _provider().server is None  # a cloud provider, or an old entry, names none


def test_an_unknown_server_name_is_refused_at_load() -> None:
    with pytest.raises(ValidationError):
        _provider(server="ollama")


def test_the_real_catalog_names_a_server_for_the_local_provider_only() -> None:
    providers = load_model_config().providers
    # Which of the two is a switch of the owner (FRE-1971), so the test does not pin it.
    assert providers["slm_local"].server in ("llama.cpp", "splash")
    assert all(p.server is None for name, p in providers.items() if name != "slm_local")


def test_the_server_is_read_from_the_reported_build() -> None:
    assert server_of_fingerprint(LLAMACPP_BUILD) == "llama.cpp"
    assert server_of_fingerprint("b13000-8b8de44c2") == "llama.cpp"
    assert server_of_fingerprint(SPLASH_BUILD) == "splash"
    assert server_of_fingerprint(None) is None
    assert server_of_fingerprint("") is None
    assert server_of_fingerprint("fp_44709d6fcb") is None  # an unknown form tells nothing


@pytest.mark.parametrize(
    ("configured", "reported", "answered_by"),
    [
        ("splash", LLAMACPP_BUILD, "llama.cpp"),
        ("llama.cpp", SPLASH_BUILD, "splash"),
        ("llama.cpp", LLAMACPP_BUILD, None),
        ("splash", SPLASH_BUILD, None),
        ("splash", None, None),  # Splash reports none today: unknown, not a mismatch
        ("llama.cpp", None, None),
        ("splash", "fp_44709d6fcb", None),
        (None, LLAMACPP_BUILD, None),  # a call with no configured server has nothing to compare
    ],
)
def test_a_mismatch_needs_a_report_that_names_another_server(
    configured: str | None, reported: str | None, answered_by: str | None
) -> None:
    assert mismatched_server(configured, reported) == answered_by


def _emit(log: MagicMock, *, server: str | None, fingerprint: str | None) -> None:
    emit_model_call_completed(
        log=log,
        role="primary",
        model="unsloth/qwen4-35b-a3b",
        endpoint="http://slm.invalid/v1",
        provider="slm_local",
        trace_ctx=SystemTraceContext.new("fre1972"),
        span_id="0" * 16,
        input_tokens=10,
        output_tokens=5,
        prompt_identity=derive_fallback_prompt_identity(
            "role.primary", system_prompt="s", request_messages=[], tools=None
        ),
        system_fingerprint=fingerprint,
        inference_server=server,
    )


def _warnings(log: MagicMock) -> list[tuple[str, dict[str, Any]]]:
    return [(c.args[0], c.kwargs) for c in log.warning.call_args_list]


def test_the_completed_event_holds_the_server_next_to_the_reported_build() -> None:
    log = MagicMock()
    _emit(log, server="llama.cpp", fingerprint=LLAMACPP_BUILD)
    payload = log.info.call_args.kwargs
    assert payload["inference_server"] == "llama.cpp"
    assert payload["system_fingerprint"] == LLAMACPP_BUILD
    assert _warnings(log) == []


def test_configuration_never_fills_the_reported_build() -> None:
    log = MagicMock()
    _emit(log, server="splash", fingerprint=None)
    payload = log.info.call_args.kwargs
    assert payload["inference_server"] == "splash"
    assert payload["system_fingerprint"] is None
    assert _warnings(log) == []


def test_a_call_with_no_server_carries_null_not_a_missing_key() -> None:
    log = MagicMock()
    _emit(log, server=None, fingerprint=None)
    assert "inference_server" in log.info.call_args.kwargs
    assert log.info.call_args.kwargs["inference_server"] is None


@pytest.mark.parametrize(
    ("configured", "reported", "answered_by"),
    [("splash", LLAMACPP_BUILD, "llama.cpp"), ("llama.cpp", SPLASH_BUILD, "splash")],
)
def test_a_call_that_the_other_server_answered_gives_one_warning(
    configured: str, reported: str, answered_by: str
) -> None:
    log = MagicMock()
    _emit(log, server=configured, fingerprint=reported)
    ((event, fields),) = _warnings(log)
    assert event == "inference_server_mismatch"
    assert fields["inference_server"] == configured
    assert fields["answered_by"] == answered_by
    assert fields["system_fingerprint"] == reported
    assert fields["provider"] == "slm_local"
    assert fields["trace_id"]
    # the completed event itself still records both facts as they are
    assert log.info.call_args.kwargs["inference_server"] == configured
