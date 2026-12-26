"""Tests for MemoryProtocol definition and adapter."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from personal_agent.events import AccessContext
from personal_agent.memory.proactive_types import ProactiveMemorySuggestions
from personal_agent.memory.protocol import (
    BroadRecallResult,
    EntityResolutionResult,
    Episode,
    MemoryProtocol,
    MemoryRecallQuery,
    MemoryRecallResult,
    MemoryType,
    RecallScope,
)
from personal_agent.memory.protocol_adapter import MemoryServiceAdapter


class TestMemoryTypes:
    """Tests for the MemoryType enum."""

    def test_all_types_defined(self) -> None:
        """All six memory types must be defined with correct values."""
        assert MemoryType.WORKING.value == "working"
        assert MemoryType.EPISODIC.value == "episodic"
        assert MemoryType.SEMANTIC.value == "semantic"
        assert MemoryType.PROCEDURAL.value == "procedural"
        assert MemoryType.PROFILE.value == "profile"
        assert MemoryType.DERIVED.value == "derived"

    def test_exactly_six_types(self) -> None:
        """There must be exactly six memory types."""
        assert len(MemoryType) == 6

    def test_recall_scope(self) -> None:
        """RecallScope must define the expected filter values."""
        assert RecallScope.ALL.value == "all"
        assert RecallScope.EPISODIC.value == "episodic"
        assert RecallScope.SEMANTIC.value == "semantic"

    def test_recall_scope_includes_procedural_and_derived(self) -> None:
        """RecallScope must include procedural and derived filters."""
        assert RecallScope.PROCEDURAL.value == "procedural"
        assert RecallScope.DERIVED.value == "derived"


class TestEpisode:
    """Tests for the Episode frozen dataclass."""

    def test_construction(self) -> None:
        """Episode should construct correctly with all required fields."""
        from datetime import datetime, timezone

        ep = Episode(
            turn_id="turn-123",
            session_id="session-456",
            timestamp=datetime.now(tz=timezone.utc),
            user_message="Hello",
            assistant_response="Hi there",
            tools_used=[],
            entities=["greeting"],
        )
        assert ep.turn_id == "turn-123"
        assert ep.session_id == "session-456"

    def test_optional_assistant_response(self) -> None:
        """Episode should accept None for assistant_response."""
        from datetime import datetime, timezone

        ep = Episode(
            turn_id="turn-789",
            session_id="session-000",
            timestamp=datetime.now(tz=timezone.utc),
            user_message="Hello",
            assistant_response=None,
        )
        assert ep.assistant_response is None

    def test_default_tools_and_entities(self) -> None:
        """tools_used and entities should default to empty lists."""
        from datetime import datetime, timezone

        ep = Episode(
            turn_id="turn-abc",
            session_id="session-def",
            timestamp=datetime.now(tz=timezone.utc),
            user_message="Test",
            assistant_response="Response",
        )
        assert ep.tools_used == []
        assert ep.entities == []

    def test_frozen(self) -> None:
        """Episode should be immutable (frozen dataclass)."""
        from datetime import datetime, timezone

        ep = Episode(
            turn_id="turn-freeze",
            session_id="session-freeze",
            timestamp=datetime.now(tz=timezone.utc),
            user_message="Test",
            assistant_response="Response",
        )
        with pytest.raises(AttributeError):
            ep.turn_id = "modified"  # type: ignore[misc]


class TestMemoryRecallQuery:
    """Tests for the MemoryRecallQuery frozen dataclass."""

    def test_defaults(self) -> None:
        """MemoryRecallQuery should have sensible defaults."""
        query = MemoryRecallQuery()
        assert query.entity_names == []
        assert query.entity_types == []
        assert query.memory_types == [RecallScope.ALL]
        assert query.recency_days == 30
        assert query.limit == 10
        assert query.query_text is None

    def test_custom_construction(self) -> None:
        """MemoryRecallQuery should accept custom values."""
        query = MemoryRecallQuery(
            entity_names=["Alice"],
            entity_types=["Person"],
            memory_types=[RecallScope.EPISODIC, RecallScope.SEMANTIC],
            recency_days=7,
            limit=5,
            query_text="recent conversations",
        )
        assert query.entity_names == ["Alice"]
        assert query.limit == 5
        assert len(query.memory_types) == 2

    def test_frozen(self) -> None:
        """MemoryRecallQuery should be immutable."""
        query = MemoryRecallQuery()
        with pytest.raises(AttributeError):
            query.limit = 99  # type: ignore[misc]


class TestMemoryRecallResult:
    """Tests for the MemoryRecallResult frozen dataclass."""

    def test_defaults(self) -> None:
        """MemoryRecallResult should default to empty collections."""
        result = MemoryRecallResult(episodes=[], entities=[])
        assert result.episodes == []
        assert result.entities == []
        assert result.relevance_scores == {}

    def test_frozen(self) -> None:
        """MemoryRecallResult should be immutable."""
        result = MemoryRecallResult(episodes=[], entities=[])
        with pytest.raises(AttributeError):
            result.episodes = []  # type: ignore[misc]


class TestBroadRecallResult:
    """Tests for the BroadRecallResult frozen dataclass."""

    def test_construction(self) -> None:
        """BroadRecallResult should construct with all fields."""
        result = BroadRecallResult(
            entities_by_type={"Person": [{"name": "Alice"}]},
            recent_sessions=[{"id": "s1"}],
            total_entity_count=42,
        )
        assert result.total_entity_count == 42
        assert "Person" in result.entities_by_type
        assert len(result.recent_sessions) == 1

    def test_frozen(self) -> None:
        """BroadRecallResult should be immutable."""
        result = BroadRecallResult(
            entities_by_type={},
            recent_sessions=[],
            total_entity_count=0,
        )
        with pytest.raises(AttributeError):
            result.total_entity_count = 99  # type: ignore[misc]


class TestProtocolIsRuntimeCheckable:
    """Tests for the MemoryProtocol runtime-checkable property."""

    def test_protocol_is_runtime_checkable(self) -> None:
        """Verify MemoryProtocol can be used with isinstance checks.

        If @runtime_checkable were removed, isinstance() would raise TypeError.
        """
        # This would raise TypeError if @runtime_checkable were absent
        assert isinstance(object(), MemoryProtocol) is False

    def test_non_implementing_class_fails_isinstance(self) -> None:
        """A class without the protocol methods should not pass isinstance."""

        class NotAMemory:
            pass

        assert not isinstance(NotAMemory(), MemoryProtocol)

    def test_implementing_class_passes_isinstance(self) -> None:
        """A class implementing all protocol methods should pass isinstance."""

        class FakeMemory:
            async def recall(self, query: MemoryRecallQuery, trace_id: str) -> MemoryRecallResult:
                return MemoryRecallResult(episodes=[], entities=[])

            async def recall_broad(
                self,
                entity_types: list[str] | None,
                recency_days: int,
                limit: int,
                trace_id: str,
                query_text: str | None = None,
            ) -> BroadRecallResult:
                return BroadRecallResult(
                    entities_by_type={}, recent_sessions=[], total_entity_count=0
                )

            async def store_episode(self, episode: Episode, trace_id: str) -> str:
                return "ep-1"

            async def promote(
                self,
                entity_name: str,
                confidence: float,
                source_turn_ids: list[str],
                trace_id: str,
            ) -> bool:
                return True

            async def is_connected(self) -> bool:
                return True

            async def suggest_relevant(
                self,
                user_message: str,
                session_entity_names: list[str],
                session_topic_hint: str | None,
                current_session_id: str,
                trace_id: str,
                mentioned_entity_names: list[str] | None = None,
            ) -> ProactiveMemorySuggestions:
                return ProactiveMemorySuggestions(candidates=[])

            async def resolve_message_entities(
                self,
                message: str,
                trace_id: str,
            ) -> EntityResolutionResult:
                return EntityResolutionResult(names=[])

            async def get_current_stances(
                self,
                targets: list[str],
                trace_id: str,
                authenticated: bool = False,
            ) -> list[dict[str, object]]:
                return []

        assert isinstance(FakeMemory(), MemoryProtocol)


_PROTO_USER = uuid.UUID("00000000-0000-0000-0000-00000000ad26")


class TestMemoryServiceAdapter:
    """Verify adapter satisfies MemoryProtocol."""

    def test_adapter_satisfies_protocol(self) -> None:
        """Verify adapter passes isinstance check for MemoryProtocol."""
        mock_service = MagicMock()
        adapter = MemoryServiceAdapter(service=mock_service)
        assert isinstance(adapter, MemoryProtocol)

    @pytest.mark.asyncio
    async def test_recall_delegates_to_query_memory(self) -> None:
        """Verify recall() converts types and delegates to service."""
        mock_service = MagicMock()
        mock_service.query_memory = AsyncMock(
            return_value=MagicMock(
                conversations=[],
                entities=[],
                relevance_scores={},
            )
        )
        adapter = MemoryServiceAdapter(service=mock_service)
        query = MemoryRecallQuery(entity_names=["Neo4j"], limit=5)

        result = await adapter.recall(query, trace_id="test-trace")

        assert isinstance(result, MemoryRecallResult)
        mock_service.query_memory.assert_called_once()

    @pytest.mark.asyncio
    async def test_recall_broad_delegates(self) -> None:
        """Verify recall_broad() delegates to query_memory_broad."""
        mock_service = MagicMock()
        mock_service.query_memory_broad = AsyncMock(
            return_value={
                "entities": [
                    {"name": "Alice", "type": "Person", "mentions": 3},
                    {"name": "Neo4j", "type": "Technology", "mentions": 5},
                ],
                "sessions": [{"session_id": "s1"}],
                "turns_summary": [],
            }
        )
        adapter = MemoryServiceAdapter(service=mock_service)

        result = await adapter.recall_broad(
            entity_types=None, recency_days=90, limit=20, trace_id="test"
        )

        assert isinstance(result, BroadRecallResult)
        assert "Person" in result.entities_by_type
        assert "Technology" in result.entities_by_type
        assert len(result.entities_by_type["Person"]) == 1
        assert result.total_entity_count == 2
        assert result.recent_sessions == [{"session_id": "s1"}]
        mock_service.query_memory_broad.assert_called_once_with(
            entity_types=None,
            recency_days=90,
            limit=20,
            access_context=AccessContext.CONTEXT_ASSEMBLY,
            trace_id="test",
            session_id=None,
            user_id=None,
            authenticated=False,
            query_text=None,
        )

    @pytest.mark.asyncio
    async def test_recall_broad_forwards_query_text(self) -> None:
        """ADR-0100 FRE-654: recall_broad threads query_text into query_memory_broad."""
        mock_service = MagicMock()
        mock_service.query_memory_broad = AsyncMock(
            return_value={"entities": [], "sessions": [], "turns_summary": []}
        )
        adapter = MemoryServiceAdapter(service=mock_service)

        await adapter.recall_broad(
            entity_types=None,
            recency_days=90,
            limit=20,
            trace_id="test",
            query_text="what have I asked about reranking",
        )

        assert (
            mock_service.query_memory_broad.call_args.kwargs["query_text"]
            == "what have I asked about reranking"
        )

    @pytest.mark.asyncio
    async def test_is_connected_when_driver_exists(self) -> None:
        """Verify is_connected returns True when driver is available."""
        mock_service = MagicMock()
        mock_service.driver = MagicMock()
        adapter = MemoryServiceAdapter(service=mock_service)

        result = await adapter.is_connected()
        assert result is True

    @pytest.mark.asyncio
    async def test_is_connected_when_no_driver(self) -> None:
        """Verify is_connected returns False when no driver."""
        mock_service = MagicMock()
        mock_service.driver = None
        adapter = MemoryServiceAdapter(service=mock_service)

        result = await adapter.is_connected()
        assert result is False

    @pytest.mark.asyncio
    async def test_store_episode_returns_turn_id(self) -> None:
        """Verify store_episode creates a TurnNode and returns the turn_id."""
        from datetime import datetime, timezone

        mock_service = MagicMock()
        mock_service.create_conversation = AsyncMock(return_value=True)
        mock_service.turn_exists = AsyncMock(return_value=False)
        adapter = MemoryServiceAdapter(service=mock_service)
        episode = Episode(
            turn_id="trace-abc",
            session_id="sess-123",
            timestamp=datetime.now(tz=timezone.utc),
            user_message="Hello",
            assistant_response="Hi",
        )

        result = await adapter.store_episode(episode, trace_id="trace-abc")
        assert result == "trace-abc"
        mock_service.create_conversation.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_current_stances_forwards_args_exactly(self) -> None:
        """Verify get_current_stances() forwards targets/authenticated/trace_id unchanged
        (ADR-0126 T1, FRE-1015) -- a thin delegation, not a conversion, so every argument
        must reach query_current_stances exactly as given.
        """
        mock_service = MagicMock()
        mock_service.query_current_stances = AsyncMock(
            return_value=[{"target": "Python", "affect": "prefers over Java", "mastery": None}]
        )
        adapter = MemoryServiceAdapter(service=mock_service)

        result = await adapter.get_current_stances(
            ["Python", "Sorbet"], trace_id="trace-xyz", authenticated=True, user_id=_PROTO_USER
        )

        assert result == [{"target": "Python", "affect": "prefers over Java", "mastery": None}]
        mock_service.query_current_stances.assert_called_once_with(
            ["Python", "Sorbet"], authenticated=True, user_id=_PROTO_USER, trace_id="trace-xyz"
        )


class TestMemoryServiceAdapterSlice2:
    @pytest.mark.asyncio
    async def test_store_episode_creates_turn(self) -> None:
        from datetime import datetime, timezone

        mock_service = MagicMock()
        mock_service.create_conversation = AsyncMock(return_value=True)
        mock_service.turn_exists = AsyncMock(return_value=False)

        adapter = MemoryServiceAdapter(service=mock_service)
        episode = Episode(
            turn_id="turn-real-001",
            session_id="sess-001",
            timestamp=datetime.now(tz=timezone.utc),
            user_message="Tell me about Neo4j",
            assistant_response="Neo4j is a graph database.",
            entities=["Neo4j"],
        )
        result = await adapter.store_episode(episode, trace_id="t")
        assert result == "turn-real-001"
        mock_service.create_conversation.assert_called_once()

    @pytest.mark.asyncio
    async def test_promote_delegates_to_service(self) -> None:
        mock_service = MagicMock()
        mock_service.promote_entity = AsyncMock(return_value=True)

        adapter = MemoryServiceAdapter(service=mock_service)
        result = await adapter.promote(
            entity_name="Neo4j",
            confidence=0.85,
            source_turn_ids=["t1"],
            trace_id="t",
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_resolve_message_entities_delegates_to_service(self) -> None:
        """FRE-1041: the adapter forwards the message and identity to the resolver."""
        mock_service = MagicMock()
        mock_service.resolve_message_entity_names = AsyncMock(return_value=["Melon"])

        adapter = MemoryServiceAdapter(service=mock_service)
        user_id = uuid4()
        result = await adapter.resolve_message_entities(
            "I would like to make a melon/canteloupe ice cream",
            trace_id="t",
            user_id=user_id,
            authenticated=True,
        )

        assert result == EntityResolutionResult(names=["Melon"])
        mock_service.resolve_message_entity_names.assert_awaited_once_with(
            "I would like to make a melon/canteloupe ice cream",
            trace_id="t",
            user_id=user_id,
            authenticated=True,
        )

    @pytest.mark.asyncio
    async def test_resolve_message_entities_reports_failure(self) -> None:
        """A resolver failure degrades recall rather than failing the turn, but is named
        rather than read as "the graph names nothing here" (ADR-0148 D1, FRE-1481).
        """
        mock_service = MagicMock()
        mock_service.resolve_message_entity_names = AsyncMock(side_effect=RuntimeError("down"))

        adapter = MemoryServiceAdapter(service=mock_service)
        result = await adapter.resolve_message_entities("a melon", trace_id="t")

        assert result.names == []
        assert result.failed is True
        assert result.failure_cause == "entity_resolution_failed"
