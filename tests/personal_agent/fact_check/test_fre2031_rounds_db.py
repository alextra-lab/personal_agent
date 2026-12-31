"""FRE-2031: the facts check in rounds of three, on real rows of the test Postgres. Invented text only.

The model and the search are fakes: no network, no paid call. Each test names the acceptance criterion of the
ticket that it proves (the numbers are the criteria of the ticket and of the owner's decision of 2026-12-28).
"""

# ruff: noqa: D103, F811

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from personal_agent.config import settings
from personal_agent.fact_check import runner, store
from personal_agent.fact_check.pipeline import FurtherJudge, statement_cap
from personal_agent.fact_check.rule import Limits
from personal_agent.fact_check.slm import ModelUnavailableError
from personal_agent.service.auth import RequestUser
from personal_agent.tools.web import fact_check_search_price_usd
from tests.personal_agent.fact_check.fakes import FakeJudge, FakeModel, FakeSearch
from tests.personal_agent.fact_check.test_fre2011_db import (  # noqa: F401 - fixtures
    TRACE,
    _client,
    _events,
    _private_guard,
    _rows,
    _session,
    _set_lookup,
    _user,
    _who,
    as_user,
    maker,
)
from tests.personal_agent.fact_check.test_fre2017_run_db import _conversation

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _claim(k: int) -> str:
    return f"Claim {k} of the invented record holds a value of {k} units."


def _long_answer(n: int, *, chars: int = 9_400) -> str:
    """An invented answer of about ``chars`` characters that holds the quotes of ``n`` claims."""
    filler = " ".join(["Padding words of invented text that say nothing checkable."] * 6)
    parts = [f"{_claim(k)} {filler}" for k in range(1, n + 1)]
    text_ = "\n\n".join(parts)
    while len(text_) < chars:
        text_ += "\n\n" + filler
    return text_


def _entry(k: int, levels: dict[int, str]) -> dict[str, str]:
    level = levels.get(k, "core" if k == 1 else "act")
    return {"statement": _claim(k), "quote": _claim(k), "relevance": level}


def _listing(n: int, levels: dict[int, str] | None = None) -> Callable[[str], str]:
    """The model of the list: it lists the claims of ``n`` that stand in the section that it reads."""

    def listing(user: str) -> str:
        present = [k for k in range(1, n + 1) if _claim(k) in user]
        first_part = "<part>" not in user or "<part>1 of" in user
        main = _entry(present[0], levels or {}) if present and first_part else None
        rest = present[1:] if main is not None else present
        return json.dumps({"main": main, "facts": [_entry(k, levels or {}) for k in rest]})

    return listing


def _model(n: int, **more: Any) -> FakeModel:
    return FakeModel(listing=_listing(n), **more)


def _search() -> FakeSearch:
    return FakeSearch("c", "claim", cost_usd=0.012)


def _job(sid: UUID, uid: UUID, run: runner.Run | None = None) -> runner.Job:
    return runner.Job(sid, uid, TRACE, "auto", run=run)


async def _one(uid: UUID) -> tuple[store.CheckRow, list[store.ItemRow]]:
    ((check, items),) = await store.checks_with_items(uid)
    return check, items


async def _no_wait() -> None:
    return None


