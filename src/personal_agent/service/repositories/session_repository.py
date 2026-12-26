"""Session storage repository using Postgres."""

import json
from collections.abc import Collection
from datetime import datetime, timezone
from typing import Any, cast
from uuid import UUID

from sqlalchemy import delete, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from personal_agent.config.seshat_effort import EffortLevel, effort_spec
from personal_agent.exceptions import InvalidMessageError
from personal_agent.memory.models import DEFAULT_CONVERSATION_VISIBILITY
from personal_agent.orchestrator.session_history import StoredExchange
from personal_agent.service.models import SessionCreate, SessionModel, SessionUpdate

# ADR-0074 (FRE-376) — every persisted assistant message must carry these
# fields so per-message model attribution survives in Postgres. They live in
# the top-level message dict OR under ``message["metadata"]``; either is fine.
_REQUIRED_ASSISTANT_FIELDS: tuple[str, ...] = ("model", "model_role", "model_config_path")

# FRE-1746 — conversation search. ``!`` is the LIKE escape character, so the SQL needs no backslash
# literal (which depends on ``standard_conforming_strings``). Every ``jsonb_array_elements`` input
# is behind a ``CASE jsonb_typeof`` guard because the column holds arbitrary JSON, and ``->>`` would
# stringify an object value. The predicate refers to ``sessions`` and binds ``:pattern``.
_LIKE_ESCAPE = "!"
_MESSAGE_TEXT_MATCH = """
EXISTS (
    SELECT 1
    FROM jsonb_array_elements(
        CASE jsonb_typeof(sessions.messages) WHEN 'array' THEN sessions.messages ELSE '[]'::jsonb END
    ) AS m
    WHERE jsonb_typeof(m) = 'object'
      AND m->>'role' IN ('user', 'assistant')
      AND (
        (jsonb_typeof(m->'content') = 'string' AND m->>'content' ILIKE :pattern ESCAPE '!')
        OR EXISTS (
            SELECT 1
            FROM jsonb_array_elements(
                CASE jsonb_typeof(m->'content') WHEN 'array' THEN m->'content' ELSE '[]'::jsonb END
            ) AS b
            WHERE jsonb_typeof(b) = 'object'
              AND b->>'type' = 'text'
              AND jsonb_typeof(b->'text') = 'string'
              AND b->>'text' ILIKE :pattern ESCAPE '!'
        )
      )
)
"""


def _escape_like(term: str) -> str:
    """Escape ``term`` so ``LIKE`` matches it literally, using ``!`` as the escape character.

    The escape character is replaced first, so the escapes added for ``%`` and ``_`` stay intact.

    Args:
        term: Raw search text.

    Returns:
        The text with ``!``, ``%`` and ``_`` each preceded by ``!``.
    """
    escaped = term.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
    return escaped.replace("%", f"{_LIKE_ESCAPE}%").replace("_", f"{_LIKE_ESCAPE}_")


