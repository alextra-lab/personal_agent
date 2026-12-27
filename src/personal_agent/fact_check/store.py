"""Postgres store of the facts check (FRE-2011, migration 0064).

Every statement reaches a row through its user (own rows only). The text of a statement, a quote or a source
is private to the owner of the conversation and never goes to a log. A deleted conversation removes its rows
(CASCADE).

The rules about the limits live here, because they are about rows: the searches of one answer (a counter on
the row, checked and raised in one statement) and the cost of one user and day (one row for each user and day).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text

from personal_agent.fact_check.conversation_note import DecidedItem
from personal_agent.fact_check.pipeline import ItemResult
from personal_agent.fact_check.plain import clean_plain
from personal_agent.service.database import AsyncSessionLocal

Lookup = Literal["on", "on_demand", "off"]
LOOKUPS: tuple[str, ...] = ("on", "on_demand", "off")
DEFAULT_LOOKUP: Lookup = "on_demand"
Decision = Literal["open", "corrected", "kept", "unimportant"]
Origin = Literal["auto", "ask"]

#: A check that ended ``failed`` for one of these reasons did not end because of its answer: the day was spent, the
#: gateway restarted, the person turned the lookup off, or a service was down. The answer counts as unchecked.
OUTSIDE_REASONS: tuple[str, ...] = ("daily_limit", "restart", "not_allowed", "search_unavailable")
#: A reason that starts like this (``model_unavailable``, ...) says that the local model did not answer.
MODEL_REASON_PREFIX = "model_"

_ITEM_COLUMNS = (
    "i.id, i.check_id, i.n, i.main, i.origin, i.statement, i.quote, i.quote_start, i.quote_end, "
    "i.verdict, i.found, i.sources, i.decision, i.correction, i.decided_at, i.memory_facts_corrected, "
    "i.judges"
)
_CHECK_COLUMNS = (
    "c.id, c.session_id, c.message_id, c.state, c.reason, c.searches, c.cost_usd, c.seconds, "
    "c.judge, c.against_limit, c.for_limit, c.created_at, c.finished_at"
)


def is_outside_reason(reason: str) -> bool:
    """Tell whether a failure reason comes from outside the answer (see :data:`OUTSIDE_REASONS`)."""
    return reason in OUTSIDE_REASONS or reason.startswith(MODEL_REASON_PREFIX)


@dataclass(frozen=True)
class AnswerRow:
    """The stored answer and the question before it.

    Attributes:
        question: The user message before the answer (may be empty).
        answer: The stored text of the answer, Markdown included.
        channel: The channel of the session.
    """

    question: str
    answer: str
    channel: str | None


@dataclass(frozen=True)
class CheckRow:
    """One check row (one answer).

    Attributes:
        id: The row id.
        session_id: The conversation.
        message_id: The trace id of the assistant row.
        state: ``running``, ``done`` or ``failed``.
        reason: Why a check failed or stopped (empty when it did not).
        searches: The web searches of this answer so far.
        cost_usd: Their cost.
        seconds: The time of the last run.
        judge: The deployment key of the judge of the last run.
        against_limit: The threshold against, of the last run.
        for_limit: The threshold for, of the last run.
        created_at: When the row was made.
        finished_at: When the last run ended.
    """

    id: UUID
    session_id: UUID
    message_id: str
    state: str
    reason: str
    searches: int
    cost_usd: float
    seconds: float
    judge: str
    against_limit: float | None
    for_limit: float | None
    created_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True)
class ItemRow:
    """One statement of a check.

    Attributes:
        id: The row id.
        check_id: The check.
        n: The place in the check. The main claim is 1.
        main: Whether it is the main claim.
        origin: ``auto`` or ``ask``.
        statement: The statement.
        quote: The quote of the model.
        start: The UTF-16 start of the quote in the stored answer, or ``None``.
        end: The UTF-16 end, or ``None``.
        verdict: The verdict.
        found: The deciding sentence of a source, or ``None``.
        sources: The links.
        decision: ``open``, ``corrected``, ``kept`` or ``unimportant``.
        correction: The correction, when ``corrected``.
        decided_at: When the person decided.
        memory_facts_corrected: How many facts of the memory the correction reached.
        judges: What each judge read, as stored (``name``, ``verdict``, thresholds, probabilities). Empty for
            an item of before migration 0065.
    """

    id: UUID
    check_id: UUID
    n: int
    main: bool
    origin: str
    statement: str
    quote: str
    start: int | None
    end: int | None
    verdict: str
    found: str | None
    sources: list[dict[str, str]]
    decision: str
    correction: str | None
    decided_at: datetime | None
    memory_facts_corrected: int
    judges: list[dict[str, Any]] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        """Return the item for the API."""
        return {
            "id": str(self.id),
            "n": self.n,
            "main": self.main,
            "origin": self.origin,
            "statement": self.statement,
            "quote": self.quote,
            "start": self.start,
            "end": self.end,
            "verdict": self.verdict,
            "found": clean_plain(self.found) or None,
            "sources": self.sources,
            "decision": self.decision,
            "correction": self.correction,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "memory_facts_corrected": self.memory_facts_corrected,
            # The judges that read the item and what each one said alone ("raised by": a red verdict).
            # No probabilities go to the client.
            "judges": [
                {"name": str(j.get("name", "")), "verdict": str(j.get("verdict", ""))}
                for j in self.judges
            ],
        }


def _judges(value: Any) -> list[dict[str, Any]]:
    """Read the ``judges`` column: a list, a JSON text, or ``NULL`` (an item of before migration 0065)."""
    if value is None:
        return []
    data = json.loads(value) if isinstance(value, str) else value
    return [j for j in data if isinstance(j, dict)] if isinstance(data, list) else []


def _item(row: Any) -> ItemRow:
    sources = row.sources if isinstance(row.sources, list) else json.loads(row.sources or "[]")
    return ItemRow(
        id=row.id,
        check_id=row.check_id,
        n=row.n,
        main=row.main,
        origin=row.origin,
        statement=row.statement,
        quote=row.quote,
        start=row.quote_start,
        end=row.quote_end,
        verdict=row.verdict,
        found=row.found,
        sources=sources,
        decision=row.decision,
        correction=row.correction,
        decided_at=row.decided_at,
        memory_facts_corrected=row.memory_facts_corrected,
        judges=_judges(row.judges),
    )


def _check(row: Any) -> CheckRow:
    return CheckRow(
        id=row.id,
        session_id=row.session_id,
        message_id=row.message_id,
        state=row.state,
        reason=row.reason,
        searches=row.searches,
        cost_usd=float(row.cost_usd),
        seconds=float(row.seconds),
        judge=row.judge,
        against_limit=row.against_limit,
        for_limit=row.for_limit,
        created_at=row.created_at,
        finished_at=row.finished_at,
    )


# -- the setting of the user ---------------------------------------------------------------------------------


async def get_lookup(user_id: UUID) -> Lookup:
    """Return the lookup setting of a user: ``on``, ``on_demand`` (the default) or ``off``."""
    async with AsyncSessionLocal() as db:
        value = (
            await db.execute(
                text("SELECT lookup FROM fact_settings WHERE user_id = :u"), {"u": user_id}
            )
        ).scalar_one_or_none()
    if value == "on":
        return "on"
    if value == "off":
        return "off"
    return DEFAULT_LOOKUP


async def set_lookup(user_id: UUID, lookup: Lookup) -> None:
    """Store the lookup setting of a user."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "INSERT INTO fact_settings (user_id, lookup) VALUES (:u, :l) "
                "ON CONFLICT (user_id) DO UPDATE SET lookup = EXCLUDED.lookup, updated_at = NOW()"
            ),
            {"u": user_id, "l": lookup},
        )
        await db.commit()


