"""FRE-2017: "Check this conversation" checks the old answers of one conversation, on the test Postgres.

Invented answers only. Each test names the acceptance criterion of the ticket that it proves.
"""

# ruff: noqa: D103, F811

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from personal_agent.config import settings
from personal_agent.fact_check import runner, store
from personal_agent.service.auth import RequestUser
from tests.personal_agent.fact_check.fakes import FakeModel
from tests.personal_agent.fact_check.test_fre2011_db import (  # noqa: F401 - fixtures
    WRONG,
    _client,
    _events,
    _model,
    _private_guard,
    _search,
    _set_lookup,
    _user,
    _who,
    as_user,
    maker,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

#: Four answers, oldest first. The trace ids are fixed.
OLD, MID, NEWER, NEWEST = ("c0" * 16, "c1" * 16, "c2" * 16, "c3" * 16)
SESSION_FIXED = UUID("00000000-0000-4000-8000-000000002017")


async def _conversation(
    maker: async_sessionmaker[AsyncSession],
    uid: UUID,
    answers: list[tuple[str, str]],
    *,
    channel: str | None = None,
) -> UUID:
    """Make a conversation with (trace id, text) answers, oldest first."""
    messages: list[dict[str, str]] = []
    for trace, answer in answers:
        messages.append({"role": "user", "content": "A question?"})
        messages.append({"role": "assistant", "content": answer, "trace_id": trace})
    sid = uuid4()
    async with maker() as db:
        await db.execute(
            text(
                "INSERT INTO sessions (session_id, user_id, created_at, last_active_at, messages, channel) "
                "VALUES (:s, :u, NOW(), NOW(), CAST(:m AS JSONB), :c)"
            ),
            {"s": sid, "u": uid, "m": json.dumps(messages), "c": channel},
        )
        await db.commit()
    return sid


def _fact_answers(*traces: str) -> list[tuple[str, str]]:
    return [(t, f"{WRONG['statement']}") for t in traces]


async def _row(
    maker: async_sessionmaker[AsyncSession],
    sid: UUID,
    uid: UUID,
    trace: str,
    state: str,
    reason: str = "",
    *,
    items: int = 0,
) -> UUID:
    """Write a check row in a given state, with ``items`` items."""
    row = await store.begin_check(sid, trace, uid, rerun=False, judge="j", against=0.5, support=0.9)
    assert row is not None
    async with maker() as db:
        await db.execute(
            text("UPDATE fact_checks SET state = :st, reason = :r WHERE id = :c"),
            {"st": state, "r": reason, "c": row.id},
        )
        for n in range(1, items + 1):
            await db.execute(
                text(
                    "INSERT INTO fact_items (check_id, user_id, n, statement, verdict) "
                    "VALUES (:c, :u, :n, 'Invented statement.', 'confirmed')"
                ),
                {"c": row.id, "u": uid, "n": n},
            )
        await db.commit()
    return row.id


def _job(sid: UUID, uid: UUID, trace: str, run: runner.Run | None = None) -> runner.Job:
    return runner.Job(sid, uid, trace, "auto", run=run or runner.Run(sid, total=1))


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[runner.Job, int]]:
    """Catch the jobs that the route puts on the queue, with their priority."""
    jobs: list[tuple[runner.Job, int]] = []

    def put(job: runner.Job, priority: int) -> bool:
        jobs.append((job, priority))
        return True

    monkeypatch.setattr(runner, "_put", put)
    monkeypatch.setattr(runner, "_runs", {})
    return jobs


# -- which answers are unchecked ---------------------------------------------------------------------------------------


