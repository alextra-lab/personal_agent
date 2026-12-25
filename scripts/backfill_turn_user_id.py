"""FRE-2001 / FRE-674 backfill: the owner and the mark of the stored conversations.

Old turns have no ``user_id`` and carry ``group`` or no mark. FRE-674 gives every
conversation one value (``sessions.visibility`` in Postgres: ``private`` by default, ``group``
when the user chose it before the first message), and every node of the graph that comes from
a conversation carries the matching mark: ``private:<user_id>`` or ``group``. This script reads
``sessions.user_id`` and ``sessions.visibility`` in Postgres and writes, in the graph:

  1. ``Turn.user_id``, where it is NULL.
  2. ``Turn.visibility`` and ``Session.user_id`` / ``Session.visibility``: the mark of the
     conversation. A turn or session node with no session row in Postgres takes
     ``private:<its own user_id>`` when it has one, else ``private:none`` (readable by nobody).
     Session ids are compared in their normalised form in every step.
  3. ``Entity.visibility``: the mark of the turn that wrote the current description (the
     ``source_trace_id`` of the newest ``EntityDescriptionVersion``), else of the turn that
     created the entity (``originating_trace_id``), else of the first turn that discusses it.
     When the turn that created the entity has another mark, its description (the oldest
     version) is kept for that mark in an ``EntityMarkDescription`` node (``backfilled``), so
     the user of the first turn keeps their text. A user that discusses the entity reads its
     name through their own turns (the read rule, ``CONVERSATION_VISIBILITY.md``). An entity
     with no origin, no mark and no turn is counted (``entities_orphan``) and stays unmarked
     (fail closed); ``--seed-entities N`` marks them ``group`` when the count is exactly N.
     An entity that has an origin and cannot be resolved stays unmarked (counted).
     Entities that are ``group`` or ``public`` already and have no turn are counted too.
  3b. ``Fact.visibility`` (FRE-2002): the mark of the turn that stated the fact.
  4. ``HAS_STANCE`` edges: an edge that sits on the owner node but came from the turn of
     another user (the edge ``trace_id`` is the turn id) moves to the Person node of that
     user. The edge is copied with ``moved_from_owner = true`` and the old edge is deleted.
     A stance that the moved edge had superseded is reopened (its ``valid_to`` and
     ``invalid_at`` move to the next stance of the same node, or are cleared); the old values
     are kept in ``valid_to_before`` / ``invalid_at_before``.

Safety stops (before any write): ``--apply`` needs ``--max-unowned-turns N``; the run stops with an
error when more than N turns would get ``private:none``. ``--seed-entities N`` stops when the
count of orphan entities is not N.

Rules:
  * Dry run by default. It reads and prints counts. ``--apply`` writes. ``--revert`` writes
    the old values back (marks and ``user_id`` this script wrote, the moved stances, the
    descriptions it created).
  * Idempotent: a second run writes nothing. A value that is not NULL is never replaced by
    ``user_id`` (the step 1 writes only where NULL); a mark is replaced once and the old value
    is kept in ``visibility_before`` (``~null~`` for no value) so that ``--revert`` can restore it.
  * Batches of sessions, one transaction each.
  * The report holds counts only: no user id, no session id, no message text.

The credentials come from the settings of the process (``AGENT_DATABASE_URL`` for the read of
``sessions``, ``AGENT_NEO4J_*`` for the graph). The script reads nothing else from the environment.

Usage:
    uv run python -m scripts.backfill_turn_user_id            # dry run
    uv run python -m scripts.backfill_turn_user_id --apply --max-unowned-turns 5   # write
    uv run python -m scripts.backfill_turn_user_id --revert   # way back
    # after a look at "entities with no origin and no turn": add --seed-entities <that count>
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
_NIL_UUID = "00000000-0000-0000-0000-000000000000"


class BackfillAbortError(RuntimeError):
    """A safety stop: the counts do not match what the caller expects. Nothing was written."""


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
        turns_unowned: Of those, turns that got ``private:none`` (no session row, no user).
        turns_by_own_user: Of those, turns with no session row that took ``private:<user_id>``.
        sessions_marked: Session nodes whose mark was (or would be) changed.
        entities_marked: Entities that got the mark of the turn that wrote their description.
        entities_split: Entities whose first turn has another mark: the first description is
            kept for that mark.
        entities_orphan: Entities with no origin, no mark and no turn (fail closed).
        entities_seed: Of those, the entities set to ``group`` by ``--seed-entities``.
        entities_unmarked: Entities that are still unmarked after the run (readable by nobody).
        entities_open_without_turn: Entities marked ``group`` or ``public`` with no turn.
        facts_marked: ``Fact`` nodes (FRE-2002) that got the mark of their turn.
        stances_moved: Stance edges moved from the owner node to the node of their user.
        stances_unmoved: Stance edges of another user that stay on the owner node (no Person).
        stances_reopened: Stance edges whose validity moved because a moved edge had cut it.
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
    turns_by_own_user: int = 0
    sessions_marked: int = 0
    entities_marked: int = 0
    entities_split: int = 0
    entities_orphan: int = 0
    entities_seed: int = 0
    entities_unmarked: int = 0
    entities_open_without_turn: int = 0
    facts_marked: int = 0
    stances_moved: int = 0
    stances_unmoved: int = 0
    stances_reopened: int = 0
    reverted: bool = False


def _normal(session_id: object) -> str | None:
    """Return the canonical text of a session id, or None when it is not a UUID."""
    try:
        return str(UUID(str(session_id)))
    except ValueError:
        return None


async def _session_rows(database_url: str) -> dict[str, tuple[str, str]]:
    """Read ``normalised session_id -> (user_id, visibility)`` for every session (read only)."""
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


async def _graph_session_ids(session: AsyncSession) -> dict[str, str | None]:
    """Read every session id as the graph stores it, with its normalised form (or None)."""
    found: dict[str, str | None] = {}
    for label in ("Turn", "Session"):
        for rec in await (
            await session.run(
                f"MATCH (x:{label}) WHERE x.session_id IS NOT NULL "
                "RETURN DISTINCT x.session_id AS sid"
            )
        ).data():
            found[str(rec["sid"])] = _normal(rec["sid"])
    return found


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

# The mark of a node whose session has no row in Postgres: its own user, else nobody.
_OWN_MARK = (
    "CASE WHEN {a}.user_id IS NULL OR {a}.user_id = $nil THEN $unowned "
    "ELSE 'private:' + {a}.user_id END"
)


async def _revert(neo4j: AsyncDriver, *, scope_set: set[str] | None) -> BackfillReport:
    """Write the old values back: marks, ``user_id``, moved stances, created descriptions."""
    async with neo4j.session() as session:
        scope = await _scope_raw(session, scope_set)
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
        await _count_or_write(
            session,
            "MATCH (:Entity)-[:HAS_MARK_DESCRIPTION]->(d:EntityMarkDescription)\n"
            "WHERE d.backfilled = true\n",
            "DETACH DELETE d\n",
            apply=True,
        )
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
        await _count_or_write(
            session,
            "MATCH ()-[s:HAS_STANCE]->() WHERE s.valid_to_before IS NOT NULL\n",
            "SET s.valid_to = CASE WHEN s.valid_to_before = $none THEN null\n"
            "                     ELSE s.valid_to_before END,\n"
            "    s.invalid_at = CASE WHEN s.invalid_at_before = $none THEN null\n"
            "                        ELSE s.invalid_at_before END\n"
            "REMOVE s.valid_to_before, s.invalid_at_before\n",
            apply=True,
            none=_NO_VALUE,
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


async def _scope_raw(session: AsyncSession, scope_set: set[str] | None) -> list[str] | None:
    """Return the session ids of the graph (as stored) whose normalised form is in the scope."""
    if scope_set is None:
        return None
    graph = await _graph_session_ids(session)
    return sorted(raw for raw, norm in graph.items() if norm in scope_set)


async def run_backfill(
    *,
    apply: bool = False,
    revert: bool = False,
    batch_sessions: int = DEFAULT_BATCH_SESSIONS,
    only_sessions: Collection[str] | None = None,
    driver: AsyncDriver | None = None,
    database_url: str | None = None,
    max_unowned_turns: int | None = None,
    seed_entities: int | None = None,
) -> BackfillReport:
    """Count, and with ``apply`` write, the backfill of owner and mark (or ``revert`` it).

    Args:
        apply: Write. Without it the run only reads.
        revert: Write the old values back (implies a write; ``apply`` is not needed).
        batch_sessions: Sessions per write transaction.
        only_sessions: Limit the run to these session ids (a test or a pilot). ``None`` is all.
        driver: A Neo4j driver. ``None`` opens one from the settings.
        database_url: The Postgres URL for the read of ``sessions``. ``None`` takes the settings.
        max_unowned_turns: Stop before any write when more turns than this would get
            ``private:none``. ``None`` sets no limit (the CLI requires a value with ``--apply``).
        seed_entities: Mark the entities with no origin, no mark and no turn as ``group`` when
            their count is exactly this number. ``None`` leaves them unmarked.

    Returns:
        The counts of the run.

    Raises:
        BackfillAbortError: A safety stop; nothing was written.
    """
    settings = get_settings()
    rows = await _session_rows(database_url or settings.database_url)
    scope_set = {s for s in (_normal(x) for x in only_sessions) if s} if only_sessions else None

    own_driver = driver is None
    neo4j = driver or AsyncGraphDatabase.driver(
        settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
    )
    try:
        if revert:
            return await _revert(neo4j, scope_set=scope_set)
        report = await _forward(
            neo4j,
            rows,
            scope_set,
            apply,
            batch_sessions,
            max_unowned_turns=max_unowned_turns,
            seed_entities=seed_entities,
        )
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
        entities_orphan=report.entities_orphan,
        stances_moved=report.stances_moved,
        stances_reopened=report.stances_reopened,
    )
    return report


_ORPHAN_MATCH = (
    "MATCH (e:Entity) WHERE e.visibility IS NULL AND e.originating_trace_id IS NULL\n"
    "  AND NOT (e)<-[:DISCUSSES]-(:Turn)\n"
)


async def _preflight(
    session: AsyncSession,
    known: list[str],
    scope: list[str] | None,
    *,
    max_unowned_turns: int | None,
    seed_entities: int | None,
) -> None:
    """Stop with an error, before any write, when a count is not what the caller expects."""
    unowned = await _count_or_write(
        session,
        "MATCH (t:Turn)\n"
        "WHERE NOT coalesce(t.session_id, '') IN $known\n"
        "  AND ($scope IS NULL OR t.session_id IN $scope)\n"
        "  AND (t.user_id IS NULL OR t.user_id = $nil)\n",
        "",
        apply=False,
        known=known,
        scope=scope,
        nil=_NIL_UUID,
    )
    if max_unowned_turns is not None and unowned > max_unowned_turns:
        raise BackfillAbortError(
            f"{unowned} turns have no owner (no session row, no user_id); the limit is "
            f"{max_unowned_turns}. Nothing was written."
        )
    if seed_entities is not None and scope is None:
        orphans = await _count_or_write(session, _ORPHAN_MATCH, "", apply=False)
        if orphans != seed_entities:
            raise BackfillAbortError(
                f"{orphans} entities have no origin, no mark and no turn; --seed-entities "
                f"says {seed_entities}. Nothing was written."
            )


async def _forward(
    neo4j: AsyncDriver,
    rows: dict[str, tuple[str, str]],
    scope_set: set[str] | None,
    apply: bool,
    batch_sessions: int,
    *,
    max_unowned_turns: int | None = None,
    seed_entities: int | None = None,
) -> BackfillReport:
    """Steps 1 to 4 of the module docstring."""
    async with neo4j.session() as session:
        graph_ids = await _graph_session_ids(session)
        # The graph keeps the id in the form it was written; Postgres and the scope hold the
        # normalised form. Every step below works on the stored form of the ids that match.
        rows_raw = {raw: rows[norm] for raw, norm in graph_ids.items() if norm in rows}
        scope = (
            None
            if scope_set is None
            else sorted(raw for raw, norm in graph_ids.items() if norm in scope_set)
        )
        known_raw = sorted(rows_raw)
        if apply:
            await _preflight(
                session,
                known_raw,
                scope,
                max_unowned_turns=max_unowned_turns,
                seed_entities=seed_entities,
            )

        already_set = 0
        for rec in await (
            await session.run(
                "MATCH (t:Turn) WHERE t.user_id IS NOT NULL "
                "RETURN t.session_id AS sid, count(t) AS n"
            )
        ).data():
            if scope is None or rec["sid"] in scope:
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
            sid = str(rec["sid"]) if rec["sid"] is not None else None
            if scope is not None and sid not in scope:
                continue
            row = rows_raw.get(sid) if sid else None
            if sid is None or row is None:
                no_session += rec["n"]
                continue
            matched += rec["n"]
            pairs.append((sid, row[0]))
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
            for sid, (uid, vis) in sorted(rows_raw.items())
            if scope is None or sid in scope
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
        # Nodes of a session that has no row in Postgres: the mark of their own user when the
        # node has one (the Turn.user_id of a turn that was written with it), else nobody.
        own_params = {"known": known_raw, "scope": scope, "nil": _NIL_UUID, "unowned": UNOWNED_MARK}
        turns_by_own_user = 0
        turns_unowned = 0
        for unowned_only in (False, True):
            mark = _OWN_MARK.format(a="t")
            kind = "= $unowned" if unowned_only else "<> $unowned"
            n = await _count_or_write(
                session,
                "MATCH (t:Turn)\nWHERE NOT coalesce(t.session_id, '') IN $known\n"
                "  AND ($scope IS NULL OR t.session_id IN $scope)\n"
                f"WITH t, {mark} AS mark\nWHERE mark {kind} AND (t.visibility IS NULL OR t.visibility <> mark)\n",
                _KEEP_OLD.format(a="t", mark="mark"),
                apply=apply,
                **own_params,
            )
            if unowned_only:
                turns_unowned = n
            else:
                turns_by_own_user = n
        sessions_marked += await _count_or_write(
            session,
            "MATCH (s:Session)\nWHERE NOT coalesce(s.session_id, '') IN $known\n"
            "  AND ($scope IS NULL OR s.session_id IN $scope)\n"
            f"WITH s, {_OWN_MARK.format(a='s')} AS mark\n"
            "WHERE s.visibility IS NULL OR s.visibility <> mark\n",
            _KEEP_OLD.format(a="s", mark="mark"),
            apply=apply,
            **own_params,
        )

        # Step 3: entities. An entity takes the mark of the turn that wrote its current
        # description (the newest EntityDescriptionVersion names it), else of the turn that
        # created it, else of the first turn that discusses it. In a dry run the turns carry
        # the old mark, so the entity count of a dry run is a lower bound; the apply run decides.
        source = (
            "MATCH (e:Entity) WHERE e.user_id IS NULL\n"
            "OPTIONAL MATCH (e)-[:HAD_DESCRIPTION]->(v:EntityDescriptionVersion)\n"
            "  WHERE v.source_trace_id IS NOT NULL\n"
            "WITH e, v ORDER BY v.valid_to DESC\n"
            "WITH e, head(collect(v)) AS last_v\n"
            "OPTIONAL MATCH (wt:Turn {turn_id: last_v.source_trace_id})\n"
            "OPTIONAL MATCH (ot:Turn {turn_id: e.originating_trace_id})\n"
            "OPTIONAL MATCH (e)<-[:DISCUSSES]-(dt:Turn)\n"
            "WITH e, wt, ot, dt ORDER BY dt.timestamp\n"
            "WITH e, wt, ot, head(collect(dt)) AS first_dt\n"
            "WITH e, ot, coalesce(wt, ot, first_dt) AS src\n"
        )
        entities_marked = await _count_or_write(
            session,
            source + "WHERE src IS NOT NULL AND src.visibility IS NOT NULL\n"
            "  AND (e.visibility IS NULL OR e.visibility <> src.visibility)\n"
            "  AND ($scope IS NULL OR src.session_id IN $scope)\n",
            _KEEP_OLD.format(a="e", mark="src.visibility"),
            apply=apply,
            scope=scope,
        )
        # The user of the first turn keeps the first description under their own mark.
        entities_split = await _count_or_write(
            session,
            source + "WHERE ot IS NOT NULL AND ot.visibility IS NOT NULL\n"
            "  AND ot.visibility <> $unowned AND e.visibility IS NOT NULL\n"
            "  AND ot.visibility <> e.visibility\n"
            "  AND ($scope IS NULL OR ot.session_id IN $scope)\n"
            "  AND NOT (e)-[:HAS_MARK_DESCRIPTION]->(:EntityMarkDescription "
            "{visibility: ot.visibility})\n"
            "MATCH (e)-[:HAD_DESCRIPTION]->(v:EntityDescriptionVersion)\n"
            "WITH e, ot, v ORDER BY v.valid_to ASC\n"
            "WITH e, ot, head(collect(v)) AS first_v\n"
            "WHERE first_v.text IS NOT NULL AND first_v.text <> ''\n",
            "MERGE (e)-[:HAS_MARK_DESCRIPTION]->(d:EntityMarkDescription "
            "{visibility: ot.visibility})\n"
            "ON CREATE SET d.text = first_v.text, d.confidence = first_v.confidence,\n"
            "              d.set_at = datetime(), d.backfilled = true\n",
            apply=apply,
            scope=scope,
            unowned=UNOWNED_MARK,
        )
        entities_orphan = 0
        entities_seed = 0
        entities_open = 0
        if scope is None:
            entities_orphan = await _count_or_write(session, _ORPHAN_MATCH, "", apply=False)
            if seed_entities is not None:
                entities_seed = await _count_or_write(
                    session,
                    _ORPHAN_MATCH,
                    _KEEP_OLD.format(a="e", mark="'group'"),
                    apply=apply,
                )
                entities_orphan -= entities_seed if apply else 0
            entities_open = await _count_or_write(
                session,
                "MATCH (e:Entity) WHERE e.visibility IN ['group', 'public']\n"
                "  AND NOT (e)<-[:DISCUSSES]-(:Turn)\n",
                "",
                apply=False,
            )
        entities_unmarked = 0
        if scope is None:
            entities_unmarked = await _count_or_write(
                session, "MATCH (e:Entity) WHERE e.visibility IS NULL\n", "", apply=False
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
        stance_match = (
            "MATCH (o:Person {is_owner: true})-[s:HAS_STANCE]->(c:Entity)\n"
            "MATCH (t:Turn {turn_id: s.trace_id})\n"
            "WHERE t.user_id IS NOT NULL AND t.user_id <> o.user_id\n"
            "  AND ($scope IS NULL OR t.session_id IN $scope)\n"
        )
        stances_unmoved = await _count_or_write(
            session,
            stance_match
            + "OPTIONAL MATCH (u:Person {user_id: t.user_id})\nWITH s, u WHERE u IS NULL\n",
            "",
            apply=False,
            scope=scope,
        )
        moved_pairs: list[dict[str, Any]] = []
        if apply:
            moved_pairs = await (
                await session.run(
                    stance_match + "MATCH (u:Person {user_id: t.user_id})\n"
                    "RETURN DISTINCT o.user_id AS owner, u.user_id AS other, c.name AS target",
                    scope=scope,
                )
            ).data()
        stances_moved = await _count_or_write(
            session,
            stance_match + "MATCH (u:Person {user_id: t.user_id})\n",
            "CREATE (u)-[n:HAS_STANCE]->(c)\n"
            "SET n = properties(s), n.moved_from_owner = true\n"
            "DELETE s\n",
            apply=apply,
            scope=scope,
        )
        stances_reopened = 0
        for pair in moved_pairs:
            stances_reopened += await _rechain(
                session, pair["owner"], pair["other"], pair["target"]
            )

    return BackfillReport(
        applied=apply,
        already_set=already_set,
        matched=matched,
        no_session=no_session,
        users=len({uid for _, uid in pairs}),
        written=written,
        turns_marked=turns_marked + turns_by_own_user + turns_unowned,
        turns_unowned=turns_unowned,
        turns_by_own_user=turns_by_own_user,
        sessions_marked=sessions_marked,
        entities_marked=entities_marked,
        entities_split=entities_split,
        entities_orphan=entities_orphan,
        entities_seed=entities_seed,
        entities_unmarked=entities_unmarked,
        entities_open_without_turn=entities_open,
        facts_marked=facts_marked,
        stances_moved=stances_moved,
        stances_unmoved=stances_unmoved,
        stances_reopened=stances_reopened,
    )


async def _rechain(session: AsyncSession, owner: str, other: str, target: str) -> int:
    """Reopen the stances that a moved stance had superseded, on both nodes of one target.

    Before FRE-674 one node held the stances of every user, so a stance of user B ended the
    current stance of the owner for the same target (and the other way). After the move, a stance
    whose ``valid_to`` is the ``valid_from`` of an edge that now sits on the other node takes the
    ``valid_from`` of the next stance of its own node as ``valid_to``, or becomes current. The old
    values stay in ``valid_to_before`` and ``invalid_at_before`` for ``--revert``.

    Args:
        session: An open Neo4j session.
        owner: The user id of the owner node.
        other: The user id of the node that received the moved stances.
        target: The name of the target entity.

    Returns:
        The number of edges whose validity changed.
    """
    edges: dict[str, list[dict[str, Any]]] = {}
    for uid in (owner, other):
        edges[uid] = await (
            await session.run(
                "MATCH (:Person {user_id: $uid})-[s:HAS_STANCE]->(:Entity {name: $target})\n"
                "WHERE s.valid_from IS NOT NULL\n"
                "RETURN elementId(s) AS id, s.valid_from AS vf, s.valid_to AS vt, "
                "s.invalid_at AS ia, s.extracted_at AS ex ORDER BY s.valid_from",
                uid=uid,
                target=target,
            )
        ).data()
    changed = 0
    for uid, mine in edges.items():
        theirs = {e["vf"] for k, v in edges.items() if k != uid for e in v}
        for i, edge in enumerate(mine):
            if edge["vt"] is None or edge["vt"] not in theirs:
                continue
            nxt = next((n for n in mine[i + 1 :] if n["vf"] > edge["vf"]), None)
            new_vt = nxt["vf"] if nxt else None
            new_ia = None if nxt is None else (edge["ia"] or nxt["ex"] or nxt["vf"])
            if new_vt == edge["vt"] and new_ia == edge["ia"]:
                continue
            await session.run(
                "MATCH ()-[s:HAS_STANCE]->() WHERE elementId(s) = $id\n"
                "SET s.valid_to_before = coalesce(s.valid_to_before, coalesce(s.valid_to, $none)),\n"
                "    s.invalid_at_before = coalesce(s.invalid_at_before, coalesce(s.invalid_at, $none)),\n"
                "    s.valid_to = $vt, s.invalid_at = $ia",
                id=edge["id"],
                none=_NO_VALUE,
                vt=new_vt,
                ia=new_ia,
            )
            changed += 1
    return changed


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
    parser.add_argument(
        "--max-unowned-turns",
        type=int,
        default=None,
        help="Required with --apply. Stop before any write when more turns than this "
        "would get private:none (no session row and no user_id).",
    )
    parser.add_argument(
        "--seed-entities",
        type=int,
        default=None,
        help="Mark the entities with no origin, no mark and no turn as group, when their "
        "count is exactly this number (read it in the dry run first).",
    )
    args = parser.parse_args(argv)
    if args.apply and args.max_unowned_turns is None:
        parser.error("--apply needs --max-unowned-turns N (read the count in the dry run)")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint.

    Args:
        argv: Arguments, or ``None`` for ``sys.argv``.

    Returns:
        0 on success, 1 on failure or a safety stop.
    """
    args = _parse_args(argv)
    try:
        report = asyncio.run(
            run_backfill(
                apply=args.apply,
                revert=args.revert,
                batch_sessions=args.batch_sessions,
                max_unowned_turns=args.max_unowned_turns,
                seed_entities=args.seed_entities,
            )
        )
    except BackfillAbortError as e:
        log.error("turn_user_id_backfill_stopped")
        sys.stderr.write(f"BACKFILL STOPPED: {e}\n")
        return 1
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
        f"  turns marked:             {report.turns_marked} "
        f"(no session row, own user: {report.turns_by_own_user}; no owner: {report.turns_unowned})\n"
        f"  sessions marked:          {report.sessions_marked}\n"
        f"  entities marked:          {report.entities_marked}\n"
        f"  entities split (2 marks): {report.entities_split}\n"
        f"  entities with no origin and no turn: {report.entities_orphan}"
        f" (set to group: {report.entities_seed})\n"
        f"  entities group/public with no turn:  {report.entities_open_without_turn}\n"
        f"  entities left unmarked:   {report.entities_unmarked}\n"
        f"  facts marked:             {report.facts_marked}\n"
        f"  stances moved:            {report.stances_moved}\n"
        f"  stances not movable:      {report.stances_unmoved}\n"
        f"  stances reopened:         {report.stances_reopened}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