# -- the conversation ------------------------------------------------------------------------------------------


def _question_of_answer(rows: Sequence[Any], trace_id: str) -> str:
    """Return what the owner asked for one answer: the request, then what was sent during the turn.

    The last user row before the answer is not always the request. A message that the owner sent
    while the turn ran (FRE-1997, key ``mid_turn``) sits after it, with the same trace id. The
    request is the newest user row that is not such a message. The texts that were sent during
    the turn follow it, in the order sent.
    """
    mids: list[str] = []
    for row in reversed(rows):
        if not isinstance(row, dict) or row.get("role") != "user":
            continue
        text_ = str(row.get("content") or "")
        if row.get("mid_turn") is True:
            if row.get("trace_id") == trace_id:
                mids.insert(0, text_)
            continue
        return "\n\n".join([text_, *mids])
    return ""


async def read_answer(session_id: UUID, user_id: UUID, message_id: str) -> AnswerRow | None:
    """Read the stored answer of a turn and the question before it, of the caller's own conversation.

    Args:
        session_id: The conversation.
        user_id: The caller, who must own it.
        message_id: The trace id of the assistant row.

    Returns:
        The answer, or ``None`` when the conversation is not the caller's, was cleared, or holds no such row.
    """
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(
                    "SELECT messages, channel FROM sessions "
                    "WHERE session_id = :s AND user_id = :u AND purged_at IS NULL"
                ),
                {"s": session_id, "u": user_id},
            )
        ).first()
    if row is None or not isinstance(row.messages, list):
        return None
    messages = row.messages
    for index, message in enumerate(messages):
        if (
            isinstance(message, dict)
            and message.get("role") == "assistant"
            and message.get("trace_id") == message_id
        ):
            answer = message.get("content")
            if not isinstance(answer, str) or not answer.strip():
                return None
            question = _question_of_answer(messages[:index], message_id)
            return AnswerRow(question=question, answer=answer, channel=row.channel)
    return None


