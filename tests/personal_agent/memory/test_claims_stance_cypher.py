"""Mocked-driver unit tests for assert_stance / assert_claim Cypher (FRE-638).

Same pattern as test_neo4j_origination_properties.py — capture the emitted Cypher
and params against a mock driver so the shape (owner sentinel, HAS_STANCE / HAS_FACT,
bitemporal props, supersession) is locked without a live Neo4j. Behavioural proof of
the ACs is in the live-Neo4j test_claims_stance_storage.py (integration).
"""

# ruff: noqa: D103

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest

from personal_agent.memory.models import Claim, Stance
from personal_agent.memory.service import MemoryService

_NOW = datetime(2026, 3, 1, tzinfo=timezone.utc)
_USER_A = UUID("00000000-0000-0000-0000-00000000000a")
_USER_B = UUID("00000000-0000-0000-0000-00000000000b")


class _AsyncRows:
    """Async-iterable stand-in for a Neo4j result cursor."""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def __aiter__(self):
        async def gen():
            for row in self._rows:
                yield row

        return gen()


def _service_capturing(
    *, current_rows: list[dict] | None = None
) -> tuple[MemoryService, list[tuple[str, dict]]]:
    """MemoryService whose mock driver captures every run() call.

    The first run() (the assert_claim candidate fetch) returns ``current_rows``
    as an async cursor; every other run() returns a single record.
    """
    service = MemoryService.__new__(MemoryService)
    service.connected = True

    captured: list[tuple[str, dict]] = []
    calls = {"n": 0}

    async def capture_run(cypher: str, **kwargs: object):
        captured.append((cypher, dict(kwargs)))
        calls["n"] += 1
        if calls["n"] == 1 and current_rows is not None:
            return _AsyncRows(current_rows)
        result = AsyncMock()
        result.single = AsyncMock(return_value={"superseded": 0, "invalidated": 0, "claim_id": "x"})
        return result

    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.run = capture_run

    mock_driver = AsyncMock()
    mock_driver.session = lambda: mock_session
    service.driver = mock_driver
    return service, captured


_STANCE_USER = UUID("00000000-0000-0000-0000-00000000ad26")


@pytest.mark.asyncio
async def test_assert_stance_anchors_on_the_user_and_writes_a_native_edge() -> None:
    service, captured = _service_capturing()
    stance = Stance(
        target="Toyota RAV4 Hybrid",
        affect="loves the hybrid powertrain",
        mastery=None,
        observed_at=_NOW,
        extracted_at=_NOW,
        trace_id="trace-1",
        session_id="sess-1",
    )

    ok = await service.assert_stance(stance, user_id=_STANCE_USER, trace_id="trace-1")

    assert ok is True
    cypher, params = captured[0]
    # FRE-674: the edge starts at the Person node of the asserting user, not at the owner node.
    assert "Person {user_id: $user_id}" in cypher
    assert "is_owner" not in cypher
    assert params["user_id"] == str(_STANCE_USER)
    # Native HAS_STANCE edge to the World :Entity (Core-unified, AC-5).
    assert "HAS_STANCE" in cypher
    assert "MATCH (c:Entity {name: $target})" in cypher
    # Prior current stance to the same concept is superseded, not deleted.
    assert "cur.valid_to IS NULL AND cur.invalid_at IS NULL" in cypher
    assert params["target"] == "Toyota RAV4 Hybrid"
    assert params["valid_from"] == _NOW.isoformat()


@pytest.mark.asyncio
async def test_assert_claim_fresh_creates_current_claim() -> None:
    service, captured = _service_capturing(current_rows=[])  # no current claims
    claim = Claim(
        content="The user's lease ends in March.",
        confidence=0.8,
        observed_at=_NOW,
        facet="lease_end_date",
        update_kind="correction",
    )

    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(return_value=[1.0, 0.0]),
    ):
        claim_id = await service.assert_claim(claim, user_id=_USER_A, trace_id="trace-1")

    assert claim_id  # non-empty id returned
    # First run() is the candidate fetch; second is the write.
    fetch_cypher, fetch_params = captured[0]
    write_cypher, write_params = captured[1]
    assert "HAS_FACT" in fetch_cypher and "cl.valid_to IS NULL" in fetch_cypher
    assert "cl.facet AS facet" in fetch_cypher  # FRE-712: facet fetched for matching
    # ADR-0107 §2: resolves the acting User, not the is_owner sentinel.
    assert "Person {user_id: $user_id}" in fetch_cypher
    assert "Person {user_id: $user_id}" in write_cypher
    assert "is_owner" not in fetch_cypher
    assert "is_owner" not in write_cypher
    assert fetch_params["user_id"] == str(_USER_A)
    assert write_params["user_id"] == str(_USER_A)
    assert "CREATE (o)-[:HAS_FACT]->(cl:Claim" in write_cypher
    # Fresh claim is current: both temporal bounds null, nothing superseded.
    assert write_params["new_valid_to"] is None
    assert write_params["new_invalid_at"] is None
    assert write_params["supersede_ids"] == []
    assert write_params["valid_from"] == _NOW.isoformat()
    # FRE-712: facet + update_kind stored on the new Claim.
    assert write_params["facet"] == "lease_end_date"
    assert write_params["update_kind"] == "correction"


