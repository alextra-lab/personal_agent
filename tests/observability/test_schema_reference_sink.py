"""The read of the newest schema-reference result doc (FRE-1897)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from personal_agent.observability.schema_reference.sink import newest_run_at


class _Es:
    def __init__(self, reply: dict[str, Any]) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    async def search(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return self.reply


@pytest.mark.asyncio
async def test_the_newest_run_is_read_newest_first_and_read_only() -> None:
    """One search, newest first, and no error for a missing index."""
    es = _Es({"hits": {"hits": [{"_source": {"run_at": "2026-12-20T10:00:00Z"}}]}})
    found = await newest_run_at(es, prefix="agent-monitors-schema-reference")  # type: ignore[arg-type]
    assert found == datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    (call,) = es.calls
    assert call["index"] == "agent-monitors-schema-reference-*"
    assert call["size"] == 1
    assert call["sort"][0]["run_at"]["order"] == "desc"
    assert call["ignore_unavailable"] is True
    assert call["allow_no_indices"] is True


@pytest.mark.asyncio
async def test_no_doc_or_no_index_means_the_check_never_ran() -> None:
    """An empty reply is a first run."""
    es = _Es({"hits": {"hits": []}})
    assert await newest_run_at(es, prefix="p") is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_run_time_without_a_zone_is_read_as_utc() -> None:
    """A naive time is UTC."""
    es = _Es({"hits": {"hits": [{"_source": {"run_at": "2026-12-20T10:00:00"}}]}})
    found = await newest_run_at(es, prefix="p")  # type: ignore[arg-type]
    assert found == datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
