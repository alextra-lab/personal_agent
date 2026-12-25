"""FRE-2001 backfill: fill ``Turn.user_id`` from ``sessions.user_id``.

Old turns have no ``user_id`` property. The message passage search reads a turn only when
``Turn.user_id`` equals the caller, so a turn with no ``user_id`` is invisible to it. This script
reads the user of each session in Postgres and writes it on the turns of that session.

Rules:
  * Dry run by default. It reads and prints counts. ``--apply`` writes.
  * It writes only where ``Turn.user_id`` is NULL, and it never changes a value that is set.
  * A turn whose session is not in Postgres (or that has no ``session_id``) stays NULL.
  * It writes in batches of sessions, one transaction each. A second run writes nothing.
  * The report holds counts only: no user id, no session id, no message text.

The credentials come from the settings of the process (``AGENT_DATABASE_URL`` for the read of
``sessions``, ``AGENT_NEO4J_*`` for the graph). The script reads nothing else from the environment.

Usage:
    uv run python -m scripts.backfill_turn_user_id            # dry run
    uv run python -m scripts.backfill_turn_user_id --apply    # write
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from uuid import UUID

from neo4j import AsyncDriver, AsyncGraphDatabase
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent.config.settings import get_settings
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

DEFAULT_BATCH_SESSIONS = 100


@dataclass(frozen=True)
class BackfillReport:
    """Counts of one run. No identifier, no text.

    Attributes:
        applied: True when the run wrote, False for a dry run.
        already_set: Turns that already have a ``user_id``. They are never touched.
        matched: Turns with no ``user_id`` whose session has a user in Postgres.
        no_session: Turns with no ``user_id`` and no session row (they stay NULL).
        users: Number of different users among the matched turns.
        written: Turns written in this run (0 for a dry run).
    """

    applied: bool
    already_set: int
    matched: int
    no_session: int
    users: int
    written: int


def _normal(session_id: object) -> str | None:
    """Return the canonical text of a session id, or None when it is not a UUID."""
    try:
        return str(UUID(str(session_id)))
    except ValueError:
        return None


async def _session_users(database_url: str) -> dict[str, str]:
    """Read ``session_id -> user_id`` for every session (read only)."""
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT session_id::text AS sid, user_id::text AS uid "
                        "FROM sessions WHERE user_id IS NOT NULL"
                    )
                )
            ).all()
    finally:
        await engine.dispose()
    return {str(r.sid): str(r.uid) for r in rows}


def _batches(items: Sequence[tuple[str, str]], size: int) -> Iterable[Sequence[tuple[str, str]]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def run_backfill(
    *,
    apply: bool = False,
    batch_sessions: int = DEFAULT_BATCH_SESSIONS,
    only_sessions: Collection[str] | None = None,
    driver: AsyncDriver | None = None,
    database_url: str | None = None,
) -> BackfillReport:
    """Count, and with ``apply`` write, the ``Turn.user_id`` backfill.

    Args:
        apply: Write the user ids. Without it the run only reads.
        batch_sessions: Sessions per write transaction.
        only_sessions: Limit the run to these session ids (a test or a pilot). ``None`` is all.
        driver: A Neo4j driver. ``None`` opens one from the settings.
        database_url: The Postgres URL for the read of ``sessions``. ``None`` takes the settings.

    Returns:
        The counts of the run.
    """
    settings = get_settings()
    users_by_session = await _session_users(database_url or settings.database_url)
    scope = {s for s in (_normal(x) for x in only_sessions) if s} if only_sessions else None

    own_driver = driver is None
    neo4j = driver or AsyncGraphDatabase.driver(
        settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
    )
    try:
        async with neo4j.session() as session:
            already_set = 0
            result = await session.run(
                "MATCH (t:Turn) WHERE t.user_id IS NOT NULL "
                "RETURN t.session_id AS sid, count(t) AS n"
            )
            for rec in await result.data():
                if scope is None or _normal(rec["sid"]) in scope:
                    already_set += rec["n"]

            matched = 0
            no_session = 0
            pairs: list[tuple[str, str]] = []
            result = await session.run(
                "MATCH (t:Turn) WHERE t.user_id IS NULL RETURN t.session_id AS sid, count(t) AS n"
            )
            for rec in await result.data():
                sid = _normal(rec["sid"]) if rec["sid"] is not None else None
                if scope is not None and sid not in scope:
                    continue
                uid = users_by_session.get(sid) if sid else None
                if uid is None:
                    no_session += rec["n"]
                    continue
                matched += rec["n"]
                pairs.append((str(rec["sid"]), uid))

            written = 0
            if apply:
                for batch in _batches(pairs, max(1, batch_sessions)):
                    result = await session.run(
                        """
                        UNWIND $pairs AS p
                        MATCH (t:Turn {session_id: p.sid})
                        WHERE t.user_id IS NULL
                        SET t.user_id = p.uid
                        RETURN count(t) AS n
                        """,
                        pairs=[{"sid": sid, "uid": uid} for sid, uid in batch],
                    )
                    wrote = await result.single()
                    written += wrote["n"] if wrote else 0
    finally:
        if own_driver:
            await neo4j.close()

    report = BackfillReport(
        applied=apply,
        already_set=already_set,
        matched=matched,
        no_session=no_session,
        users=len({uid for _, uid in pairs}),
        written=written,
    )
    log.info(
        "turn_user_id_backfill_done",
        applied=report.applied,
        already_set=report.already_set,
        matched=report.matched,
        no_session=report.no_session,
        users=report.users,
        written=report.written,
    )
    return report


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fill Turn.user_id from sessions.user_id (dry run unless --apply)."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Write the user ids. Without this flag the run only reads and prints counts.",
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
        report = asyncio.run(run_backfill(apply=args.apply, batch_sessions=args.batch_sessions))
    except Exception as e:  # noqa: BLE001 - a CLI reports any failure by type, never by value
        log.error("turn_user_id_backfill_failed", error_type=type(e).__name__)
        sys.stderr.write(f"BACKFILL FAILED: {type(e).__name__}\n")
        return 1
    mode = "APPLIED" if report.applied else "DRY RUN (nothing written; pass --apply to write)"
    sys.stdout.write(
        f"{mode}\n"
        f"  turns already set:        {report.already_set}\n"
        f"  turns matched to a user:  {report.matched}\n"
        f"  turns with no session:    {report.no_session}\n"
        f"  different users:          {report.users}\n"
        f"  turns written:            {report.written}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
