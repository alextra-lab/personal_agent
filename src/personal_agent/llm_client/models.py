"""Pydantic models for LLM client configuration.

This module defines the schema for model configuration loaded from config/models.yaml.
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from enum import Enum
from typing import Literal

import structlog
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from personal_agent.llm_client.priority import InferencePriority

logger = structlog.get_logger(__name__)


class ToolCallingStrategy(str, Enum):
    """How the agent presents tools to a given model.

    NATIVE:          Pass tools in the OpenAI ``tools`` array and expect
                     structured ``tool_calls`` in the response.  Works only when
                     the model's chat template renders tools correctly *and* the
                     model was fine-tuned on that format (e.g. Qwen3.5 via
                     LM Studio).
    PROMPT_INJECTED: Render tool definitions as text inside the system prompt
                     and parse tool invocations from the model's free-text
                     output.  Use this for models whose chat template does not
                     support tools or whose native tool output is unreliable.
    DISABLED:        No tool calling at all (e.g. the router model).
    """

    NATIVE = "native"
    PROMPT_INJECTED = "prompt"
    DISABLED = "disabled"


class Placement(str, Enum):
    """Where a provider's inference physically runs (ADR-0121 Layer 1).

    LOCAL: owner-controlled hardware reached over the network (the SLM tunnel).
           Subject to strict concurrency control — the GPU is a scarce resource.
    CLOUD: a third-party API. Concurrency is the provider's problem, not ours.

    Replaced ``ModelDefinition.provider_type`` and the retired
    ``concurrency.infer_provider_type``'s
    URL string-parsing: placement is now declared once on the provider rather
    than reconstructed per model entry.
    """

    LOCAL = "local"
    CLOUD = "cloud"


class Dialect(str, Enum):
    """A named wire vocabulary: the thinking lever, plus the accepted sampling set (ADR-0145 D3a).

    Declared once on a :class:`ProviderDefinition` and overridable on a
    :class:`ModelDefinition` that disagrees with its provider — the Anthropic case,
    where two models share a provider entry but speak different
    dialects (FRE-1430 F6: Sonnet 5 and Haiku 4.5 did, before Haiku 4.5 left the catalog, FRE-2049). Five dialects cover every declared chat model measured
    by FRE-1430: no two of the five agree on what they accept. ``scaleway`` (FRE-1680)
    is a sixth, added for Scaleway Generative APIs. ``llamacpp_qwen4`` (FRE-1804) is a
    seventh: llama.cpp serving the Qwen4 chat template, which takes its effort inside
    ``chat_template_kwargs`` and answers HTTP 500 for a combination that it does not accept.
    ``llamacpp_nemochonk`` (FRE-1909) is an eighth: llama.cpp serving a model whose only control
    is ``chat_template_kwargs.reasoning_effort`` (low, high, max), with no ``enable_thinking``.
    ``splash_glimmer`` (FRE-2020) is a ninth: the Splash server on the owner's Mac serving Muse Glimmer,
    whose only control is a top-level ``reasoning_effort`` (low, medium, high). It sends none of the
    llama.cpp keys (``cache_prompt``, ``return_progress``, ``chat_template_kwargs``, ``min_p`` and the
    penalties).
    ``nextbit`` (FRE-2047) is a tenth: the vLLM servers of Nextbit behind one OpenAI-compatible
    API, serving Muse Glimmer, Qwen4 and DeepSeek Flash. Its only thinking lever is a top-level
    ``reasoning_effort``.
    """

    LLAMACPP_QWEN = "llamacpp_qwen"
    LLAMACPP_QWEN4 = "llamacpp_qwen4"
    LLAMACPP_NEMOCHONK = "llamacpp_nemochonk"
    SPLASH_GLIMMER = "splash_glimmer"
    OVH_QWEN = "ovh_qwen"
    OPENAI_GPT5 = "openai_gpt5"
    ANTHROPIC_ADAPTIVE = "anthropic_adaptive"
    ANTHROPIC_BUDGET = "anthropic_budget"
    SCALEWAY = "scaleway"
    NEXTBIT = "nextbit"


#: Catalog providers that litellm does not know, and that speak the OpenAI chat API (FRE-2047).
#: litellm 1.114.2 and 1.116.0 answer ``LLM Provider NOT provided`` for ``nextbit/<id>``, so these dispatch
#: as its OpenAI-compatible provider (``openai/<id>`` with the provider's ``api_base``), the way
#: a local deployment does. Name and price keys follow the dispatch string.
OPENAI_COMPATIBLE_PROVIDERS: frozenset[str] = frozenset({"nextbit", "nextbit_general"})


def litellm_model_string(provider: str, model_id: str) -> str:
    """Return the model string that a cloud call hands to litellm, and that prices are keyed by.

    Args:
        provider: The catalog provider key.
        model_id: The provider's own model id.

    Returns:
        ``openai/<id>`` for a provider in :data:`OPENAI_COMPATIBLE_PROVIDERS`, else
        ``<provider>/<id>``.
    """
    prefix = "openai" if provider in OPENAI_COMPATIBLE_PROVIDERS else provider
    return f"{prefix}/{model_id}"


class ModeSpec(BaseModel):
    """A named sampler/thinking preset, written in a model's dialect vocabulary (ADR-0145 D3a).

    Every field here is optional; a mode sets only the ones its dialect accepts,
    and the loader rejects the rest (:data:`DIALECT_FIELDS`). The three
    thinking-lever fields (``enable_thinking``, ``reasoning_effort``, ``effort``,
    ``budget_tokens``) are named per the dialect that owns them rather than
    unified into one, because the dialects disagree not just on the wire shape
    but on the value domain (FRE-1430 F3, F6): OVH's ``reasoning_effort`` admits
    ``{none, low, medium}``, OpenAI's the full five-rung ladder, and Anthropic's
    two models don't share a lever at all.

    Attributes:
        enable_thinking: llamacpp_qwen's thinking lever
            (``chat_template_kwargs.enable_thinking``). ``reasoning_effort``
            validates on this dialect but changes nothing (FRE-1430 F16), so it
            is deliberately absent from this dialect's accepted fields.
        temperature: Sampling temperature, accepted by every dialect except
            anthropic_adaptive (Sonnet 5 rejects it as deprecated, F1/F6).
        top_p: Nucleus sampling probability.
        top_k: Top-k sampling (llamacpp_qwen and anthropic_budget only).
        min_p: Min-p sampling (llamacpp_qwen only; llama.cpp/vLLM extension).
        presence_penalty: Presence penalty (llamacpp_qwen, ovh_qwen and scaleway only).
        frequency_penalty: Frequency penalty.
        repeat_penalty: llama.cpp's own wire name for repetition penalty — NOT
            ``repetition_penalty``, which is accepted and silently ignored on
            that server (FRE-1430 F2; the rename itself is FRE-1438).
        seed: Sampling seed.
        reasoning_effort: ovh_qwen / openai_gpt5 / scaleway's thinking lever. Value domain
            is further restricted per dialect by :data:`DIALECT_VALUE_DOMAINS` —
            OVH's gateway 400s on ``high`` and 422s on ``xhigh`` (FRE-1430 F3).
        effort: anthropic_adaptive's thinking lever (native
            ``thinking: {type: adaptive}`` + ``output_config.effort``).
        budget_tokens: anthropic_budget's thinking lever (native
            ``thinking: {type: enabled, budget_tokens}``).
        thinking_budget_tokens: llamacpp_qwen4's hard bound on the reasoning of one call, in
            tokens (FRE-1928). The server ends the reasoning at this count and goes on to the
            answer, so the rest of ``max_tokens`` stays for the answer. Measured on the Qwen4
            server: a bound of 300, 1000 and 2048 gave 299, 994 and 2021 reasoning tokens
            (docs/reference/SLM_SERVER_CLIENT_SEMANTICS.md). The older ``llamacpp_qwen``
            server ignored this field (FRE-1430 F2), so that dialect does not accept it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    enable_thinking: bool | None = None
    temperature: float | None = Field(None, ge=0.0, le=2.0)
    top_p: float | None = Field(None, ge=0.0, le=1.0)
    top_k: int | None = Field(None, ge=1)
    min_p: float | None = Field(None, ge=0.0, le=1.0)
    presence_penalty: float | None = Field(None, ge=-2.0, le=2.0)
    frequency_penalty: float | None = Field(None, ge=-2.0, le=2.0)
    repeat_penalty: float | None = Field(None, ge=0.0)
    seed: int | None = None
    reasoning_effort: Literal["none", "low", "medium", "high", "xhigh", "max"] | None = None
    effort: Literal["low", "medium", "high"] | None = None
    budget_tokens: int | None = Field(None, ge=1)
    thinking_budget_tokens: int | None = Field(None, ge=1)

    @property
    def resolved_reasoning_effort(self) -> str | None:
        """The single wire-facing reasoning-depth value, whichever dialect field carries it.

        Callers that forward a reasoning depth to litellm (which accepts one
        ``reasoning_effort`` kwarg regardless of provider and transforms it
        per model, FRE-1430 F5) do not need to know which lever field their
        model's dialect uses.
        """
        return self.reasoning_effort if self.reasoning_effort is not None else self.effort


