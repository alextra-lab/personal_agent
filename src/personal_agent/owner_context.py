"""The owner-turn marker: whether the verified identity of this turn is the deployment owner (FRE-1747).

A tool that reaches the owner's own account (the calendar tools) is for the owner and for no
other identity. The repository has one owner rule: the verified identity equals
``AGENT_OWNER_EMAIL``. :func:`is_owner_email` states it for an email, as
``service.settings_edit.is_owner`` states it for a request user; a test checks that the two
agree. This module
carries the result of that rule through a turn in a context variable, as :mod:`probe_context`
does for the probe identity, so that a tool listing and the execution layer read it with no
argument to thread.

The default is ``False``. A turn that no ingress marked, such as a background task or a script,
is therefore not an owner turn, and a tool marked ``owner_only`` is neither offered to it nor run
for it. A tool marked ``closed_to_other_users`` is closed the same way, but only while the
gateway checks identities (:func:`is_restricted_turn`, FRE-2007).
"""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar, Token

from personal_agent.config import settings

#: FRE-2007: per tool, the arguments that only the owner's turn may set. ``run_python`` with
#: ``network`` reaches the services of the stack from the sandbox (the log index, the graph, the
#: database), which hold the text of every user. The registry offers a turn of another identity the
#: tool without these arguments, and the execution layer refuses the call before any card.
OWNER_ONLY_ARGUMENTS: Mapping[str, tuple[str, ...]] = {"run_python": ("network",)}

_OWNER_TURN: ContextVar[bool] = ContextVar("owner_turn", default=False)


def is_owner_email(email: str | None) -> bool:
    """Return whether an email is the owner's, on a verified identity.

    Dev mode (``gateway_auth_enabled`` false) reads the email from a plaintext header or falls
    back to the owner, so an identity of that mode never counts. With no owner email
    configured, nobody is the owner.

    Args:
        email: The resolved identity email, or ``None``.

    Returns:
        ``True`` only for a verified identity that equals ``AGENT_OWNER_EMAIL``.
    """
    owner_email = settings.agent_owner_email
    return bool(
        settings.gateway_auth_enabled
        and owner_email
        and email
        and email.lower() == owner_email.lower()
    )


def is_owner_turn() -> bool:
    """Return whether the current context belongs to a turn of the owner.

    Returns:
        ``True`` inside a context that :func:`bind_owner_turn` marked, else ``False``.
    """
    return _OWNER_TURN.get()


def is_restricted_turn() -> bool:
    """Return whether the current turn is one of an identity that the stack must not trust (FRE-2007).

    A turn is restricted when the gateway checks identities (``gateway_auth_enabled``) and the turn
    is not the owner's. It fails closed: with authentication on, a context that no ingress marked
    (no identity) is restricted. With authentication off (dev, the eval stack) nobody has a
    verified identity, so no turn is restricted: the stack measures the production tool set.

    Returns:
        ``True`` for a turn that holds only the tools that are open to every identity.
    """
    return bool(settings.gateway_auth_enabled) and not _OWNER_TURN.get()


def tool_is_hidden(*, owner_only: bool, closed_to_other_users: bool) -> bool:
    """Return whether the current turn may neither list nor run a tool. The one predicate.

    The registry listing, the execution layer, the prompt assembly and the helpers all ask this
    function, so they cannot drift.

    Args:
        owner_only: ``ToolDefinition.owner_only``: the owner's own account (FRE-1747). Hidden
            from every turn that is not an owner turn, authentication on or off.
        closed_to_other_users: ``ToolDefinition.closed_to_other_users``: a tool that reaches the
            text of other users (FRE-2007). Hidden from a restricted turn only.

    Returns:
        ``True`` when the tool is closed to this turn.
    """
    if owner_only and not _OWNER_TURN.get():
        return True
    return closed_to_other_users and is_restricted_turn()


def closed_arguments(tool_name: str) -> tuple[str, ...]:
    """Return the arguments of a tool that the current turn may not set (FRE-2007).

    Args:
        tool_name: The tool.

    Returns:
        The argument names for a restricted turn, an empty tuple for any other turn.
    """
    if not is_restricted_turn():
        return ()
    return OWNER_ONLY_ARGUMENTS.get(tool_name, ())


def bind_owner_turn(owner_turn: bool) -> Token[bool]:
    """Mark the current context as an owner turn, or as not one.

    The value is always set, ``False`` included. A context that inherits an owner turn (a task
    that an owner turn started) and then binds a turn of another identity is therefore not an
    owner turn.

    Args:
        owner_turn: ``is_owner_email`` of the request's verified identity.

    Returns:
        The token for :func:`reset_owner_turn`.
    """
    return _OWNER_TURN.set(owner_turn)


def reset_owner_turn(token: Token[bool]) -> None:
    """Undo :func:`bind_owner_turn`. Call it in a ``finally``.

    Args:
        token: The value that :func:`bind_owner_turn` returned.
    """
    _OWNER_TURN.reset(token)
