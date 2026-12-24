"""The ``X-Session-Id`` value that a model request carries (FRE-1925).

The model server's owner needs to tell evaluation traffic from owner traffic. A deployment that
runs evaluations sets ``AGENT_LLM_SESSION_ID_PREFIX`` (``seshat-eval-``), and every sender of the
header puts the prefix in front of the value. With the setting empty, the value is the session id,
or no header at all when there is no session: production sends what it sent before.
"""

from __future__ import annotations

#: Value used behind the prefix when a request has no session (a background call).
_NO_SESSION = "system"


def session_header_value(session_id: str | None, *, prefix: str) -> str | None:
    """Return the value of the ``X-Session-Id`` header, or ``None`` for no header.

    Args:
        session_id: The session of the request, or ``None`` when it has none.
        prefix: ``settings.llm_session_id_prefix``. Empty means no change.

    Returns:
        ``session_id`` unchanged when ``prefix`` is empty. Otherwise the prefix followed by the
        session id (or ``system`` when there is none). A session id that already starts with the
        prefix is returned as it is.
    """
    if not prefix:
        return session_id
    if session_id and session_id.startswith(prefix):
        return session_id
    return f"{prefix}{session_id or _NO_SESSION}"
