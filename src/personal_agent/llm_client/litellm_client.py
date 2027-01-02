"""LiteLLM-backed client — the one dispatch path for every placement.

Uses litellm.acompletion() to transparently handle message/tool format
conversion across Anthropic, OpenAI, Google, Mistral, and other providers.

Since ADR-0141 D1 this also carries **local** placement, which dispatches as
litellm's OpenAI-compatible provider against the deployment's own endpoint.
That path is ``_respond_local``: no cost gate, the catalog's sampler and
thinking parameters flattened onto the top level of the wire payload, streaming
aggregation through the local response adapters, and the local error taxonomy.
It exists because the raw-httpx client it replaces sent the literal key
``extra_body`` on the wire, so five declared controls never reached the server.

Our wrapper adds: cost tracking via CostTrackerService, budget enforcement,
and telemetry (structlog). LiteLLM handles provider format conversion and retries.

Since ADR-0141 D3, every chat-completion provider dispatching through here
(``slm_local``, ``anthropic``, ``openai``, ``ovhcloud``) acquires a slot from
the process-wide :func:`~personal_agent.llm_client.concurrency.get_inference_concurrency_controller`
singleton around the actual generation call, so the catalog's declared cloud
ceilings are enforced for the first time and the local GPU ceiling / priority
tiers carry over unchanged. ``voyage``/``ovh`` (reranker/embedder) never
dispatch through here and stay out of scope, per the ADR.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import httpx
import litellm
import structlog
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.types.router import RetryPolicy
from openai import AsyncOpenAI
from opentelemetry.propagate import inject
from opentelemetry.semconv._incubating.attributes import gen_ai_attributes as gen_ai

from personal_agent.llm_client.concurrency import (
    InferencePriority,
    InferenceSlotTimeout,
    get_inference_concurrency_controller,
)
from personal_agent.llm_client.inflight import get_inflight_registry
from personal_agent.llm_client.models import (
    NEMOCHONK_EFFORTS,
    OPENAI_COMPATIBLE_PROVIDERS,
    QWEN4_TEMPLATE_EFFORTS,
    Dialect,
    ModelDefinition,
    ModeSpec,
    Placement,
    dialect_accepts,
    litellm_model_string,
)
from personal_agent.llm_client.prefix_start_record import get_prefix_start_record
from personal_agent.llm_client.prefix_warm_state import get_prefix_warm_state
from personal_agent.llm_client.prompt_identity import (
    PromptIdentity,
    derive_fallback_prompt_identity,
    derive_wire_start_hash,
)
from personal_agent.llm_client.responses_route import (
    aresponses_as_chat,
    routes_to_responses,
    to_responses_request,
)
from personal_agent.llm_client.role_failure_alerts import counts_role_outcome
from personal_agent.llm_client.session_header import session_header_value
from personal_agent.llm_client.telemetry import (
    emit_model_call_completed,
    emit_model_call_started,
)
from personal_agent.security import (
    EgressBlockedError,
    check_egress_or_raise,
    create_guarded_http_client,
    get_domain_guard,
    guard_event_hooks,
)
from personal_agent.telemetry import prompt_debug
from personal_agent.telemetry.events import MODEL_CALL_ERROR, MODEL_CALL_RETRIED
from personal_agent.telemetry.spans import model_call_span

if TYPE_CHECKING:
    from personal_agent.llm_client.models import ProviderDefinition
    from personal_agent.llm_client.types import (
        DeltaSink,
        GenerationProgress,
        LLMResponse,
        ModelRole,
        ToolCall,
    )
    from personal_agent.security import DomainGuard
    from personal_agent.telemetry.trace import TraceContext

log = structlog.get_logger(__name__)

# Suppress litellm verbose startup logging
litellm.suppress_debug_info = True

# ── Egress guard route classification (ADR-0141 D2.1/D2.2) ────────────────
# Verified against litellm 1.98.0 / openai SDK: which providers dispatch
# through which transport mechanism decides which client= shape the guard
# must be injected as. A provider in neither set fails closed in
# _build_guarded_client rather than dispatching unguarded.
#
# `slm_local` joins the OpenAI-SDK set at ADR-0141 T2: local placement
# dispatches as litellm's OpenAI-compatible provider (`openai/{model_id}`),
# so it rides the same `openai_chat_completions` handler and takes the guard
# as an AsyncOpenAI built over a guarded http_client.
#
# FRE-1680: `scaleway` joins this set. It is a JSON-declared openai_like provider
# in litellm 1.106.0, and a passed-in AsyncHTTPHandler fails there with
# "'AsyncHTTPHandler' object has no attribute 'api_key'" — it wants the SDK client.
#
# FRE-2047: `nextbit` and `nextbit_general` join it. litellm does not know them, so they dispatch
# as its OpenAI-compatible provider (`openai/<id>` with `api_base`), like `slm_local`.
_OPENAI_SDK_ROUTE_PROVIDERS = frozenset(
    {"openai", "slm_local", "scaleway", "nextbit", "nextbit_general"}
)
# ovhcloud's OVHCloudChatConfig rides litellm's generic base_llm_http_handler,
# which is AsyncHTTPHandler-based like Anthropic's own dedicated handler — not
# a third mechanism.
_ASYNC_HTTP_HANDLER_ROUTE_PROVIDERS = frozenset({"anthropic", "ovhcloud"})
# FRE-1692: providers whose litellm parameter table omits ``tools`` and ``tool_choice``
# for catalog models. litellm's JSON-declared openai_like providers (``scaleway``) take
# tool support from ``supports_function_calling`` in ``litellm.model_cost``. Pricing
# registration sets prices only, so litellm drops both parameters and raises
# ``UnsupportedParamsError`` before any request. The catalog's own
# ``supports_function_calling`` is the declaration; ``allowed_openai_params`` carries it.
_CATALOG_DECLARED_TOOL_PROVIDERS = frozenset({"scaleway"})
# FRE-1627: providers whose bridged requests take the guarded Responses route
# (responses_route.aresponses_as_chat). Only `openai` has a native litellm
# Responses config, whose handler keeps an AsyncHTTPHandler client=
# (llm_http_handler.async_response_api_handler, litellm 1.106.0; 1.114.2 unchanged, FRE-1937). A provider
# without one falls back to litellm's Responses-to-chat transformation, which
# is not verified to keep the client, so its bridged requests stay refused.
_RESPONSES_ROUTE_PROVIDERS = frozenset({"openai"})
# Layer-1 fallback for a provider with no catalog-declared base_url override
# (anthropic, openai) — host-only; DomainGuard.check_url only extracts the
# hostname, so this need not match litellm's own undocumented default URL
# byte-for-byte, and is never fed into litellm_kwargs["api_base"].
_KNOWN_DEFAULT_HOSTS: dict[str, str] = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
}

# Layer-2 client caches. Cache only what litellm never mutates in place.
# The OpenAI-SDK route caches the guarded httpx.AsyncClient (the connection
# pool) and builds a fresh AsyncOpenAI wrapper per call, because litellm
# mutates .max_retries/.organization on a passed-in AsyncOpenAI object on
# every call (openai.py::_set_dynamic_params_on_client) — sharing that
# object across concurrent calls races. AsyncHTTPHandler has no equivalent
# per-call mutation (verified against litellm 1.98.0), so it caches whole,
# and is provider-independent (carries no auth/base_url state) so anthropic
# and ovhcloud share one entry per guard. Keyed including id(guard) — not
# just provider/endpoint — so a test constructing a fresh DomainGuard per
# test never receives a stale client cached against a different guard; in
# production the guard is the process singleton, so the cache is fully
# effective there.
_guarded_httpx_clients: dict[tuple[str | None, int], httpx.AsyncClient] = {}
_guarded_async_http_handlers: dict[int, AsyncHTTPHandler] = {}


def _guarded_async_http_handler(guard: DomainGuard) -> AsyncHTTPHandler:
    """Return the cached ``AsyncHTTPHandler`` that carries ``guard``'s request hook.

    Args:
        guard: The DomainGuard to inject.

    Returns:
        One handler per guard, shared by the AsyncHTTPHandler route and the
        guarded Responses route (FRE-1627).
    """
    handler = _guarded_async_http_handlers.get(id(guard))
    if handler is None:
        handler = AsyncHTTPHandler(event_hooks=guard_event_hooks(guard=guard))
        _guarded_async_http_handlers[id(guard)] = handler
    return handler


def _build_guarded_client(
    provider: str,
    base_url: str | None,
    api_key: str | None,
    guard: DomainGuard,
) -> AsyncOpenAI | AsyncHTTPHandler:
    """Build the layer-2 guarded client object for litellm's ``client=`` kwarg.

    Args:
        provider: The catalog provider name (litellm dispatch prefix).
        base_url: The resolved endpoint this call dispatches to. Load-bearing
            on the OpenAI-SDK route: litellm returns a passed-in ``client=``
            verbatim and ignores its own ``api_base`` kwarg (verified against
            litellm 1.98.0, ``OpenAIChatCompletion._get_openai_client``), so
            the injected client's own ``base_url`` is what dispatch uses. A
            local deployment's per-deployment ``endpoint`` override therefore
            has to arrive here, not just in ``litellm_kwargs``.
        api_key: Resolved credential, or None.
        guard: The DomainGuard to inject.

    Returns:
        A guarded ``AsyncOpenAI`` (OpenAI-SDK route) or ``AsyncHTTPHandler``
        (AsyncHTTPHandler route) instance.

    Raises:
        LLMClientError: If ``provider`` is not classified into either route
            mechanism — fails closed rather than dispatching unguarded
            (ADR-0141 D2: "that is a security regression and is not
            accepted").
    """
    from personal_agent.llm_client.types import LLMClientError

    if provider in _OPENAI_SDK_ROUTE_PROVIDERS:
        cache_key = (base_url, id(guard))
        pooled = _guarded_httpx_clients.get(cache_key)
        if pooled is None:
            pooled = create_guarded_http_client(guard=guard)
            _guarded_httpx_clients[cache_key] = pooled
        return AsyncOpenAI(
            api_key=api_key or "unused",
            base_url=base_url,
            http_client=pooled,
        )

    if provider in _ASYNC_HTTP_HANDLER_ROUTE_PROVIDERS:
        return _guarded_async_http_handler(guard)

    raise LLMClientError(
        f"provider {provider!r} is not classified into an egress-guard route "
        "mechanism (ADR-0141 D2) — refusing to dispatch unguarded. Add it to "
        "_OPENAI_SDK_ROUTE_PROVIDERS or _ASYNC_HTTP_HANDLER_ROUTE_PROVIDERS "
        "in litellm_client.py once its litellm route mechanism is verified."
    )


# Connect/write/pool budget for a local dispatch. Carried over verbatim from
# the raw-httpx path it replaces: the ROLE timeout (600s on the primary) is a
# generation budget and must not become the connect budget too, or an
# unreachable SLM tunnel hangs the turn for ten minutes instead of ten seconds.
_LOCAL_NON_READ_TIMEOUT_S = 10.0

# FRE-1602. Attempts at reading one local stream: the first, and one retry after a
# transport reset. litellm retries a failure raised before the response starts
# and never one raised while the stream is read, so this loop covers only the
# second. Two attempts bound it. A third would hold a user turn for another
# prefill-length wait on a connection that is failing.
_LOCAL_STREAM_ATTEMPTS = 2

# FRE-1921. A local server answers a prompt over its window with HTTP 400, which litellm
# raises as ``ContextWindowExceededError`` (a ``BadRequestError``). The same request
# overflows the same window every time, so a retry only repeats the prefill. A worker's
# landing call sent the same 137k-token prompt four times (trace dd68bc0c). litellm's
# policy has no field for the context-window class, so the retry count is zero for
# ``BadRequestError``, the class above it. Every HTTP 400 is a request error that a
# resend cannot fix. Rate limits, 5xx answers, timeouts and resets keep ``num_retries``.
# FRE-2020: the same holds for HTTP 404. A model that the server does not hold (``model_not_found``)
# is not there on the second try, so a retry only delays the message to the owner.
_LOCAL_RETRY_POLICY = RetryPolicy(BadRequestErrorRetries=0, NotFoundErrorRetries=0)


#: Call-site keyword names this client treats as dialect-governed parameters
#: (ADR-0145 D2). Anything else a caller passes keeps its existing handling.
_CALL_SITE_SAMPLERS: tuple[str, ...] = (
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "frequency_penalty",
    "repeat_penalty",
    "seed",
)


def _set_if_declared(params: dict[str, Any], key: str, value: Any) -> None:
    """Write *value* under *key* only when the mode declared one."""
    if value is not None:
        params[key] = value


def declared_chat_template_kwargs(dialect: Dialect, mode: ModeSpec) -> dict[str, bool | str] | None:
    """Return the ``chat_template_kwargs`` that a local dialect's mode puts on the wire.

    The one builder for these keys. The client uses it, and so does the generation probe,
    so a raw request cannot drift from the form that the client sends.

    ``llamacpp_qwen`` sends the block only to turn thinking off. ``llamacpp_qwen4`` sends the
    whole control set on every request, in the two forms that were measured on the Qwen4
    template (llama.cpp b13000): thinking on with an effort, thinking off with no effort key
    (FRE-1804). The template answers HTTP 500 for any other combination, so a mode that is
    outside these two forms raises here, as a second line behind the catalog validator.
    With ``conversation_keep_tool_results`` on, thinking-on mode sends ``preserve_thinking`` true
    (FRE-1990). ``llamacpp_nemochonk`` (FRE-1909) sends ``{"reasoning_effort": <value>}`` and nothing else:
    its model has no ``enable_thinking``, and ``preserve_thinking`` is a Qwen4 key.

    Args:
        dialect: The model's resolved wire vocabulary.
        mode: The resolved mode.

    Returns:
        The block, or ``None`` when the dialect sends none for this mode.

    Raises:
        DialectParameterRejected: A ``llamacpp_qwen4`` mode that the template would refuse, or a
            ``llamacpp_nemochonk`` mode with no effort or an effort outside its domain.
    """
    from personal_agent.config import settings  # noqa: PLC0415
    from personal_agent.llm_client.types import DialectParameterRejected  # noqa: PLC0415

    if dialect is Dialect.LLAMACPP_QWEN:
        return {"enable_thinking": False} if mode.enable_thinking is False else None
    if dialect is Dialect.LLAMACPP_NEMOCHONK:
        if mode.reasoning_effort not in NEMOCHONK_EFFORTS:
            raise DialectParameterRejected(
                f"reasoning_effort={mode.reasoning_effort!r} is outside the llamacpp_nemochonk "
                f"domain {sorted(NEMOCHONK_EFFORTS)}; refusing to dispatch it (FRE-1909)."
            )
        return {"reasoning_effort": mode.reasoning_effort}
    if dialect is not Dialect.LLAMACPP_QWEN4:
        return None
    effort = mode.reasoning_effort
    if mode.enable_thinking is True and effort in QWEN4_TEMPLATE_EFFORTS:
        # FRE-1990: with the kept turns the template must render the reasoning of the earlier
        # assistant messages, or the prefix of the last request does not match the next one.
        # Measured on the Qwen4 template with thinking on and an effort (part 1 of FRE-1990).
        return {
            "preserve_thinking": settings.conversation_keep_tool_results,
            "enable_thinking": True,
            "reasoning_effort": effort,
        }
    if mode.enable_thinking is False and effort is None:
        return {"preserve_thinking": False, "enable_thinking": False}
    raise DialectParameterRejected(
        f"enable_thinking={mode.enable_thinking!r} with reasoning_effort={effort!r} is a "
        "combination that the Qwen4 template refuses with HTTP 500; refusing to dispatch it "
        "(FRE-1804)."
    )


def _dialect_params(dialect: Dialect, mode: ModeSpec) -> dict[str, Any]:
    """Build the litellm parameter block a dialect's mode declares (ADR-0145 D3a).

    Parameters come from the **dialect**, not from placement. The two dispatch
    branches keep their transport differences — streaming, timeouts, egress —
    and lose their parameter differences, which is what makes a catalog-declared
    value mean the same thing on either path.

    Each row below traces to ADR-0145 D3a's table and the FRE-1430 measurement
    behind it. Three details are deliberate and each would otherwise read as an
    oversight:

    * ``llamacpp_qwen`` sends its non-standard keys under ``extra_body``, which
      the OpenAI SDK flattens into the **top level** of the request JSON. That
      flattening is the whole point of ADR-0141: on the raw-httpx path the
      literal key ``extra_body`` went out on the wire and llama-server ignored
      the block, so all five controls were inert (measured 2026-09-03).
    * The wire key stays ``repetition_penalty`` even though the config field is
      ``repeat_penalty``. FRE-1430 F2 found that key inert on that server;
      correcting the wire name is FRE-1438, and doing it here would be a
      behaviour change on the primary path inside a migration that promises none.
    * ``chat_template_kwargs`` is sent only to disable thinking. The catalog's
      ``enable_thinking: true`` modes record thinking that was already on by
      omission, so sending the flag explicitly would be the change, not the
      preservation. ``cache_prompt`` is a transport constant (FRE-433), not a
      mode-declared sampler, and stays unconditional. ``llamacpp_qwen4`` is the exception
      (FRE-1804): its template needs the whole control set on every request, so it sends
      the block for both thinking states (see :func:`declared_chat_template_kwargs`).

    ``openai_gpt5``'s accepted set includes ``frequency_penalty`` because the
    provider accepts it (ADR-0145 D3a), while litellm **raises** on it for that
    model (FRE-1430 F5). No mode declares it. One that did would fail loudly at
    dispatch, which is the wanted outcome and the reason ``drop_params`` is off.

    Args:
        dialect: The model's resolved wire vocabulary.
        mode: The resolved mode whose declared values become the block.

    Returns:
        Keyword arguments for ``litellm.acompletion``. The effort's forwarding
        kwarg is **not** decided here — see
        :meth:`LiteLLMClient._forwards_effort_natively`.
    """
    params: dict[str, Any] = {}
    match dialect:
        case Dialect.LLAMACPP_QWEN | Dialect.LLAMACPP_QWEN4 | Dialect.LLAMACPP_NEMOCHONK:
            extra_body: dict[str, Any] = {
                # Within-turn KV-cache prefix reuse. Current llama.cpp defaults
                # this on, but older builds defaulted it off; sending it keeps
                # the behaviour backend-version-independent (FRE-433 —
                # cross-turn reuse is slot config, not this flag).
                "cache_prompt": True,
            }
            _set_if_declared(extra_body, "top_k", mode.top_k)
            _set_if_declared(extra_body, "min_p", mode.min_p)
            _set_if_declared(extra_body, "repetition_penalty", mode.repeat_penalty)
            template_kwargs = declared_chat_template_kwargs(dialect, mode)
            if template_kwargs is not None:
                extra_body["chat_template_kwargs"] = template_kwargs
            # FRE-1928: a top-level request field that ends the reasoning at N tokens on the
            # Qwen4 server. Only a mode that declares it sends it; the dialect check at load
            # keeps it off every other dialect, where the server ignored it.
            _set_if_declared(extra_body, "thinking_budget_tokens", mode.thinking_budget_tokens)
            # `return_progress` (FRE-1488) is deliberately NOT here. This builder
            # also serves the non-streaming cloud branch, and llama-server
            # documents the field as stream-only, so sending it from here would
            # be inert on that branch. `_respond_local` always streams and sets it.
            params["extra_body"] = extra_body
            _set_if_declared(params, "temperature", mode.temperature)
            _set_if_declared(params, "top_p", mode.top_p)
            _set_if_declared(params, "presence_penalty", mode.presence_penalty)
            _set_if_declared(params, "frequency_penalty", mode.frequency_penalty)
            _set_if_declared(params, "seed", mode.seed)
        case Dialect.SPLASH_GLIMMER:
            # FRE-2020: the body that was measured on Splash 1.9.2 with Muse Glimmer. The effort and
            # top_k ride in `extra_body`, which the SDK flattens into the top level of the request
            # JSON, so litellm never maps or refuses them. None of the llama.cpp keys goes out:
            # no `cache_prompt` (Splash caches by itself and ignores it), no `chat_template_kwargs`
            # (the Glimmer template reads the effort from the top level), no `min_p` and no penalty.
            # `return_progress` is not set either (see `_build_local_request`).
            glimmer_body: dict[str, Any] = {}
            _set_if_declared(glimmer_body, "reasoning_effort", mode.reasoning_effort)
            _set_if_declared(glimmer_body, "top_k", mode.top_k)
            params["extra_body"] = glimmer_body
            _set_if_declared(params, "temperature", mode.temperature)
            _set_if_declared(params, "top_p", mode.top_p)
            _set_if_declared(params, "seed", mode.seed)
        case Dialect.OVH_QWEN:
            _set_if_declared(params, "temperature", mode.temperature)
            _set_if_declared(params, "top_p", mode.top_p)
            _set_if_declared(params, "presence_penalty", mode.presence_penalty)
            _set_if_declared(params, "frequency_penalty", mode.frequency_penalty)
            _set_if_declared(params, "seed", mode.seed)
            _set_if_declared(params, "reasoning_effort", mode.reasoning_effort)
        case Dialect.OPENAI_GPT5:
            _set_if_declared(params, "temperature", mode.temperature)
            _set_if_declared(params, "top_p", mode.top_p)
            _set_if_declared(params, "frequency_penalty", mode.frequency_penalty)
            _set_if_declared(params, "seed", mode.seed)
            _set_if_declared(params, "reasoning_effort", mode.reasoning_effort)
        case Dialect.SCALEWAY:
            # FRE-1680: reasoning_effort is the only thinking lever the probe found.
            # litellm's map reports no reasoning support for these models, so the
            # caller attaches `allowed_openai_params` (see _forwards_effort_natively).
            _set_if_declared(params, "temperature", mode.temperature)
            _set_if_declared(params, "top_p", mode.top_p)
            _set_if_declared(params, "presence_penalty", mode.presence_penalty)
            _set_if_declared(params, "seed", mode.seed)
            _set_if_declared(params, "reasoning_effort", mode.reasoning_effort)
        case Dialect.NEXTBIT:
            # FRE-2047: `reasoning_effort` is a top-level field. litellm does not know these
            # models, so the caller attaches `allowed_openai_params` (see _forwards_effort_natively).
            _set_if_declared(params, "temperature", mode.temperature)
            _set_if_declared(params, "top_p", mode.top_p)
            _set_if_declared(params, "seed", mode.seed)
            _set_if_declared(params, "reasoning_effort", mode.reasoning_effort)
        case Dialect.ANTHROPIC_ADAPTIVE:
            # The lever is `effort` in the catalog and `reasoning_effort` on the
            # call, because litellm's transformation is the wire here: it maps
            # the kwarg onto `thinking: {type: adaptive}` + `output_config`.
            _set_if_declared(params, "reasoning_effort", mode.effort)
        case Dialect.ANTHROPIC_BUDGET:
            _set_if_declared(params, "temperature", mode.temperature)
            _set_if_declared(params, "top_p", mode.top_p)
            _set_if_declared(params, "top_k", mode.top_k)
            if mode.budget_tokens is not None:
                # This dialect has no adaptive thinking and no effort parameter
                # (FRE-1430 F6), so the native block is declared directly rather
                # than routed through litellm's legacy effort mapping, which
                # also rewrites max_tokens (F5).
                params["thinking"] = {"type": "enabled", "budget_tokens": mode.budget_tokens}
    return params


def _gate_call_site_params(
    dialect: Dialect | None, params: Mapping[str, Any], *, model_id: str
) -> dict[str, Any]:
    """Refuse a call-site parameter the model's dialect rejects (ADR-0145 D2).

    This is the one place where the obvious rule is the wrong one. Dropping the
    value with a log would convert an invalid request into a quietly-succeeding
    one — the same masked outcome ``drop_params`` is deliberately left off to
    prevent, reached by a different route. The declared dialect lets the client
    fail earlier and more precisely than the provider does, so it raises and
    names the field, the dialect and the model.

    A ``None`` dialect means the deployment is not catalog-backed (a direct
    construction outside the factory). There is nothing to check against, so the
    parameters pass ungated — ADR-0145 D3b's stated fallback, and today's
    behaviour for that path.

    Args:
        dialect: The model's resolved dialect, or ``None`` when unknown.
        params: Call-site parameter names and values. ``None`` values are not
            overrides and are dropped rather than checked.
        model_id: The provider's model id, for the error message.

    Returns:
        The declared subset of *params*, ready to override the mode's block.

    Raises:
        DialectParameterRejected: A parameter is outside the dialect's
            vocabulary.
    """
    from personal_agent.llm_client.types import DialectParameterRejected  # noqa: PLC0415

    supplied = {name: value for name, value in params.items() if value is not None}
    if dialect is None:
        return supplied
    for name in supplied:
        if not dialect_accepts(dialect, name):
            raise DialectParameterRejected(
                f"{name!r} is not accepted by dialect {dialect.value!r} "
                f"(model {model_id!r}); refusing to dispatch it. The dialect's "
                "accepted set is declared in ADR-0145 D3a and measured by "
                "FRE-1430 F1. Sampler and thinking values belong in a mode on "
                "the model, not at the call site."
            )
    return supplied


def _gate_model_effort_domain(
    model_def: ModelDefinition | None,
    dialect: Dialect | None,
    request: Mapping[str, Any],
) -> None:
    """Refuse a combined request outside the model's own effort domain (FRE-1625).

    The catalog refuses a mode that leaves ``reasoning_effort_domain``; this
    refuses the same values when a call-site override reintroduces them on top
    of a valid mode. litellm accepts ``reasoning_effort="none"`` on gpt-6.1-sol
    client-side, so without this the provider would be the first to refuse it.

    Args:
        model_def: The catalog entry, or ``None`` when not catalog-backed.
        dialect: The model's resolved dialect, or ``None`` when unknown.
        request: The assembled litellm kwargs (mode block plus call-site values).

    Raises:
        DialectParameterRejected: The effort is outside the domain, or a sampler
            is set on ``openai_gpt5`` where the domain has no ``'none'``.
    """
    from personal_agent.llm_client.types import DialectParameterRejected  # noqa: PLC0415

    if model_def is None or model_def.reasoning_effort_domain is None:
        return
    domain = model_def.reasoning_effort_domain
    effort = request.get("reasoning_effort")
    if effort is not None and effort not in domain:
        raise DialectParameterRejected(
            f"reasoning_effort={effort!r} is outside model {model_def.id!r}'s domain "
            f"{sorted(domain)}; refusing to dispatch it (FRE-1625)."
        )
    if dialect is Dialect.OPENAI_GPT5 and "none" not in domain:
        samplers = [name for name in ("temperature", "top_p") if request.get(name) is not None]
        if samplers:
            raise DialectParameterRejected(
                f"{samplers} set for model {model_def.id!r}, whose reasoning cannot be "
                "off; openai_gpt5 accepts temperature and top_p only at effort 'none' "
                "(FRE-1625)."
            )


def _refuse_unguarded_responses_bridge(request: Mapping[str, Any], *, trace_id: str) -> None:
    """Fail closed on a request litellm would bridge to the Responses API (ADR-0141 D2).

    litellm 1.106.0's and 1.114.2's async Responses bridge does not forward ``client=``
    (``completion_extras/litellm_responses_transformation/handler.py``), so a
    bridged request leaves through litellm's own HTTP client, without the
    egress-guard layer-2 hook. Layer 1 still ran, but ADR-0141 D2 treats an
    unguarded dispatch as a security regression, so the request is refused
    before the cost gate reserves anything. Owner decision 2026-10-20 (FRE-1625).

    FRE-1627 narrows where this runs: the cloud path sends a bridged request on
    a ``_RESPONSES_ROUTE_PROVIDERS`` provider through the guarded Responses
    route instead. This still refuses a bridged request on any other provider,
    and on the local stream path, which has no guarded Responses route.

    Args:
        request: The assembled litellm kwargs.
        trace_id: Trace identifier for the refusal log.

    Raises:
        LLMClientError: litellm would route this request to the Responses API.
    """
    from personal_agent.llm_client.types import LLMClientError  # noqa: PLC0415

    if routes_to_responses(request):
        log.error(
            "litellm_responses_bridge_refused",
            model=request["model"],
            reasoning_effort=request.get("reasoning_effort"),
            tools=len(request.get("tools") or []),
            trace_id=trace_id,
        )
        raise LLMClientError(
            f"{request['model']!r} would be routed to the Responses API bridge, which "
            "litellm dispatches without the egress-guard client (ADR-0141 D2); refusing "
            "to dispatch it unguarded (FRE-1625)."
        )


def _exception_chain(exc: BaseException, *, limit: int = 8) -> list[BaseException]:
    """Return ``exc`` and its causes, nearest first.

    Args:
        exc: The exception to walk.
        limit: Maximum chain depth to follow.

    Returns:
        The exception followed by each ``__cause__``/``__context__`` link.
    """
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and len(chain) < limit:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


#: The provider's own name for the owner, in the message of a refused key or credit (FRE-2047).
_PROVIDER_LABELS: dict[str, str] = {"nextbit": "Nextbit", "nextbit_general": "Nextbit"}

#: The HTTP statuses that mean "this key or this account cannot be used" (FRE-2047).
_ACCOUNT_REFUSAL_STATUSES = frozenset({401, 402, 403})


def _provider_account_error(exc: Exception, provider: str) -> Exception | None:
    """Return a key or credit refusal for a provider that reports one, else ``None``.

    Only providers in :data:`_PROVIDER_LABELS` are mapped. Another provider's 403 can mean a
    policy refusal, and this ticket measured only Nextbit's.

    Args:
        exc: The exception raised by ``litellm.acompletion``.
        provider: The catalog provider key.

    Returns:
        A :class:`LLMProviderAccountError`, or ``None`` when the call failed for another reason.
    """
    from personal_agent.llm_client.types import LLMProviderAccountError

    label = _PROVIDER_LABELS.get(provider)
    if label is None:
        return None
    for link in _exception_chain(exc):
        status = getattr(link, "status_code", None)
        if isinstance(status, int) and status in _ACCOUNT_REFUSAL_STATUSES:
            return LLMProviderAccountError(label, status)
    return None


def _map_local_dispatch_error(exc: Exception, model_id: str = "") -> Exception:
    """Map a litellm dispatch failure onto this codebase's error taxonomy.

    The class alone is not enough, and neither is the status code. Measured
    against litellm 1.98.0 on the OpenAI-SDK route, a **refused connection**
    arrives as ``litellm.InternalServerError`` carrying ``status_code=500`` —
    so both of the obvious readings answer ``LLMServerError`` for what is
    plainly a connection failure. What is reliable on this route is the causal
    chain (``OpenAIError`` -> ``openai.APIConnectionError`` -> ``httpx.ConnectError``),
    which the OpenAI SDK preserves with ``from err``.

    Order matters: ``openai.APITimeoutError`` subclasses ``APIConnectionError``,
    so the timeout arm must be tested first or every timeout reads as a
    connection failure.

    Args:
        exc: The exception raised by ``litellm.acompletion`` or by consuming
            its stream.
        model_id: The id that the call asked for, named in a "model not served" error (FRE-2020).

    Returns:
        The mapped exception to raise. An exception that is already part of
        this taxonomy (notably ``LLMInvalidResponse`` from the response
        adapters) is returned unchanged rather than flattened to the base
        class, and so is an ``EgressBlockedError`` raised by the layer-2 hook.
    """
    import openai
    from litellm.exceptions import RateLimitError, Timeout

    from personal_agent.llm_client.types import (
        LLMClientError,
        LLMConnectionError,
        LLMModelNotServed,
        LLMRateLimit,
        LLMServerError,
        LLMTimeout,
    )

    if isinstance(exc, LLMClientError):
        return exc

    chain = _exception_chain(exc)
    status = getattr(exc, "status_code", None)

    # The egress guard's exception keeps its own type, on both layers.
    # ``EgressBlockedError`` subclasses ``httpx.RequestError`` so that existing
    # seam handlers still catch it — which means the connection arm below would
    # otherwise swallow it and report a network failure for a policy refusal.
    # Layer 1 raises outside this mapper and is unaffected; this is what keeps
    # the ADR-0132 contract on layer 2's redirect hops and SDK-constructed URLs,
    # where the OpenAI SDK preserves the cause chain (ADR-0141 D2.2).
    for link in chain:
        if isinstance(link, EgressBlockedError):
            return link

    if any(
        isinstance(link, (Timeout, openai.APITimeoutError, httpx.TimeoutException))
        for link in chain
    ):
        return LLMTimeout(f"Local model call timed out: {exc}")

    if isinstance(exc, RateLimitError) or status == 429:
        return LLMRateLimit(f"Local model rate limited: {exc}")

    if any(isinstance(link, (openai.APIConnectionError, httpx.RequestError)) for link in chain):
        return LLMConnectionError(f"Failed to reach the local model server: {exc}")

    if status == 503 and any("is configured but currently disabled" in str(link) for link in chain):
        # FRE-2020: the router in front of the model servers answers 503 with this text for a model
        # that is in its list and switched off. To the owner it is the same case as the 404 below.
        return LLMModelNotServed(model_id)

    if isinstance(status, int) and status >= 500:
        return LLMServerError(f"Local model server error {status}: {exc}")

    if status == 404 and any(
        getattr(link, "code", None) == "model_not_found" or "model_not_found" in str(link)
        for link in chain
    ):
        # FRE-2020: Splash (and OpenAI's own servers) answer 404 `model_not_found` for an id that
        # the server does not hold. Any other 404 (a wrong route) stays the generic error.
        return LLMModelNotServed(model_id)

    return LLMClientError(f"Local model call failed: {exc}")


def _stream_transport_error_shape(exc: BaseException) -> str | None:
    """Name the transport reset that broke a local stream, or ``None`` (FRE-1602).

    A Cloudflare tunnel drop ends the response body with a connection reset or
    an incomplete chunked body while the origin finishes the request. httpx
    raises ``ReadError`` (a ``NetworkError``) or ``RemoteProtocolError`` for
    these. A timeout, a local protocol error and ``EgressBlockedError`` are
    none of them, so the caller's own budget and the egress policy are never
    retried.

    The walk follows ``__cause__``, and ``__context__`` only when the raiser did
    not suppress it. ``raise ... from None`` states that the earlier error is
    not the cause, and a reset hidden that way must not make an unrelated
    failure look like a transport break.

    Args:
        exc: The exception raised while the stream was read.

    Returns:
        The httpx class name of the reset (the error shape logged on the retry),
        or ``None`` when the failure is not a transport reset.
    """
    current: BaseException | None = exc
    for _ in range(8):
        if current is None:
            return None
        if isinstance(current, (httpx.NetworkError, httpx.RemoteProtocolError)):
            return type(current).__name__
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return None


def _update_generation_progress(progress: GenerationProgress, chunk: dict[str, Any]) -> None:
    """Fold one streamed chunk's visible content into a caller's progress sink (FRE-1379).

    Called on every chunk of a local streaming response, success or eventually
    cancelled — this is what lets a caller recover partial output after an
    outer timeout discards this function's own return value. Only the first
    choice's ``delta.content`` is tracked (assistant-visible text), not
    reasoning/tool-call deltas — sufficient for "was anything generated" and
    for the word-count throughput estimate this ticket needs.

    ``progress.generation_started_monotonic`` is set on the first chunk that
    carries a choice. A ``prompt_progress`` prefill report (FRE-1488) is skipped
    whole: it is not generation, so it neither sets the clock nor adds content.

    Args:
        progress: The caller-owned sink to update in place.
        chunk: One streamed chunk, already ``model_dump()``-ed.
    """
    # FRE-1488: with `return_progress` on, llama-server streams prefill reports
    # from the start of the prompt. They are not generation: they must neither
    # start the generation clock nor reach `content`. litellm keeps the
    # `prompt_progress` key on a report that carries a role-only delta and drops
    # it from one with no choices, so the choice check below covers that shape.
    if chunk.get("prompt_progress") is not None:
        return
    choices = chunk.get("choices") or []
    if not choices:
        return
    if progress.generation_started_monotonic is None:
        progress.generation_started_monotonic = time.monotonic()
    delta = choices[0].get("delta") or {}
    content_piece = delta.get("content")
    if isinstance(content_piece, str):
        progress.content += content_piece


def _forward_stream_delta(sink: DeltaSink, chunk: dict[str, Any]) -> bool:
    """Hand one streamed chunk's visible text to a caller's delta sink (FRE-675).

    Only the first choice's ``delta.reasoning_content`` and ``delta.content`` are
    forwarded, in that order, each as its own call and never mixed. Tool-call
    deltas are not text and are skipped. A ``prompt_progress`` prefill report is
    skipped whole, as in :func:`_update_generation_progress`.

    A sink that raises is turned off: the call goes on and the caller loses only
    the live view.

    Args:
        sink: The caller's synchronous sink.
        chunk: One streamed chunk, already ``model_dump()``-ed.

    Returns:
        ``True`` while the sink is still usable, ``False`` after it raised.
    """
    if chunk.get("prompt_progress") is not None:
        return True
    choices = chunk.get("choices") or []
    if not choices:
        return True
    delta = choices[0].get("delta") or {}
    try:
        reasoning = delta.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            sink("reasoning", reasoning)
        content = delta.get("content")
        if isinstance(content, str) and content:
            sink("content", content)
    except Exception as exc:
        log.warning("llm_delta_sink_failed", failure=type(exc).__name__)
        return False
    return True


def _announce_restart(sink: DeltaSink) -> bool:
    """Tell a caller's delta sink that the attempt it was fed is discarded (FRE-675).

    Args:
        sink: The caller's synchronous sink.

    Returns:
        ``True`` while the sink is still usable, ``False`` after it raised.
    """
    try:
        sink("restart", "")
    except Exception as exc:
        log.warning("llm_delta_sink_failed", failure=type(exc).__name__)
        return False
    return True


def _strict_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Return copies of ``tools`` that carry ``function.strict: true`` (FRE-1971).

    Splash holds a model to the declared field names only for a strict tool. llama.cpp ignores
    the key and renders the same prompt. The paid cloud providers have their own rules for strict
    schemas, so only the local request builder calls this. The input is not changed: the
    executor keeps its list and sends it again on the next round.

    Args:
        tools: OpenAI-format tool definitions, or ``None``.

    Returns:
        New definitions with ``strict`` true, or ``None`` / the empty list as given.
    """
    if not tools:
        return tools
    return [{**tool, "function": {**tool["function"], "strict": True}} for tool in tools]


def _reported_str(value: object) -> str | None:
    """Return a response's self-reported identity value, or ``None`` (FRE-1588).

    The engine fields on ``model_call_completed`` hold what the response said
    answered the call, never what configuration asked for. Anything that is
    not a non-empty string — an absent attribute, ``None``, a mock's
    auto-attribute — is not a report and reads as ``None``.

    Args:
        value: A response attribute such as ``system_fingerprint`` or ``model``.

    Returns:
        The value when it is a non-empty ``str``, otherwise ``None``.
    """
    return value if isinstance(value, str) and value else None


async def _safe_aclose_stream(stream: Any) -> None:
    """Best-effort close of a litellm local streaming response (FRE-1379).

    A cancelled or wall-clock-timed-out call otherwise leaves the stream's
    underlying connection unreturned to the cached guarded ``httpx.AsyncClient``
    (process-lifetime pool, ``_guarded_httpx_clients``), risking a wedged
    connection for the next call through the same pool. Verified against
    litellm 1.98.0's ``CustomStreamWrapper``, which exposes ``aclose()`` and
    shields the provider stream's own cleanup from cancellation. Swallows any
    close failure so it can never mask the real timeout/cancellation
    propagating through the caller's own ``finally``.

    Args:
        stream: The value ``litellm.acompletion(stream=True, ...)`` returned,
            or ``None`` if that call itself never completed.
    """
    if stream is None:
        return
    aclose = getattr(stream, "aclose", None)
    if aclose is None:
        return
    with contextlib.suppress(Exception):
        await aclose()


def _mark_message_cache_control(message: dict[str, Any]) -> bool:
    """Attach an ephemeral cache_control breakpoint to a message's content.

    Anthropic caches the prefix up to and including the last marked block. The
    block must live inside a content list, so a string content is promoted to a
    single text block first. Idempotent: a message already carrying a marker is
    left unchanged.

    Args:
        message: A chat message dict (modified in-place).

    Returns:
        True if a marker was applied (or already present and markable), False
        when the content shape cannot carry a marker (e.g. empty content).
    """
    content = message.get("content")
    if isinstance(content, str) and content:
        message["content"] = [
            {"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}
        ]
        return True
    if isinstance(content, list) and content:
        last_block = content[-1]
        if isinstance(last_block, dict):
            last_block.setdefault("cache_control", {"type": "ephemeral"})
            return True
    return False


def _strip_cache_control(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None
) -> None:
    """Remove every ``cache_control`` marker from messages and tools in-place.

    The executor passes a shallow copy of its working message list each round
    (``api_messages = list(messages)``), so the underlying message dicts are
    shared and mutated in place. Without clearing first, re-marking across the
    in-turn tool loop accumulates breakpoints and eventually exceeds Anthropic's
    4-block cap (FRE-468). Stripping makes re-application idempotent.

    Args:
        messages: api_messages list (modified in-place).
        tools: OpenAI-format tool definitions list, or None (modified in-place).
    """
    for msg in messages:
        msg.pop("cache_control", None)  # a message-level marker: litellm moves it onto the block
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    block.pop("cache_control", None)
    for tool in tools or []:
        if isinstance(tool, dict):
            tool.pop("cache_control", None)


def _enforce_cache_control_cap(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, *, cap: int = 4
) -> None:
    """Defensively clamp the number of ``cache_control`` breakpoints to ``cap``.

    Anthropic rejects any request with more than 4 ``cache_control`` blocks. By
    construction this function's callers place at most 3 (system + history-end +
    last tool), but this guard ensures a future regression degrades to a warning
    and a dropped breakpoint rather than a hard API 400 for the whole turn. The
    static anchors (system message, tool definitions) are preserved; the earliest
    history-end markers are dropped first, keeping the newest intended history-end
    breakpoint (the frozen prefix nearest the current user turn).

    Args:
        messages: api_messages list (modified in-place).
        tools: OpenAI-format tool definitions list, or None.
        cap: Maximum allowed cache_control blocks (Anthropic's hard limit is 4).
    """
    static = 0
    if messages:
        # A marker on the message itself counts too: litellm moves it onto a block (FRE-1808).
        static += 1 if "cache_control" in messages[0] else 0
        sys_content = messages[0].get("content")
        if isinstance(sys_content, list):
            static += sum(1 for b in sys_content if isinstance(b, dict) and "cache_control" in b)
    for tool in tools or []:
        if isinstance(tool, dict) and "cache_control" in tool:
            static += 1

    # Each holder is a content block or a message that carries a marker, oldest first.
    history_blocks: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if idx == 0:  # system anchor — never dropped
            continue
        if "cache_control" in msg:
            history_blocks.append(msg)
        content = msg.get("content")
        if isinstance(content, list):
            history_blocks.extend(
                b for b in content if isinstance(b, dict) and "cache_control" in b
            )

    total = static + len(history_blocks)
    if total <= cap:
        return

    allowed_history = max(0, cap - static)
    drop_count = len(history_blocks) - allowed_history
    for block in history_blocks[:drop_count]:
        block.pop("cache_control", None)
    log.warning(
        "cache_control_cap_enforced",
        total=total,
        cap=cap,
        dropped=drop_count,
    )


def _decorated_anthropic_copy(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    *,
    frozen_layout: bool = False,
    cache_tail: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
    """Return cache-decorated **deep copies** of ``messages``/``tools``; inputs untouched.

    Anthropic prompt-cache markers (``cache_control``) are request-local metadata.
    Decorating in place would scribble onto caller-owned dicts that the executor
    persists into session history (`session.messages`), leaking provider-specific
    metadata (and a `str`→`list` system-content promotion) into the saved
    conversation — which could then ride into a later, possibly non-Anthropic,
    request (FRE-473). This builder isolates the decoration to a request-local copy
    so the persisted history stays provider-neutral.

    Args:
        messages: Caller-owned message list (not modified).
        tools: Caller-owned OpenAI-format tool list, or None (not modified).
        frozen_layout: When True, also place the ADR-0081 §D2 history-end breakpoint.
        cache_tail: When True, also mark the last message (see
            :func:`_apply_anthropic_cache_control`).

    Returns:
        ``(wire_messages, wire_tools)`` — decorated deep copies safe to send to
        LiteLLM. ``wire_tools`` is None iff ``tools`` is None.
    """
    wire_messages = copy.deepcopy(messages)
    wire_tools = copy.deepcopy(tools) if tools is not None else None
    _apply_anthropic_cache_control(
        wire_messages, wire_tools, frozen_layout=frozen_layout, cache_tail=cache_tail
    )
    return wire_messages, wire_tools


def _apply_anthropic_cache_control(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    *,
    frozen_layout: bool = False,
    cache_tail: bool = False,
) -> None:
    """Attach Anthropic cache_control markers in-place for prompt caching.

    Marks the system message and the last tool definition as cache breakpoints.
    Anthropic caches the prefix up to the last marked block, so marking both
    the static system prompt and the static tool list eliminates re-processing
    of ~4,200 tokens on every turn after the first.

    Under the ADR-0081 §D2 frozen append-only layout (``frozen_layout=True``,
    FRE-434), a third breakpoint is added on the **last frozen message before the
    current user turn** (whose content carries this turn's volatile tail). Without
    it the cloud backend re-reads the whole conversation history past the tool
    block every turn and the frozen history is never banked as a cached prefix —
    so this is what makes the cloud reuse asymmetry (cheap reset) actually hold.

    LiteLLM forwards cache_control blocks through to the Anthropic API
    transparently when present in message content.

    Args:
        messages: api_messages list (modified in-place). Must be pre-sanitised.
        tools: OpenAI-format tool definitions list, or None.
        frozen_layout: When True, also mark the history-end breakpoint
            (ADR-0081 §D2 point 4).
        cache_tail: When True, also mark the **last** message (FRE-1808). The
            frozen layout banks only what precedes the last user message, which suits
            a chat turn. An agent's tool loop keeps one user message (the task) and
            appends an assistant turn and a tool result on every call, so the growing
            tail would be re-read at the full input price on every call. A marker on
            the last message makes the prefix of the next call a cache read. The four
            breakpoints (system, history end, tools, tail) are Anthropic's limit.
    """
    # FRE-468: clear markers left by a prior pass over these (shared) dicts so
    # re-marking across the in-turn tool loop is idempotent and never accumulates
    # past Anthropic's 4-block cap.
    _strip_cache_control(messages, tools)

    # Mark system message
    if messages and messages[0].get("role") == "system":
        sys_content = messages[0].get("content", "")
        if isinstance(sys_content, str):
            messages[0]["content"] = [
                {"type": "text", "text": sys_content, "cache_control": {"type": "ephemeral"}}
            ]
        elif isinstance(sys_content, list) and sys_content:
            last_block = sys_content[-1]
            if isinstance(last_block, dict) and "cache_control" not in last_block:
                last_block["cache_control"] = {"type": "ephemeral"}

    # ADR-0081 §D2 point 4: history-end breakpoint (frozen layout only). The
    # current user turn is the last user message (it carries the volatile tail);
    # everything before it is frozen history. Mark the nearest markable message
    # immediately preceding that turn so the whole history is a cached prefix.
    if frozen_layout and messages:
        last_user_idx: int | None = None
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "user":
                last_user_idx = i
                break
        if last_user_idx is not None:
            for j in range(last_user_idx - 1, -1, -1):
                if messages[j].get("role") == "system":
                    break
                if _mark_message_cache_control(messages[j]):
                    break

    if cache_tail and messages and messages[-1].get("role") != "system":
        last_message = messages[-1]
        if last_message.get("role") in ("tool", "function"):
            # litellm moves a tool message's own `cache_control` onto its `tool_result` block.
            # A marker inside the message's content would sit on a block nested in the result.
            last_message.setdefault("cache_control", {"type": "ephemeral"})
        else:
            _mark_message_cache_control(last_message)

    # Mark last tool definition (caches the whole tool list prefix)
    if tools:
        last_tool = tools[-1]
        if isinstance(last_tool, dict) and "cache_control" not in last_tool:
            last_tool["cache_control"] = {"type": "ephemeral"}

    # FRE-468: defensive backstop — never let the request exceed Anthropic's cap.
    _enforce_cache_control_cap(messages, tools, cap=4)


@dataclass(frozen=True)
class _LocalRequest:
    """A built local-placement request (FRE-1815).

    Attributes:
        litellm_kwargs: The keyword arguments of ``litellm.acompletion``.
        api_base: The endpoint that the request goes to.
        request_messages: The messages after the sanitiser, with the system prompt first.
        tools: The tools after the strategy filter.
        timeout_s: The generation budget in seconds.
        max_retries: The retry budget.
        max_tokens: The output cap, or ``None`` when none is declared.
    """

    litellm_kwargs: dict[str, Any]
    api_base: str
    request_messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None
    timeout_s: float
    max_retries: int
    max_tokens: int | None


@dataclass(frozen=True)
class PrefillResult:
    """What the model server reported for a prefill-only request (FRE-1815).

    Attributes:
        prompt_tokens: The size of the prompt in tokens.
        cached_tokens: The tokens of the prompt that the server reused from its cache.
    """

    prompt_tokens: int
    cached_tokens: int


class LiteLLMClient:
    """Cloud LLM client backed by LiteLLM.

    Handles all cloud providers (Anthropic, OpenAI, Google, Mistral, etc.)
    through a single interface. LiteLLM manages message format conversion,
    tool calling translation, and provider-specific API differences.

    Our wrapper adds:
    - Cost tracking via CostTrackerService (record_api_call to PostgreSQL)
    - Telemetry emission via structlog

    The factory selects this client when the deployment's provider placement is not
    local (ADR-0033; placement replaced provider_type in ADR-0121).
    LiteLLM model string format: "{provider}/{model_id}" e.g. "anthropic/claude-sonnet-4-6".

    Args:
        model_id: Provider model identifier (e.g., "claude-sonnet-4-6").
        provider: Provider name for LiteLLM dispatch (e.g., "anthropic", "openai", "google").
        max_tokens: Default maximum output tokens.

    Raises:
        ValueError: If weekly cloud budget is exceeded before the call.
    """

    def __init__(
        self,
        model_id: str,
        provider: str = "anthropic",
        max_tokens: int | None = 8192,
        *,
        budget_role: str,
        reasoning_effort: str | None = None,
        egress_guard: DomainGuard | None = None,
        placement: Placement = Placement.CLOUD,
        model_def: ModelDefinition | None = None,
        model_key: str | None = None,
        default_priority: InferencePriority = InferencePriority.USER_FACING,
        fallback_from: str | None = None,
    ) -> None:
        """Initialize LiteLLMClient with model and provider configuration.

        Args:
            model_id: Provider model identifier (e.g., ``claude-sonnet-4-6``).
            provider: Provider name for LiteLLM dispatch.
            max_tokens: Default maximum output tokens. ``None`` means
                omit-means-unbounded and is only valid for local placement
                (ADR-0141 D5): on llama.cpp the completion budget **includes**
                thinking, so a constructor-default cap would truncate answers
                whose thinking ate the ceiling.
            reasoning_effort: The deployment's **declared** reasoning depth
                (FRE-1007), applied to every call this client makes unless a
                call site overrides it. Carried on the client rather than left
                to call sites because the producers that most needed it passed
                nothing: the digest and insights both dispatch through
                ``get_llm_client_for_key`` and never named an effort, so the
                declaration sat in ``config/models.yaml`` and never reached the
                request. ``None`` means the deployment declared none — which
                ``config_guard.check_reasoning_declaration`` refuses for any
                role-bound deployment.
            budget_role: Cost-gate role this client reserves against
                (``main_inference``, ``entity_extraction``, etc.). **Required
                and keyword-only** — it has no default by design (FRE-989
                finding three). Three entry points each carried their own
                default and they disagreed: this constructor said
                ``main_inference`` ($10 daily), ``get_llm_client_for_key`` said
                ``skill_routing`` ($0.10 daily), and ``budget_role_for`` fell
                back to ``main_inference``. A call that omitted the lane
                therefore landed in a different budget depending on which door
                it came through. Reconciling the three to *zero* defaults makes
                the omission a ``TypeError`` at construction instead of a
                plausible wrong answer at billing time.
            egress_guard: DomainGuard to inject for the egress guard
                (ADR-0141 D2). Test seam — ``None`` (the production default)
                resolves the process singleton (``get_domain_guard()``) at
                call time.
            placement: Where this deployment runs (ADR-0121 Layer 1). Local
                placement takes the ADR-0141 T2 dispatch path: no cost gate,
                catalog sampler parameters flattened onto the wire, streaming
                aggregation through the local response adapters, and the
                local-dispatch error taxonomy (:func:`_map_local_dispatch_error`).
            model_def: The deployment's effective definition. **Required for
                local placement** — it carries the sampler parameters, the
                endpoint override and the role timeout that the local wire
                payload is built from. A cloud client's own dispatch reads nothing
                from it, but :attr:`default_timeout_seconds` reports its
                ``default_timeout`` on either placement.
            model_key: The catalog deployment key (e.g. ``"claude_sonnet"``,
                ``"qwen4-35b-a3b"``) this client was built for (ADR-0141
                D3). Used to acquire the re-homed ``InferenceConcurrencyController``'s
                per-deployment sub-limit and priority-tier slot, the same key
                ``config/models.yaml`` declares it under — **not** ``model_id``,
                which is the wire model identifier and is not guaranteed unique
                across deployments. ``None`` (a direct construction outside the
                factory, e.g. a user-proposed model override with no catalog
                entry) falls back to ``model_id``. Unless that string happens to
                collide with a registered catalog key, ``request_slot`` resolves
                neither a deployment sub-limit nor a provider through it and the
                call bypasses concurrency control **entirely** — not just the
                per-deployment sub-limit — because the controller looks up the
                provider by role registration, not by ``self.provider`` directly.
                Only pass ``None`` for a deployment genuinely outside the
                catalog.
            default_priority: The role's own inference-scheduling rank
                (ADR-0145 D7), applied to every :meth:`respond` call this
                client makes unless a call site passes its own ``priority``.
                Mirrors how ``reasoning_effort`` above is a constructor-level
                declaration a call site may override, not a per-call default
                re-derived each time. ``USER_FACING`` (the pre-D7 default) for
                a client built outside the factory (e.g. directly in a test).
            fallback_from: The local deployment key that ``model_key`` replaced while the
                local server is down (FRE-2048). ``None`` for every other client. Each call
                logs ``model_fallback_call`` with it.

        Raises:
            ValueError: If ``placement`` is local and ``model_def`` is None.
        """
        if placement is Placement.LOCAL and model_def is None:
            raise ValueError(
                "local placement requires model_def — the sampler parameters, "
                "endpoint and role timeout of the deployment are read from it "
                "(ADR-0141 D1/D4)."
            )
        self.model_id = model_id
        self.model_key = model_key or model_id
        self.provider = provider
        self.max_tokens = max_tokens
        self.budget_role = budget_role
        self.reasoning_effort = reasoning_effort
        self._egress_guard = egress_guard
        self.placement = placement
        self.model_def = model_def
        self.default_priority = default_priority
        self.fallback_from = fallback_from
        self._is_local = placement is Placement.LOCAL
        # LiteLLM model string: "provider/model_id".
        #
        # Local placement dispatches as litellm's OpenAI-compatible provider
        # (ADR-0141 D1): litellm 1.98.0 does not recognise `slm_local/` as a
        # provider prefix and fails with "LLM Provider NOT provided" before
        # any transport. The `openai/` prefix is routing only — it never
        # leaves this client, and it is stripped from the wire `model` field
        # by litellm itself.
        #
        # FRE-2047: a provider that litellm does not know but that speaks the OpenAI API
        # (`nextbit`) dispatches the same way, and prices are keyed by that string. Its
        # telemetry and ledger name stays `provider/model_id`, so a row reads `nextbit/...`.
        self._litellm_model = (
            f"openai/{model_id}" if self._is_local else litellm_model_string(provider, model_id)
        )
        # What telemetry reports. Cloud keeps the canonical "provider/model_id"
        # string (ADR-0121 T4 / AC-8, matched by the cost row). Local keeps the
        # bare catalog id the pre-ADR-0141 local dispatch path always emitted,
        # so every existing dashboard filter over local traffic keeps matching
        # across the cutover; the catalog provider (`slm_local`) is reported
        # separately and is what attribution actually keys on.
        self._telemetry_model = (
            model_id
            if self._is_local
            else f"{provider}/{model_id}"
            if provider in OPENAI_COMPATIBLE_PROVIDERS
            else self._litellm_model
        )

    @property
    def default_timeout_seconds(self) -> float | None:
        """The generation budget this client applies when a call names no ``timeout_s``.

        ADR-0145 D2 merges the role binding's ``default_timeout`` into the effective
        definition, so for a role-resolved client this is the **role's** budget on
        whichever deployment the role landed on — not the deployment's own declaration.

        Exposed because the sub-agent layer must size its outer safety net against the
        same number the inner call will use (ADR-0145 D1, FRE-1444). That resolution
        happens privately inside :meth:`respond`, after the deadline has already been
        computed, so without this property the caller would either have no number or
        resolve a second one — two sources of truth for one budget.

        Reading it does NOT change what this client dispatches. The cloud branch still
        applies only an explicit ``timeout_s``, and the local branch still resolves the
        same field itself — so no producer acquires a timeout it did not have before.
        The sub-agent layer is the one caller, and it passes the number back down
        explicitly (:func:`~personal_agent.orchestrator.sub_agent._resolve_effective_timeout`).

        Returns:
            The effective ``default_timeout`` in seconds, or ``None`` when this client
            was built without a definition (only reachable by constructing a cloud
            client directly, outside the factory — every factory door supplies one).
        """
        if self.model_def is None:
            return None
        return float(self.model_def.default_timeout)

    @property
    def model_configs(self) -> dict[str, Any]:
        """Expose model configs dict for executor compatibility (model_configs.get(role))."""
        from personal_agent.config import load_model_config

        return load_model_config().models

    def _resolve_dialect(self, provider_def: "ProviderDefinition | None") -> Dialect | None:
        """This deployment's wire vocabulary, or ``None`` when it has none.

        Args:
            provider_def: The provider's catalog entry, already resolved by the
                dispatch branch.

        Returns:
            The resolved :class:`Dialect`, or ``None`` for a client built
            without a definition — a direct construction outside the factory,
            which keeps the pre-ADR-0145 behaviour.
        """
        if self.model_def is None:
            return None
        return self.model_def.resolve_dialect(provider_def)

    def dialect_for_role(self, role: "ModelRole") -> Dialect | None:
        """This client's resolved wire vocabulary (ADR-0149 D6).

        Exposed because the sub-agent's forced-synthesis call must know, *before*
        it dispatches, whether to keep its ``tools`` array and pin
        ``tool_choice="none"`` or to drop the array — the difference between a
        cached prefix and a full re-prefill on the last call a capped worker
        makes. The resolution otherwise happens privately inside the dispatch
        branches, after the decision has already been taken.

        Args:
            role: The role this caller is dispatching as. A client is bound to one
                deployment at construction, so this does not select the
                deployment — it is the caller naming its own role, kept in the
                signature so the ADR's `dialect_for_role(role)` seam reads the
                same at every call site and so a future multi-deployment client
                needs no signature change. It is recorded on the resolution log
                line and nothing else.

        Returns:
            The resolved :class:`Dialect`, or ``None`` for a client built without
            a definition — a direct construction outside the factory. Callers
            pass that ``None`` straight to
            :func:`~personal_agent.llm_client.models.synthesis_retains_tools`,
            which decides what an unresolved dialect means.
        """
        from personal_agent.config import load_model_config  # noqa: PLC0415

        provider_def = load_model_config().providers.get(self.provider)
        return self._resolve_dialect(provider_def)

    def _forwards_effort_natively(self) -> bool:
        """Whether litellm's own map already carries ``reasoning_effort`` for this model.

        ADR-0145 D3b splits the two questions litellm's map used to answer at
        once. *Whether* to send the declared effort is now the dialect's
        decision alone. This asks only *which kwarg carries it*: an SDK-mapped
        provider needs nothing extra because litellm's transformation is the
        wire, while a pass-through provider needs the escape hatch. Measured
        (FRE-1430 F8): ``openai/gpt-5.4-mini`` answers ``True`` here and
        ``ovhcloud/Qwen3.8-27B`` answers ``None``.

        Returns:
            ``True`` only when litellm positively reports support. An unknown
            model returns ``False``, so the escape hatch is attached — the safe
            direction, because it forwards a declaration that would otherwise
            be dropped.
        """
        from personal_agent.llm_client.reasoning import (  # noqa: PLC0415
            provider_reasoning_support,
        )

        return provider_reasoning_support(self.model_id, self.provider) is True

    @property
    def supports_forced_tool_use(self) -> bool:
        """Whether this deployment accepts a forced ``tool_choice`` (FRE-1647).

        Read from litellm's own map, the same record that makes litellm refuse a
        forced choice client-side. Measured offline on litellm 1.106.0 and 1.114.2:
        ``claude-sonnet-5-5`` is ``False``, ``claude-haiku-5-5`` is ``True``, and
        ``claude-sonnet-5`` has no key.

        Returns:
            ``False`` only when this provider's map entry holds
            ``supports_forced_tool_use: False``. An unknown model, a missing key, or a
            bare-id entry that belongs to another provider returns ``True``, which keeps
            the forced request that every deployment sent before FRE-1647.
        """
        import litellm  # noqa: PLC0415

        table: dict[str, Any] = getattr(litellm, "model_cost", {})
        # litellm keys Anthropic models by the bare id only (see lookup_model_pricing).
        # The bare-id fallback is accepted only for this client's own provider, so a
        # local or OVH model whose id equals another provider's cannot inherit its flag.
        entry: dict[str, Any] = table.get(self._litellm_model) or {}
        if not entry:
            bare = table.get(self.model_id) or {}
            if bare.get("litellm_provider") == self.provider:
                entry = bare
        return entry.get("supports_forced_tool_use") is not False

    def _apply_undeclared_effort(
        self,
        litellm_kwargs: dict[str, Any],
        call_site_effort: str | None,
        *,
        role: "ModelRole",
        trace_id: str,
    ) -> None:
        """Deliver a reasoning effort for a deployment that declares no dialect.

        The pre-ADR-0145 rule, kept for exactly the case the ADR keeps it for: a
        client constructed outside the catalog, where nothing declares what the
        model accepts. litellm's capability map is the only oracle available, so
        it stays the oracle here and nowhere else.

        Args:
            litellm_kwargs: The call's keyword arguments, updated in place.
            call_site_effort: The effort a caller passed, if any.
            role: The model role, for the log line.
            trace_id: The call's trace id.
        """
        from personal_agent.llm_client.reasoning import (  # noqa: PLC0415
            provider_reasoning_support,
        )

        effort = call_site_effort if call_site_effort is not None else self.reasoning_effort
        if effort is None:
            return
        if provider_reasoning_support(self.model_id, self.provider) is None:
            # litellm holds no capability record for this model, so it would
            # reject EVERY reasoning parameter — including `thinking`. That is
            # an infrastructure condition, not a configuration error: the map is
            # fetched from GitHub at import, and a host whose egress reaches the
            # provider but not GitHub lands here with a config file that was
            # verified in CI and never changed. Dropping every background
            # producer's call over it is disproportionate, so the declared depth
            # is omitted and the omission is made loud instead of silent — which
            # is the property FRE-1007 actually cares about.
            log.error(
                "reasoning_declaration_undeliverable",
                model=self._litellm_model,
                declared_reasoning_effort=effort,
                reason="litellm_has_no_capability_record_for_model",
                remedy="ensure the litellm model cost map is reachable at import",
                role=role.value,
                trace_id=trace_id,
                component="litellm_client",
            )
            return
        litellm_kwargs["reasoning_effort"] = effort

    @property
    def mode_name(self) -> str | None:
        """The catalog mode this client requests (FRE-1815).

        Returns:
            The mode name, or ``None`` for a client built without a catalog definition.
        """
        return self._mode_name()

    def _mode_name(self) -> str | None:
        """Return the catalog mode this client requests (ADR-0157 D8).

        ``with_requested_mode`` writes a requested mode into the definition's
        ``default_mode``, so that field is the mode the call resolves.

        Returns:
            The mode name, or ``None`` for a client built without a catalog definition.
        """
        return self.model_def.default_mode if self.model_def is not None else None

    def _configured_inference_server(self) -> str | None:
        """Return the inference server that this client's provider entry names (FRE-1972).

        Returns:
            ``llama.cpp`` or ``splash``, or ``None`` when the provider names none.
        """
        from personal_agent.config import load_model_config  # noqa: PLC0415

        provider_def = load_model_config().providers.get(self.provider)
        return provider_def.server if provider_def is not None else None

    @counts_role_outcome
    async def respond(
        self,
        role: ModelRole,
        messages: list[dict[str, Any]],
        *,
        trace_ctx: TraceContext,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
        max_retries: int | None = None,
        reasoning_effort: str | None = None,
        previous_response_id: str | None = None,
        priority: InferencePriority | None = None,
        priority_timeout: float | None = None,
        prompt_identity: PromptIdentity | None = None,
        progress_sink: GenerationProgress | None = None,
        delta_sink: DeltaSink | None = None,
        cache_tail: bool = False,
        disable_thinking: bool = False,
        **kwargs: Any,
    ) -> LLMResponse:
        """Make an LLM call via LiteLLM to any cloud provider.

        LiteLLM handles message/tool format conversion transparently.
        This method adds budget checking, cost recording, and telemetry.

        Args:
            role: Model role (used for telemetry; model is fixed at construction).
            messages: OpenAI-format messages (LiteLLM converts to provider format).
            tools: OpenAI-format tool definitions (LiteLLM converts as needed).
            tool_choice: Tool selection strategy.
            response_format: Response format constraint (JSON mode, etc.).
            system_prompt: System prompt prepended as a system message.
            max_tokens: Max output tokens override (defaults to self.max_tokens).
            temperature: Temperature override.
            timeout_s: Request timeout in seconds.
            max_retries: Number of retries on transient errors.
            reasoning_effort: Reasoning effort hint (provider-specific, passed through).
            trace_ctx: Trace context for telemetry.
            previous_response_id: Ignored for cloud providers (stateless API).
            priority: Inference priority tier for the re-homed concurrency
                controller (ADR-0141 D3). Every provider that dispatches
                through this client — local and cloud alike — acquires a
                slot; this decides scheduling order when requests compete for
                the same provider's or deployment's ceiling. ``None`` (the
                default) uses ``self.default_priority`` — the role binding's
                own rank (ADR-0145 D7) — rather than always favoring
                ``USER_FACING`` regardless of which role is calling.
            priority_timeout: Max seconds to wait for a concurrency slot.
                ``None`` waits forever.
            prompt_identity: Identity of the prompt sent on this call (ADR-0078
                D1/D4). When None, a fallback is derived so the emitted
                ``model_call_completed`` always carries prompt identity fields.
            progress_sink: Mutable sink a caller uses to recover partial
                streamed content if it cancels this call from the outside
                (FRE-1379) — see :class:`~personal_agent.llm_client.types.GenerationProgress`.
                Populated only on the local-placement streaming path; ignored
                for cloud placement, which makes one blocking call with no
                partial state to report.
            delta_sink: Synchronous callback that receives each streamed delta as
                ``(kind, text)``, ``kind`` being ``"content"`` or ``"reasoning"``
                (FRE-675, see :data:`~personal_agent.llm_client.types.DeltaSink`).
                Only the user-facing primary call passes one. Called only on the
                local-placement streaming path; ignored for cloud placement, which
                makes one blocking call and has no deltas to forward.
            cache_tail: Mark the last message as an Anthropic prompt-cache
                breakpoint, for an agent's tool loop (FRE-1808, see
                :func:`_apply_anthropic_cache_control`). Ignored by every other
                provider and by local placement.
            disable_thinking: Send the call with thinking off (FRE-1808). Only the
                ``anthropic_adaptive`` dialect has a lever: the catalog's ``effort`` is
                replaced by ``thinking: {"type": "disabled"}``. Any other dialect ignores it.
            **kwargs: Additional provider-specific parameters passed to litellm.

        Returns:
            Normalized LLMResponse.

        Raises:
            ValueError: If weekly cloud budget is exceeded.
            TypeError: If ``role`` is not a ``ModelRole`` member (FRE-1037 —
                fail closed rather than surfacing an incidental ``AttributeError``
                on ``role.value`` deeper in the call).
            LLMClientError: On API failure after retries.
            InferenceSlotTimeout: If ``priority_timeout`` expires before a
                concurrency slot is available (ADR-0141 D3).
        """
        from personal_agent.llm_client.types import ModelRole as _ModelRole

        if not isinstance(role, _ModelRole):
            raise TypeError(f"role must be a ModelRole, got {type(role).__name__}: {role!r}")

        # ADR-0145 D7: an omitted priority defers to the role binding's own rank
        # (self.default_priority), never a hardcoded USER_FACING — a call site
        # that DOES pass one (e.g. the existing BACKGROUND-priority producers)
        # still overrides it, unchanged.
        effective_priority = priority if priority is not None else self.default_priority

        if self.fallback_from is not None:
            # FRE-2048: one event per switched call, so that trial data can tell a fallback turn
            # from a turn on the Mac. The stored cost row and turn already name this deployment.
            log.info(
                "model_fallback_call",
                from_deployment=self.fallback_from,
                to_deployment=self.model_key,
                role=role.value,
                trace_id=str(trace_ctx.trace_id),
            )

        from personal_agent.llm_client.types import LLMClientError
        from personal_agent.llm_client.types import LLMResponse as LLMResponseType
        from personal_agent.llm_client.types import ToolCall as ToolCallType

        if self._is_local:
            return await self._respond_local(
                role=role,
                messages=messages,
                trace_ctx=trace_ctx,
                tools=tools,
                tool_choice=tool_choice,
                response_format=response_format,
                system_prompt=system_prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout_s=timeout_s,
                max_retries=max_retries,
                prompt_identity=prompt_identity,
                priority=effective_priority,
                priority_timeout=priority_timeout,
                progress_sink=progress_sink,
                delta_sink=delta_sink,
            )

        effective_max_tokens = max_tokens or self.max_tokens
        trace_id = str(trace_ctx.trace_id)

        # ── Settings + cost tracking ──────────────────────────────────────
        # FRE-988: the shared singleton holds one pooled connection for the
        # process's lifetime; connect() is idempotent, so this is a cheap
        # no-op once the pool exists rather than a fresh asyncpg pool per call.
        from personal_agent.config.settings import get_settings
        from personal_agent.llm_client.cost_tracker import get_cost_tracker_service

        _settings = get_settings()
        cost_tracker = get_cost_tracker_service()
        await cost_tracker.connect()

        # Prepend system prompt as a system message if provided
        api_messages = list(messages)
        if system_prompt:
            api_messages = [{"role": "system", "content": system_prompt}, *api_messages]

        # Sanitise tool_call / tool_result consistency before dispatch (FRE-237).
        from personal_agent.llm_client.history_sanitiser import sanitise_messages

        api_messages, _ = sanitise_messages(api_messages, trace_id=trace_id)

        # Resolve credential + base URL from the provider's catalog entry
        # (ADR-0121 Layer 1) instead of a provider-name branch (FRE-1155): the
        # old if/elif covered only anthropic and openai, so every other
        # provider dispatched with no credential and no declared base_url.
        # OVH's anonymous-access allowance (2 req/min vs 400 authenticated)
        # let that through invisibly until a rate limit surfaced it live.
        from personal_agent.config import load_model_config  # noqa: PLC0415

        provider_def = load_model_config().providers.get(self.provider)

        # Fails closed rather than dispatching unauthenticated (FRE-1155
        # decision) — both when the provider isn't in the catalog at all (no
        # way to know its auth policy; reachable via
        # second_brain.entity_extraction.ExtractionModelOverride, which
        # doesn't validate its provider string against the catalog) and when
        # a declared auth_env resolves empty. Mirrors how
        # is_provider_available() already treats a missing credential as
        # unselectable, and embeddings.py's identical guard for the same
        # catalog field (memory/embeddings.py:_get_embedding_config).
        if provider_def is None:
            raise LLMClientError(
                f"provider {self.provider!r} is not declared in the model "
                "catalog (config/models.yaml); refusing to dispatch without "
                "a known auth policy for it."
            )

        # ── Egress guard, layer 1 (ADR-0141 D2.1) ─────────────────────────
        # Route-independent pre-dispatch check, owns the exception type: some
        # litellm provider routes wrap a hook exception without `from e`
        # (verified for the Anthropic handler against litellm 1.98.0), making
        # the cause chain unreliable, so the type guarantee never depends on
        # unwrapping. Checked against a declared base_url when the catalog
        # overrides one, else a known default host — never fed into
        # litellm_kwargs["api_base"] (would risk a byte-mismatch against
        # litellm's own undocumented per-provider default URL and silently
        # break real dispatch). Layer 2 below still blocks the connection
        # regardless of which host litellm actually resolves to.

        resolved_guard = self._egress_guard or get_domain_guard()
        _egress_check_url = provider_def.base_url or _KNOWN_DEFAULT_HOSTS.get(self.provider)
        if _egress_check_url is not None:
            check_egress_or_raise(_egress_check_url, guard=resolved_guard, trace_id=trace_id)

        api_key: str | None = None
        if provider_def.auth_env:
            resolved_key = getattr(_settings, provider_def.auth_env, None)
            if not resolved_key:
                raise LLMClientError(
                    f"provider {self.provider!r} declares auth_env "
                    f"{provider_def.auth_env!r}, which is unset. Refusing to "
                    "dispatch unauthenticated."
                )
            api_key = str(resolved_key)

        # Build litellm call kwargs
        litellm_kwargs: dict[str, Any] = {
            "model": self._litellm_model,
            "messages": api_messages,
            "max_tokens": effective_max_tokens,
        }
        if api_key:
            litellm_kwargs["api_key"] = api_key

        # ── Egress guard, layer 2 (ADR-0141 D2.1/D2.2) ────────────────────
        # Per-route injected hook, owns no-connection depth: covers URLs the
        # SDK/handler constructs internally and redirect hops. Two mechanisms
        # in scope today (verified against litellm 1.98.0): the OpenAI-SDK
        # route (litellm's client= kwarg must be an AsyncOpenAI instance —
        # anything else is used directly if passed, so building our own with
        # a guarded http_client= is sufficient) and the AsyncHTTPHandler
        # route (anthropic's dedicated handler, and ovhcloud's generic
        # base_llm_http_handler — both isinstance-check client= against
        # AsyncHTTPHandler and silently drop anything else). A provider in
        # neither set fails closed rather than dispatching unguarded.
        litellm_kwargs["client"] = _build_guarded_client(
            self.provider, provider_def.base_url, api_key, resolved_guard
        )
        if provider_def.base_url:
            litellm_kwargs["api_base"] = provider_def.base_url
        if tools:
            litellm_kwargs["tools"] = tools
        if tool_choice is not None:
            litellm_kwargs["tool_choice"] = tool_choice
        if response_format is not None:
            litellm_kwargs["response_format"] = response_format
        # ── The parameter block (ADR-0145 D3a) ────────────────────────────
        # The declared mode first, then the call site over it. FRE-766 wired the
        # per-call hint and FRE-1007 put the declaration beneath it; the order is
        # unchanged, because an explicit argument is a deliberate override of the
        # declaration rather than a competitor to it. What changes is where the
        # declaration comes from: the dialect, on both branches, instead of the
        # local branch only.
        dialect = self._resolve_dialect(provider_def)
        if dialect is not None and self.model_def is not None:
            litellm_kwargs.update(_dialect_params(dialect, self.model_def.resolve_mode()))
        litellm_kwargs.update(
            _gate_call_site_params(
                dialect,
                {
                    # `temperature` is a named parameter of respond(), so it can
                    # never also arrive in **kwargs — Python refuses the
                    # duplicate. The other samplers have no named parameter and
                    # were accepted-then-discarded before this change.
                    **{
                        name: kwargs.get(name)
                        for name in _CALL_SITE_SAMPLERS
                        if name != "temperature"
                    },
                    "temperature": temperature,
                    "reasoning_effort": reasoning_effort,
                },
                model_id=self.model_id,
            )
        )
        if dialect is None:
            self._apply_undeclared_effort(
                litellm_kwargs, reasoning_effort, role=role, trace_id=trace_id
            )
        elif "reasoning_effort" in litellm_kwargs and not self._forwards_effort_natively():
            # litellm's provider map has no `reasoning_effort` for ovhcloud at the
            # provider level and cannot become right (FRE-1430 F8): the list is
            # OpenAIGPTConfig's base list and the ovhcloud transformation adds
            # nothing to it. This kwarg is the escape hatch litellm's own error
            # text documents, and F9 measured the provider honouring the value
            # once it is forwarded.
            litellm_kwargs["allowed_openai_params"] = ["reasoning_effort"]
        if disable_thinking and dialect is Dialect.ANTHROPIC_ADAPTIVE:
            # litellm maps `reasoning_effort` onto `thinking: adaptive` + `output_config`. Both go,
            # and the explicit off value takes their place.
            litellm_kwargs.pop("reasoning_effort", None)
            litellm_kwargs["thinking"] = {"type": "disabled"}
        if (
            self.provider in _CATALOG_DECLARED_TOOL_PROVIDERS
            and self.model_def is not None
            and self.model_def.supports_function_calling
        ):
            allowed = litellm_kwargs.setdefault("allowed_openai_params", [])
            allowed.extend(
                name
                for name in ("tools", "tool_choice")
                if name in litellm_kwargs and name not in allowed
            )
        if timeout_s is not None:
            litellm_kwargs["timeout"] = timeout_s
        if max_retries is not None:
            litellm_kwargs["num_retries"] = max_retries
        # FRE-1625: both run on the assembled request, before the cost gate.
        # FRE-1627: a bridged request on a provider with a guarded Responses
        # route takes it; any other bridged request is still refused. The
        # translation runs here too, so an unmapped key also fails before the
        # gate (the Anthropic decoration below never applies to this route).
        _gate_model_effort_domain(self.model_def, dialect, litellm_kwargs)
        responses_request: dict[str, Any] | None = None
        if self.provider in _RESPONSES_ROUTE_PROVIDERS and routes_to_responses(litellm_kwargs):
            responses_request = to_responses_request(
                litellm_kwargs, client=_guarded_async_http_handler(resolved_guard)
            )
        else:
            _refuse_unguarded_responses_bridge(litellm_kwargs, trace_id=trace_id)

        # Anthropic prompt caching — eliminates re-processing of static system prompt
        # and tool list on every turn after the first (cache write: ~$0.30/MTok,
        # cache hit: ~$0.03/MTok vs $3.00/MTok uncached).
        if self.provider == "anthropic":
            litellm_kwargs.setdefault("extra_headers", {})["anthropic-beta"] = (
                "prompt-caching-2024-07-31"
            )
            # FRE-473: decorate request-local copies so cache_control markers never
            # mutate caller-owned messages/tools (which the executor persists into
            # session history). The wire payload carries the markers; the saved
            # conversation stays provider-neutral.
            wire_messages, wire_tools = _decorated_anthropic_copy(
                api_messages,
                litellm_kwargs.get("tools"),
                frozen_layout=True,  # sole layout since FRE-941 retired the A/B flag (ADR-0081 §D2)
                cache_tail=cache_tail,
            )
            litellm_kwargs["messages"] = wire_messages
            if wire_tools is not None:
                litellm_kwargs["tools"] = wire_tools

        # ── Cost Check Gate (ADR-0065 D1) ─────────────────────────────────
        # Atomic reservation in front of every paid call. Replaces the
        # advisory weekly check that produced the 2026-04-30 cap-overshoot
        # incident: the gate's SELECT … FOR UPDATE serialises concurrent
        # reservers, raises BudgetDenied with a structured payload when any
        # cap would be exceeded, and is reconciled to the actual cost via
        # commit/refund below.
        from personal_agent.config.setting_overrides import current_overrides  # noqa: PLC0415
        from personal_agent.cost_gate import (  # noqa: PLC0415 — lazy to avoid cycle
            BudgetDenied,
            get_default_gate,
            load_budget_config,
        )
        from personal_agent.cost_gate.policy import apply_budget_overrides  # noqa: PLC0415
        from personal_agent.llm_client.cost_estimator import (  # noqa: PLC0415
            estimate_reservation_for_call,
        )

        gate = get_default_gate()
        # A stored role estimate wins over the file (FRE-1724).
        budget_config = apply_budget_overrides(load_budget_config(), current_overrides())
        reservation_amount = estimate_reservation_for_call(
            role=self.budget_role,
            model=self._litellm_model,
            messages=api_messages,
            max_tokens=effective_max_tokens,
            config=budget_config,
            trace_id=trace_ctx.trace_id,
        )
        try:
            reservation_id = await gate.reserve(
                role=self.budget_role,
                amount=reservation_amount,
                trace_id=UUID(trace_ctx.trace_id),
                session_id=UUID(trace_ctx.session_id) if trace_ctx.session_id else None,
                # Turn-level call — no sub-agent task_id reaches this layer
                # (mirrors the route_traces convention: task_id NULL = turn-level).
                task_id=None,
            )
        except BudgetDenied:
            log.warning(
                "litellm_request_budget_denied",
                model=self._litellm_model,
                trace_id=trace_id,
                role=role.value,
                budget_role=self.budget_role,
                reservation_amount_usd=float(reservation_amount),
            )
            raise

        start_time = time.monotonic()
        started_at = datetime.now(timezone.utc)
        # FRE-1683 (ADR-0159 D5.10): every cancellation point between the reserve and the final
        # commit settles the reservation now, never at the reaper's TTL. `dispatched` is set just
        # before the request can leave the process; `settled` once a branch has settled.
        dispatched = False
        settled = False

        # ADR-0129 D3 / FRE-1067: the model-call span wraps ONLY the provider
        # call + response parsing (through usage extraction) — deliberately
        # narrower than the full function, matching the pre-existing
        # start_time/elapsed stopwatch boundary exactly. Budget-gate
        # settlement and the durable cost_tracker write below are real I/O
        # unrelated to model-call duration; including them would make the
        # span's duration diverge from api_costs.latency_ms beyond ADR-0129
        # AC-4's 10% reconciliation tolerance. span_id is captured before the
        # `with` exits so emit_model_call_completed can use it further down.
        try:
            async with get_inference_concurrency_controller().request_slot(
                role=self.model_key,
                priority=effective_priority,
                timeout=priority_timeout,
                trace_id=trace_id,
            ):
                with model_call_span(
                    role=role.value, model=self._telemetry_model, provider=self.provider
                ) as _model_span:
                    span_id = format(_model_span.get_span_context().span_id, "016x")
                    # ADR-0074 §I2: canonical model_call_started emission.
                    emit_model_call_started(
                        log=log,
                        role=role.value,
                        model=self._telemetry_model,
                        endpoint=self.provider,
                        provider=self.provider,
                        trace_ctx=trace_ctx,
                        span_id=span_id,
                        extra={
                            "budget_role": self.budget_role,
                            "reservation_amount_usd": float(reservation_amount),
                            "max_tokens": effective_max_tokens,
                        },
                    )
                    # Both routes return a chat ModelResponse, read below through
                    # litellm's dynamic attributes (usage, tool_calls), which its
                    # stubs do not declare.
                    response: Any
                    dispatched = True
                    try:
                        if responses_request is not None:
                            response = await aresponses_as_chat(responses_request)
                        else:
                            response = await litellm.acompletion(**litellm_kwargs)
                    except asyncio.CancelledError:
                        # FRE-973: a turn-level wall-clock deadline (asyncio.wait_for in the
                        # executor's step_llm_call) cancels this call directly. CancelledError
                        # is a BaseException, not an Exception, so it would otherwise skip the
                        # except Exception below entirely and leak this reservation until the
                        # cost-gate reaper sweeps it at TTL. FRE-1733: the request may have reached
                        # the provider, which can still bill it, so commit the estimate and do not
                        # refund. This can overcount a call that the provider did not bill. Then
                        # propagate the cancellation — never swallow it.
                        # FRE-1683: shielded, so a second cancel cannot abandon the commit.
                        settled = True
                        try:
                            await asyncio.shield(
                                gate.commit(
                                    reservation_id,
                                    reservation_amount,
                                    trace_id=trace_id,
                                    session_id=trace_ctx.session_id,
                                )
                            )
                        except Exception as commit_exc:  # noqa: BLE001
                            log.error(
                                "litellm_commit_after_cancel_failed",
                                trace_id=trace_id,
                                session_id=trace_ctx.session_id,
                                reservation_id=str(reservation_id),
                                error=str(commit_exc),
                            )
                        else:
                            log.warning(
                                "litellm_cancelled_call_committed_estimate",
                                model=self._litellm_model,
                                budget_role=self.budget_role,
                                reservation_id=str(reservation_id),
                                estimate_usd=float(reservation_amount),
                                note="can overcount a call that the provider did not bill",
                                trace_id=trace_id,
                                session_id=trace_ctx.session_id,
                            )
                        raise
                    except Exception as e:
                        # Refund the reservation so the counter doesn't leak headroom.
                        settled = True
                        try:
                            await asyncio.shield(gate.refund(reservation_id, trace_id=trace_id))
                        except Exception as refund_exc:  # noqa: BLE001
                            log.error(
                                "litellm_refund_after_failure_failed",
                                trace_id=trace_id,
                                session_id=trace_ctx.session_id,
                                reservation_id=str(reservation_id),
                                error=str(refund_exc),
                            )
                        log.error(
                            "litellm_request_failed",
                            model=self._litellm_model,
                            trace_id=trace_id,
                            session_id=trace_ctx.session_id,
                            error=str(e),
                            exc_info=True,
                        )
                        account_error = _provider_account_error(e, self.provider)
                        if account_error is not None:
                            raise account_error from e
                        raise LLMClientError(f"LiteLLM call failed: {e}") from e

                    elapsed = time.monotonic() - start_time
                    latency_ms = int(elapsed * 1000)

                    # Extract response data (litellm returns OpenAI-format ModelResponse)
                    choice = response.choices[0]
                    message = choice.message
                    content: str = message.content or ""

                    # Parse tool calls
                    tool_calls: list[ToolCall] = []
                    if message.tool_calls:
                        for tc in message.tool_calls:
                            tool_calls.append(
                                ToolCallType(
                                    id=tc.id or str(uuid4()),
                                    name=tc.function.name,
                                    arguments=tc.function.arguments,
                                )
                            )

                    # Usage — extract base tokens plus provider-specific cache fields
                    usage: dict[str, Any] = {}
                    if response.usage:
                        usage = {
                            "prompt_tokens": response.usage.prompt_tokens,
                            "completion_tokens": response.usage.completion_tokens,
                            "total_tokens": response.usage.total_tokens,
                        }

                        # Anthropic: explicit cache_control headers → cache_creation / cache_read fields
                        cache_read = getattr(response.usage, "cache_read_input_tokens", None)
                        cache_write = getattr(response.usage, "cache_creation_input_tokens", None)
                        if cache_read is not None:
                            usage["cache_read_input_tokens"] = cache_read
                        if cache_write is not None:
                            usage["cache_creation_input_tokens"] = cache_write

                        # OpenAI: automatic server-side caching → prompt_tokens_details.cached_tokens
                        # (gpt-4o, gpt-4o-mini, o1, and newer models; no client headers needed).
                        # FRE-1638: litellm reports an Anthropic cache read in BOTH fields, with
                        # the same value — so the details count is a fallback, never an addend.
                        prompt_details = getattr(response.usage, "prompt_tokens_details", None)
                        if prompt_details is not None and not usage.get("cache_read_input_tokens"):
                            openai_cached = getattr(prompt_details, "cached_tokens", None)
                            if openai_cached is not None and openai_cached > 0:
                                # Use the same field so the log line is uniform across providers
                                usage["cache_read_input_tokens"] = openai_cached

                        # FRE-766: reasoning-token count from the reasoning models (GPT-5 family
                        # via litellm). Defensive across shapes — completion_tokens_details may be a
                        # provider object (attribute) or a dict; left absent (never 0/None-forced)
                        # when the provider omits it (e.g. Claude adaptive thinking) so the eval
                        # never treats "missing" as "zero reasoning".
                        completion_details = getattr(
                            response.usage, "completion_tokens_details", None
                        )
                        if completion_details is not None:
                            reasoning_tokens = (
                                completion_details.get("reasoning_tokens")
                                if isinstance(completion_details, dict)
                                else getattr(completion_details, "reasoning_tokens", None)
                            )
                            if reasoning_tokens is not None:
                                usage["reasoning_tokens"] = reasoning_tokens

                    _model_span.set_attribute(
                        gen_ai.GEN_AI_USAGE_INPUT_TOKENS, usage.get("prompt_tokens", 0)
                    )
                    _model_span.set_attribute(
                        gen_ai.GEN_AI_USAGE_OUTPUT_TOKENS, usage.get("completion_tokens", 0)
                    )
        except InferenceSlotTimeout:
            # A slot wait timing out (priority_timeout) raises before the
            # async-with body ever runs, so the acompletion()-scoped refund
            # handlers below never fire. Without this, the reservation made
            # above leaks until the cost-gate reaper sweeps it at TTL.
            # FRE-1683: shielded, so a cancel during the refund cannot abandon it.
            settled = True
            try:
                await asyncio.shield(gate.refund(reservation_id, trace_id=trace_id))
            except Exception as refund_exc:  # noqa: BLE001
                log.error(
                    "litellm_refund_after_slot_timeout_failed",
                    trace_id=trace_id,
                    session_id=trace_ctx.session_id,
                    reservation_id=str(reservation_id),
                    error=str(refund_exc),
                )
            raise
        except asyncio.CancelledError:
            # FRE-1683: a cancel in the slot wait (no request sent) refunds. A cancel after the
            # request left (in the slot's exit) commits the estimate, as FRE-1733 does. Shielded,
            # so a second cancel cannot abandon the settlement.
            if not settled:
                try:
                    if dispatched:
                        await asyncio.shield(
                            gate.commit(
                                reservation_id,
                                reservation_amount,
                                trace_id=trace_id,
                                session_id=trace_ctx.session_id,
                            )
                        )
                    else:
                        await asyncio.shield(gate.refund(reservation_id, trace_id=trace_id))
                except Exception as settle_exc:  # noqa: BLE001
                    log.error(
                        "litellm_settle_after_cancel_failed",
                        trace_id=trace_id,
                        session_id=trace_ctx.session_id,
                        reservation_id=str(reservation_id),
                        dispatched=dispatched,
                        error=str(settle_exc),
                    )
            raise

        # Cost tracking — reconcile via litellm.completion_cost(), guarded so an
        # unmapped dated response id can't silently commit $0 (ADR-0101 §8b AC-11).
        from personal_agent.llm_client.cost_estimator import actual_cost_for_response

        cost = float(
            actual_cost_for_response(
                response=response, model=self._litellm_model, trace_id=trace_id
            )
        )

        # Settle the reservation against the actual cost. Always commit (even
        # at $0) so the reservation row transitions out of `active` and the
        # reaper doesn't refund it.
        from decimal import Decimal as _Decimal  # noqa: PLC0415 — local alias

        try:
            # FRE-1683: shielded, so a cancel here (a caller's deadline) cannot abandon the
            # transaction and leave the reservation active until the reaper expires it.
            await asyncio.shield(
                gate.commit(
                    reservation_id,
                    _Decimal(str(cost)),
                    trace_id=trace_id,
                    session_id=trace_ctx.session_id,
                )
            )
        except Exception as commit_exc:  # noqa: BLE001
            # If the commit fails (DB hiccup), we'd rather log loudly than
            # silently lose the actual-cost adjustment. The reaper will sweep
            # the reservation when its TTL expires.
            log.error(
                "litellm_commit_failed",
                trace_id=trace_id,
                session_id=trace_ctx.session_id,
                reservation_id=str(reservation_id),
                cost=cost,
                error=str(commit_exc),
            )

        if cost > 0:
            # ADR-0074 / FRE-376 Phase 4: trace_ctx is non-optional and
            # carries a guaranteed UUID trace_id. session_id is still
            # nullable for system-tagged paths (probes, scheduler ticks
            # via SystemTraceContext) — in that case we log loudly and
            # skip cost recording rather than raise, so the chat turn
            # keeps working with degraded attribution.
            session_id_str = trace_ctx.session_id
            if session_id_str is None:
                log.error(
                    "cost_record_missing_identity",
                    model=self._litellm_model,
                    trace_id=trace_id,
                    trace_kind=trace_ctx.kind,
                    reason="trace_ctx_missing_session_id",
                )
            else:
                try:
                    await cost_tracker.record_api_call(
                        provider=self.provider,
                        # Match the canonical model_call_completed string
                        # (ADR-0121 T4 / AC-8) rather than the bare model id —
                        # a cost row and its telemetry counterpart must name
                        # the same model for the same call.
                        model=self._telemetry_model,
                        input_tokens=usage.get("prompt_tokens", 0),
                        output_tokens=usage.get("completion_tokens", 0),
                        cost_usd=cost,
                        trace_id=UUID(trace_id),
                        session_id=UUID(session_id_str),
                        purpose=self.budget_role,
                        latency_ms=latency_ms,
                        cache_read_input_tokens=usage.get("cache_read_input_tokens"),
                        cache_creation_input_tokens=usage.get("cache_creation_input_tokens"),
                    )
                except Exception as record_exc:  # noqa: BLE001
                    # Non-fatal — but the failure should not be silent any
                    # more. ADR-0074 makes identity load-bearing; anything
                    # that prevents the row from landing is operationally
                    # interesting and worth a log line.
                    log.error(
                        "cost_record_failed",
                        model=self._litellm_model,
                        trace_id=trace_id,
                        error=str(record_exc),
                    )

        response_id: str | None = getattr(response, "id", None)

        # ADR-0074 §I2: canonical model_call_completed emission. Reuses span_id
        # minted at started emit so a single span threads through the call.
        _cost_usd: float | None = round(cost, 6) if cost else None
        _input_tokens = usage.get("prompt_tokens")
        _output_tokens = usage.get("completion_tokens")
        _total_tokens = usage.get("total_tokens")
        _cache_read = usage.get("cache_read_input_tokens")
        _cache_creation = usage.get("cache_creation_input_tokens")
        # FRE-1008: hashes the actual api_messages/tools sent above, not
        # system_prompt twice — see prompt_identity.py.
        _identity = prompt_identity or derive_fallback_prompt_identity(
            f"role.{role.value}",
            system_prompt=system_prompt,
            request_messages=api_messages,
            tools=tools,
        )
        # FRE-1465: usage["reasoning_tokens"] is already left absent (never 0)
        # by the FRE-766 extraction above when the provider omits it — carry
        # that same absence into the emit rather than writing a null.
        _reasoning_tokens = usage.get("reasoning_tokens")
        _extra: dict[str, Any] = {
            "cost_usd": _cost_usd,
            "tool_calls": len(tool_calls),
            "cache_creation_input_tokens": _cache_creation,
            # FRE-989: parity with model_call_started, which has carried the
            # budget lane since the gate landed. A completed event that
            # reports cost_usd without naming the lane it was billed to
            # cannot answer a per-role cost question on its own.
            "budget_role": self.budget_role,
            # ADR-0157 D8: the catalog mode of the call.
            "mode": self._mode_name(),
        }
        if _reasoning_tokens is not None:
            _extra["reasoning_tokens"] = _reasoning_tokens
        if self.provider == "anthropic":
            # Cheaply derived from litellm's normalized message shape — a
            # presence flag only, never the thinking text itself (AC-5).
            _extra["anthropic_thinking_present"] = bool(
                getattr(message, "thinking_blocks", None)
                or getattr(message, "reasoning_content", None)
            )
        emit_model_call_completed(
            log=log,
            role=role.value,
            model=self._telemetry_model,
            endpoint=self.provider,
            provider=self.provider,
            trace_ctx=trace_ctx,
            span_id=span_id,
            input_tokens=_input_tokens,
            output_tokens=_output_tokens,
            prompt_identity=_identity,
            total_tokens=_total_tokens,
            cache_read_tokens=_cache_read,
            # FRE-1588: litellm sets a non-streamed ModelResponse's model and
            # system_fingerprint from the provider's own response body.
            system_fingerprint=_reported_str(getattr(response, "system_fingerprint", None)),
            response_model=_reported_str(getattr(response, "model", None)),
            extra=_extra,
        )
        # FRE-1614: the arguments this call handed to litellm, one file per
        # completed call. Off = one attribute read.
        if prompt_debug.capture_enabled():
            await prompt_debug.capture_model_call(
                trace_ctx=trace_ctx,
                role=role.value,
                model=self._telemetry_model,
                provider=self.provider,
                placement="cloud",
                started_at=started_at,
                duration_ms=latency_ms,
                request=litellm_kwargs,
                usage=usage,
            )

        return LLMResponseType(
            role="assistant",
            content=content,
            tool_calls=tool_calls,
            reasoning_trace=None,
            usage=usage,
            response_id=response_id,
            cost_usd=_cost_usd or 0.0,
            # Surfaced so a caller can tell a reply cut off at the ceiling from a
            # complete one (FRE-996). Reachable via `raw` before this, which meant in
            # practice nobody read it and truncation arrived disguised as a parse error.
            finish_reason=choice.finish_reason,
            # ADR-0150 D1: a constrained (response_format) call's decline, surfaced
            # from the provider message where one exists. Absent on every ordinary
            # response and on a provider/SDK version that does not carry the field.
            refusal=getattr(message, "refusal", None),
            raw=response.model_dump() if hasattr(response, "model_dump") else {},
        )

    def _build_local_request(
        self,
        *,
        role: ModelRole,
        messages: list[dict[str, Any]],
        trace_id: str,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        response_format: dict[str, Any] | None,
        system_prompt: str | None,
        max_tokens: int | None,
        temperature: float | None,
        timeout_s: float | None,
        max_retries: int | None,
    ) -> _LocalRequest:
        """Assemble the litellm request of a local-placement call (ADR-0141 T2).

        The one builder of the local wire request. The real call (``_respond_local``) and the
        prefix warm-up (``prefill_only``, FRE-1815) both use it, so the warm-up cannot send a
        different prompt start from the one that a turn sends.

        Args:
            role: Model role, for logging.
            messages: OpenAI-format messages.
            trace_id: Trace id for logging and the egress guard.
            tools: OpenAI-format tool definitions, or None.
            tool_choice: Tool selection strategy, or None.
            response_format: Structured-output constraint, or None.
            system_prompt: Prepended as a system message when given.
            max_tokens: Output cap override; None uses the deployment's declared cap.
            temperature: Override; None uses the deployment's declared value.
            timeout_s: Generation-budget override; None uses the deployment's default.
            max_retries: Retry budget; None uses ``settings.llm_max_retries``.

        Returns:
            The request and the values that the caller needs to send it.

        Raises:
            LLMClientError: The provider or the endpoint is not declared.
            EgressBlockedError: When the endpoint is blocklisted (ADR-0132).
        """
        from personal_agent.config import load_model_config  # noqa: PLC0415
        from personal_agent.config.settings import get_settings  # noqa: PLC0415
        from personal_agent.llm_client.adapters import normalise_tool_call_indices  # noqa: PLC0415
        from personal_agent.llm_client.history_sanitiser import sanitise_messages  # noqa: PLC0415
        from personal_agent.llm_client.models import ToolCallingStrategy  # noqa: PLC0415
        from personal_agent.llm_client.types import LLMClientError  # noqa: PLC0415

        assert self.model_def is not None  # guaranteed by __init__ for local placement
        model_def = self.model_def

        provider_def = load_model_config().providers.get(self.provider)
        if provider_def is None:
            raise LLMClientError(
                f"provider {self.provider!r} is not declared in the model "
                "catalog (config/models.yaml); refusing to dispatch."
            )

        # The deployment's own endpoint wins over the provider default: one
        # provider can front several backends (the 8502/8503 split this ADR's
        # own finding was masked by).
        api_base = model_def.endpoint or provider_def.base_url
        if not api_base:
            raise LLMClientError(
                f"local deployment {self.model_id!r} resolves no endpoint — "
                "neither the deployment nor provider "
                f"{self.provider!r} declares one."
            )

        # ── Egress guard, layer 1 (ADR-0141 D2.1) ─────────────────────────
        # Route-independent and owns the exception type. Layer 2 (the guarded
        # http_client inside the injected AsyncOpenAI) is attached below and
        # additionally covers redirect hops and SDK-constructed URLs.
        resolved_guard = self._egress_guard or get_domain_guard()
        check_egress_or_raise(api_base, guard=resolved_guard, trace_id=trace_id)

        settings = get_settings()

        # ── Request assembly ──────────────────────────────────────────────
        request_messages = list(messages)
        if system_prompt:
            request_messages.insert(0, {"role": "system", "content": system_prompt})
        # FRE-237 — tool_call / tool_result consistency before dispatch.
        request_messages, _ = sanitise_messages(request_messages, trace_id=trace_id)
        # Some OpenAI-compatible backends reject a historical tool call with no
        # `index`; the raw-httpx builder back-filled it and so must this path.
        request_messages = normalise_tool_call_indices(request_messages)

        # Strategy-aware tool filtering (ADR-0032). The orchestrator should
        # already have stripped tools for a non-native strategy; this is the
        # safety net that keeps a tools array away from a chat template that
        # cannot render one.
        if tools and model_def.effective_tool_strategy is not ToolCallingStrategy.NATIVE:
            log.warning(
                "tools_filtered_by_strategy",
                model=self.model_id,
                role=role.value,
                tools_count=len(tools),
                strategy=model_def.effective_tool_strategy.value,
                reason="Tools stripped — model strategy is not NATIVE",
                trace_id=trace_id,
            )
            tools = None
            tool_choice = None

        # FRE-1971: every tool of a local request is strict. A turn, a sub-agent, the session
        # summary and the prefix warm-up all build their request here, so the one place sets it
        # and the warm-up sends the start that a turn sends. `request.tools` (hashed into
        # `wire_start_hash`) is the strict form too.
        tools = _strict_tools(tools)

        # `model_def.default_timeout` is the same field `default_timeout_seconds`
        # reports, so the number the sub-agent layer sized its outer deadline against
        # (FRE-1444) is the number enforced here.
        effective_timeout_s = (
            timeout_s if timeout_s is not None else float(model_def.default_timeout)
        )
        effective_max_retries = max_retries if max_retries is not None else settings.llm_max_retries
        local_mode = model_def.resolve_mode()
        effective_max_tokens = max_tokens if max_tokens is not None else self.max_tokens

        # ── The parameter block (ADR-0145 D3a) ────────────────────────────
        # Same builder and same gate as the cloud branch. This branch keeps only
        # its transport differences: streaming, the split httpx timeout, and the
        # local error taxonomy.
        # A local deployment that declares no dialect falls back to
        # `llamacpp_qwen`, which is what the block this replaced always built:
        # `_local_extra_body` was the llama.cpp vocabulary by construction, for
        # every local placement. The fallback preserves that exactly rather than
        # sending an empty block to a backend that has always been given one.
        dialect = self._resolve_dialect(provider_def) or Dialect.LLAMACPP_QWEN
        declared_params = _dialect_params(dialect, local_mode)
        declared_params.update(
            _gate_call_site_params(dialect, {"temperature": temperature}, model_id=self.model_id)
        )
        if dialect in (Dialect.LLAMACPP_QWEN, Dialect.LLAMACPP_QWEN4, Dialect.LLAMACPP_NEMOCHONK):
            # FRE-1488. Until generation starts, the only byte this call receives
            # is llama-server's 30 s SSE ping, and a request field
            # (`sse_ping_interval: -1`) can remove it. `return_progress` makes
            # the server emit `prompt_progress` chunks from the start of prefill,
            # which keeps the Cloudflare gap bound (125 s) from firing on a cold
            # prefill. The field is stream-only on the server. That is why it is
            # set here, where `"stream": True` is set below, and not in
            # `_dialect_params`, which the non-streaming cloud branch also uses.
            # It is sent only on the llama.cpp vocabulary: no other dialect
            # declares it. MTPLX accepts and ignores the other llama.cpp-only
            # keys in this block (config/models.yaml); this key is not verified
            # there, and MTPLX would then keep only the ping.
            declared_params["extra_body"]["return_progress"] = True

        litellm_kwargs: dict[str, Any] = {
            "model": self._litellm_model,
            "messages": request_messages,
            "api_base": api_base,
            "client": _build_guarded_client(self.provider, api_base, None, resolved_guard),
            # Streaming keeps the connection alive byte-by-byte, which is what
            # avoids Cloudflare 524s on long local generations; include_usage
            # is what makes llama-server / vLLM emit the usage block at all.
            "stream": True,
            "stream_options": {"include_usage": True},
            # The role timeout is a GENERATION budget. Handing it to litellm as
            # a bare float would apply it to connect, write and pool as well,
            # so an unreachable tunnel would hang a turn for the full 600s
            # instead of failing in 10.
            "timeout": httpx.Timeout(
                connect=_LOCAL_NON_READ_TIMEOUT_S,
                read=effective_timeout_s,
                write=_LOCAL_NON_READ_TIMEOUT_S,
                pool=_LOCAL_NON_READ_TIMEOUT_S,
            ),
            # One retry budget, not two: our budget becomes litellm's, and we
            # run no loop of our own. Measured against litellm 1.98.0, this
            # costs `2 * num_retries + 1` transport requests — more than the
            # `num_retries + 1` the raw-httpx loop issued, which is why the
            # background producers' `max_retries=0` (exactly one request) is
            # asserted at the transport rather than assumed.
            "num_retries": effective_max_retries,
            "retry_policy": _LOCAL_RETRY_POLICY,
            # `extra_body` is flattened into the top level of the request JSON
            # by the SDK; the rest are ordinary litellm kwargs.
            **declared_params,
        }
        if effective_max_tokens is not None:
            # Omitted entirely when the catalog declares none (ADR-0141 D5):
            # on llama.cpp the completion budget includes thinking, so a
            # default cap would truncate answers, not just bound them.
            litellm_kwargs["max_tokens"] = effective_max_tokens
        if response_format is not None:
            litellm_kwargs["response_format"] = response_format
        if tools:
            litellm_kwargs["tools"] = tools
            litellm_kwargs["tool_choice"] = tool_choice if tool_choice else "auto"
            if model_def.parallel_tool_calls:
                litellm_kwargs["parallel_tool_calls"] = True
        # FRE-1625 (Codex review): the same two checks as the cloud path, because this is a
        # second dispatch site. The global Responses flag or a `responses/` id prefix would
        # route this call to the bridge that drops the guarded client.
        _gate_model_effort_domain(self.model_def, dialect, litellm_kwargs)
        _refuse_unguarded_responses_bridge(litellm_kwargs, trace_id=trace_id)
        return _LocalRequest(
            litellm_kwargs=litellm_kwargs,
            api_base=api_base,
            request_messages=request_messages,
            tools=tools,
            timeout_s=effective_timeout_s,
            max_retries=effective_max_retries,
            max_tokens=effective_max_tokens,
        )

    def _wire_start_hash(self, request: _LocalRequest) -> str:
        """Hash the start of a built local request (FRE-1955).

        Args:
            request: The request from :meth:`_build_local_request`.

        Returns:
            The ``wire_start_hash`` of the request.
        """
        extra_body = request.litellm_kwargs.get("extra_body") or {}
        template_kwargs = extra_body.get("chat_template_kwargs")
        if template_kwargs is None and "reasoning_effort" in extra_body:
            # FRE-2020: the Glimmer template writes its top-level effort into the system block, so
            # an effort change moves the start of the prompt like a chat_template_kwargs change.
            template_kwargs = {"reasoning_effort": extra_body["reasoning_effort"]}
        return derive_wire_start_hash(
            deployment=self.model_key,
            request_messages=request.request_messages,
            tools=request.tools,
            chat_template_kwargs=template_kwargs,
        )

    def wire_start_hash(
        self,
        *,
        messages: list[dict[str, Any]],
        system_prompt: str | None,
        tools: list[dict[str, Any]] | None,
        trace_id: str,
    ) -> str:
        """Return the ``wire_start_hash`` of the request that a call with these inputs sends.

        Builds the request with :meth:`_build_local_request`, as a turn and
        :meth:`prefill_only` do, and sends nothing (FRE-1955).

        Args:
            messages: OpenAI-format messages.
            system_prompt: The static system prompt.
            tools: The tool definitions.
            trace_id: The trace id, for logging and the egress guard.

        Returns:
            The hash.

        Raises:
            LLMClientError: This client is not a local-placement client.
        """
        from personal_agent.llm_client.types import LLMClientError, ModelRole  # noqa: PLC0415

        if not self._is_local:
            raise LLMClientError("wire_start_hash is for a local-placement deployment")
        request = self._build_local_request(
            role=ModelRole.PRIMARY,
            messages=messages,
            trace_id=trace_id,
            tools=tools,
            tool_choice=None,
            response_format=None,
            system_prompt=system_prompt,
            max_tokens=1,
            temperature=None,
            timeout_s=None,
            max_retries=0,
        )
        return self._wire_start_hash(request)

    async def prefill_only(
        self,
        *,
        messages: list[dict[str, Any]],
        system_prompt: str | None,
        tools: list[dict[str, Any]] | None,
        trace_id: str,
        timeout_s: float,
        priority: str | None = None,
    ) -> PrefillResult:
        """Read a prompt on the local model server and generate one token (FRE-1815).

        The request is the one that a real call sends, built by the same
        :meth:`_build_local_request`, with ``max_tokens`` 1. The server reads the whole prompt
        and keeps it in its cache. This call emits no ``model_call_completed`` event, takes no
        concurrency slot, and registers no in-flight record: it is not a turn. The caller logs
        it as a warm-up and bounds it.

        Args:
            messages: OpenAI-format messages. One short user message is enough.
            system_prompt: The static system prompt.
            tools: The tool definitions.
            trace_id: The warm-up's own trace id, for the propagation header.
            timeout_s: The wall-clock bound in seconds.
            priority: The scheduling tier that the router reads from the body (``foreground``,
                ``normal`` or ``background``), or ``None`` to send none (FRE-2033). Only the
                early read of a conversation on Splash sets it. The router answers HTTP 400
                for any other value.

        Returns:
            What the server reported: the prompt size and the tokens that it reused.

        Raises:
            LLMClientError: This client is not a local-placement client.
            TimeoutError: The server did not answer within ``timeout_s``.
        """
        from personal_agent.llm_client.types import LLMClientError, ModelRole  # noqa: PLC0415

        if not self._is_local:
            raise LLMClientError("prefill_only is for a local-placement deployment")
        request = self._build_local_request(
            role=ModelRole.PRIMARY,
            messages=messages,
            trace_id=trace_id,
            tools=tools,
            tool_choice=None,
            response_format=None,
            system_prompt=system_prompt,
            max_tokens=1,
            temperature=None,
            timeout_s=timeout_s,
            max_retries=0,
        )
        kwargs = dict(request.litellm_kwargs)
        if priority is not None:
            # `extra_body` is flattened into the top level of the request JSON. The dict is
            # copied: the one in the request is built per call, but it is not ours to change.
            kwargs["extra_body"] = {**(kwargs.get("extra_body") or {}), "priority": priority}
        # No session header: the span of the warm-up must not join a session's turn table.
        # The trace id joins it to the ``prefix_warmup_*`` events.
        kwargs["extra_headers"] = {"X-Trace-Id": trace_id}
        prompt_tokens = 0
        cached_tokens = 0
        async with asyncio.timeout(request.timeout_s):
            stream: Any = await litellm.acompletion(**kwargs)
            try:
                async for chunk in stream:
                    usage = chunk.model_dump().get("usage") or {}
                    if usage:
                        prompt_tokens = int(usage.get("prompt_tokens") or 0)
                        details = usage.get("prompt_tokens_details") or {}
                        cached_tokens = int(details.get("cached_tokens") or 0)
            finally:
                await _safe_aclose_stream(stream)
        return PrefillResult(prompt_tokens=prompt_tokens, cached_tokens=cached_tokens)

    async def _respond_local(
        self,
        *,
        role: ModelRole,
        messages: list[dict[str, Any]],
        trace_ctx: TraceContext,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        response_format: dict[str, Any] | None,
        system_prompt: str | None,
        max_tokens: int | None,
        temperature: float | None,
        timeout_s: float | None,
        max_retries: int | None,
        prompt_identity: PromptIdentity | None,
        priority: InferencePriority,
        priority_timeout: float | None,
        progress_sink: GenerationProgress | None,
        delta_sink: DeltaSink | None = None,
    ) -> LLMResponse:
        """Dispatch a local-placement call through litellm (ADR-0141 T2).

        Kept separate from the cloud body rather than branching through it.
        The two paths agree on almost nothing below the transport — the cost
        gate, the parameter vocabulary, the response shape and the error
        taxonomy all differ — so interleaving them would produce a method
        where every second line is a placement test, and would put the cloud
        path (which this ticket does not change) at risk on every edit.

        What this path preserves from the deleted raw-httpx client, per
        ADR-0141 D7: the egress guard, the catalog sampler parameters, the
        `cache_prompt` flag, two-shape reasoning extraction, the unconditional
        text tool-call fallback, streaming, the four propagation headers, the
        role timeout, the history sanitiser, and the error taxonomy. What it
        deliberately does not do is touch the cost gate: local inference is
        self-hosted and free, and a Postgres round-trip has no business on the
        hot turn path.

        Args:
            role: Model role, for telemetry.
            messages: OpenAI-format messages.
            trace_ctx: Trace context for telemetry and header propagation.
            tools: OpenAI-format tool definitions, or None.
            tool_choice: Tool selection strategy, or None.
            response_format: Structured-output constraint, or None.
            system_prompt: Prepended as a system message when given.
            max_tokens: Output cap override. ``None`` falls back to the
                deployment's declared cap, which may itself be absent.
            temperature: Override; ``None`` uses the deployment's declared value.
            timeout_s: Generation-budget override; ``None`` uses the deployment's
                ``default_timeout``. Enforced two ways (FRE-1379): as the httpx
                read timeout (gap between bytes) and, separately, as a wall-clock
                bound on the whole post-slot-acquisition call — a steadily
                streaming response trips the read timeout only on a stall, so the
                wall-clock bound is what actually terminates it at this value.
            max_retries: Retry budget; ``None`` uses ``settings.llm_max_retries``.
                ``0`` means exactly one request: it also turns off the one
                retry after a transport reset while the stream is read (FRE-1602).
            prompt_identity: Identity of the prompt (ADR-0078 D1/D4).
            priority: Inference priority tier for the re-homed concurrency
                controller (ADR-0141 D3). Controls scheduling order when
                multiple requests compete for the GPU deployment's slot.
            priority_timeout: Max seconds to wait for a concurrency slot.
                ``None`` waits forever.
            progress_sink: Mutable sink updated per streamed chunk so a caller
                that cancels this call from the outside can still recover
                partial content, token count, and generation-only elapsed time
                (FRE-1379). ``None`` skips the bookkeeping.
            delta_sink: Synchronous callback for each streamed delta, as
                ``(kind, text)`` (FRE-675). A sink that raises is turned off for
                the rest of the call. ``None`` forwards nothing.

        Returns:
            Normalized LLMResponse.

        Raises:
            LLMTimeout: On a read timeout, or when the wall-clock generation
                budget (``timeout_s``) is exceeded.
            LLMRateLimit: On HTTP 429.
            LLMServerError: On HTTP 5xx.
            LLMConnectionError: When the local server cannot be reached.
            LLMInvalidResponse: When the aggregated response cannot be adapted.
            LLMClientError: On any other dispatch failure.
            EgressBlockedError: When the endpoint is blocklisted (ADR-0132).
            InferenceSlotTimeout: If ``priority_timeout`` expires before a
                concurrency slot is available.
        """
        from personal_agent.llm_client.adapters import (  # noqa: PLC0415
            _aggregate_streaming_chunks,
            adapt_chat_completions_response,
        )
        from personal_agent.llm_client.types import LLMTimeout  # noqa: PLC0415

        trace_id = str(trace_ctx.trace_id)
        request = self._build_local_request(
            role=role,
            messages=messages,
            trace_id=trace_id,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout_s=timeout_s,
            max_retries=max_retries,
        )
        litellm_kwargs = request.litellm_kwargs
        api_base = request.api_base
        request_messages = request.request_messages
        tools = request.tools
        effective_timeout_s = request.timeout_s
        effective_max_retries = request.max_retries
        effective_max_tokens = request.max_tokens

        # FRE-1815: a real user-facing call is never delayed by a prefix warm-up. The warm-up
        # holds no concurrency slot, but it holds one slot of the model server, so it is
        # cancelled here. A primary call also records that it uses this prompt start.
        warm_state = get_prefix_warm_state()
        if priority <= InferencePriority.USER_FACING:
            warm_state.cancel_warmups(self.model_key)
        wire_start_hash = self._wire_start_hash(request)
        if prompt_identity is not None and prompt_identity.callsite == "orchestrator.primary":
            warm_state.note_real_primary_call(
                self.model_key, self._mode_name(), trace_ctx.session_id
            )

        async with get_inference_concurrency_controller().request_slot(
            role=self.model_key,
            priority=priority,
            timeout=priority_timeout,
            trace_id=trace_id,
        ):
            with model_call_span(
                role=role.value, model=self.model_id, provider=self.provider
            ) as _model_span:
                span_id = format(_model_span.get_span_context().span_id, "016x")
                # FRE-1433: the in-flight registry keys on this id, so it must differ per
                # call. A non-recording span (no SDK tracer installed) formats as sixteen
                # zeroes, which two concurrent calls would share and then remove from
                # under each other.
                inflight_span_id = (
                    span_id if _model_span.get_span_context().is_valid else uuid4().hex[:16]
                )
                inflight = get_inflight_registry()

                # All four propagation headers (ADR-0141 D7): W3C traceparent plus
                # the legacy trio slm_server still reads. inject() reads the active
                # context — the model-call span opened just above.
                propagation_carrier: dict[str, str] = {}
                inject(propagation_carrier)
                request_headers: dict[str, str] = {
                    "X-Trace-Id": trace_id,
                    "X-Span-Id": span_id,
                    **propagation_carrier,
                }
                # FRE-1925: an evaluation deployment prefixes every session id.
                from personal_agent.config.settings import get_settings  # noqa: PLC0415

                session_header = session_header_value(
                    trace_ctx.session_id, prefix=get_settings().llm_session_id_prefix
                )
                if session_header:
                    request_headers["X-Session-Id"] = session_header
                litellm_kwargs["extra_headers"] = request_headers

                emit_model_call_started(
                    log=log,
                    role=role.value,
                    model=self._telemetry_model,
                    endpoint=api_base,
                    provider=self.provider,
                    trace_ctx=trace_ctx,
                    span_id=span_id,
                    extra={"max_tokens": effective_max_tokens},
                )

                started_at = datetime.now(timezone.utc)
                dispatch_start = time.monotonic()
                try:
                    attempts = 0
                    # FRE-675: one failure turns the caller's sink off for the whole call.
                    live_sink = delta_sink
                    # FRE-1379: bounds BOTH stream creation (acompletion()) and
                    # consumption in one wall-clock budget, from slot acquisition —
                    # the httpx read timeout below only catches a stalled connection
                    # (gap between bytes), which a steadily streaming response never
                    # trips. asyncio.timeout() (not wait_for) so its own expiry is
                    # distinguishable from an externally triggered cancel: the former
                    # surfaces as TimeoutError on exit, the latter still propagates as
                    # CancelledError.
                    # FRE-1602: the retry below runs inside this one budget, so a
                    # retry never extends the bound the caller sized its outer
                    # deadline against.
                    async with asyncio.timeout(effective_timeout_s):
                        while True:
                            attempts += 1
                            stream: Any = None
                            chunks: list[dict[str, Any]] = []
                            # FRE-1433 (ADR-0144 D4): stamped at dispatch, so a call that
                            # receives nothing has an age. One record per attempt, removed
                            # by the `finally` below on every exit. Nothing can raise
                            # between this line and the `try`.
                            inflight_key = inflight.register(inflight_span_id, attempts)
                            try:
                                stream = await litellm.acompletion(**litellm_kwargs)
                                async for chunk in stream:
                                    # Any chunk is a sign of life — reasoning and prefill
                                    # reports included. Separate from the content fold below.
                                    # Only chunks that litellm yields reach this line. It drops
                                    # a role-only delta after the first chunk (FRE-1738).
                                    inflight.touch(inflight_key)
                                    dumped = chunk.model_dump()
                                    if progress_sink is not None:
                                        _update_generation_progress(progress_sink, dumped)
                                    if live_sink is not None and not _forward_stream_delta(
                                        live_sink, dumped
                                    ):
                                        live_sink = None
                                    chunks.append(dumped)
                                break
                            except Exception as read_exc:
                                # FRE-1602: a transport reset while the stream is read —
                                # a Cloudflare tunnel drop, with the origin finishing
                                # the request. `stream is None` means the failure came
                                # before the response, which litellm's own budget has
                                # already retried. `effective_max_retries < 1` is a
                                # caller's "exactly one request" (the background
                                # producers). The request is sent unchanged, so the
                                # server's prompt cache turns the retry into a cache
                                # hit. CancelledError is not an Exception and the
                                # caller's wall-clock TimeoutError is not a reset, so
                                # neither reaches the retry.
                                shape = (
                                    _stream_transport_error_shape(read_exc)
                                    if stream is not None
                                    else None
                                )
                                if (
                                    shape is None
                                    or effective_max_retries < 1
                                    or attempts >= _LOCAL_STREAM_ATTEMPTS
                                ):
                                    raise
                                log.warning(
                                    MODEL_CALL_RETRIED,
                                    role=role.value,
                                    model=self._telemetry_model,
                                    endpoint=api_base,
                                    provider=self.provider,
                                    error_shape=shape,
                                    error=str(read_exc),
                                    attempt=attempts + 1,
                                    max_attempts=_LOCAL_STREAM_ATTEMPTS,
                                    trace_id=trace_id,
                                    session_id=trace_ctx.session_id,
                                    span_id=span_id,
                                )
                                # The discarded attempt's text must reach neither the
                                # reply (`chunks` is per attempt) nor the caller's sink,
                                # which an outer timeout would otherwise read as the
                                # partial (ADR-0149 D3).
                                if progress_sink is not None:
                                    progress_sink.content = ""
                                    progress_sink.generation_started_monotonic = None
                                # FRE-675: a caller that streamed that text on drops it too.
                                if live_sink is not None and not _announce_restart(live_sink):
                                    live_sink = None
                            finally:
                                # First, so a slow close can never leave a dead record that
                                # reads as a live stall.
                                inflight.remove(inflight_key)
                                # Best-effort: an unclosed stream on a cancelled/timed-out
                                # call would otherwise leak into the cached guarded
                                # httpx.AsyncClient (process-lifetime connection pool).
                                await _safe_aclose_stream(stream)
                    response_data = _aggregate_streaming_chunks(chunks)
                    # Reasoning extraction (both shapes) and the unconditional text
                    # tool-call fallback both live in this adapter, which is why the
                    # local path aggregates into its shape rather than reading
                    # litellm's ModelResponse directly.
                    llm_response = adapt_chat_completions_response(response_data)
                except asyncio.CancelledError:
                    raise
                except TimeoutError as exc:
                    mapped: Exception = LLMTimeout(
                        f"Local generation exceeded its {effective_timeout_s:.1f}s "
                        "wall-clock budget"
                    )
                    log.error(
                        MODEL_CALL_ERROR,
                        role=role.value,
                        model=self._telemetry_model,
                        endpoint=api_base,
                        provider=self.provider,
                        error_type=type(mapped).__name__,
                        error=str(mapped),
                        trace_id=trace_id,
                        session_id=trace_ctx.session_id,
                        span_id=span_id,
                    )
                    raise mapped from exc
                except Exception as exc:
                    mapped = _map_local_dispatch_error(exc, self.model_id)
                    log.error(
                        MODEL_CALL_ERROR,
                        role=role.value,
                        model=self._telemetry_model,
                        endpoint=api_base,
                        provider=self.provider,
                        error_type=type(mapped).__name__,
                        error=str(mapped),
                        trace_id=trace_id,
                        session_id=trace_ctx.session_id,
                        span_id=span_id,
                    )
                    raise mapped from exc

                usage = llm_response["usage"]
                input_tokens = usage.get("prompt_tokens", 0)
                output_tokens = usage.get("completion_tokens", 0)
                # KV-cache reuse via the OpenAI-standard
                # usage.prompt_tokens_details.cached_tokens (== llama-server's
                # timings.cache_n). ADR-0141 D6.4 makes this the corroborating
                # field for cache_prompt delivery.
                prompt_details = usage.get("prompt_tokens_details") or {}
                cached_tokens = prompt_details.get("cached_tokens") or 0

                _model_span.set_attribute(gen_ai.GEN_AI_USAGE_INPUT_TOKENS, input_tokens)
                _model_span.set_attribute(gen_ai.GEN_AI_USAGE_OUTPUT_TOKENS, output_tokens)

                # FRE-1008: derived from what was actually sent — the sanitised,
                # index-normalised messages and the strategy-filtered tools, not
                # the caller's originals.
                identity = prompt_identity or derive_fallback_prompt_identity(
                    f"role.{role.value}",
                    system_prompt=system_prompt,
                    request_messages=request_messages,
                    tools=tools,
                )
                # FRE-1465 AC-3: local dialect's own half of reasoning
                # visibility — a length, never the trace text itself (AC-5).
                _reasoning_trace = llm_response.get("reasoning_trace") or ""
                emit_model_call_completed(
                    log=log,
                    role=role.value,
                    model=self._telemetry_model,
                    endpoint=api_base,
                    provider=self.provider,
                    trace_ctx=trace_ctx,
                    span_id=span_id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    prompt_identity=identity,
                    total_tokens=usage.get("total_tokens") or (input_tokens + output_tokens),
                    cache_read_tokens=cached_tokens if cached_tokens > 0 else None,
                    # FRE-1588: the build llama.cpp reported on its chunks,
                    # carried by the aggregator into `raw`.
                    system_fingerprint=_reported_str(
                        (llm_response.get("raw") or {}).get("system_fingerprint")
                    ),
                    # Always None on this path, deliberately. litellm replaces
                    # each streamed chunk's `model` with the requested model
                    # (streaming_handler.py: `model_response.model = self.model`),
                    # so the engine's own value is unobservable here. Recording
                    # the echo would write configuration into a field that
                    # claims to be the response's. Measured on litellm 1.98.0.
                    response_model=None,
                    # FRE-1972: the server that the provider entry names. It is configuration,
                    # recorded beside the reported build, and it fills no reported field.
                    inference_server=self._configured_inference_server(),
                    extra={
                        "tool_calls": len(llm_response["tool_calls"]),
                        "reasoning_content_chars": len(_reasoning_trace),
                        # FRE-1602: 1 for a clean call, 2 after a transport retry.
                        "attempts": attempts,
                        # ADR-0157 D8: the catalog mode of the call.
                        "mode": self._mode_name(),
                        # FRE-1955: the hash of the wire start (system prompt, tools and
                        # template kwargs). ``prompt_static_prefix_hash`` holds no tool text.
                        "wire_start_hash": wire_start_hash,
                    },
                )
                duration_ms = int((time.monotonic() - dispatch_start) * 1000)

        # FRE-1955: the call succeeded, so the server has read this start. Confirm it in the
        # record only when it is the one that the check at gateway start computed for the owner's
        # own form. A probe turn, a turn with a revealed tool and the turn of another user send
        # other starts, so they never reach the record. A failed or cancelled call never gets here.
        if (
            prompt_identity is not None
            and prompt_identity.callsite == "orchestrator.primary"
            and warm_state.expected_start(self.model_key, self._mode_name()) == wire_start_hash
            and get_prefix_start_record().get(self.model_key, self._mode_name()) != wire_start_hash
        ):
            await asyncio.to_thread(
                get_prefix_start_record().put,
                self.model_key,
                self._mode_name(),
                wire_start_hash,
            )

        # FRE-1614: after the slot is released, so the file write never holds the
        # deployment's concurrency slot.
        if prompt_debug.capture_enabled():
            await prompt_debug.capture_model_call(
                trace_ctx=trace_ctx,
                role=role.value,
                model=self._telemetry_model,
                provider=self.provider,
                placement="local",
                started_at=started_at,
                duration_ms=duration_ms,
                request=litellm_kwargs,
                usage=usage,
            )

        return llm_response