async def test_unchecked_answers_come_newest_first_and_a_finished_check_is_left_out(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    answers = [(t, f"Answer {t[:2]}.") for t in (OLD, MID, NEWER, NEWEST)]
    answers.append(("c4" * 16, ""))  # an empty answer is not an answer
    sid = await _conversation(maker, uid, answers)
    assert await store.unchecked_message_ids(sid, uid) == [NEWEST, NEWER, MID, OLD]
    await _row(maker, sid, uid, OLD, "done")
    await _row(maker, sid, uid, MID, "running")
    await _row(maker, sid, uid, NEWER, "failed", "error")  # an error of this answer is final
    assert await store.unchecked_message_ids(sid, uid) == [NEWEST]


@pytest.mark.parametrize(
    ("state", "reason", "items", "unchecked"),
    [
        ("failed", "daily_limit", 0, True),
        ("failed", "restart", 0, True),
        ("failed", "not_allowed", 0, True),
        ("failed", "search_unavailable", 0, True),
        ("failed", "model_unavailable", 0, True),
        ("failed", "daily_limit", 1, False),  # it holds a result: the decision of the person stays
        ("failed", "error", 0, False),
        ("failed", "search_limit", 0, False),
        ("done", "", 0, False),
        ("done", "nothing_to_check", 0, False),
        ("running", "", 0, False),
    ],
)
async def test_a_row_counts_as_unchecked_only_when_something_outside_the_answer_stopped_it(
    maker: async_sessionmaker[AsyncSession], state: str, reason: str, items: int, unchecked: bool
) -> None:
    uid = await _user(maker)
    sid = await _conversation(maker, uid, [(OLD, "An answer.")])
    await _row(maker, sid, uid, OLD, state, reason, items=items)
    assert (await store.unchecked_message_ids(sid, uid) == [OLD]) is unchecked


async def test_a_restart_leaves_the_running_answer_unchecked(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _conversation(maker, uid, [(OLD, "An answer.")])
    await _row(maker, sid, uid, OLD, "running")
    assert await runner.recover_after_restart() == 1
    assert await store.unchecked_message_ids(sid, uid) == [OLD]


async def test_another_user_and_an_eval_conversation_have_no_answers_to_check(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    owner, other = await _user(maker), await _user(maker)
    sid = await _conversation(maker, owner, [(OLD, "An answer.")])
    eval_sid = await _conversation(maker, owner, [(OLD, "An answer.")], channel="EVAL")
    assert await store.unchecked_message_ids(sid, other) is None
    assert await store.unchecked_message_ids(eval_sid, owner) is None
    assert await store.unchecked_message_ids(uuid4(), owner) is None


# -- the route (criteria 1, 3, 6) --------------------------------------------------------------------------------------


async def test_one_tap_queues_every_unchecked_answer_newest_first_and_a_second_tap_queues_none_more(
    maker: async_sessionmaker[AsyncSession],
    as_user: list[RequestUser],
    queued: list[tuple[runner.Job, int]],
) -> None:  # criterion 1
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    sid = await _conversation(maker, uid, _fact_answers(OLD, MID, NEWEST))
    as_user[:] = [_who(uid)]
    async with _client() as client:
        first = await client.post("/api/facts/conversation", json={"session_id": str(sid)})
        second = await client.post("/api/facts/conversation", json={"session_id": str(sid)})
    assert first.status_code == 202 and second.status_code == 202
    assert [j.message_id for j, _ in queued] == [NEWEST, MID, OLD]
    assert {p for _, p in queued} == {runner.PRIORITY_WAITING}
    assert first.json()["run"] == {"total": 3, "done": 0, "stopped": None, "active": True}
    assert second.json()["run"]["total"] == 3
    # no row for a waiting answer: a restart loses the queue and leaves them unchecked
    assert await store.checks_with_items(uid, session_id=sid) == []


async def test_the_jobs_of_one_tap_give_one_check_for_each_answer_and_a_repeated_job_checks_nothing(
    maker: async_sessionmaker[AsyncSession],
    _events: list[dict[str, Any]],
) -> None:  # criterion 1
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    sid = await _conversation(maker, uid, _fact_answers(OLD, MID, NEWEST))
    search = _search(WRONG)
    run = runner.Run(sid, total=3)
    jobs = [_job(sid, uid, t, run) for t in (NEWEST, MID, OLD)]
    for job in jobs + jobs:  # the second round is a second tap that reached the worker
        await runner.run_job(job, _model(WRONG), search)
    rows = await store.checks_with_items(uid, session_id=sid)
    assert sorted(c.message_id for c, _ in rows) == sorted([OLD, MID, NEWEST])
    assert all(c.state == "done" and len(i) == 1 for c, i in rows)
    assert len(search.queries) == 3
    assert await store.unchecked_message_ids(sid, uid) == []


async def test_a_checked_answer_is_not_checked_again_and_its_decision_stays(
    maker: async_sessionmaker[AsyncSession],
) -> None:  # criterion 2
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _conversation(maker, uid, _fact_answers(OLD, NEWEST))
    await runner.run_job(runner.Job(sid, uid, OLD, "auto"), _model(WRONG), _search(WRONG))
    ((_, items),) = await store.checks_with_items(uid, session_id=sid)
    await store.set_decision(uid, items[0].id, "kept", None, 0)
    search = _search(WRONG)
    run = runner.Run(sid, total=2)
    for trace in (NEWEST, OLD):
        await runner.run_job(_job(sid, uid, trace, run), _model(WRONG), search)
    assert len(search.queries) == 1  # the newest answer only
    rows = {c.message_id: i for c, i in await store.checks_with_items(uid, session_id=sid)}
    assert [(i.id, i.decision) for i in rows[OLD]] == [(items[0].id, "kept")]


async def test_the_count_and_the_highest_cost_come_from_the_server_and_the_prices(
    maker: async_sessionmaker[AsyncSession],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # criterion 3
    monkeypatch.setattr(runner, "_runs", {})
    uid = await _user(maker)
    sid = await _conversation(maker, uid, _fact_answers(OLD, MID, NEWER, NEWEST))
    await _row(maker, sid, uid, OLD, "done")
    as_user[:] = [_who(uid)]
    monkeypatch.setattr(settings, "fact_check_searches_per_answer", 2)
    monkeypatch.setattr(settings, "exa_search_cost_per_call_usd", 0.01)
    monkeypatch.setattr(settings, "brave_search_cost_per_call_usd", 0.005)
    async with _client() as client:
        body = (await client.get("/api/facts", params={"session_id": str(sid)})).json()
        assert body["unchecked"] == {"count": 3, "max_usd": pytest.approx(3 * 2 * 0.015)}
        assert body["run"] is None
        monkeypatch.setattr(settings, "fact_check_searches_per_answer", 3)
        body = (await client.get("/api/facts", params={"session_id": str(sid)})).json()
        assert body["unchecked"]["max_usd"] == pytest.approx(3 * 3 * 0.015)
        # the progress of a run is shown to the owner only
        runner._runs[sid] = runner.Run(sid, total=2)
        as_user[:] = [_who(await _user(maker))]
        stranger = (await client.get("/api/facts", params={"session_id": str(sid)})).json()
        assert stranger["run"] is None and stranger["unchecked"]["count"] == 0
        as_user[:] = [_who(uid)]
        # a conversation of nobody: nothing to check, no error
        none = (await client.get("/api/facts", params={"session_id": str(uuid4())})).json()
        assert none["unchecked"] == {"count": 0, "max_usd": 0.0}


async def test_the_real_cost_stays_under_the_highest_cost_of_the_page(
    maker: async_sessionmaker[AsyncSession],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # criterion 3
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    sid = await _conversation(maker, uid, _fact_answers(OLD, NEWEST))
    as_user[:] = [_who(uid)]
    monkeypatch.setattr(settings, "exa_search_cost_per_call_usd", 0.007)
    monkeypatch.setattr(settings, "brave_search_cost_per_call_usd", 0.005)
    async with _client() as client:
        highest = (await client.get("/api/facts", params={"session_id": str(sid)})).json()[
            "unchecked"
        ]["max_usd"]
    run = runner.Run(sid, total=2)
    # a search of the fake costs the price of one search of both providers
    search = _search(WRONG, cost_usd=0.012)
    for trace in (NEWEST, OLD):
        await runner.run_job(_job(sid, uid, trace, run), _model(WRONG), search)
    assert await store.spent_today(uid, datetime.now(UTC).date()) <= highest


async def test_the_daily_limit_leaves_the_rest_unchecked_with_no_row_and_the_page_says_why(
    maker: async_sessionmaker[AsyncSession],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
    queued: list[tuple[runner.Job, int]],
) -> None:  # criterion 4
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    monkeypatch.setattr(settings, "fact_check_daily_usd_per_user", 0.02)
    sid = await _conversation(maker, uid, _fact_answers(OLD, MID, NEWEST))
    search = _search(WRONG, cost_usd=0.012)
    run = runner.Run(sid, total=3)
    reasons = [
        await runner.run_job(_job(sid, uid, t, run), _model(WRONG), search)
        for t in (NEWEST, MID, OLD)
    ]
    assert reasons == ["", "", "daily_limit"]  # 0.012, then 0.024 >= 0.02: the third does not start
    assert len(search.queries) == 2
    made = [c.message_id for c, _ in await store.checks_with_items(uid, session_id=sid)]
    assert made == [NEWEST, MID]  # newest first; the third answer has no row
    assert await store.unchecked_message_ids(sid, uid) == [OLD]
    as_user[:] = [_who(uid)]
    async with _client() as client:
        body = (await client.get("/api/facts", params={"session_id": str(sid)})).json()
        assert body["limits"]["paused"] == "daily_limit" and body["unchecked"]["count"] == 1
        refused = await client.post("/api/facts/conversation", json={"session_id": str(sid)})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "daily_limit"
    assert queued == []
    # the next day: the same answer is checked, nothing blocks it
    monkeypatch.setattr(settings, "fact_check_daily_usd_per_user", 5.0)
    assert await runner.run_job(_job(sid, uid, OLD), _model(WRONG), search) == ""
    assert await store.unchecked_message_ids(sid, uid) == []


async def test_an_answer_that_the_limit_stopped_with_no_result_is_checked_by_the_next_tap(
    maker: async_sessionmaker[AsyncSession],
) -> None:  # criterion 4
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    sid = await _conversation(maker, uid, _fact_answers(OLD))
    stopped = await _row(maker, sid, uid, OLD, "failed", "daily_limit")
    search = _search(WRONG)
    assert await runner.run_job(_job(sid, uid, OLD), _model(WRONG), search) == ""
    ((check, items),) = await store.checks_with_items(uid, session_id=sid)
    assert (check.id, check.state, len(items)) == (stopped, "done", 1)


async def test_a_row_that_the_limit_stopped_after_a_result_is_not_started_again(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    sid = await _conversation(maker, uid, _fact_answers(OLD))
    await _row(maker, sid, uid, OLD, "failed", "daily_limit", items=1)
    search = _search(WRONG)
    assert await runner.run_job(_job(sid, uid, OLD), _model(WRONG), search) == ""
    assert search.queries == []
    ((_, items),) = await store.checks_with_items(uid, session_id=sid)
    assert len(items) == 1


async def test_the_limit_in_the_middle_of_an_answer_ends_the_row_failed_with_the_reason(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:  # criterion 4
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    # money is left when the job starts, and the limit is reached by the first search
    monkeypatch.setattr(settings, "fact_check_daily_usd_per_user", 0.01)
    one, two = "The first claim stands here.", "The second claim stands here."
    split = json.dumps(
        {"main": {"quote": one, "statement": one}, "facts": [{"quote": two, "statement": two}]}
    )
    sid = await _conversation(maker, uid, [(OLD, f"{one} {two}")])
    search = _search(WRONG, cost_usd=0.012)
    reason = await runner.run_job(_job(sid, uid, OLD), FakeModel(split=split), search)
    assert reason == "daily_limit" and len(search.queries) == 1
    ((check, _),) = await store.checks_with_items(uid, session_id=sid)
    assert (check.state, check.reason) == ("failed", "daily_limit")


# -- who may start it (criterion 6) ------------------------------------------------------------------------------------


async def test_another_user_an_eval_conversation_a_probe_and_the_setting_off_are_refused(
    maker: async_sessionmaker[AsyncSession],
    as_user: list[RequestUser],
    queued: list[tuple[runner.Job, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # criterion 6
    owner, other = await _user(maker), await _user(maker)
    await _set_lookup(owner, "on_demand")
    sid = await _conversation(maker, owner, _fact_answers(OLD))
    eval_sid = await _conversation(maker, owner, _fact_answers(OLD), channel="EVAL")
    body = {"session_id": str(sid)}
    async with _client() as client:
        as_user[:] = [_who(other)]
        assert (await client.post("/api/facts/conversation", json=body)).status_code == 404
        as_user[:] = [_who(owner)]
        assert (
            await client.post("/api/facts/conversation", json={"session_id": str(eval_sid)})
        ).status_code == 404
        assert (
            await client.post("/api/facts/conversation", json={"session_id": str(uuid4())})
        ).status_code == 404
        await _set_lookup(owner, "off")
        off = await client.post("/api/facts/conversation", json=body)
        assert off.status_code == 403 and off.json()["detail"]["code"] == "lookup_off"
        await _set_lookup(owner, "on_demand")
        monkeypatch.setattr(RequestUser, "is_probe", property(lambda self: True))
        assert (await client.post("/api/facts/conversation", json=body)).status_code == 403
        monkeypatch.undo()
        monkeypatch.setattr(settings, "fact_check_enabled", False)
        assert (await client.post("/api/facts/conversation", json=body)).status_code == 404
    assert queued == []


async def test_the_setting_on_demand_permits_the_job_and_the_setting_off_stops_it_with_no_row(
    maker: async_sessionmaker[AsyncSession],
) -> None:  # criterion 6
    uid = await _user(maker)
    sid = await _conversation(maker, uid, _fact_answers(OLD, NEWEST))
    search = _search(WRONG)
    await _set_lookup(uid, "on_demand")
    assert await runner.run_job(_job(sid, uid, NEWEST), _model(WRONG), search) == ""
    assert len(search.queries) == 1  # the search itself was allowed too, not only the start
    await _set_lookup(uid, "off")
    assert await runner.run_job(_job(sid, uid, OLD), _model(WRONG), search) == "not_allowed"
    assert len(search.queries) == 1
    assert [c.message_id for c, _ in await store.checks_with_items(uid, session_id=sid)] == [NEWEST]


async def test_the_privacy_guard_holds_for_the_old_answers_too(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    sid = await _conversation(maker, uid, _fact_answers(OLD))
    search = _search(WRONG)
    model = _model(WRONG, private_words=(str(WRONG["statement"]).lower()[:12],))
    await runner.run_job(_job(sid, uid, OLD), model, search)
    assert search.queries == []
    ((check, items),) = await store.checks_with_items(uid, session_id=sid)
    assert (check.state, items) == ("done", [])


async def test_a_guard_that_does_not_answer_fails_closed_for_the_old_answers_too(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    sid = await _conversation(maker, uid, _fact_answers(OLD))
    search = _search(WRONG)
    model = _model(WRONG, private_error=RuntimeError("down"))
    await runner.run_job(_job(sid, uid, OLD), model, search)
    assert search.queries == []
    ((check, _),) = await store.checks_with_items(uid, session_id=sid)
    assert check.state == "failed"


# -- nothing to check ------------------------------------------------------------------------------------------------


async def test_an_answer_with_nothing_to_check_is_marked_done_once_and_is_not_unchecked_again(
    maker: async_sessionmaker[AsyncSession], _events: list[dict[str, Any]]
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    sid = await _conversation(maker, uid, [(OLD, "Good morning!"), (NEWEST, "Good evening!")])
    model = FakeModel()
    for trace in (NEWEST, OLD):
        assert await runner.run_job(_job(sid, uid, trace), model, _search(WRONG)) == ""
    rows = await store.checks_with_items(uid, session_id=sid)
    assert [(c.state, c.reason, i) for c, i in rows] == [("done", "nothing_to_check", [])] * 2
    assert await store.unchecked_message_ids(sid, uid) == []
    # The end is announced, and never a running check: the app shows "checked" with the time.
    assert [e["state"] for e in _events] == ["done", "done"]
    splits = len(model.chats)
    await runner.run_job(_job(sid, uid, OLD), model, _search(WRONG))
    assert len(model.chats) == splits  # not split again


async def test_the_automatic_check_of_an_answer_with_nothing_to_check_keeps_its_row_too(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _conversation(maker, uid, [(OLD, "Good morning!")])
    await runner.run_job(runner.Job(sid, uid, OLD, "auto"), FakeModel(), _search(WRONG))
    rows = await store.checks_with_items(uid, session_id=sid)
    assert [(c.state, c.reason, items) for c, items in rows] == [("done", "nothing_to_check", [])]


# -- no text in a log line (criterion 7) -----------------------------------------------------------------------------


async def test_no_statement_text_reaches_a_log_line_of_the_route_or_the_job(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser], queued: Any
) -> None:  # criterion 7
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    statement = str(WRONG["statement"])
    sid = await _conversation(maker, uid, _fact_answers(OLD))
    as_user[:] = [_who(uid)]
    with structlog.testing.capture_logs() as logs:
        async with _client() as client:
            await client.post("/api/facts/conversation", json={"session_id": str(sid)})
        await runner.run_job(_job(sid, uid, OLD), _model(WRONG), _search(WRONG))
    events = {entry["event"] for entry in logs}
    assert {"fact_check_run_started", "fact_check_completed"} <= events
    assert statement not in json.dumps(logs, default=str)
    started = next(e for e in logs if e["event"] == "fact_check_run_started")
    assert started["answers"] == 1