@pytest.mark.asyncio
async def test_assert_claim_scopes_candidate_pool_to_acting_user() -> None:
    """ADR-0107 §2: a claim asserted for user B must never match/supersede user A's claims.

    The candidate-fetch query is scoped by user_id, so a different user's current
    Claims are never even fetched into the matching pool.
    """
    service, captured = _service_capturing(current_rows=[])
    claim = Claim(content="The user's lease ends in March.", confidence=0.8, observed_at=_NOW)

    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(return_value=[1.0, 0.0]),
    ):
        await service.assert_claim(claim, user_id=_USER_B, trace_id="trace-1")

    fetch_cypher, fetch_params = captured[0]
    assert "Person {user_id: $user_id}" in fetch_cypher
    assert fetch_params["user_id"] == str(_USER_B)


@pytest.mark.asyncio
async def test_assert_claim_persists_and_reads_back_authorship() -> None:
    """FRE-1020 AC-E: co-authorship is durable and auditable on the :Claim node."""
    service, captured = _service_capturing(current_rows=[])
    claim = Claim(
        content="The user has an HKoenig glacier ice cream maker.",
        confidence=0.9,
        observed_at=_NOW,
        facet="kitchen_equipment",
        asserted_by="user",
    )

    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(return_value=[1.0, 0.0]),
    ):
        await service.assert_claim(claim, user_id=_USER_A, trace_id="trace-1")

    fetch_cypher, _ = captured[0]
    write_cypher, write_params = captured[1]
    assert "cl.asserted_by AS asserted_by" in fetch_cypher
    assert "asserted_by: $asserted_by" in write_cypher
    assert write_params["asserted_by"] == "user"
    assert write_params["confidence"] == 0.9


@pytest.mark.asyncio
async def test_assert_claim_logs_rejection_with_both_attributions() -> None:
    """FRE-1020 AC-G: a REJECT is never silent — it permanently sidelines the new claim.

    An agent-derived claim loses to a user-asserted incumbent in the same slot (the
    ADR-0098 D2 weaker-claim guard, unreachable on constant confidence). The signal carries both
    sides so a wrong rejection — the known residual risk of an attribution miss — is
    measurable rather than invisible.
    """
    service, captured = _service_capturing(
        current_rows=[
            {
                "claim_id": "incumbent",
                "content": "The user has an HKoenig glacier ice cream maker.",
                "confidence": 0.9,
                "observed_at": _NOW.isoformat(),
                "embedding": [1.0, 0.0],
                "facet": "kitchen_equipment",
                "asserted_by": "user",
            }
        ]
    )
    claim = Claim(
        content="The user has a Cuisinart ice cream maker.",
        confidence=0.8,
        observed_at=_NOW,
        facet="kitchen_equipment",
        asserted_by="agent",
    )

    with (
        patch(
            "personal_agent.memory.service.generate_embedding",
            new=AsyncMock(return_value=[1.0, 0.0]),
        ),
        patch("personal_agent.memory.service.log") as mock_log,
    ):
        await service.assert_claim(claim, user_id=_USER_A, trace_id="trace-1")

    rejected = [c for c in mock_log.info.call_args_list if c.args and c.args[0] == "claim_rejected"]
    assert len(rejected) == 1
    kwargs = rejected[0].kwargs
    # Names the branch adjudicate() actually took, not a condition that merely also holds.
    assert kwargs["cause"] == "weaker_provenance"
    assert kwargs["new_asserted_by"] == "agent"
    assert kwargs["blocker_asserted_by"] == "user"
    assert kwargs["new_confidence"] == 0.8
    assert kwargs["blocker_confidence"] == 0.9

    # The losing claim is retained, but written already non-current (audit record).
    _, write_params = captured[1]
    assert write_params["new_invalid_at"] is not None
    assert write_params["supersede_ids"] == []


@pytest.mark.asyncio
async def test_assert_claim_skips_when_user_person_absent() -> None:
    # Write returns no record → :Person {user_id: ...} does not exist.
    service, captured = _service_capturing(current_rows=[])

    async def capture_run(cypher: str, **kwargs: object):
        captured.append((cypher, dict(kwargs)))
        if len(captured) == 1:
            return _AsyncRows([])
        result = AsyncMock()
        result.single = AsyncMock(return_value=None)
        return result

    service.driver.session().run = capture_run
    claim = Claim(content="x", observed_at=_NOW)
    with patch(
        "personal_agent.memory.service.generate_embedding",
        new=AsyncMock(return_value=[1.0, 0.0]),
    ):
        claim_id = await service.assert_claim(claim, user_id=_USER_A)
    assert claim_id == ""


@pytest.mark.asyncio
async def test_assert_stance_persists_and_reads_back_authorship() -> None:
    """FRE-1299: co-authorship is durable and auditable on the HAS_STANCE edge, like FRE-1020's

    Claim equivalent (test_assert_claim_persists_and_reads_back_authorship above).
    """
    service, captured = _service_capturing()
    stance = Stance(
        target="sourdough baking",
        affect="loves sourdough baking",
        observed_at=_NOW,
        extracted_at=_NOW,
        asserted_by="user",
    )

    await service.assert_stance(stance, user_id=_STANCE_USER, trace_id="trace-1299")

    write_cypher, write_params = captured[0]
    assert "asserted_by: $asserted_by" in write_cypher
    assert write_params["asserted_by"] == "user"
