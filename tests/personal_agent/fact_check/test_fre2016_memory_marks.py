"""FRE-2016: ``search_memory`` and the recall of the gateway mark a turn that the person corrected.

Invented data only. The rows of Postgres are a fake with the same signature as the store function; the
SQL itself (own rows, the decision, other users) is checked on the test database in ``test_fre2016_db.py``.
"""

# ruff: noqa: D103

from __future__ import annotations

import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import structlog

from personal_agent.config import settings
from personal_agent.fact_check import memory_mark, store
from personal_agent.memory.models import MemoryQueryResult, TurnNode
from personal_agent.memory.passages import Piece
from personal_agent.orchestrator.executor import _render_memory_section_with_ids
from personal_agent.request_gateway.context import _mark_corrected_episodes
from personal_agent.tools.memory_search import search_memory_executor

OWNER = UUID("00000000-0000-4000-8000-000000000042")
ITEM = UUID("00000000-0000-4000-8000-0000000000a1")
STATEMENT = "The Zorblax Tower opened in 1887."
VALUE = "Quillfeather says it opened in 1889."
_WHEN = datetime(2026, 2, 7, 10, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "fact_check_enabled", True)
    monkeypatch.setattr(settings, "memory_search_passages_enabled", True)


def _rows(*turns: str) -> Any:
    """A fake of ``store.corrected_statements``: the corrections of the given turns, for OWNER only."""
    asked: list[tuple[UUID | None, list[str]]] = []

    async def fake(user_id: UUID, message_ids: list[str]) -> list[store.CorrectedStatement]:
        asked.append((user_id, list(message_ids)))
        if user_id != OWNER:
            return []
        return [
            store.CorrectedStatement(t, ITEM, STATEMENT, VALUE) for t in turns if t in message_ids
        ]

    fake.asked = asked  # type: ignore[attr-defined]
    return fake


def _turn(turn_id: str) -> TurnNode:
    return TurnNode(
        turn_id=turn_id,
        timestamp=_WHEN,
        user_message="about the tower",
        summary="s",
        key_entities=[],
    )


def _piece(turn: str, role: str) -> Piece:
    return Piece(
        turn_id=turn,
        session_id="sess-old",
        timestamp=_WHEN,
        role="user" if role == "user" else "assistant",
        index=0,
        text=f"{role} text of {turn}",
        web_text_possible=False,
    )


def _service() -> MagicMock:
    service = MagicMock()
    service.connected = True
    service.query_claims = AsyncMock(return_value=[])
    service.query_memory = AsyncMock(
        return_value=MemoryQueryResult(conversations=[_turn("t1"), _turn("t2")], entities=[])
    )
    service.search_message_passages = AsyncMock(
        return_value=[_piece("t1", "assistant"), _piece("t1", "user"), _piece("t2", "assistant")]
    )
    return service


async def _search(user_id: UUID | None = OWNER) -> dict[str, Any]:
    fake_app = MagicMock()
    fake_app.memory_service = _service()
    ctx = SimpleNamespace(trace_id="tr", session_id="sess-now", user_id=user_id, authenticated=True)
    with patch.dict(sys.modules, {"personal_agent.service.app": fake_app}):
        return await search_memory_executor(  # type: ignore[no-any-return]
            query="tower", entity_names=["Tower"], ctx=ctx
        )


@pytest.mark.asyncio
async def test_ac7_a_corrected_turn_carries_the_mark_on_its_matched_turn_and_assistant_passage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _rows("t1")
    monkeypatch.setattr(store, "corrected_statements", fake)
    result = await _search()
    turns = {t["turn_id"]: t for t in result["matched_turns"]}
    assert turns["t1"]["user_correction"] == [{"statement": STATEMENT, "value": VALUE}]
    assert "user_correction" not in turns["t2"]
    passages = [(p["turn_id"], p["said_by"]) for p in result["passages"] if "user_correction" in p]
    assert passages == [("t1", "assistant")], "not the passage of the user, not another turn"
    assert result["user_correction_note"] == memory_mark.MARK_NOTE
    # One read serves the whole result.
    assert len(fake.asked) == 1 and fake.asked[0][0] == OWNER


@pytest.mark.asyncio
async def test_ac7_no_mark_after_a_withdrawal_for_another_user_or_with_the_switch_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "corrected_statements", _rows())  # a withdrawn item is not read
    plain = await _search()
    assert "user_correction_note" not in plain
    assert not any("user_correction" in p for p in plain["passages"])
    monkeypatch.setattr(store, "corrected_statements", _rows("t1"))
    other = await _search(UUID("00000000-0000-4000-8000-0000000000ff"))
    assert "user_correction_note" not in other
    assert not any("user_correction" in t for t in other["matched_turns"])
    none = await _search(None)
    assert "user_correction_note" not in none
    boom = AsyncMock(side_effect=AssertionError("no read with the switch off"))
    monkeypatch.setattr(store, "corrected_statements", boom)
    monkeypatch.setattr(settings, "fact_check_enabled", False)
    assert "user_correction_note" not in await _search()
    boom.assert_not_awaited()