def _versions_of(raw: Any) -> dict[str, str]:
    """Read the ``short_versions`` column: a dict, or the JSON text of one."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, str) and v}


class SessionRepository:
    """Repository for session CRUD operations.

    All user-facing methods accept an optional user_id parameter. When
    provided the query is scoped to that user and returns None / empty
    on ownership mismatch — the endpoint layer converts this to a 404.
    Internal callers (orchestrator, brainstem) may omit user_id to
    perform unscoped reads.

    Usage:
        async with get_db_session() as db:
            repo = SessionRepository(db)
            session = await repo.create(SessionCreate(channel="CHAT"), user_id=uid)
    """

    def __init__(self, db: AsyncSession) -> None:
        """Initialize repository with database session."""
        self.db = db

    async def create(
        self,
        data: SessionCreate,
        user_id: UUID,
        *,
        primary_model_at_creation: str | None = None,
        model_config_path: str | None = None,
        seshat_effort: EffortLevel | None = None,
    ) -> SessionModel:
        """Create a new session owned by user_id.

        Args:
            data: Session creation parameters.
            user_id: UUID of the authenticated user who owns this session.
            primary_model_at_creation: Identifier of the primary model active
                when the session opened (ADR-0074 / FRE-376). Optional only so
                callers in tests can omit it; production paths should always
                pass the resolved value.
            model_config_path: Resolved YAML config path active when the
                session opened. Same provenance contract.
            seshat_effort: The session's Seshat effort level (ADR-0157 D2). ``None`` takes
                ``data.seshat_effort``, then ``default_level``; the value is always written
                explicitly.

        Returns:
            Created session model.
        """
        now = datetime.now(timezone.utc)
        session = SessionModel(
            user_id=user_id,
            created_at=now,
            last_active_at=now,
            mode=data.mode,
            channel=data.channel,
            metadata_=data.metadata,
            messages=[],
            primary_model_at_creation=primary_model_at_creation,
            model_config_path=model_config_path,
            # ADR-0121 T5 (FRE-920): vestigial — nothing reads this back; the
            # selection store is the source of truth. Column stays NOT NULL.
            execution_profile="local",
            seshat_effort=seshat_effort or data.seshat_effort or effort_spec(None).level,
            visibility=data.visibility or DEFAULT_CONVERSATION_VISIBILITY,
        )
        self.db.add(session)
        await self.db.commit()
        await self.db.refresh(session)
        return session

    async def get(self, session_id: UUID, user_id: UUID | None = None) -> SessionModel | None:
        """Get session by ID, optionally scoped to user_id.

        Args:
            session_id: UUID of session.
            user_id: When provided, returns None if the session is owned
                by a different user (endpoint sees a 404).

        Returns:
            Session model or None if not found / ownership mismatch.
        """
        stmt = select(SessionModel).where(SessionModel.session_id == session_id)
        if user_id is not None:
            stmt = stmt.where(SessionModel.user_id == user_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def set_effort(
        self, session_id: UUID, *, user_id: UUID, seshat_effort: EffortLevel
    ) -> SessionModel | None:
        """Set a session's Seshat effort level, scoped to its owner (ADR-0157 D2).

        Args:
            session_id: UUID of session.
            user_id: The authenticated user. A session owned by another user is not written.
            seshat_effort: The new level.

        Returns:
            The updated session, or ``None`` if not found / ownership mismatch (nothing is
            written then).
        """
        session = await self.get(session_id, user_id=user_id)
        if session is None:
            return None
        await self.db.execute(
            update(SessionModel)
            .where(SessionModel.session_id == session_id, SessionModel.user_id == user_id)
            .values(seshat_effort=seshat_effort)
        )
        await self.db.commit()
        await self.db.refresh(session)
        return session

    async def update(
        self,
        session_id: UUID,
        data: SessionUpdate,
        user_id: UUID | None = None,
    ) -> SessionModel | None:
        """Update session, optionally scoped to user_id.

        Args:
            session_id: UUID of session.
            data: Fields to update (None values are skipped).
            user_id: When provided, the UPDATE is scoped to this owner
                so a wrong owner causes 0 rows touched → returns None.

        Returns:
            Updated session model or None if not found / ownership mismatch.
        """
        update_data = {k: v for k, v in data.model_dump().items() if v is not None}
        if "metadata" in update_data:
            update_data["metadata_"] = update_data.pop("metadata")
        update_data["last_active_at"] = datetime.now(timezone.utc)
        # ADR-0098 D4/D6 (FRE-860) — any write reactivates a previously
        # soft-pruned session; clear the tombstone unconditionally (not just
        # for a messages write) since last_active_at is bumped unconditionally
        # too. Otherwise a non-messages field update (e.g. execution_profile)
        # on a purged session would look freshly active while permanently
        # excluded from future retention re-evaluation (purged_at IS NULL is
        # the scan/prune guard) with messages stuck at '[]'.
        update_data["purged_at"] = None

        stmt = (
            update(SessionModel).where(SessionModel.session_id == session_id).values(**update_data)
        )
        if user_id is not None:
            stmt = stmt.where(SessionModel.user_id == user_id)

        await self.db.execute(stmt)
        await self.db.commit()
        return await self.get(session_id, user_id=user_id)

    async def append_message(
        self, session_id: UUID, message: dict[str, Any]
    ) -> SessionModel | None:
        """Append message to session (internal — no ownership check).

        Args:
            session_id: UUID of session.
            message: Message dict with role, content, etc. Assistant messages
                must additionally carry ``model``, ``model_role`` and
                ``model_config_path`` — either at the top level or under
                ``message["metadata"]`` — per ADR-0074 (FRE-376).

        Returns:
            Updated session model or None if not found.

        Raises:
            InvalidMessageError: If an assistant message is missing any of the
                required per-message attribution fields.
        """
        if message.get("role") == "assistant":
            metadata = message.get("metadata") or {}
            missing = [
                f
                for f in _REQUIRED_ASSISTANT_FIELDS
                if message.get(f) is None and metadata.get(f) is None
            ]
            if missing:
                raise InvalidMessageError(
                    f"assistant message missing required attribution fields: {missing}"
                )

        # FRE-1733: one statement, so two appends cannot lose each other, and a session object that
        # this db session loaded earlier cannot write its old list back. The one-item array keeps
        # the message one element. The CASE covers SQL NULL and a stored JSON null.
        await self.db.execute(
            text(
                "UPDATE sessions "
                "SET messages = CASE jsonb_typeof(messages) WHEN 'array' THEN messages "
                "ELSE '[]'::jsonb END || CAST(:message AS jsonb), "
                # ADR-0098 D4/D6 (FRE-860) — writing messages reactivates a
                # previously soft-pruned session; clear the tombstone.
                "last_active_at = :now, purged_at = NULL "
                "WHERE session_id = :sid"
            ),
            {
                "message": json.dumps([message]),
                "now": datetime.now(timezone.utc),
                "sid": session_id,
            },
        )
        await self.db.commit()
        # A plain select does not overwrite the attributes of an object that is already loaded.
        result = await self.db.execute(
            select(SessionModel)
            .where(SessionModel.session_id == session_id)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def add_tool_exchange(self, session_id: UUID, exchange: StoredExchange) -> None:
        """Store the tool exchange of one turn (FRE-1990).

        One row for each turn. A second write for the same trace changes nothing.

        Args:
            session_id: UUID of the session.
            exchange: The whole pairs of the turn.
        """
        await self.db.execute(
            text(
                "INSERT INTO session_tool_exchanges (session_id, trace_id, messages, tokens) "
                "VALUES (:sid, :trace, CAST(:messages AS jsonb), :tokens) "
                "ON CONFLICT (session_id, trace_id) DO NOTHING"
            ),
            {
                "sid": session_id,
                "trace": exchange.trace_id,
                "messages": json.dumps(list(exchange.messages)),
                "tokens": exchange.tokens,
            },
        )
        await self.db.commit()

    async def list_tool_exchanges(
        self, session_id: UUID, *, with_versions: bool = False
    ) -> list[StoredExchange]:
        """Return the tool exchanges of a session, oldest first (FRE-1990).

        Args:
            session_id: UUID of the session.
            with_versions: Read the short versions too (FRE-1993). ``False`` names no column of
                migration 0059, so the read is the one of before, and a database without the
                migration still answers.

        Returns:
            The stored exchanges. Empty for a session that has none.
        """
        columns = "trace_id, messages, tokens, evicted_calls" + (
            ", short_versions" if with_versions else ""
        )
        rows = await self.db.execute(
            text(
                f"SELECT {columns} FROM session_tool_exchanges "  # noqa: S608 - fixed column list
                "WHERE session_id = :sid ORDER BY created_at, trace_id"
            ),
            {"sid": session_id},
        )
        return [
            StoredExchange(
                trace_id=row.trace_id,
                messages=tuple(row.messages) if isinstance(row.messages, list) else (),
                tokens=row.tokens,
                evicted=frozenset(row.evicted_calls or ()),
                versions=_versions_of(row.short_versions) if with_versions else {},
            )
            for row in rows
        ]

    async def mark_tool_results_evicted(
        self,
        session_id: UUID,
        marks: Collection[tuple[str, str]],
        *,
        keep_versions: Collection[tuple[str, str]] | None = None,
    ) -> None:
        """Mark results that the history limit replaced by stubs (FRE-1990).

        Args:
            session_id: UUID of the session.
            marks: ``(trace_id, call_id)`` of each result. An empty collection changes nothing.
                A mark that is already there stays once.
            keep_versions: ``None`` when the short versions are off (FRE-1993): the statement
                names no column of migration 0059. Otherwise the part of ``marks`` whose load
                showed the short version. The mark of every other result removes its version in
                the same statement, so a version that arrived after the load never replaces a
                line that was sent.
        """
        by_trace: dict[str, list[str]] = {}
        for trace_id, call_id in marks:
            by_trace.setdefault(trace_id, []).append(call_id)
        kept = set(keep_versions or ())
        for trace_id, call_ids in by_trace.items():
            params: dict[str, Any] = {"sid": session_id, "trace": trace_id, "calls": call_ids}
            drop = ""
            if keep_versions is not None:
                drop = ", short_versions = short_versions - CAST(:gone AS text[])"
                params["gone"] = [c for c in call_ids if (trace_id, c) not in kept]
            await self.db.execute(
                text(
                    "UPDATE session_tool_exchanges SET evicted_calls = ARRAY("
                    "SELECT DISTINCT x FROM unnest(evicted_calls || CAST(:calls AS text[])) AS x)"
                    f"{drop} "
                    "WHERE session_id = :sid AND trace_id = :trace"
                ),
                params,
            )
        if by_trace:
            await self.db.commit()

    async def add_short_version(
        self, session_id: UUID, trace_id: str, call_id: str, version: str
    ) -> bool:
        """Store the short version of one result, when its form is not fixed yet (FRE-1993).

        The guard is in the statement: the result is not marked as evicted, and it has no version.
        A version never replaces a line that was sent, and it never changes. When a load and this
        write race, the row lock puts one statement after the other, and the guard of this one or
        the removal of the mark settles it.

        Args:
            session_id: UUID of the session.
            trace_id: The trace of the turn that made the call.
            call_id: The stored id of the call.
            version: The text of the version.

        Returns:
            True when the version was stored.
        """
        result = await self.db.execute(
            text(
                "UPDATE session_tool_exchanges SET short_versions = short_versions || "
                "jsonb_build_object(CAST(:call AS text), CAST(:version AS text)) "
                "WHERE session_id = :sid AND trace_id = :trace "
                "AND NOT (CAST(:call AS text) = ANY(evicted_calls)) "
                "AND NOT jsonb_exists(short_versions, CAST(:call AS text))"
            ),
            {"sid": session_id, "trace": trace_id, "call": call_id, "version": version},
        )
        await self.db.commit()
        return bool(cast(CursorResult[Any], result).rowcount)

    async def delete(self, session_id: UUID) -> bool:
        """Delete session (internal — no ownership check).

        Args:
            session_id: UUID of session.

        Returns:
            True if deleted, False if not found.
        """
        result = cast(
            CursorResult[Any],
            await self.db.execute(
                delete(SessionModel).where(SessionModel.session_id == session_id)
            ),
        )
        await self.db.commit()
        return bool(result.rowcount > 0)

    async def prune_expired(self, retention_days: int) -> int:
        """Soft-prune sessions inactive past the retention window (FRE-860 / ADR-0098 D4/D6).

        Clears ``messages`` to ``[]`` and stamps ``purged_at`` for every
        not-yet-purged session whose ``last_active_at`` is older than
        ``retention_days``. ``revealed_tools`` is cleared too: the skill context
        that revealed the tools is gone (ADR-0156 A5.4). So is ``outline`` (FRE-2015): the outline of a
        conversation goes away with its messages. A hard ``DELETE`` is not used: ``artifacts`` and
        ``session_events`` both FK to ``sessions(session_id)`` with no
        cascade. Resuming a pruned session (``append_message`` / ``update``)
        clears ``purged_at`` again.

        Args:
            retention_days: Number of days of inactivity before pruning.

        Returns:
            Number of session rows pruned by this sweep.
        """
        # FRE-1990: the tool exchanges of a session live as long as its messages. One statement:
        # the exchanges of the expired sessions go in the same step that clears their messages.
        result = cast(
            CursorResult[Any],
            await self.db.execute(
                text(
                    "WITH expired AS ("
                    "SELECT session_id FROM sessions WHERE purged_at IS NULL "
                    "AND last_active_at < NOW() - make_interval(days => :days)), "
                    "gone AS (DELETE FROM session_tool_exchanges "
                    "WHERE session_id IN (SELECT session_id FROM expired)) "
                    "UPDATE sessions "
                    "SET messages = '[]'::jsonb, revealed_tools = '{}', outline = NULL, purged_at = NOW() "
                    "WHERE session_id IN (SELECT session_id FROM expired)"
                ),
                {"days": retention_days},
            ),
        )
        await self.db.commit()
        return int(result.rowcount)

    async def list_recent(self, limit: int = 50, user_id: UUID | None = None) -> list[SessionModel]:
        """List recent sessions, optionally scoped to user_id.

        Args:
            limit: Maximum number to return.
            user_id: When provided, returns only sessions owned by this user.

        Returns:
            List of sessions ordered by last_active_at DESC.
        """
        stmt = select(SessionModel).order_by(SessionModel.last_active_at.desc()).limit(limit)
        if user_id is not None:
            stmt = stmt.where(SessionModel.user_id == user_id)
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def search(self, query: str, limit: int, *, user_id: UUID) -> list[SessionModel]:
        """Find a user's sessions whose user or assistant message text contains ``query``.

        The match is a case-insensitive substring match over the text of ``user`` and
        ``assistant`` messages (FRE-1746). For block content it reads only ``text`` blocks, as
        ``get_text_content`` does. Role names, attribution fields and non-text blocks never match.
        A session whose messages the retention sweep cleared has no text and never matches.

        Args:
            query: The text to find. ``%``, ``_`` and the escape character match literally.
            limit: Maximum number to return.
            user_id: Owner of the sessions. Required: there is no unscoped search.

        Returns:
            Matching sessions ordered by last_active_at DESC.
        """
        if "\x00" in query:
            # Postgres text cannot hold a NUL, and JSONB rejects one in stored text: no match,
            # and the bound parameter would raise.
            return []
        pattern = f"%{_escape_like(query)}%"
        has_match = text(_MESSAGE_TEXT_MATCH).bindparams(pattern=pattern)
        stmt = (
            select(SessionModel)
            .where(SessionModel.user_id == user_id, has_match)
            .order_by(SessionModel.last_active_at.desc())
            .limit(limit)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Revealed skill-provided tools (ADR-0156 A5.4, FRE-1595). Only the server
    # writes the record: SessionUpdate has no field for it, so the PATCH
    # endpoint cannot set or clear it. Both methods filter on session_id AND
    # user_id, as the other user-facing session queries do.
    # ------------------------------------------------------------------

    async def add_revealed_tools(
        self, session_id: UUID, user_id: UUID, names: Collection[str]
    ) -> int:
        """Add tool names to a session's revealed set, as a set union in one ``UPDATE``.

        Under READ COMMITTED a concurrent ``UPDATE`` of the same row waits for the
        row lock and re-evaluates the union on the new row, so two concurrent
        reveals both persist.

        Args:
            session_id: UUID of the session.
            user_id: UUID of the session's owner.
            names: The tool names to add.

        Returns:
            Number of rows updated: 0 when no session of that owner exists.
        """
        stmt = text(
            "UPDATE sessions SET revealed_tools = ARRAY("
            "SELECT DISTINCT n FROM unnest(revealed_tools || CAST(:names AS TEXT[])) AS n "
            "ORDER BY n) "
            "WHERE session_id = :sid AND user_id = :uid"
        )
        result = cast(
            CursorResult[Any],
            await self.db.execute(
                stmt, {"names": sorted(set(names)), "sid": session_id, "uid": user_id}
            ),
        )
        await self.db.commit()
        return int(result.rowcount)

    async def load_revealed_tools(self, session_id: UUID, user_id: UUID) -> frozenset[str]:
        """Read a session's revealed tool names.

        Args:
            session_id: UUID of the session.
            user_id: UUID of the session's owner.

        Returns:
            The revealed names; empty when no session of that owner exists.
        """
        stmt = select(SessionModel.revealed_tools).where(
            SessionModel.session_id == session_id, SessionModel.user_id == user_id
        )
        names = (await self.db.execute(stmt)).scalar_one_or_none()
        return frozenset(names or ())

    # ------------------------------------------------------------------
    # Pending-state persistence — cloud-attachment confirmation (FRE-749 /
    # ADR-0101 §8b) and document-page-budget continuation (ADR-0102 §4 /
    # FRE-685). Both are durable, cross-request records carried in the
    # ``sessions.metadata`` JSONB column, each under its own key so the two
    # pending states never collide or clobber each other. Key-level JSONB SQL
    # (``jsonb_set`` / key deletion / ``->``) is used rather than a
    # whole-dict read-modify-write so a concurrent writer to a *different*
    # metadata key (e.g. the PATCH ``/sessions/{id}`` settings path) is not
    # clobbered. TTL is a business concern applied by the caller — the
    # repository stores/returns the raw JSON. ``key`` below is always one of
    # the two literal constants below, never user input, so building it into
    # the SQL text (rather than a bind param, which ``jsonb_set``'s path
    # argument doesn't accept) carries no injection risk.
    # ------------------------------------------------------------------

    _PENDING_CLOUD_CONFIRMATION_KEY = "pending_cloud_confirmation"
    _PENDING_DOCUMENT_CONTINUATION_KEY = "pending_document_continuation"

    async def _save_pending(self, session_id: UUID, key: str, pending: dict[str, Any]) -> int:
        """Durably store a pending-state payload under ``key`` for a session.

        Args:
            session_id: UUID of the session to annotate.
            key: The ``sessions.metadata`` JSONB key to write under.
            pending: JSON-serializable pending-state payload.

        Returns:
            Number of rows updated (0 when the session row does not exist —
            the caller surfaces this as telemetry).
        """
        stmt = text(
            "UPDATE sessions "
            f"SET metadata = jsonb_set(COALESCE(metadata, '{{}}'::jsonb), "
            f"'{{{key}}}', CAST(:payload AS jsonb)), "
            "last_active_at = now() "
            "WHERE session_id = :sid"
        )
        result = cast(
            CursorResult[Any],
            await self.db.execute(stmt, {"payload": json.dumps(pending), "sid": str(session_id)}),
        )
        await self.db.commit()
        return int(result.rowcount)

    async def _load_pending(self, session_id: UUID, key: str) -> dict[str, Any] | None:
        """Load the raw pending-state payload under ``key`` for a session.

        TTL is NOT applied here — the caller decides expiry so the repository
        stays free of business policy.

        Args:
            session_id: UUID of the session to read.
            key: The ``sessions.metadata`` JSONB key to read.

        Returns:
            The stored payload dict, or None when absent / no such session.
        """
        stmt = text(f"SELECT metadata -> '{key}' AS pending FROM sessions WHERE session_id = :sid")
        row = (await self.db.execute(stmt, {"sid": str(session_id)})).first()
        if row is None:
            return None
        pending = row[0]
        if pending is None:
            return None
        # The JSONB `->` result may arrive already decoded (dict) or as a JSON
        # string depending on the driver's codec; normalize to a dict.
        if isinstance(pending, str):
            pending = json.loads(pending)
        return cast("dict[str, Any]", pending)

    async def _clear_pending(self, session_id: UUID, key: str) -> None:
        """Remove the pending-state key ``key`` for a session.

        A no-op when the session row or key is absent.

        Args:
            session_id: UUID of the session to clear.
            key: The ``sessions.metadata`` JSONB key to delete.
        """
        stmt = text(
            f"UPDATE sessions SET metadata = metadata - '{key}', last_active_at = now() "
            "WHERE session_id = :sid"
        )
        await self.db.execute(stmt, {"sid": str(session_id)})
        await self.db.commit()

    async def save_pending_confirmation(self, session_id: UUID, pending: dict[str, Any]) -> int:
        """Durably store pending cloud-attachment confirmation for a session."""
        return await self._save_pending(session_id, self._PENDING_CLOUD_CONFIRMATION_KEY, pending)

    async def load_pending_confirmation(self, session_id: UUID) -> dict[str, Any] | None:
        """Load the raw pending cloud-attachment confirmation for a session."""
        return await self._load_pending(session_id, self._PENDING_CLOUD_CONFIRMATION_KEY)

    async def clear_pending_confirmation(self, session_id: UUID) -> None:
        """Remove the pending cloud-attachment confirmation key for a session."""
        await self._clear_pending(session_id, self._PENDING_CLOUD_CONFIRMATION_KEY)

    async def save_pending_document_continuation(
        self, session_id: UUID, pending: dict[str, Any]
    ) -> int:
        """Durably store pending document-continuation offer(s) for a session."""
        return await self._save_pending(
            session_id, self._PENDING_DOCUMENT_CONTINUATION_KEY, pending
        )

    async def load_pending_document_continuation(self, session_id: UUID) -> dict[str, Any] | None:
        """Load the raw pending document-continuation offer(s) for a session."""
        return await self._load_pending(session_id, self._PENDING_DOCUMENT_CONTINUATION_KEY)

    async def clear_pending_document_continuation(self, session_id: UUID) -> None:
        """Remove the pending document-continuation key for a session."""
        await self._clear_pending(session_id, self._PENDING_DOCUMENT_CONTINUATION_KEY)
