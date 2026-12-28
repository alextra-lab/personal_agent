"""A catalog whose ``sub_agent`` binds ``inherit`` (FRE-2028).

FRE-2028 binds ``sub_agent`` to a deployment of its own. The code still supports ``inherit``
(ADR-0145 D1), and a test of that mechanism needs a catalog that uses it. This helper takes the
real catalog and changes that one binding. The budget, the mode and the rank of the role stay.
A test that pins the real binding does not use this helper.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from personal_agent.config.model_loader import load_model_config
from personal_agent.llm_client.models import INHERIT_DEPLOYMENT, ModelConfig

#: Where code that loads the catalog looks the function up.
_LOADER_TARGETS = (
    "personal_agent.llm_client.factory.load_model_config",
    "personal_agent.config.load_model_config",
    "personal_agent.config.model_loader.load_model_config",
)


def with_sub_agent_inheriting(config: ModelConfig | None = None) -> ModelConfig:
    """Return a copy of ``config`` (the real catalog by default) with ``sub_agent`` on ``inherit``.

    Args:
        config: The catalog to copy, or ``None`` for the real one.

    Returns:
        The copy.
    """
    base = config if config is not None else load_model_config()
    binding = base.roles["sub_agent"].model_copy(update={"deployment": INHERIT_DEPLOYMENT})
    return base.model_copy(update={"roles": {**base.roles, "sub_agent": binding}})


@contextmanager
def sub_agent_inherits_primary() -> Iterator[ModelConfig]:
    """Make every loader of the catalog return the copy with ``sub_agent`` on ``inherit``.

    Yields:
        The copy.
    """
    config = with_sub_agent_inheriting()
    with ExitStack() as stack:
        for target in _LOADER_TARGETS:
            stack.enter_context(patch(target, return_value=config))
        yield config
