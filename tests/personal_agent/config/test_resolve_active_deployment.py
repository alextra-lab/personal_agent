"""FRE-1863: what the loop reads about the primary deployment of the current turn.

"Local" is a fact of the deployment (placement through its provider, and no price), never a
model name. A paid deployment in the same session must read as not local.
"""

from __future__ import annotations

from personal_agent.config.model_loader import load_model_config, resolve_active_deployment
from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.llm_client.models import Placement

# A local, unpriced deployment, used as an input (the property under test is local + unpriced).
_LOCAL_KEY = "qwen4-35b-a3b"


def test_a_local_unpriced_deployment_reads_as_local_with_its_window_and_output_cap() -> None:
    """The property under test is "local and unpriced", so the deployment is an input here.

    The bound primary is not read: a swap of the primary to a cloud model must not turn this
    into a different test. The window and the cap come from the catalog entry.
    """
    config = load_model_config()
    definition = config.models[_LOCAL_KEY]
    assert config.placement_of(_LOCAL_KEY) is Placement.LOCAL
    assert not definition.input_cost_per_token
    assert not definition.output_cost_per_token

    active = resolve_active_deployment("primary", model_key=_LOCAL_KEY)

    assert active is not None
    assert active.deployment_key == _LOCAL_KEY
    assert active.is_local is True
    assert active.context_length == definition.context_length
    assert active.max_tokens == definition.max_tokens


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