async def unchecked_message_ids(session_id: UUID, user_id: UUID) -> list[str] | None:
    """List the answers of a conversation that have no finished check, newest first.

    An answer is unchecked when it has no check row, or a row that is ``failed`` for a reason outside the answer
    (:func:`is_outside_reason`) and holds no item. A row with an item is a result of the person: it stays.
    A ``running`` row is not unchecked: its check is on the way.

    Args:
        session_id: The conversation.
        user_id: The caller, who must own it.

    Returns:
        The trace ids of the answers, or ``None`` when the conversation is not the caller's, was cleared, or
        belongs to an evaluation run.
    """
    async with AsyncSessionLocal() as db:
        found = (
            await db.execute(
                text(
                    "SELECT messages, channel FROM sessions "
                    "WHERE session_id = :s AND user_id = :u AND purged_at IS NULL"
                ),
                {"s": session_id, "u": user_id},
            )
        ).first()
        if found is None or (found.channel or "").upper() == "EVAL":
            return None
        rows = (
            await db.execute(
                text(
                    "SELECT c.message_id, c.state, c.reason, "
                    "EXISTS (SELECT 1 FROM fact_items i WHERE i.check_id = c.id) AS has_items "
                    "FROM fact_checks c WHERE c.session_id = :s AND c.user_id = :u"
                ),
                {"s": session_id, "u": user_id},
            )
        ).all()
    finished = {
        r.message_id
        for r in rows
        if not (r.state == "failed" and is_outside_reason(r.reason) and not r.has_items)
    }
    messages = found.messages if isinstance(found.messages, list) else []
    out: list[str] = []
    for message in reversed(messages):
        if not (isinstance(message, dict) and message.get("role") == "assistant"):
            continue
        trace, content = message.get("trace_id"), message.get("content")
        if (
            isinstance(trace, str)
            and trace
            and isinstance(content, str)
            and content.strip()
            and trace not in finished
            and trace not in out
        ):
            out.append(trace)
    return out


# -- the check -------------------------------------------------------------------------------------------------------


async def begin_check(
    session_id: UUID,
    message_id: str,
    user_id: UUID,
    *,
    rerun: bool,
    judge: str,
    against: float,
    support: float,
) -> CheckRow | None:
    """Make the check row of an answer, or put the existing row back to ``running``.

    Args:
        session_id: The conversation.
        message_id: The trace id of the assistant row.
        user_id: The owner.
        rerun: ``False`` for the automatic check: an answer that has a row is not checked again.
            ``True`` for a check on demand, which adds items to the row.
        judge: The deployment key of the judge, stored with the check.
        against: The threshold against.
        support: The threshold for.

    Returns:
        The row in state ``running``, or ``None`` when the answer is already checked (automatic) or a run is
        in progress (on demand).
    """
    async with AsyncSessionLocal() as db:
        if rerun:
            row = (
                await db.execute(
                    text(
                        "INSERT INTO fact_checks (session_id, message_id, user_id, judge, against_limit, for_limit) "
                        "VALUES (:s, :m, :u, :j, :a, :f) "
                        "ON CONFLICT (session_id, message_id) DO UPDATE SET state = 'running', "
                        "reason = '', updated_at = NOW(), finished_at = NULL, judge = EXCLUDED.judge, "
                        "against_limit = EXCLUDED.against_limit, for_limit = EXCLUDED.for_limit "
                        "WHERE fact_checks.state <> 'running' AND fact_checks.user_id = EXCLUDED.user_id "
                        f"RETURNING {_CHECK_COLUMNS.replace('c.', '')}"
                    ),
                    {
                        "s": session_id,
                        "m": message_id,
                        "u": user_id,
                        "j": judge,
                        "a": against,
                        "f": support,
                    },
                )
            ).first()
        else:
            row = (
                await db.execute(
                    text(
                        "INSERT INTO fact_checks (session_id, message_id, user_id, judge, against_limit, for_limit) "
                        "VALUES (:s, :m, :u, :j, :a, :f) ON CONFLICT (session_id, message_id) DO NOTHING "
                        f"RETURNING {_CHECK_COLUMNS.replace('c.', '')}"
                    ),
                    {
                        "s": session_id,
                        "m": message_id,
                        "u": user_id,
                        "j": judge,
                        "a": against,
                        "f": support,
                    },
                )
            ).first()
        await db.commit()
    return _check(row) if row is not None else None


