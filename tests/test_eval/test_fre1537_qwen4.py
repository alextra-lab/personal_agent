"""FRE-1836: the D7 probe sends the Qwen4 body that production sends for the planner mode.

The probe was written for Qwen3 (``chat_template_kwargs: {enable_thinking: false}``). On
``qwen4-35b-a3b`` that block is not what the gateway sends, so a run with it would not measure
production (ticket AC-2). Each test builds the production side with the production code.
"""

from __future__ import annotations

from collections.abc import Mapping

from scripts.eval.fre1537 import llama

from personal_agent.llm_client.litellm_client import _dialect_params
from personal_agent.llm_client.models import Dialect, ModeSpec

QWEN4_PLANNER = {
    "enable_thinking": False,
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 0.0,
    "repeat_penalty": 1.0,
}
QWEN4_DEFAULT = {**QWEN4_PLANNER, "enable_thinking": True, "reasoning_effort": "high"}


def production_wire(mode: Mapping[str, object]) -> dict[str, object]:
    """Return the sampler and template fields the gateway's client sends for a qwen4 mode."""
    params = _dialect_params(Dialect.LLAMACPP_QWEN4, ModeSpec(**mode))  # type: ignore[arg-type]
    extra = params.pop("extra_body")
    return {**params, **extra}


def qwen4_inputs(max_tokens: int | None = 12288) -> llama.Inputs:
    """Inputs whose captured primary is the production ``qwen4-35b-a3b`` primary request."""
    body: dict[str, object] = {
        "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "u"}],
        "tools": [{"function": {"name": "t1"}}],
        **production_wire(QWEN4_DEFAULT),
        "return_progress": True,
    }
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    prompts = {"system": "SYSTEM", "fixtures": {"greeting": {"user": "Q"}}}
    return llama.Inputs(prompts=prompts, captured={"greeting": {"body": body}})


def test_the_qwen4_thinking_off_mode_is_the_block_that_production_sends() -> None:
    """AC-2: the probe mode equals the production builder block for thinking off."""
    mode = llama.MODES["qwen4_thinking_off"]
    assert mode.params == {
        "chat_template_kwargs": {"preserve_thinking": False, "enable_thinking": False}
    }
    assert (
        mode.params["chat_template_kwargs"]
        == production_wire(QWEN4_PLANNER)["chat_template_kwargs"]
    )
    assert "qwen4_thinking_off" in llama.MODE_NAMES


def test_the_planner_request_equals_the_production_request_except_the_messages() -> None:
    """AC-2: every field but the messages is the production planner field."""
    body = dict(llama.planner_body(qwen4_inputs(), "greeting", llama.MODES["qwen4_thinking_off"]))
    body.pop("messages")
    production = {
        **production_wire(QWEN4_PLANNER),
        "response_format": {"type": "json_object"},
        "max_tokens": 12288,  # the catalog ceiling: the planner call passes no max_tokens
        "return_progress": True,
    }
    assert body == production


def test_the_planner_budget_is_the_ceiling_of_the_captured_deployment() -> None:
    """The planner budget is the catalog ceiling that the capture holds."""
    mode = llama.MODES["qwen4_thinking_off"]
    assert llama.planner_body(qwen4_inputs(9999), "greeting", mode)["max_tokens"] == 9999
    # A capture with no ceiling keeps the budget of the earlier runs.
    assert llama.planner_body(qwen4_inputs(None), "greeting", mode)["max_tokens"] == 16384


def test_the_primary_and_the_prime_carry_the_template_block_that_production_sends() -> None:
    """The paired arm primary and prime carry the production template block."""
    inputs = qwen4_inputs()
    block = {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "high"}
    primary = llama.primary_body(inputs, "greeting", max_tokens=1)
    assert primary["chat_template_kwargs"] == block
    assert primary["return_progress"] is True
    assert llama.prime_body(inputs, "greeting")["chat_template_kwargs"] == block


def test_the_committed_qwen4_planner_mode_is_the_mode_that_the_probe_qualified() -> None:
    """FRE-1837 AC-3: the catalog `planner` mode of qwen4 is `qwen4_thinking_off` of the passing run.

    The catalog mode is thinking off with the `default` sampler and no effort. Its wire block, built
    by the production dialect, equals the block that the probe mode sends.
    """
    import yaml

    entry = yaml.safe_load(llama.CATALOG.read_text())["models"]["qwen4-35b-a3b"]
    planner = entry["modes"]["planner"]
    assert planner == QWEN4_PLANNER
    default = entry["modes"][entry["default_mode"]]
    assert {k: planner[k] for k in llama._SAMPLER_KEYS} == {
        k: default[k] for k in llama._SAMPLER_KEYS
    }
    wire = production_wire(planner)
    assert (
        wire["chat_template_kwargs"]
        == llama.MODES["qwen4_thinking_off"].params["chat_template_kwargs"]
    )
    assert "reasoning_effort" not in str(wire)
    # The probe's catalog reader accepts it: no sampler differs from the default mode's.
    llama.catalog_planner_mode(deployment="qwen4-35b-a3b")