#: Fields each dialect's mode bodies may set — the lever plus the accepted
#: sampling set (ADR-0145 D3a table). A field absent here is either rejected by
#: the wire (OVH, OpenAI, Anthropic all 400 on an unknown field, FRE-1430 F1) or
#: silently inert (llama.cpp's ``reasoning_effort``, F16) — either way, not part
#: of the dialect's real vocabulary.
DIALECT_FIELDS: dict[Dialect, frozenset[str]] = {
    Dialect.LLAMACPP_QWEN: frozenset(
        {
            "enable_thinking",
            "temperature",
            "top_p",
            "top_k",
            "min_p",
            "presence_penalty",
            "frequency_penalty",
            "repeat_penalty",
            "seed",
        }
    ),
    # FRE-1804: llamacpp_qwen's set plus the effort, which the Qwen4 template reads from
    # chat_template_kwargs.reasoning_effort. The value domain below and the enable_thinking /
    # effort pairing rule in ModelConfig keep every declared mode inside what it accepts.
    Dialect.LLAMACPP_QWEN4: frozenset(
        {
            "enable_thinking",
            "reasoning_effort",
            "thinking_budget_tokens",  # FRE-1928: a hard bound on the reasoning, measured
            "temperature",
            "top_p",
            "top_k",
            "min_p",
            "presence_penalty",
            "frequency_penalty",
            "repeat_penalty",
            "seed",
        }
    ),
    # FRE-1909: effort only. The model card has no thinking switch, so enable_thinking is not
    # accepted. top_k is not accepted either: ModeSpec.top_k is ge=1, and the model wants 0, which
    # the server flag (--top-k 0) sets. The mode therefore sends no top_k.
    Dialect.LLAMACPP_NEMOCHONK: frozenset(
        {
            "reasoning_effort",
            "temperature",
            "top_p",
            "min_p",
            "presence_penalty",
            "frequency_penalty",
            "repeat_penalty",
            "seed",
        }
    ),
    # FRE-2020: the measured body of Muse Glimmer on Splash 1.9.2 holds the effort (top level),
    # temperature, top_p and top_k. No min_p and no penalty: Splash documents that a penalty can make
    # Glimmer write stray call tags and drop tool calls (docs/api.md, Sampling), and its defaults
    # for min_p (0) and the penalties (neutral) are what the tests ran on.
    Dialect.SPLASH_GLIMMER: frozenset(
        {"reasoning_effort", "temperature", "top_p", "top_k", "seed"}
    ),
    Dialect.OVH_QWEN: frozenset(
        {
            "reasoning_effort",
            "temperature",
            "top_p",
            "presence_penalty",
            "frequency_penalty",
            "seed",
        }
    ),
    Dialect.OPENAI_GPT5: frozenset(
        {"reasoning_effort", "temperature", "top_p", "frequency_penalty", "seed"}
    ),
    Dialect.ANTHROPIC_ADAPTIVE: frozenset({"effort"}),
    Dialect.ANTHROPIC_BUDGET: frozenset({"budget_tokens", "temperature", "top_p", "top_k"}),
    # FRE-1680: Scaleway's documented chat parameters minus the ones it lists as
    # unsupported (frequency_penalty, n, top_logprobs, logit_bias, user). Its thinking
    # lever is reasoning_effort: chat_template_kwargs and thinking changed nothing in
    # master's probe of 2026-10-24.
    Dialect.SCALEWAY: frozenset(
        {"reasoning_effort", "temperature", "top_p", "presence_penalty", "seed"}
    ),
    # FRE-2047: the fields that the catalog modes use, and that Nextbit lists for all three
    # models (`supported_sampling_parameters` of its /v1/models). The API does not refuse a field
    # that it does not know (measured 2027-01-02: HTTP 200 for top_k, min_p and a made-up
    # `repeat_penalty`), so a 200 proves nothing. A field is declarable only after a measured
    # effect. Effort is the only one with one (see DIALECT_VALUE_DOMAINS).
    Dialect.NEXTBIT: frozenset({"reasoning_effort", "temperature", "top_p", "seed"}),
}

#: Per-dialect value restrictions narrower than the field's own type (ADR-0145
#: D3a). ``reasoning_effort`` is a five-value ``Literal`` on :class:`ModeSpec`
#: because the value is shared type-wise across dialects, but no single dialect
#: accepts all five (FRE-1430 F3): OVH's gateway 400s on ``high`` and 422s on
#: ``xhigh``, and only the 3-rung intersection reaches the model at all.
DIALECT_VALUE_DOMAINS: dict[Dialect, dict[str, frozenset[str]]] = {
    # FRE-1804: the Qwen4 template accepts xhigh, high, low and off. `off` is never a declared
    # value: a thinking-off mode declares no effort and sends none (the form that was measured).
    Dialect.LLAMACPP_QWEN4: {"reasoning_effort": frozenset({"low", "high", "xhigh"})},
    # FRE-1909: `max` exists in this dialect only. Every other dialect keeps its own domain, so
    # `max` stays refused there. There is no off value: the model cannot turn reasoning off.
    Dialect.LLAMACPP_NEMOCHONK: {"reasoning_effort": frozenset({"low", "high", "max"})},
    # FRE-2020: the three efforts that were measured. The template also takes xhigh, and Splash takes
    # none (off); neither was measured in Seshat, so neither is declarable.
    Dialect.SPLASH_GLIMMER: {"reasoning_effort": frozenset({"low", "medium", "high"})},
    Dialect.OVH_QWEN: {"reasoning_effort": frozenset({"none", "low", "medium"})},
    Dialect.OPENAI_GPT5: {
        "reasoning_effort": frozenset({"none", "low", "medium", "high", "xhigh"})
    },
    # FRE-1680: no off value, because the probe found no off switch. Only `low` is
    # measured (it cut GLM's reasoning from 26 to 6 tokens).
    # FRE-2044 (owner, 2027-01-02): `medium` leaves and `max` enters. Scaleway turns `medium` into `max`
    # for glm-5.3, and it answers HTTP 400 for `medium` on deepseek-v4.1-flash ("must be low, high,
    # xhigh, max, or an integer within [1, 100]"). So `medium` is never what it says. `xhigh` is in
    # that message but no Seshat probe used it, so it is not declarable. A model narrows this domain.
    Dialect.SCALEWAY: {"reasoning_effort": frozenset({"low", "high", "max"})},
    # FRE-2047: the values of the three Nextbit models, measured on 2027-01-02 (the notes on the
    # ticket). Glimmer and Qwen4 accept any string, even a made-up one. Flash answers HTTP 400 for
    # a made-up value. `max` is not declarable: it gave the same output as `xhigh` on Qwen4. Each
    # model narrows this domain with its own `reasoning_effort_domain`.
    Dialect.NEXTBIT: {"reasoning_effort": frozenset({"none", "low", "medium", "high", "xhigh"})},
}


#: The efforts the Qwen4 template accepts with thinking on (FRE-1804). ``off`` is also valid for
#: the template, but only as the absence of thinking, which a thinking-off mode sends as no
#: effort key at all. Any other value answers HTTP 500. One source for the catalog validator and
#: the wire builder.
QWEN4_TEMPLATE_EFFORTS: frozenset[str] = DIALECT_VALUE_DOMAINS[Dialect.LLAMACPP_QWEN4][
    "reasoning_effort"
]


#: The efforts the NemoChonk template accepts (FRE-1909). One source for the wire builder.
NEMOCHONK_EFFORTS: frozenset[str] = DIALECT_VALUE_DOMAINS[Dialect.LLAMACPP_NEMOCHONK][
    "reasoning_effort"
]