async def begin_run_check(
    session_id: UUID,
    message_id: str,
    user_id: UUID,
    *,
    judge: str,
    against: float,
    support: float,
) -> CheckRow | None:
    """Claim an old answer for the check of a whole conversation (FRE-2017).

    Makes the check row in state ``running``, or takes back a row that is ``failed`` for a reason outside the
    answer (:func:`is_outside_reason`) and holds no item. One statement, so two claims of the same answer do
    not both win.

    Args:
        session_id: The conversation.
        message_id: The trace id of the assistant row.
        user_id: The owner.
        judge: The deployment key of the judge, stored with the check.
        against: The threshold against.
        support: The threshold for.

    Returns:
        The row in state ``running``, or ``None`` when the answer has a check already or a check runs.
    """
    reasons = ", ".join(f"'{r}'" for r in OUTSIDE_REASONS)
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(
                    "INSERT INTO fact_checks (session_id, message_id, user_id, judge, against_limit, for_limit) "
                    "VALUES (:s, :m, :u, :j, :a, :f) "
                    "ON CONFLICT (session_id, message_id) DO UPDATE SET state = 'running', reason = '', "
                    "searches = 0, updated_at = NOW(), finished_at = NULL, judge = EXCLUDED.judge, "
                    "against_limit = EXCLUDED.against_limit, for_limit = EXCLUDED.for_limit "
                    "WHERE fact_checks.user_id = EXCLUDED.user_id AND fact_checks.state = 'failed' "
                    f"AND (fact_checks.reason IN ({reasons}) OR left(fact_checks.reason, :n) = :p) "
                    "AND NOT EXISTS (SELECT 1 FROM fact_items i WHERE i.check_id = fact_checks.id) "
                    f"RETURNING {_CHECK_COLUMNS.replace('c.', '')}"
                ),
                {
                    "s": session_id,
                    "m": message_id,
                    "u": user_id,
                    "j": judge,
                    "a": against,
                    "f": support,
                    "n": len(MODEL_REASON_PREFIX),
                    "p": MODEL_REASON_PREFIX,
                },
            )
        ).first()
        await db.commit()
    return _check(row) if row is not None else None


async def get_check(user_id: UUID, check_id: UUID) -> CheckRow | None:
    """Read one check of the caller, or ``None`` when it is not theirs."""
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(
                    f"SELECT {_CHECK_COLUMNS} FROM fact_checks c WHERE c.id = :c AND c.user_id = :u"
                ),
                {"c": check_id, "u": user_id},
            )
        ).first()
    return _check(row) if row is not None else None


async def add_items(
    check_id: UUID, user_id: UUID, items: Sequence[ItemResult], *, origin: Origin
) -> int:
    """Add the items of a run to a check, after the items that it has.

    Args:
        check_id: The check.
        user_id: The owner.
        items: The results, the main claim first.
        origin: ``auto`` or ``ask``.

    Returns:
        The number of items added.
    """
    if not items:
        return 0
    async with AsyncSessionLocal() as db:
        first = (
            await db.execute(
                text("SELECT COALESCE(MAX(n), 0) FROM fact_items WHERE check_id = :c"),
                {"c": check_id},
            )
        ).scalar_one()
        for offset, item in enumerate(items, start=1):
            await db.execute(
                text(
                    "INSERT INTO fact_items (check_id, user_id, n, main, origin, statement, quote, "
                    "quote_start, quote_end, verdict, found, sources, judges) "
                    "VALUES (:c, :u, :n, :main, :o, :st, :q, :qs, :qe, :v, :f, CAST(:src AS JSONB), "
                    "CAST(:judges AS JSONB))"
                ),
                {
                    "c": check_id,
                    "u": user_id,
                    "n": first + offset,
                    "main": item.main,
                    "o": origin,
                    "st": item.statement,
                    "q": item.quote,
                    "qs": item.span[0] if item.span else None,
                    "qe": item.span[1] if item.span else None,
                    "v": item.verdict,
                    "f": item.found,
                    "src": json.dumps([s.as_json() for s in item.sources], ensure_ascii=False),
                    "judges": json.dumps([j.stored() for j in item.judges])
                    if item.judges
                    else None,
                },
            )
        await db.commit()
    return len(items)


