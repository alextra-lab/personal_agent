"""FRE-1997 (stage 2) — readers of the stored conversation that must not count a mid-turn row as a turn."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from personal_agent.fact_check.store import _question_of_answer
from personal_agent.gateway.session_api import _session_to_dict

_T = "trace-1"


def _rows() -> list[dict[str, object]]:
    return [
        {"role": "user", "content": "earlier question", "trace_id": "trace-0"},
        {"role": "assistant", "content": "earlier answer", "trace_id": "trace-0"},
        {"role": "user", "content": "the request", "trace_id": _T},
        {"role": "user", "content": "also this", "trace_id": _T, "mid_turn": True},
        {"role": "user", "content": "and that", "trace_id": _T, "mid_turn": True},
    ]


def test_the_question_of_an_answer_is_the_request_then_what_was_sent_during_the_turn() -> None:
    """The request is not the last user row: the mid-turn rows follow it and join the question."""
    assert _question_of_answer(_rows(), _T) == "the request\n\nalso this\n\nand that"


def test_a_mid_turn_row_of_another_trace_is_not_part_of_the_question() -> None:
    """Only rows of the same trace belong to this answer."""
    rows = _rows()
    rows[3]["trace_id"] = "trace-other"
    assert _question_of_answer(rows, _T) == "the request\n\nand that"


def test_a_turn_without_a_mid_turn_row_keeps_its_question() -> None:
    """The ordinary case does not change."""
    assert _question_of_answer(_rows()[:3], _T) == "the request"
    assert _question_of_answer([], _T) == ""


def test_turn_count_leaves_out_the_mid_turn_rows() -> None:
    """A message that the owner sent during a turn is not a turn."""
    session = SimpleNamespace(
        session_id=uuid4(),
        created_at=datetime(2026, 12, 27, tzinfo=timezone.utc),
        last_active_at=None,
        mode="NORMAL",
        channel="CHAT",
        messages=_rows(),
        visibility="private",
    )
    out = _session_to_dict(session)
    assert out["turn_count"] == 2
    assert out["message_count"] == 5
