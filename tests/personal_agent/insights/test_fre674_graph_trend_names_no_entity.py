"""FRE-674: the graph trend insight uses counts only; no entity name leaves the query.

The insights job runs for no user. An entity name can come from the private conversation of any
user, so the query returns the mention counts and the insight text names no entity.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from personal_agent.insights.engine import InsightsEngine


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def __aiter__(self) -> _Result:
        self._it = iter(self._rows)
        return self

    async def __anext__(self) -> dict[str, Any]:
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration from None


@pytest.mark.asyncio
async def test_the_trend_query_returns_no_name_and_the_insight_names_no_entity() -> None:
    """The trend query selects counts only, and the insight text holds no entity name."""
    queries: list[str] = []

    async def run(query: str, **_: Any) -> _Result:
        queries.append(query)
        return _Result([{"mentions": 9}, {"mentions": 1}])

    session = MagicMock()
    session.run = run
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    memory = MagicMock()
    memory.connected = True
    memory.driver.session = MagicMock(return_value=session)
    engine = InsightsEngine(telemetry_queries=AsyncMock(), memory_service=memory)

    insights = await engine._build_graph_trend_insights(days=7)

    assert len(insights) == 1
    assert "e.name" not in queries[0]
    assert "entity" not in insights[0].evidence  # no name in the evidence
    assert "'" not in insights[0].summary  # the old text quoted the name
    assert insights[0].evidence["entity_mentions"] == 9
