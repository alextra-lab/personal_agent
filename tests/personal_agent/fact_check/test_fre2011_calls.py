"""FRE-2011: the calls to the local model, the search wrapper, the priority of a turn and the correction match.

No network: the model server is an ``httpx.MockTransport``, the providers are fakes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
import structlog

from personal_agent.fact_check import corrections, slm
from personal_agent.fact_check.rule import Reading
from personal_agent.fact_check.slm import ModelUnavailableError, SlmClient
from personal_agent.fact_check.views import check_json, icon
from personal_agent.tools import web


def _client_with(
    handler: Callable[[httpx.Request], httpx.Response], monkeypatch: pytest.MonkeyPatch
) -> SlmClient:
    transport = httpx.MockTransport(handler)

    def guarded(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(slm, "create_guarded_http_client", guarded)
    return SlmClient()


#: The real waiter, kept before the fixture below replaces it for the other tests.
REAL_WAIT = slm.wait_for_idle


@pytest.fixture(autouse=True)
def _idle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def idle(max_wait_s: float = 0.0) -> None:
        return None

    monkeypatch.setattr(slm, "wait_for_idle", idle)


OK = {
    "answers": {
        "v": {"probabilities": {"supported": 0.1, "contradicted": 0.85, "not_settled": 0.05}}
    }
}


@pytest.mark.asyncio
async def test_the_decision_request_has_a_new_salt_each_call_and_the_page_only_in_the_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=OK)

    client = _client_with(handler, monkeypatch)
    first = await client.decide("PAGE TEXT", "A statement.", "2026-12-26")
    await client.decide("PAGE TEXT", "A statement.", "2026-12-26")
    assert first == Reading(0.1, 0.85, 0.05)
    bodies = [json.loads(r.content) for r in seen]
    assert all(r.url.path == "/v1/systemone" for r in seen)
    assert bodies[0]["cache_salt"] != bodies[1]["cache_salt"]
    assert bodies[0]["state"] == {
        "passage": "PAGE TEXT",
        "statement": "A statement.",
        "today": "2026-12-26",
    }
    assert bodies[0]["model"] == "unsloth/qwen4-35b-a3b"
    question = bodies[0]["questions"]["v"]
    assert question["type"] == "choice"
    assert question["instructions"] == slm.INSTRUCTIONS and question["criteria"] == slm.CRITERIA
    assert "PAGE TEXT" not in json.dumps({k: v for k, v in bodies[0].items() if k != "state"})


@pytest.mark.asyncio
async def test_a_server_that_refuses_the_date_gets_one_retry_without_it_and_no_date_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        state = json.loads(request.content)["state"]
        states.append(state)
        return httpx.Response(422 if "today" in state else 200, json=OK)

    client = _client_with(handler, monkeypatch)
    await client.decide("p", "s", "2026-12-26")
    await client.decide("p", "s", "2026-12-26")
    assert ["today" in s for s in states] == [True, False, False]


@pytest.mark.asyncio
async def test_the_chat_call_is_temperature_zero_with_thinking_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}]})

    client = _client_with(handler, monkeypatch)
    assert await client.chat("SYSTEM", "USER", max_tokens=60) == "hello"
    body = seen[0]
    assert body["temperature"] == 0 and body["max_tokens"] == 60
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx.Response(503, json={}), "http_503"),
        (httpx.Response(200, content=b"not json"), "bad_json"),
        (httpx.Response(200, json={"answers": {}}), "bad_decision_answer"),
        (
            httpx.Response(
                200,
                json={
                    "answers": {
                        "v": {
                            "probabilities": {"supported": 1, "contradicted": 1, "not_settled": 1}
                        }
                    }
                },
            ),
            "bad_decision_answer",
        ),
    ],
)
async def test_a_bad_server_answer_is_one_reason_code(
    response: httpx.Response, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client_with(lambda request: response, monkeypatch)
    with pytest.raises(ModelUnavailableError) as raised:
        await client.decide("p", "s", "2026-12-26")
    assert str(raised.value) == reason


def test_a_deployment_that_is_not_local_is_refused() -> None:
    with pytest.raises(ModelUnavailableError, match="not_local"):
        SlmClient(chat_key="claude_sonnet")
    with pytest.raises(ModelUnavailableError, match="not_local"):
        SlmClient(judge_key="claude_sonnet")
    with pytest.raises(ModelUnavailableError, match="unknown_deployment"):
        SlmClient(judge_key="no-such-model")


@pytest.mark.asyncio
async def test_the_judge_can_be_another_deployment_by_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The judge key is a setting: a second local deployment needs no code change."""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=OK)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        slm, "create_guarded_http_client", lambda **kw: httpx.AsyncClient(transport=transport)
    )
    client = SlmClient(judge_key="nemochonk")
    await client.decide("p", "s", "2026-12-26")
    assert seen[0]["model"] == "nemochonk"


