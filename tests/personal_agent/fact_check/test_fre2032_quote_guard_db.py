"""FRE-2032: the whole check on the test Postgres, with the quote that the model changed. Invented text only.

The model and the search are fakes: no network, no paid call.
"""

# ruff: noqa: D103, F811

from __future__ import annotations

import json

import pytest
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from personal_agent.config import settings
from personal_agent.fact_check import runner
from tests.personal_agent.fact_check.fakes import FakeModel
from tests.personal_agent.fact_check.test_fre2011_db import (  # noqa: F401 - fixtures
    _client,
    _events,
    _session,
    _set_lookup,
    _user,
    as_user,
    maker,
)
from tests.personal_agent.fact_check.test_fre2031_rounds_db import _job, _one, _search

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ANSWER = "The chips are made in Taiwan, to be exact — they're made in China, where the lines stand."


async def test_a_quote_that_the_model_changed_is_never_searched_and_is_counted(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "fact_check_daily_usd_per_user", None)
    monkeypatch.setattr(settings, "fact_check_min_relevance", "act")
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _session(maker, uid, ANSWER)
    listing = json.dumps(
        {
            "main": {
                "statement": "The chips are made in China, to be exact.",
                "quote": "made in China, to be exact",
                "relevance": "core",
            },
            "facts": [
                {
                    "statement": "The chips are made in Taiwan.",
                    "quote": "The chips are made in Taiwan, to be exact",
                    "relevance": "act",
                }
            ],
        }
    )
    search = _search()
    with structlog.testing.capture_logs() as logs:
        await runner.run_job(_job(sid, uid), FakeModel(listing=listing), search)
    check, items = await _one(uid)
    assert [i.statement for i in items] == ["The chips are made in Taiwan."]
    assert len(search.queries) == 1
    assert check.listed == 2
    assert check.not_checked == {"quote_not_in_answer": {"core": 1, "act": 0, "detail": 0}}
    done = next(r for r in logs if r["event"] == "fact_check_completed")
    assert done["quote_not_in_answer"] == 1
    assert "China, to be exact" not in repr(done)  # counts only, never the text
