"""FRE-674: two signed-in users on one graph. Each finds only what comes from their own conversations.

Runs on the test stack (Neo4j :7688, ``make test-infra-up``). The data is written through the real
consolidator and the real ``MemoryService`` writers (not with raw Cypher), then read through each
read path of the point-5 list:

* ``query_memory`` (turns and entities), ``query_memory_broad`` (entities and sessions),
* ``resolve_message_entity_names``, ``fetch_session_discussed_entity_names``,
* ``search_message_passages`` (the FRE-2001 passage search),
* ``get_session_digest_views`` (the session label and digest),
* ``query_current_stances`` and ``query_stance_history`` (stances),
* ``query_claims`` (claims).

Three conversations: A private, A group, B private. User A and user B are real users of the test.
A node written with no mark is the seeded negative: nobody reads it. A permissive filter, patched in,
is the seeded failure of the filter: the leak assertions then fail, so they do check something.
The test data carries the prefix ``fre674e2e`` and is removed at the end.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from personal_agent.captains_log.capture import TaskCapture
from personal_agent.memory.models import Claim, MemoryQuery, Stance
from personal_agent.memory.service import MESSAGE_FULLTEXT_INDEX, MemoryService
from personal_agent.memory.session_digest import (
    DigestItem,
    SessionDigest,
    SessionWriteResult,
)
from personal_agent.second_brain.consolidator import SecondBrainConsolidator

pytestmark = pytest.mark.integration

P = "fre674e2e"
USER_A = uuid.uuid4()
USER_B = uuid.uuid4()
_MOD = "personal_agent.second_brain.consolidator"
_NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _word(tag: str) -> str:
    return f"{P}word{tag}"


class World:
    """The ids and words of the three conversations."""

    def __init__(self) -> None:
        self.s_a = f"{P}-sa-{uuid.uuid4().hex[:8]}"
        self.s_g = f"{P}-sg-{uuid.uuid4().hex[:8]}"
        self.s_b = f"{P}-sb-{uuid.uuid4().hex[:8]}"
        self.t_a = f"{P}-ta-{uuid.uuid4().hex[:8]}"
        self.t_g = f"{P}-tg-{uuid.uuid4().hex[:8]}"
        self.t_b = f"{P}-tb-{uuid.uuid4().hex[:8]}"
        self.t_orphan = f"{P}-to-{uuid.uuid4().hex[:8]}"
        self.e_a = f"{P}_EntityA"
        self.e_g = f"{P}_EntityGroup"
        self.e_b = f"{P}_EntityB"
        self.e_common = f"{P}_EntityCommon"
        self.e_orphan = f"{P}_EntityOrphan"


def _capture(
    trace_id: str, session_id: str, user_id: uuid.UUID, visibility: str, word: str
) -> TaskCapture:
    return TaskCapture(
        trace_id=trace_id,
        timestamp=_NOW,
        user_message=f"I think about {word} every day",
        assistant_response=f"Noted: {word}.",
        session_id=session_id,
        outcome="completed",
        user_id=user_id,
        session_visibility=visibility,  # type: ignore[arg-type]
    )


def _extraction(entities: list[tuple[str, str]], summary: str) -> dict[str, Any]:
    return {
        "entities": [
            {"name": n, "type": "Concept", "description": d, "confidence": 0.9} for n, d in entities
        ],
        "relationships": [],
        "entity_names": [n for n, _ in entities],
        "summary": summary,
    }


@pytest_asyncio.fixture
async def world() -> AsyncIterator[tuple[MemoryService, World]]:
    svc = MemoryService()  # fre-375-allow: integration test, skips when Neo4j is unavailable
    if not await svc.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    assert await svc.ensure_message_fulltext_index()
    async with svc.driver.session() as s:
        await s.run(f"CALL db.awaitIndex('{MESSAGE_FULLTEXT_INDEX}', 300)")
        await _clean(s)
    w = World()
    consolidator = SecondBrainConsolidator(memory_service=svc)
    plan = [
        (
            w.t_a,
            w.s_a,
            USER_A,
            "private",
            _word("a"),
            [(w.e_a, "A private"), (w.e_common, "A says")],
        ),
        (w.t_g, w.s_g, USER_A, "group", _word("g"), [(w.e_g, "A group")]),
        (
            w.t_b,
            w.s_b,
            USER_B,
            "private",
            _word("b"),
            [(w.e_b, "B private"), (w.e_common, "B says")],
        ),
    ]
    captures = [_capture(t, sid, uid, vis, word) for t, sid, uid, vis, word, _ in plan]
    by_message = {
        _capture(t, sid, uid, vis, word).user_message: _extraction(entities, f"About {word}")
        for t, sid, uid, vis, word, entities in plan
    }
    with (
        patch(f"{_MOD}.read_captures", return_value=captures),
        patch(
            f"{_MOD}.extract_entities_and_relationships",
            AsyncMock(side_effect=lambda message, *a, **k: by_message[message]),
        ),
        patch(f"{_MOD}.previous_attempt_count", AsyncMock(return_value=0)),
        patch(f"{_MOD}.record_consolidation_attempt", AsyncMock(return_value=None)),
        patch(
            f"{_MOD}.run_promotion_pipeline", AsyncMock(return_value=MagicMock(promoted_count=0))
        ),
    ):
        await consolidator.consolidate_recent_captures()
    # The seeded negative: a turn and an entity written with no mark at all.
    async with svc.driver.session() as s:
        await s.run(
            "MERGE (t:Turn {turn_id: $t}) SET t.session_id = $sid, t.user_id = $u, "
            "t.user_message = $m, t.timestamp = $ts "
            "MERGE (e:Entity {name: $e}) SET e.entity_type = 'Concept' "
            "MERGE (t)-[:DISCUSSES]->(e)",
            t=w.t_orphan,
            sid=w.s_a,
            u=str(USER_A),
            m=f"I think about {_word('orphan')} every day",
            ts=_NOW.isoformat(),
            e=w.e_orphan,
        )
        await s.run(f"CALL db.awaitIndex('{MESSAGE_FULLTEXT_INDEX}', 300)")
    yield svc, w
    async with svc.driver.session() as s:
        await _clean(s)
    await svc.disconnect()


async def _clean(s: Any) -> None:
    await s.run("MATCH (n:Turn) WHERE n.turn_id STARTS WITH $p DETACH DELETE n", p=P)
    await s.run("MATCH (n:Session) WHERE n.session_id STARTS WITH $p DETACH DELETE n", p=P)
    await s.run("MATCH (n:Entity) WHERE n.name STARTS WITH $p DETACH DELETE n", p=P)
    await s.run("MATCH (n:Claim) WHERE n.content CONTAINS $p DETACH DELETE n", p=P)
    await s.run(
        "MATCH (n:Person) WHERE n.user_id IN $ids DETACH DELETE n",
        ids=[str(USER_A), str(USER_B)],
    )


def _who(user: uuid.UUID | None) -> dict[str, Any]:
    return {"user_id": user, "authenticated": user is not None}


async def _turn_ids(svc: MemoryService, entities: list[str], user: uuid.UUID | None) -> set[str]:
    result = await svc.query_memory(MemoryQuery(entity_names=entities, limit=50), **_who(user))
    return {c.turn_id for c in result.conversations}


async def _entity_names(
    svc: MemoryService, entities: list[str], user: uuid.UUID | None
) -> set[str]:
    result = await svc.query_memory(MemoryQuery(entity_names=entities, limit=50), **_who(user))
    return {e.name for e in result.entities}


@pytest.mark.asyncio
async def test_each_user_reads_their_own_turns_and_the_group_turns_only(
    world: tuple[MemoryService, World],
) -> None:
    svc, w = world
    names = [w.e_a, w.e_g, w.e_b, w.e_common, w.e_orphan]
    a = await _turn_ids(svc, names, USER_A)
    b = await _turn_ids(svc, names, USER_B)
    assert a == {w.t_a, w.t_g}  # own private + the group conversation; never B's, never unmarked
    assert b == {w.t_b, w.t_g}
    assert await _turn_ids(svc, names, None) == set()  # no identity: nothing
    # Entities follow the mark of the conversation that created them.
    assert await _entity_names(svc, names, USER_A) >= {w.e_a, w.e_g}
    assert await _entity_names(svc, names, USER_B) >= {w.e_b, w.e_g}
    assert w.e_b not in await _entity_names(svc, names, USER_A)
    assert w.e_a not in await _entity_names(svc, names, USER_B)
    # B reaches B's own turn through the name that A created first (the entity is A's private one).
    assert w.t_b in await _turn_ids(svc, [w.e_common], USER_B)
    assert w.t_a not in await _turn_ids(svc, [w.e_common], USER_B)
    assert w.e_orphan not in await _entity_names(svc, names, USER_A)
    assert await _entity_names(svc, names, None) == set()


@pytest.mark.asyncio
async def test_the_private_description_of_a_shared_name_never_reaches_the_other_user(
    world: tuple[MemoryService, World],
) -> None:
    """A created the name first (private). B's description is not written over it, and B never reads A's."""
    svc, w = world
    async with svc.driver.session() as s:
        row = await (
            await s.run(
                "MATCH (e:Entity {name: $n}) RETURN e.visibility AS v, e.description AS d",
                n=w.e_common,
            )
        ).single()
    assert row is not None
    assert row["v"] == f"private:{USER_A}"
    assert row["d"] == "A says"  # B's "B says" did not replace it
    assert w.e_common in await _entity_names(svc, [w.e_common], USER_A)
    assert w.e_common not in await _entity_names(svc, [w.e_common], USER_B)
    assert (
        await svc.resolve_message_entity_names(
            f"tell me about {w.e_common}", trace_id="t", **_who(USER_B)
        )
        == []
    )


@pytest.mark.asyncio
async def test_the_other_read_paths_of_entities_and_sessions(
    world: tuple[MemoryService, World],
) -> None:
    svc, w = world
    for user, own, other in ((USER_A, w.e_a, w.e_b), (USER_B, w.e_b, w.e_a)):
        found = await svc.resolve_message_entity_names(
            f"{own} {other} {w.e_g} {w.e_orphan}", trace_id="t", **_who(user)
        )
        assert set(found) == {own, w.e_g}, user
    assert (
        await svc.resolve_message_entity_names(f"{w.e_a} {w.e_g}", trace_id="t", **_who(None)) == []
    )
    discussed_a = await svc.fetch_session_discussed_entity_names(w.s_a, **_who(USER_A))
    assert set(discussed_a) >= {w.e_a}
    assert await svc.fetch_session_discussed_entity_names(w.s_a, **_who(USER_B)) == []
    assert await svc.fetch_session_discussed_entity_names(w.s_a, **_who(None)) == []
    broad_b = await svc.query_memory_broad(entity_types=["Concept"], limit=200, **_who(USER_B))
    broad_names = {e.get("name") for e in broad_b.get("entities", [])}
    assert w.e_b in broad_names and w.e_g in broad_names
    assert w.e_a not in broad_names and w.e_orphan not in broad_names
    broad_none = await svc.query_memory_broad(entity_types=["Concept"], limit=200, **_who(None))
    assert not {e.get("name") for e in broad_none.get("entities", [])} & {w.e_a, w.e_b, w.e_g}


@pytest.mark.asyncio
async def test_the_passage_search_follows_the_same_definition(
    world: tuple[MemoryService, World],
) -> None:
    svc, w = world

    async def found(word: str, user: uuid.UUID | None) -> list[str]:
        pieces = await svc.search_message_passages(word, **_who(user))
        return [p.text for p in pieces if word in p.text]

    assert await found(_word("a"), USER_A)
    assert not await found(_word("a"), USER_B)  # another user's private turn
    assert await found(_word("b"), USER_B)
    assert not await found(_word("b"), USER_A)
    assert await found(_word("g"), USER_B)  # group: read by every signed-in user
    assert await found(_word("g"), USER_A)
    assert not await found(_word("orphan"), USER_A)  # no mark: nobody
    assert not await found(_word("orphan"), USER_B)
    for word in ("a", "b", "g"):
        assert not await found(_word(word), None)


@pytest.mark.asyncio
async def test_session_labels_and_digests_follow_the_mark_of_the_session(
    world: tuple[MemoryService, World],
) -> None:
    svc, w = world
    digest = SessionDigest(established=[DigestItem(text="A fact.", basis="assistant_reasoning")])
    for sid in (w.s_a, w.s_g, w.s_b):
        res = await svc.write_session_digest(
            sid,
            expected_ended_at=await _ended_at(svc, sid),
            generated_at=_NOW,
            turn_count=1,
            label=f"label {sid}",
            digest=digest,
        )
        assert res is SessionWriteResult.ACCEPTED
    ids = [w.s_a, w.s_g, w.s_b]
    as_a = await svc.get_session_digest_views(ids, **_who(USER_A))
    as_b = await svc.get_session_digest_views(ids, **_who(USER_B))
    assert set(as_a) == {w.s_a, w.s_g}
    assert set(as_b) == {w.s_g, w.s_b}
    assert await svc.get_session_digest_views(ids, **_who(None)) == {}
    assert await svc.get_session_digest_views(ids) == {}


async def _ended_at(svc: MemoryService, sid: str) -> datetime:
    async with svc.driver.session() as s:
        row = await (
            await s.run("MATCH (s:Session {session_id: $s}) RETURN s.ended_at AS e", s=sid)
        ).single()
    assert row is not None and row["e"] is not None
    value = row["e"]
    return datetime.fromisoformat(value) if isinstance(value, str) else value.to_native()


@pytest.mark.asyncio
async def test_stances_and_claims_belong_to_the_user_who_asserted_them(
    world: tuple[MemoryService, World],
) -> None:
    svc, w = world
    async with svc.driver.session() as s:
        await s.run(
            "MERGE (:Person {user_id: $a}) MERGE (:Person {user_id: $b})",
            a=str(USER_A),
            b=str(USER_B),
        )
    stance = Stance(
        target=w.e_g, affect="likes it", mastery=None, observed_at=_NOW, asserted_by="user"
    )
    assert await svc.assert_stance(stance, user_id=USER_A, trace_id="t") is True
    # No user: nothing is written (the stance would have no owner).
    assert await svc.assert_stance(stance, user_id=None, trace_id="t") is False
    mine = await svc.query_current_stances([w.e_g], **_who(USER_A))
    assert [s["target"] for s in mine] == [w.e_g]
    assert await svc.query_current_stances([w.e_g], **_who(USER_B)) == []
    assert await svc.query_current_stances([w.e_g], **_who(None)) == []
    history_a = await svc.query_stance_history(w.e_g, **_who(USER_A))
    assert history_a
    assert await svc.query_stance_history(w.e_g, **_who(USER_B)) == []

    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=lambda t, **_kw: [1.0, 0.0]),
    ):
        await svc.assert_claim(
            Claim(content=f"{P} the lease ends in March.", confidence=0.8, observed_at=_NOW),
            user_id=USER_A,
        )
        as_a = await svc.query_claims(f"{P} lease", **_who(USER_A))
        as_b = await svc.query_claims(f"{P} lease", **_who(USER_B))
        as_none = await svc.query_claims(f"{P} lease", **_who(None))
    assert [c["content"] for c in as_a] == [f"{P} the lease ends in March."]
    assert as_b == [] and as_none == []


@pytest.mark.asyncio
async def test_a_permissive_filter_makes_these_assertions_fail(
    world: tuple[MemoryService, World],
) -> None:
    """The seeded failure: with a filter that lets everything through, B reads A's private turn."""
    svc, w = world
    import personal_agent.memory.service as service_module

    def _open(alias: str, user_id: Any, authenticated: bool) -> tuple[str, dict[str, Any]]:
        return "true", {}

    with patch.object(service_module, "_build_visibility_filter", _open):
        leaked = await _turn_ids(svc, [w.e_a, w.e_g, w.e_b], USER_B)
    assert w.t_a in leaked  # the leak is visible to the test
    # The real filter closes it again.
    assert w.t_a not in await _turn_ids(svc, [w.e_a, w.e_g, w.e_b], USER_B)
