"""FRE-2001: the message passage search against the test Neo4j (``make test-infra-up``, :7688).

Seeded turns carry the prefix ``fre2001-`` in their ids and are removed at the end. The seeded
negative of every guard is a turn that the same call must return.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import orjson
import pytest
import pytest_asyncio

from personal_agent.exceptions import RecallArmFailedError
from personal_agent.memory.service import MESSAGE_FULLTEXT_INDEX, MemoryService
from personal_agent.probe_context import bind_probe_turn, reset_probe_turn

pytestmark = pytest.mark.integration

OWNER = uuid.uuid4()
OTHER = uuid.uuid4()
PREFIX = "fre2001-"


@pytest_asyncio.fixture
async def service() -> AsyncIterator[MemoryService]:
    """Connect to the test substrate, build the index, and remove the seeded turns at the end."""
    svc = MemoryService()  # fre-375-allow: integration test, skips when Neo4j is unavailable
    if not await svc.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    assert await svc.ensure_message_fulltext_index()
    async with svc.driver.session() as session:
        await session.run(f"CALL db.awaitIndex('{MESSAGE_FULLTEXT_INDEX}', 300)")
    yield svc
    async with svc.driver.session() as session:
        await session.run("MATCH (t:Turn) WHERE t.turn_id STARTS WITH $p DETACH DELETE t", p=PREFIX)
    await svc.disconnect()


async def _seed(
    svc: MemoryService,
    name: str,
    *,
    user_message: str | None,
    assistant_response: str | None,
    session: str = "old",
    user_id: uuid.UUID | None = OWNER,
    visibility: str | None = "group",
    days_ago: int = 30,
    properties: dict[str, object] | None = None,
) -> str:
    turn_id = f"{PREFIX}{name}"
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    async with svc.driver.session() as s:
        await s.run(
            """
            MERGE (t:Turn {turn_id: $turn_id})
            SET t.user_id = $user_id, t.session_id = $session, t.timestamp = $ts,
                t.user_message = $um, t.assistant_response = $ar, t.visibility = $vis,
                t.properties = $props
            """,
            turn_id=turn_id,
            user_id=str(user_id) if user_id else None,
            session=f"{PREFIX}{session}",
            ts=when.isoformat(),
            um=user_message,
            ar=assistant_response,
            vis=visibility,
            props=orjson.dumps(properties or {}).decode(),
        )
    await _await_index(svc)
    return turn_id


async def _await_index(svc: MemoryService) -> None:
    async with svc.driver.session() as s:
        await s.run(f"CALL db.awaitIndex('{MESSAGE_FULLTEXT_INDEX}', 300)")


async def _ids(svc: MemoryService, query: str, **kwargs: object) -> set[str]:
    kwargs.setdefault("user_id", OWNER)
    kwargs.setdefault("authenticated", True)
    found = await svc.search_message_passages(query, **kwargs)  # type: ignore[arg-type]
    return {p.turn_id for p in found if p.turn_id.startswith(PREFIX)}


# -- the words ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_owner_finds_the_user_and_the_assistant_words(service: MemoryService) -> None:
    token = f"zephyrine{uuid.uuid4().hex[:8]}"
    turn = await _seed(
        service,
        "words",
        user_message=f"My {token} question",
        assistant_response="The answer is 42.",
    )
    found = await service.search_message_passages(token, user_id=OWNER, authenticated=True)
    mine = [p for p in found if p.turn_id == turn]
    # The budget is not full, so the whole turn is shown, the user before the assistant.
    assert [p.role for p in mine] == ["user", "assistant"]
    found = await service.search_message_passages("answer 42", user_id=OWNER, authenticated=True)
    assert any(p.turn_id == turn and p.role == "assistant" for p in found)


@pytest.mark.asyncio
async def test_a_german_and_a_french_word_are_found_with_and_without_accents(
    service: MemoryService,
) -> None:
    tag = uuid.uuid4().hex[:8]
    german = await _seed(
        service,
        "de",
        user_message=f"Die Küche{tag} braucht einen neuen Herd",
        assistant_response=None,
    )
    french = await _seed(
        service,
        "fr",
        user_message=None,
        assistant_response=f"Le café{tag} est fermé le dimanche",
    )
    assert german in await _ids(service, f"Küche{tag}")
    assert german in await _ids(service, f"kuche{tag}")
    assert french in await _ids(service, f"café{tag}")
    assert french in await _ids(service, f"cafe{tag}")


@pytest.mark.asyncio
async def test_a_turn_with_no_answer_is_read_without_error(service: MemoryService) -> None:
    token = f"noanswer{uuid.uuid4().hex[:8]}"
    turn = await _seed(service, "noans", user_message=token, assistant_response=None)
    assert turn in await _ids(service, token)


@pytest.mark.asyncio
async def test_lucene_characters_and_operators_in_the_question_do_not_raise(
    service: MemoryService,
) -> None:
    token = f"opwords{uuid.uuid4().hex[:8]}"
    turn = await _seed(
        service, "lucene", user_message=f"{token} and budget 2,400 euros", assistant_response=None
    )
    for query in (
        f'NOT AND OR ({token}) "x" [y] {{z}} ^ ~ * ? : \\ / && || ! - +',
        f"{token} AND budget",
        f"{token} budget 2,400 (euros)?",
    ):
        assert turn in await _ids(service, query)
    for empty in ("", "?! ...", "   "):
        assert await service.search_message_passages(empty, user_id=OWNER, authenticated=True) == []


@pytest.mark.asyncio
async def test_a_secret_in_a_stored_message_is_redacted_before_the_cut(
    service: MemoryService,
) -> None:
    token = f"secretword{uuid.uuid4().hex[:8]}"
    await _seed(
        service,
        "secret",
        user_message=f"{token} password: Tr0ub4dor&3xyzabc for the router login",
        assistant_response=None,
    )
    found = await service.search_message_passages(token, user_id=OWNER, authenticated=True)
    text = " ".join(p.text for p in found)
    assert token in text
    assert "Tr0ub4dor" not in text
    assert "[REDACTED:" in text


# -- the guards (AC-5) ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_another_user_never_sees_a_private_turn_of_the_owner(service: MemoryService) -> None:
    token = f"ownersonly{uuid.uuid4().hex[:8]}"
    turn = await _seed(
        service,
        "owned",
        user_message=token,
        assistant_response=token,
        visibility=f"private:{OWNER}",
    )
    # The seeded negative: the owner reads the same turn with the same call.
    assert turn in await _ids(service, token, user_id=OWNER, authenticated=True)
    assert turn not in await _ids(service, token, user_id=OTHER, authenticated=True)
    # No identity at all.
    assert turn not in await _ids(service, token, user_id=None, authenticated=False)
    assert turn not in await _ids(service, token, user_id=None, authenticated=True)


@pytest.mark.asyncio
async def test_a_turn_marked_group_is_read_by_every_signed_in_user_and_by_nobody_else(
    service: MemoryService,
) -> None:
    """The owner's rule (FRE-674): a user reads ``group``, ``public`` and their own private."""
    token = f"groupword{uuid.uuid4().hex[:8]}"
    turn = await _seed(service, "grp", user_message=token, assistant_response=None)
    assert turn in await _ids(service, token, user_id=OTHER, authenticated=True)
    assert turn in await _ids(service, token, user_id=OWNER, authenticated=True)
    assert turn not in await _ids(service, token, user_id=None, authenticated=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mark", [None, "", "private:none", "private:00000000-0000-0000-0000-00000000dead"]
)
async def test_a_turn_with_no_usable_mark_is_read_by_nobody(
    service: MemoryService, mark: str | None
) -> None:
    """A missing mark is a fault, not a permission (FRE-674). The marked twin is the negative."""
    token = f"nomark{uuid.uuid4().hex[:8]}"
    twin = await _seed(service, "twin", user_message=token, assistant_response=token)
    orphan = await _seed(
        service, "orphan", user_message=token, assistant_response=token, visibility=mark
    )
    found = await _ids(service, token, user_id=OWNER, authenticated=True)
    assert twin in found and orphan not in found
    assert orphan not in await _ids(service, token, user_id=OTHER, authenticated=True)
    assert orphan not in await _ids(service, token, user_id=None, authenticated=False)


