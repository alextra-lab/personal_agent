"""The start of the primary's request: its tool definitions and its static system prompt.

llama.cpp reuses its prompt cache only up to the first byte that differs. The start of the
primary's request therefore has one builder, and two callers use it: the turn
(``executor.step_llm_call``) and the prefix warm-up (``orchestrator.prefix_warmup``, FRE-1815).
If the warm-up built its own copy, the two copies could drift, and the warm-up would read a
prefix that no turn ever sends.

Nothing in this part may belong to one session, or to one request. The memory, the date and the
recalled items ride the user turn (ADR-0081). The tool definitions follow one rule (FRE-1815):
the base tools come first, in registry order, and a skill-provided tool that the session revealed
comes after them. Before this rule, a revealed tool sat in the middle of the array, so it moved
every tool after it, and a session that had revealed one shared almost nothing with a new session.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.telemetry import get_logger

if TYPE_CHECKING:
    from personal_agent.governance.models import Mode
    from personal_agent.llm_client.models import ToolCallingStrategy
    from personal_agent.tools import ToolRegistry

log = get_logger(__name__)

READ_SKILL_TOOL = "read_skill"


def primary_tool_definitions(
    registry: ToolRegistry,
    mode: Mode | None,
    revealed: Collection[str],
    probe_tools: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Return the primary's tool definitions: the base tools, then the revealed ones.

    Args:
        registry: The tool registry.
        mode: The operational mode that filters the tools.
        revealed: The skill-provided tools that the session revealed (ADR-0156 A5.8).
        probe_tools: The probe allow-list (FRE-1886), for a probe turn; ``None`` for any other
            turn. A probe turn is offered only the tools that it names. An empty collection
            offers none.

    Returns:
        The tool definitions in OpenAI function-calling format. The array of a session with no
        revealed tool is a prefix of the array of any other session in the same mode.
    """
    base = registry.get_tool_definitions_for_llm(mode=mode, revealed=())
    if revealed:
        base_names = {tool["function"]["name"] for tool in base}
        with_revealed = registry.get_tool_definitions_for_llm(mode=mode, revealed=revealed)
        base = [
            *base,
            *(tool for tool in with_revealed if tool["function"]["name"] not in base_names),
        ]
    if probe_tools is None:
        return base
    return [tool for tool in base if tool["function"]["name"] in set(probe_tools)]


def prompt_tool_names(
    registry: ToolRegistry,
    mode: Mode | None,
    probe_tools: Collection[str] | None = None,
) -> tuple[str, ...]:
    """Return the names of the tools that the static prompt may name (FRE-1892).

    These are the tools of :func:`primary_tool_definitions` after the mode and the probe
    filter, without the skill-provided tools that a session revealed. A reveal adds a tool to
    the array and never to the prompt, so the prompt start does not change on a reveal
    (ADR-0156 A5.8, FRE-1594). The turn and the warm-up call this one function, so they cannot
    drift.

    Args:
        registry: The tool registry.
        mode: The operational mode that filters the tools.
        probe_tools: The probe allow-list, for a probe turn; ``None`` for any other turn.

    Returns:
        The tool names, in registry order.
    """
    return tuple(
        tool["function"]["name"]
        for tool in primary_tool_definitions(registry, mode, (), probe_tools)
    )


@dataclass(frozen=True)
class BaseSystemPrompt:
    """The static system prompt before the tool blocks.

    Attributes:
        text: The prompt: grounding contract, reasoning discipline, tool-error rule, deployment context, operator
            stanza and skill catalog, in that order.
        skill_catalog: The skill catalog block alone. Empty when no skill is listed, and when
            the turn does not hold ``read_skill``.
    """

    text: str
    skill_catalog: str


