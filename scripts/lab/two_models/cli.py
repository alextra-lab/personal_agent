"""Commands of driver 1: ``render``, ``check``, ``dry-run`` and ``run`` (FRE-2040).

Run with ``uv run python -m scripts.lab.two_models <command>``.

* ``render``: write every prompt of a scenario to a folder, for the owner to read before a run.
* ``check``: load a scenario and run the self-checks of its keys.
* ``spend-init``: start the spend file of a scenario. A search never creates the file: a missing
  or empty one is refused once a run holds a search intent, so that a lost file cannot reset the
  spend. The first start of a run also starts it, when its log holds no search intent.
* ``dry-run``: go from phase 0 to the report with a fake call function, and write the events
  that show PAUSE, STOP, HOLD, a note with its author, a refused plan, a refused file path
  and a second start. It reaches no model server and no search provider.
* ``run``: a real run on the model server that ``--server`` names. A scenario with a
  ``search`` section makes PAID searches (Exa and Brave) under the spend guard. A real run
  needs the owner's go.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from scripts.lab.core import isolation


def _default_run_dir(name: str) -> Path:
    return Path.home() / "seshat-lab-runs" / name


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m scripts.lab.two_models")
    sub = parser.add_subparsers(dest="command", required=True)
    render = sub.add_parser("render", help="write every prompt of a scenario to a folder")
    render.add_argument("--scenario", type=Path, required=True)
    render.add_argument("--out", type=Path, required=True)
    check = sub.add_parser("check", help="load a scenario and run its self-checks")
    check.add_argument("--scenario", type=Path, required=True)
    init = sub.add_parser("spend-init", help="start the spend file of a scenario")
    init.add_argument("--scenario", type=Path, required=True)
    dry = sub.add_parser("dry-run", help="run every phase with a fake call function")
    dry.add_argument("--run-dir", type=Path, default=None)
    run = sub.add_parser("run", help="a real run on the model server")
    run.add_argument("--scenario", type=Path, required=True)
    run.add_argument("--run-dir", type=Path, default=None)
    run.add_argument("--server", required=True, help="origin of the model server, no /v1")
    run.add_argument("--lock-file", type=Path, required=True, help="the lock of the Mac")
    run.add_argument("--phase-wait", type=float, default=600.0)
    return parser


def _render(scenario: Path, out: Path) -> int:
    from scripts.lab.core.wire import Catalog  # noqa: PLC0415
    from scripts.lab.two_models.scenario import load_scenario  # noqa: PLC0415
    from scripts.lab.two_models.view import render_all, view_parts  # noqa: PLC0415

    loaded = load_scenario(scenario)
    written = render_all(view_parts(loaded, Catalog()), out)
    print(f"wrote {len(written)} prompts to {out}")
    return 0


def _check(scenario: Path) -> int:
    from scripts.lab.two_models.scenario import load_scenario  # noqa: PLC0415

    loaded = load_scenario(scenario)
    sizes = {k: len(v) for k, v in loaded.tasks.items()}
    print(f"scenario {loaded.scenario.name}: tasks {sizes}, hash {loaded.digest[:12]}")
    return 0


def _spend_init(scenario: Path) -> int:
    from scripts.lab.core.spend import SpendLedger  # noqa: PLC0415
    from scripts.lab.two_models.scenario import load_scenario  # noqa: PLC0415

    search = load_scenario(scenario).scenario.search
    if search is None:
        print("the scenario has no search section")
        return 2
    created = SpendLedger(search.spend_file, lambda: datetime.now(UTC)).init()
    print(f"spend file {'started' if created else 'was started before'}: {search.spend_file}")
    return 0


def _dry_run(run_dir: Path) -> int:
    from scripts.lab.two_models.dry import run_scripted_dry  # noqa: PLC0415

    result = asyncio.run(run_scripted_dry(run_dir))
    print(json.dumps(result, indent=1))
    return 0


def _real_run(args: argparse.Namespace) -> int:
    from scripts.lab.core.locks import FileLock  # noqa: PLC0415
    from scripts.lab.core.wire import HttpCallFn  # noqa: PLC0415
    from scripts.lab.two_models.app import execute  # noqa: PLC0415
    from scripts.lab.two_models.scenario import load_scenario  # noqa: PLC0415
    from scripts.lab.two_models.search import provider_search  # noqa: PLC0415

    name = load_scenario(args.scenario).scenario.name
    run_dir = args.run_dir or _default_run_dir(name)
    with FileLock(args.lock_file, "the Mac"):
        reason = asyncio.run(
            execute(
                run_dir,
                args.scenario,
                HttpCallFn(args.server),
                sleep=asyncio.sleep,
                clock=lambda: datetime.now(UTC),
                dry=False,
                phase_wait_s=args.phase_wait,
                search_fn=provider_search,
            )
        )
    print(f"run ended: {reason}. Run folder: {run_dir}")
    return 3 if reason == "stop" else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run a command.

    Args:
        argv: The arguments. ``None`` reads ``sys.argv``.

    Returns:
        The exit code: 0 on success, 3 when the owner's STOP file ended the run.
    """
    args = _parser().parse_args(argv)
    run_dir = getattr(args, "run_dir", None)
    isolation.apply((run_dir / "seshat-logs") if run_dir else None)
    if args.command == "render":
        return _render(args.scenario, args.out)
    if args.command == "check":
        return _check(args.scenario)
    if args.command == "spend-init":
        return _spend_init(args.scenario)
    if args.command == "dry-run":
        return _dry_run(args.run_dir or _default_run_dir("dry-run"))
    return _real_run(args)


if __name__ == "__main__":
    sys.exit(main())