#: Whether a dialect's forced-synthesis call keeps its ``tools`` array and pins
#: ``tool_choice="none"`` (ADR-0149 D6), rather than dropping the array.
#:
#: Tools render first in a chat template's prefix, so changing them invalidates
#: everything after. Dropping the array therefore discards the entire cached
#: prefix, and the synthesis call is the LAST call a capped worker makes — the one
#: holding the largest prefix it will ever hold. Measured, never assumed:
#:
#: - ``LLAMACPP_QWEN`` — ADR-0149 D6, re-run independently by master before
#:   acceptance. Tools retained with ``"none"``: 4 of 4,191 prefilled. Dropped:
#:   3,915 of 3,915, 9.8 s. Prefill runs at ~350 tok/s there, so a worker holding
#:   40k tokens would pay ~110 s to re-prefill, past its 90 s budget.
#: - ``ANTHROPIC_ADAPTIVE`` / ``ANTHROPIC_BUDGET`` — FRE-484.
#: - ``OVH_QWEN`` / ``OPENAI_GPT5`` — FRE-1482's own five-call probe, 2026-09-11.
#:   OpenAI reports it directly: 5,504 of 5,863 cached with tools retained, 0 with
#:   them dropped. OVH's gateway declares no cache metrics, so its evidence is
#:   latency: 0.85 s retained against 5.90 s dropped, the same direction and
#:   magnitude. Both emitted no tool call under ``tool_choice="none"``.
#:
#: - ``SCALEWAY`` — ``False``, not probed (FRE-1680). Scaleway documents ``tool_choice``
#:   as supported, but ``"none"`` beside a retained ``tools`` array was not tried. The
#:   drop-tools form costs a cache miss on the synthesis call. Flip it with a measurement.
#:
#: A dialect declared ``False`` gets the drop-tools form with the miss logged. A
#: provider that rejects ``tool_choice="none"`` at runtime despite a ``True``
#: declaration is a configuration defect, not a reason to retry without tools.
SYNTHESIS_RETAINS_TOOLS: Mapping[Dialect, bool] = {
    Dialect.LLAMACPP_QWEN: True,
    Dialect.LLAMACPP_QWEN4: True,  # FRE-1804: inherited from llamacpp_qwen, not re-measured
    Dialect.LLAMACPP_NEMOCHONK: True,  # FRE-1909: not measured; the same as llamacpp_qwen4
    # FRE-2020: not measured. Splash documents that `tool_choice: "none"` renders the tools like any
    # other choice (docs/api.md, Tool calls), so the prefix keeps.
    Dialect.SPLASH_GLIMMER: True,
    Dialect.OVH_QWEN: True,
    Dialect.OPENAI_GPT5: True,
    Dialect.ANTHROPIC_ADAPTIVE: True,
    Dialect.ANTHROPIC_BUDGET: True,
    Dialect.SCALEWAY: False,
    # FRE-2047: measured on all three Nextbit models, 2027-01-02. `tool_choice: "none"` beside a
    # retained `tools` array gave a text answer and no tool call (finish_reason stop).
    Dialect.NEXTBIT: True,
}


def synthesis_retains_tools(dialect: Dialect | None) -> bool:
    """Whether this dialect's forced-synthesis call keeps its tools (ADR-0149 D6).

    Args:
        dialect: The resolved dialect of the model being dispatched to, or
            ``None`` when the deployment is not catalog-backed.

    Returns:
        ``True`` to keep the ``tools`` array and pin ``tool_choice="none"``,
        ``False`` to drop the array. An unresolved dialect returns ``True`` and
        logs ``synthesis_dialect_unresolved`` at WARNING — the safe direction,
        because the cache-preserving form costs nothing on a provider that would
        have tolerated either, while the other way round costs a full re-prefill
        on the one call a capped worker cannot afford to lose.
    """
    if dialect is None:
        logger.warning(
            "synthesis_dialect_unresolved",
            retains_tools=True,
            reason="no dialect resolved for this deployment; taking the cache-preserving form",
        )
        return True
    return SYNTHESIS_RETAINS_TOOLS[dialect]


#: Whether a dialect's report-writing landing call accepts a constrained
#: ``response_format`` (ADR-0150 D1), on the :data:`SYNTHESIS_RETAINS_TOOLS`
#: pattern.
#:
#: - ``LLAMACPP_QWEN`` — ``True`` from master's probe (ADR-0150 Context):
#:   ``response_format`` with ``json_schema``/``strict: true`` alongside
#:   retained ``tools`` and ``tool_choice: "none"`` returned valid JSON, zero
#:   tool calls, ``finish_reason: stop``.
#: - ``OPENAI_GPT5`` — ``True`` from the documented strict-mode contract.
#: - ``OVH_QWEN`` — ``True``, verified live 2026-09-13 (FRE-1500): a HYBRID
#:   fan-out on the deployed gateway landed BOTH dispatched workers with
#:   ``report_kind: synthesized`` / ``report_schema: worker_report_v1``.
#:   FRE-1494's T3 probe reported this value as checked but exercised a
#:   hand-built wrapper rather than :data:`WORKER_REPORT_RESPONSE_FORMAT`
#:   itself, which is how FRE-1500's nested ``MappingProxyType`` shipped —
#:   probe the payload production sends, not one that resembles it.
#: - ``ANTHROPIC_ADAPTIVE`` / ``ANTHROPIC_BUDGET`` — ``False`` until probed.
#:   Anthropic's structured outputs use ``output_config.format``, and whether
#:   litellm translates ``response_format`` for that dialect is not known.
#: - ``SCALEWAY`` — ``False`` until probed (FRE-1680). Scaleway documents
#:   ``response_format`` as supported, but not with ``tools`` and ``tool_choice="none"``.
#:
#: A ``False`` dialect gets the prose landing (``report = None``,
#: ``report_schema = None``) with a WARNING naming the provider.
LANDING_ACCEPTS_JSON_SCHEMA: Mapping[Dialect, bool] = {
    Dialect.LLAMACPP_QWEN: True,
    Dialect.LLAMACPP_QWEN4: True,  # FRE-1804: inherited from llamacpp_qwen, not re-measured
    Dialect.LLAMACPP_NEMOCHONK: False,  # FRE-1909: not probed; the prose landing until it is
    # FRE-2020: not probed. The Glimmer template writes a `response_format` schema into the system
    # block, ahead of the history, so a schema landing would prefill the whole turn again.
    Dialect.SPLASH_GLIMMER: False,
    Dialect.OVH_QWEN: True,
    Dialect.OPENAI_GPT5: True,
    Dialect.ANTHROPIC_ADAPTIVE: False,
    Dialect.ANTHROPIC_BUDGET: False,
    Dialect.SCALEWAY: False,
    # FRE-2047: a toy schema with `strict` beside `tools` and `tool_choice: "none"` returned valid
    # JSON on all three models, but the worker report schema was not tried. The prose landing
    # until it is.
    Dialect.NEXTBIT: False,
}


def landing_accepts_json_schema(dialect: Dialect | None) -> bool:
    """Whether this dialect's report-writing landing call accepts a schema (ADR-0150 D1).

    Args:
        dialect: The resolved dialect of the model being dispatched to, or
            ``None`` when the deployment is not catalog-backed.

    Returns:
        ``True`` when the dialect declares support. An unresolved dialect
        returns ``False`` and logs ``landing_dialect_unresolved`` at WARNING —
        the opposite direction from :func:`synthesis_retains_tools`, because
        sending a schema-shaped request to an unknown dialect risks a hard
        provider rejection, while dropping the array on a provider that would
        have tolerated it only costs a cache miss.
    """
    if dialect is None:
        logger.warning(
            "landing_dialect_unresolved",
            accepts=False,
            reason="no dialect resolved for this deployment; the landing reports as text",
        )
        return False
    return LANDING_ACCEPTS_JSON_SCHEMA[dialect]


#: Whether a dialect's provider renders a ``response_format`` schema into the prompt
#: ahead of the history (FRE-1639), so a landing call that carries one misses the
#: prompt cache its rounds built.
#:
#: - ``OPENAI_GPT5`` — ``True``, measured 2026-10-21 on ``gpt-6.1-sol`` over the guarded
#:   Responses route (``response_format`` becomes ``text.format``). Same history, same
#:   tools: rounds 10,518 input / 10,515 cached; ``tool_choice="none"`` alone 10,443
#:   cached; ``response_format`` + ``tool_choice="none"`` 10,819 input (+301) / **0**
#:   cached; the same call repeated 10,744 cached. Each helper's history is its own, so
#:   every landing is a first call and misses. ``tool_choice``, ``max_tokens`` and an
#:   appended message did not break the cache.
#: - ``LLAMACPP_QWEN`` / ``OVH_QWEN`` — ``False`` by construction, not probed: the schema
#:   becomes a sampling grammar and the prompt tokens do not change.
#: - ``ANTHROPIC_ADAPTIVE`` / ``ANTHROPIC_BUDGET`` / ``SCALEWAY`` — ``False``: they take
#:   the prose landing (:data:`LANDING_ACCEPTS_JSON_SCHEMA`), so no schema is sent.
#:
#: A ``True`` dialect sends the schema as text in a trailing user message instead, and
#: the landing's reply is scored by the same parse and validate backstop.
LANDING_SCHEMA_BREAKS_PREFIX_CACHE: Mapping[Dialect, bool] = {
    Dialect.LLAMACPP_QWEN: False,
    Dialect.LLAMACPP_QWEN4: False,  # FRE-1804: inherited from llamacpp_qwen, not re-measured
    Dialect.LLAMACPP_NEMOCHONK: False,  # FRE-1909: the prose landing, so no schema is sent
    Dialect.SPLASH_GLIMMER: False,  # FRE-2020: the prose landing, so no schema is sent
    Dialect.OVH_QWEN: False,
    Dialect.OPENAI_GPT5: True,
    Dialect.ANTHROPIC_ADAPTIVE: False,
    Dialect.ANTHROPIC_BUDGET: False,
    Dialect.SCALEWAY: False,
    Dialect.NEXTBIT: False,  # FRE-2047: the prose landing, so no schema is sent
}


