"""FRE-2001: a message that the secret filter cannot read gives no passage, and the others still do."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from personal_agent.memory import service as service_module
from personal_agent.memory.service import MemoryService


def _row(turn: str, text: str) -> dict[str, object]:
    return {
        "turn_id": turn,
        "session_id": "s",
        "timestamp": "2026-02-07T10:00:00+00:00",
        "user_message": text,
        "assistant_response": None,
        "properties": "{}",
    }


@pytest.mark.asyncio
async def test_a_filter_fault_drops_one_message_not_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = MemoryService()  # fre-375-allow: unit test, the index query is replaced
    svc.connected = True
    svc.driver = object()
    svc.message_candidate_turns = AsyncMock(  # type: ignore[method-assign]
        return_value=[_row("bad", "fault text"), _row("good", "fine text")]
    )

    def redact(text: str) -> str:
        if "fault" in text:
            raise ValueError("the secret filter failed")
        return text

    monkeypatch.setattr(service_module, "_redact_message", redact)
    found = await svc.search_message_passages("text")
    assert [p.turn_id for p in found] == ["good"]
