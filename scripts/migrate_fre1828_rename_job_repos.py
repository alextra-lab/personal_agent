#!/usr/bin/env python3
"""One-time rename of the first dev-agent repos to the naming convention (FRE-1828, decision 3).

Before FRE-1828 every job repo was ``page-<8 hex of the job id>``. The convention is
``<type>-<name>-<8 hex of the job id>`` (``type`` is page, app, script or lib). This script renames
each listed repo on GitHub, through the dev-agent GitHub App, and updates ``dev_jobs.repo`` in the
same step, so a fix of an old artifact still finds its repo. GitHub keeps a redirect from the old
name.

The rename also sets the repo description (the building job's first task line, its id and the date).
Per repo, one database transaction: ``UPDATE dev_jobs SET repo = <new> WHERE repo = <old>``, then
the rename on GitHub, then the commit. A failed rename rolls the update back. A re-run is safe:
a repo that has the new name on GitHub already is not renamed again, and only the update runs.

The default mode is a **dry run**. It reads ``dev_jobs`` only, prints each proposed rename with the
first line of the building job's task, and writes nothing and calls no GitHub API. ``--apply``
does the renames. Master reviews the names with the owner first.

The App needs ``administration: write`` for the rename. Creating a repo needs the same
permission, and the App holds it already (GitHub docs, "Permissions required for GitHub Apps":
``PATCH /repos/{owner}/{repo}`` needs Administration write). The script never changes the App.

Usage::

    uv run python -m scripts.migrate_fre1828_rename_job_repos                 # dry run
    uv run python -m scripts.migrate_fre1828_rename_job_repos --apply
    uv run python -m scripts.migrate_fre1828_rename_job_repos --rename OLD=NEW [--rename ...]

``--rename`` replaces the proposed list. The names on the list were proposed from each task text
and are not final until the owner confirms them.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC
from typing import Literal, Protocol

import asyncpg  # type: ignore[import-untyped]

from personal_agent.dev_agent.github_app import CONVENTION_NAME, REPO_NAME, repo_description
from personal_agent.dev_agent.jobs import ACTIVE_STATES
from personal_agent.telemetry import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class Rename:
    """One repo to rename.

    Attributes:
        old: The current name, ``page-<8 hex>``.
        new: The convention name. It ends with the same 8 hex.
    """

    old: str
    new: str


#: Proposed from each task text; the owner confirms them before ``--apply``. The third task
#: enumerates Akamai AppSec configurations.
PROPOSED: tuple[Rename, ...] = (
    Rename("page-35bf5246", "page-click-counter-35bf5246"),
    Rename("page-6d94d440", "script-akamai-threat-scan-6d94d440"),
    Rename("page-deb61752", "script-akamai-appsec-configs-deb61752"),
)

Outcome = Literal["renamed", "already_renamed", "already_done"]

_ACTIVE = sorted(state.value for state in ACTIVE_STATES)


class RenameHost(Protocol):
    """What the script needs of GitHub: :class:`GitHubAppHost` in production."""

    async def rename_repo(
        self, old: str, new: str, description: str | None = None
    ) -> Literal["renamed", "already_renamed"]:
        """Rename the repo ``old`` to ``new`` and set its description, or report ``new``."""
        ...


class RenameError(Exception):
    """A rename that was refused or failed. The message says why and holds no secret."""


def check_rename(rename: Rename) -> None:
    """Check one pair before any call is made.

    Args:
        rename: The pair.

    Raises:
        RenameError: If the old name is not a dev-agent repo name, the new name does not follow
            the convention, or the two names end with different job ids.
    """
    if not REPO_NAME.match(rename.old):
        raise RenameError(f"{rename.old!r} is not a dev-agent repo name")
    if not CONVENTION_NAME.match(rename.new):
        raise RenameError(f"{rename.new!r} does not follow <type>-<name>-<8 hex>")
    if rename.old[-8:] != rename.new[-8:]:
        raise RenameError(f"{rename.old} and {rename.new} end with different job ids")
    if rename.old == rename.new:
        raise RenameError(f"{rename.old} is already the new name")


def parse_pairs(pairs: Sequence[str]) -> tuple[Rename, ...]:
    """Parse ``OLD=NEW`` command-line pairs.

    Args:
        pairs: The values of ``--rename``.

    Returns:
        The renames, in order.

    Raises:
        RenameError: If a value has no ``=``.
    """
    renames = []
    for pair in pairs:
        old, sep, new = pair.partition("=")
        if not sep:
            raise RenameError(f"--rename needs OLD=NEW, not {pair!r}")
        renames.append(Rename(old, new))
    return tuple(renames)


async def review(pool: asyncpg.Pool, renames: Sequence[Rename]) -> list[str]:
    """Read the jobs of each repo and describe what ``--apply`` would do. Writes nothing.

    Args:
        pool: A pool on the gateway's database.
        renames: The renames.

    Returns:
        The lines to print. A line that starts with ``PROBLEM`` blocks ``--apply``.
    """
    lines: list[str] = []
    active = await pool.fetch(
        "SELECT id, state FROM dev_jobs WHERE state = ANY($1::text[])", _ACTIVE
    )
    for job in active:
        lines.append(f"PROBLEM job {job['id']} is active ({job['state']}): wait for it to end")
    for rename in renames:
        try:
            check_rename(rename)
        except RenameError as exc:
            lines.append(f"PROBLEM {exc}")
            continue
        rows = await pool.fetch(
            """
            SELECT id, repo, state, mode, task_text FROM dev_jobs
             WHERE repo = ANY($1::text[]) OR replace(id::text, '-', '') LIKE $2
             ORDER BY created_at
            """,
            [rename.old, rename.new],
            rename.old[-8:] + "%",
        )
        builder = next((r for r in rows if r["id"].hex.startswith(rename.old[-8:])), None)
        lines.append(f"{rename.old} -> {rename.new}")
        if builder is None:
            lines.append(f"  PROBLEM no job has an id that starts with {rename.old[-8:]}")
            continue
        first = next((ln.strip() for ln in builder["task_text"].splitlines() if ln.strip()), "")
        lines.append(f"  task: {first[:160]}")
        on_old = [r for r in rows if r["repo"] == rename.old]
        on_new = [r for r in rows if r["repo"] == rename.new]
        lines.append(
            f"  jobs on the old name: {len(on_old)} ({', '.join(sorted({r['state'] for r in on_old})) or '-'}), "
            f"on the new name: {len(on_new)}"
        )
        if not on_old and not on_new:
            lines.append("  PROBLEM no job holds either name in dev_jobs.repo")
        if any(r["state"] in _ACTIVE for r in on_old):
            lines.append("  PROBLEM a job on this repo is active: wait for it to end")
    return lines


async def apply_rename(pool: asyncpg.Pool, host: RenameHost, rename: Rename) -> Outcome:
    """Rename one repo and update ``dev_jobs.repo`` in one transaction.

    Args:
        pool: A pool on the gateway's database.
        host: GitHub.
        rename: The pair.

    Returns:
        ``renamed``, ``already_renamed`` (GitHub had the new name, the database is updated now),
        or ``already_done`` (the database holds the new name only, nothing was called).

    Raises:
        RenameError: If the pair is invalid, a job on the repo is active, or no job holds either
            name.
        DevAgentRepoError: If GitHub refuses the rename. The database update is rolled back.
    """
    check_rename(rename)
    async with pool.acquire() as conn, conn.transaction():
        rows = await conn.fetch(
            """
            SELECT id, repo, state, task_text, created_at FROM dev_jobs
             WHERE repo = ANY($1::text[]) FOR UPDATE
            """,
            [rename.old, rename.new],
        )
        on_old = [r for r in rows if r["repo"] == rename.old]
        if not on_old:
            if any(r["repo"] == rename.new for r in rows):
                return "already_done"
            raise RenameError(f"no job holds {rename.old} or {rename.new} in dev_jobs.repo")
        if any(r["state"] in _ACTIVE for r in on_old):
            raise RenameError(f"a job on {rename.old} is active: wait for it to end")
        await conn.execute("UPDATE dev_jobs SET repo = $2 WHERE repo = $1", rename.old, rename.new)
        # The convention's description (AC-3): the building job's first task line, its id and the
        # date of its creation.
        builder = next((r for r in rows if r["id"].hex.startswith(rename.old[-8:])), None)
        description = (
            None
            if builder is None
            else repo_description(
                builder["task_text"], builder["id"], builder["created_at"].astimezone(UTC).date()
            )
        )
        outcome = await host.rename_repo(rename.old, rename.new, description)
        log.info(
            "dev_agent_repo_rename_applied",
            old=rename.old,
            new=rename.new,
            outcome=outcome,
            jobs=len(on_old),
            trace_id=None,
        )
        return outcome


async def run(
    pool: asyncpg.Pool, host: RenameHost | None, renames: Sequence[Rename], *, apply: bool
) -> tuple[list[str], bool]:
    """Review or apply the renames.

    Args:
        pool: A pool on the gateway's database.
        host: GitHub. ``None`` for a dry run.
        renames: The renames.
        apply: ``False`` for a dry run: nothing is written and GitHub is not called.

    Returns:
        The lines to print, and whether every rename was fine.
    """
    lines = await review(pool, renames)
    if not apply or any("PROBLEM" in line for line in lines):
        # ``--apply`` makes the same checks as the dry run, and stops on any problem line.
        return lines, not any("PROBLEM" in line for line in lines)
    assert host is not None
    lines, ok = [], True
    for rename in renames:
        try:
            outcome = await apply_rename(pool, host, rename)
            lines.append(f"{rename.old} -> {rename.new}: {outcome}")
        except Exception as exc:  # noqa: BLE001 - report each failure and go on with the rest
            ok = False
            lines.append(f"{rename.old} -> {rename.new}: FAILED {type(exc).__name__}: {exc}")
    return lines, ok


async def _amain(args: argparse.Namespace) -> int:
    from personal_agent.config import settings  # noqa: PLC0415
    from personal_agent.dev_agent.gateway import github_config  # noqa: PLC0415
    from personal_agent.dev_agent.github_app import GitHubAppHost  # noqa: PLC0415
    from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn  # noqa: PLC0415
    from personal_agent.security import create_guarded_http_client  # noqa: PLC0415

    renames = parse_pairs(args.rename) if args.rename else PROPOSED
    pool = await asyncpg.create_pool(
        _normalize_asyncpg_dsn(settings.database_url), min_size=1, max_size=2
    )
    http = None
    try:
        host: RenameHost | None = None
        if args.apply:
            github = github_config()
            if github is None:
                print("The AGENT_DEV_AGENT_GITHUB_* settings are not all set.", file=sys.stderr)
                return 2
            http = create_guarded_http_client()
            host = GitHubAppHost(github, http)
        else:
            print("DRY RUN: nothing is written, and GitHub is not called. Add --apply to rename.")
        lines, ok = await run(pool, host, renames, apply=args.apply)
        print("\n".join(lines))
        return 0 if ok else 1
    finally:
        if http is not None:
            await http.aclose()
        await pool.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the script.

    Args:
        argv: The arguments. ``None`` reads ``sys.argv``.

    Returns:
        The exit code: 0 when every rename is fine, 1 when one is not, 2 for a missing setting.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="rename (the default is a dry run)")
    parser.add_argument(
        "--rename",
        action="append",
        metavar="OLD=NEW",
        help="a rename; give it once per repo. It replaces the proposed list.",
    )
    try:
        return asyncio.run(_amain(parser.parse_args(argv)))
    except RenameError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