def landing_schema_breaks_prefix_cache(dialect: Dialect | None) -> bool:
    """Whether a ``response_format`` on the landing call loses the rounds' prompt cache.

    Args:
        dialect: The resolved dialect of the model being dispatched to, or ``None``
            when the deployment is not catalog-backed.

    Returns:
        ``True`` when the provider renders the schema into the prompt prefix. An
        unresolved dialect returns ``False``: it already takes the prose landing
        (:func:`landing_accepts_json_schema`), so no schema is sent.
    """
    if dialect is None:
        return False
    return LANDING_SCHEMA_BREAKS_PREFIX_CACHE[dialect]


def dialect_accepts(dialect: Dialect, param: str) -> bool:
    """Whether a **call-site** parameter name is in this dialect's vocabulary (ADR-0145 D2/D3a).

    :data:`DIALECT_FIELDS` names the *configuration* fields a mode may set. One
    of them is spelled differently at the call site: ``anthropic_adaptive``
    declares ``effort`` in the catalog and takes ``reasoning_effort`` as the
    kwarg, because litellm's transformation is the wire there and
    ``reasoning_effort`` is the kwarg it transforms. The alias is one-way on
    purpose — ``anthropic_budget``'s lever is ``budget_tokens``, so a call site
    passing ``reasoning_effort`` to Haiku is rejected rather than quietly
    routed through litellm's legacy budget mapping, which also rewrites
    ``max_tokens`` (FRE-1430 F5).

    This answers **field membership only**. Two dialects carry rules that
    relate two fields to each other — ``openai_gpt5`` accepts temperature and
    top_p only at effort ``none``, and ``anthropic_budget`` takes temperature
    XOR top_p. Both are enforced on the declarative side by
    :meth:`ModelConfig._llm_deployments_declare_valid_modes`, and a combination
    assembled at a call site is refused by the provider itself, which is the
    outcome ``drop_params: off`` exists to preserve.

    Args:
        dialect: The resolved dialect of the model being dispatched to.
        param: The call-site keyword name (e.g. ``"temperature"``).

    Returns:
        ``True`` when the dialect accepts that parameter.
    """
    accepted = DIALECT_FIELDS[dialect]
    if param == "reasoning_effort":
        return "reasoning_effort" in accepted or "effort" in accepted
    return param in accepted


class ModelKind(str, Enum):
    """What a deployment *is* (ADR-0121 Layer 2).

    The typing hole this closes: before ADR-0121 nothing said whether a catalog
    entry was a chat model, an embedding model, or a reranker, so nothing
    structurally prevented the ``embedding`` role binding to a chat model.
    Half of the authorization rule in ADR-0121 §6 — ``kind`` compatibility is
    intrinsic to the model; ``open`` is policy on the role; both are required.
    """

    LLM = "llm"
    EMBEDDING = "embedding"
    RERANKER = "reranker"
    #: A decision judge: it answers only ``POST /v1/systemone`` (FRE-2011). It is no chat model, so no chat
    #: role binds it and no picker offers it. The facts check names it by key.
    DECISION = "decision"


#: Which deployment kinds each role may legally bind to (ADR-0121 §6, AC-2).
#: A role absent from this map accepts LLM only — the fail-closed default, so a
#: role added later cannot silently accept an arbitrary kind.
ROLE_KIND_REQUIREMENTS: dict[str, ModelKind] = {
    "embedding": ModelKind.EMBEDDING,
    "reranker": ModelKind.RERANKER,
    "reranker_fallback": ModelKind.RERANKER,
}


def required_kind_for_role(role: str) -> ModelKind:
    """Return the deployment kind a role may legally bind to (ADR-0121 §6, AC-2).

    Single source of the role→kind rule shared by config-load binding validation
    (:meth:`ModelConfig._bindings_are_valid_and_kind_compatible`) and the runtime
    selection guardrail (``config.model_loader.is_selectable_binding``). A role
    absent from :data:`ROLE_KIND_REQUIREMENTS` requires ``LLM`` — the fail-closed
    default, so a role added later cannot silently accept an arbitrary kind.

    Args:
        role: The role name.

    Returns:
        The required :class:`ModelKind` for the role.
    """
    return ROLE_KIND_REQUIREMENTS.get(role, ModelKind.LLM)


#: The inference servers that a local provider can name (FRE-1972). One provider entry is one
#: backend, so one server answers it. Add a name here when a new server joins the Mac.
InferenceServer = Literal["llama.cpp", "splash"]


class ProviderDefinition(BaseModel):
    """A backend we talk to — one entry per provider, not per model (ADR-0121 Layer 1).

    Owns endpoint, authentication, placement, and total concurrency capacity.
    Before ADR-0121 there was no provider entity at all: ``endpoint`` was
    copy-pasted onto 5 of 12 model entries and the provider was reconstructed at
    runtime by parsing the URL.

    Attributes:
        base_url: Base URL for this provider's OpenAI-compatible API. ``None``
            for providers dispatched through a vendor SDK (Anthropic, OpenAI),
            which carry their own endpoints.
        auth_env: Name of the ``AppConfig`` field holding this provider's
            credential. ``None`` means no authentication (the local SLM tunnel,
            which is gated by Cloudflare Access headers rather than a key).
        placement: Where this provider runs — drives concurrency control.
        max_concurrency: Total in-flight requests permitted across **all** of
            this provider's deployments. The laptop-contention ceiling lives
            here rather than being frozen into a role binding.
        summary: One line describing the provider, for the config read API.
        server: The inference server that answers this local provider (FRE-1972), as
            configured. ``None`` for a cloud provider. Every model call records it as
            ``inference_server``. It is configuration: the version that the server itself
            reported is the separate field ``system_fingerprint``, and the one never fills the other.
    """

    model_config = ConfigDict(frozen=True)

    def has_credential(self, settings: object) -> bool:
        """Return whether the credential that this provider needs is configured (FRE-2048).

        The one test of "can this cloud provider be called": a provider with no ``auth_env``
        needs none, and any other needs a non-empty value in that ``AppConfig`` field. It
        reads configuration only and makes no network call. The provider-health check, the
        synchronous provider predicate and the hosted fallback all ask it.

        Args:
            settings: The ``AppConfig`` (or any object that holds the field named by ``auth_env``).

        Returns:
            ``True`` when no credential is needed or the named field holds a value.
        """
        return self.auth_env is None or bool(getattr(settings, self.auth_env, None))

    base_url: str | None = Field(None, description="Base URL; None for SDK-dispatched providers")
    auth_env: str | None = Field(None, description="AppConfig field holding the credential")
    placement: Placement = Field(..., description="local | cloud")
    max_concurrency: int = Field(..., ge=1, description="Total in-flight cap across deployments")
    summary: str = Field("", description="One-line description for the config read API")
    server: InferenceServer | None = Field(
        None, description="Inference server of a local provider: llama.cpp | splash (FRE-1972)"
    )
    dialect: Dialect | None = Field(
        None,
        description=(
            "Default wire vocabulary for this provider's kind=llm models "
            "(ADR-0145 D3a). None where every model on the provider must "
            "override — 'anthropic' has two chat models on two different "
            "dialects (FRE-1430 F6) and declares neither as default. "
            "Meaningless for a provider that only serves embedding/reranker "
            "deployments."
        ),
    )


#: Sentinel ``deployment`` value meaning "the session's primary deployment,
#: whatever the session picked" (ADR-0145 D1). Not a deployment key — every
#: reader of a binding's ``deployment`` field must resolve it via
#: :func:`personal_agent.config.model_loader.resolve_inherited_deployment`
#: rather than treating it as a literal catalog key.
INHERIT_DEPLOYMENT: Literal["inherit"] = "inherit"


