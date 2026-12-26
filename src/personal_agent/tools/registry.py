"""Tool registry for tool discovery and registration.

This module provides the ToolRegistry class that manages tool definitions
and their executor functions, allowing tools to be registered, discovered,
and filtered by operational mode.
"""

from collections.abc import Collection, Mapping
from typing import Any, Callable, Protocol

from personal_agent.governance.models import Mode
from personal_agent.owner_context import tool_is_hidden
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.types import ToolDefinition
from personal_agent.transport.events import ApprovalModelChoice

log = get_logger(__name__)


class PreCardCheck(Protocol):
    """A check that a tool runs before its approval card (FRE-1687).

    The execution layer calls it when the call is about to show a card, after the mode check,
    the argument rules and the deny rules. A ``ToolError`` refuses the call with no card. It must
    not write.

    A check may return card fields (FRE-1828): values that the gateway decides, such as the name
    of the repo that a job will use. The layer adds them to the arguments before the card, the
    approval hash and the grant, and a field of the same name from the model is replaced. The
    owner so approves what the gateway will use.
    """

    async def __call__(
        self, arguments: Mapping[str, object], ctx: TraceContext
    ) -> Mapping[str, object] | None:
        """Refuse a call that is certain to fail, and name the fields that the card adds.

        Args:
            arguments: The call's arguments, as the model sent them.
            ctx: The call's trace context, with the user and the session.

        Returns:
            The card fields, or ``None`` for none.

        Raises:
            ToolError: The call cannot succeed.
        """
        ...


class ModelChoiceProvider(Protocol):
    """A tool's source of the models that its approval card offers (ADR-0159 Amendment 1, Q2).

    The execution layer calls it when the call is about to show a card. The models come from the
    tool's configuration, never from the call's arguments.
    """

    async def __call__(self) -> ApprovalModelChoice:
        """Return the models for this card.

        Returns:
            The models and the one that is selected at first.

        Raises:
            Exception: When the models cannot be read. The call is refused with no card.
        """
        ...