@pytest.mark.asyncio
async def test_ac9_a_failed_read_leaves_the_search_result_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down(user_id: UUID, message_ids: list[str]) -> list[store.CorrectedStatement]:
        raise RuntimeError(f"database down {STATEMENT}")

    monkeypatch.setattr(store, "corrected_statements", down)
    with structlog.testing.capture_logs() as logs:
        result = await _search()
    assert result["matched_turns"] and "user_correction_note" not in result
    assert any(e["event"] == "fact_marks_unreadable" for e in logs)
    assert "Zorblax" not in str(logs)


def _episode(turn: str, summary: str = "We talked about a tower.") -> dict[str, Any]:
    return {
        "type": "episode",
        "conversation_id": turn,
        "user_message": "about the tower",
        "summary": summary,
        "key_entities": [],
        "timestamp": "2026-02-07T10:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_ac7_the_gateway_recall_marks_the_episode_of_a_corrected_turn_and_the_render_shows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _rows("t1")
    monkeypatch.setattr(store, "corrected_statements", fake)
    context = [
        _episode("t1"),
        _episode("t2"),
        {"type": "entity", "name": "Tower", "description": "A tall building."},
    ]
    await _mark_corrected_episodes(context, OWNER, "tr")
    assert STATEMENT in context[0]["user_correction"] and VALUE in context[0]["user_correction"]
    assert "user_correction" not in context[1] and "user_correction" not in context[2]
    assert fake.asked == [(OWNER, ["t1", "t2"])]
    section, _, _ = _render_memory_section_with_ids(context)
    line = next(ln for ln in section.splitlines() if "We talked about a tower." in ln and "(" in ln)
    # The old text stays; the correction follows it on the same line.
    assert line.index("We talked about a tower.") < line.index("The user corrected the statement")
    assert VALUE in section
    assert section.count("The user corrected the statement") == 1


@pytest.mark.asyncio
async def test_ac7_the_gateway_recall_marks_nothing_for_another_user_or_after_a_withdrawal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "corrected_statements", _rows("t1"))
    context = [_episode("t1")]
    await _mark_corrected_episodes(context, UUID("00000000-0000-4000-8000-0000000000ff"), "tr")
    await _mark_corrected_episodes(context, None, "tr")
    monkeypatch.setattr(store, "corrected_statements", _rows())
    await _mark_corrected_episodes(context, OWNER, "tr")
    assert "user_correction" not in context[0]
    section, _, _ = _render_memory_section_with_ids(context)
    assert "corrected" not in section


@pytest.mark.asyncio
async def test_ac9_the_gateway_recall_goes_on_when_the_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down(user_id: UUID, message_ids: list[str]) -> list[store.CorrectedStatement]:
        raise RuntimeError("database down")

    monkeypatch.setattr(store, "corrected_statements", down)
    context = [_episode("t1")]
    await _mark_corrected_episodes(context, OWNER, "tr")
    assert "user_correction" not in context[0]


@pytest.mark.asyncio
async def test_a_statement_with_quotes_and_a_newline_becomes_one_flat_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def nasty(user_id: UUID, message_ids: list[str]) -> list[store.CorrectedStatement]:
        return [store.CorrectedStatement("t1", ITEM, 'He said "x"\nthen left.', "y\n" + "z" * 900)]

    monkeypatch.setattr(store, "corrected_statements", nasty)
    marks = await memory_mark.corrections_by_turn(OWNER, ["t1"])
    entry = marks["t1"][0]
    assert entry["statement"] == "He said 'x' then left."
    assert "\n" not in entry["value"] and len(entry["value"]) <= 200
    assert memory_mark.mark_sentence([entry]).count('"') == 4


@pytest.mark.asyncio
async def test_a_probe_turn_reads_no_correction(monkeypatch: pytest.MonkeyPatch) -> None:
    boom = AsyncMock(side_effect=AssertionError("no read on a probe turn"))
    monkeypatch.setattr(store, "corrected_statements", boom)
    monkeypatch.setattr(memory_mark, "is_probe_turn", lambda: True)
    assert await memory_mark.corrections_by_turn(OWNER, ["t1"]) == {}
    boom.assert_not_awaited()