# -- a turn goes first ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_call_waits_while_a_turn_is_live_and_gives_up_after_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from personal_agent.service import request_tasks

    live = [SimpleNamespace(state="live")]
    monkeypatch.setattr(
        request_tasks,
        "get_request_task_registry",
        lambda: SimpleNamespace(records=lambda: tuple(live)),
    )
    monkeypatch.setattr(slm, "_IDLE_POLL_S", 0.01)
    waiter = asyncio.create_task(REAL_WAIT(5.0))
    await asyncio.sleep(0.05)
    assert not waiter.done(), "a live turn holds the check back"
    live.clear()
    await asyncio.wait_for(waiter, 1.0)
    live.append(SimpleNamespace(state="live"))
    with pytest.raises(ModelUnavailableError, match="busy"):
        await REAL_WAIT(0.05)


# -- the search wrapper ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_search_records_the_cost_with_purpose_fact_check_and_logs_no_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from personal_agent.telemetry.trace import SystemTraceContext

    recorded: list[dict[str, Any]] = []

    async def record(**kwargs: Any) -> None:
        recorded.append(kwargs)

    async def call(
        provider: str, client: object, request: object, trace_id: str
    ) -> web.ProviderCall:
        hit = web.SearchHit("T", f"https://{provider}.example/a", "text", provider)  # type: ignore[arg-type]
        return web.ProviderCall(provider, (hit,), None, 200, 5, 0.007)  # type: ignore[arg-type]

    monkeypatch.setattr(web, "record_vendor_cost", record)
    monkeypatch.setattr(web, "_call_provider", call)
    ctx = SystemTraceContext.new("fact_check", session_id="6f5e1d2c-0000-4000-8000-000000000001")
    with structlog.testing.capture_logs() as logs:
        found = await web.search_for_fact_check("SECRET QUERY WORDS", ctx=ctx)
    assert found.providers_ok == 2 and found.cost_usd == pytest.approx(0.014)
    assert [r["purpose"] for r in recorded] == ["fact_check", "fact_check"]
    assert {r["provider"] for r in recorded} == {"exa", "brave"}
    for row in recorded:  # a trace id and a session id that are not UUIDs are skipped silently
        UUID(row["trace_id"])
        UUID(row["session_id"])
    assert "SECRET QUERY WORDS" not in json.dumps(logs, default=str)


@pytest.mark.asyncio
async def test_a_provider_that_fails_is_not_billed_and_both_failing_gives_providers_ok_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from personal_agent.telemetry.trace import SystemTraceContext

    async def record(**kwargs: Any) -> None:
        raise AssertionError("no cost row for a call that was not billed")

    async def call(
        provider: str, client: object, request: object, trace_id: str
    ) -> web.ProviderCall:
        failure = web.ProviderFailure(provider, "refusal", "HTTP 429")  # type: ignore[arg-type]
        return web.ProviderCall(provider, (), failure, 429, 5, None)  # type: ignore[arg-type]

    monkeypatch.setattr(web, "record_vendor_cost", record)
    monkeypatch.setattr(web, "_call_provider", call)
    found = await web.search_for_fact_check("q", ctx=SystemTraceContext.new("fact_check"))
    assert found.providers_ok == 0 and found.hits == () and found.cost_usd == 0.0