@pytest.mark.asyncio
async def test_a_private_turn_of_the_owner_is_not_seen_by_another_user(
    service: MemoryService,
) -> None:
    token = f"private{uuid.uuid4().hex[:8]}"
    turn = await _seed(
        service,
        "priv",
        user_message=token,
        assistant_response=None,
        visibility=f"private:{OWNER}",
    )
    assert turn in await _ids(service, token, user_id=OWNER, authenticated=True)
    assert turn not in await _ids(service, token, user_id=OTHER, authenticated=True)


@pytest.mark.asyncio
async def test_a_probe_turn_reads_nothing_and_opens_no_session(service: MemoryService) -> None:
    token = f"probeword{uuid.uuid4().hex[:8]}"
    turn = await _seed(service, "probe", user_message=token, assistant_response=None)
    assert turn in await _ids(service, token)  # the seeded negative
    probe = bind_probe_turn(True)
    try:
        assert await service.search_message_passages(token, user_id=OWNER, authenticated=True) == []
    finally:
        reset_probe_turn(probe)


# -- the current conversation, the window ----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_current_conversation_is_left_out(service: MemoryService) -> None:
    token = f"samesession{uuid.uuid4().hex[:8]}"
    now = await _seed(service, "now", user_message=token, assistant_response=None, session="now")
    old = await _seed(service, "before", user_message=token, assistant_response=None, session="old")
    found = await _ids(service, token, exclude_session_id=f"{PREFIX}now")
    assert old in found
    assert now not in found
    assert {now, old} <= await _ids(service, token)  # without the exclusion both are there