def assemble_base_system_prompt(
    operator_stanza: str, tool_names: Collection[str]
) -> BaseSystemPrompt:
    """Assemble the static system prompt, before the tool blocks (ADR-0138, ADR-0156 D2).

    Args:
        operator_stanza: The connected user's operator stanza. Empty when none was resolved.
        tool_names: The tools that the turn holds, from :func:`prompt_tool_names` (FRE-1892).
            The skill catalog is added only with ``read_skill``, and the hint to read the code
            with ``read`` only with ``read``. A prompt does not name what the turn cannot call.

    Returns:
        The prompt and its skill catalog.
    """
    from personal_agent.orchestrator.prompts import (  # noqa: PLC0415
        GROUNDING_CONTRACT_PROMPT,
        REASONING_DISCIPLINE_PROMPT,
        TOOL_FAILURE_PROMPT,
    )
    from personal_agent.orchestrator.skills import assemble_skill_catalog  # noqa: PLC0415

    # FRE-1549: the reasoning discipline rides the same static seed, so it sits in the
    # cached prefix on every primary turn. Not behind a skill keyword.
    # FRE-1893: the tool-error rule follows it. One text for every mode and tool set.
    system_prompt = (
        f"{GROUNDING_CONTRACT_PROMPT}\n{REASONING_DISCIPLINE_PROMPT}\n{TOOL_FAILURE_PROMPT}"
    )

    # Inject deployment context so the model doesn't try to access host-only paths.
    # Tool-name hints are appended later, only when tools are actually being passed
    # — otherwise the model sees named tools it can't call and hallucinates pseudo-code.
    if settings.environment == Environment.PRODUCTION:
        # FRE-1778: the owner's decision is that Seshat reads its own code to self-diagnose.
        # FRE-1892: the hint names `read`, so only a turn that holds `read` gets it.
        read_code_hint = (
            "- Your own deployed code is at `/app/src`. Before you state how Seshat works or why "
            'something failed, read that code with `read` or `rg`; if you did not, say "not checked".\n'
            if "read" in tool_names
            else ""
        )
        deployment_context = (
            "## Deployment Context\n"
            "You are running inside a Docker container on a cloud VPS.\n"
            "- App code is at `/app` — the host's repo mount point is NOT accessible from here\n"
            f"{read_code_hint}"
            "- Configuration is injected as environment variables at startup; there is no `.env` file inside the container\n"
            "- Do NOT search for files at host filesystem paths (the host's repo checkout or home directory) — they do not exist inside the container\n"
            # FRE-1165: embeddings/reranker deliberately absent — that substrate is the
            # managed profile now (an external endpoint, not a Docker DNS name), and the
            # local containers they'd have named are stopped. Naming either wrongly gave
            # the model a dialable-looking address for something it can't reach.
            "- All backend services are reachable via Docker internal DNS:\n"
            "    postgres:5432  |  neo4j:7687 (bolt) / neo4j:7474 (HTTP)  |  es-read:9200 (Elasticsearch, read only)\n"
            "    redis:6379"
        )
        system_prompt = f"{system_prompt}\n\n{deployment_context}"

    # Operator identity stanza (FRE-213 / ADR-0052) — populated in step_init.
    # Placed before the skill catalog and memory sections to sit inside the cached prompt prefix.
    if operator_stanza:
        system_prompt = f"{system_prompt}\n\n{operator_stanza}"

    # ADR-0156 D2 (FRE-1577): the skill catalog, one line per skill (name and description), in
    # the cached prefix. It depends only on the skill files, never on the request.
    # FRE-1892: the catalog tells the model to call read_skill, so a turn without read_skill
    # does not get it.
    skill_catalog = assemble_skill_catalog() if READ_SKILL_TOOL in tool_names else ""
    if skill_catalog:
        system_prompt = f"{system_prompt}\n\n{skill_catalog}"
    return BaseSystemPrompt(text=system_prompt, skill_catalog=skill_catalog)


def prepend_tool_prompts(
    system_prompt: str,
    *,
    tool_strategy: ToolCallingStrategy,
    prompt_injected_tool_text: str | None,
    tool_names: Collection[str],
) -> tuple[str, str]:
    """Put the tool-use rules and the tool awareness before the base prompt (ADR-0032).

    STATIC tool rules go FIRST (primacy + cached), then SEMI-STATIC tool awareness and the base
    system body. Memory (VOLATILE) never enters the system prompt.

    Args:
        system_prompt: The base prompt from :func:`assemble_base_system_prompt`.
        tool_strategy: How the model gets its tools.
        prompt_injected_tool_text: The rendered tool definitions, for the prompt-injected
            strategy only.
        tool_names: The tools that the turn holds, from :func:`prompt_tool_names` (FRE-1892).
            The rules and the awareness block name these and no other tool.

    Returns:
        ``(prompt, tool_awareness)``.
    """
    from personal_agent.llm_client.models import ToolCallingStrategy  # noqa: PLC0415
    from personal_agent.orchestrator.prompts import (  # noqa: PLC0415
        get_tool_awareness_prompt,
        tool_use_prompt,
    )

    # Select the prompt variant that matches the strategy. FRE-1892: the rules and the examples
    # are built for the tools of the turn, never cut from a constant, so a turn cannot keep text
    # that names a tool it does not hold. A turn that holds every tool gets the constant's text.
    if tool_strategy == ToolCallingStrategy.PROMPT_INJECTED:
        # Append the rendered tool definitions after the behavioural prompt
        tool_prompt = (
            f"{tool_use_prompt(prompt_injected=True, tool_names=tool_names)}\n"
            f"{prompt_injected_tool_text}"
        )
    else:
        tool_prompt = tool_use_prompt(prompt_injected=False, tool_names=tool_names)

    # Add tool awareness so agent can answer questions about its capabilities
    tool_awareness = get_tool_awareness_prompt(tool_names)

    # tool_prompt (STATIC) first, tool_awareness (SEMI-STATIC) next, base last
    if system_prompt:
        return f"{tool_prompt}\n\n{tool_awareness}\n\n{system_prompt}", tool_awareness
    return f"{tool_prompt}\n\n{tool_awareness}", tool_awareness
