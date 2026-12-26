"""FRE-674: stances belong to the user who asserted them (the Person node of ``user_id``).

The older stance tests were written for the single ``is_owner`` node. This helper gives the
service of such a test the user of the test, so the calls of the test stay as they were: the
three stance methods take that user by default (a call that names a user still wins).
"""

from __future__ import annotations

import functools
from uuid import UUID

from personal_agent.memory.service import MemoryService


async def bind_stance_user(service: MemoryService, user_id: UUID) -> None:
    """Make sure the Person of ``user_id`` exists and bind it as the user of the stance calls."""
    assert service.driver is not None
    async with service.driver.session() as s:
        await s.run("MERGE (:Person {user_id: $uid})", uid=str(user_id))
    for name in ("assert_stance", "query_current_stances", "query_stance_history"):
        setattr(service, name, functools.partial(getattr(service, name), user_id=user_id))
