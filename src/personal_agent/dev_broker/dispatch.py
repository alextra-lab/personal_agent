"""The broker's one dispatch path (ADR-0159 D5.2, ADR-0141 D1-D2; FRE-1683).

Every model call goes through ``LiteLLMClient`` under the budget role ``dev_agent``. The client
reserves the call on the cost gate and applies the egress guard. The broker process sets that guard
to allow the hosts of the providers that its models name, and no other host (see
:func:`personal_agent.dev_broker.server.check_egress_guard`).

The route speaks the OpenAI chat format to the agent. For each provider, litellm and the client
translate it: Anthropic Messages (tool_use and tool_result blocks, with prompt-cache markers),
the OpenAI Responses API for Sol with tools, and chat completions for Scaleway (FRE-1808).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from personal_agent.llm_client.models import Dialect
from personal_agent.llm_client.types import LLMResponse, ModelRole
from personal_agent.telemetry.trace import TraceContext

if TYPE_CHECKING:
    from personal_agent.llm_client.litellm_client import LiteLLMClient

#: The JSON values that a chat request carries.
JsonObject = Mapping[str, object]


@dataclass(frozen=True)
class ModelRequest:
    """The fields of an agent's request that the broker forwards.

    Attributes:
        model_key: The catalog key of the model.
        messages: OpenAI-format messages.
        tools: OpenAI-format tool definitions, or ``None``.
        tool_choice: The tool choice, or ``None``.
        temperature: The temperature, or ``None``.
        max_tokens: The clamped output-token limit.
        thinking_off: Send the call with thinking off (Sonnet, when the thinking blocks of the
            last tool turn are not available, see :mod:`personal_agent.dev_broker.thinking`).
        timeout_seconds: The client's wall-clock bound for this call, or ``None`` for the model's
            own ``default_timeout``. A call to a local model sets it to the broker's local deadline
            (FRE-1983), because the catalog's value is shorter than a full output takes.
    """

    model_key: str
    messages: Sequence[JsonObject]
    tools: Sequence[JsonObject] | None
    tool_choice: str | JsonObject | None
    temperature: float | None
    max_tokens: int
    thinking_off: bool = False
    timeout_seconds: float | None = None


class Dispatcher(Protocol):
    """Sends one model call."""

    async def dispatch(self, request: ModelRequest, trace_ctx: TraceContext) -> LLMResponse:
        """Send ``request`` and return the provider's answer.

        Args:
            request: The forwarded request.
            trace_ctx: The job's trace context.

        Returns:
            The normalized response.
        """
        ...


#: The longest wait for an inference slot. A wait that runs out raises ``InferenceSlotTimeout``
#: before anything is sent, so the call is released at zero and the agent can retry.
SLOT_TIMEOUT_SECONDS = 10.0


def refuses_temperature(client: LiteLLMClient) -> bool:
    """Whether the model's dialect rejects a call-site ``temperature``.

    ``LiteLLMClient`` raises ``DialectParameterRejected`` for a sampler that the dialect refuses
    (ADR-0145 D2). An OpenAI-compatible agent can send a temperature on every call, so the broker
    drops it for these models: a refusal would fail every call. The catalog mode owns the sampler.

    - ``anthropic_adaptive`` (Sonnet 5) has no sampler at all.
    - ``llamacpp_qwen``, ``llamacpp_qwen4``, ``llamacpp_nemochonk`` and ``splash_glimmer`` accept
      a temperature, but the mode's sampler is the one that the model card names (Qwen4 thinking:
      temperature 1.0, top_p 0.95), and the gateway sends that. OpenCode 2.2.5 and 2.6.6 send no temperature for a model id with ``qwen`` in it (measured
      on the pinned image, FRE-1864; again on 2.6.6, FRE-1934). The drop keeps it that way if a later OpenCode sends one,
      which would replace the card's value.
    - ``openai_gpt5`` accepts one only at reasoning effort ``none``. The decision follows the
      effort that the mode resolves to: any other value, or none declared, drops the temperature.

    Args:
        client: A ``LiteLLMClient`` built by the factory.

    Returns:
        True when the broker must not forward the agent's temperature.
    """
    dialect = client.dialect_for_role(ModelRole.DEV_AGENT)
    if dialect in (
        Dialect.ANTHROPIC_ADAPTIVE,
        Dialect.LLAMACPP_QWEN,
        Dialect.LLAMACPP_QWEN4,
        Dialect.LLAMACPP_NEMOCHONK,
        Dialect.SPLASH_GLIMMER,
    ):
        return True
    if dialect is not Dialect.OPENAI_GPT5:
        return False
    effort = client.model_def.resolve_mode().reasoning_effort if client.model_def else None
    return effort != "none"


def forces_no_tool_choice(client: LiteLLMClient) -> bool:
    """Whether the model's dialect refuses a forced tool choice.

    Anthropic refuses ``tool_choice`` of ``any`` or a named tool while thinking is on. The adaptive
    dialect thinks unless the call is sent with ``thinking_off``, so a forced choice is mapped to
    ``auto`` while thinking is on: the model still sees the tools.

    Args:
        client: A ``LiteLLMClient`` built by the factory.

    Returns:
        True when ``required`` and a named function must become ``auto``.
    """
    return client.dialect_for_role(ModelRole.DEV_AGENT) is Dialect.ANTHROPIC_ADAPTIVE


class LiteLLMDispatcher:
    """Dispatch through ``LiteLLMClient`` with the ``dev_agent`` budget role."""

    def __init__(self, model_keys: Sequence[str]) -> None:
        """Build one client per model, at startup, so a factory error stops the broker early.

        Args:
            model_keys: The catalog keys that the broker serves.

        Raises:
            ValueError: If a key is unknown to the catalog.
        """
        from personal_agent.llm_client.factory import get_llm_client_for_key  # noqa: PLC0415

        self._clients = {
            key: get_llm_client_for_key(key, budget_role="dev_agent") for key in model_keys
        }
        self._no_temperature = frozenset(
            key for key, client in self._clients.items() if refuses_temperature(client)
        )
        self._no_forced_choice = frozenset(
            key for key, client in self._clients.items() if forces_no_tool_choice(client)
        )

    async def dispatch(self, request: ModelRequest, trace_ctx: TraceContext) -> LLMResponse:
        """Send ``request`` through its model's client.

        Args:
            request: The forwarded request.
            trace_ctx: The job's trace context.

        Returns:
            The normalized response.
        """
        response: LLMResponse = await self._clients[request.model_key].respond(
            role=ModelRole.DEV_AGENT,
            messages=[dict(message) for message in request.messages],
            trace_ctx=trace_ctx,
            tools=None if request.tools is None else [dict(tool) for tool in request.tools],
            tool_choice=self._tool_choice(request),
            temperature=None if request.model_key in self._no_temperature else request.temperature,
            max_tokens=request.max_tokens,
            timeout_s=request.timeout_seconds,
            priority_timeout=SLOT_TIMEOUT_SECONDS,
            # An agent's tool loop grows by two messages on every call. Mark the tail, so that
            # Anthropic reads the earlier part from its cache (other providers ignore it).
            cache_tail=True,
            disable_thinking=request.thinking_off,
        )
        return response

    def _tool_choice(self, request: ModelRequest) -> str | dict[str, object] | None:
        choice = request.tool_choice
        if (
            choice is not None
            and choice != "none"
            and request.model_key in self._no_forced_choice
            and not request.thinking_off  # Anthropic accepts a forced choice with thinking off.
        ):
            return "auto" if choice == "required" or isinstance(choice, Mapping) else choice
        return dict(choice) if isinstance(choice, Mapping) else choice