class RoleBinding(BaseModel):
    """Which deployment a role uses, plus its per-use parameters (ADR-0121 Layer 3).

    Decoding parameters and effort live here, not on the deployment, because
    they are per-*use*. This is what dissolves the ``primary``/``sub_agent``
    duplication: they stop being two "models" and become two bindings of one
    model at different effort — which is what they always were.

    ADR-0145 D2 sorts this binding's fields by what kind of fact they are, not
    by whether a resolved key happens to match ``deployment``: ``max_tokens``
    and ``default_timeout`` are the role's **budget** and always apply, on any
    resolved deployment — a worker's 90s and 2048 tokens describe the job, not
    the model. ``mode`` names a **mode intent** — resolved against whichever
    deployment the role actually lands on, never carried as raw sampler values.
    A **sampler** (temperature, top_p, ...) has no field here at all: it lives
    only inside a mode on the model (:class:`ModeSpec`), because a value tuned
    for one model's dialect is not valid on another's.

    Attributes:
        deployment: Key into the deployment catalog, or the ``INHERIT_DEPLOYMENT``
            sentinel (ADR-0145 D1), meaning "the session's primary deployment".
            A literal key is validated to exist and to be ``kind``-compatible
            with this role at config load (AC-2); the sentinel is validated by
            resolving it against the ``primary`` binding instead.
        open: Whether a user may select this role's model. ``False`` (the
            default) means pinned — the fail-closed half of ADR-0121 §6's
            guardrail, so a role added later is never selectable by omission.
        max_tokens: Per-use output cap. Budget — always applies, on any
            resolved deployment (ADR-0145 D2).
        mode: Named mode this role asks for. Resolved against whichever
            deployment the role lands on: that deployment's own mode of this
            name if it declares one, else its ``default_mode`` with a log
            (ADR-0145 D2). ``None`` leaves the resolved deployment's own
            ``default_mode`` untouched.
        default_timeout: Per-use request timeout. Budget — always applies, on
            any resolved deployment (ADR-0145 D2).
        priority: Scheduling rank for the re-homed inference concurrency
            controller (ADR-0145 D7). Not a count — a fixed slot count on a
            role cannot be right across providers (the local box serves 3
            slots, a cloud provider 25-50), so ``max_concurrency`` stays on
            the provider/model. Defaults to ``USER_FACING`` — the role's own
            rank, unrelated to whichever deployment it resolves to.
        fallback: Whether this role may be served by the ``fallback`` entry of a local
            deployment while the local model server is down (FRE-2048). ``False`` (the
            default) keeps the role on its local deployment whatever the health state says:
            a role reads private text, and the owner opens each role on its own.
    """

    model_config = ConfigDict(frozen=True)

    deployment: str = Field(
        ...,
        description=(
            "Deployment catalog key this role binds to, or the 'inherit' "
            "sentinel — INHERIT_DEPLOYMENT (ADR-0145 D1)"
        ),
    )
    open: bool = Field(False, description="User-selectable? Pinned by default (fail closed)")
    max_tokens: int | None = Field(None, ge=1, description="Per-use output cap override")
    mode: str | None = Field(None, description="Named mode this role asks for (ADR-0145 D2)")
    default_timeout: int | None = Field(None, ge=1, description="Per-use timeout override")
    priority: InferencePriority = Field(
        InferencePriority.USER_FACING,
        description="Inference concurrency scheduling rank for this role (ADR-0145 D7)",
    )
    fallback: bool = Field(
        False,
        description="May a hosted fallback serve this role while the local server is down (FRE-2048)",
    )

    @field_validator("priority", mode="before")
    @classmethod
    def _priority_by_name(cls, value: object) -> object:
        """Accept an ``InferencePriority`` member's name as a YAML string.

        Pydantic v2 validates an ``IntEnum`` field by VALUE, not NAME, so a bare
        ``priority: ELEVATED`` in YAML fails validation (``0, 1, 2, 3 or 4``)
        without this — the enum's members carry integer values, not the
        human-readable names ADR-0145 D7 and this file's YAML comments use.
        """
        if isinstance(value, str):
            try:
                return InferencePriority[value]
            except KeyError as exc:
                allowed = [member.name for member in InferencePriority]
                raise ValueError(
                    f"unknown InferencePriority name {value!r}; must be one of {allowed}"
                ) from exc
        return value


