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
from personal_agent.owner_context import closed_arguments, is_restricted_turn
from personal_agent.telemetry import get_logger
from personal_agent.tools.web import with_glimmer_size_text

if TYPE_CHECKING:
    from personal_agent.governance.models import Mode
    from personal_agent.llm_client.models import ToolCallingStrategy
    from personal_agent.tools import ToolRegistry

log = get_logger(__name__)

READ_SKILL_TOOL = "read_skill"

# FRE-932: the tools that create an artifact. A turn that holds one of them gets the guidance on
# when an artifact is warranted. artifact_list and artifact_read only look at artifacts.
ARTIFACT_CREATING_TOOLS = frozenset({"artifact_draft", "artifact_write"})

# FRE-1900: sentences of a tool description that send the model to another tool. A turn that holds
# a short list of tools (a probe turn, and since FRE-2007 a turn of an identity that is not the
# owner) cuts or rewrites a sentence when the turn does not hold a tool that it names. The old text
# must match the description of the tool word for word; a test pins that, and a test checks that no
# definition of such a turn names a tool that the turn does not hold. The last field is the text
# that replaces the sentence ("" cuts it).
_CROSS_REFERENCES: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    (
        "web_search",
        "A question about the world goes here, not to search_memory (what this system already "
        "knows) or recall_personal_history (the user's own past conversations). ",
        ("search_memory", "recall_personal_history"),
        "",
    ),
    ("web_search", "To read a page whose URL you have, use fetch_url. ", ("fetch_url",), ""),
    # FRE-2007: tools that are closed to an identity that is not the owner.
    (
        "get_library_docs",
        "Do not use it for general web questions (use web_search) or for this project's own "
        "code (use read or bash grep). ",
        ("read", "bash"),
        "Do not use it for general web questions (use web_search). ",
    ),
    (
        "fetch_url",
        "Use it when you have a URL and need its content: the fetched page is a citable "
        "source, and a bash curl fetch of the same page is not. "
        "Use web_search instead when you have no URL. Use bash curl only for a non-GET "
        "request or one that needs custom headers, and then say in the answer that the "
        "result is not citable. A bash curl to an outside host asks the user every time; "
        "fetch_url does not. ",
        ("bash",),
        "Use it when you have a URL and need its content: the fetched page is a citable "
        "source. Use web_search instead when you have no URL. ",
    ),
    (
        "read_skill",
        "Do not use it to read any other file (use read), or to load a skill again in the "
        "same turn. ",
        ("read",),
        "Do not use it to read any other file, or to load a skill again in the same turn. ",
    ),
    (
        "artifact_draft",
        "It is for quick drafts. For a build that needs its own repo and tests (a page that must "
        "be tested in a browser, or a Python program), use start_dev_job. ",
        ("start_dev_job",),
        "It is for quick drafts. ",
    ),
    (
        "run_python",
        "It is the same folder that write, edit and read use, so a file that you wrote "
        "there is present, and a file that the script creates there stays for the next call and "
        "the next turn. No other session can see it (on a local gateway the bash tool shares the "
        "gateway account and can). ",
        ("write", "edit", "read", "bash"),
        "A file that the script creates there stays for the next call and the next turn. "
        "No other session can see it. ",
    ),
    (
        "run_python",
        "To run tests that you wrote with write, start the runner as a child process in ",
        ("write",),
        "To run tests that you wrote, start the runner as a child process in ",
    ),
    (
        "run_python",
        "use bash free or ps for host metrics. ",
        ("bash",),
        "the host is out of reach. ",
    ),
    (
        "run_python",
        "A call with network=true gets no /workspace, because a "
        "module planted there would run with network access: such a call starts in /sandbox, as "
        "before. ",
        ("bash",),
        "",
    ),
    (
        "run_python",
        "Network is off by default, and network=true always asks the user. ",
        ("bash",),
        "The network is off. ",
    ),
    (
        "run_python",
        "Do not use it for shell commands that need the gateway itself "
        "(logs, services, /app/telemetry: use bash) or to read a file (use read). ",
        ("bash", "read"),
        "Do not use it for shell commands that need the gateway itself. ",
    ),
)


