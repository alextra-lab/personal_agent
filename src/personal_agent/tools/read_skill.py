"""read_skill tool — load a skill's instructions, or one file of its folder (ADR-0156 D3).

The skill catalog in the system prompt lists each skill's name and description (D2). When a
task matches a skill, the model calls ``read_skill(name=...)``: it returns the ``SKILL.md`` body
and the list of the skill's other files, without reading them (S2). ``read_skill(name, path)``
returns one listed file. Any other path is refused.

The tool reads no private data and needs no filesystem access, so it works for the primary and
for every worker type (D3.3). A turn that sees only some skills (a probe turn, a worker) gets the
definition from ``narrow_read_skill_definition``: its ``name`` enum and its examples name those
skills only (D9.1, FRE-1900). Dedup of a repeated body read happens in ``dispatch_tool_call``.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, Literal

import structlog

from personal_agent.orchestrator.skills import (
    SkillFileRefused,
    get_all_skills,
    list_skill_files,
    read_skill_file,
    skill_names,
)
from personal_agent.telemetry import TraceContext
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = structlog.get_logger(__name__)

ReadSkillCode = Literal["missing_name", "unknown_skill", "invalid_path"]


class ReadSkillError(ToolError[ReadSkillCode]):
    """A ``read_skill`` failure (ADR-0156 D6.1)."""


# ---------------------------------------------------------------------------
# ToolDefinition
# ---------------------------------------------------------------------------


# The examples of the full definition. ``narrow_read_skill_definition`` swaps them for a turn that
# sees a subset of the skills, so the description names no skill that the turn lacks (FRE-1900).
_EXAMPLES_ALL = (
    'Examples: read_skill(name="log-search"), '
    'read_skill(name="model-latency", path="references/<file>.md").'
)


def narrow_read_skill_definition(
    definition: dict[str, Any], names: Collection[str]
) -> dict[str, Any]:
    """Return the LLM-format ``read_skill`` definition for a turn that sees only ``names``.

    The ``name`` enum lists exactly these skills, and the examples of the description name none
    other. With every skill visible the definition is returned as it is. The first example uses
    the first visible skill; the second one uses a placeholder, so a small set names no skill
    twice and a set of none names no skill at all.

    Args:
        definition: One entry of the tool list, in OpenAI function-calling format. Not mutated.
        names: The skills that the turn sees (``skills_for_tools`` of the tools it can get).

    Returns:
        ``definition`` itself for any other tool, or when ``names`` holds every skill; otherwise a
        narrowed copy.
    """
    function = definition.get("function", {})
    if function.get("name") != "read_skill":
        return definition
    visible = sorted(set(names))
    if visible == list(skill_names()):
        return definition
    lead = f'read_skill(name="{visible[0]}")' if visible else 'read_skill(name="<name>")'
    examples = f'Examples: {lead}, read_skill(name="<name>", path="references/<file>.md").'
    params = function.get("parameters", {})
    properties = dict(params.get("properties", {}))
    name_schema = {k: v for k, v in properties.get("name", {}).items() if k != "enum"}
    if visible:
        name_schema["enum"] = visible
    properties["name"] = name_schema
    return {
        **definition,
        "function": {
            **function,
            "description": function.get("description", "").replace(_EXAMPLES_ALL, examples),
            "parameters": {**params, "properties": properties},
        },
    }


def build_read_skill_tool() -> ToolDefinition:
    """Build the ``read_skill`` definition, with ``name`` as an enum of the skill names (D2.2).

    Returns:
        The tool definition.
    """
    names = list(skill_names())
    return ToolDefinition(
        name="read_skill",
        description=(
            "Load the instructions of one skill from the skill catalog in the system prompt. "
            "Use it when a task matches a skill's description, before you start that task, "
            "and follow the instructions it returns. "
            "Without a path it returns the skill body and the list of the skill's files; with "
            "a path it returns that one listed file, for example a reference or a script. "
            "Do not use it to read any other file (use read), or to load a skill again in the "
            "same turn. "
            f"{_EXAMPLES_ALL}"
        ),
        category="read_only",
        parameters=[
            ToolParameter(
                name="name",
                type="string",
                description="The skill name, exactly as the catalog lists it.",
                required=True,
                default=None,
                # An empty enum is not valid JSON Schema, so no skill means no enum.
                json_schema={
                    "type": "string",
                    "description": "The skill name, exactly as the catalog lists it.",
                    **({"enum": names} if names else {}),
                },
            ),
            ToolParameter(
                name="path",
                type="string",
                description=(
                    "Optional. One file of the skill, exactly as the file list of an earlier "
                    "read_skill call gives it (for example 'references/guide.md')."
                ),
                required=False,
                default=None,
                json_schema=None,
            ),
        ],
        risk_level="low",
        allowed_modes=["NORMAL", "ALERT", "DEGRADED", "LOCKDOWN", "RECOVERY"],
        requires_approval=False,
        requires_sandbox=False,
        timeout_seconds=5,
        error_codes=error_codes(ReadSkillError),
    )


read_skill_tool = build_read_skill_tool()


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


async def read_skill_executor(
    name: str = "",
    path: str | None = None,
    session_id: str | None = None,
    *,
    ctx: TraceContext,
    **_kwargs: Any,
) -> dict[str, Any]:
    """Return a skill body and its file list, or one listed file of the skill.

    Args:
        name: Skill name, one of the catalog names.
        path: Optional relative path of one listed file of the skill.
        session_id: Optional session identifier for logging.
        ctx: Telemetry trace context (passed as 'ctx' by the tool executor layer).

    Returns:
        Without ``path``: ``skill_name``, ``base_dir``, ``body`` and ``files``. With ``path``:
        ``skill_name``, ``path`` and ``content``.

    Raises:
        ReadSkillError: ``missing_name``, ``unknown_skill`` or ``invalid_path``.
    """
    all_skills = get_all_skills()
    known = sorted(all_skills)

    if not name:
        raise ReadSkillError(
            "missing_name",
            f"name is required. Available skills: {', '.join(known)}",
            retryable=True,
            next_action="Call read_skill again with one of the listed names.",
        )

    skill = all_skills.get(name)
    if skill is None:
        log.warning(
            "missing_skill_requested",
            trace_id=ctx.trace_id,
            session_id=session_id,
            requested_name=name,
            available_skills=known,
            known_count=len(known),
        )
        raise ReadSkillError(
            "unknown_skill",
            f"Unknown skill '{name}'. Available skills: {', '.join(known)}",
            retryable=False,
            next_action="Call read_skill with one of the listed names, or go on without it.",
        )

    files = [f.path for f in list_skill_files(skill.folder)]
    if path:
        try:
            content = read_skill_file(skill.folder, path)
        except SkillFileRefused as exc:
            log.warning(
                "read_skill_path_refused",
                trace_id=ctx.trace_id,
                session_id=session_id,
                skill_name=name,
                requested_path=path,
                reason=str(exc),
            )
            listed = ", ".join(files) or "none"
            raise ReadSkillError(
                "invalid_path",
                f"{exc} Files of skill '{name}': {listed}",
                retryable=True,
                next_action=(
                    "Call read_skill with a path from the list exactly, or without a path."
                ),
            ) from exc
        log.info(
            "read_skill_invoked",
            skill_name=name,
            path=path,
            content_chars=len(content),
            session_id=session_id,
            trace_id=ctx.trace_id,
        )
        return {"skill_name": name, "path": path, "content": content}

    log.info(
        "read_skill_invoked",
        skill_name=name,
        path=None,
        body_chars=len(skill.body),
        file_count=len(files),
        session_id=session_id,
        trace_id=ctx.trace_id,
    )
    return {
        "skill_name": name,
        "base_dir": str(skill.folder),
        "body": skill.body,
        "files": files,
    }