async def finish_check(check_id: UUID, state: str, reason: str, seconds: float) -> None:
    """End a run: set the state, the reason and the time."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "UPDATE fact_checks SET state = :st, reason = :r, seconds = :sec, "
                "finished_at = NOW(), updated_at = NOW() WHERE id = :c"
            ),
            {"st": state, "r": reason[:64], "sec": seconds, "c": check_id},
        )
        await db.commit()


async def fail_running(reason: str, *, check_id: UUID | None = None) -> int:
    """Set ``running`` checks to ``failed``: all of them (a restart), or one (the task's own end).

    Args:
        reason: The reason code.
        check_id: One check, or ``None`` for every running check.

    Returns:
        The number of rows changed.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            text(
                "UPDATE fact_checks SET state = 'failed', reason = :r, finished_at = NOW(), "
                "updated_at = NOW() WHERE state = 'running' AND (CAST(:c AS UUID) IS NULL OR id = :c)"
            ),
            {"r": reason[:64], "c": check_id},
        )
        await db.commit()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def reserve_search(
    check_id: UUID, user_id: UUID, day: date, *, per_answer: int, daily_usd: float
) -> str | None:
    """Take one search from the answer and from the user's day, in one transaction.

    Args:
        check_id: The check.
        user_id: The owner.
        day: The UTC day.
        per_answer: The most searches for one answer.
        daily_usd: The most USD for one user and day.

    Returns:
        ``None`` when the search is allowed and counted, ``search_limit`` when the answer has its searches,
        ``daily_limit`` when the user has spent the day.
    """
    async with AsyncSessionLocal() as db:
        took = (
            await db.execute(
                text(
                    "UPDATE fact_checks SET searches = searches + 1, updated_at = NOW() "
                    "WHERE id = :c AND user_id = :u AND searches < :max RETURNING searches"
                ),
                {"c": check_id, "u": user_id, "max": per_answer},
            )
        ).first()
        if took is None:
            await db.rollback()
            return "search_limit"
        spent = (
            await db.execute(
                text(
                    "INSERT INTO fact_check_spend (user_id, day, searches) VALUES (:u, :d, 1) "
                    "ON CONFLICT (user_id, day) DO UPDATE SET searches = fact_check_spend.searches + 1 "
                    "WHERE fact_check_spend.usd < :cap RETURNING usd"
                ),
                {"u": user_id, "d": day, "cap": daily_usd},
            )
        ).first()
        if spent is None:
            await db.rollback()
            return "daily_limit"
        await db.commit()
    return None


async def ask_searches_today(session_id: UUID, day: date) -> int:
    """Return the checks on demand (one search each) that the conversation used on the day."""
    async with AsyncSessionLocal() as db:
        value = (
            await db.execute(
                text("SELECT searches FROM fact_ask_count WHERE session_id = :s AND day = :d"),
                {"s": session_id, "d": day},
            )
        ).scalar_one_or_none()
    return int(value or 0)


