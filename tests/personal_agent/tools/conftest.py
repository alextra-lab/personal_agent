"""Test defaults of this folder (FRE-2007): each test is an owner turn unless it binds another identity."""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _owner_turn_by_default() -> Iterator[None]:
    """Run each test as an owner turn unless it binds another identity (FRE-2007).

    Since FRE-2007 the tools that reach the text of other users (bash, read, write, edit, the
    telemetry tools, the Linear tools, start_dev_job) are listed and run in an owner turn only,
    and a context that no ingress marked is not one. The production ingress marks the owner's
    turn, so these tests, which describe the owner's tools and prompt, bind it. A test of another
    identity binds ``False`` itself.
    """
    from personal_agent.owner_context import bind_owner_turn, reset_owner_turn

    token = bind_owner_turn(True)
    try:
        yield
    finally:
        reset_owner_turn(token)
