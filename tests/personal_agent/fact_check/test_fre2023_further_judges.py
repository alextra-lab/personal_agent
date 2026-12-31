"""FRE-2023: further judges of the facts check. The fakes only: no network, no database, invented content.

The main judge alone decides the verdict, the links and the deciding sentence of an item. Each further judge reads
the same passages after the main judge, applies the whole rule alone with its own thresholds, and its result goes
only into ``fact_items.judges``. A further judge that fails ends only its own pass.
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
from pydantic import JsonValue

from personal_agent.config import settings
from personal_agent.config.settings import FurtherJudgeSetting
from personal_agent.fact_check import passages as passage_tools
from personal_agent.fact_check import runner, slm
from personal_agent.fact_check.pipeline import (
    Counts,
    FurtherJudge,
    ItemResult,
    JudgeRun,
    Statement,
    check_answer,
)
from personal_agent.fact_check.rule import Limits, Reading
from personal_agent.fact_check.slm import FurtherJudgeClient, ModelUnavailableError
from tests.personal_agent.fact_check.fakes import FakeBudget, FakeJudge, FakeModel, FakeSearch

TODAY = date(2026, 12, 26)
CASE = "s1"
STATEMENT = "The current Prime Minister of Norland is Hana Verrin."
OTHER = "The Norland national day is in June."
TOLERANT = "The Norland tower is about 300 meters tall."
RED = (0.0, 1.0, 0.0)
GREEN = (0.97, 0.0, 0.03)
GREY = (0.0, 0.0, 1.0)
KEY_A = "d1-2b"
KEY_B = "nemotron-3.5-decision-8b"


def _probs(*rows: tuple[float, float, float]) -> dict[tuple[str, int], tuple[float, float, float]]:
    return {(CASE, n): row for n, row in enumerate(rows, start=1)}


async def _check(
    first: dict[tuple[str, int], tuple[float, float, float]],
    further: list[FakeJudge],
    *,
    statements: tuple[str, ...] = (STATEMENT,),
    limits: list[Limits] | None = None,
    events: list[str] | None = None,
    on_item: Any = None,
) -> tuple[list[ItemResult], Counts, FakeModel, FakeSearch, FakeBudget]:
    """Check with the main judge ``first`` and the further judges ``further`` (named ``further-a``, ...)."""
    model = FakeModel(probs=first, query="invented query words", events=events)
    judges: list[FurtherJudge] = []
    for n, fake in enumerate(further):
        fake.events = events
        fake.label = f"further-{'ab'[n]}"
        judges.append(
            FurtherJudge(fake, f"further-{'ab'[n]}", (limits or [])[n] if limits else Limits())
        )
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
        judge_name="main-judge",
        further=judges,
    )
    return items, counts, model, search, budget


# -- the main judge alone decides (criterion 1) -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_red_verdict_of_a_further_judge_leaves_the_item_confirmed_and_both_verdicts_are_stored() -> (
    None
):
    first = _probs(GREEN, GREEN, GREEN)  # the main judge confirms
    further = FakeJudge(
        _probs(RED, RED, GREY)
    )  # two sites against, none for: wrong, after its safe loop
    (item,), counts, *_ = await _check(first, [further])
    assert item.verdict == "confirmed"
    assert [(j.name, j.verdict) for j in item.judges] == [
        ("main-judge", "confirmed"),
        ("further-a", "wrong"),
    ]
    # The links and the sentence come from the main judge: no contradicting link, no deciding sentence.
    assert item.found is None
    assert item.sources and all(s.stance != "contradicts" for s in item.sources)
    assert counts.verdicts == {"confirmed": 1}


@pytest.mark.asyncio
async def test_the_main_judge_alone_decides_a_red_that_the_further_judges_do_not_share() -> None:
    (item,), *_ = await _check(
        _probs(RED, RED, GREY, GREY, GREY, GREY), [FakeJudge(_probs(GREEN, GREEN, GREEN))]
    )
    assert item.verdict == "wrong"
    assert item.found and item.sources and all(s.stance == "contradicts" for s in item.sources)
    assert [(j.name, j.verdict) for j in item.judges] == [
        ("main-judge", "wrong"),
        ("further-a", "confirmed"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("main", "further", "expected"),
    [
        ((GREY, GREY, GREY), (RED, RED, RED), "unclear"),
        ((GREEN, GREEN, GREEN), (RED, RED, RED), "confirmed"),
        ((GREY, GREY, GREY), (GREEN, GREEN, GREEN), "unclear"),
        ((RED, RED, RED), (GREEN, GREEN, GREEN), "wrong"),
    ],
)
async def test_no_verdict_of_a_further_judge_changes_the_verdict_of_the_item(
    main: tuple[tuple[float, float, float], ...],
    further: tuple[tuple[float, float, float], ...],
    expected: str,
) -> None:
    probs_main = _probs(*main)
    # A passage 4 and 5 for the safe loop, so that a red verdict of the main judge stays red.
    if main[0] == RED:
        probs_main = _probs(*main, GREY, GREY, GREY)
    (item,), *_ = await _check(
        probs_main, [FakeJudge(_probs(*further)), FakeJudge(_probs(*further))]
    )
    assert item.verdict == expected


# -- each judge applies the whole rule on its own, with its own limits (criterion 2) -----------------------------------


@pytest.mark.asyncio
async def test_each_further_judge_uses_its_own_limits() -> None:
    # 0.6 against: red at 0.5, not red at 0.7.
    rows = _probs((0.0, 0.6, 0.4), (0.0, 0.6, 0.4), GREY, GREY, GREY, GREY)
    (item,), *_ = await _check(
        _probs(GREEN, GREEN, GREEN),
        [FakeJudge(rows), FakeJudge(rows)],
        limits=[Limits(0.7, 0.95), Limits(0.5, 0.9)],
    )
    verdicts = {j.name: (j.verdict, j.limits.against, j.limits.support) for j in item.judges}
    assert verdicts == {
        "main-judge": ("confirmed", 0.5, 0.9),
        "further-a": ("unclear", 0.7, 0.95),
        "further-b": ("wrong", 0.5, 0.9),
    }
    stored = {j["name"]: (j["against"], j["for"]) for j in (r.stored() for r in item.judges)}
    assert stored["further-a"] == (0.7, 0.95) and stored["further-b"] == (0.5, 0.9)
    assert item.verdict == "confirmed"


@pytest.mark.asyncio
async def test_when_the_first_further_judge_fails_the_second_still_reads_and_the_check_goes_on() -> (
    None
):
    broken = FakeJudge(_probs(RED, RED, RED), error=ModelUnavailableError("TimeoutError"))
    good = FakeJudge(_probs(GREEN, GREEN, GREEN))
    items, counts, *_ = await _check(
        _probs(GREEN, GREEN, GREEN), [broken, good], statements=(STATEMENT, OTHER)
    )
    assert [i.verdict for i in items] == ["confirmed", "confirmed"]
    assert all([j.name for j in i.judges] == ["main-judge", "further-b"] for i in items)
    assert len(broken.calls) == 1  # it stops at its first failure
    assert counts.further["further-a"].down == "TimeoutError"
    assert counts.further["further-a"].items == 0
    assert counts.further["further-b"].down == "" and counts.further["further-b"].items == 2


@pytest.mark.asyncio
async def test_a_further_judge_that_fails_halfway_keeps_the_statements_that_it_read() -> None:
    broken = FakeJudge(
        _probs(GREEN, GREEN, GREEN), error=ModelUnavailableError("http_503"), error_at=4
    )
    items, counts, *_ = await _check(
        _probs(GREEN, GREEN, GREEN), [broken], statements=(STATEMENT, OTHER)
    )
    assert [len(i.judges) for i in items] == [2, 1]
    assert counts.further["further-a"].down == "http_503" and counts.further["further-a"].items == 1


@pytest.mark.asyncio
async def test_a_further_judge_fails_the_second_one_is_not_told_and_the_main_judge_fault_still_hands_over() -> (
    None
):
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
            further=[FurtherJudge(FakeJudge(), "further-a", Limits())],
        )
    assert len(seen) == 1 and [j.name for j in seen[0].judges] == ["judge"]


# -- the safe loop, the type rule, the order of the calls, the cost ----------------------------------------------------


@pytest.mark.asyncio
async def test_a_further_judge_runs_the_safe_loop_on_its_own_red_cases_only() -> None:
    further = FakeJudge(_probs(RED, RED, GREY, GREY, GREEN))  # red, and passage 5 supports
    (item,), counts, *_ = await _check(_probs(GREEN, GREEN, GREEN), [further])
    assert counts.loops == 1 and len(further.calls) == 5
    assert item.judges[1].verdict == "unclear" and len(item.judges[1].more) == 2


@pytest.mark.asyncio
async def test_the_range_rule_holds_for_a_further_judge() -> None:
    further = FakeJudge(_probs(RED, RED, RED))
    (item,), counts, *_ = await _check(_probs(GREY, GREY, GREY), [further], statements=(TOLERANT,))
    assert counts.loops == 0 and item.judges[1].verdict == "values_differ"
    assert item.verdict == "unclear"


@pytest.mark.asyncio
async def test_all_calls_of_the_main_judge_come_before_each_further_judge_and_each_one_reads_in_turn() -> (
    None
):
    events: list[str] = []
    await _check(
        _probs(GREEN, GREEN, GREEN),
        [FakeJudge(_probs(GREY, GREY, GREY)), FakeJudge(_probs(GREY, GREY, GREY))],
        statements=(STATEMENT, OTHER),
        events=events,
    )
    assert events == ["first"] * 6 + ["further-a"] * 6 + ["further-b"] * 6


@pytest.mark.asyncio
async def test_further_judges_make_no_search_and_take_nothing_from_the_budget() -> None:
    _, counts, _, search, budget = await _check(
        _probs(GREEN, GREEN, GREEN),
        [FakeJudge(_probs(RED, RED, RED)), FakeJudge(_probs(RED, RED, RED))],
        statements=(STATEMENT, OTHER),
    )
    assert len(search.queries) == 2 and budget.reserved == 2 and counts.searches == 2
    assert budget.spent == pytest.approx(2 * 0.012)


@pytest.mark.asyncio
async def test_items_are_handed_over_after_every_pass_of_the_further_judges() -> None:
    events: list[str] = []

    async def on_item(item: ItemResult) -> None:
        events.append("item")

    await _check(
        _probs(GREEN, GREEN, GREEN),
        [FakeJudge(_probs(GREEN, GREEN, GREEN)), FakeJudge(_probs(GREEN, GREEN, GREEN))],
        statements=(STATEMENT, OTHER),
        events=events,
        on_item=on_item,
    )
    assert events == ["first"] * 6 + ["further-a"] * 6 + ["further-b"] * 6 + ["item", "item"]


@pytest.mark.asyncio
async def test_the_counts_and_the_seconds_of_an_item_stay_right_with_two_further_judges() -> None:
    a = FakeJudge(_probs(GREY, GREY, GREY), delay_s=0.05)
    b = FakeJudge(_probs(RED, RED, GREY), delay_s=0.05)  # red: it also runs the safe loop (6 calls)
    items, counts, *_ = await _check(
        _probs(GREEN, GREEN, GREEN), [a, b], statements=(STATEMENT, OTHER)
    )
    assert (counts.further["further-a"].calls, counts.further["further-b"].calls) == (6, 12)
    assert (counts.further["further-a"].items, counts.further["further-b"].items) == (2, 2)
    assert counts.judge_calls == 6 + 6 + 12
    # Each item holds the time of its own reads by both judges (3 + 6 calls of 0.05 s), and not of the other item.
    for item in items:
        assert 0.4 <= item.seconds < 0.8, item.seconds


@pytest.mark.asyncio
async def test_a_further_judge_with_no_passage_reads_nothing() -> None:
    model = FakeModel(probs={}, query="invented query words")
    further = FakeJudge()
    search = FakeSearch(CASE, STATEMENT, pages=0)
    counts = Counts()
    (item,) = await check_answer(
        model,
        search,
        FakeBudget(allowed=5),
        [Statement(STATEMENT, STATEMENT, True)],
        STATEMENT,
        counts,
        Limits(),
        today=TODAY,
        private_at=None,
        further=[FurtherJudge(further, "further-a", Limits())],
    )
    assert item.verdict == "no_source" and further.calls == []
    assert counts.further["further-a"].items == 0


# -- an empty list changes nothing (criterion 3) ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_further_judges_each_item_comes_right_after_its_statement() -> None:
    events: list[str] = []

    async def on_item(item: ItemResult) -> None:
        events.append("item")

    items, counts, *_ = await _check(
        _probs(GREEN, GREEN, GREEN),
        [],
        statements=(STATEMENT, OTHER),
        events=events,
        on_item=on_item,
    )
    assert events == ["first"] * 3 + ["item"] + ["first"] * 3 + ["item"]
    # The main judge is stored for every item, so that the trial report works in week 1.
    assert [[(j.name, j.verdict) for j in i.judges] for i in items] == [
        [("main-judge", "confirmed")]
    ] * 2
    assert counts.further == {} and counts.judge_calls == 6


# -- what is stored and shown ----------------------------------------------------------------------------------------


def test_the_stored_entry_holds_probabilities_and_thresholds_and_no_text() -> None:
    run = JudgeRun(
        "d1-2b",
        Limits(0.64, 0.95),
        (Reading(0.1, 0.9, 0.0),),
        (Reading(0.0, 0.0, 1.0),),
        "unclear",
    )
    assert run.stored() == {
        "name": "d1-2b",
        "verdict": "unclear",
        "against": 0.64,
        "for": 0.95,
        "readings": [[0.1, 0.9, 0.0]],
        "more": [[0.0, 0.0, 1.0]],
    }
    assert run.as_json() == {"name": "d1-2b", "verdict": "unclear"}


def test_the_text_of_the_question_to_the_decision_judge_has_not_changed() -> None:
    assert slm.INSTRUCTIONS == "Does the passage support the statement? Use only the passage."
    assert slm.CRITERIA == {
        "supported": "The passage states or directly implies that the statement is true.",
        "contradicted": "The passage states something that shows that the statement is false.",
        "not_settled": "The passage does not give enough information to decide.",
    }


def test_one_request_to_a_decision_judge_fits_the_8192_tokens_of_d1_2b() -> None:
    """A window has at most 250 words, so a request is far under 8192 tokens, even at one token a character."""
    word = "x" * 15
    hit = {
        "title": "T" * 500,
        "url": "https://site.example.org/page",
        "content": " ".join([word] * 600),
        "published_date": None,
    }
    (passage,) = passage_tools.pick([hit], "statement", "query", limit=1, today=TODAY)
    body = json.dumps(
        {
            "model": "LiquidAI/d1-2B",
            "cache_salt": "0" * 32,
            "state": {"passage": passage.text, "statement": "s" * 400},
            "questions": {
                "v": {
                    "type": "choice",
                    "instructions": slm.INSTRUCTIONS,
                    "criteria": slm.CRITERIA,
                }
            },
        }
    )
    assert len(body) < 5_200  # 5,101 measured: under 8192 even at one token for each character


# -- the deadlines of a real further judge -------------------------------------------------------------------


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


def _further_client(
    handler: Any, monkeypatch: pytest.MonkeyPatch, timeouts: list[float | None]
) -> FurtherJudgeClient:
    transport = httpx.MockTransport(handler)

    def guarded(**kwargs: Any) -> httpx.AsyncClient:
        timeouts.append(kwargs.get("timeout"))
        return httpx.AsyncClient(transport=transport, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(slm, "create_guarded_http_client", guarded)
    return FurtherJudgeClient(KEY_A)


@pytest.mark.asyncio
async def test_a_further_judge_has_ten_seconds_for_the_first_call_and_five_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    timeouts: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=OK)

    client = _further_client(handler, monkeypatch, timeouts)
    for _ in range(3):
        assert await client.decide("PAGE TEXT", "A statement.") == Reading(0.1, 0.85, 0.05)
    assert timeouts == [10.0, 5.0, 5.0]
    body = json.loads(seen[0].content)
    assert seen[0].url.path == "/v1/systemone"
    assert body["model"] == "LiquidAI/d1-2B"
    assert body["state"] == {"passage": "PAGE TEXT", "statement": "A statement."}
    assert body["questions"]["v"]["instructions"] == slm.INSTRUCTIONS


@pytest.mark.asyncio
async def test_a_further_judge_that_is_late_raises_one_reason_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(slm, "FURTHER_FIRST_CALL_S", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.0)
        return httpx.Response(200, json=OK)

    client = _further_client(slow, monkeypatch, [])
    with pytest.raises(ModelUnavailableError) as raised:
        await client.decide("PAGE TEXT", "A statement.")
    assert str(raised.value) == "TimeoutError"


@pytest.mark.asyncio
async def test_a_further_judge_that_is_not_reachable_raises_one_reason_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = _further_client(refuse, monkeypatch, [])
    with pytest.raises(ModelUnavailableError) as raised:
        await client.decide("PAGE TEXT", "A statement.")
    assert str(raised.value) == "ConnectError"


def test_a_further_judge_refuses_a_deployment_that_is_not_local_or_not_known() -> None:
    with pytest.raises(ModelUnavailableError):
        FurtherJudgeClient("claude_sonnet")
    with pytest.raises(ModelUnavailableError):
        FurtherJudgeClient("no-such-deployment")


# -- the setting (criteria 2 and 3) ----------------------------------------------------------------------------------


def _entries(*entries: tuple[str, float, float]) -> list[FurtherJudgeSetting]:
    return [FurtherJudgeSetting(key=k, against=a, support=f) for k, a, f in entries]


def test_the_setting_is_an_empty_list_by_default_and_no_further_judge_is_built() -> None:
    fresh = type(settings)(_env_file=None)
    assert fresh.fact_check_further_judges == []
    assert not hasattr(fresh, "fact_check_second_judge_model_key")
    assert runner.further_judges(uuid4()) == []


def test_the_env_form_is_a_json_list_with_the_key_for() -> None:
    fresh = type(settings)(
        _env_file=None,
        fact_check_further_judges=[{"key": KEY_A, "against": 0.64, "for": 0.95}],  # type: ignore[list-item]
    )
    (entry,) = fresh.fact_check_further_judges
    assert (entry.key, entry.against, entry.support) == (KEY_A, 0.64, 0.95)
    assert entry.model_dump() == {"key": KEY_A, "against": 0.64, "for": 0.95}


def test_the_env_variable_holds_the_json_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "AGENT_FACT_CHECK_FURTHER_JUDGES", '[{"key":"d1-2b","against":0.64,"for":0.95}]'
    )
    fresh = type(settings)(_env_file=None)
    assert fresh.fact_check_further_judges == _entries((KEY_A, 0.64, 0.95))


@pytest.mark.parametrize(
    "bad",
    [
        {"key": "", "against": 0.5, "for": 0.9},
        {"key": " d1-2b", "against": 0.5, "for": 0.9},
        {"key": KEY_A, "against": 1.5, "for": 0.9},
        {"key": KEY_A, "against": 0.5, "for": -0.1},
        {"key": KEY_A, "against": 0.5},
        {"key": KEY_A, "for": 0.9},
        {"key": KEY_A, "against": 0.5, "for": 0.9, "model": "x"},
    ],
)
def test_an_entry_with_a_missing_or_wrong_field_is_refused(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        type(settings)(_env_file=None, fact_check_further_judges=[bad])  # type: ignore[list-item]


def test_an_entry_is_frozen() -> None:
    entry = FurtherJudgeSetting(key=KEY_A, against=0.64, support=0.95)
    with pytest.raises(ValueError):
        entry.against = 0.1  # type: ignore[misc]


def test_the_entries_build_the_further_judges_in_order_with_their_own_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "fact_check_further_judges",
        _entries((KEY_A, 0.64, 0.95), (KEY_B, 0.995, 0.8)),
    )
    judges = runner.further_judges(uuid4())
    assert [(j.name, j.limits) for j in judges] == [
        (KEY_A, Limits(against=0.64, support=0.95)),
        (KEY_B, Limits(against=0.995, support=0.8)),
    ]
    assert all(isinstance(j.judge, FurtherJudgeClient) for j in judges)


def test_one_key_that_is_not_usable_leaves_the_other_judges_in_the_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "fact_check_further_judges",
        _entries(
            (KEY_A, 0.64, 0.95),
            ("claude_sonnet", 0.5, 0.9),
            ("no-such-key", 0.5, 0.9),
            (KEY_B, 0.9, 0.9),
        ),
    )
    session_id = uuid4()
    with structlog.testing.capture_logs() as logs:
        judges = runner.further_judges(session_id)
    assert [j.name for j in judges] == [KEY_A, KEY_B]
    lines = [
        (r["judge"], r["reason"]) for r in logs if r["event"] == "fact_check_further_judge_unusable"
    ]
    assert lines == [("claude_sonnet", "not_local"), ("no-such-key", lines[1][1])]
    assert all(r["session_id"] == str(session_id) for r in logs)


def test_a_repeated_key_and_the_key_of_the_main_judge_store_no_second_entry_with_the_same_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "fact_check_judge_model_key", KEY_B)
    monkeypatch.setattr(
        settings,
        "fact_check_further_judges",
        _entries((KEY_A, 0.64, 0.95), (KEY_A, 0.1, 0.1), (KEY_B, 0.5, 0.9)),
    )
    with structlog.testing.capture_logs() as logs:
        judges = runner.further_judges(uuid4())
    assert [(j.name, j.limits.against) for j in judges] == [(KEY_A, 0.64)]  # the first entry wins
    assert [(r["judge"], r["reason"]) for r in logs] == [
        (KEY_A, "duplicate"),
        (KEY_B, "main_judge"),
    ]


def test_an_edit_of_the_list_holds_from_the_next_read() -> None:
    from personal_agent.config import get_settings  # noqa: PLC0415
    from personal_agent.config.setting_overrides import (  # noqa: PLC0415
        apply_setting_overrides,
        replace_overrides,
    )

    try:
        replace_overrides(
            {"setting.fact_check_further_judges": [{"key": KEY_A, "against": 0.64, "for": 0.95}]}
        )
        apply_setting_overrides(at_start=False)
        assert [j.name for j in runner.further_judges(uuid4())] == [KEY_A]
        assert get_settings().fact_check_further_judges == _entries((KEY_A, 0.64, 0.95))
    finally:
        replace_overrides({})
        apply_setting_overrides(at_start=True)
    assert runner.further_judges(uuid4()) == []


def test_the_settings_menu_validates_the_list_and_applies_it_from_the_next_run() -> None:
    from personal_agent.config.setting_classes import setting_class  # noqa: PLC0415
    from personal_agent.service.settings_edit import (  # noqa: PLC0415
        SettingEditRefused,
        validate_override,
    )

    assert setting_class("fact_check_further_judges").applies == "next_turn"
    good: list[JsonValue] = [{"key": KEY_A, "against": 0.64, "for": 0.95}]
    assert validate_override("setting.fact_check_further_judges", good) == good
    for bad in ([{"key": KEY_A, "against": 2.0, "for": 0.95}], [{"key": KEY_A}], "d1-2b"):
        with pytest.raises(SettingEditRefused):
            validate_override("setting.fact_check_further_judges", bad)  # type: ignore[arg-type]


# -- the decision models are no chat models (criterion 4) -----------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "wire_id"), [(KEY_B, "nvidia/nemotron-3.5-decision-8b"), (KEY_A, "LiquidAI/d1-2B")]
)
def test_a_decision_deployment_is_no_candidate_of_the_chat_picker_or_of_any_chat_role(
    key: str, wire_id: str
) -> None:
    from personal_agent.config import load_model_config  # noqa: PLC0415
    from personal_agent.config.model_loader import role_candidates  # noqa: PLC0415
    from personal_agent.llm_client.models import ModelKind  # noqa: PLC0415

    config = load_model_config()
    assert config.models[key].kind is ModelKind.DECISION and config.models[key].id == wire_id
    availability = {provider: True for provider in config.providers}
    served = {"slm_local": {m.id for m in config.models.values()}}  # the server lists it
    for role in config.roles:
        assert key not in role_candidates(role, config, availability, served_model_ids=served)
    assert not [r for r, binding in config.roles.items() if binding.deployment == key]


def test_the_d1_2b_entry_has_the_values_of_the_model_server() -> None:
    from personal_agent.config import load_model_config  # noqa: PLC0415

    entry = load_model_config().models[KEY_A]
    assert (entry.id, entry.context_length, entry.max_concurrency) == ("LiquidAI/d1-2B", 8192, 1)
    assert entry.supports_function_calling is False
    assert slm._resolve(KEY_A).model == "LiquidAI/d1-2B"


@pytest.mark.parametrize("key", ["claude_sonnet", "gpt-6.1-sol", "no-such-deployment"])
def test_a_paid_or_unknown_key_is_refused_by_the_client(key: str) -> None:
    with pytest.raises(ModelUnavailableError):
        FurtherJudgeClient(key)
