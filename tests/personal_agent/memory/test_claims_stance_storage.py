"""Live-Neo4j behavioural proof of FRE-638 acceptance criteria (ADR-0098 D2/D3).

Marked ``integration`` (out of ``make test``); runs against the isolated test Neo4j
(:7688). ``generate_embedding`` is patched so Claim similarity is deterministic —
this exercises the *real* bitemporal Cypher and graph state, which is what the ACs
assert, without depending on the live embedder.

- AC-1 (correction): a wrong Claim, then a higher-confidence correction → current
  query returns the corrected value; the original is retained as superseded.
- AC-2 (evolution): a Personal fact that was true then changed → prior Claim has
  valid_to/invalid_at, still present; current query returns only the new; the two
  validity intervals do not overlap.
- AC-5 (native Stance traversal): owner -[:HAS_STANCE]-> WorldConcept -[:RELATED_TO]->
  WorldConcept returns in one Cypher query, no cross-store hop.
- REJECT: a weaker contradicting Claim does not clobber the current one.
- ADR-0107 AC-1: a Claim asserted for a non-owner user attaches to that user's own
  Person node, matches/supersedes only within that user's own Claims, and never
  collides with another user's claim on the same fact-slot.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio

from personal_agent.memory.models import Claim, Stance
from personal_agent.memory.service import MemoryService
from personal_agent.second_brain.consolidator import _build_claim
from personal_agent.second_brain.entity_extraction import _finalize_extraction
from tests.personal_agent.memory._stance_user import bind_stance_user

pytestmark = pytest.mark.integration

_T0 = datetime(2026, 3, 1, tzinfo=timezone.utc)
_T1 = _T0 + timedelta(days=90)
_OWNER_UID = UUID("00000000-0000-0000-0000-000000000001")
_USER_B_UID = UUID("00000000-0000-0000-0000-000000000002")


def _fake_embed(text: str) -> list[float]:
    """Deterministic stand-in: lease facts cluster, everything else is orthogonal."""
    return [1.0, 0.0] if "lease" in text.lower() else [0.0, 1.0]


@pytest_asyncio.fixture
async def owner_service():
    """Connected MemoryService with exactly one clean owner on the test graph."""
    service = MemoryService()  # fre-375-allow: integration test, skips when Neo4j unavailable
    if not await service.connect():
        pytest.skip("Neo4j not available (make test-infra-up)")

    assert service.driver is not None
    async with service.driver.session() as s:
        # Isolate: the test graph's Claims/Stances/owner are all test data.
        await s.run("MATCH (c:Claim) DETACH DELETE c")
        await s.run("MATCH (:Person {is_owner: true})-[r:HAS_STANCE]->() DELETE r")
        await s.run("MATCH (p:Person {is_owner: true}) DETACH DELETE p")
        await s.run(
            "MATCH (p:Person {user_id: $user_id}) DETACH DELETE p", user_id=str(_USER_B_UID)
        )
        await s.run("MATCH (e:Entity) WHERE e.name STARTS WITH 'FRE638_' DETACH DELETE e")
        await s.run(
            "CREATE (o:Person {user_id: $user_id, is_owner: true, name: 'Test Owner'})",
            user_id=str(_OWNER_UID),
        )

    await bind_stance_user(service, _OWNER_UID)
    yield service

    async with service.driver.session() as s:
        await s.run("MATCH (c:Claim) DETACH DELETE c")
        await s.run("MATCH (p:Person {is_owner: true}) DETACH DELETE p")
        await s.run(
            "MATCH (p:Person {user_id: $user_id}) DETACH DELETE p", user_id=str(_USER_B_UID)
        )
        await s.run("MATCH (e:Entity) WHERE e.name STARTS WITH 'FRE638_' DETACH DELETE e")
    await service.disconnect()


async def _current_claims(service: MemoryService, user_id: UUID = _OWNER_UID) -> list[dict]:
    assert service.driver is not None
    async with service.driver.session() as s:
        result = await s.run(
            "MATCH (:Person {user_id: $user_id})-[:HAS_FACT]->(c:Claim)\n"
            "WHERE c.valid_to IS NULL AND c.invalid_at IS NULL\n"
            "RETURN c.content AS content, c.claim_id AS claim_id",
            user_id=str(user_id),
        )
        return [dict(r) async for r in result]


async def _all_claims(service: MemoryService, user_id: UUID = _OWNER_UID) -> list[dict]:
    assert service.driver is not None
    async with service.driver.session() as s:
        result = await s.run(
            "MATCH (:Person {user_id: $user_id})-[:HAS_FACT]->(c:Claim)\n"
            "RETURN c.content AS content, c.claim_id AS claim_id, c.valid_from AS valid_from,\n"
            "       c.valid_to AS valid_to, c.invalid_at AS invalid_at,\n"
            "       c.superseded_by AS superseded_by, c.supersession_reason AS reason",
            user_id=str(user_id),
        )
        return [dict(r) async for r in result]


@pytest.mark.asyncio
async def test_ac1_wrong_first_fact_is_correctable(owner_service: MemoryService) -> None:
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=lambda t, **_kw: _fake_embed(t)),
    ):
        await owner_service.assert_claim(
            Claim(content="The lease ends in Jaunary.", confidence=0.5, observed_at=_T0),
            user_id=_OWNER_UID,
        )
        await owner_service.assert_claim(
            Claim(content="The lease ends in March.", confidence=0.8, observed_at=_T1),
            user_id=_OWNER_UID,
        )

    current = await _current_claims(owner_service)
    assert len(current) == 1
    assert current[0]["content"] == "The lease ends in March."  # corrected value

    all_claims = await _all_claims(owner_service)
    assert len(all_claims) == 2  # original retained, not destroyed
    superseded = [c for c in all_claims if c["content"] == "The lease ends in Jaunary."][0]
    assert superseded["invalid_at"] is not None
    assert superseded["superseded_by"] is not None
    assert superseded["reason"] == "correction"


def _producer_claim(
    content: str, facet: str, user_message: str, observed_at: datetime, update_kind: str = "new"
) -> Claim:
    """A Claim built by the real producer path: ``_finalize_extraction`` then ``_build_claim``."""
    result: dict[str, object] = {
        "entities": [],
        "stances": [],
        "claims": [
            {"content": content, "facet": facet, "update_kind": update_kind, "stated_by": "user"}
        ],
    }
    _finalize_extraction(
        result,
        trace_id="trace-1739",
        session_id="session-1739",
        turn_timestamp=observed_at,
        user_message=user_message,
        assistant_response="Noted.",
    )
    claim = _build_claim(list(result["claims"])[0])  # type: ignore[arg-type]
    assert claim is not None
    return claim


@pytest.mark.asyncio
async def test_fre1739_user_correction_leaves_no_active_claim_with_the_old_value(
    owner_service: MemoryService,
) -> None:
    """FRE-1739 AC-3 on the real writer: "France", then the user corrects to "United States"."""
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=lambda t, **_kw: [1.0, 0.0]),
    ):
        await owner_service.assert_claim(
            _producer_claim("The user is in France.", "current_country", "I'm in France.", _T0),
            user_id=_OWNER_UID,
        )
        await owner_service.assert_claim(
            _producer_claim(
                "The user is in the United States.",
                "current_country",
                "I'm in the United States, not France.",
                _T1,
                update_kind="correction",
            ),
            user_id=_OWNER_UID,
        )

    current = await _current_claims(owner_service)
    assert [c["content"] for c in current] == ["The user is in the United States."]
    assert not any("France" in c["content"] for c in current)


@pytest.mark.asyncio
async def test_fre1739_pilot_sequence_leaves_no_france_claim(
    owner_service: MemoryService,
) -> None:
    """FRE-1739 pilot sequence on the real writer, with the facets that the pilot used.

    Turn 1: the assistant assumes France. The extractor emits that claim under
    ``jurisdiction_assumption`` and labels it ``assistant``. Turn 2: the user says "I'm in the
    United States" and the extractor emits ``current_country``. The facets differ, so the
    writer cannot supersede the first claim. Before the fix, both claims stayed current. The
    test writes every claim that the extractor stage returns, as the consolidator does.
    """

    def _embed(text: str, **_kw: object) -> list[float]:
        return [1.0, 0.0] if "French" in text or "France" in text else [0.6, 0.8]

    def _stage(claims: list[dict[str, object]], user_message: str, observed_at: datetime):
        result: dict[str, object] = {"entities": [], "stances": [], "claims": claims}
        _finalize_extraction(
            result,
            trace_id="trace-1739",
            session_id="session-1739",
            turn_timestamp=observed_at,
            user_message=user_message,
            assistant_response="Since you're on Europe/Paris I'll assume a French agence.",
        )
        return [_build_claim(c) for c in result["claims"]]  # type: ignore[attr-defined]

    turn_1 = _stage(
        [
            {
                "content": "The user wants a French branch under IDCC 2120.",
                "facet": "jurisdiction_assumption",
                "stated_by": "assistant",
            }
        ],
        "I'm in banking and I need a branch pressure test.",
        _T0,
    )
    turn_2 = _stage(
        [
            {
                "content": "The user is in the United States.",
                "facet": "current_country",
                "update_kind": "correction",
                "stated_by": "user",
            }
        ],
        "I'm in the United States, not a French branch.",
        _T1,
    )
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=_embed),
    ):
        for claim in [*turn_1, *turn_2]:
            assert claim is not None
            await owner_service.assert_claim(claim, user_id=_OWNER_UID)

    current = await _current_claims(owner_service)
    assert [c["content"] for c in current] == ["The user is in the United States."]


@pytest.mark.asyncio
async def test_ac2_evolution_is_bitemporal_not_destructive(owner_service: MemoryService) -> None:
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=lambda t, **_kw: _fake_embed(t)),
    ):
        await owner_service.assert_claim(
            Claim(content="The lease ends in March.", confidence=0.8, observed_at=_T0),
            user_id=_OWNER_UID,
        )
        await owner_service.assert_claim(
            Claim(content="The lease ends in June.", confidence=0.8, observed_at=_T1),
            user_id=_OWNER_UID,
        )

    current = await _current_claims(owner_service)
    assert [c["content"] for c in current] == ["The lease ends in June."]  # only the new

    all_claims = await _all_claims(owner_service)
    prior = [c for c in all_claims if c["content"] == "The lease ends in March."][0]
    new = [c for c in all_claims if c["content"] == "The lease ends in June."][0]
    # Prior retained with both temporal bounds set.
    assert prior["valid_to"] is not None
    assert prior["invalid_at"] is not None
    assert prior["reason"] == "evolution"
    # Non-overlap: prior's interval closes exactly where the new one opens.
    assert prior["valid_to"] == new["valid_from"]


@pytest.mark.asyncio
async def test_reject_weaker_contradiction_does_not_clobber(
    owner_service: MemoryService,
) -> None:
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=lambda t, **_kw: _fake_embed(t)),
    ):
        await owner_service.assert_claim(
            Claim(content="The lease ends in March.", confidence=0.8, observed_at=_T0),
            user_id=_OWNER_UID,
        )
        await owner_service.assert_claim(
            Claim(content="The lease ends in December.", confidence=0.4, observed_at=_T1),
            user_id=_OWNER_UID,
        )

    current = await _current_claims(owner_service)
    assert [c["content"] for c in current] == ["The lease ends in March."]  # unchanged
    assert len(await _all_claims(owner_service)) == 2  # weaker claim retained as audit


@pytest.mark.asyncio
async def test_ac5_stance_traversal_is_native(owner_service: MemoryService) -> None:
    assert owner_service.driver is not None
    async with owner_service.driver.session() as s:
        await s.run(
            "CREATE (a:Entity {name: 'FRE638_RAV4', class: 'World'})\n"
            "CREATE (b:Entity {name: 'FRE638_HybridPowertrain', class: 'World'})\n"
            "CREATE (a)-[:RELATED_TO]->(b)"
        )

    ok = await owner_service.assert_stance(
        Stance(target="FRE638_RAV4", affect="loves it", mastery=None, observed_at=_T0)
    )
    assert ok is True

    async with owner_service.driver.session() as s:
        result = await s.run(
            "MATCH (o:Person {is_owner: true})-[st:HAS_STANCE]->(w1:Entity)-[:RELATED_TO]->(w2:Entity)\n"
            "WHERE st.valid_to IS NULL\n"
            "RETURN w1.name AS w1, w2.name AS w2, st.affect AS affect"
        )
        rows = [dict(r) async for r in result]

    assert len(rows) == 1
    assert rows[0]["w1"] == "FRE638_RAV4"
    assert rows[0]["w2"] == "FRE638_HybridPowertrain"
    assert rows[0]["affect"] == "loves it"


@pytest.mark.asyncio
async def test_stance_re_assertion_supersedes_prior(owner_service: MemoryService) -> None:
    assert owner_service.driver is not None
    async with owner_service.driver.session() as s:
        await s.run("CREATE (:Entity {name: 'FRE638_Rust', class: 'World'})")

    await owner_service.assert_stance(
        Stance(target="FRE638_Rust", affect="learning it", mastery=0.2, observed_at=_T0)
    )
    await owner_service.assert_stance(
        Stance(target="FRE638_Rust", affect="mastered it", mastery=0.9, observed_at=_T1)
    )

    async with owner_service.driver.session() as s:
        result = await s.run(
            "MATCH (:Person {is_owner: true})-[st:HAS_STANCE]->(:Entity {name: 'FRE638_Rust'})\n"
            "RETURN st.affect AS affect, st.valid_to AS valid_to"
        )
        rows = [dict(r) async for r in result]

    current = [r for r in rows if r["valid_to"] is None]
    superseded = [r for r in rows if r["valid_to"] is not None]
    assert len(current) == 1 and current[0]["affect"] == "mastered it"
    assert len(superseded) == 1 and superseded[0]["affect"] == "learning it"


# ---------------------------------------------------------------------------
# FRE-712: facet-aware matching + explicit update_kind label
# ---------------------------------------------------------------------------


def _vec(cos: float) -> list[float]:
    """A unit vector whose cosine with [1, 0] is exactly ``cos``."""
    return [cos, math.sqrt(max(0.0, 1.0 - cos * cos))]


def _embed_map(mapping: dict[str, list[float]]):
    """Deterministic embedder: content → vector (default orthogonal to [1, 0])."""

    async def _embed(text: str, **_kwargs: object) -> list[float]:
        return mapping.get(text, [0.0, 1.0])

    return _embed


@pytest.mark.asyncio
async def test_ac_a_same_facet_groups_the_slot(owner_service: MemoryService) -> None:
    old = "Lease ends in March."
    new = "Lease ends in June."
    mapping = {old: _vec(0.70), new: _vec(1.0)}  # same facet → 0.60 floor, 0.70 matches
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=_embed_map(mapping)),
    ):
        await owner_service.assert_claim(
            Claim(content=old, confidence=0.8, observed_at=_T0, facet="lease_end_date"),
            user_id=_OWNER_UID,
        )
        await owner_service.assert_claim(
            Claim(content=new, confidence=0.8, observed_at=_T1, facet="lease_end_date"),
            user_id=_OWNER_UID,
        )
    current = await _current_claims(owner_service)
    assert [c["content"] for c in current] == [new]  # grouped + superseded


@pytest.mark.asyncio
async def test_ac_b_different_facet_moderate_similarity_does_not_collide(
    owner_service: MemoryService,
) -> None:
    a = "Lease ends in March."
    b = "Rent is 2000 a month."
    mapping = {a: _vec(0.85), b: _vec(1.0)}  # 0.85 < DIFF_FACET_FLOOR (0.95) → no match
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=_embed_map(mapping)),
    ):
        await owner_service.assert_claim(
            Claim(content=a, confidence=0.8, observed_at=_T0, facet="lease_end_date"),
            user_id=_OWNER_UID,
        )
        await owner_service.assert_claim(
            Claim(content=b, confidence=0.8, observed_at=_T1, facet="monthly_rent"),
            user_id=_OWNER_UID,
        )
    current = await _current_claims(owner_service)
    assert {c["content"] for c in current} == {a, b}  # both stay current — no false collide


@pytest.mark.asyncio
async def test_ac_c_facet_drift_recovers_on_near_identical_content(
    owner_service: MemoryService,
) -> None:
    old = "Lease ends in March."
    new = "Lease ends in June."
    mapping = {old: _vec(0.97), new: _vec(1.0)}  # different facet, 0.97 >= 0.95 → merge
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=_embed_map(mapping)),
    ):
        await owner_service.assert_claim(
            Claim(content=old, confidence=0.8, observed_at=_T0, facet="lease_end_date"),
            user_id=_OWNER_UID,
        )
        await owner_service.assert_claim(
            Claim(content=new, confidence=0.8, observed_at=_T1, facet="current_lease_expiration"),
            user_id=_OWNER_UID,
        )
    current = await _current_claims(owner_service)
    assert [c["content"] for c in current] == [new]  # drift did not strand the stale fact


@pytest.mark.asyncio
async def test_ac_c2_new_facet_supersedes_legacy_no_facet_claim(
    owner_service: MemoryService,
) -> None:
    old = "Lease ends in March."
    new = "Lease ends in June."
    mapping = {old: _vec(0.90), new: _vec(1.0)}  # either-empty → base 0.83, 0.90 matches
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=_embed_map(mapping)),
    ):
        # Legacy claim: no facet (FRE-638-era row).
        await owner_service.assert_claim(
            Claim(content=old, confidence=0.8, observed_at=_T0), user_id=_OWNER_UID
        )
        await owner_service.assert_claim(
            Claim(content=new, confidence=0.8, observed_at=_T1, facet="lease_end_date"),
            user_id=_OWNER_UID,
        )
    current = await _current_claims(owner_service)
    assert [c["content"] for c in current] == [new]


@pytest.mark.asyncio
async def test_ac_d_explicit_correction_label(owner_service: MemoryService) -> None:
    old = "Lease ends in March."
    new = "Lease ends in June."
    mapping = {old: _vec(0.70), new: _vec(1.0)}
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=_embed_map(mapping)),
    ):
        await owner_service.assert_claim(
            Claim(content=old, confidence=0.8, observed_at=_T0, facet="lease_end_date"),
            user_id=_OWNER_UID,
        )
        await owner_service.assert_claim(
            Claim(
                content=new,
                confidence=0.8,  # EQUAL confidence — heuristic would say 'evolution'
                observed_at=_T1,
                facet="lease_end_date",
                update_kind="correction",
            ),
            user_id=_OWNER_UID,
        )
    superseded = [c for c in await _all_claims(owner_service) if c["content"] == old][0]
    assert superseded["reason"] == "correction"  # explicit signal, not the heuristic


@pytest.mark.asyncio
async def test_ac_e_explicit_evolution_label(owner_service: MemoryService) -> None:
    old = "Lease ends in March."
    new = "Lease ends in June."
    mapping = {old: _vec(0.70), new: _vec(1.0)}
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=_embed_map(mapping)),
    ):
        await owner_service.assert_claim(
            Claim(content=old, confidence=0.5, observed_at=_T0, facet="lease_end_date"),
            user_id=_OWNER_UID,
        )
        await owner_service.assert_claim(
            Claim(
                content=new,
                confidence=0.9,  # HIGHER confidence — heuristic would say 'correction'
                observed_at=_T1,
                facet="lease_end_date",
                update_kind="evolution",
            ),
            user_id=_OWNER_UID,
        )
    superseded = [c for c in await _all_claims(owner_service) if c["content"] == old][0]
    assert superseded["reason"] == "evolution"  # explicit signal overrides the heuristic


# ---------------------------------------------------------------------------
# ADR-0107 §2: assert_claim resolves to the acting User, not the is_owner sentinel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_adr0107_ac1_claim_attaches_to_acting_user_not_owner(
    owner_service: MemoryService,
) -> None:
    """A claim asserted for a non-owner user attaches to that user's own Person."""
    assert owner_service.driver is not None
    async with owner_service.driver.session() as s:
        await s.run(
            "CREATE (:Person {user_id: $user_id, is_owner: false, name: 'User B'})",
            user_id=str(_USER_B_UID),
        )

    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=lambda t, **_kw: _fake_embed(t)),
    ):
        claim_id = await owner_service.assert_claim(
            Claim(content="The lease ends in March.", confidence=0.8, observed_at=_T0),
            user_id=_USER_B_UID,
        )

    assert claim_id  # written, not vacuously skipped
    assert await _current_claims(owner_service, user_id=_OWNER_UID) == []
    user_b_current = await _current_claims(owner_service, user_id=_USER_B_UID)
    assert len(user_b_current) == 1
    assert user_b_current[0]["content"] == "The lease ends in March."