def _without_owner_only_arguments(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the definitions without the arguments that only the owner's turn may set (FRE-2007).

    Args:
        definitions: The tool definitions. Not mutated.

    Returns:
        The definitions. A definition that needed no cut is the same object.
    """
    out: list[dict[str, Any]] = []
    for definition in definitions:
        closed = closed_arguments(definition["function"]["name"])
        parameters = definition["function"].get("parameters", {})
        properties = parameters.get("properties", {})
        if any(arg in properties for arg in closed):
            kept = {k: v for k, v in properties.items() if k not in closed}
            required = [r for r in parameters.get("required", []) if r not in closed]
            parameters = {**parameters, "properties": kept, "required": required}
            definition = {
                **definition,
                "function": {**definition["function"], "parameters": parameters},
            }
        out.append(definition)
    return out


def without_closed_text(
    definitions: list[dict[str, Any]], held: Collection[str]
) -> list[dict[str, Any]]:
    """Cut from tool definitions what a restricted turn must not read (FRE-2007).

    The arguments that only the owner's turn may set go, and so do the sentences that name a tool
    the turn does not hold. A turn that is not restricted gets the definitions back unchanged.

    Args:
        definitions: The tool definitions. Not mutated.
        held: The names of the tools that the turn holds.

    Returns:
        The definitions for the turn.
    """
    if not is_restricted_turn():
        return definitions
    return _without_unheld_cross_references(_without_owner_only_arguments(definitions), held)


def _without_unheld_cross_references(
    definitions: list[dict[str, Any]], held: Collection[str]
) -> list[dict[str, Any]]:
    """Cut the sentences that name a tool which the turn does not hold (FRE-1900).

    Args:
        definitions: The tool definitions of the turn. Not mutated.
        held: The names of the tools in ``definitions``.

    Returns:
        The definitions. A definition that needed no cut is the same object.
    """
    out: list[dict[str, Any]] = []
    for definition in definitions:
        name = definition["function"]["name"]
        description = definition["function"]["description"]
        for tool, sentence, named, replacement in _CROSS_REFERENCES:
            if tool == name and not set(named) <= set(held):
                description = description.replace(sentence, replacement)
        if description != definition["function"]["description"]:
            definition = {
                **definition,
                "function": {**definition["function"], "description": description},
            }
        out.append(definition)
    return out


def _primary_reads_slowly() -> bool:
    """Tell whether the primary of this turn is Glimmer, whose reading speed the tool text names.

    The text of ``web_search`` gives Glimmer's numbers (FRE-2036). The primary is read as every other
    call site reads it: the selection of the turn, else the binding of the role. The answer holds for
    a whole session, because the selection does. A change of the primary starts a new prompt anyway.

    Returns:
        True when the primary deployment has the ``splash_glimmer`` dialect.
    """
    from personal_agent.config.model_loader import (  # noqa: PLC0415
        load_model_config,
        resolve_role_target,
    )
    from personal_agent.config.selection import get_current_selection  # noqa: PLC0415
    from personal_agent.llm_client.models import Dialect  # noqa: PLC0415

    config = load_model_config()
    _, definition = resolve_role_target(
        "primary", model_key=get_current_selection("primary"), config=config
    )
    if definition is None:
        return False
    provider = config.providers.get(definition.provider) if definition.provider else None
    dialect = definition.resolve_dialect(provider)
    return dialect is Dialect.SPLASH_GLIMMER


def primary_tool_definitions(
    registry: ToolRegistry,
    mode: Mode | None,
    revealed: Collection[str],
    probe_tools: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Return the primary's tool definitions: the base tools, then the revealed ones.

    The size paragraph of ``web_search`` is the one for the primary model (FRE-2036): Glimmer gets its
    reasons with its reading speed, any other primary gets a text that claims no speed. Both callers of
    the prompt start (the turn and the warm-up) come here, so the two texts cannot differ.

    Args:
        registry: The tool registry.
        mode: The operational mode that filters the tools.
        revealed: The skill-provided tools that the session revealed (ADR-0156 A5.8).
        probe_tools: The probe allow-list, as for :func:`_registry_definitions`.

    Returns:
        The tool definitions in OpenAI function-calling format.
    """
    definitions = _registry_definitions(registry, mode, revealed, probe_tools)
    return with_glimmer_size_text(definitions) if _primary_reads_slowly() else definitions


def _registry_definitions(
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
            offers none. A probe description loses a sentence that names a tool the probe does
            not hold (FRE-1900); every other turn keeps the description as registered.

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
    if probe_tools is None and not is_restricted_turn():
        return base
    # FRE-2007: a turn of another identity is offered the tools that the registry lists for it
    # (``owner_only`` tools are not in ``base``). It is not told to use a tool it does not hold, and
    # ``read_skill`` offers only the skills whose tools it holds, as a probe turn does.
    base = _without_owner_only_arguments(base)
    probe = (
        base
        if probe_tools is None
        else [tool for tool in base if tool["function"]["name"] in set(probe_tools)]
    )
    # FRE-1900: a probe turn is not told to use a tool that it does not hold.
    probe = _without_unheld_cross_references(probe, {t["function"]["name"] for t in probe})
    # FRE-1900: read_skill offers the skills of the probe catalog, and no other.
    from personal_agent.orchestrator.skills import skills_for_tools  # noqa: PLC0415
    from personal_agent.tools.read_skill import narrow_read_skill_definition  # noqa: PLC0415

    visible = skills_for_tools(catalog_tool_names(registry, mode, probe_tools) or ())
    return [narrow_read_skill_definition(tool, visible) for tool in probe]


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
        tool["function"]["name"] for tool in _registry_definitions(registry, mode, (), probe_tools)
    )


def catalog_tool_names(
    registry: ToolRegistry, mode: Mode | None, probe_tools: Collection[str] | None
) -> frozenset[str] | None:
    """Return the tools that a probe turn can hold, also after a skill reveal (FRE-1900).

    The skill catalog of a probe turn lists only the skills whose tools the turn can get. A
    skill-provided tool counts when the mode and the probe allow-list let it through, because
    loading the skill would reveal it.

    Args:
        registry: The tool registry.
        mode: The operational mode that filters the tools.
        probe_tools: The probe allow-list, for a probe turn; ``None`` for any other turn.

    Returns:
        The tool names. For the owner's turn that is not a probe turn: ``None``, and its catalog
        lists every skill, as before (FRE-1815). For any other identity that is not a probe turn
        (FRE-2007): every tool that the registry lists for it, so the catalog holds no skill that
        needs a tool that is closed to it.
    """
    if probe_tools is None:
        if not is_restricted_turn():
            return None
        return frozenset(
            tool["function"]["name"]
            for tool in registry.get_tool_definitions_for_llm(mode=mode, revealed=None)
        )
    allowed = set(probe_tools)
    return frozenset(
        tool["function"]["name"]
        for tool in registry.get_tool_definitions_for_llm(mode=mode, revealed=None)
        if tool["function"]["name"] in allowed
    )


# FRE-1929: the skill that the trace line of "How you work" names.
_TRACE_SKILL = "turn-explanation"


@dataclass(frozen=True)
class BaseSystemPrompt:
    """The static system prompt, in two parts around the tool section.

    The order is: ``head`` (Who you are, How you work), the tool section when the turn passes
    tools (:func:`prepend_tool_prompts`), then ``body``. A turn without tools has no tool
    section and sends :attr:`text`.

    Attributes:
        head: "Who you are" and "How you work". Every turn gets it, with or without tools.
        body: Grounding contract, reasoning discipline, tool-error rule, artifact guidance (only
            with an artifact-creating tool), deployment context, operator stanza and skill
            catalog, in that order.
        skill_catalog: The skill catalog block alone. Empty when no skill is listed, and when
            the turn does not hold ``read_skill``.
    """

    head: str
    body: str
    skill_catalog: str

    @property
    def text(self) -> str:
        """The prompt of a turn without a tool section: ``head``, then ``body``."""
        return f"{self.head}\n{self.body}"


def assemble_base_system_prompt(
    operator_stanza: str,
    tool_names: Collection[str],
    catalog_tools: Collection[str] | None = None,
) -> BaseSystemPrompt:
    """Assemble the static system prompt, before the tool section (ADR-0138, ADR-0156 D2).

    Args:
        operator_stanza: The connected user's operator stanza. Empty when none was resolved.
        tool_names: The tools that the turn holds, from :func:`prompt_tool_names` (FRE-1892).
            The skill catalog is added only with ``read_skill``, and the line on changes to the
            agent's own code only with ``start_dev_job``. A prompt does not name what the turn
            cannot call.
        catalog_tools: The tools that the turn can hold after a reveal, from
            :func:`catalog_tool_names`, for a probe turn (FRE-1900). The catalog then lists only
            the skills whose tools these include. ``None`` lists every skill.

    Returns:
        The prompt in two parts, and its skill catalog.
    """
    from personal_agent.orchestrator.prompts import (  # noqa: PLC0415
        ARTIFACT_GUIDANCE_PROMPT,
        DEPLOYMENT_CONTEXT_PROMPT,
        GROUNDING_CONTRACT_PROMPT,
        REASONING_DISCIPLINE_PROMPT,
        SKILLS_HEADER_PROMPT,
        TOOL_FAILURE_PROMPT,
        WHO_YOU_ARE_PROMPT,
        how_you_work_prompt,
    )
    from personal_agent.orchestrator.skills import assemble_skill_catalog  # noqa: PLC0415

    # ADR-0156 D2 (FRE-1577): the skill catalog, one line per skill (name and description), in
    # the cached prefix. It depends only on the skill files, never on the request.
    # FRE-1892: the catalog tells the model to call read_skill, so a turn without read_skill
    # does not get it. The trace line names the turn-explanation skill only when the catalog does.
    skill_catalog = (
        assemble_skill_catalog(catalog_tools, header=SKILLS_HEADER_PROMPT)
        if READ_SKILL_TOOL in tool_names
        else ""
    )
    holds_trace_skill = any(
        line.startswith(f"- {_TRACE_SKILL}:") for line in skill_catalog.splitlines()
    )
    head = f"{WHO_YOU_ARE_PROMPT}\n" + how_you_work_prompt(
        holds_dev_job="start_dev_job" in tool_names,
        holds_trace_skill=holds_trace_skill,
        held_file_tools=set(tool_names),
    )

    # FRE-1549: the reasoning discipline rides the same static seed, so it sits in the
    # cached prefix on every primary turn. Not behind a skill keyword.
    # FRE-1893: the tool-error rule follows it. One text for every mode and tool set.
    body = f"{GROUNDING_CONTRACT_PROMPT}\n{REASONING_DISCIPLINE_PROMPT}\n{TOOL_FAILURE_PROMPT}"
    # FRE-932: when an artifact is warranted. Static text, so it stays in the cached prefix, and
    # only for a turn that can create an artifact (FRE-1892): a probe turn or a mode without the
    # artifact tools is not told about them.
    if ARTIFACT_CREATING_TOOLS & set(tool_names):
        body = f"{body}\n{ARTIFACT_GUIDANCE_PROMPT}"

    # Inject deployment context so the model doesn't try to access host-only paths.
    if settings.environment == Environment.PRODUCTION:
        body = f"{body}\n\n{DEPLOYMENT_CONTEXT_PROMPT}"

    # Operator identity stanza (FRE-213 / ADR-0052) — populated in step_init.
    # Placed before the skill catalog and memory sections to sit inside the cached prompt prefix.
    if operator_stanza:
        body = f"{body}\n\n{operator_stanza}"

    if skill_catalog:
        body = f"{body}\n\n{skill_catalog}"
    return BaseSystemPrompt(head=head, body=body, skill_catalog=skill_catalog)


def prepend_tool_prompts(
    base: BaseSystemPrompt,
    *,
    tool_strategy: ToolCallingStrategy,
    prompt_injected_tool_text: str | None,
    tool_names: Collection[str],
) -> tuple[str, str]:
    """Put the tool section between the head and the body of the base prompt (ADR-0032).

    The order is: Who you are, How you work, Tools, then the rest (FRE-1929). The tool section
    holds the tool-use rules (STATIC) and the tool list (SEMI-STATIC). Memory (VOLATILE) never
    enters the system prompt.

    Args:
        base: The base prompt from :func:`assemble_base_system_prompt`.
        tool_strategy: How the model gets its tools.
        prompt_injected_tool_text: The rendered tool definitions, for the prompt-injected
            strategy only.
        tool_names: The tools that the turn holds, from :func:`prompt_tool_names` (FRE-1892).
            The rules and the tool list name these and no other tool.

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
    injected = tool_strategy == ToolCallingStrategy.PROMPT_INJECTED
    tool_prompt = tool_use_prompt(prompt_injected=injected, tool_names=tool_names).rstrip("\n")
    if injected:
        # Append the rendered tool definitions after the behavioural prompt
        tool_prompt = f"{tool_prompt}\n{prompt_injected_tool_text}"

    # The generated tool list closes the section, so the model can answer what tools it has.
    tool_awareness = get_tool_awareness_prompt(tool_names)
    tool_section = f"{tool_prompt}\n{tool_awareness}" if tool_awareness else tool_prompt
    return f"{base.head}\n{tool_section}\n\n{base.body}", tool_awareness
