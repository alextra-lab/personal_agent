"""Shared fixtures of the outline tests (FRE-2004)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from personal_agent.turn_message_context import bind_session_visibility, reset_session_visibility


@pytest.fixture(autouse=True)
def private_conversation() -> Iterator[None]:
    """Run each test inside a private conversation: the outline tools refuse any other value."""
    token = bind_session_visibility("private")
    try:
        yield
    finally:
        reset_session_visibility(token)
