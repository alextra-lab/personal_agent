"""FRE-2011: the trial of a second judge. The fakes only: no network, no database, invented content.

Each judge applies the whole rule alone. The item takes the red verdict of either judge. The second judge reads
after the first judge has read every statement, on the same passages, and a second judge that fails leaves the
first judge alone.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from typing import Any
from uuid import uuid4

import httpx
import pytest
import structlog

from personal_agent.config import settings
from personal_agent.fact_check import runner, slm
from personal_agent.fact_check.pipeline import (
    Counts,
    ItemResult,
    JudgeRun,
    SecondJudge,
    Statement,
    check_answer,
    combine,
)
from personal_agent.fact_check.rule import Limits, Reading
from personal_agent.fact_check.slm import ModelUnavailableError, SecondJudgeClient
from tests.personal_agent.fact_check.fakes import FakeBudget, FakeJudge, FakeModel, FakeSearch

TODAY = date(2026, 12, 26)
CASE = "s1"
STATEMENT = "The current Prime Minister of Norland is Hana Verrin."
TOLERANT = "The Norland tower is about 300 meters tall."
RED = (0.0, 1.0, 0.0)
GREEN = (0.97, 0.0, 0.03)
GREY = (0.0, 0.0, 1.0)


def _probs(*rows: tuple[float, float, float]) -> dict[tuple[str, int], tuple[float, float, float]]:
    return {(CASE, n): row for n, row in enumerate(rows, start=1)}


def _run(verdict: str, name: str = "j") -> JudgeRun:
    return JudgeRun(name, Limits(), (), (), verdict)  # type: ignore[arg-type]


async def _check(
    first: dict[tuple[str, int], tuple[float, float, float]],
    second: FakeJudge | None,
    *,
    statements: tuple[str, ...] = (STATEMENT,),
    second_limits: Limits | None = None,
    events: list[str] | None = None,
    on_item: Any = None,
) -> tuple[list[ItemResult], Counts, FakeModel, FakeSearch, FakeBudget]:
    model = FakeModel(probs=first, query="invented query words", events=events)
    if second is not None:
        second.events = events
    search = FakeSearch(CASE, statements[0])
    budget = FakeBudget(allowed=5)
    counts = Counts()
    items = await check_answer(
        model,
        search,
        budget,
        [Statement(t, t, n == 0) for n, t in enumerate(statements)],
        " ".join(statements),
        counts,
        Limits(),
        today=TODAY,
        on_item=on_item,
        private_at=None,
        judge_name="first-judge",
        second=SecondJudge(second, "second-judge", second_limits or Limits()) if second else None,
    )
    return items, counts, model, search, budget


# -- the combination ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("wrong", "confirmed", "wrong"),
        ("confirmed", "wrong", "wrong"),
        ("unclear", "wrong", "wrong"),
        ("wrong", "values_differ", "wrong"),
        ("values_differ", "confirmed", "values_differ"),
        ("confirmed", "values_differ", "values_differ"),
        ("confirmed", "unclear", "confirmed"),
        ("unclear", "confirmed", "confirmed"),
        ("confirmed", "confirmed", "confirmed"),
        ("unclear", "unclear", "unclear"),
        ("unclear", "no_source", "unclear"),
        ("no_source", "no_source", "no_source"),
    ],
)
def test_the_item_takes_the_red_verdict_of_either_judge_and_confirms_only_without_a_red(
    first: str, second: str, expected: str
) -> None:
    assert combine([_run(first, "a"), _run(second, "b")]).verdict == expected


def test_with_equal_verdicts_the_first_judge_decides() -> None:
    assert combine([_run("wrong", "a"), _run("wrong", "b")]).name == "a"
    assert combine([_run("unclear", "a"), _run("wrong", "b")]).name == "b"


# -- each judge applies the whole rule on its own ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_judge_alone_is_enough_for_a_wrong_and_the_items_name_both_judges() -> None:
    first = _probs(GREY, GREY, GREY)
    second = FakeJudge(_probs(RED, RED, GREY))  # two sites against, none for
    (item,), counts, _, _, _ = await _check(first, second)
    assert item.verdict == "wrong"
    assert [(j.name, j.verdict) for j in item.judges] == [
        ("first-judge", "unclear"),
        ("second-judge", "wrong"),
    ]
    # The links and the sentence come from the judge that raised it.
    assert item.sources and all(s.stance == "contradicts" for s in item.sources)
    assert item.found
    # Three passages and the safe loop (a red that nothing supports), all of it the second judge's.
    assert counts.second_items == 1 and counts.second_calls == 6 and counts.loops == 1


@pytest.mark.asyncio
async def test_one_site_against_is_not_a_wrong_for_the_second_judge_either() -> None:
    second = FakeJudge(_probs(RED, GREY, GREY))
    (item,), *_ = await _check(_probs(GREY, GREY, GREY), second)
    assert item.verdict == "unclear"


@pytest.mark.asyncio
async def test_a_site_for_the_statement_stops_the_red_of_the_second_judge() -> None:
    second = FakeJudge(_probs(RED, RED, GREEN))
    (item,), *_ = await _check(_probs(GREY, GREY, GREY), second)
    assert item.verdict == "unclear"


@pytest.mark.asyncio
async def test_the_second_judge_runs_the_safe_loop_on_its_own_red_cases_only() -> None:
    first = _probs(GREEN, GREEN, GREEN)  # the first judge confirms: no loop for it
    second = FakeJudge(_probs(RED, RED, GREY, GREY, GREEN))  # red, and passage 5 supports
    (item,), counts, *_ = await _check(first, second)
    assert counts.loops == 1  # the loop of the second judge only
    assert len(second.calls) == 5  # passages 1 to 3, then 4 and 5 (the loop stops at the support)
    assert (
        item.verdict == "confirmed"
    )  # the first judge confirms, the second is unclear after its loop
    assert item.judges[1].verdict == "unclear" and len(item.judges[1].more) == 2


@pytest.mark.asyncio
async def test_the_second_judge_with_a_red_that_survives_its_loop_says_wrong() -> None:
    second = FakeJudge(_probs(RED, RED, GREY, GREY, GREY, GREY))
    (item,), counts, *_ = await _check(_probs(GREEN, GREEN, GREEN), second)
    assert item.verdict == "wrong" and counts.loops == 1 and len(second.calls) == 6


@pytest.mark.asyncio
async def test_the_range_rule_holds_for_the_second_judge() -> None:
    second = FakeJudge(_probs(RED, RED, RED))
    (item,), counts, *_ = await _check(_probs(GREY, GREY, GREY), second, statements=(TOLERANT,))
    assert item.verdict == "values_differ" and counts.loops == 0
    assert item.judges[1].verdict == "values_differ"


@pytest.mark.asyncio
async def test_each_judge_has_its_own_thresholds() -> None:
    # 0.6 against: red for the first judge (0.5), not for a second judge that works at 0.7.
    rows = _probs((0.0, 0.6, 0.4), (0.0, 0.6, 0.4), GREY)
    strict = FakeJudge(rows)
    (item,), *_ = await _check(_probs(GREY, GREY, GREY), strict, second_limits=Limits(0.7, 0.9))
    assert item.verdict == "unclear"
    loose = FakeJudge(rows)
    (item,), *_ = await _check(_probs(GREY, GREY, GREY), loose, second_limits=Limits(0.5, 0.9))
    assert item.verdict == "wrong"
    assert (item.judges[1].limits.against, item.judges[1].limits.support) == (0.5, 0.9)


@pytest.mark.asyncio
async def test_the_first_judge_alone_decides_a_red_that_the_second_judge_does_not_share() -> None:
    (item,), *_ = await _check(
        _probs(RED, RED, GREY, GREY, GREY, GREY), FakeJudge(_probs(GREEN, GREEN, GREEN))
    )
    assert item.verdict == "wrong"
    assert [(j.name, j.verdict) for j in item.judges] == [
        ("first-judge", "wrong"),
        ("second-judge", "confirmed"),
    ]


# -- the order of the calls, the cost, the events --------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_calls_of_the_first_judge_come_before_every_call_of_the_second() -> None:
    events: list[str] = []
    second = FakeJudge(_probs(GREY, GREY, GREY))
    await _check(
        _probs(GREEN, GREEN, GREEN),
        second,
        statements=(STATEMENT, "The Norland national day is in June."),
        events=events,
    )
    assert events == ["first"] * 6 + ["second"] * 6


@pytest.mark.asyncio
async def test_the_second_judge_makes_no_search_and_takes_nothing_from_the_budget() -> None:
    _, counts, _, search, budget = await _check(
        _probs(GREEN, GREEN, GREEN),
        FakeJudge(_probs(RED, RED, RED)),
        statements=(STATEMENT, "The Norland national day is in June."),
    )
    assert len(search.queries) == 2 and budget.reserved == 2 and counts.searches == 2
    assert budget.spent == pytest.approx(2 * 0.012)


@pytest.mark.asyncio
async def test_items_are_handed_over_after_the_second_pass_with_a_second_judge() -> None:
    events: list[str] = []

    async def on_item(item: ItemResult) -> None:
        events.append("item")

    await _check(
        _probs(GREEN, GREEN, GREEN),
        FakeJudge(_probs(GREEN, GREEN, GREEN)),
        statements=(STATEMENT, "The Norland national day is in June."),
        events=events,
        on_item=on_item,
    )
    assert events == ["first"] * 6 + ["second"] * 6 + ["item", "item"]


@pytest.mark.asyncio
async def test_without_a_second_judge_each_item_comes_right_after_its_statement() -> None:
    events: list[str] = []

    async def on_item(item: ItemResult) -> None:
        events.append("item")

    items, counts, *_ = await _check(
        _probs(GREEN, GREEN, GREEN),
        None,
        statements=(STATEMENT, "The Norland national day is in June."),
        events=events,
        on_item=on_item,
    )
    assert events == ["first"] * 3 + ["item"] + ["first"] * 3 + ["item"]
    # The first judge is stored for every item, so that the trial report works in week 1.
    assert [[(j.name, j.verdict) for j in i.judges] for i in items] == [
        [("first-judge", "confirmed")]
    ] * 2
    assert counts.second_calls == 0 and counts.second_items == 0 and counts.second_down == ""


# -- the second judge fails --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_second_judge_that_does_not_answer_leaves_the_first_judge_alone_and_fails_nothing() -> (
    None
):
    second = FakeJudge(_probs(RED, RED, RED), error=ModelUnavailableError("TimeoutError"))
    items, counts, *_ = await _check(
        _probs(RED, RED, GREY, GREY, GREY, GREY),
        second,
        statements=(STATEMENT, "The Norland national day is in June."),
    )
    assert [i.verdict for i in items] == ["wrong", "wrong"]
    assert all([j.name for j in i.judges] == ["first-judge"] for i in items)
    assert counts.second_down == "TimeoutError" and counts.second_items == 0
    assert len(second.calls) == 1  # it stops at the first failure: no call after it


@pytest.mark.asyncio
async def test_a_fault_halfway_keeps_the_statements_that_the_second_judge_read() -> None:
    second = FakeJudge(
        _probs(GREEN, GREEN, GREEN), error=ModelUnavailableError("http_503"), error_at=4
    )
    items, counts, *_ = await _check(
        _probs(GREEN, GREEN, GREEN),
        second,
        statements=(STATEMENT, "The Norland national day is in June."),
    )
    assert [len(i.judges) for i in items] == [2, 1]
    assert counts.second_down == "http_503" and counts.second_items == 1


@pytest.mark.asyncio
async def test_a_fault_of_the_first_judge_still_hands_over_the_statements_it_read() -> None:
    model = FakeModel(probs=_probs(GREEN, GREEN, GREEN), raise_on_decide=(4, RuntimeError("down")))
    seen: list[ItemResult] = []

    async def on_item(item: ItemResult) -> None:
        seen.append(item)

    with pytest.raises(RuntimeError):
        await check_answer(
            model,
            FakeSearch(CASE, STATEMENT),
            FakeBudget(allowed=5),
            [
                Statement(STATEMENT, STATEMENT, True),
                Statement("Another claim.", "Another claim.", False),
            ],
            STATEMENT,
            Counts(),
            Limits(),
            today=TODAY,
            on_item=on_item,
            private_at=None,
            second=SecondJudge(FakeJudge(), "second-judge", Limits()),
        )
    assert len(seen) == 1 and [j.name for j in seen[0].judges] == ["judge"]


# -- what is stored and shown ----------------------------------------------------------------------------------------


def test_the_stored_entry_holds_probabilities_and_thresholds_and_no_text() -> None:
    run = JudgeRun(
        "second-judge",
        Limits(0.5, 0.9),
        (Reading(0.1, 0.9, 0.0),),
        (Reading(0.0, 0.0, 1.0),),
        "unclear",
    )
    assert run.stored() == {
        "name": "second-judge",
        "verdict": "unclear",
        "against": 0.5,
        "for": 0.9,
        "readings": [[0.1, 0.9, 0.0]],
        "more": [[0.0, 0.0, 1.0]],
    }
    assert run.as_json() == {"name": "second-judge", "verdict": "unclear"}


# -- the deadlines of the real second judge -------------------------------------------------------------------


OK = {
    "answers": {
        "v": {"probabilities": {"supported": 0.1, "contradicted": 0.85, "not_settled": 0.05}}
    }
}


@pytest.fixture(autouse=True)
def _idle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def idle(max_wait_s: float = 0.0) -> None:
        return None

    monkeypatch.setattr(slm, "wait_for_idle", idle)


def _second_client(
    handler: Any, monkeypatch: pytest.MonkeyPatch, timeouts: list[float | None]
) -> SecondJudgeClient:
    transport = httpx.MockTransport(handler)

    def guarded(**kwargs: Any) -> httpx.AsyncClient:
        timeouts.append(kwargs.get("timeout"))
        return httpx.AsyncClient(transport=transport, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(slm, "create_guarded_http_client", guarded)
    return SecondJudgeClient("nemotron-3.5-decision-8b")


@pytest.mark.asyncio
async def test_the_second_judge_has_ten_seconds_for_the_first_call_and_five_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    timeouts: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=OK)

    client = _second_client(handler, monkeypatch, timeouts)
    for _ in range(3):
        assert await client.decide("PAGE TEXT", "A statement.") == Reading(0.1, 0.85, 0.05)
    assert timeouts == [10.0, 5.0, 5.0]
    body = json.loads(seen[0].content)
    assert seen[0].url.path == "/v1/systemone"
    assert body["model"] == "nvidia/nemotron-3.5-decision-8b"
    assert body["state"] == {"passage": "PAGE TEXT", "statement": "A statement."}
    assert body["questions"]["v"]["instructions"] == slm.INSTRUCTIONS


@pytest.mark.asyncio
async def test_a_second_judge_that_is_late_raises_one_reason_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(slm, "SECOND_FIRST_CALL_S", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.0)
        return httpx.Response(200, json=OK)

    client = _second_client(slow, monkeypatch, [])
    with pytest.raises(ModelUnavailableError) as raised:
        await client.decide("PAGE TEXT", "A statement.")
    assert str(raised.value) == "TimeoutError"


@pytest.mark.asyncio
async def test_a_second_judge_that_is_not_reachable_raises_one_reason_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = _second_client(refuse, monkeypatch, [])
    with pytest.raises(ModelUnavailableError) as raised:
        await client.decide("PAGE TEXT", "A statement.")
    assert str(raised.value) == "ConnectError"


def test_the_second_judge_refuses_a_deployment_that_is_not_local_or_not_known() -> None:
    with pytest.raises(ModelUnavailableError):
        SecondJudgeClient("claude_sonnet")
    with pytest.raises(ModelUnavailableError):
        SecondJudgeClient("no-such-deployment")


# -- the setting -----------------------------------------------------------------------------------------------------


def test_the_setting_is_empty_by_default_and_the_catalog_key_resolves() -> None:
    fresh = type(settings)(_env_file=None)  # type: ignore[call-arg]
    assert fresh.fact_check_second_judge_model_key == ""
    assert (fresh.fact_check_second_against, fresh.fact_check_second_for) == (0.5, 0.9)
    assert runner.second_judge(uuid4()) is None
    from personal_agent.fact_check.slm import _resolve  # noqa: PLC0415

    assert _resolve("nemotron-3.5-decision-8b").model == "nvidia/nemotron-3.5-decision-8b"


def test_a_key_in_the_setting_builds_the_second_judge_with_its_own_thresholds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "fact_check_second_judge_model_key", "nemotron-3.5-decision-8b")
    monkeypatch.setattr(settings, "fact_check_second_against", 0.6)
    monkeypatch.setattr(settings, "fact_check_second_for", 0.8)
    second = runner.second_judge(uuid4())
    assert second is not None and second.name == "nemotron-3.5-decision-8b"
    assert second.limits == Limits(against=0.6, support=0.8)


def test_a_key_that_is_not_usable_writes_one_log_line_and_leaves_the_first_judge_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "fact_check_second_judge_model_key", "claude_sonnet")
    session_id = uuid4()
    with structlog.testing.capture_logs() as logs:
        assert runner.second_judge(session_id) is None
    (line,) = logs
    assert line["event"] == "fact_check_second_judge_unusable"
    assert line["session_id"] == str(session_id) and line["reason"] == "not_local"


# -- the decision model is no chat model ----------------------------------------------------------------------------


def test_the_decision_deployment_is_no_candidate_of_the_chat_picker_or_of_any_chat_role() -> None:
    from personal_agent.config import load_model_config  # noqa: PLC0415
    from personal_agent.config.model_loader import role_candidates  # noqa: PLC0415
    from personal_agent.llm_client.models import ModelKind  # noqa: PLC0415

    config = load_model_config()
    key = "nemotron-3.5-decision-8b"
    assert config.models[key].kind is ModelKind.DECISION
    availability = {provider: True for provider in config.providers}
    served = {"slm_local": {m.id for m in config.models.values()}}  # the server lists it
    for role in config.roles:
        assert key not in role_candidates(role, config, availability, served_model_ids=served)
    assert not [r for r, binding in config.roles.items() if binding.deployment == key]
