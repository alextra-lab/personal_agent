"""Measure the wait on the turn after a tool turn (FRE-1990, PR 2, part 1).

Run from the repository root, as one command::

    uv run python -u -m scripts.eval.fre1990.measure_wait --polite PATH_TO_polite.py
        --source CONV.json [CONV.json ...] --out RESULT.json --slot-granted

The real run sends requests to the local model. It goes through the ``polite`` wrapper, which
waits while Seshat works, and it sends one request at a time. ``--slot-granted`` says that the
owner of the model gave a slot. The tool refuses to send without it. ``--fake`` runs the whole
pipeline against a model of the cache and sends nothing.

The tool reads conversation files from the paths that you give. It writes numbers and ids to
``--out``, which must lie outside the repository. It holds no conversation text.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from collections.abc import Sequence
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

#: The loopback address of the model router on the VPS (the probes use the same one).
DEFAULT_URL = "http://127.0.0.1:8600/v1/chat/completions"
_REPO_ROOT = Path(__file__).resolve().parents[3]
#: No model run from this time until the owner says that the model is back (owner, 2026-12-24).
_QUIET_FROM = time(21, 30)
_QUIET_UNTIL = time(6, 0)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments, or ``None`` for ``sys.argv``.

    Returns:
        The namespace.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--source", nargs="+", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--polite", type=Path, help="path of polite.py (required for a real run)")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--sizes", type=int, nargs="+", default=[7_500, 14_000, 31_000])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument(
        "--arms", nargs="+", default=["today", "kept", "a_prefill", "b_preserve", "c_exact"]
    )
    parser.add_argument("--no-plain", action="store_true")
    parser.add_argument(
        "--delays-min", type=int, nargs="*", default=[6, 30], help="pauses of the delay cells"
    )
    parser.add_argument("--delay-runs", type=int, default=2)
    parser.add_argument("--delay-size", type=int, default=14_000)
    parser.add_argument(
        "--stop-at", default="21:15", help="UTC time (HH:MM) after which no request is sent"
    )
    parser.add_argument("--start-file", type=Path, help="JSON with system_prompt and tools")
    parser.add_argument("--a-max-tokens", type=int, default=1)
    parser.add_argument("--fake", action="store_true", help="use the model of the cache")
    parser.add_argument("--slot-granted", action="store_true")
    parser.add_argument("--qwen-is-back", action="store_true")
    return parser.parse_args(argv)


def check_real_run_allowed(args: argparse.Namespace, now: datetime | None = None) -> str | None:
    """Tell why a real run must not start.

    Args:
        args: The parsed arguments.
        now: The time to test, or ``None`` for the current time.

    Returns:
        The reason, or ``None`` when the run may start.
    """
    if args.fake:
        return None
    if not args.slot_granted:
        return "a real run needs --slot-granted: ask the owner of the model for a slot first"
    if args.polite is None:
        return "a real run needs --polite PATH: every request must wait while Seshat works"
    current = (now or datetime.now(timezone.utc)).time()
    quiet = current >= _QUIET_FROM or current < _QUIET_UNTIL
    if quiet and not args.qwen_is_back:
        return "no model run from 21:30 UTC until the owner says that the model is back"
    return None


def _load_polite(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("polite", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check_out_path(out: Path) -> None:
    resolved = out.resolve()
    if resolved == _REPO_ROOT or _REPO_ROOT in resolved.parents:
        raise SystemExit("--out must lie outside the repository")


async def run(args: argparse.Namespace) -> int:
    """Run the measurement.

    Args:
        args: The parsed arguments.

    Returns:
        The exit code.
    """
    from scripts.eval.fre1990 import offline, wait
    from scripts.eval.fre1990.fake_model import FakeModel
    from scripts.eval.fre1990.stream import http_sender
    from scripts.eval.fre1990.wire import build_body, load_catalog

    config = wait.WaitConfig(
        sizes=tuple(args.sizes),
        runs=args.runs,
        arms=tuple(args.arms),
        include_plain=not args.no_plain,
        a_max_tokens=args.a_max_tokens,
        delays_s=tuple(m * 60 for m in args.delays_min),
        delay_runs=args.delay_runs,
        delay_size=args.delay_size,
    )
    corpus = wait.load_corpus(args.source)
    catalog = load_catalog()
    start: offline.CapturedRequest | None = None
    if args.start_file is not None:
        data = json.loads(args.start_file.read_text(encoding="utf-8"))
        start = offline.CapturedRequest(
            messages=[], system_prompt=data["system_prompt"], tools=data["tools"]
        )
    if args.fake:
        send: Any = FakeModel()
    else:
        polite = _load_polite(args.polite)
        send = wait.with_waited(polite.wrap(http_sender(args.url)), lambda: float(polite.waited))
    plans = wait.plan_runs(config)
    delayed = wait.plan_delayed(config) if config.delays_s else []
    print(
        f"plan: {len(plans)} runs, sizes {list(config.sizes)}, arms {list(config.arms)}; "
        f"{len(delayed)} delay runs, pauses {list(config.delays_s)} s",
        flush=True,
    )
    deadline = None if args.fake else _deadline(args.stop_at)

    warm = await _warm_start(config, corpus, catalog, send, start, build_body, wait)
    records: list[Any] = []

    def _save() -> None:
        document = wait.records_to_json(config, records)
        document["warm_start"] = warm
        args.out.write_text(json.dumps(document, indent=1), encoding="utf-8")

    for number, plan in enumerate(plans, 1):
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            print(f"stop: it is past {args.stop_at} UTC, the run ends here", flush=True)
            break
        record = await wait.execute_run(
            plan, config, corpus, catalog, send, asyncio.to_thread, start
        )
        records.append(record)
        _print_run(number, len(plans), record)
        _save()
    if delayed:
        longest = max(config.delays_s) + 600
        if (
            deadline is not None
            and datetime.now(timezone.utc) + timedelta(seconds=longest) > deadline
        ):
            print("skip: the delay cells would end after the stop time", flush=True)
        else:
            fake_sleep = None if not args.fake else _no_sleep

            def _done(record: Any) -> None:
                records.append(record)
                _print_run(len(records), len(plans) + len(delayed), record)
                _save()

            kwargs: dict[str, Any] = {} if fake_sleep is None else {"sleep": fake_sleep}
            await wait.execute_delayed(
                delayed,
                config,
                corpus,
                catalog,
                send,
                asyncio.to_thread,
                start,
                on_done=_done,
                **kwargs,
            )
    print(wait.render_table(wait.summarise(records)), flush=True)
    return 0 if all(r.error is None for r in records) else 1


async def _no_sleep(_seconds: float) -> None:
    """Skip a pause in a fake run."""


def _deadline(stop_at: str) -> datetime:
    """Return the next UTC instant with the given ``HH:MM``, today or the day after."""
    hour, minute = (int(part) for part in stop_at.split(":"))
    now = datetime.now(timezone.utc)
    stop = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return stop if stop > now else stop + timedelta(days=1)


async def _warm_start(
    config: Any, corpus: Any, catalog: Any, send: Any, start: Any, build_body: Any, wait: Any
) -> dict[str, Any]:
    """Send one short request so that the start prompt and the tool list sit in the cache."""
    plan = wait.RunPlan("plain", 0, "today", 0)
    scenario = await wait.build_scenario(plan, config, corpus, start)
    body = await build_body(
        catalog,
        scenario.request_a[:1],
        system_prompt=scenario.system_prompt,
        tools=scenario.tools,
        max_tokens=1,
    )
    stats = await asyncio.to_thread(send, body, "fre1990-w-warm")
    names = [t["function"]["name"] for t in scenario.tools or []]
    print(f"warm start: {stats.prompt_tokens} tokens, tools {len(names)}", flush=True)
    return {"prompt_tokens": stats.prompt_tokens, "tools": names, "total_s": stats.total_s}


def _print_run(number: int, total: int, record: Any) -> None:
    plan = record.plan
    if record.error:
        print(
            f"[{number}/{total}] {plan.kind} {plan.size} {plan.arm} run {plan.run}: {record.error}"
        )
        return
    n = record.n
    print(
        f"[{number}/{total}] {plan.kind} {plan.size} {plan.arm} run {plan.run}: "
        f"{'pause ' + str(plan.delay_s // 60) + 'm ' if plan.delay_s else ''}"
        f"N ttft {n.ttft_s:.1f}s prompt {n.prompt_tokens} cached {n.cached_tokens} "
        f"diverge@{record.divergence_message}{' DISTURBED' if record.disturbed else ''}",
        flush=True,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point.

    Args:
        argv: The arguments, or ``None`` for ``sys.argv``.

    Returns:
        The exit code.
    """
    args = parse_args(argv)
    reason = check_real_run_allowed(args)
    if reason:
        print(f"refused: {reason}", file=sys.stderr)
        return 2
    _check_out_path(args.out)
    from scripts.eval.fre1990 import offline

    offline.isolate_environment()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
