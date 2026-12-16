"""FRE-1863: what the loop reads about the primary deployment of the current turn.

"Local" is a fact of the deployment (placement through its provider, and no price), never a
model name. A paid deployment in the same session must read as not local.
"""

from __future__ import annotations

from personal_agent.config.model_loader import resolve_active_deployment
from personal_agent.config.selection import reset_current_selection, set_current_selection


def test_the_bound_primary_is_local_with_its_window_and_output_cap() -> None:
    active = resolve_active_deployment("primary")
    assert active is not None
    assert active.deployment_key == "qwen4-35b-a3b"
    assert active.is_local is True
    assert active.context_length == 131072
    assert active.max_tokens == 16384


def test_a_paid_selection_in_the_same_session_is_not_local() -> None:
    token = set_current_selection({"primary": "claude_sonnet"})
    try:
        active = resolve_active_deployment("primary")
    finally:
        reset_current_selection(token)
    assert active is not None
    assert active.deployment_key == "claude_sonnet"
    assert active.is_local is False


def test_an_unknown_selection_fails_closed_to_none() -> None:
    token = set_current_selection({"primary": "no-such-deployment"})
    try:
        assert resolve_active_deployment("primary") is None
    finally:
        reset_current_selection(token)
