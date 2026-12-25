"""FRE-2001: the definition of the message index, read from the statement that creates it."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from personal_agent.memory.service import MESSAGE_FULLTEXT_INDEX, MemoryService


@pytest.mark.asyncio
async def test_the_index_covers_the_two_messages_of_a_turn_and_folds_accents() -> None:
    svc = MemoryService()  # fre-375-allow: unit test, a fake driver, no connection
    run = AsyncMock()
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=MagicMock(run=run))
    session.__aexit__ = AsyncMock(return_value=None)
    svc.driver = MagicMock()
    svc.driver.session.return_value = session
    svc.connected = True

    assert await svc.ensure_message_fulltext_index() is True

    statement = run.await_args.args[0]
    assert f"CREATE FULLTEXT INDEX {MESSAGE_FULLTEXT_INDEX} IF NOT EXISTS" in statement
    assert "FOR (n:Turn)" in statement
    assert "[n.user_message, n.assistant_response]" in statement
    assert "'standard-folding'" in statement
    # The old index is another one: its name and its two labels are not touched.
    assert MESSAGE_FULLTEXT_INDEX != "turn_entity_fulltext"


@pytest.mark.asyncio
async def test_a_service_that_is_not_connected_builds_no_index() -> None:
    svc = MemoryService()  # fre-375-allow: unit test, never connected
    assert await svc.ensure_message_fulltext_index() is False