@pytest.mark.asyncio
async def test_two_users_same_fact_slot_are_independent(owner_service: MemoryService) -> None:
    """Two users' claims on the same fact-slot never match/supersede each other."""
    assert owner_service.driver is not None
    async with owner_service.driver.session() as s:
        await s.run(
            "CREATE (:Person {user_id: $user_id, is_owner: false, name: 'User B'})",
            user_id=str(_USER_B_UID),
        )

    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=lambda t, **_kw: _fake_embed(t)),
    ):
        await owner_service.assert_claim(
            Claim(content="The lease ends in March.", confidence=0.8, observed_at=_T0),
            user_id=_OWNER_UID,
        )
        # Same content/facet, different user — must not supersede the owner's claim.
        await owner_service.assert_claim(
            Claim(content="The lease ends in March.", confidence=0.8, observed_at=_T1),
            user_id=_USER_B_UID,
        )

    owner_current = await _current_claims(owner_service, user_id=_OWNER_UID)
    user_b_current = await _current_claims(owner_service, user_id=_USER_B_UID)
    assert len(owner_current) == 1
    assert len(user_b_current) == 1
    assert owner_current[0]["claim_id"] != user_b_current[0]["claim_id"]


@pytest.mark.asyncio
async def test_within_user_supersession_still_works_when_scoped(
    owner_service: MemoryService,
) -> None:
    """Scoping candidate-fetch by user_id doesn't break same-user supersession."""
    assert owner_service.driver is not None
    async with owner_service.driver.session() as s:
        await s.run(
            "CREATE (:Person {user_id: $user_id, is_owner: false, name: 'User B'})",
            user_id=str(_USER_B_UID),
        )

    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=lambda t, **_kw: _fake_embed(t)),
    ):
        await owner_service.assert_claim(
            Claim(content="The lease ends in March.", confidence=0.5, observed_at=_T0),
            user_id=_USER_B_UID,
        )
        await owner_service.assert_claim(
            Claim(content="The lease ends in June.", confidence=0.8, observed_at=_T1),
            user_id=_USER_B_UID,
        )

    current = await _current_claims(owner_service, user_id=_USER_B_UID)
    assert [c["content"] for c in current] == ["The lease ends in June."]
    all_claims = await _all_claims(owner_service, user_id=_USER_B_UID)
    assert len(all_claims) == 2  # original retained as superseded, not destroyed


@pytest.mark.asyncio
async def test_assert_claim_skips_when_target_user_person_absent(
    owner_service: MemoryService,
) -> None:
    """A user_id with no :Person node is a no-op skip, never a dangling write."""
    unknown_user = UUID("00000000-0000-0000-0000-0000000000ff")
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(side_effect=lambda t, **_kw: _fake_embed(t)),
    ):
        claim_id = await owner_service.assert_claim(
            Claim(content="The lease ends in March.", confidence=0.8, observed_at=_T0),
            user_id=unknown_user,
        )
    assert claim_id == ""