async def reserve_ask_search(
    check_id: UUID, user_id: UUID, session_id: UUID, day: date, *, per_day: int, daily_usd: float
) -> str | None:
    """Take one search of a check on demand. It has its own counter and ignores the 3 of the automatic check.

    Args:
        check_id: The check.
        user_id: The owner.
        session_id: The conversation. At most ``per_day`` checks on demand for it and the day.
        day: The UTC day.
        per_day: The most checks on demand for one conversation and day.
        daily_usd: The most USD for one user and day. It stops a check on demand as it stops the automatic one.

    Returns:
        ``None`` when the search is allowed and counted, ``ask_limit`` when the conversation used its checks
        of the day, ``daily_limit`` when the user has spent the day.
    """
    async with AsyncSessionLocal() as db:
        took = (
            await db.execute(
                text(
                    "INSERT INTO fact_ask_count (session_id, day, searches) VALUES (:s, :d, 1) "
                    "ON CONFLICT (session_id, day) DO UPDATE SET searches = fact_ask_count.searches + 1 "
                    "WHERE fact_ask_count.searches < :max RETURNING searches"
                ),
                {"s": session_id, "d": day, "max": per_day},
            )
        ).first()
        if took is None:
            await db.rollback()
            return "ask_limit"
        spent = (
            await db.execute(
                text(
                    "INSERT INTO fact_check_spend (user_id, day, searches) VALUES (:u, :d, 1) "
                    "ON CONFLICT (user_id, day) DO UPDATE SET searches = fact_check_spend.searches + 1 "
                    "WHERE fact_check_spend.usd < :cap RETURNING usd"
                ),
                {"u": user_id, "d": day, "cap": daily_usd},
            )
        ).first()
        if spent is None:
            await db.rollback()
            return "daily_limit"
        await db.execute(
            text(
                "UPDATE fact_checks SET searches = searches + 1, updated_at = NOW() "
                "WHERE id = :c AND user_id = :u"
            ),
            {"c": check_id, "u": user_id},
        )
        await db.commit()
    return None


async def charge_search(check_id: UUID, user_id: UUID, day: date, usd: float) -> None:
    """Add the cost of a search to the check and to the user's day."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "UPDATE fact_checks SET cost_usd = cost_usd + :usd WHERE id = :c AND user_id = :u"
            ),
            {"usd": usd, "c": check_id, "u": user_id},
        )
        await db.execute(
            text(
                "INSERT INTO fact_check_spend (user_id, day, usd) VALUES (:u, :d, :usd) "
                "ON CONFLICT (user_id, day) DO UPDATE SET usd = fact_check_spend.usd + EXCLUDED.usd"
            ),
            {"u": user_id, "d": day, "usd": usd},
        )
        await db.commit()


async def spent_today(user_id: UUID, day: date) -> float:
    """Return the USD that the user's checks spent on the day."""
    async with AsyncSessionLocal() as db:
        value = (
            await db.execute(
                text("SELECT usd FROM fact_check_spend WHERE user_id = :u AND day = :d"),
                {"u": user_id, "d": day},
            )
        ).scalar_one_or_none()
    return float(value or 0.0)


# -- reads for the routes -------------------------------------------------------------------------------------


async def checks_with_items(
    user_id: UUID, *, session_id: UUID | None = None, open_only: bool = False
) -> list[tuple[CheckRow, list[ItemRow]]]:
    """Read the checks of the caller, with their items, oldest answer first.

    Args:
        user_id: The caller. Only their rows are read.
        session_id: One conversation, or ``None`` for every conversation.
        open_only: When ``True``: only checks that hold an open item that needs a look (not ``confirmed``),
            and only those items.

    Returns:
        The checks with their items, ordered by session and time.
    """
    where = "c.user_id = :u" + (" AND c.session_id = :s" if session_id else "")
    item_where = "i.user_id = :u" + (
        " AND i.decision = 'open' AND i.verdict <> 'confirmed'" if open_only else ""
    )
    params: dict[str, Any] = {"u": user_id}
    if session_id:
        params["s"] = session_id
    async with AsyncSessionLocal() as db:
        checks = (
            await db.execute(
                text(
                    f"SELECT {_CHECK_COLUMNS} FROM fact_checks c WHERE {where} "
                    "ORDER BY c.session_id, c.created_at, c.id"
                ),
                params,
            )
        ).all()
        items = (
            await db.execute(
                text(
                    f"SELECT {_ITEM_COLUMNS} FROM fact_items i JOIN fact_checks c ON c.id = i.check_id "
                    f"WHERE {where} AND {item_where} ORDER BY i.check_id, i.n"
                ),
                params,
            )
        ).all()
    by_check: dict[UUID, list[ItemRow]] = {}
    for row in items:
        by_check.setdefault(row.check_id, []).append(_item(row))
    out = [(_check(c), by_check.get(c.id, [])) for c in checks]
    return [pair for pair in out if pair[1]] if open_only else out


