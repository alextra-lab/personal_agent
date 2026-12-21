"""FRE-733: the passwords of the eval stack (``docker-compose.eval.yml``).

``postgres-eval`` and ``neo4j-eval`` read ``EVAL_POSTGRES_PASSWORD`` and ``EVAL_NEO4J_PASSWORD``.
They never read production's ``POSTGRES_PASSWORD`` or ``NEO4J_PASSWORD``, so a leaked eval password
does not open production data. The defaults here must match the defaults in the compose file.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

EVAL_NEO4J_PASSWORD_VAR = "EVAL_NEO4J_PASSWORD"
EVAL_POSTGRES_PASSWORD_VAR = "EVAL_POSTGRES_PASSWORD"

# Committed dev values for a loopback-only eval stack. They open nothing in production.
_NEO4J_DEFAULT = (
    "neo4j_dev_password"  # fre-375-allow: compose default of neo4j-eval, a test-only value
)
_POSTGRES_DEFAULT = "agent_dev_password"


def eval_neo4j_password(env: Mapping[str, str] | None = None) -> str:
    """Return the ``neo4j-eval`` password.

    Args:
        env: The environment to read. ``os.environ`` when ``None``.

    Returns:
        ``EVAL_NEO4J_PASSWORD``, or the compose default when it is unset or empty.
    """
    source = os.environ if env is None else env
    return source.get(EVAL_NEO4J_PASSWORD_VAR) or _NEO4J_DEFAULT


def eval_postgres_password(env: Mapping[str, str] | None = None) -> str:
    """Return the ``postgres-eval`` password for the ``agent`` role.

    Args:
        env: The environment to read. ``os.environ`` when ``None``.

    Returns:
        ``EVAL_POSTGRES_PASSWORD``, or the compose default when it is unset or empty.
    """
    source = os.environ if env is None else env
    return source.get(EVAL_POSTGRES_PASSWORD_VAR) or _POSTGRES_DEFAULT