class ModelDefinition(BaseModel):
    """Configuration for a single model.

    Applies to both local models (LM Studio, vLLM, Ollama) and cloud models
    (Anthropic Claude, OpenAI). Cloud-specific fields (provider, max_tokens) are
    optional and ignored for local models; local-specific fields (quantization,
    endpoint) are optional and ignored for cloud models (ADR-0031).

    Attributes:
        id: Model identifier. For local models this is the LM Studio slug
            (e.g., "qwen3.5-35b-a3b"). For cloud models this is the provider's
            model name (e.g., "claude-sonnet-4-5-20250514", "o4-mini").
        provider: Cloud provider name. "anthropic", "openai", etc. None means a
            local model — both dispatch through LiteLLMClient (ADR-0141 D1).
        max_tokens: Maximum output tokens for this model. Primarily useful for
            cloud models where output length is billed per token. None means
            provider default for cloud; omit-means-unbounded for local
            placement (ADR-0141 D5).
        endpoint: Optional base URL override for this model. If None, uses
            settings.slm_base_url. Not used for cloud models (they use provider SDK).
        context_length: Maximum context length for this model.
        quantization: Quantization level (e.g., "8bit", "4bit", "5bit"). None for
            cloud models where quantization is managed by the provider.
        max_concurrency: Maximum concurrent requests for this model.
        default_timeout: Default timeout in seconds for requests to this model.
        max_timeout: Ceiling on the timeout a role resolves to on this model
            (FRE-1700). :func:`~personal_agent.config.model_loader.resolve_role_target`
            lowers a role binding's budget to it. ``default_timeout`` must not exceed it.
        dialect: Override of the provider's default wire vocabulary (ADR-0145
            D3a). Required when the provider declares none, or when this model
            disagrees with its provider's default (the Anthropic case).
        reasoning_effort_domain: Optional per-model narrowing of the dialect's
            ``reasoning_effort`` domain (FRE-1625). Without ``'none'`` on
            ``openai_gpt5``, no mode may set ``temperature`` or ``top_p``.
        modes: Named sampler/thinking presets, written in this model's dialect
            vocabulary (ADR-0145 D3a). The only declarative home for samplers
            and thinking — there is no top-level fallback. Required, with at
            least one entry, for every ``kind: llm`` deployment; validated
            against the resolved dialect's accepted fields
            (:data:`DIALECT_FIELDS`) at catalog load.
        default_mode: Which entry in ``modes`` a caller gets when it does not
            name one. Must be a key of ``modes``.
        supports_function_calling: Whether model/backend supports OpenAI-style function calling.
            If False, tools are not passed to the model. Defaults to True.
        supports_vision: Whether this model/deployment accepts image content blocks
            (ADR-0101 §5). A deployment property, not inferred — set explicitly per
            model definition. Defaults to False.
        supports_pdf_document: Whether this model/deployment accepts a provider-side
            native PDF document block (ADR-0102 §3). A deployment property, not
            inferred — set explicitly per model definition. Composes with
            supports_vision: a model may be vision-capable (rasterized image blocks)
            without being PDF-document-capable (the local SLM case), and vice versa.
            Defaults to False.
        fallback: Deployment key of the hosted entry that answers in place of this local
            entry while the local model server is down (FRE-2048). ``None`` declares none.
            The catalog refuses a fallback on an entry that is not local, one that names an
            unknown key or a local key, one that has a fallback of its own, and one of
            another kind.
    """

    id: str = Field(..., description="Model identifier")
    provider: str | None = Field(
        None,
        description=(
            "Provider reference — a key in the catalog's `providers:` mapping "
            "(ADR-0121 Layer 1). Placement, endpoint, auth, and the concurrency "
            "ceiling are read from that provider rather than repeated here. "
            "Legacy: before ADR-0121 this held a bare LiteLLM provider name and "
            "None meant 'local'."
        ),
    )
    kind: ModelKind = Field(
        ModelKind.LLM,
        description=(
            "What this deployment is (ADR-0121 Layer 2). Validated against the "
            "binding role's requirement at config load — the typing hole that "
            "let the embedding role bind to a chat model (AC-2)."
        ),
    )
    dimensions: int | None = Field(
        None,
        ge=1,
        description=(
            "Embedding vector width. Only meaningful for kind=embedding; the "
            "runtime truncates to settings.embedding_dimensions (Matryoshka)."
        ),
    )
    summary: str = Field(
        "",
        description=(
            "One line of intended use, for the model picker and for machine "
            "selection. DECLARED facts only (ADR-0121 §2) — observed behaviour "
            "such as latency or truncation belongs in telemetry, never here, "
            "where it silently goes stale (the FRE-880 rot this line prevents)."
        ),
    )
    status: Literal["active", "preview", "deprecated"] = Field(
        "active", description="Lifecycle status, surfaced by the picker."
    )
    max_tokens: int | None = Field(
        None,
        ge=1,
        description=(
            "Maximum output tokens. Primarily used for cloud models where output length "
            "is billed per token. None = provider default."
        ),
    )
    endpoint: str | None = Field(None, description="Optional base URL override (local models)")
    context_length: int = Field(..., ge=1, description="Maximum context length")
    quantization: str | None = Field(
        None,
        description=(
            "Quantization level (e.g., '8bit', '4bit'). "
            "None for cloud models where quantization is provider-managed."
        ),
    )
    max_concurrency: int = Field(..., ge=1, description="Maximum concurrent requests")
    min_concurrency: int = Field(
        default=1,
        ge=1,
        description=(
            "Floor for adaptive concurrency control (ADR-0033). "
            "Brainstem cannot reduce effective concurrency below this value. "
            "Must be <= max_concurrency."
        ),
    )
    default_timeout: int = Field(..., ge=1, description="Default timeout in seconds")
    max_timeout: int | None = Field(
        None,
        ge=1,
        description=(
            "Ceiling, in seconds, on the timeout any role resolves to on this deployment "
            "(FRE-1700). A role binding's budget (ADR-0145 D2) is lowered to it, never raised. "
            "None = no ceiling."
        ),
    )
    dialect: Dialect | None = Field(
        None,
        description=(
            "Override of the provider's default dialect (ADR-0145 D3a). "
            "Required when the provider declares none for this kind=llm model."
        ),
    )
    reasoning_effort_domain: (
        frozenset[Literal["none", "low", "medium", "high", "xhigh", "max"]] | None
    ) = Field(
        None,
        description=(
            "Narrows the dialect's reasoning_effort domain for this one model "
            "(FRE-1625). gpt-6.1-sol cannot turn reasoning off, so it omits "
            "'none' — and on openai_gpt5 that also refuses temperature/top_p, "
            "which are legal only at 'none'. None = the dialect's domain applies."
        ),
    )

    @field_serializer("reasoning_effort_domain", when_used="json")
    def _sorted_effort_domain(self, domain: frozenset[str] | None) -> list[str] | None:
        """Dump in a fixed order. A stored row and the live row compare as lists (FRE-1733)."""
        return sorted(domain) if domain is not None else None

    modes: dict[str, ModeSpec] = Field(
        default_factory=dict,
        description=(
            "Named sampler/thinking presets, written in this model's dialect "
            "vocabulary (ADR-0145 D3a). Required, non-empty, for every "
            "kind=llm deployment — enforced at catalog load "
            "(ModelConfig._llm_deployments_declare_valid_modes), not here, so "
            "a standalone ModelDefinition built for an unrelated test stays "
            "cheap to construct."
        ),
    )
    default_mode: str | None = Field(
        None,
        description="Key into `modes` a caller gets when it names none. Must be a member of modes.",
    )
    supports_function_calling: bool = Field(
        True,
        description=(
            "DEPRECATED — use tool_calling_strategy instead.  Kept for backward "
            "compatibility; ignored when tool_calling_strategy is set explicitly."
        ),
    )
    supports_vision: bool = Field(
        False,
        description=(
            "Whether this model/deployment accepts image content blocks (ADR-0101 §5). "
            "A deployment property, not inferred — set explicitly per model definition."
        ),
    )
    supports_pdf_document: bool = Field(
        False,
        description=(
            "Whether this model/deployment accepts a provider-side native PDF document "
            "block (ADR-0102 §3). A deployment property, not inferred — set explicitly "
            "per model definition. Composes with supports_vision (rasterized image "
            "blocks); the two flags are independent."
        ),
    )
    fallback: str | None = Field(
        None,
        description=(
            "Deployment key of the hosted entry that answers for this local entry while the "
            "local model server is down (FRE-2048). The whole entry replaces this one."
        ),
    )
    input_cost_per_token: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "USD cost per input token (ADR-0101 §8b / FRE-691). Config-owned pricing "
            "registered into litellm.model_cost at startup so cloud cost is deterministic "
            "and non-zero, independent of litellm's shipped registry. None = rely on the "
            "litellm registry (local/free models leave this unset). Image (vision) tokens "
            "are billed as ordinary input tokens on this rate."
        ),
    )
    output_cost_per_token: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "USD cost per output token (ADR-0101 §8b / FRE-691). See input_cost_per_token."
        ),
    )
    cached_input_cost_per_token: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "USD cost per input token that the vendor read from its prompt cache (FRE-2047). "
            "Registered into litellm as cache_read_input_token_cost, so a response that reports "
            "prompt_tokens_details.cached_tokens is priced at this rate for those tokens. None = "
            "litellm prices cached tokens by its own map (and at the full input rate when the map "
            "holds none). Needs input_cost_per_token and may not be above it."
        ),
    )
    input_cost_per_token_eur: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "EUR cost per input token (FRE-974, ADR-0120 T0) — for vendors that bill "
            "in EUR (OVH AI Endpoints, Scaleway). On an embedding it is converted to USD at "
            "the call site with the one rate of config/fx/eur_usd.yaml; it is never registered "
            "into litellm's pricing registry, since embedding calls never go through "
            "litellm.completion_cost(). On a chat model (FRE-1927) the catalog derives "
            "input_cost_per_token from it at load, so write one of the two, not both."
        ),
    )
    output_cost_per_token_eur: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "EUR cost per output token, for a chat model that its vendor bills in EUR "
            "(FRE-1927). The catalog derives output_cost_per_token from it at load. See "
            "input_cost_per_token_eur."
        ),
    )
    tool_calling_strategy: ToolCallingStrategy | None = Field(
        default=None,
        description=(
            "How to present tools to this model.  'native' = OpenAI tools array, "
            "'prompt' = inject tools into the system prompt as text, "
            "'disabled' = no tool calling.  When None the strategy is derived "
            "from supports_function_calling for backward compatibility."
        ),
    )
    parallel_tool_calls: bool = Field(
        default=True,
        description=(
            "Include parallel_tool_calls=True in the chat completions payload, "
            "allowing the model to emit multiple tool calls in a single response turn. "
            "Only active when tool_calling_strategy=NATIVE. Requires llama.cpp >= build "
            "with QwenLM/#1831 Qwen3.x template fixes (FRE-232). "
            "Set False for models whose chat template does not handle parallel calls."
        ),
    )

    @model_validator(mode="after")
    def _derive_usd_prices_from_eur(self) -> "ModelDefinition":
        """Fill the USD price of a chat model from its EUR price (FRE-1927).

        The rate is the one of ``config/fx/eur_usd.yaml``. An embedding or reranker keeps its EUR
        price as it is. A USD price that disagrees with the EUR price is refused, so the file cannot
        carry a second rate.

        Returns:
            This definition, with ``input_cost_per_token`` and ``output_cost_per_token`` filled in.

        Raises:
            ValueError: If both prices of one direction are set and disagree.
        """
        if self.kind is not ModelKind.LLM:
            return self
        from personal_agent.config.fx import eur_usd_rate  # noqa: PLC0415 — import cycle

        for eur_field, usd_field in (
            ("input_cost_per_token_eur", "input_cost_per_token"),
            ("output_cost_per_token_eur", "output_cost_per_token"),
        ):
            eur: float | None = getattr(self, eur_field)
            if eur is None:
                continue
            usd = float(Decimal(str(eur)) * eur_usd_rate())
            given: float | None = getattr(self, usd_field)
            if given is not None and not math.isclose(given, usd, rel_tol=1e-9):
                raise ValueError(
                    f"{usd_field} {given} disagrees with {eur_field} {eur} at the one rate of "
                    f"config/fx/eur_usd.yaml ({usd}); write the EUR price only"
                )
            setattr(self, usd_field, usd)
        return self

    @model_validator(mode="after")
    def _cached_price_is_not_above_the_input_price(self) -> "ModelDefinition":
        """A cached input price needs the input price and may not be above it (FRE-2047).

        Returns:
            This definition, unchanged.

        Raises:
            ValueError: If the cached price is set without an input price, or is above it.
        """
        if self.cached_input_cost_per_token is None:
            return self
        if self.input_cost_per_token is None:
            raise ValueError("cached_input_cost_per_token needs input_cost_per_token")
        if self.cached_input_cost_per_token > self.input_cost_per_token:
            raise ValueError(
                f"cached_input_cost_per_token {self.cached_input_cost_per_token} is above "
                f"input_cost_per_token {self.input_cost_per_token}"
            )
        return self

    @model_validator(mode="after")
    def _modes_and_default_mode_consistent(self) -> "ModelDefinition":
        """A declared default_mode must name a declared mode (ADR-0145 D3a AC-3).

        Deliberately does not require kind=llm to declare modes at all — that
        stronger rule needs the provider (for dialect resolution) and lives on
        :class:`ModelConfig` instead, so a standalone ``ModelDefinition()``
        built for an unrelated test does not need a modes: block it never uses.
        """
        if self.default_mode is not None and self.default_mode not in self.modes:
            raise ValueError(
                f"default_mode {self.default_mode!r} is not a key of modes "
                f"{sorted(self.modes)} — a caller asking for the default would "
                "get nothing to resolve."
            )
        if self.modes and self.default_mode is None:
            raise ValueError(
                f"modes {sorted(self.modes)} declared with no default_mode — "
                "a caller asking for the default cannot be resolved arbitrarily."
            )
        return self

    @model_validator(mode="after")
    def _default_timeout_within_max_timeout(self) -> "ModelDefinition":
        """A deployment's own ``default_timeout`` must not exceed its ``max_timeout`` (FRE-1700).

        ``resolve_role_target`` clamps only the timeout that a role binding sets. A default
        above the ceiling would reach the wire through a path that skips the binding, so the
        catalog refuses it at load.
        """
        if self.max_timeout is not None and self.default_timeout > self.max_timeout:
            raise ValueError(
                f"default_timeout {self.default_timeout} exceeds max_timeout "
                f"{self.max_timeout} — the deployment's own default would break its own ceiling."
            )
        return self

    def resolve_mode(self, name: str | None = None) -> ModeSpec:
        """Return the named mode's spec, or the default mode's when name is None.

        Args:
            name: A key of :attr:`modes`, or ``None`` for :attr:`default_mode`.

        Returns:
            The resolved :class:`ModeSpec`.

        Raises:
            ValueError: ``name`` (or the model's ``default_mode``) is not a
                declared mode. Unreachable for a deployment loaded through
                :class:`ModelConfig`, which requires every kind=llm entry to
                declare modes and a matching default_mode.
        """
        key = name if name is not None else self.default_mode
        if key is None or key not in self.modes:
            raise ValueError(
                f"{key!r} is not a declared mode on {self.id!r}; known modes: {sorted(self.modes)}"
            )
        return self.modes[key]

    def resolve_dialect(self, provider_def: "ProviderDefinition | None") -> Dialect | None:
        """Return this model's wire vocabulary: its own override, else its provider's.

        The single source of the resolution rule, shared by catalog load
        (:meth:`ModelConfig._llm_deployments_declare_valid_modes`) and the
        dispatch path (``LiteLLMClient``), so the vocabulary the loader
        validates against and the one the client builds from cannot drift.

        Args:
            provider_def: The model's provider entry, or ``None`` when the
                provider is not declared in the catalog.

        Returns:
            The resolved :class:`Dialect`, or ``None`` when neither the model
            nor its provider declares one. ``None`` is unreachable for a
            ``kind: llm`` deployment loaded through :class:`ModelConfig`, which
            refuses to load one; it is reachable for a definition constructed
            outside the catalog.
        """
        if self.dialect is not None:
            return self.dialect
        return provider_def.dialect if provider_def is not None else None

    @model_validator(mode="after")
    def _min_max_concurrency(self) -> "ModelDefinition":
        """Ensure min_concurrency does not exceed max_concurrency."""
        if self.min_concurrency > self.max_concurrency:
            raise ValueError(
                f"min_concurrency ({self.min_concurrency}) must be <= "
                f"max_concurrency ({self.max_concurrency})"
            )
        return self

    @model_validator(mode="after")
    def _derive_tool_calling_strategy(self) -> "ModelDefinition":
        """Derive tool_calling_strategy from supports_function_calling when not set."""
        if self.tool_calling_strategy is None:
            self.tool_calling_strategy = (
                ToolCallingStrategy.NATIVE
                if self.supports_function_calling
                else ToolCallingStrategy.DISABLED
            )
        return self

    @property
    def derived_price_fields(self) -> frozenset[str]:
        """Return the USD price fields that follow a EUR price at the one rate (FRE-1927).

        The settings menu does not offer these for an edit. It offers the EUR price.
        """
        if self.kind is not ModelKind.LLM:
            return frozenset()
        return frozenset(
            usd
            for eur, usd in (
                ("input_cost_per_token_eur", "input_cost_per_token"),
                ("output_cost_per_token_eur", "output_cost_per_token"),
            )
            if getattr(self, eur) is not None
        )

    @property
    def effective_tool_strategy(self) -> ToolCallingStrategy:
        """Return the resolved tool calling strategy (never None)."""
        if self.tool_calling_strategy is not None:
            return self.tool_calling_strategy
        return (
            ToolCallingStrategy.NATIVE
            if self.supports_function_calling
            else ToolCallingStrategy.DISABLED
        )


