"""FRE-2001 / FRE-674 backfill: the owner and the mark of the stored conversations.

Old turns have no ``user_id`` and carry ``group`` or no mark. FRE-674 gives every
conversation one value (``sessions.visibility`` in Postgres: ``private`` by default, ``group``
when the user chose it before the first message), and every node of the graph that comes from
a conversation carries the matching mark: ``private:<user_id>`` or ``group``. This script reads
``sessions.user_id`` and ``sessions.visibility`` in Postgres and writes, in the graph:

  1. ``Turn.user_id``, where it is NULL.
  2. ``Turn.visibility`` and ``Session.user_id`` / ``Session.visibility``: the mark of the
     conversation. A turn or session node with no session row in Postgres gets ``private:none``
     (readable by nobody; its ``user_id`` stays NULL).
  3. ``Entity.visibility``: the mark of the turn that created the entity (its
     ``originating_trace_id``), else of the first turn that discusses it. An entity with no
     origin and no mark that no turn discusses is seed data and gets ``group``. An entity that
     has an origin and cannot be resolved stays unmarked (counted; readable by nobody).
  3b. ``Fact.visibility`` (FRE-2002): the mark of the turn that stated the fact.
  4. ``HAS_STANCE`` edges: an edge that sits on the owner node but came from the turn of
     another user (the edge ``trace_id`` is the turn id) moves to the Person node of that
     user. The edge is copied with ``moved_from_owner = true`` and the old edge is deleted.

Rules:
  * Dry run by default. It reads and prints counts. ``--apply`` writes. ``--revert`` writes
    the old values back (marks and ``user_id`` this script wrote, and the moved stances).
  * Idempotent: a second run writes nothing. A value that is not NULL is never replaced by
    ``user_id`` (the step 1 writes only where NULL); a mark is replaced once and the old value
    is kept in ``visibility_before`` (``~null~`` for no value) so that ``--revert`` can restore it.
  * Batches of sessions, one transaction each.
  * The report holds counts only: no user id, no session id, no message text.

The credentials come from the settings of the process (``AGENT_DATABASE_URL`` for the read of
``sessions``, ``AGENT_NEO4J_*`` for the graph). The script reads nothing else from the environment.

Usage:
    uv run python -m scripts.backfill_turn_user_id            # dry run
    uv run python -m scripts.backfill_turn_user_id --apply    # write
    uv run python -m scripts.backfill_turn_user_id --revert   # way back
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from neo4j import AsyncDriver, AsyncGraphDatabase, AsyncSession
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent.config.settings import get_settings
from personal_agent.memory.models import UNOWNED_MARK, conversation_mark
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

DEFAULT_BATCH_SESSIONS = 100
_NO_VALUE = "~null~"


@dataclass(frozen=True)
class BackfillReport:
    """Counts of one run. No identifier, no text.

    Attributes:
        applied: True when the run wrote, False for a dry run.
        already_set: Turns that already have a ``user_id``. They are never touched.
        matched: Turns with no ``user_id`` whose session has a user in Postgres.
        no_session: Turns with no ``user_id`` and no session row (they stay NULL).
        users: Number of different users among the matched turns.
        written: Turns whose ``user_id`` was written in this run (0 for a dry run).
        turns_marked: Turns whose mark was (or would be) changed.
        turns_unowned: Of those, turns that got ``private:none`` (no session row).
        sessions_marked: Session nodes whose mark was (or would be) changed.
        entities_marked: Entities that got the mark of their origin turn.
        entities_seed: Entities with no origin, no mark and no turn: set to ``group``.
        entities_unmarked: Entities that have an origin and could not be resolved.
        facts_marked: ``Fact`` nodes (FRE-2002) that got the mark of their turn.
        stances_moved: Stance edges moved from the owner node to the node of their user.
        reverted: True for a ``--revert`` run (the counts then say what was restored).
    """

    applied: bool
    already_set: int
    matched: int
    no_session: int
    users: int
    written: int
    turns_marked: int = 0
    turns_unowned: int = 0
    sessions_marked: int = 0
    entities_marked: int = 0
    entities_seed: int = 0
    entities_unmarked: int = 0
    facts_marked: int = 0
    stances_moved: int = 0
    reverted: bool = False


def _normal(session_id: object) -> str | None:
    """Return the canonical text of a session id, or None when it is not a UUID."""
    try:
        return str(UUID(str(session_id)))
    except ValueError:
        return None


async def _session_rows(database_url: str) -> dict[str, tuple[str, str]]:
    """Read ``session_id -> (user_id, visibility)`` for every session (read only)."""
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT session_id::text AS sid, user_id::text AS uid, "
                        "visibility AS vis FROM sessions WHERE user_id IS NOT NULL"
                    )
                )
            ).all()
    finally:
        await engine.dispose()
    return {str(r.sid): (str(r.uid), str(r.vis)) for r in rows}


def _batches(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def _count_or_write(
    session: AsyncSession,
    match: str,
    write: str,
    *,
    apply: bool,
    **params: Any,
) -> int:
    """Run ``match`` (+ ``write`` when applying) and return ``n``, the number of rows it touched."""
    query = match + (write if apply else "") + "\nRETURN count(*) AS n"
    rec = await (await session.run(query, **params)).single()
    return int(rec["n"]) if rec else 0


# The mark of a node is written once and the old value is kept for the way back.
_KEEP_OLD = (
    "SET {a}.visibility_before = coalesce({a}.visibility_before, "
    f"coalesce({{a}}.visibility, '{_NO_VALUE}')),\n"
    "    {a}.visibility = {mark}\n"
)


async def _revert(neo4j: AsyncDriver, *, scope: list[str] | None) -> BackfillReport:
    """Write the old values back: marks, ``user_id`` written by this script, moved stances."""
    async with neo4j.session() as session:
        turns_marked = 0
        for label in ("Turn", "Session", "Entity", "Fact"):
            n = await _count_or_write(
                session,
                f"MATCH (x:{label}) WHERE x.visibility_before IS NOT NULL\n"
                f"  AND ($scope IS NULL OR coalesce(x.session_id, x.originating_session_id) IN $scope)\n",
                "SET x.visibility = CASE WHEN x.visibility_before = $none THEN null\n"
                "                       ELSE x.visibility_before END\n"
                "REMOVE x.visibility_before\n",
                apply=True,
                scope=scope,
                none=_NO_VALUE,
            )
            if label == "Turn":
                turns_marked = n
        written = await _count_or_write(
            session,
            "MATCH (t:Turn) WHERE t.user_id_filled = true\n"
            "  AND ($scope IS NULL OR t.session_id IN $scope)\n",
            "SET t.user_id = null REMOVE t.user_id_filled\n",
            apply=True,
            scope=scope,
        )
        moved = await _count_or_write(
            session,
            "MATCH (u:Person)-[m:HAS_STANCE {moved_from_owner: true}]->(c:Entity)\n"
            "WHERE ($scope IS NULL OR m.session_id IN $scope)\n"
            "MATCH (o:Person {is_owner: true})\n",
            "CREATE (o)-[s:HAS_STANCE]->(c)\n"
            "SET s = properties(m)\n"
            "REMOVE s.moved_from_owner\n"
            "DELETE m\n",
            apply=True,
            scope=scope,
        )
    return BackfillReport(
        applied=True,
        already_set=0,
        matched=0,
        no_session=0,
        users=0,
        written=written,
        turns_marked=turns_marked,
        stances_moved=moved,
        reverted=True,
    )


async def run_backfill(
    *,
    apply: bool = False,
    revert: bool = False,
    batch_sessions: int = DEFAULT_BATCH_SESSIONS,
    only_sessions: Collection[str] | None = None,
    driver: AsyncDriver | None = None,
    database_url: str | None = None,
) -> BackfillReport:
    """Count, and with ``apply`` write, the backfill of owner and mark (or ``revert`` it).

    Args:
        apply: Write. Without it the run only reads.
        revert: Write the old values back (implies a write; ``apply`` is not needed).
        batch_sessions: Sessions per write transaction.
        only_sessions: Limit the run to these session ids (a test or a pilot). ``None`` is all.
        driver: A Neo4j driver. ``None`` opens one from the settings.
        database_url: The Postgres URL for the read of ``sessions``. ``None`` takes the settings.

    Returns:
        The counts of the run.
    """
    settings = get_settings()
    rows = await _session_rows(database_url or settings.database_url)
    scope_set = {s for s in (_normal(x) for x in only_sessions) if s} if only_sessions else None
    scope = sorted(scope_set) if scope_set is not None else None

    own_driver = driver is None
    neo4j = driver or AsyncGraphDatabase.driver(
        settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
    )
    try:
        if revert:
            return await _revert(neo4j, scope=scope)
        report = await _forward(neo4j, rows, scope_set, scope, apply, batch_sessions)
    finally:
        if own_driver:
            await neo4j.close()
    log.info(
        "turn_user_id_backfill_done",
        applied=report.applied,
        already_set=report.already_set,
        matched=report.matched,
        no_session=report.no_session,
        users=report.users,
        written=report.written,
        turns_marked=report.turns_marked,
        sessions_marked=report.sessions_marked,
        entities_marked=report.entities_marked,
        stances_moved=report.stances_moved,
    )
    return report


async def _forward(
    neo4j: AsyncDriver,
    rows: dict[str, tuple[str, str]],
    scope_set: set[str] | None,
    scope: list[str] | None,
    apply: bool,
    batch_sessions: int,
) -> BackfillReport:
    """Steps 1 to 4 of the module docstring."""
    async with neo4j.session() as session:
        already_set = 0
        for rec in await (
            await session.run(
                "MATCH (t:Turn) WHERE t.user_id IS NOT NULL "
                "RETURN t.session_id AS sid, count(t) AS n"
            )
        ).data():
            if scope_set is None or _normal(rec["sid"]) in scope_set:
                already_set += rec["n"]

        # Step 1: Turn.user_id.
        matched = 0
        no_session = 0
        pairs: list[tuple[str, str]] = []
        for rec in await (
            await session.run(
                "MATCH (t:Turn) WHERE t.user_id IS NULL RETURN t.session_id AS sid, count(t) AS n"
            )
        ).data():
            sid = _normal(rec["sid"]) if rec["sid"] is not None else None
            if scope_set is not None and sid not in scope_set:
                continue
            row = rows.get(sid) if sid else None
            if row is None:
                no_session += rec["n"]
                continue
            matched += rec["n"]
            pairs.append((str(rec["sid"]), row[0]))
        written = 0
        if apply:
            for batch in _batches(pairs, max(1, batch_sessions)):
                wrote = await _count_or_write(
                    session,
                    "UNWIND $pairs AS p\nMATCH (t:Turn {session_id: p.sid})\n"
                    "WHERE t.user_id IS NULL\n",
                    "SET t.user_id = p.uid, t.user_id_filled = true\n",
                    apply=True,
                    pairs=[{"sid": sid, "uid": uid} for sid, uid in batch],
                )
                written += wrote

        # Step 2: the mark of the turns and sessions, from the conversation in Postgres.
        known = [
            {"sid": sid, "uid": uid, "mark": conversation_mark(vis, uid)}
            for sid, (uid, vis) in sorted(rows.items())
            if scope_set is None or sid in scope_set
        ]
        turns_marked = 0
        sessions_marked = 0
        for batch in _batches(known, max(1, batch_sessions)):
            turns_marked += await _count_or_write(
                session,
                "UNWIND $rows AS p\nMATCH (t:Turn {session_id: p.sid})\n"
                "WHERE t.visibility IS NULL OR t.visibility <> p.mark\n",
                _KEEP_OLD.format(a="t", mark="p.mark"),
                apply=apply,
                rows=list(batch),
            )
            sessions_marked += await _count_or_write(
                session,
                "UNWIND $rows AS p\nMATCH (s:Session {session_id: p.sid})\n"
                "WHERE s.visibility IS NULL OR s.visibility <> p.mark\n",
                _KEEP_OLD.format(a="s", mark="p.mark")
                + ", s.user_id = coalesce(s.user_id, p.uid)\n",
                apply=apply,
                rows=list(batch),
            )
        # Nodes of a session that has no row in Postgres: readable by nobody.
        sids = list(rows)
        turns_unowned = await _count_or_write(
            session,
            "MATCH (t:Turn)\nWHERE (t.session_id IS NULL OR NOT t.session_id IN $known)\n"
            "  AND ($scope IS NULL OR t.session_id IN $scope)\n"
            "  AND (t.visibility IS NULL OR t.visibility <> $unowned)\n",
            _KEEP_OLD.format(a="t", mark="$unowned"),
            apply=apply,
            known=sids,
            scope=scope,
            unowned=UNOWNED_MARK,
        )
        sessions_marked += await _count_or_write(
            session,
            "MATCH (s:Session)\nWHERE NOT s.session_id IN $known\n"
            "  AND ($scope IS NULL OR s.session_id IN $scope)\n"
            "  AND (s.visibility IS NULL OR s.visibility <> $unowned)\n",
            _KEEP_OLD.format(a="s", mark="$unowned"),
            apply=apply,
            known=sids,
            scope=scope,
            unowned=UNOWNED_MARK,
        )

        # Step 3: entities. An entity takes the mark of the turn that created it, else of the
        # first turn that discusses it. In a dry run the turns carry the old mark, so the
        # entity count of a dry run is a lower bound; the apply run decides.
        entities_marked = await _count_or_write(
            session,
            "MATCH (e:Entity) WHERE e.user_id IS NULL\n"
            "OPTIONAL MATCH (ot:Turn {turn_id: e.originating_trace_id})\n"
            "OPTIONAL MATCH (e)<-[:DISCUSSES]-(dt:Turn)\n"
            "WITH e, ot, dt ORDER BY dt.timestamp\n"
            "WITH e, ot, head(collect(dt)) AS first_dt\n"
            "WITH e, coalesce(ot, first_dt) AS src\n"
            "WHERE src IS NOT NULL AND src.visibility IS NOT NULL\n"
            "  AND (e.visibility IS NULL OR e.visibility <> src.visibility)\n"
            "  AND ($scope IS NULL OR src.session_id IN $scope)\n",
            _KEEP_OLD.format(a="e", mark="src.visibility"),
            apply=apply,
            scope=scope,
        )
        entities_seed = 0
        entities_unmarked = 0
        if scope is None:
            entities_seed = await _count_or_write(
                session,
                "MATCH (e:Entity) WHERE e.user_id IS NULL AND e.visibility IS NULL\n"
                "  AND e.originating_trace_id IS NULL\n"
                "  AND NOT (e)<-[:DISCUSSES]-(:Turn)\n",
                _KEEP_OLD.format(a="e", mark="'group'"),
                apply=apply,
            )
            entities_unmarked = await _count_or_write(
                session,
                "MATCH (e:Entity) WHERE e.user_id IS NULL AND e.visibility IS NULL\n",
                "",
                apply=False,
            )

        # Step 3b: a Fact (FRE-2002) is as visible as the turn that stated it.
        facts_marked = await _count_or_write(
            session,
            "MATCH (f:Fact) MATCH (t:Turn {turn_id: f.turn_id})\n"
            "WHERE t.visibility IS NOT NULL AND t.visibility <> 'public'\n"
            "  AND (f.visibility IS NULL OR f.visibility <> t.visibility)\n"
            "  AND ($scope IS NULL OR t.session_id IN $scope)\n",
            _KEEP_OLD.format(a="f", mark="t.visibility"),
            apply=apply,
            scope=scope,
        )

        # Step 4: stances of other users move off the owner node.
        stances_moved = await _count_or_write(
            session,
            "MATCH (o:Person {is_owner: true})-[s:HAS_STANCE]->(c:Entity)\n"
            "MATCH (t:Turn {turn_id: s.trace_id})\n"
            "WHERE t.user_id IS NOT NULL AND t.user_id <> o.user_id\n"
            "  AND ($scope IS NULL OR t.session_id IN $scope)\n"
            "MATCH (u:Person {user_id: t.user_id})\n",
            "CREATE (u)-[n:HAS_STANCE]->(c)\n"
            "SET n = properties(s), n.moved_from_owner = true\n"
            "DELETE s\n",
            apply=apply,
            scope=scope,
        )

    return BackfillReport(
        applied=apply,
        already_set=already_set,
        matched=matched,
        no_session=no_session,
        users=len({uid for _, uid in pairs}),
        written=written,
        turns_marked=turns_marked + turns_unowned,
        turns_unowned=turns_unowned,
        sessions_marked=sessions_marked,
        entities_marked=entities_marked,
        entities_seed=entities_seed,
        entities_unmarked=entities_unmarked,
        facts_marked=facts_marked,
        stances_moved=stances_moved,
    )


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fill Turn.user_id and the marks of the graph from Postgres "
        "(dry run unless --apply or --revert)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Write. Without a flag the run only reads and prints counts.",
    )
    mode.add_argument(
        "--revert",
        action="store_true",
        default=False,
        help="Write the old values back (marks, the user_id this script wrote, moved stances).",
    )
    parser.add_argument(
        "--batch-sessions",
        type=int,
        default=DEFAULT_BATCH_SESSIONS,
        help="Sessions per write transaction (default %(default)s).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint.

    Args:
        argv: Arguments, or ``None`` for ``sys.argv``.

    Returns:
        0 on success, 1 on failure.
    """
    args = _parse_args(argv)
    try:
        report = asyncio.run(
            run_backfill(apply=args.apply, revert=args.revert, batch_sessions=args.batch_sessions)
        )
    except Exception as e:  # noqa: BLE001 - a CLI reports any failure by type, never by value
        log.error("turn_user_id_backfill_failed", error_type=type(e).__name__)
        sys.stderr.write(f"BACKFILL FAILED: {type(e).__name__}\n")
        return 1
    if report.reverted:
        mode = "REVERTED"
    elif report.applied:
        mode = "APPLIED"
    else:
        mode = "DRY RUN (nothing written; pass --apply to write)"
    sys.stdout.write(
        f"{mode}\n"
        f"  turns already set:        {report.already_set}\n"
        f"  turns matched to a user:  {report.matched}\n"
        f"  turns with no session:    {report.no_session}\n"
        f"  different users:          {report.users}\n"
        f"  turns written (user_id):  {report.written}\n"
        f"  turns marked:             {report.turns_marked} (no session row: {report.turns_unowned})\n"
        f"  sessions marked:          {report.sessions_marked}\n"
        f"  entities marked:          {report.entities_marked}\n"
        f"  entities seed -> group:   {report.entities_seed}\n"
        f"  facts marked:             {report.facts_marked}\n"
        f"  entities left unmarked:   {report.entities_unmarked}\n"
        f"  stances moved:            {report.stances_moved}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
