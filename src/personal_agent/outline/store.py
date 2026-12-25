"""Postgres store of the living outline (FRE-2004, migration 0063).

Every statement reaches an outline through its user: the owner for a change, the owner or the group
(``visibility = 'group'``) for a read. There is no row-level security on these tables, as on the other
session tables. A change locks the outline row (``FOR UPDATE``), so two calls on one outline run one
after the other, the version check is exact and the entry numbers have no gap race.

The rules are in :mod:`personal_agent.outline.engine`. This module loads the entries, runs the rules,
writes the result and the change log in one transaction. A refused operation writes nothing.

Log lines carry counts and ids, never the text of an entry.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from personal_agent.outline.engine import Applied, OutlineState, Refused, apply_op
from personal_agent.outline.model import (
    MAX_OUTLINE_TITLE_CHARS,
    MAX_OUTLINES,
    Author,
    Entry,
    Op,
    OpInvalid,
    Visibility,
    clean_text,
    now,
)
from personal_agent.service.database import AsyncSessionLocal
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

Access = Literal["owner", "group"]

_ENTRY_COLUMNS = (
    "id, outline_id, n, kind, section, position, title, text, when_text, when_from, when_to, "
    "people, places, certainty, state, links, version, created_at, updated_at"
)


_ENTRY_COLUMNS_E = ", ".join(f"e.{c.strip()}" for c in _ENTRY_COLUMNS.split(","))


class OutlineError(Exception):
    """A request on an outline that the store refuses.

    Attributes:
        code: ``not_found``, ``exists``, ``too_many_outlines``, ``invalid``, ``later_change`` or
            ``nothing_to_undo``.
        message: What to do next.
    """

    def __init__(self, code: str, message: str) -> None:
        """Build the error.

        Args:
            code: The stable word.
            message: What to do next.
        """
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class OutlineRow:
    """One outline.

    Attributes:
        id: The row id.
        user_id: The owner.
        title: The title.
        visibility: ``private`` or ``group``.
        next_num: The number of the next new entry.
        created_at: When it was made.
        updated_at: When it changed last.
        access: ``owner`` for the owner, ``group`` for another user who reads a group outline.
    """

    id: UUID
    user_id: UUID
    title: str
    visibility: Visibility
    next_num: int
    created_at: datetime
    updated_at: datetime
    access: Access = "owner"

    def as_json(self) -> dict[str, Any]:
        """Return the outline for the API.

        Returns:
            A JSON-ready dict, without the owner's id.
        """
        return {
            "id": str(self.id),
            "title": self.title,
            "visibility": self.visibility,
            "mine": self.access == "owner",
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True)
class OutlineSummary:
    """An outline with its counts, for a list.

    Attributes:
        outline: The outline.
        entries: The active entries.
        open_questions: The open questions.
        open_contradictions: The open contradictions.
    """

    outline: OutlineRow
    entries: int
    open_questions: int
    open_contradictions: int

    def as_json(self) -> dict[str, Any]:
        """Return the summary for the API and the tool.

        Returns:
            A JSON-ready dict.
        """
        return {
            **self.outline.as_json(),
            "entries": self.entries,
            "open_questions": self.open_questions,
            "open_contradictions": self.open_contradictions,
        }


@dataclass(frozen=True)
class OpResult:
    """The outcome of one operation of a call.

    Attributes:
        index: The place of the operation in the call.
        op: The operation name, or ``""`` when it was too malformed to read.
        applied: The result of the rules when the operation was applied.
        code: The refusal code when it was not.
        message: What to do next when it was refused.
        current: The entry as it is now, when the refusal is about one entry.
    """

    index: int
    op: str
    applied: Applied | None = None
    code: str = ""
    message: str = ""
    current: Entry | None = None

    def as_json(self) -> dict[str, Any]:
        """Return the result for the model.

        Returns:
            A JSON-ready dict. An applied operation carries its number, its new version and one
            line. A refused one carries the code, what to do and the current entry when there is one.
        """
        if self.applied is not None:
            after = self.applied.after
            result: dict[str, Any] = {
                "i": self.index,
                "op": self.op,
                "ok": True,
                "n": after.n,
                "v": after.version,
                "changed": list(self.applied.changed),
                "line": self.applied.line,
            }
            if self.applied.companions:
                result["also"] = [c.after.n for c in self.applied.companions]
            if self.applied.notes:
                result["notes"] = list(self.applied.notes)
            return result
        result = {
            "i": self.index,
            "op": self.op,
            "ok": False,
            "code": self.code,
            "message": self.message,
        }
        if self.current is not None:
            result["current"] = self.current.full_view()
        return result


@dataclass(frozen=True)
class ChangeRecord:
    """One row of ``outline_changes``.

    Attributes:
        id: The change id.
        seq: The order of all changes.
        entry_n: The number of the entry.
        op: The operation name, or ``undo``.
        old_value: The complete value before (``None`` for a new entry).
        new_value: The complete value after.
        old_version: The version before.
        new_version: The version after.
        changed_by: ``owner`` or ``assistant``.
        session_id: The conversation, or ``None`` (not known, or the conversation was deleted).
        trace_id: The turn.
        reason: The one line that the author gave.
        undoes: The change that this one reverses.
        created_at: When it was made.
    """

    id: UUID
    seq: int
    entry_n: int
    op: str
    old_value: dict[str, Any] | None
    new_value: dict[str, Any]
    old_version: int | None
    new_version: int
    changed_by: Author
    session_id: UUID | None
    trace_id: str | None
    reason: str
    undoes: UUID | None
    created_at: datetime

    def as_json(self) -> dict[str, Any]:
        """Return the change for the API and the export.

        Returns:
            A JSON-ready dict.
        """
        return {
            "id": str(self.id),
            "n": self.entry_n,
            "op": self.op,
            "old": self.old_value,
            "new": self.new_value,
            "old_version": self.old_version,
            "new_version": self.new_version,
            "by": self.changed_by,
            "session_id": str(self.session_id) if self.session_id else None,
            "trace_id": self.trace_id,
            "reason": self.reason,
            "undoes": str(self.undoes) if self.undoes else None,
            "at": self.created_at.isoformat(),
        }


# ── Rows to objects ─────────────────────────────────────────────────────────


def _outline(row: Row[Any], uid: UUID) -> OutlineRow:
    data = row._mapping
    return OutlineRow(
        id=data["id"],
        user_id=data["user_id"],
        title=data["title"],
        visibility=data["visibility"],
        next_num=int(data["next_num"]),
        created_at=data["created_at"],
        updated_at=data["updated_at"],
        access="owner" if data["user_id"] == uid else "group",
    )


def _entry(row: Row[Any]) -> Entry:
    data = row._mapping
    return Entry(
        id=data["id"],
        outline_id=data["outline_id"],
        n=int(data["n"]),
        kind=data["kind"],
        section=data["section"],
        position=float(data["position"]),
        title=data["title"],
        text=data["text"],
        when_text=data["when_text"],
        when_from=data["when_from"],
        when_to=data["when_to"],
        people=tuple(data["people"]),
        places=tuple(data["places"]),
        certainty=data["certainty"],
        state=data["state"],
        links=tuple(int(x) for x in data["links"]),
        version=int(data["version"]),
        created_at=data["created_at"],
        updated_at=data["updated_at"],
    )


def _json(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    loaded: dict[str, Any] = json.loads(value) if isinstance(value, str) else value  # type: ignore[assignment]
    return dict(loaded)


def _change(row: Row[Any]) -> ChangeRecord:
    data = row._mapping
    return ChangeRecord(
        id=data["id"],
        seq=int(data["seq"]),
        entry_n=int(data["entry_n"]),
        op=data["op"],
        old_value=_json(data["old_value"]),
        new_value=_json(data["new_value"]) or {},
        old_version=data["old_version"],
        new_version=int(data["new_version"]),
        changed_by=data["changed_by"],
        session_id=data["session_id"],
        trace_id=data["trace_id"],
        reason=data["reason"],
        undoes=data["undoes"],
        created_at=data["created_at"],
    )


# ── Outlines ────────────────────────────────────────────────────────────────

_OUTLINE_COLUMNS = "id, user_id, title, visibility, next_num, created_at, updated_at"


async def list_outlines(user_id: UUID) -> list[OutlineSummary]:
    """List the outlines that the user may read: their own and the group outlines of others.

    Args:
        user_id: The caller.

    Returns:
        The summaries, own outlines first, then by title.
    """
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    "SELECT o.id, o.user_id, o.title, o.visibility, o.next_num, o.created_at, "
                    "o.updated_at, "
                    "count(*) FILTER (WHERE e.kind = 'entry' AND e.state = 'active') AS entries, "
                    "count(*) FILTER (WHERE e.kind = 'question' AND e.state = 'active') AS questions, "
                    "count(*) FILTER (WHERE e.kind = 'contradiction' AND e.state = 'active') "
                    "AS contradictions "
                    "FROM outlines o LEFT JOIN outline_entries e ON e.outline_id = o.id "
                    "WHERE o.user_id = :uid OR o.visibility = 'group' "
                    "GROUP BY o.id ORDER BY (o.user_id = :uid) DESC, lower(o.title)"
                ),
                {"uid": user_id},
            )
        ).all()
    return [
        OutlineSummary(
            _outline(r, user_id),
            int(r._mapping["entries"]),
            int(r._mapping["questions"]),
            int(r._mapping["contradictions"]),
        )
        for r in rows
    ]


async def get_outline(user_id: UUID, outline_id: UUID, *, write: bool = False) -> OutlineRow | None:
    """Return an outline that the user may read, or change when ``write`` is true.

    Args:
        user_id: The caller.
        outline_id: The outline.
        write: True when the caller needs to change it: only the owner may.

    Returns:
        The outline, or ``None`` when there is none or the caller has no access. The two cases look alike.
    """
    clause = "user_id = :uid" if write else "(user_id = :uid OR visibility = 'group')"
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(f"SELECT {_OUTLINE_COLUMNS} FROM outlines WHERE id = :oid AND {clause}"),  # noqa: S608
                {"oid": outline_id, "uid": user_id},
            )
        ).first()
    return _outline(row, user_id) if row is not None else None


async def create_outline(
    user_id: UUID, title: str, visibility: Visibility = "private"
) -> OutlineRow:
    """Make an outline.

    Args:
        user_id: The owner.
        title: The title. It is unique for the owner, case aside.
        visibility: ``private`` (the default) or ``group``.

    Returns:
        The new outline.

    Raises:
        OutlineError: ``invalid`` for a bad title, ``exists`` when the owner has this title,
            ``too_many_outlines`` at the limit.
    """
    try:
        clean = clean_text(title, "title", MAX_OUTLINE_TITLE_CHARS, required=True)
    except OpInvalid as exc:
        raise OutlineError("invalid", str(exc)) from exc
    async with AsyncSessionLocal() as db, db.begin():
        return await _create(db, user_id, clean, visibility)


async def _create(
    db: AsyncSession, user_id: UUID, title: str, visibility: Visibility
) -> OutlineRow:
    count = (
        await db.execute(
            text("SELECT count(*) FROM outlines WHERE user_id = :uid"), {"uid": user_id}
        )
    ).scalar_one()
    if count >= MAX_OUTLINES:
        raise OutlineError("too_many_outlines", f"You have {MAX_OUTLINES} outlines, the limit.")
    taken = (
        await db.execute(
            text("SELECT 1 FROM outlines WHERE user_id = :uid AND lower(title) = lower(:t)"),
            {"uid": user_id, "t": title},
        )
    ).first()
    if taken is not None:
        raise OutlineError("exists", "You already have an outline with this title.")
    row = (
        await db.execute(
            text(
                "INSERT INTO outlines (user_id, title, visibility) VALUES (:uid, :t, :vis) "
                f"RETURNING {_OUTLINE_COLUMNS}"  # noqa: S608
            ),
            {"uid": user_id, "t": title, "vis": visibility},
        )
    ).one()
    log.info("outline_created", outline_id=str(row._mapping["id"]))
    return _outline(row, user_id)


async def update_outline(
    user_id: UUID, outline_id: UUID, *, title: str | None, visibility: Visibility | None
) -> OutlineRow:
    """Change the title or the visibility of an outline. Only the owner may.

    Args:
        user_id: The caller.
        outline_id: The outline.
        title: The new title, or ``None`` to keep it.
        visibility: The new visibility, or ``None`` to keep it.

    Returns:
        The outline after the change.

    Raises:
        OutlineError: ``not_found`` when the caller does not own it, ``invalid`` or ``exists`` for a bad title.
    """
    clean: str | None = None
    if title is not None:
        try:
            clean = clean_text(title, "title", MAX_OUTLINE_TITLE_CHARS, required=True)
        except OpInvalid as exc:
            raise OutlineError("invalid", str(exc)) from exc
    async with AsyncSessionLocal() as db, db.begin():
        current = (
            await db.execute(
                text(
                    f"SELECT {_OUTLINE_COLUMNS} FROM outlines WHERE id = :oid AND user_id = :uid "  # noqa: S608
                    "FOR UPDATE"
                ),
                {"oid": outline_id, "uid": user_id},
            )
        ).first()
        if current is None:
            raise OutlineError("not_found", "There is no such outline.")
        if clean is not None and clean.lower() != current._mapping["title"].lower():
            taken = (
                await db.execute(
                    text(
                        "SELECT 1 FROM outlines WHERE user_id = :uid AND lower(title) = lower(:t)"
                    ),
                    {"uid": user_id, "t": clean},
                )
            ).first()
            if taken is not None:
                raise OutlineError("exists", "You already have an outline with this title.")
        row = (
            await db.execute(
                text(
                    "UPDATE outlines SET title = COALESCE(:t, title), "
                    "visibility = COALESCE(:vis, visibility), updated_at = NOW() "
                    f"WHERE id = :oid AND user_id = :uid RETURNING {_OUTLINE_COLUMNS}"  # noqa: S608
                ),
                {"t": clean, "vis": visibility, "oid": outline_id, "uid": user_id},
            )
        ).one()
    log.info("outline_updated", outline_id=str(outline_id))
    return _outline(row, user_id)


async def find_own(user_id: UUID, ref: str | None) -> tuple[OutlineRow | None, list[OutlineRow]]:
    """Find one of the user's own outlines by id or title.

    Args:
        user_id: The owner.
        ref: An outline id, an exact title (case aside), or ``None`` for "the only one".

    Returns:
        ``(outline, all_own)``. ``outline`` is ``None`` when ``ref`` names none, or when ``ref`` is
        ``None`` and the user has no outline or several.
    """
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    f"SELECT {_OUTLINE_COLUMNS} FROM outlines WHERE user_id = :uid "  # noqa: S608
                    "ORDER BY lower(title)"
                ),
                {"uid": user_id},
            )
        ).all()
    own = [_outline(r, user_id) for r in rows]
    if ref is None:
        return (own[0] if len(own) == 1 else None), own
    wanted = ref.strip().lower()
    for outline in own:
        if str(outline.id) == wanted or outline.title.lower() == wanted:
            return outline, own
    return None, own


# ── Entries ─────────────────────────────────────────────────────────────────


async def load_entries(user_id: UUID, outline_id: UUID) -> list[Entry] | None:
    """Load every entry of an outline that the user may read.

    Args:
        user_id: The caller.
        outline_id: The outline.

    Returns:
        The entries in every state, ordered by number; ``None`` when the caller has no access.
    """
    async with AsyncSessionLocal() as db:
        allowed = (
            await db.execute(
                text(
                    "SELECT 1 FROM outlines WHERE id = :oid "
                    "AND (user_id = :uid OR visibility = 'group')"
                ),
                {"oid": outline_id, "uid": user_id},
            )
        ).first()
        if allowed is None:
            return None
        return await _load(db, outline_id)


async def _load(db: AsyncSession, outline_id: UUID) -> list[Entry]:
    rows = (
        await db.execute(
            text(
                f"SELECT {_ENTRY_COLUMNS} FROM outline_entries WHERE outline_id = :oid ORDER BY n"  # noqa: S608
            ),
            {"oid": outline_id},
        )
    ).all()
    return [_entry(r) for r in rows]


async def search_entries(
    user_id: UUID, outline_id: UUID, words: Sequence[str], *, include_retired: bool, limit: int
) -> list[Entry] | None:
    """Find entries that hold every word, in the title, the text, the time, the people or the places.

    Args:
        user_id: The caller.
        outline_id: The outline.
        words: The words. Each must appear, case aside. At most six are used.
        include_retired: True to search retired and resolved entries too.
        limit: The most entries to return.

    Returns:
        The entries in the order of their number; ``None`` when the caller has no access.
    """
    clauses: list[str] = []
    params: dict[str, Any] = {"oid": outline_id, "uid": user_id, "lim": limit}
    for index, word in enumerate(words[:6]):
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params[f"w{index}"] = f"%{escaped}%"
        clauses.append(
            "(e.title || ' ' || e.text || ' ' || e.when_text || ' ' || e.section || ' ' || "
            f"array_to_string(e.people, ' ') || ' ' || array_to_string(e.places, ' ')) "
            f"ILIKE :w{index} ESCAPE '\\'"
        )
    where = " AND ".join(clauses) or "TRUE"
    state = "" if include_retired else "AND e.state = 'active'"
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    f"SELECT {_ENTRY_COLUMNS_E} "  # noqa: S608
                    "FROM outline_entries e JOIN outlines o ON o.id = e.outline_id "
                    "WHERE e.outline_id = :oid AND (o.user_id = :uid OR o.visibility = 'group') "
                    f"{state} AND {where} ORDER BY e.n LIMIT :lim"
                ),
                params,
            )
        ).all()
        allowed = (
            await db.execute(
                text(
                    "SELECT 1 FROM outlines WHERE id = :oid "
                    "AND (user_id = :uid OR visibility = 'group')"
                ),
                {"oid": outline_id, "uid": user_id},
            )
        ).first()
    if allowed is None:
        return None
    return [_entry(r) for r in rows]


# ── Changes ─────────────────────────────────────────────────────────────────


class ConcurrentChange(RuntimeError):
    """An UPDATE found another version than the one it read. The outline row lock makes it impossible."""


@dataclass(frozen=True)
class CallResult:
    """The outcome of a call of operations.

    Attributes:
        outline: The outline.
        results: One result for each operation, in order.
        created: True when the call made the outline.
    """

    outline: OutlineRow
    results: tuple[OpResult, ...]
    created: bool = False

    @property
    def applied(self) -> int:
        """The number of operations that were applied."""
        return sum(1 for r in self.results if r.applied is not None)


async def apply_ops(
    user_id: UUID,
    outline_id: UUID,
    parsed: Sequence[Op | OpInvalid],
    *,
    author: Author,
    session_id: UUID | None,
    trace_id: str | None,
    turn_text: str | None = None,
) -> CallResult | None:
    """Apply the operations of one call to an outline, in order, in one transaction.

    A refused operation changes nothing and does not stop the others. The outline row is locked for
    the whole call.

    Args:
        user_id: The caller. Only the owner may change an outline.
        outline_id: The outline.
        parsed: The operations of :func:`personal_agent.outline.model.parse_ops`.
        author: ``assistant`` for the tool, ``owner`` for the page.
        session_id: The conversation, when known.
        trace_id: The turn, when known.
        turn_text: The message of the person in this turn, to check the ``quote`` of a correction.
            ``None`` for a change from the page, or when it is not known.

    Returns:
        The results, or ``None`` when the caller does not own the outline.
    """
    async with AsyncSessionLocal() as db, db.begin():
        locked = (
            await db.execute(
                text(
                    f"SELECT {_OUTLINE_COLUMNS} FROM outlines WHERE id = :oid AND user_id = :uid "  # noqa: S608
                    "FOR UPDATE"
                ),
                {"oid": outline_id, "uid": user_id},
            )
        ).first()
        if locked is None:
            return None
        outline = _outline(locked, user_id)
        state = OutlineState(
            outline.id, await _load(db, outline.id), outline.next_num, turn_text=turn_text
        )
        results: list[OpResult] = []
        for index, item in enumerate(parsed):
            if isinstance(item, OpInvalid):
                results.append(OpResult(index, "", code="invalid", message=str(item)))
                continue
            try:
                applied = apply_op(state, item, author)
            except Refused as refusal:
                results.append(
                    OpResult(
                        index,
                        item.name,
                        code=refusal.code,
                        message=refusal.message,
                        current=refusal.current,
                    )
                )
                continue
            for companion in applied.companions:
                await _write(db, outline.id, companion, author, session_id, trace_id)
            await _write(db, outline.id, applied, author, session_id, trace_id)
            results.append(OpResult(index, item.name, applied=applied))
        if any(r.applied is not None for r in results):
            await db.execute(
                text("UPDATE outlines SET next_num = :n, updated_at = NOW() WHERE id = :oid"),
                {"n": state.next_num, "oid": outline.id},
            )
    call = CallResult(outline, tuple(results))
    log.info(
        "outline_ops_applied",
        outline_id=str(outline_id),
        author=author,
        ops=len(results),
        applied=call.applied,
        refused=len(results) - call.applied,
        trace_id=trace_id,
    )
    return call


async def _write(
    db: AsyncSession,
    outline_id: UUID,
    applied: Applied,
    author: Author,
    session_id: UUID | None,
    trace_id: str | None,
    *,
    undoes: UUID | None = None,
) -> UUID:
    """Write one applied operation: the entry, the layout and the change row."""
    after, before = applied.after, applied.before
    params = {
        "id": after.id,
        "oid": outline_id,
        "n": after.n,
        "kind": after.kind,
        "section": after.section,
        "position": after.position,
        "title": after.title,
        "text": after.text,
        "when_text": after.when_text,
        "when_from": after.when_from,
        "when_to": after.when_to,
        "people": list(after.people),
        "places": list(after.places),
        "certainty": after.certainty,
        "state": after.state,
        "links": list(after.links),
        "version": after.version,
        "ts": after.updated_at,
    }
    if before is None:
        await db.execute(
            text(
                "INSERT INTO outline_entries (id, outline_id, n, kind, section, position, title, "
                "text, when_text, when_from, when_to, people, places, certainty, state, links, "
                "version, created_at, updated_at) VALUES (:id, :oid, :n, :kind, :section, "
                ":position, :title, :text, :when_text, :when_from, :when_to, :people, :places, "
                ":certainty, :state, :links, :version, :ts, :ts)"
            ),
            params,
        )
    else:
        done = await db.execute(
            text(
                "UPDATE outline_entries SET section = :section, position = :position, "
                "title = :title, text = :text, when_text = :when_text, when_from = :when_from, "
                "when_to = :when_to, people = :people, places = :places, certainty = :certainty, "
                "state = :state, links = :links, version = :version, updated_at = :ts "
                "WHERE id = :id AND outline_id = :oid AND version = :old_version"
            ),
            {**params, "old_version": before.version},
        )
        if done.rowcount != 1:  # type: ignore[attr-defined]
            raise ConcurrentChange("the version of an entry moved during a locked call")
    for number, position in applied.layout:
        await db.execute(
            text("UPDATE outline_entries SET position = :p WHERE outline_id = :oid AND n = :n"),
            {"p": position, "oid": outline_id, "n": number},
        )
    change_id = (
        await db.execute(
            text(
                "INSERT INTO outline_changes (outline_id, entry_id, entry_n, op, old_value, "
                "new_value, old_version, new_version, changed_by, session_id, trace_id, reason, "
                "undoes) VALUES (:oid, :eid, :n, :op, CAST(:old AS jsonb), CAST(:new AS jsonb), "
                ":ov, :nv, :by, (SELECT session_id FROM sessions WHERE session_id = :sid), "
                ":trace, :reason, :undoes) RETURNING id"
            ),
            {
                "oid": outline_id,
                "eid": after.id,
                "n": after.n,
                "op": "undo" if undoes else applied.op.name,
                "old": json.dumps(before.value()) if before else None,
                "new": json.dumps(after.value()),
                "ov": before.version if before else None,
                "nv": after.version,
                "by": author,
                "sid": session_id,
                "trace": trace_id,
                "reason": applied.op.reason,
                "undoes": undoes,
            },
        )
    ).scalar_one()
    return change_id  # type: ignore[no-any-return]


async def history(user_id: UUID, outline_id: UUID, n: int) -> list[ChangeRecord] | None:
    """Return every change of one entry, newest first.

    Args:
        user_id: The caller.
        outline_id: The outline.
        n: The entry number.

    Returns:
        The changes; ``None`` when the caller has no access to the outline.
    """
    async with AsyncSessionLocal() as db:
        allowed = (
            await db.execute(
                text(
                    "SELECT 1 FROM outlines WHERE id = :oid "
                    "AND (user_id = :uid OR visibility = 'group')"
                ),
                {"oid": outline_id, "uid": user_id},
            )
        ).first()
        if allowed is None:
            return None
        rows = (
            await db.execute(
                text(
                    "SELECT id, seq, entry_n, op, old_value, new_value, old_version, new_version, "
                    "changed_by, session_id, trace_id, reason, undoes, created_at "
                    "FROM outline_changes WHERE outline_id = :oid AND entry_n = :n "
                    "ORDER BY seq DESC"
                ),
                {"oid": outline_id, "n": n},
            )
        ).all()
    return [_change(r) for r in rows]


async def all_changes(user_id: UUID, outline_id: UUID) -> list[ChangeRecord] | None:
    """Return every change of an outline, oldest first, for the export.

    Args:
        user_id: The caller.
        outline_id: The outline.

    Returns:
        The changes; ``None`` when the caller has no access to the outline.
    """
    async with AsyncSessionLocal() as db:
        allowed = (
            await db.execute(
                text(
                    "SELECT 1 FROM outlines WHERE id = :oid "
                    "AND (user_id = :uid OR visibility = 'group')"
                ),
                {"oid": outline_id, "uid": user_id},
            )
        ).first()
        if allowed is None:
            return None
        rows = (
            await db.execute(
                text(
                    "SELECT id, seq, entry_n, op, old_value, new_value, old_version, new_version, "
                    "changed_by, session_id, trace_id, reason, undoes, created_at "
                    "FROM outline_changes WHERE outline_id = :oid ORDER BY seq"
                ),
                {"oid": outline_id},
            )
        ).all()
    return [_change(r) for r in rows]


def _from_value(entry: Entry, value: dict[str, Any], version: int, stamp: datetime) -> Entry:
    """Build the entry that a stored complete value describes, as a new version of ``entry``."""

    def day(raw: object) -> date | None:
        return date.fromisoformat(str(raw)) if raw else None

    return replace(
        entry,
        kind=value["kind"],
        section=value["section"],
        position=float(value["position"]),
        title=value["title"],
        text=value["text"],
        when_text=value["when_text"],
        when_from=day(value["when_from"]),
        when_to=day(value["when_to"]),
        people=tuple(value["people"]),
        places=tuple(value["places"]),
        certainty=value["certainty"],
        state=value["state"],
        links=tuple(int(x) for x in value["links"]),
        version=version,
        updated_at=stamp,
    )


async def undo(
    user_id: UUID,
    outline_id: UUID,
    change_id: UUID,
    *,
    session_id: UUID | None = None,
    trace_id: str | None = None,
) -> Entry:
    """Undo one change: write a new change that restores the old value of the entry.

    The old value comes back as a new version. Nothing is deleted. The first change of an entry (its
    creation) is undone by retiring the entry. A change that is not the latest of its entry is refused:
    undo the later one first.

    Args:
        user_id: The caller. Only the owner may undo.
        outline_id: The outline.
        change_id: The change to reverse.
        session_id: The conversation, when known.
        trace_id: The turn, when known.

    Returns:
        The entry after the undo.

    Raises:
        OutlineError: ``not_found`` for an unknown outline or change, ``later_change`` when the entry
            changed since, ``nothing_to_undo`` when the change already holds the restored value.
    """
    async with AsyncSessionLocal() as db, db.begin():
        locked = (
            await db.execute(
                text("SELECT id FROM outlines WHERE id = :oid AND user_id = :uid FOR UPDATE"),
                {"oid": outline_id, "uid": user_id},
            )
        ).first()
        if locked is None:
            raise OutlineError("not_found", "There is no such outline.")
        found = (
            await db.execute(
                text(
                    "SELECT id, seq, entry_n, op, old_value, new_value, old_version, new_version, "
                    "changed_by, session_id, trace_id, reason, undoes, created_at "
                    "FROM outline_changes WHERE id = :cid AND outline_id = :oid"
                ),
                {"cid": change_id, "oid": outline_id},
            )
        ).first()
        if found is None:
            raise OutlineError("not_found", "There is no such change.")
        change = _change(found)
        entries = {e.n: e for e in await _load(db, outline_id)}
        current = entries.get(change.entry_n)
        if current is None:
            raise OutlineError("not_found", "The entry of this change does not exist.")
        if current.version != change.new_version:
            raise OutlineError(
                "later_change",
                f"#{current.n} changed after this change (it is version {current.version}). "
                "Undo the later change first.",
            )
        stamp = now()
        if change.old_value is None:
            value = {**current.value(), "state": "retired"}
        else:
            value = change.old_value
        restored = _from_value(current, value, current.version + 1, stamp)
        if restored.value() == {**current.value(), "version": restored.version}:
            raise OutlineError("nothing_to_undo", "The entry already has this value.")
        op = Op(name="correct", reason=f"undo of change {str(change.id)[:8]}")
        applied = Applied(op=op, before=current, after=restored, changed=("undo",), line="undo")
        await _write(db, outline_id, applied, "owner", session_id, trace_id, undoes=change.id)
        await db.execute(
            text("UPDATE outlines SET updated_at = NOW() WHERE id = :oid"), {"oid": outline_id}
        )
    log.info(
        "outline_change_undone",
        outline_id=str(outline_id),
        entry_n=restored.n,
        trace_id=trace_id,
    )
    return restored
