"""The table ``chat_pictures``: pictures of an answer, read by their owner only (FRE-2006).

Every statement that reads a row names the ``user_id`` of the row. The visibility of the conversation
is not used: a conversation that a group may read does not share its pictures. A picture of a purged
conversation or past its end date reads as absent, even before the sweep deletes it.

Nothing here logs a title, a subject, an address or bytes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import text

from personal_agent.config import settings
from personal_agent.service.database import AsyncSessionLocal

#: The most picture places of one answer (ticket: 8).
MAX_PER_ANSWER = 8

PictureStatus = Literal["ok", "failed", "expired"]


@dataclass(frozen=True)
class NewPicture:
    """One picture place to store.

    Attributes:
        subject: What the person asked for.
        title: The title of the result.
        site: The site name.
        page_url: The page that holds the picture (an ``http`` or ``https`` address).
        webp: The clean WebP bytes, or ``None`` for a place that has only a title and a link.
        width: Width of the WebP, or ``None``.
        height: Height of the WebP, or ``None``.
    """

    subject: str
    title: str
    site: str
    page_url: str
    webp: bytes | None
    width: int | None
    height: int | None


@dataclass(frozen=True)
class PictureMeta:
    """A stored picture place without its bytes.

    Attributes:
        id: The picture id, the address part of ``GET /api/v1/pictures/{id}``.
        position: The place in the answer, from 1.
        subject: What the person asked for.
        title: The title.
        site: The site name.
        page_url: The page address.
        status: ``ok`` (bytes stored), ``failed`` (title and link only) or ``expired`` (the retention
            ended: nothing of the search result is left).
        width: Width, or ``None``.
        height: Height, or ``None``.
    """

    id: UUID
    position: int
    subject: str
    title: str
    site: str
    page_url: str
    status: PictureStatus
    width: int | None
    height: int | None


def _meta(row: object) -> PictureMeta:
    m = row._mapping  # type: ignore[attr-defined]  # noqa: SLF001 — a SQLAlchemy Row
    return PictureMeta(
        id=m["id"],
        position=int(m["position"]),
        subject=str(m["subject"]),
        title=str(m["title"]),
        site=str(m["site"]),
        page_url=str(m["page_url"]),
        status="ok" if m["status"] == "ok" else "expired" if m["status"] == "expired" else "failed",
        width=m["width"],
        height=m["height"],
    )


_META_COLUMNS = (
    "p.id, p.position, p.subject, p.title, p.site, p.page_url, p.status, p.width, p.height"
)
#: The bytes are readable while the row is not past its end and its conversation is not purged.
_LIVE = "p.expires_at > NOW() AND s.purged_at IS NULL"


async def used_places(user_id: UUID, session_id: UUID, trace_id: str) -> int:
    """Count the picture places that this answer already holds.

    Args:
        user_id: The owner of the conversation.
        session_id: The conversation.
        trace_id: The turn.

    Returns:
        The number of rows, at most ``MAX_PER_ANSWER``.
    """
    async with AsyncSessionLocal() as db:
        value = (
            await db.execute(
                text(
                    "SELECT count(*) FROM chat_pictures "
                    "WHERE user_id = :u AND session_id = :s AND trace_id = :t"
                ),
                {"u": user_id, "s": session_id, "t": trace_id},
            )
        ).scalar_one()
    return int(value)


async def add_pictures(
    user_id: UUID, session_id: UUID, trace_id: str, items: list[NewPicture]
) -> list[PictureMeta]:
    """Store picture places after those of the same answer, up to ``MAX_PER_ANSWER`` in all.

    The count and the insert run under one advisory lock of the answer, so two calls of one turn
    cannot pass the limit together. The items that do not fit are dropped, last first.

    Args:
        user_id: The owner of the conversation.
        session_id: The conversation.
        trace_id: The turn.
        items: The places in order.

    Returns:
        The stored places, in order. Empty when the answer is full.
    """
    stored: list[PictureMeta] = []
    async with AsyncSessionLocal() as db, db.begin():
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"chat_pictures:{session_id}:{trace_id}"},
        )
        used = (
            await db.execute(
                text(
                    "SELECT count(*), coalesce(max(position), 0) FROM chat_pictures "
                    "WHERE session_id = :s AND trace_id = :t"
                ),
                {"s": session_id, "t": trace_id},
            )
        ).one()
        free = MAX_PER_ANSWER - int(used[0])
        position = int(used[1])
        for item in items[: max(free, 0)]:
            position += 1
            row = (
                await db.execute(
                    text(
                        "INSERT INTO chat_pictures (user_id, session_id, trace_id, position, "
                        "subject, title, site, page_url, status, content, width, height, expires_at) "
                        "VALUES (:u, :s, :t, :pos, :subject, :title, :site, :url, :status, :content, "
                        ":w, :h, NOW() + make_interval(days => :days)) "
                        "RETURNING id, position, subject, title, site, page_url, status, width, height"
                    ),
                    {
                        "u": user_id,
                        "s": session_id,
                        "t": trace_id,
                        "pos": position,
                        "subject": item.subject[:300],
                        "title": item.title[:300],
                        "site": item.site[:120],
                        "url": item.page_url,
                        "status": "ok" if item.webp is not None else "failed",
                        "content": item.webp,
                        "w": item.width,
                        "h": item.height,
                        "days": settings.pictures_retention_days,
                    },
                )
            ).one()
            stored.append(_meta(row))
    return stored


async def list_for_answer(user_id: UUID, session_id: UUID, trace_id: str) -> list[PictureMeta]:
    """List the picture places of one answer, in order, without bytes.

    A place past its end date shows nothing of the search result, even before the sweep clears it. When
    every place of the answer has ended, the list is one ``expired`` place with empty text.

    Args:
        user_id: The caller. Rows of another user are not returned.
        session_id: The conversation.
        trace_id: The turn.

    Returns:
        The live places in order; or one ``expired`` place; or empty for another user, a purged
        conversation, or an answer with none.
    """
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    f"SELECT {_META_COLUMNS}, "  # noqa: S608 — constant columns
                    "(p.expires_at <= NOW() OR p.status = 'expired') AS gone "
                    "FROM chat_pictures p "
                    "JOIN sessions s ON s.session_id = p.session_id "
                    "WHERE p.user_id = :u AND p.session_id = :s AND p.trace_id = :t "
                    "AND s.purged_at IS NULL ORDER BY p.position"
                ),
                {"u": user_id, "s": session_id, "t": trace_id},
            )
        ).all()
    live = [_meta(r) for r in rows if not r._mapping["gone"]]
    if live or not rows:
        return live
    return [
        PictureMeta(
            id=rows[0]._mapping["id"],
            position=1,
            subject="",
            title="",
            site="",
            page_url="",
            status="expired",
            width=None,
            height=None,
        )
    ]


async def read_bytes(user_id: UUID, picture_id: UUID) -> bytes | None:
    """Read the WebP bytes of one picture, for its owner only.

    Args:
        user_id: The caller.
        picture_id: The picture.

    Returns:
        The bytes, or ``None`` when the picture does not exist for this caller: another user's, a
        failed place (no bytes), a purged conversation or an expired row.
    """
    async with AsyncSessionLocal() as db:
        value = (
            await db.execute(
                text(
                    "SELECT p.content FROM chat_pictures p "
                    "JOIN sessions s ON s.session_id = p.session_id "
                    f"WHERE p.id = :id AND p.user_id = :u AND p.status = 'ok' AND {_LIVE}"  # noqa: S608
                ),
                {"id": picture_id, "u": user_id},
            )
        ).scalar_one_or_none()
    return bytes(value) if value is not None else None


async def purge_expired(now: datetime | None = None) -> int:
    """Clear the pictures past their end date and delete those of a purged conversation.

    A row past its end keeps no byte and nothing of the search result (subject, title, site, link): it
    becomes an ``expired`` place, so the app can say that the pictures are gone. A row of a purged
    conversation is deleted.

    Args:
        now: Override of the clock, for tests. Defaults to the database clock.

    Returns:
        The number of rows cleared or deleted.
    """
    async with AsyncSessionLocal() as db, db.begin():
        deleted = await db.execute(
            text(
                "DELETE FROM chat_pictures p USING sessions s "
                "WHERE s.session_id = p.session_id AND s.purged_at IS NOT NULL"
            )
        )
        cleared = await db.execute(
            text(
                "UPDATE chat_pictures SET status = 'expired', content = NULL, width = NULL, "
                "height = NULL, subject = '', title = '', site = '', page_url = '' "
                "WHERE status <> 'expired' AND expires_at <= COALESCE(:now, NOW())"
            ),
            {"now": now},
        )
    return int(deleted.rowcount or 0) + int(cleared.rowcount or 0)  # type: ignore[attr-defined]
