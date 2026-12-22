"""Stubs for the one model call of a Captain's Log reflection (FRE-1938).

``stub_reflection`` replaces everything that leaves the process: the trace fetch, the role
resolution and the client. The reflection code under test runs for real, from the prompt to the
stored entry. No test that uses it calls a model.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from personal_agent.captains_log import reflection
from personal_agent.captains_log.reflection_output import REFLECTION_TOOL_NAME


def reflection_response(*, finish_reason: str = "stop", **fields: object) -> dict[str, Any]:
    """Build a client reply whose single tool call carries a reflection.

    Args:
        finish_reason: The reply's finish reason.
        **fields: The reflection's fields; ``rationale`` defaults to ``"r"``.

    Returns:
        A dict shaped like ``LiteLLMClient.respond``'s result.
    """
    payload = {"rationale": "r", **fields}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "call-1", "name": REFLECTION_TOOL_NAME, "arguments": json.dumps(payload)}
        ],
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
    response: Mapping[str, Any] | None = None,
    raises: Exception | None = None,
    role_key: str = "local",
    mode: str | None = "default",
    supports_forced_tool_use: bool | None = None,
) -> Iterator[MagicMock]:
    """Run ``generate_reflection_entry`` with its model call stubbed.

    Args:
        events: The trace events the reflection reads.
        response: What ``respond`` returns (default: a valid reflection).
        raises: An exception ``respond`` raises instead.
        role_key: The deployment key ``captains_log`` resolves to.
        mode: The binding's mode.
        supports_forced_tool_use: Set on the client when not ``None``.

    Yields:
        The client mock; ``client.respond`` holds the call.
    """
    client = MagicMock()
    client.respond = AsyncMock(
        side_effect=raises, return_value=response if response is not None else reflection_response()
    )
    if supports_forced_tool_use is not None:
        client.supports_forced_tool_use = supports_forced_tool_use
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
