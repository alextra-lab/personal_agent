"""FRE-2002: store the facts of a turn and search them, against the test Neo4j (:7688).

Seeded nodes carry the prefix ``fre2002-`` in their ids and names, and are removed at the end.
The seeded negative of every guard is a fact that the same call must return.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import pytest_asyncio

from personal_agent.memory.service import FACT_FULLTEXT_INDEX, MemoryService
from personal_agent.probe_context import bind_probe_turn, reset_probe_turn

pytestmark = pytest.mark.integration

OWNER = uuid.uuid4()
OTHER = uuid.uuid4()
PREFIX = "fre2002-"


@pytest_asyncio.fixture
async def service() -> AsyncIterator[MemoryService]:
    """Connect to the test substrate, build the indexes, and remove what the tests wrote."""
    svc = MemoryService()  # fre-375-allow: integration test, skips when Neo4j is unavailable
    if not await svc.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")
    assert await svc.ensure_fact_indexes()
    async with svc.driver.session() as session:
        await session.run(f"CALL db.awaitIndex('{FACT_FULLTEXT_INDEX}', 300)")
    yield svc
    async with svc.driver.session() as session:
        await session.run("MATCH (f:Fact) WHERE f.turn_id STARTS WITH $p DETACH DELETE f", p=PREFIX)
        await session.run("MATCH (e:Entity) WHERE e.name STARTS WITH $p DETACH DELETE e", p=PREFIX)
        await session.run("MATCH (p:Person) WHERE p.name STARTS WITH $p DETACH DELETE p", p=PREFIX)
    await svc.disconnect()


def _fact(
    content: str, *, stated_by: str = "user", about: list[str] | None = None, days_ago: int = 10
) -> dict[str, Any]:
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return {
        "content": content,
        "about": about or [],
        "stated_by": stated_by,
        "asserted_by": "user" if stated_by == "user" else "agent",
        "provenance": {"observed_at": when.isoformat()},
    }


async def _write(
    svc: MemoryService,
    facts: list[dict[str, Any]],
    *,
    turn: str = "t1",
    session: str = "old",
    user: uuid.UUID = OWNER,
    visibility: str = "group",
) -> int:
    return await svc.write_facts(
        facts,
        turn_id=f"{PREFIX}{turn}",
        session_id=f"{PREFIX}{session}",
        user_id=user,
        visibility=visibility,
        extractor_model="test-model",
    )


async def _await_index(svc: MemoryService) -> None:
    async with svc.driver.session() as s:
        await s.run(f"CALL db.awaitIndex('{FACT_FULLTEXT_INDEX}', 300)")


async def _found(svc: MemoryService, query: str, **kwargs: Any) -> list[str]:
    await _await_index(svc)
    kwargs.setdefault("user_id", OWNER)
    kwargs.setdefault("authenticated", True)
    hits = await svc.fact_candidates(query, **kwargs)
    return [h.text for h in hits]


async def _count(svc: MemoryService, turn: str) -> int:
    async with svc.driver.session() as s:
        r = await s.run("MATCH (f:Fact {turn_id: $t}) RETURN count(f) AS n", t=f"{PREFIX}{turn}")
        return int((await r.single())["n"])


@pytest.mark.asyncio
async def test_the_owner_finds_a_fact_with_who_said_it_and_when(service: MemoryService) -> None:
    token = f"zephyrine{uuid.uuid4().hex[:8]}"
    stored = await _write(
        service,
        [
            _fact(
                f"The {token} pump needs a 12 millimetre hose.",
                stated_by="assistant",
                about=["Kestrel"],
            ),
            _fact(f"The user paid 480 euros for the {token} pump."),
        ],
    )
    assert stored == 2
    await _await_index(service)
    hits = await service.fact_candidates(token, user_id=OWNER, authenticated=True)
    by_text = {h.text: h for h in hits}
    hose = by_text[f"The {token} pump needs a 12 millimetre hose."]
    assert hose.stated_by == "assistant" and hose.asserted_by == "agent"
    assert hose.about == ("Kestrel",)
    assert hose.turn_id == f"{PREFIX}t1" and hose.session_id == f"{PREFIX}old"
    assert abs((datetime.now(timezone.utc) - hose.timestamp).days - 10) <= 1
    paid = by_text[f"The user paid 480 euros for the {token} pump."]
    assert paid.stated_by == "user" and paid.asserted_by == "user"


@pytest.mark.asyncio
async def test_a_fact_is_a_fact_node_with_every_field_and_no_claim_edge(
    service: MemoryService,
) -> None:
    token = f"labelword{uuid.uuid4().hex[:8]}"
    await _write(service, [_fact(f"{token} is a thing.")])
    async with service.driver.session() as s:
        r = await s.run(
            "MATCH (f:Fact {turn_id: $t}) "
            "RETURN labels(f) AS labels, properties(f) AS props, "
            "       size([(f)<-[x:HAS_FACT]-() | x]) AS has_fact_edges",
            t=f"{PREFIX}t1",
        )
        row = await r.single()
    assert row["labels"] == ["Fact"]  # not a :Claim: no reader of Claim sees it
    assert row["has_fact_edges"] == 0
    props = row["props"]
    for key in (
        "fact_id",
        "content",
        "about",
        "stated_by",
        "asserted_by",
        "observed_at",
        "turn_id",
        "session_id",
        "user_id",
        "visibility",
        "extractor_model",
    ):
        assert props[key] is not None, key
    assert props["user_id"] == str(OWNER) and props["extractor_model"] == "test-model"
    assert "replaced_by" not in props  # the place of a later link, not written in this step


@pytest.mark.asyncio
async def test_a_second_write_of_the_same_turn_adds_no_second_set(service: MemoryService) -> None:
    token = f"idem{uuid.uuid4().hex[:8]}"
    facts = [_fact(f"{token} one."), _fact(f"{token} two.")]
    assert await _write(service, facts) == 2
    assert await _write(service, facts) == 0
    # The model words the facts in another way on a second extraction: still nothing is written.
    assert await _write(service, [_fact(f"{token} one, said differently.")]) == 0
    assert await _count(service, "t1") == 2
    # Another turn is another set (the seeded negative of the guard).
    assert await _write(service, [_fact(f"{token} three.")], turn="t2") == 1


@pytest.mark.asyncio
async def test_a_fact_points_to_the_entities_but_never_to_a_person_node(
    service: MemoryService,
) -> None:
    pump = f"{PREFIX}Kestrel pump"
    person = f"{PREFIX}Anna"
    async with service.driver.session() as s:
        await s.run("MERGE (e:Entity {name: $n})", n=pump)
        # The identity node of a user: a Person with a user_id, also an Entity (FRE-632).
        await s.run("MERGE (p:Person:Entity {name: $n}) SET p.user_id = $u", n=person, u=str(OWNER))
    await _write(
        service,
        [_fact("The pump is old.", about=[pump, person, f"{PREFIX}Unknown thing"])],
    )
    async with service.driver.session() as s:
        r = await s.run(
            "MATCH (f:Fact {turn_id: $t})-[:ABOUT]->(e) RETURN collect(e.name) AS names",
            t=f"{PREFIX}t1",
        )
        names = (await r.single())["names"]
        r = await s.run("MATCH (f:Fact {turn_id: $t}) RETURN f.about AS about", t=f"{PREFIX}t1")
        about = (await r.single())["about"]
    assert names == [pump]  # the entity yes, the Person node of the user no, a missing name no
    assert about == [pump, person, f"{PREFIX}Unknown thing"]  # all names stay on the node


@pytest.mark.asyncio
async def test_the_owner_only_rule(service: MemoryService) -> None:
    token = f"ownerword{uuid.uuid4().hex[:8]}"
    await _write(service, [_fact(f"{token} belongs to the owner.")])
    mine = f"{token} belongs to the owner."
    assert mine in await _found(service, token)  # the seeded negative
    assert mine not in await _found(service, token, user_id=OTHER)
    assert mine not in await _found(service, token, user_id=None, authenticated=False)
    assert mine not in await _found(service, token, user_id=None, authenticated=True)


@pytest.mark.asyncio
async def test_a_fact_with_no_owner_is_read_by_nobody(service: MemoryService) -> None:
    token = f"noowner{uuid.uuid4().hex[:8]}"
    async with service.driver.session() as s:
        await s.run(
            "CREATE (f:Fact {fact_id: $id, content: $c, turn_id: $t, visibility: 'group', "
            "stated_by: 'user', observed_at: $now})",
            id=f"{PREFIX}orphan",
            c=f"{token} has no owner.",
            t=f"{PREFIX}orphan",
            now=datetime.now(timezone.utc).isoformat(),
        )
    await _write(service, [_fact(f"{token} has an owner.")], turn="owned")
    found = await _found(service, token)
    assert f"{token} has an owner." in found
    assert f"{token} has no owner." not in found
    assert f"{token} has no owner." not in await _found(service, token, user_id=OTHER)


@pytest.mark.asyncio
async def test_a_private_fact_of_the_owner_is_not_seen_by_another_user(
    service: MemoryService,
) -> None:
    token = f"private{uuid.uuid4().hex[:8]}"
    await _write(service, [_fact(f"{token} is private.")], visibility=f"private:{OWNER}")
    assert f"{token} is private." in await _found(service, token)
    assert f"{token} is private." not in await _found(service, token, user_id=OTHER)


@pytest.mark.asyncio
async def test_a_probe_turn_reads_nothing(service: MemoryService) -> None:
    token = f"probeword{uuid.uuid4().hex[:8]}"
    await _write(service, [_fact(f"{token} is here.")])
    assert await _found(service, token)  # the seeded negative
    probe = bind_probe_turn(True)
    try:
        assert await service.fact_candidates(token, user_id=OWNER, authenticated=True) == []
    finally:
        reset_probe_turn(probe)


@pytest.mark.asyncio
async def test_the_current_conversation_and_the_window(service: MemoryService) -> None:
    token = f"window{uuid.uuid4().hex[:8]}"
    await _write(service, [_fact(f"{token} old.", days_ago=100)], turn="old", session="s-old")
    await _write(service, [_fact(f"{token} recent.", days_ago=5)], turn="new", session="s-new")
    assert {f"{token} old.", f"{token} recent."} <= set(await _found(service, token))
    in_window = await _found(service, token, hard_recency_days=30)
    assert f"{token} recent." in in_window and f"{token} old." not in in_window
    now_session = await _found(service, token, exclude_session_id=f"{PREFIX}s-new")
    assert f"{token} recent." not in now_session and f"{token} old." in now_session


@pytest.mark.asyncio
async def test_accents_fold_and_a_secret_is_redacted(service: MemoryService) -> None:
    tag = uuid.uuid4().hex[:8]
    await _write(service, [_fact(f"Die Küche{tag} braucht einen neuen Herd.")])
    assert f"Die Küche{tag} braucht einen neuen Herd." in await _found(service, f"kuche{tag}")
    token = f"secretword{uuid.uuid4().hex[:8]}"
    await _write(
        service, [_fact(f"{token} password: Tr0ub4dor&3xyzabc for the router login")], turn="s"
    )
    text = " ".join(await _found(service, token))
    assert token in text and "Tr0ub4dor" not in text and "[REDACTED:" in text


@pytest.mark.asyncio
async def test_a_failed_index_query_raises_and_does_not_look_empty(service: MemoryService) -> None:
    from unittest.mock import MagicMock

    from personal_agent.exceptions import RecallArmFailedError

    broken = MemoryService()  # fre-375-allow: no connection is opened; the driver is a stub
    broken.connected = True
    broken.driver = MagicMock()
    broken.driver.session.side_effect = RuntimeError("secret question text")
    with pytest.raises(RecallArmFailedError) as info:
        await broken.fact_candidates("anything", user_id=OWNER, authenticated=True)
    assert "secret question text" not in str(info.value)


@pytest.mark.asyncio
async def test_a_fact_of_a_private_conversation_is_stored_private_and_one_of_a_group_as_group(
    service: MemoryService,
) -> None:
    token = f"vis{uuid.uuid4().hex[:8]}"
    await _write(service, [_fact(f"{token} one.")], visibility="private")
    await _write(service, [_fact(f"{token} two.")], turn="t2", visibility="group")
    async with service.driver.session() as session:  # type: ignore[union-attr]
        result = await session.run(
            "MATCH (f:Fact) WHERE f.content STARTS WITH $t RETURN f.content AS c, f.visibility AS v",
            t=token,
        )
        seen = {r["c"]: r["v"] for r in await result.data()}
    assert seen == {f"{token} one.": f"private:{OWNER}", f"{token} two.": "group"}
    assert f"{token} one." in await _found(service, token)
    assert f"{token} one." not in await _found(service, token, user_id=OTHER)
    # Today the owner rule is strict: only the owner reads a fact, also a fact marked group.
    # When conversations are private by default and a user marks one as shared (FRE-674), the
    # clause `node.user_id = $fact_user_id` of `fact_candidates` becomes "own, or marked group".
    assert f"{token} two." not in await _found(service, token, user_id=OTHER)
