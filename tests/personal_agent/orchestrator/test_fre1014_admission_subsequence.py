"""FRE-1014 — admission names the candidate that reached the model, not a same-identity twin.

The renderer filters blank items first and then applies its caps (FRE-1010). It emits a
subsequence of the memory context, grouped by kind, not an order-preserving prefix. Two
candidates that share an identity must still resolve to the one that rendered.

The first tests drive the real executor loop (real renderer, real wire form, real
``_record_turn_evidence``). The last ones call ``build_turn_evidence`` for the paths that
omit the positions.
"""

from __future__ import annotations

from typing import Any

import pytest

from personal_agent.captains_log.turn_evidence import (
    DropReason,
    MemoryItemKind,
    RecallCandidateRecord,
    build_recall_candidates,
)
from tests.personal_agent.orchestrator.test_fre1489_volatile_duplication import (
    _drive_loop,
    _make_ctx,
)


def _entity(name: str, description: str | None) -> dict[str, Any]:
    return {"type": "entity", "name": name, "entity_type": "Concept", "description": description}


def _scored(memory: list[dict[str, Any]], scores: list[float]) -> tuple[RecallCandidateRecord, ...]:
    """Candidates in memory order, each with its own score (the identity map cannot do that)."""
    return tuple(
        c.model_copy(update={"score": s})
        for c, s in zip(build_recall_candidates(memory, {}), scores, strict=True)
    )


class TestSameIdentityPairThroughTheRealLoop:
    """Admission through the real renderer, wire form and ``_record_turn_evidence``."""

    @pytest.mark.asyncio
    async def test_blank_earlier_twin_is_not_admitted_and_the_rendered_later_one_is(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The exact inverted pair of the ticket: earlier blank, later rendered."""
        memory = [_entity("Orion", "  "), _entity("Orion", "A constellation.")]
        ctx = _make_ctx(hybrid=False, memory=memory)
        ctx.recall_candidates = _scored(memory, [0.9, 0.4])

        wires = await _drive_loop(ctx, 1, monkeypatch)

        assert "A constellation." in str(wires[0])
        recall = ctx.turn_evidence.recall
        blank, rendered = recall.items
        assert (blank.score, rendered.score) == (0.9, 0.4)
        assert blank.admitted is False
        assert blank.drop_reason is DropReason.NOT_RENDERED
        assert rendered.admitted is True
        assert rendered.drop_reason is None
        assert recall.admitted_count == 1
        assert ctx.turn_evidence.assembled_context.memory_identities == ["Orion"]

    @pytest.mark.asyncio
    async def test_empty_identity_is_not_borrowed_across_kinds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An episode with no id and no text, then a nameless entity with a description.

        Both resolve to the identity ``""``. The renderer emits the entity group before the
        episode group, so the emitted order is not the candidate order either.
        """
        memory = [
            {"type": "episode", "conversation_id": "", "summary": "", "user_message": ""},
            {"type": "entity", "name": "", "entity_type": "Concept", "description": "Unnamed."},
        ]
        ctx = _make_ctx(hybrid=False, memory=memory)

        await _drive_loop(ctx, 1, monkeypatch)

        episode, entity = ctx.turn_evidence.recall.items
        assert (episode.kind, entity.kind) == (MemoryItemKind.EPISODE, MemoryItemKind.ENTITY)
        assert episode.admitted is False
        assert episode.drop_reason is DropReason.NOT_RENDERED
        assert entity.admitted is True

    @pytest.mark.asyncio
    async def test_a_misaligned_candidate_list_falls_back_and_never_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Candidates that do not line up with the memory context carry no positions."""
        memory = [_entity("Orion", "A constellation.")]
        ctx = _make_ctx(hybrid=False, memory=memory)
        ctx.recall_candidates = build_recall_candidates([_entity("Vega", "x")], {})

        await _drive_loop(ctx, 1, monkeypatch)

        assert ctx.turn_evidence is not None
        assert [i.identity for i in ctx.turn_evidence.recall.items] == ["Vega"]


class TestBuildTurnEvidencePositions:
    """``build_turn_evidence`` with and without ``rendered_positions``."""

    def _evidence(self, candidates: tuple[RecallCandidateRecord, ...], **kwargs: Any) -> Any:
        """Delegate to the shared evidence helper."""
        from tests.personal_agent.captains_log.test_turn_evidence import _evidence

        return _evidence(candidates, **kwargs)

    def test_positions_decide_which_twin_rendered(self) -> None:
        """Positions, not identity, name the twin that rendered."""
        memory = [_entity("Orion", None), _entity("Orion", "d")]
        ev = self._evidence(
            build_recall_candidates(memory, {}), rendered=("Orion",), rendered_positions=(1,)
        )
        assert [i.admitted for i in ev.recall.items] == [False, True]

    def test_omitted_positions_keep_the_first_come_match(self) -> None:
        """What a caller that omits the positions gets: candidates in order take the slots."""
        memory = [_entity("Orion", "d"), _entity("Orion", "d")]
        ev = self._evidence(build_recall_candidates(memory, {}), rendered=("Orion",))
        assert [i.admitted for i in ev.recall.items] == [True, False]

    def test_a_pre_dropped_candidate_is_not_rendered_even_at_a_listed_position(self) -> None:
        """A producer discard never reached the renderer, whatever index it holds."""
        dropped = RecallCandidateRecord(
            kind=MemoryItemKind.ENTITY,
            identity="Orion",
            pre_drop_reason=DropReason.BUDGET_TRIMMED,
        )
        ev = self._evidence((dropped,), rendered=("Orion",), rendered_positions=(0,))
        assert ev.recall.items[0].admitted is False
        assert ev.recall.items[0].drop_reason is DropReason.BUDGET_TRIMMED

    def test_positions_with_no_memory_tool_result_are_absent_from_final_input(self) -> None:
        """A rendered candidate whose tool result never reached the wire is not admitted."""
        memory = [_entity("Orion", "d")]
        ev = self._evidence(
            build_recall_candidates(memory, {}),
            rendered=("Orion",),
            rendered_positions=(0,),
            memory_result_call_id=None,
        )
        assert ev.recall.items[0].drop_reason is DropReason.ABSENT_FROM_FINAL_INPUT