async def get_item(user_id: UUID, item_id: UUID) -> tuple[CheckRow, ItemRow] | None:
    """Read one item of the caller with its check, or ``None`` when it is not theirs."""
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(
                    f"SELECT {_ITEM_COLUMNS}, {_CHECK_COLUMNS.replace('c.id,', 'c.id AS cid,')} "
                    "FROM fact_items i JOIN fact_checks c ON c.id = i.check_id "
                    "WHERE i.id = :i AND i.user_id = :u AND c.user_id = :u"
                ),
                {"i": item_id, "u": user_id},
            )
        ).first()
    if row is None:
        return None
    check = CheckRow(
        id=row.cid,
        session_id=row.session_id,
        message_id=row.message_id,
        state=row.state,
        reason=row.reason,
        searches=row.searches,
        cost_usd=float(row.cost_usd),
        seconds=float(row.seconds),
        judge=row.judge,
        against_limit=row.against_limit,
        for_limit=row.for_limit,
        created_at=row.created_at,
        finished_at=row.finished_at,
    )
    return check, _item(row)


async def set_decision(
    user_id: UUID, item_id: UUID, decision: Decision, correction: str | None, memory_facts: int
) -> ItemRow | None:
    """Store the decision of the person on one item.

    Args:
        user_id: The caller. The item must be theirs.
        item_id: The item.
        decision: The decision.
        correction: The correction text (``corrected`` only).
        memory_facts: How many facts of the memory the correction reached.

    Returns:
        The item after the change, or ``None`` when it is not the caller's.
    """
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                text(
                    "UPDATE fact_items AS i SET decision = :d, correction = :c, "
                    "decided_at = NOW(), memory_facts_corrected = :m "
                    "WHERE i.id = :i AND i.user_id = :u "
                    f"RETURNING {_ITEM_COLUMNS.replace('i.', 'i.')}"
                ),
                {"d": decision, "c": correction, "m": memory_facts, "i": item_id, "u": user_id},
            )
        ).first()
        await db.commit()
    return _item(row) if row is not None else None


@dataclass(frozen=True)
class CorrectedStatement:
    """One correction of the person on one statement of one turn.

    Attributes:
        message_id: The trace id of the turn.
        item_id: The item.
        statement: The checked statement.
        correction: The value of the person.
    """

    message_id: str
    item_id: UUID
    statement: str
    correction: str


async def corrected_statements(
    user_id: UUID, message_ids: Sequence[str]
) -> list[CorrectedStatement]:
    """Read the corrections of some turns of one user, oldest check first.

    Used by the consolidator, which writes the facts of a turn after the person decided, and by the readers
    of the memory (``search_memory``, the recall of the gateway), which mark a corrected turn.

    Args:
        user_id: The owner of the turns. Only their rows are read.
        message_ids: The trace ids of the turns.

    Returns:
        The corrected items of the turns. Empty when ``message_ids`` is empty.
    """
    if not message_ids:
        return []
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    "SELECT c.message_id, i.id, i.statement, i.correction FROM fact_items i "
                    "JOIN fact_checks c ON c.id = i.check_id "
                    "WHERE c.user_id = :u AND i.user_id = :u AND c.message_id = ANY(:m) "
                    "AND i.decision = 'corrected' AND i.correction IS NOT NULL "
                    "ORDER BY c.created_at, i.n"
                ),
                {"u": user_id, "m": list(message_ids)},
            )
        ).all()
    return [CorrectedStatement(r.message_id, r.id, r.statement, r.correction) for r in rows]


async def decided_items(user_id: UUID, session_id: UUID) -> list[DecidedItem]:
    """Read the items of a conversation on which the person decided, oldest check first.

    An item that the person never touched has no ``decided_at`` and is not read. An item that was
    corrected and then set back is read: the note of the conversation needs it to withdraw the correction.

    Args:
        user_id: The caller. Only their rows are read.
        session_id: The conversation.

    Returns:
        The decided items.
    """
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                text(
                    "SELECT c.message_id, i.id, i.statement, i.decision, i.correction "
                    "FROM fact_items i JOIN fact_checks c ON c.id = i.check_id "
                    "WHERE c.user_id = :u AND i.user_id = :u AND c.session_id = :s "
                    "AND i.decided_at IS NOT NULL ORDER BY c.created_at, i.n"
                ),
                {"u": user_id, "s": session_id},
            )
        ).all()
    return [
        DecidedItem(str(r.id), r.message_id, r.statement, r.decision, r.correction) for r in rows
    ]