class ToolRegistry:
    """Central registry of available tools.

    The registry stores tool definitions along with their executor functions,
    enabling tools to be discovered, filtered by mode, and executed.
    """

    def __init__(self) -> None:
        """Initialize empty tool registry."""
        self._tools: dict[str, tuple[ToolDefinition, Callable[..., Any]]] = {}
        self._pre_card_checks: dict[str, PreCardCheck] = {}
        self._model_choices: dict[str, ModelChoiceProvider] = {}
        log.debug("tool_registry_initialized")

    def register(
        self,
        tool_def: ToolDefinition,
        executor: Callable[..., Any],
        *,
        pre_card_check: PreCardCheck | None = None,
        model_choice: ModelChoiceProvider | None = None,
    ) -> None:
        """Register a tool with its definition and executor function.

        Args:
            tool_def: Tool definition with metadata.
            executor: Callable that executes the tool. Should accept tool
                parameters as keyword arguments and return a dict with
                tool-specific results.
            pre_card_check: A check that refuses the call before its approval
                card (FRE-1687), or ``None``.
            model_choice: The source of the models that the card offers (ADR-0159 Amendment 1,
                Q2), or ``None`` for a card with no choice.

        Raises:
            ValueError: If tool name already registered.
        """
        if tool_def.name in self._tools:
            raise ValueError(f"Tool '{tool_def.name}' is already registered")

        self._tools[tool_def.name] = (tool_def, executor)
        if pre_card_check is not None:
            self._pre_card_checks[tool_def.name] = pre_card_check
        if model_choice is not None:
            self._model_choices[tool_def.name] = model_choice
        log.debug(
            "tool_registered",
            tool_name=tool_def.name,
            category=tool_def.category,
            risk_level=tool_def.risk_level,
        )

    def get_tool(self, name: str) -> tuple[ToolDefinition, Callable[..., Any]] | None:
        """Retrieve tool definition and executor.

        Args:
            name: Tool name to retrieve.

        Returns:
            Tuple of (ToolDefinition, executor) if found, None otherwise.
        """
        return self._tools.get(name)

    def get_pre_card_check(self, name: str) -> PreCardCheck | None:
        """Return the tool's pre-card check (FRE-1687).

        Args:
            name: Tool name.

        Returns:
            The check, or ``None`` when the tool registered none.
        """
        return self._pre_card_checks.get(name)

    def get_model_choice(self, name: str) -> ModelChoiceProvider | None:
        """Return the tool's source of card models (ADR-0159 Amendment 1, Q2).

        Args:
            name: Tool name.

        Returns:
            The provider, or ``None`` when the card of this tool offers no choice.
        """
        return self._model_choices.get(name)

    def list_tools(
        self,
        mode: Mode | None = None,
        *,
        include_worker_only: bool = False,
        revealed: Collection[str] | None = (),
    ) -> list[ToolDefinition]:
        """List tools available in the given mode.

        Args:
            mode: Operational mode to filter by. If None, returns all tools.
            include_worker_only: Whether to include tools only a sub-agent worker is offered
                (FRE-1564). Default False, so every existing caller (the primary's tool list
                and its tool-awareness prompt) is unchanged.
            revealed: The skill-provided tools to include (ADR-0156 A5.3): the primary passes
                the names its session revealed. ``None`` includes every skill-provided tool
                (a worker loop, which then keeps only its closed tool list). Default: none.

        Returns:
            List of tool definitions available in the mode. A tool marked ``owner_only`` is
            listed only inside an owner turn (FRE-1747). A tool marked ``closed_to_other_users`` is
            not listed in a restricted turn (FRE-2007, ``owner_context.tool_is_hidden``).
        """
        tools = [
            tool_def
            for tool_def, _ in self._tools.values()
            if (include_worker_only or not tool_def.worker_only)
            and (not tool_def.skill_provided or revealed is None or tool_def.name in revealed)
            and not tool_is_hidden(
                owner_only=tool_def.owner_only,
                closed_to_other_users=tool_def.closed_to_other_users,
            )
        ]
        if mode is None:
            return tools

        mode_str = mode.value
        return [tool_def for tool_def in tools if mode_str in tool_def.allowed_modes]

    def filter_by_category(self, category: str) -> list[ToolDefinition]:
        """Filter tools by governance category.

        Args:
            category: Category name to filter by.

        Returns:
            List of tool definitions in the category.
        """
        return [tool_def for tool_def, _ in self._tools.values() if tool_def.category == category]

    def list_tool_names(self) -> list[str]:
        """List names of all registered tools.

        Returns:
            List of tool names.
        """
        return list(self._tools.keys())

    def get_tool_definitions_for_llm(
        self,
        mode: Mode | None = None,
        *,
        include_worker_only: bool = False,
        revealed: Collection[str] | None = (),
    ) -> list[dict[str, Any]]:
        """Get tool definitions in OpenAI function calling format.

        Args:
            mode: Operational mode to filter by. If None, returns all tools.
            include_worker_only: Whether to include tools only a sub-agent worker is offered
                (FRE-1564). Only the worker tool loop passes True.
            revealed: The skill-provided tools to include, as for :meth:`list_tools`.

        Returns:
            List of tool definitions in OpenAI format (for function calling).
        """
        tools = self.list_tools(
            mode=mode, include_worker_only=include_worker_only, revealed=revealed
        )
        result = []
        for tool_def in tools:
            # Build properties dict, using full JSON schema for complex types
            properties: dict[str, Any] = {}
            for param in tool_def.parameters:
                if param.json_schema:
                    # Use full JSON schema for complex types (array, object)
                    # This preserves nested structures like items, properties, etc.
                    properties[param.name] = param.json_schema
                else:
                    # Simple types use basic schema
                    properties[param.name] = {
                        "type": param.type,
                        "description": param.description,
                    }

            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool_def.name,
                        "description": tool_def.description,
                        "parameters": {
                            "type": "object",
                            "properties": properties,
                            "required": [
                                param.name for param in tool_def.parameters if param.required
                            ],
                            "additionalProperties": False,
                        },
                    },
                }
            )
        return result
