"""FRE-1909 AC-1: the wire request of the existing local dialects is byte-identical.

The ``llamacpp_nemochonk`` dialect shares ``_dialect_params``, ``declared_chat_template_kwargs``
and the ``return_progress`` arm with ``llamacpp_qwen4`` and ``llamacpp_qwen``. These goldens were
captured on the code BEFORE the new dialect existed (``main`` at a6bec263), from the real catalog,
the real factory door, the real client and the real ``litellm.acompletion()``. Only the transport
is stubbed. Each value is the whole request body without ``messages``, as canonical JSON (sorted
keys).

A deliberate change to a sampler, a cap or a thinking control of this entry updates the
golden in the same commit.

FRE-1970 removed the four ``qwen3.8-flash-next`` lines with the entry (the plain ``llamacpp_qwen``
wire has no catalog model now). The ``qwen4-35b-a3b`` lines did not change.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from personal_agent.config.model_loader import load_model_config
from personal_agent.llm_client.models import ModelConfig
from tests.personal_agent.llm_client.wire_harness import send_mode, wire_without_messages

_CATALOG_PATH = Path(__file__).resolve().parents[3] / "config" / "models.yaml"

# (deployment key, mode) -> the request body without messages, before FRE-1909.
GOLDEN: dict[tuple[str, str], str] = {
    ("qwen4-35b-a3b", "default"): (
        '{"cache_prompt": true, "chat_template_kwargs": {"enable_thinking": true, "preserve_thinking": false, "reasoning_effort": "high"}, "max_tokens": 16384, "min_p": 0.0, "model": "unsloth/qwen4-35b-a3b", "presence_penalty": 0.0, "repetition_penalty": 1.0, "return_progress": true, "stream": true, "stream_options": {"include_usage": true}, "temperature": 1.0, "top_k": 20, "top_p": 0.95}'
    ),
    ("qwen4-35b-a3b", "worker"): (
        '{"cache_prompt": true, "chat_template_kwargs": {"enable_thinking": false, "preserve_thinking": false}, "max_tokens": 16384, "min_p": 0.0, "model": "unsloth/qwen4-35b-a3b", "presence_penalty": 1.5, "repetition_penalty": 1.0, "return_progress": true, "stream": true, "stream_options": {"include_usage": true}, "temperature": 0.7, "top_k": 20, "top_p": 0.8}'
    ),
    ("qwen4-35b-a3b", "fast"): (
        '{"cache_prompt": true, "chat_template_kwargs": {"enable_thinking": true, "preserve_thinking": false, "reasoning_effort": "low"}, "max_tokens": 16384, "min_p": 0.0, "model": "unsloth/qwen4-35b-a3b", "presence_penalty": 0.0, "repetition_penalty": 1.0, "return_progress": true, "stream": true, "stream_options": {"include_usage": true}, "temperature": 1.0, "top_k": 20, "top_p": 0.95}'
    ),
    # FRE-1928: the artifact builder's mode. Its wire is the `fast` wire plus the reasoning bound.
    ("qwen4-35b-a3b", "builder"): (
        '{"cache_prompt": true, "chat_template_kwargs": {"enable_thinking": true, "preserve_thinking": false, "reasoning_effort": "low"}, "max_tokens": 16384, "min_p": 0.0, "model": "unsloth/qwen4-35b-a3b", "presence_penalty": 0.0, "repetition_penalty": 1.0, "return_progress": true, "stream": true, "stream_options": {"include_usage": true}, "temperature": 1.0, "thinking_budget_tokens": 2048, "top_k": 20, "top_p": 0.95}'
    ),
    ("qwen4-35b-a3b", "deep"): (
        '{"cache_prompt": true, "chat_template_kwargs": {"enable_thinking": true, "preserve_thinking": false, "reasoning_effort": "xhigh"}, "max_tokens": 16384, "min_p": 0.0, "model": "unsloth/qwen4-35b-a3b", "presence_penalty": 0.0, "repetition_penalty": 1.0, "return_progress": true, "stream": true, "stream_options": {"include_usage": true}, "temperature": 1.0, "top_k": 20, "top_p": 0.95}'
    ),
    # FRE-2020: the study entry shares `_dialect_params` and the `return_progress` arm with the
    # Qwen4 dialect, so its four modes are pinned too. Captured on `main` before the Glimmer dialect.
    ("nemochonk", "default"): (
        '{"cache_prompt": true, "chat_template_kwargs": {"reasoning_effort": "high"}, "max_tokens": 16384, "min_p": 0.005, "model": "nemochonk", "return_progress": true, "stream": true, "stream_options": {"include_usage": true}, "temperature": 1.0, "top_p": 1.0}'
    ),
    ("nemochonk", "fast"): (
        '{"cache_prompt": true, "chat_template_kwargs": {"reasoning_effort": "low"}, "max_tokens": 16384, "min_p": 0.005, "model": "nemochonk", "return_progress": true, "stream": true, "stream_options": {"include_usage": true}, "temperature": 1.0, "top_p": 1.0}'
    ),
    ("nemochonk", "deep"): (
        '{"cache_prompt": true, "chat_template_kwargs": {"reasoning_effort": "max"}, "max_tokens": 16384, "min_p": 0.005, "model": "nemochonk", "return_progress": true, "stream": true, "stream_options": {"include_usage": true}, "temperature": 1.0, "top_p": 1.0}'
    ),
    ("nemochonk", "worker"): (
        '{"cache_prompt": true, "chat_template_kwargs": {"reasoning_effort": "low"}, "max_tokens": 16384, "min_p": 0.005, "model": "nemochonk", "return_progress": true, "stream": true, "stream_options": {"include_usage": true}, "temperature": 1.0, "top_p": 1.0}'
    ),
}


@pytest.fixture(scope="module")
def real_catalog() -> ModelConfig:
    return load_model_config(_CATALOG_PATH)


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "mode"), sorted(GOLDEN))
async def test_the_wire_request_is_byte_identical(
    real_catalog: ModelConfig, key: str, mode: str
) -> None:
    body = await send_mode(real_catalog, key, mode)
    assert wire_without_messages(body) == GOLDEN[(key, mode)]


def test_the_golden_covers_every_declared_mode_of_the_entry(real_catalog: ModelConfig) -> None:
    """A mode added later to the entry must come with a golden line."""
    declared = {
        (k, m) for k in ("qwen4-35b-a3b", "nemochonk") for m in real_catalog.models[k].modes
    }
    assert declared == set(GOLDEN)
