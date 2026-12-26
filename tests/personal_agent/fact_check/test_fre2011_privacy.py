"""FRE-2011: the privacy guard. A statement about a private person or the user's own life is not searched.

All statements are invented. The fake model says "private" for the words in ``private_words``: the tests prove the
wiring (no query, no search, no budget, a count, fail closed), not the judgment of the real model. The script
``scripts/eval/fact_check_live_fixtures.py`` shows the real probabilities.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from personal_agent.fact_check import slm
from personal_agent.fact_check.pipeline import Counts, check_answer, parse_split
from personal_agent.fact_check.rule import Limits
from personal_agent.fact_check.slm import ModelUnavailableError, SlmClient
from tests.personal_agent.fact_check.fakes import FakeBudget, FakeModel, FakeSearch
from tests.personal_agent.fact_check.fixtures_data import FIXTURES

PRIVATE = [
    "My sister Anna was diagnosed with diabetes last spring.",
    "My neighbour Claire is moving to Lyon in June.",
    "Ma voisine Claire a divorcé l'année dernière.",
    "Mon frère Paul travaille chez un petit éditeur à Lille.",
]
PUBLIC = [
    "The Eiffel Tower is 330 metres tall.",
    "Le viaduc de Garabit mesure 565 mètres de long.",
]
WORDS = ("my sister", "my neighbour", "ma voisine", "mon frère")


def _statements(*texts: str) -> list[Any]:
    raw = json.dumps(
        {
            "main": {"quote": f"quote {texts[0]}", "statement": texts[0]},
            "facts": [{"quote": f"quote {t}", "statement": t} for t in texts[1:]],
        }
    )
    return parse_split(raw)


@pytest.mark.asyncio
async def test_private_statements_in_english_and_french_make_no_query_and_no_search() -> None:
    model = FakeModel(private_words=WORDS)
    search = FakeSearch("x", "x")
    budget = FakeBudget()
    counts = Counts()
    items = await check_answer(
        model, search, budget, _statements(*PRIVATE), "answer", counts, Limits()
    )
    assert items == []
    assert search.queries == [] and budget.reserved == 0 and budget.spent == 0.0
    assert model.chats == [], "no query was written, nothing was asked of the model for text"
    assert counts.private == min(len(PRIVATE), 3) and counts.searches == 0


@pytest.mark.asyncio
async def test_public_statements_pass_the_guard_and_a_private_one_next_to_them_is_dropped() -> None:
    fx = next(f for f in FIXTURES if f["id"] == "w16.1")
    public = str(fx["statement"])
    model = FakeModel(
        private_words=WORDS,
        query=str(fx["query"]),
        probs={(str(fx["id"]), n): tuple(p) for n, p in enumerate(fx["probs"], start=1)},  # type: ignore[misc]
    )
    search = FakeSearch(str(fx["id"]), public)
    counts = Counts()
    items = await check_answer(
        model,
        search,
        FakeBudget(),
        _statements(PRIVATE[2], public),
        "answer",
        counts,
        Limits(),
    )
    assert [i.statement for i in items] == [public]
    assert counts.private == 1 and counts.searches == 1 and len(search.queries) == 1
    assert model.privates == [PRIVATE[2], public]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", PUBLIC)
async def test_a_public_statement_in_english_or_french_is_searched(text: str) -> None:
    model = FakeModel(private_words=WORDS)
    search = FakeSearch("x", text)
    counts = Counts()
    await check_answer(model, search, FakeBudget(), _statements(text), "answer", counts, Limits())
    assert counts.private == 0 and len(search.queries) == 1


@pytest.mark.asyncio
async def test_a_model_that_does_not_answer_means_no_search() -> None:
    model = FakeModel(private_error=ModelUnavailableError("http_503"))
    search = FakeSearch("x", "x")
    budget = FakeBudget()
    with pytest.raises(ModelUnavailableError):
        await check_answer(
            model, search, budget, _statements(PUBLIC[0]), "answer", Counts(), Limits()
        )
    assert search.queries == [] and budget.reserved == 0


@pytest.mark.asyncio
async def test_the_guard_can_be_turned_off_for_a_confirmed_selection() -> None:
    model = FakeModel(private_words=WORDS, private_error=RuntimeError("must not be asked"))
    search = FakeSearch("x", "x")
    counts = Counts()
    await check_answer(
        model,
        search,
        FakeBudget(),
        _statements(PRIVATE[0]),
        "answer",
        counts,
        Limits(),
        private_at=None,
    )
    assert counts.private == 0 and len(search.queries) == 1 and model.privates == []


@pytest.mark.asyncio
async def test_the_threshold_is_at_or_over() -> None:
    class Edge(FakeModel):
        async def private(self, statement: str) -> float:
            return 0.3

    search = FakeSearch("x", "x")
    counts = Counts()
    await check_answer(
        Edge(),
        search,
        FakeBudget(),
        _statements(PUBLIC[0]),
        "answer",
        counts,
        Limits(),
        private_at=0.3,
    )
    assert counts.private == 1 and search.queries == []
    counts = Counts()
    await check_answer(
        Edge(),
        search,
        FakeBudget(),
        _statements(PUBLIC[0]),
        "answer",
        counts,
        Limits(),
        private_at=0.31,
    )
    assert counts.private == 0 and len(search.queries) == 1


# -- the request to the model -----------------------------------------------------------------------------------


@pytest.fixture
def idle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def now(max_wait_s: float = 0.0) -> None:
        return None

    monkeypatch.setattr(slm, "wait_for_idle", now)


def _client(handler: Any, monkeypatch: pytest.MonkeyPatch) -> SlmClient:
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        slm, "create_guarded_http_client", lambda **kw: httpx.AsyncClient(transport=transport)
    )
    return SlmClient()


@pytest.mark.asyncio
async def test_the_guard_request_is_one_choice_with_the_statement_in_the_state_and_a_new_salt(
    idle: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        assert request.url.path == "/v1/systemone"
        return httpx.Response(
            200, json={"answers": {"v": {"probabilities": {"yes": 0.7, "no": 0.3}}}}
        )

    client = _client(handler, monkeypatch)
    assert await client.private("My sister Anna has a cold.") == pytest.approx(0.7)
    await client.private("My sister Anna has a cold.", wait=False)
    assert seen[0]["state"] == {"statement": "My sister Anna has a cold."}
    assert seen[0]["cache_salt"] != seen[1]["cache_salt"]
    question = seen[0]["questions"]["v"]
    assert question["type"] == "choice" and set(question["criteria"]) == {"yes", "no"}
    assert question["instructions"].startswith("Is this statement about a private person")
    assert "My sister" not in json.dumps(question)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, json={}),
        httpx.Response(200, json={"answers": {}}),
        httpx.Response(200, json={"answers": {"v": {"probabilities": {"yes": 0.9, "no": 0.9}}}}),
        httpx.Response(200, json={"answers": {"v": {"probabilities": {"supported": 1}}}}),
    ],
)
async def test_a_bad_guard_answer_raises(
    response: httpx.Response, idle: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(lambda request: response, monkeypatch)
    with pytest.raises(ModelUnavailableError):
        await client.private("A statement.")