@pytest.fixture(autouse=True)
def _trial_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings of the trial: no daily limit, a cap of 12, the relevance limit ``act``."""
    monkeypatch.setattr(settings, "fact_check_daily_usd_per_user", None)
    monkeypatch.setattr(settings, "fact_check_searches_per_answer", 12)
    monkeypatch.setattr(settings, "fact_check_min_relevance", "act")


# -- criterion 1: a long answer holds more than 3, a short one no more than today -----------------------------


async def test_an_answer_of_9400_characters_gets_12_checked_statements_in_four_rounds(
    maker: async_sessionmaker[AsyncSession], _events: list[dict[str, Any]]
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    answer = _long_answer(14)
    assert len(answer) >= 9_000
    sid = await _session(maker, uid, answer)
    waits: list[int] = []

    async def idle() -> None:
        waits.append(len(waits) + 1)

    search = _search()
    reason = await runner.run_job(_job(sid, uid), _model(14), search, idle=idle)
    check, items = await _one(uid)
    assert reason == "" and (check.state, check.reason) == ("done", "")
    assert len(items) == 12 and len(search.queries) == 12 and check.searches == 12
    assert [i.round for i in items] == [1, 1, 1, 2, 2, 2, 3, 3, 3, 4, 4, 4]
    assert items[0].main and items[0].n == 1, "the main claim stays the first one"
    assert (check.rounds, check.listed, check.pending) == (4, 14, 0)
    assert waits == [1, 2, 3], "the job looks for a live turn before each round after the first"
    assert check.not_checked == {"cap": {"core": 0, "act": 2, "detail": 0}}
    assert await store.read_plan(check.id, uid) == []
    # Announce: the start, after the rounds 1, 2 and 3 (another round follows), and the end.
    assert [(e["state"], e["pending"]) for e in _events] == [
        ("running", 12),
        ("running", 9),
        ("running", 6),
        ("running", 3),
        ("done", 0),
    ]


async def test_a_short_answer_gets_no_more_than_three_and_counts_the_rest(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _session(maker, uid, " ".join(_claim(k) for k in range(1, 7)))
    search = _search()
    await runner.run_job(_job(sid, uid), _model(6), search)
    check, items = await _one(uid)
    assert len(items) == 3 and len(search.queries) == 3 and check.rounds == 1
    assert check.listed == 6 and check.not_checked == {"cap": {"core": 0, "act": 3, "detail": 0}}


# -- criterion 5 (the owner's change): the cost of one answer never passes the cap times one search -------------


async def test_the_cost_of_one_answer_never_passes_the_cap_times_one_search(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    answer = _long_answer(20, chars=5_200)
    cap = statement_cap(len(answer), 12)
    assert 5 < cap < 12
    sid = await _session(maker, uid, answer)
    search = _search()
    await runner.run_job(_job(sid, uid), _model(20), search)
    check, items = await _one(uid)
    assert len(items) == len(search.queries) == cap
    assert check.cost_usd <= cap * 0.012 + 1e-9
    assert sum(i.cost_usd for i in items) == pytest.approx(check.cost_usd)


async def test_the_counter_of_the_row_refuses_a_search_over_the_cap(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid, "An answer.")
    row = await store.begin_check(sid, TRACE, uid, rerun=False, judge="j", against=0.5, support=0.9)
    assert row is not None
    budget = runner.DbBudget(row.id, uid, sid, "auto", per_answer=4)
    await _set_lookup(uid, "on")
    assert [await budget.reserve() for _ in range(5)] == [None] * 4 + ["search_limit"]


# -- criterion 2: no duplicate, no opinion, no private statement is searched -------------------------------------


async def test_a_private_statement_is_guarded_before_any_query_and_its_text_is_stored_nowhere(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    private = "My sister Anna was diagnosed with diabetes last spring."
    answer = f"{private} {_claim(2)} {_claim(3)} {_claim(4)} {_claim(5)}"
    sid = await _session(maker, uid, answer)
    listing = json.dumps(
        {
            "main": {"statement": _claim(2), "quote": _claim(2), "relevance": "core"},
            "facts": [
                {"statement": private, "quote": private, "relevance": "core"},
                {"statement": _claim(3), "quote": _claim(3), "relevance": "act"},
                {"statement": _claim(4), "quote": _claim(4), "relevance": "act"},
                {"statement": _claim(5), "quote": _claim(5), "relevance": "act"},
            ],
        }
    )
    model = FakeModel(listing=listing, private_words=("my sister",))
    search = _search()
    with structlog.testing.capture_logs() as logs:
        await runner.run_job(_job(sid, uid), model, search)
    check, items = await _one(uid)
    assert all("sister" not in q for q in search.queries) and len(search.queries) == 3
    assert [i.statement for i in items] == [_claim(2), _claim(3), _claim(4)]
    assert check.not_checked == {
        "cap": {"core": 0, "act": 1, "detail": 0},
        "private": {"core": 1, "act": 0, "detail": 0},
    }
    stored = await _rows(
        maker,
        "SELECT plan::text AS p, not_checked::text AS n FROM fact_checks WHERE id = :c",
        c=check.id,
    )
    assert "Anna" not in f"{stored[0].p}{stored[0].n}"
    done = next(r for r in logs if r["event"] == "fact_check_completed")
    assert done["private_dropped"] == 1
    assert model.privates[0] == _claim(2) and private in model.privates


async def test_a_statement_below_the_relevance_limit_is_counted_and_not_searched(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    monkeypatch.setattr(settings, "fact_check_min_relevance", "core")
    sid = await _session(maker, uid, " ".join(_claim(k) for k in range(1, 5)))
    model = FakeModel(listing=_listing(4, {2: "core", 3: "detail", 4: "act"}))
    search = _search()
    await runner.run_job(_job(sid, uid), model, search)
    check, items = await _one(uid)
    assert [i.statement for i in items] == [_claim(1), _claim(2)]
    assert check.not_checked == {"below_limit": {"core": 0, "act": 1, "detail": 1}}
    assert [i.relevance for i in items] == ["core", "core"]


async def test_nothing_listed_keeps_a_done_row_with_the_reason(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _session(maker, uid, "An answer that holds nothing to check.")
    reason = await runner.run_job(
        _job(sid, uid), FakeModel(listing='{"main": null, "facts": []}'), _search()
    )
    check, items = await _one(uid)
    assert reason == "" and (check.state, check.reason, items) == ("done", "nothing_to_check", [])


# -- criterion 3: the rounds stop at the cap and at a new turn, and go on; no check stays running ---------------


async def test_a_long_turn_stops_the_check_and_the_next_run_goes_on_at_statement_four(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _conversation(maker, uid, [(TRACE, _long_answer(14))])
    waited = 0

    async def busy() -> None:
        nonlocal waited
        waited += 1
        raise ModelUnavailableError("busy")  # a chat turn runs for more than 15 minutes

    first = _search()
    reason = await runner.run_job(_job(sid, uid), _model(14), first, idle=busy)
    check, items = await _one(uid)
    assert reason == "model_busy" and check.state == "failed", "it never stays running"
    assert len(items) == 3 and check.pending == 9 and check.rounds == 1 and check.searches == 3
    assert await store.unchecked_answers(sid, uid) == [
        store.UncheckedAnswer(TRACE, len(_long_answer(14)), 3)
    ]

    # The next run goes on with the list that waits: no new list, no statement twice, the counter goes on.
    model = _model(14)
    second = _search()
    run = runner.Run(sid, total=1)
    reason = await runner.run_job(_job(sid, uid, run), model, second, idle=_no_wait)
    check, items = await _one(uid)
    assert reason == "" and check.state == "done" and check.rounds == 4 and check.searches == 12
    assert [i.n for i in items] == list(range(1, 13)) and len({i.statement for i in items}) == 12
    assert [i.round for i in items] == [1, 1, 1, 2, 2, 2, 3, 3, 3, 4, 4, 4]
    assert len(second.queries) == 9, "statements 1 to 3 are not searched again"
    assert not any(c[0].startswith("You list") for c in model.chats), "the list is not made again"
    assert check.listed == 14 and check.not_checked == {"cap": {"core": 0, "act": 2, "detail": 0}}
    assert await store.unchecked_answers(sid, uid) == []


async def test_a_stop_in_a_round_leaves_failed_with_the_list_and_the_run_goes_on_at_the_next_statement(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _conversation(maker, uid, [(TRACE, _long_answer(14))])

    class Cut(FakeModel):
        async def decide(self, passage: str, statement: str) -> Any:
            # Round 2: the second statement of the round is the 8th judge read of the check, 3 per statement.
            if len(self.decisions) == 3 * 4:
                raise ModelUnavailableError("down")
            return await super().decide(passage, statement)

    reason = await runner.run_job(
        _job(sid, uid), Cut(listing=_listing(14)), _search(), idle=_no_wait
    )
    check, items = await _one(uid)
    assert reason == "model_down" and check.state == "failed"
    assert len(items) == 4, "round 2 stored its first statement before it stopped"
    assert check.pending == 9, "the list that waits is the one of the end of round 1"
    # A gateway restart sweeps a running row to failed and leaves the list.
    assert await store.fail_running("restart") == 0
    second = _search()
    await runner.run_job(
        _job(sid, uid, runner.Run(sid, total=1)), _model(14), second, idle=_no_wait
    )
    check, items = await _one(uid)
    # Known limit: the stop came in the middle of statement 5, after its search and before its item. The run
    # searches statement 5 again. The cap absorbs the cost: 12 searches, 11 items, and the cap is never passed.
    # The search of statement 5 was made before the stop, so it counts against the cap: the 12th search is the
    # last one, and the check ends with 11 items and one statement counted as not checked.
    assert check.state == "done" and check.searches == 12 and len(items) == 11
    assert len({i.statement for i in items}) == 11, (
        "no statement is stored twice (one search was repeated)"
    )
    assert len(second.queries) == 7 and items[3].round == 2 and items[4].round == 2
    assert check.not_checked == {"cap": {"core": 0, "act": 3, "detail": 0}}


async def test_a_cancelled_round_sets_failed_restart_and_keeps_the_list(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _conversation(maker, uid, [(TRACE, _long_answer(14))])
    gate = asyncio.Event()

    async def hold() -> None:
        gate.set()
        await asyncio.sleep(30)

    task = asyncio.create_task(runner.run_job(_job(sid, uid), _model(14), _search(), idle=hold))
    await asyncio.wait_for(gate.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    check, items = await _one(uid)
    assert (check.state, check.reason) == ("failed", "restart")
    assert len(items) == 3 and check.pending == 9
    assert [a.message_id for a in await store.unchecked_answers(sid, uid) or []] == [TRACE]


async def test_a_running_row_after_a_crash_of_the_process_is_swept_and_can_go_on(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid, "An answer.")
    row = await store.begin_check(sid, TRACE, uid, rerun=False, judge="j", against=0.5, support=0.9)
    assert row is not None
    plan = [pipeline_statement(k) for k in (4, 5)]
    await store.save_plan(row.id, uid, plan, rounds=1, listed=5)
    assert await store.fail_running("restart") == 1
    check = await store.get_check(uid, row.id)
    assert check is not None and (check.state, check.reason, check.pending) == (
        "failed",
        "restart",
        2,
    )
    claimed = await store.begin_run_check(sid, TRACE, uid, judge="j", against=0.5, support=0.9)
    assert claimed is not None and claimed.state == "running" and claimed.pending == 2


def pipeline_statement(k: int) -> Any:
    from personal_agent.fact_check.pipeline import Statement

    return Statement(_claim(k), _claim(k), False, "act")


async def test_the_daily_limit_stops_the_rounds_when_there_is_one_and_the_list_stays(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    monkeypatch.setattr(settings, "fact_check_daily_usd_per_user", 0.02)
    sid = await _conversation(maker, uid, [(TRACE, _long_answer(14))])
    search = _search()
    reason = await runner.run_job(_job(sid, uid), _model(14), search, idle=_no_wait)
    check, items = await _one(uid)
    assert reason == "daily_limit" and (check.state, check.reason) == ("failed", "daily_limit")
    assert len(items) == 2 and len(search.queries) == 2 and check.pending == 10
    assert [a.message_id for a in await store.unchecked_answers(sid, uid) or []] == [TRACE]


# -- the owner's decision: no daily dollar limit during the trial --------------------------------------------


async def test_with_no_daily_limit_the_day_is_counted_and_never_spent(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid, "An answer.")
    row = await store.begin_check(sid, TRACE, uid, rerun=False, judge="j", against=0.5, support=0.9)
    assert row is not None
    day = datetime.now(UTC).date()
    await store.charge_search(row.id, uid, day, 5.0)
    # The old reading, kept for a limit that is set: the day is spent.
    assert (
        await store.reserve_search(row.id, uid, day, per_answer=12, daily_usd=1.0) == "daily_limit"
    )
    # No limit: the search passes, also when the row of the day exists, and the day is still counted.
    for _ in range(3):
        assert await store.reserve_search(row.id, uid, day, per_answer=12, daily_usd=None) is None
    assert await store.reserve_ask_search(row.id, uid, sid, day, per_day=10, daily_usd=None) is None
    assert await store.day_is_spent(uid, day, None) is False
    assert await store.day_is_spent(uid, day, 1.0) is True
    assert await store.spent_today(uid, day) == pytest.approx(5.0)
    rows = await _rows(maker, "SELECT searches FROM fact_check_spend WHERE user_id = :u", u=uid)
    assert rows[0].searches == 4


async def test_the_routes_say_no_limit_and_never_pause(
    maker: async_sessionmaker[AsyncSession],
    as_user: list[RequestUser],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[runner.Job] = []
    monkeypatch.setattr(runner, "_put", lambda job, priority: queued.append(job) or True)
    monkeypatch.setattr(runner, "_runs", {})
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _session(maker, uid, "Answer.")
    day = datetime.now(UTC).date()
    row = await store.begin_check(sid, TRACE, uid, rerun=False, judge="j", against=0.5, support=0.9)
    assert row is not None
    await store.charge_search(row.id, uid, day, 99.0)
    as_user[:] = [_who(uid)]
    async with _client() as client:
        listing = (await client.get("/api/facts", params={"session_id": str(sid)})).json()
        assert listing["limits"]["daily_usd"] is None and listing["limits"]["paused"] is None
        assert listing["limits"]["spent_usd"] == pytest.approx(99.0)
        opened = (await client.get("/api/facts/open")).json()
        assert opened["limits"]["daily_usd"] is None and opened["limits"]["paused"] is None
        # "Check this conversation" is not refused for a spent day when there is no limit.
        sid2 = await _conversation(maker, uid, [("d0" * 16, "An invented answer.")])
        started = await client.post("/api/facts/conversation", json={"session_id": str(sid2)})
        assert started.status_code == 202 and len(queued) == 1


# -- "Check this conversation" uses the same rounds, and its cost text stays true ------------------------------


async def test_the_run_uses_the_rounds_and_the_cost_text_is_an_upper_bound(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on_demand")
    long, short = _long_answer(14), "A short invented answer."
    sid = await _conversation(maker, uid, [("e0" * 16, long), ("e1" * 16, short)])
    as_user[:] = [_who(uid)]
    async with _client() as client:
        body = (await client.get("/api/facts", params={"session_id": str(sid)})).json()
    price = fact_check_search_price_usd()
    # 12 searches for the long answer (3 + 9), 3 for the short one.
    assert body["unchecked"]["count"] == 2
    assert body["unchecked"]["max_usd"] == pytest.approx(15 * price)
    job = runner.Job(sid, uid, "e0" * 16, "auto", run=runner.Run(sid, total=2))
    await runner.run_job(job, _model(14), _search(), idle=_no_wait)
    check, items = (await store.checks_with_items(uid, session_id=sid))[0]
    assert len(items) == 12 and check.rounds == 4
    assert check.cost_usd <= body["unchecked"]["max_usd"] + 1e-9


async def test_a_half_checked_answer_costs_only_what_is_left_in_the_cost_text(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _conversation(maker, uid, [(TRACE, _long_answer(14))])

    async def busy() -> None:
        raise ModelUnavailableError("busy")

    await runner.run_job(_job(sid, uid), _model(14), _search(), idle=busy)
    as_user[:] = [_who(uid)]
    async with _client() as client:
        body = (await client.get("/api/facts", params={"session_id": str(sid)})).json()
    assert body["unchecked"]["count"] == 1
    assert body["unchecked"]["max_usd"] == pytest.approx(9 * fact_check_search_price_usd())
    assert body["checks"][0]["pending"] == 9 and body["checks"][0]["state"] == "failed"


# -- a further judge reads after each round --------------------------------------------------------------------


async def test_a_further_judge_reads_the_three_statements_of_each_round_after_the_main_judge(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _session(maker, uid, _long_answer(6, chars=5_000))
    events: list[str] = []
    model = _model(6)
    model.events = events
    judge = FakeJudge(events=events, label="second")
    further = [FurtherJudge(judge, "further-key", Limits(0.5, 0.9))]
    await runner.run_job(_job(sid, uid), model, _search(), further, idle=_no_wait)
    _, items = await _one(uid)
    assert [k for k, _ in itertools.groupby(events)] == ["first", "second", "first", "second"]
    assert all(len(i.judges) == 2 for i in items) and [i.round for i in items] == [1, 1, 1, 2, 2, 2]


# -- what each check stores for the later decision ---------------------------------------------------------------


async def test_each_item_stores_its_relevance_round_cost_and_time_and_the_json_shows_them(
    maker: async_sessionmaker[AsyncSession], as_user: list[RequestUser]
) -> None:
    uid = await _user(maker)
    await _set_lookup(uid, "on")
    sid = await _session(maker, uid, _long_answer(5, chars=4_000))
    await runner.run_job(_job(sid, uid), _model(5), _search(), idle=_no_wait)
    check, items = await _one(uid)
    assert [(i.relevance, i.round) for i in items] == [("core", 1)] + [("act", 1)] * 2 + [
        ("act", 2)
    ] * 2
    assert all(i.cost_usd == pytest.approx(0.012) and i.seconds > 0 for i in items)
    as_user[:] = [_who(uid)]
    async with _client() as client:
        body = (await client.get("/api/facts", params={"session_id": str(sid)})).json()
    first = body["checks"][0]["items"][0]
    assert (first["relevance"], first["round"]) == ("core", 1) and "cost_usd" not in first
    assert body["checks"][0]["listed"] == 5 and body["checks"][0]["rounds"] == 2
    assert check.rounds == 2


async def test_the_migration_adds_the_columns_with_their_rules(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    uid = await _user(maker)
    sid = await _session(maker, uid, "An answer.")
    row = await store.begin_check(sid, TRACE, uid, rerun=False, judge="j", against=0.5, support=0.9)
    assert row is not None
    async with maker() as db:
        with pytest.raises(DBAPIError):
            await db.execute(
                text(
                    "INSERT INTO fact_items (check_id, user_id, n, statement, verdict, relevance) "
                    "VALUES (:c, :u, 1, 'S.', 'confirmed', 'huge')"
                ),
                {"c": row.id, "u": uid},
            )
    old = (
        await _rows(
            maker,
            "SELECT plan, listed, rounds, not_checked FROM fact_checks WHERE id = :c",
            c=row.id,
        )
    )[0]
    assert (old.plan, old.listed, old.rounds, old.not_checked) == (None, 0, 0, None)
