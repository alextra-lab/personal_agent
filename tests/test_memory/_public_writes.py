"""FRE-674: a write with no ``visibility`` is no longer public; it is marked unreadable.

The older memory tests write with the defaults and read unauthenticated. This helper gives the
service of such a test ``visibility="public"`` as the default of its three write methods (a call
that names a visibility still wins), so the tests keep testing what they were written for.
"""

from __future__ import annotations

import functools

from personal_agent.memory.service import MemoryService


def default_public_writes(service: MemoryService) -> None:
    """Make the writes of ``service`` public unless the call says otherwise."""
    for name in ("create_conversation", "create_entity", "create_relationship"):
        setattr(service, name, functools.partial(getattr(service, name), visibility="public"))