class ModelConfig(BaseModel):
    """Complete model configuration.

    This represents the structure of config/models.yaml after loading and validation.
    All model identity and call parameters live here (ADR-0031). Only secrets (API keys)
    and operational controls (budgets, feature flags) belong in settings.py / .env.

    Cognitive-pipeline role assignment (entity extraction, Captain's Log, insights,
    compressor, embedding, reranker) lives ONLY in config/model_roles.yaml (ADR-0099
    D1 stage 2, FRE-650) — resolved via
    :func:`personal_agent.config.model_loader.resolve_role_model_key`, not a field
    on this model. There is no fallback: an absent matrix or undeclared role raises.

    Attributes:
        providers: Layer 1 — the backends, keyed by provider name.
        models: Layer 2 — the deployment catalog, keyed by a stable alias naming
            the **model**, never the role. Two deployments of the same weights
            are separate entries: they are separately servable, separately
            sized, and separately available (the two-qwen case).
        roles: Layer 3 — role bindings. Which deployment each role uses, plus
            its per-use parameters.
    """

    providers: dict[str, ProviderDefinition] = Field(
        default_factory=dict, description="Layer 1 — backends by provider name"
    )
    models: dict[str, ModelDefinition] = Field(..., description="Layer 2 — deployment catalog")
    roles: dict[str, RoleBinding] = Field(
        default_factory=dict, description="Layer 3 — role bindings"
    )

    @model_validator(mode="after")
    def _deployments_reference_known_providers(self) -> "ModelConfig":
        """Every deployment must reference a known provider (ADR-0121 §8 replacement check).

        FRE-916 phase 2 tightened this from "no DANGLING provider reference" to
        "provider REQUIRED". Phase 1 introduced the layers additively and allowed
        a providerless deployment as a not-yet-migrated legacy entry; every entry
        now declares a provider, so the laxity has outlived its purpose and is a
        live fail-open. A deployment with no provider has no declared placement,
        and :meth:`placement_of` would default it to ``LOCAL`` — routing a
        would-be cloud model to the local client and silently skipping the
        paid-attachment cost gate (caught in code review). Requiring the provider
        makes that state unrepresentable rather than merely improbable.
        """
        if not self.providers:
            return self
        for key, definition in self.models.items():
            if definition.provider is None:
                raise ValueError(
                    f"deployment {key!r} declares no provider; every deployment must "
                    f"reference one of {sorted(self.providers)} (ADR-0121 — placement is a "
                    "provider fact, and a providerless deployment fails open to LOCAL)"
                )
            if definition.provider not in self.providers:
                raise ValueError(
                    f"deployment {key!r} references unknown provider "
                    f"{definition.provider!r}; known providers: {sorted(self.providers)}"
                )
        return self

    @model_validator(mode="after")
    def _fallbacks_are_valid(self) -> "ModelConfig":
        """A ``fallback`` names a known, hosted, plain entry of the same kind (FRE-2048).

        Skipped for a providerless config, as :meth:`_deployments_reference_known_providers`
        is: without providers no entry has a placement to judge. The refusals: an entry that
        is not local carries a fallback, the key is unknown, the target is local, the target
        has a fallback of its own (no chain), or the two entries are of different kinds.
        """
        if not self.providers:
            return self
        for key, definition in self.models.items():
            target_key = definition.fallback
            if target_key is None:
                continue
            if self.placement_of(key) is not Placement.LOCAL:
                raise ValueError(
                    f"deployment {key!r} declares a fallback but is not local; only a "
                    "local entry falls back (FRE-2048)"
                )
            target = self.models.get(target_key)
            if target is None:
                raise ValueError(
                    f"deployment {key!r} names fallback {target_key!r}, which is not "
                    f"defined under models: (FRE-2048)"
                )
            if self.placement_of(target_key) is Placement.LOCAL:
                raise ValueError(
                    f"deployment {key!r} names fallback {target_key!r}, which is local; "
                    "a fallback must be hosted (FRE-2048)"
                )
            if target.fallback is not None:
                raise ValueError(
                    f"deployment {key!r} names fallback {target_key!r}, which has a fallback "
                    "of its own; a fallback does not chain (FRE-2048)"
                )
            if target.kind is not definition.kind or definition.kind is not ModelKind.LLM:
                raise ValueError(
                    f"deployment {key!r} (kind {definition.kind.value!r}) names fallback "
                    f"{target_key!r} (kind {target.kind.value!r}); both must be kind 'llm' "
                    "(FRE-2048)"
                )
        return self

    @model_validator(mode="after")
    def _llm_deployments_declare_valid_modes(self) -> "ModelConfig":
        """Every kind=llm deployment declares modes, in its dialect's vocabulary (ADR-0145 D3a).

        Skipped for a providerless/partial config (mirrors
        :meth:`_deployments_reference_known_providers`'s own guard) so a
        standalone ``ModelConfig`` built for an unrelated test does not need a
        dialect it never exercises. For a config that DOES declare providers,
        every kind=llm entry must resolve a dialect (its own override, or its
        provider's default) and declare at least one mode, each validated
        against that dialect's accepted fields and value domains.
        """
        if not self.providers:
            return self
        for key, definition in self.models.items():
            if definition.kind is not ModelKind.LLM:
                continue
            if not definition.modes or definition.default_mode is None:
                raise ValueError(
                    f"deployment {key!r} is kind=llm and must declare modes: with "
                    "at least one entry and a default_mode naming it (ADR-0145 D3a)"
                )
            provider_def = self.providers.get(definition.provider or "")
            dialect = definition.resolve_dialect(provider_def)
            if dialect is None:
                raise ValueError(
                    f"deployment {key!r} has no dialect — declare one on the model "
                    f"or on provider {definition.provider!r} (ADR-0145 D3a)"
                )
            accepted = DIALECT_FIELDS[dialect]
            domains = DIALECT_VALUE_DOMAINS.get(dialect, {})
            model_domain = definition.reasoning_effort_domain
            if model_domain is not None:
                # FRE-1625: a per-model domain may only narrow the dialect's.
                dialect_domain = domains.get("reasoning_effort")
                if "reasoning_effort" not in accepted or (
                    dialect_domain is not None and not model_domain <= dialect_domain
                ):
                    raise ValueError(
                        f"deployment {key!r} declares reasoning_effort_domain "
                        f"{sorted(model_domain)}, which does not narrow dialect "
                        f"{dialect.value!r}'s reasoning_effort domain (FRE-1625)"
                    )
                domains = {**domains, "reasoning_effort": model_domain}
            for mode_name, spec in definition.modes.items():
                where = f"deployment {key!r} mode {mode_name!r} (dialect {dialect.value!r})"
                set_fields = spec.model_dump(exclude_none=True)
                for field_name, value in set_fields.items():
                    if field_name not in accepted:
                        raise ValueError(
                            f"{where} sets {field_name!r}, which {dialect.value!r} does not "
                            f"accept; accepted fields: {sorted(accepted)} (ADR-0145 D3a, "
                            "FRE-1430 F1)"
                        )
                    domain = domains.get(field_name)
                    if domain is not None and value not in domain:
                        raise ValueError(
                            f"{where} sets {field_name}={value!r}, outside "
                            f"{dialect.value!r}'s domain {sorted(domain)} (ADR-0145 D3a, "
                            "FRE-1430 F3)"
                        )
                if dialect is Dialect.LLAMACPP_QWEN4:
                    # FRE-1804: the template answers HTTP 500 for thinking on without an
                    # effort, and for thinking off with one. Both are unrepresentable here.
                    if spec.enable_thinking is None:
                        raise ValueError(
                            f"{where} must set enable_thinking: the Qwen4 template was "
                            "measured only with an explicit value (FRE-1804)"
                        )
                    if spec.enable_thinking and spec.reasoning_effort is None:
                        raise ValueError(
                            f"{where} turns thinking on without a reasoning_effort; the Qwen4 "
                            f"template needs one of {sorted(QWEN4_TEMPLATE_EFFORTS)} (FRE-1804)"
                        )
                    if not spec.enable_thinking and spec.reasoning_effort is not None:
                        raise ValueError(
                            f"{where} turns thinking off and sets reasoning_effort="
                            f"{spec.reasoning_effort!r}; the Qwen4 template answers HTTP 500. "
                            "A thinking-off mode sends no effort (FRE-1804)"
                        )
                if dialect is Dialect.LLAMACPP_NEMOCHONK and spec.reasoning_effort is None:
                    # FRE-1909: the only control of this model. A mode without it would send an
                    # empty block, and the model would run at the server default, unnamed.
                    raise ValueError(
                        f"{where} must set reasoning_effort: it is the only control of this "
                        "dialect and it has no off form (FRE-1909)"
                    )
                if dialect is Dialect.SPLASH_GLIMMER and spec.reasoning_effort is None:
                    # FRE-2020: the effort is the only control of this dialect. A mode without it
                    # would send none, and Splash would run the template default (xhigh), unnamed.
                    raise ValueError(
                        f"{where} must set reasoning_effort: without it the Glimmer template "
                        "runs at its own default, xhigh, which was not measured (FRE-2020)"
                    )
                if (
                    dialect is Dialect.OPENAI_GPT5
                    and spec.reasoning_effort not in (None, "none")
                    and (spec.temperature is not None or spec.top_p is not None)
                ):
                    raise ValueError(
                        f"{where} sets temperature/top_p alongside "
                        f"reasoning_effort={spec.reasoning_effort!r} — openai_gpt5 accepts "
                        "temperature and top_p only at effort 'none' (FRE-1430 F1, F5)"
                    )
                if (
                    dialect is Dialect.OPENAI_GPT5
                    and model_domain is not None
                    and "none" not in model_domain
                    and (spec.temperature is not None or spec.top_p is not None)
                ):
                    raise ValueError(
                        f"{where} sets temperature/top_p, but this model's reasoning_effort "
                        f"domain {sorted(model_domain)} has no 'none' — openai_gpt5 accepts "
                        "temperature and top_p only at effort 'none' (FRE-1625)"
                    )
                if (
                    dialect is Dialect.ANTHROPIC_BUDGET
                    and spec.temperature is not None
                    and spec.top_p is not None
                ):
                    raise ValueError(
                        f"{where} sets both temperature and top_p — anthropic_budget accepts "
                        'only one at a time (FRE-1430 F6: "temperature and top_p cannot both '
                        'be specified for this model")'
                    )
        return self

    @model_validator(mode="after")
    def _bindings_are_valid_and_kind_compatible(self) -> "ModelConfig":
        """Every role binding must resolve to an existing, kind-compatible deployment.

        This is AC-2. The dangling-reference half survives from ADR-0099's
        retired divergence guard; the kind half is new, and is what makes
        "a writer role bound to an embedding model" unrepresentable rather
        than merely unconventional.

        ADR-0145 D1 (FRE-1443 AC-5): a binding may name ``INHERIT_DEPLOYMENT``
        instead of a literal key. That is accepted only when it resolves — the
        ``primary`` binding must exist, must not itself be ``inherit``
        (inherit cannot resolve recursively), and must name a real deployment.
        An inherit binding whose primary cannot resolve is a load-time
        failure, the same as a dangling literal key.
        """
        for role, binding in self.roles.items():
            if binding.deployment == INHERIT_DEPLOYMENT:
                primary_binding = self.roles.get("primary")
                if primary_binding is None:
                    raise ValueError(
                        f"role {role!r} binds to deployment 'inherit', but no 'primary' "
                        "role binding exists to inherit from (ADR-0145 D1)"
                    )
                if primary_binding.deployment == INHERIT_DEPLOYMENT:
                    raise ValueError(
                        f"role {role!r} binds to deployment 'inherit', but 'primary' "
                        "itself binds to 'inherit' — inherit cannot resolve recursively "
                        "(ADR-0145 D1)"
                    )
                deployment_key = primary_binding.deployment
                definition = self.models.get(deployment_key)
                if definition is None:
                    raise ValueError(
                        f"role {role!r} binds to deployment 'inherit', which resolves to "
                        f"primary's deployment {deployment_key!r}, not defined under "
                        f"models:; known deployments: {sorted(self.models)} (ADR-0145 D1)"
                    )
            else:
                deployment_key = binding.deployment
                definition = self.models.get(deployment_key)
                if definition is None:
                    raise ValueError(
                        f"role {role!r} binds to deployment {deployment_key!r}, which is "
                        f"not defined under models:; known deployments: {sorted(self.models)}"
                    )
            required = required_kind_for_role(role)
            if definition.kind is not required:
                raise ValueError(
                    f"role {role!r} requires a {required.value!r} deployment but "
                    f"{deployment_key!r} is kind {definition.kind.value!r} "
                    "(ADR-0121 §6 / AC-2 — kind compatibility is not a convention)"
                )
        return self

    def placement_of(self, deployment_key: str) -> Placement:
        """Return where a deployment runs, via its provider.

        Replaces reading ``provider_type`` off the model entry: placement is a
        provider fact, declared once.

        Args:
            deployment_key: Key into ``models``.

        Returns:
            The deployment's provider placement. Defaults to
            :attr:`Placement.LOCAL` only for a deployment (or provider) absent
            from this config — a defensive fallback for a partially-constructed
            or test config, NOT a behavioural rule. It is unreachable for any
            catalog that loaded: :meth:`_deployments_reference_known_providers`
            fails config load on a providerless or dangling deployment. (It is
            *not* "pre-ADR-0121 parity": an unresolved ``provider_type`` used to
            default to cloud dispatch, the opposite direction — which is exactly
            why the providerless state had to become unrepresentable.)
        """
        definition = self.models.get(deployment_key)
        if definition is None or definition.provider is None:
            return Placement.LOCAL
        provider = self.providers.get(definition.provider)
        return Placement.LOCAL if provider is None else provider.placement
