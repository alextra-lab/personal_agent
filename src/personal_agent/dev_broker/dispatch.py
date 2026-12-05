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
    """

    model_key: str
    messages: Sequence[JsonObject]
    tools: Sequence[JsonObject] | None
    tool_choice: str | JsonObject | None
    temperature: float | None
    max_tokens: int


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
    - ``openai_gpt5`` accepts one only at reasoning effort ``none``. Sol's reasoning cannot be off.

    Args:
        client: A ``LiteLLMClient`` built by the factory.

    Returns:
        True when the broker must not forward the agent's temperature.
    """
    dialect = client.dialect_for_role(ModelRole.DEV_AGENT)
    if dialect is Dialect.ANTHROPIC_ADAPTIVE:
        return True
    domain = client.model_def.reasoning_effort_domain if client.model_def is not None else None
    return dialect is Dialect.OPENAI_GPT5 and domain is not None and "none" not in domain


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
            tool_choice=(
                dict(request.tool_choice)
                if isinstance(request.tool_choice, Mapping)
                else request.tool_choice
            ),
            temperature=None if request.model_key in self._no_temperature else request.temperature,
            max_tokens=request.max_tokens,
            priority_timeout=SLOT_TIMEOUT_SECONDS,
            # An agent's tool loop grows by two messages on every call. Mark the tail, so that
            # Anthropic reads the earlier part from its cache (other providers ignore it).
            cache_tail=True,
        )
        return response