@pytest.mark.asyncio
async def test_an_explicit_window_is_a_hard_bound_and_the_default_is_all_history(
    service: MemoryService,
) -> None:
    token = f"windowword{uuid.uuid4().hex[:8]}"
    recent = await _seed(service, "recent", user_message=token, assistant_response=None, days_ago=3)
    old = await _seed(service, "ancient", user_message=token, assistant_response=None, days_ago=300)
    assert {recent, old} <= await _ids(service, token)
    assert await _ids(service, token, hard_recency_days=30) == {recent}


@pytest.mark.asyncio
async def test_the_passages_are_in_time_order_and_marked_for_web_tools(
    service: MemoryService,
) -> None:
    token = f"orderword{uuid.uuid4().hex[:8]}"
    await _seed(
        service,
        "late",
        user_message=None,
        assistant_response=token,
        days_ago=2,
        properties={"tools_used": ["web_search"]},
    )
    await _seed(service, "early", user_message=token, assistant_response=None, days_ago=9)
    found = [
        p
        for p in await service.search_message_passages(token, user_id=OWNER, authenticated=True)
        if p.turn_id.startswith(PREFIX)
    ]
    assert [p.turn_id for p in found] == [f"{PREFIX}early", f"{PREFIX}late"]
    assert [p.web_text_possible for p in found] == [False, True]


# -- size and time ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_search_over_many_long_turns_fills_the_budget_and_is_fast(
    service: MemoryService,
) -> None:
    token = f"bulkword{uuid.uuid4().hex[:8]}"
    body = " ".join(f"{token} sentence number {i} about a long answer." for i in range(120))
    for i in range(12):
        await _seed(service, f"bulk{i}", user_message=None, assistant_response=body)
    started = time.perf_counter()
    found = await service.search_message_passages(token, user_id=OWNER, authenticated=True)
    assert time.perf_counter() - started < 1.5
    total = sum(len(p.text) for p in found)
    assert 9_000 < total <= 11_000


# -- a failing index ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_index_query_raises_a_typed_error_with_no_text_in_it() -> None:
    svc = MemoryService()  # fre-375-allow: unit-style test with a fake driver, no connection made
    svc.driver = MagicMock()
    svc.driver.session.side_effect = RuntimeError("secret question text")
    svc.connected = True
    with pytest.raises(RecallArmFailedError) as raised:
        await svc.search_message_passages("secret question text", user_id=OWNER)
    assert "secret question text" not in str(raised.value)


@pytest.mark.asyncio
async def test_a_signed_url_in_an_answer_is_redacted(service: MemoryService) -> None:
    token = f"signedurl{uuid.uuid4().hex[:8]}"
    await _seed(
        service,
        "signed",
        user_message=None,
        assistant_response=(
            f"{token} see https://files.example.invalid/a.pdf?X-Amz-Signature=abcdef0123456789abcdef "
            "for the file"
        ),
    )
    found = await service.search_message_passages(token, user_id=OWNER, authenticated=True)
    text = " ".join(p.text for p in found)
    assert token in text
    assert "abcdef0123456789abcdef" not in text
    assert "[REDACTED:query]" in text
