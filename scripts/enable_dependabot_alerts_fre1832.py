#!/usr/bin/env python3
"""One-time step: turn on Dependabot alerts for the existing job repo (FRE-1832, AC-2).

Seshat turns on Dependabot alerts for each new job repo when it creates the repo
(``GitHubAppHost.create_private_repo``). The repo that existed before FRE-1832 gets the same once,
with this script. The decision is option c of FRE-1832 (ADR-0159 note of 2026-12-06): alerts only,
no Dependabot security-update pull requests, no ``dependabot.yml``, no workflow.

Both calls use the dev-agent GitHub App and the permission that it holds already (GitHub docs,
"Permissions required for GitHub Apps"): ``PUT /repos/{owner}/{repo}/vulnerability-alerts`` needs
Administration write, and ``GET`` on the same path needs Administration read. The script never
changes the App.

The default mode is a **dry run**. It makes one read per repo (``GET``, 204 is on, 404 is off),
prints the state and writes nothing. ``--apply`` turns the alerts on for a repo that has them off,
then reads again and reports whether the read shows them on. A re-run is safe: a repo that has the
alerts on is not called again.

Usage::

    uv run python -m scripts.enable_dependabot_alerts_fre1832                   # dry run
    uv run python -m scripts.enable_dependabot_alerts_fre1832 --apply
    uv run python -m scripts.enable_dependabot_alerts_fre1832 --repo NAME [--repo ...]

``--repo`` replaces the default list (the one existing repo).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from typing import Protocol

from personal_agent.dev_agent.github_app import REPO_NAME

#: The repo that existed before FRE-1832. Each later repo gets the alerts when it is created.
DEFAULT_REPOS: tuple[str, ...] = ("script-akamai-appsec-inventory-ba429b51",)


class AlertsHost(Protocol):
    """What the script needs of GitHub: :class:`GitHubAppHost` in production."""

    async def dependabot_alerts_enabled(self, name: str) -> bool:
        """Return whether the alerts of the repo are on."""
        ...

    async def enable_dependabot_alerts(self, name: str) -> None:
        """Turn on the alerts of the repo."""
        ...


def check_repo(name: str) -> str:
    """Check one repo name before any call is made.

    Args:
        name: The repo name.

    Returns:
        The same name.

    Raises:
        ValueError: If the name is not a dev-agent repo name.
    """
    if not REPO_NAME.match(name):
        raise ValueError(f"{name!r} is not a dev-agent repo name")
    return name


async def run(host: AlertsHost, repos: Sequence[str], *, apply: bool) -> tuple[list[str], bool]:
    """Read the alerts of each repo and, with ``apply``, turn them on.

    Args:
        host: GitHub.
        repos: The repo names.
        apply: ``False`` for a dry run: only reads are made.

    Returns:
        The lines to print, and whether every repo is fine.

    Raises:
        ValueError: If a name is not a dev-agent repo name. No call was made.
    """
    for name in repos:
        check_repo(name)
    lines: list[str] = []
    ok = True
    for name in repos:
        try:
            if await host.dependabot_alerts_enabled(name):
                lines.append(f"{name}: alerts are on already")
            elif not apply:
                lines.append(f"{name}: alerts are off; --apply turns them on")
            else:
                await host.enable_dependabot_alerts(name)
                if await host.dependabot_alerts_enabled(name):
                    lines.append(f"{name}: alerts were off; enabled; read shows them on")
                else:
                    ok = False
                    lines.append(f"{name}: FAILED the alerts are still off after the call")
        except Exception as exc:  # noqa: BLE001 - report each failure and go on with the rest
            ok = False
            lines.append(f"{name}: FAILED {type(exc).__name__}: {exc}")
    return lines, ok


async def _amain(args: argparse.Namespace) -> int:
    from personal_agent.dev_agent.gateway import github_config  # noqa: PLC0415
    from personal_agent.dev_agent.github_app import GitHubAppHost  # noqa: PLC0415
    from personal_agent.security import create_guarded_http_client  # noqa: PLC0415

    repos = tuple(args.repo) if args.repo else DEFAULT_REPOS
    for name in repos:
        check_repo(name)
    github = github_config()
    if github is None:
        print("The AGENT_DEV_AGENT_GITHUB_* settings are not all set.", file=sys.stderr)
        return 2
    if not args.apply:
        print("DRY RUN: only reads are made. Add --apply to turn the alerts on.")
    http = create_guarded_http_client()
    try:
        lines, ok = await run(GitHubAppHost(github, http), repos, apply=args.apply)
    finally:
        await http.aclose()
    print("\n".join(lines))
    return 0 if ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    """Run the script.

    Args:
        argv: The arguments. ``None`` reads ``sys.argv``.

    Returns:
        The exit code: 0 when every repo is fine, 1 when one is not, 2 for a missing setting.
    """
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--apply", action="store_true", help="turn the alerts on (default: dry run)"
    )
    parser.add_argument(
        "--repo",
        action="append",
        metavar="NAME",
        help="a repo name; give it once per repo. It replaces the default list.",
    )
    try:
        return asyncio.run(_amain(parser.parse_args(argv)))
    except ValueError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
