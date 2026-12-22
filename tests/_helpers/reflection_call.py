"""Stubs for the one model call of a Captain's Log reflection (FRE-1938).

``stub_reflection`` replaces everything that leaves the process: the trace fetch, the role
resolution and the client. The reflection code under test runs for real, from the prompt to the
stored entry. No test that uses it calls a model.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from personal_agent.captains_log import reflection
from personal_agent.captains_log.reflection_output import (
    COMPLETED_FIELD,
    REASONING_FIELD,
    ReflectionOutput,
)

#: Long enough to pass ``check_substance``.
RATIONALE = "The turn ran three model calls and one tool call, and it finished without an error."
WHY = "The extra call adds latency to every turn of this kind."
HOW = "Skip the call in the planner when the intent needs no recall."


def reflection_text(**fields: str) -> str:
    """Build the text of a reflection answer: a reasoning section, then one per field.

    A field that is not given is left out. ``rationale`` defaults to a sentence that passes the
    substance check, and a ``proposed_change_what`` brings a default ``why`` and ``how``.

    Args:
        **fields: Output fields of the reflection.

    Returns:
        The marked sections, closed by the ``completed`` marker.
    """
    values: dict[str, str] = {"rationale": RATIONALE, **fields}
    if values.get("proposed_change_what"):
        values.setdefault("proposed_change_why", WHY)
        values.setdefault("proposed_change_how", HOW)
    ordered = [REASONING_FIELD, *ReflectionOutput.model_fields]
    sections = [
        f"[[ ## {name} ## ]]\n{'Thinking it through.' if name == REASONING_FIELD else values[name]}"
        for name in ordered
        if name == REASONING_FIELD or name in values
    ]
    return "\n\n".join([*sections, f"[[ ## {COMPLETED_FIELD} ## ]]"])


def reflection_response(*, finish_reason: str = "stop", **fields: str) -> dict[str, Any]:
    """Build a client reply whose content is a reflection answer.

    Args:
        finish_reason: The reply's finish reason.
        **fields: The reflection's fields (see :func:`reflection_text`).

    Returns:
        A dict shaped like ``LiteLLMClient.respond``'s result.
    """
    return text_response(reflection_text(**fields), finish_reason=finish_reason)


def text_response(content: str, *, finish_reason: str = "stop") -> dict[str, Any]:
    """Build a client reply with the given content."""
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [],
        "reasoning_trace": None,
        "usage": {},
        "response_id": None,
        "raw": {},
        "finish_reason": finish_reason,
    }


@contextmanager
def stub_reflection(
    *,
    events: Sequence[Mapping[str, Any]] = (),
    response: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    raises: Exception | None = None,
    role_key: str = "local",
    mode: str | None = "default",
) -> Iterator[MagicMock]:
    """Run ``generate_reflection_entry`` with its model call stubbed.

    Args:
        events: The trace events the reflection reads.
        response: What ``respond`` returns (default: a valid reflection). A list is one reply
            per call, in order.
        raises: An exception ``respond`` raises instead.
        role_key: The deployment key ``captains_log`` resolves to.
        mode: The binding's mode.

    Yields:
        The client mock; ``client.respond`` holds the call.
    """
    client = MagicMock()
    if raises is not None:
        client.respond = AsyncMock(side_effect=raises)
    elif isinstance(response, Sequence):
        client.respond = AsyncMock(side_effect=list(response))
    else:
        client.respond = AsyncMock(
            return_value=response if response is not None else reflection_response()
        )
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(reflection, "_fetch_trace_events", AsyncMock(return_value=list(events)))
        )
        stack.enter_context(
            patch("personal_agent.config.resolve_role_model_key", return_value=role_key)
        )
        stack.enter_context(patch.object(reflection, "_binding_mode", return_value=mode))
        stack.enter_context(patch.object(reflection, "get_llm_client_for_key", return_value=client))
        stack.enter_context(patch.object(reflection, "_apply_read_before_emit", AsyncMock()))
        yield client