# -- the memory correction ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "fact", "expected"),
    [
        (
            "The current Prime Minister of Norland is Hana Verrin.",
            "Hana Verrin is the current Prime Minister of Norland.",
            True,
        ),
        (
            "The current Prime Minister of Norland is Hana Verrin.",
            "The user likes green tea.",
            False,
        ),
        ("Paris is in France.", "Paris", False),
        ("", "anything at all here", False),
    ],
)
def test_a_fact_matches_a_statement_by_shared_words(
    statement: str, fact: str, expected: bool
) -> None:
    assert corrections.matches(statement, fact) is expected


@pytest.mark.asyncio
async def test_the_consolidator_gets_the_correction_for_a_turn_it_has_not_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from personal_agent.config import settings

    async def corrected(user_id: UUID, message_id: str) -> list[tuple[str, str]]:
        assert message_id == "turn-1"
        return [
            (
                "Hana Verrin is the current Prime Minister of Norland.",
                "Oren Taldis is the Prime Minister of Norland.",
            )
        ]

    monkeypatch.setattr(corrections.store, "corrected_statements", corrected)
    monkeypatch.setattr(settings, "fact_check_enabled", True)
    facts = [
        {"content": "Hana Verrin is the current prime minister of Norland.", "about": ["Norland"]},
        {"content": "Tea is green and hot."},
    ]
    uid = UUID("00000000-0000-4000-8000-000000000042")
    out = await corrections.apply_to_extraction(uid, "turn-1", facts)
    assert [f["content"] for f in out] == [
        "Oren Taldis is the Prime Minister of Norland.",
        "Tea is green and hot.",
    ]
    assert out[0]["about"] == ["Norland"]
    monkeypatch.setattr(settings, "fact_check_enabled", False)
    assert [f["content"] for f in await corrections.apply_to_extraction(uid, "turn-1", facts)] == [
        f["content"] for f in facts
    ]


@pytest.mark.asyncio
async def test_a_fault_in_the_corrections_never_fails_the_consolidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from personal_agent.config import settings

    async def boom(user_id: UUID, message_id: str) -> list[tuple[str, str]]:
        raise RuntimeError("database down")

    monkeypatch.setattr(corrections.store, "corrected_statements", boom)
    monkeypatch.setattr(settings, "fact_check_enabled", True)
    facts = [{"content": "A fact."}]
    assert await corrections.apply_to_extraction(UUID(int=7), "t", facts) == facts


@pytest.mark.parametrize(
    ("statement", "texts", "expected"),
    [
        (
            "The pump needs a 12 millimetre hose.",
            ["The Kestrel pump needs a 12 millimetre hose.", "Tea is green."],
            0,
        ),
        # the highest share wins, even when two facts pass the threshold
        (
            "The Kestrel pump needs a 12 millimetre hose and a clamp.",
            [
                "The Kestrel pump needs a 12 millimetre hose.",
                "The Kestrel pump needs a 12 millimetre hose and a clamp.",
            ],
            1,
        ),
        # a tie: none changes
        (
            "The pump needs a 12 millimetre hose.",
            ["The pump needs a 12 millimetre hose.", "The pump needs a 12 millimetre hose."],
            None,
        ),
        ("The pump needs a 12 millimetre hose.", ["Tea is green.", "Coffee is brown."], None),
        ("Paris", ["Paris is in France."], None),
        ("", ["anything"], None),
    ],
)
def test_one_fact_is_chosen_the_highest_share_and_none_on_a_tie(
    statement: str, texts: list[str], expected: int | None
) -> None:
    assert corrections.choose(statement, texts) == expected


@pytest.mark.parametrize(
    ("original", "correction", "expected"),
    [
        # a sentence is the new text
        (
            "The tower opened in 1887.",
            "The tower opened in 1889, for the fair.",
            "The tower opened in 1889, for the fair.",
        ),
        # a bare value goes into the sentence when the old value occurs once
        ("The tower opened in 1887.", "1889", "The tower opened in 1889."),
        ("The hose is 12 mm wide.", "16 mm", "The hose is 16 mm wide."),
        # two numbers: the old value is not known, so the statement plus the value
        (
            "The tower opened in 1887 and is 300 m tall.",
            "1889",
            "The tower opened in 1889. Correction: 1889",
        ),
        # a bare value that is not a number
        (
            "The capital of Norland is Altis.",
            "Brenn",
            "The capital of Norland is Altis. Correction: Brenn",
        ),
        # the unit of the value is not in the sentence
        ("The hose is 12 wide.", "16 mm", "The hose is 12 wide. Correction: 16 mm"),
    ],
)
def test_a_bare_value_never_becomes_the_whole_fact(
    original: str, correction: str, expected: str
) -> None:
    statement = {
        "The tower opened in 1887 and is 300 m tall.": "The tower opened in 1889.",
        "The capital of Norland is Altis.": "The capital of Norland is Altis.",
        "The hose is 12 wide.": "The hose is 12 wide.",
    }.get(original, original)
    assert corrections.compose(statement, original, correction) == expected


