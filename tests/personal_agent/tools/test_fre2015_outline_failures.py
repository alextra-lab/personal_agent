"""The failure answers of the ``outline`` tool, with a fake store (FRE-2015)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.exc import OperationalError

from personal_agent import conversation_outline as ol
from personal_agent.telemetry import TraceContext
from personal_agent.tools import outline as tool

_SESSION = "00000000-0000-4000-8000-000000002015"
_USER = UUID("00000000-0000-4000-8000-000000002016")


def _ctx(*, session: str | None = _SESSION, user: UUID | None = _USER) -> TraceContext:
    return TraceContext(trace_id="fre2015", session_id=session, user_id=user)


@pytest.fixture
def empty_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """A conversation that has no outline: the operation sees ``None``."""

    async def update(_session: UUID, _user: UUID, operation: Any, **_: Any) -> ol.Change:
        return operation(None, ol.Talk())

    monkeypatch.setattr(tool.store, "update", update)


@pytest.mark.asyncio
@pytest.mark.parametrize(("session", "user"), [(None, _USER), ("no-uuid", _USER), (_SESSION, None)])
async def test_a_call_without_a_conversation_is_refused(
    session: str | None, user: UUID | None
) -> None:
    """No session, a broken session id or no user: nothing is read or written."""
    with pytest.raises(tool.OutlineToolError) as failure:
        await tool.outline_executor(ctx=_ctx(session=session, user=user), op="show")
    assert failure.value.code == "no_conversation"


@pytest.mark.asyncio
async def test_an_unknown_operation_is_refused(empty_store: None) -> None:
    """The answer names the valid operations."""
    with pytest.raises(tool.OutlineToolError) as failure:
        await tool.outline_executor(ctx=_ctx(), op="shuffle")
    assert failure.value.code == "invalid_arguments"
    assert "show" in str(failure.value)


@pytest.mark.asyncio
async def test_show_without_an_outline_says_so(empty_store: None) -> None:
    """A refusal of the list becomes the refusal of the tool."""
    with pytest.raises(tool.OutlineToolError) as failure:
        await tool.outline_executor(ctx=_ctx(), op="show")
    assert failure.value.code == "no_outline"


@pytest.mark.asyncio
async def test_a_conversation_that_is_not_stored_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store finds no row of this user."""

    async def update(*_: Any, **__: Any) -> ol.Change:
        raise tool.store.NoSession

    monkeypatch.setattr(tool.store, "update", update)
    with pytest.raises(tool.OutlineToolError) as failure:
        await tool.outline_executor(ctx=_ctx(), op="show")
    assert failure.value.code == "no_conversation"


@pytest.mark.asyncio
async def test_a_database_failure_gives_outline_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The person hears that it does not work now, and the call can be repeated once."""

    async def update(*_: Any, **__: Any) -> ol.Change:
        raise OperationalError("statement", {}, Exception("down"))

    monkeypatch.setattr(tool.store, "update", update)
    with pytest.raises(tool.OutlineToolError) as failure:
        await tool.outline_executor(ctx=_ctx(), op="show")
    assert failure.value.code == "outline_unavailable"
