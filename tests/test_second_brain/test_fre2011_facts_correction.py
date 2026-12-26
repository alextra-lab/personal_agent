"""FRE-2011: the consolidator gives a fact of a corrected statement the person's correction before it writes it."""

# ruff: noqa: D103

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from personal_agent.config import settings
from personal_agent.fact_check import corrections
from tests.test_second_brain.test_fre2002_facts_consolidation import (
    _capture,
    _extraction,
    _process,
    memory_service,  # noqa: F401 - the fixture of the module
)


@pytest.mark.asyncio
async def test_the_consolidator_writes_the_correction_not_the_wrong_claim(
    memory_service: MagicMock,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "fact_check_enabled", True)
    capture = _capture()
    asked: list[tuple[object, str]] = []

    async def corrected(user_id: object, message_id: str) -> list[tuple[str, str]]:
        asked.append((user_id, message_id))
        return [
            (
                "The Kestrel pump needs a 12 millimetre hose.",
                "The Kestrel pump needs a 16 millimetre hose.",
            )
        ]

    monkeypatch.setattr(corrections.store, "corrected_statements", corrected)
    await _process(memory_service, capture, _extraction(capture))
    (fact,) = memory_service.write_facts.await_args.args[0]
    assert fact["content"] == "The Kestrel pump needs a 16 millimetre hose."
    assert asked == [(capture.user_id, capture.trace_id)]


@pytest.mark.asyncio
async def test_with_the_switch_off_the_consolidator_does_not_read_the_fact_tables(
    memory_service: MagicMock,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "fact_check_enabled", False)
    boom = AsyncMock(
        side_effect=AssertionError("no statement may name the tables when the switch is off")
    )
    monkeypatch.setattr(corrections.store, "corrected_statements", boom)
    capture = _capture()
    await _process(memory_service, capture, _extraction(capture))
    (fact,) = memory_service.write_facts.await_args.args[0]
    assert fact["content"] == "The Kestrel pump needs a 12 millimetre hose."
    boom.assert_not_awaited()