# -- the icon -------------------------------------------------------------------------------------------------------------


def _check(state: str) -> Any:
    from datetime import UTC, datetime

    from personal_agent.fact_check.store import CheckRow

    return CheckRow(
        UUID(int=1),
        UUID(int=2),
        "m",
        state,
        "",
        1,
        0.01,
        1.0,
        "judge",
        0.5,
        0.9,
        datetime.now(UTC),
        None,
    )


def _item(verdict: str, *, main: bool = False, decision: str = "open", n: int = 1) -> Any:
    from personal_agent.fact_check.store import ItemRow

    return ItemRow(
        UUID(int=n + 10),
        UUID(int=1),
        n,
        main,
        "auto",
        "S.",
        "q",
        0,
        1,
        verdict,
        None,
        [],
        decision,
        None,
        None,
        0,
    )


def test_the_icon_follows_the_contract() -> None:
    assert icon(_check("running"), []) == "grey"
    assert icon(_check("done"), []) is None
    assert icon(_check("done"), [_item("wrong", n=1), _item("confirmed", main=True, n=2)]) == "red"
    assert icon(_check("done"), [_item("values_differ")]) == "red"
    assert icon(_check("done"), [_item("wrong", decision="kept")]) is None
    assert icon(_check("done"), [_item("confirmed", main=True)]) == "green"
    assert icon(_check("done"), [_item("confirmed"), _item("unclear", main=True, n=2)]) is None
    assert icon(_check("done"), [_item("unclear"), _item("no_source", n=2)]) is None
    assert (
        icon(
            _check("done"),
            [_item("confirmed", main=True), _item("wrong", decision="corrected", n=2)],
        )
        == "green"
    )
    payload = check_json(_check("done"), [_item("wrong", main=True)])
    assert payload["open_count"] == 1 and payload["icon"] == "red" and payload["judge"] == "judge"


@pytest.mark.asyncio
async def test_the_event_is_a_state_delta_with_the_key_fact_check() -> None:
    """The app reads the key ``fact_check`` on the session stream (the exact JSON is in the PR)."""
    from unittest.mock import AsyncMock, patch

    from personal_agent.transport.agui.adapter import to_agui_event
    from personal_agent.transport.agui.transport import emit_fact_check

    payload = check_json(_check("done"), [_item("wrong", main=True)])
    with patch(
        "personal_agent.transport.agui.transport._push_event", AsyncMock(return_value=True)
    ) as push:
        assert await emit_fact_check(session_id="s1", payload=payload) is True
    event, session_id = push.await_args.args
    assert session_id == "s1"
    assert to_agui_event(event) == {
        "type": "STATE_DELTA",
        "data": {"key": "fact_check", "value": payload},
        "session_id": "s1",
        "seq": None,
    }


def test_the_stream_queues_a_check_only_after_a_good_answer() -> None:
    """The check is queued behind ``answer_ok``: set only by an orchestrator result with no error category."""
    import inspect

    from personal_agent.service import app

    stream = inspect.getsource(app._process_chat_stream_background)
    assert stream.count("answer_ok") == 3
    start = stream.index("answer_ok = False")
    good = stream.index('answer_ok = not result.get("error_category")')
    caught = stream.index("chat_stream.orchestrator_failed")
    queue = stream.index("schedule_fact_check(")
    assert start < stream.index("handle_user_request(") < good < caught < queue
    assert stream[:queue].rstrip().endswith("if answer_ok:")
