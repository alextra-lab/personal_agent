"""Replay the six probe conversations and score the answers (FRE-1990, PR 2, part 2).

Run from the repository root, as one command::

    uv run python -u -m scripts.eval.fre1990.replay_answers --stage1 PATH_TO_stage1.py
        --conv CONV.json [CONV.json ...] --out DIR --slot-granted

``stage1.py`` is the scorer of the probe study. It loads ``polite.py`` itself, so every request
waits while Seshat works. The tool builds each history with the real history code
(:mod:`scripts.eval.fre1990.replay`), asks the questions through ``stage1.ask``, and writes:

* ``DIR/<conversation>.<arm>.json``: the scored answers, the counts of the history, and for each
  needed result whether it is ``full``, a ``stub`` or ``absent`` in the history;
* ``DIR/review.md``: every wrong answer and every ``absent`` question, for a reader. The pattern
  scorer misses some right answers and counts some "not there" answers by a phrase;
* ``DIR/summary.json`` and a table on the screen.

``--fake`` runs the whole pipeline with no model. The files hold the conversation text, so
``--out`` must lie outside the repository.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.eval.fre1990 import guards

DEFAULT_ARMS = ("today", "kept_raised", "kept_60k")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments, or ``None`` for ``sys.argv``.

    Returns:
        The namespace.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--conv", nargs="+", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--stage1", type=Path, help="path of stage1.py (required for a real run)")
    parser.add_argument("--arms", nargs="+", default=list(DEFAULT_ARMS))
    parser.add_argument("--production-limit", type=int, default=60_000)
    parser.add_argument(
        "--predict-only",
        action="store_true",
        help="no model: count the questions whose accept pattern is in a whole result or in the "
        "pieces of the search arm",
    )
    parser.add_argument("--fake", action="store_true")
    parser.add_argument("--slot-granted", action="store_true")
    parser.add_argument("--qwen-is-back", action="store_true")
    parser.add_argument("--stop-at", default="21:15")
    return parser.parse_args(argv)


def _load_stage1(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("stage1", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["stage1"] = module
    spec.loader.exec_module(module)
    return module


def _version_writer(stage1: Any) -> Any:
    """Return the model call of the writer of the short versions (FRE-1993).

    The call is the one of the study: the same instruction goes through ``stage1.call`` with the
    sampler ``OFF`` (thinking off), as mode ``worker`` does in the service, and the output limit
    of the service. ``stage1.call`` waits while Seshat works, like every other request.

    Args:
        stage1: The loaded ``stage1.py`` module, or the fake scorer of a dry run.

    Returns:
        The async function that the arm ``kept_60k_versions`` needs.
    """
    from scripts.eval.fre1990.fake_model import fake_version_writer

    if not hasattr(stage1, "call"):
        return fake_version_writer
    from personal_agent.orchestrator.result_versions import MAX_OUTPUT_TOKENS, VersionReply

    async def write(prompt: str) -> VersionReply:
        reply = await asyncio.to_thread(
            stage1.call, [{"role": "user", "content": prompt}], stage1.OFF, MAX_OUTPUT_TOKENS
        )
        return VersionReply(str(reply["text"]), reply.get("finish"), int(reply.get("out") or 0))

    return write


async def predict(args: argparse.Namespace) -> int:
    """Count, with no model, where the accept pattern of each question can be found.

    Prints counts only. A pattern in the text does not mean that the model reads it.

    Args:
        args: The parsed arguments.

    Returns:
        The exit code.
    """
    from scripts.eval.fre1990 import replay

    arms = replay.default_arms(args.production_limit)
    default = list(DEFAULT_ARMS)
    names = ["kept_60k", "kept_60k_search"] if args.arms == default else list(args.arms)
    unknown = [a for a in names if a not in arms]
    if unknown:
        raise SystemExit(f"unknown arm: {unknown}; known: {sorted(arms)}")
    totals: dict[str, dict[str, int]] = {
        a: {"total": 0, "whole": 0, "pieces": 0, "either": 0} for a in names
    }
    for path in args.conv:
        conversation = json.loads(path.read_text(encoding="utf-8"))
        for name in names:
            built = await replay.build_context(
                conversation, arms[name], writer=_version_writer(object())
            )
            found = replay.predict_search_recall(conversation, built)
            row = {
                "total": len(found),
                "whole": sum(f["whole"] for f in found.values()),
                "pieces": sum(f["pieces"] for f in found.values()),
                "either": sum(f["whole"] or f["pieces"] for f in found.values()),
            }
            totals[name] = {k: totals[name][k] + v for k, v in row.items()}
            print(f"{path.stem:20} {name:16} {row}", flush=True)
    for name in names:
        print(f"TOTAL {name:16} {totals[name]}")
    return 0


async def run(args: argparse.Namespace) -> int:
    """Run the replay and the questions.

    Args:
        args: The parsed arguments.

    Returns:
        The exit code.
    """
    from scripts.eval.fre1990 import replay
    from scripts.eval.fre1990.fake_model import FakeStage1

    stage1: Any = FakeStage1() if args.fake else _load_stage1(args.stage1)
    arms = replay.default_arms(args.production_limit)
    unknown = [a for a in args.arms if a not in arms]
    if unknown:
        raise SystemExit(f"unknown arm: {unknown}; known: {sorted(arms)}")
    args.out.mkdir(parents=True, exist_ok=True)
    deadline = None if args.fake else guards.stop_deadline(args.stop_at)
    review: list[str] = ["# Answers to read", ""]
    summary: dict[str, dict[str, Any]] = {a: {} for a in args.arms}
    failed = False
    for path in args.conv:
        conversation = json.loads(path.read_text(encoding="utf-8"))
        label = path.stem
        for arm_name in args.arms:
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                print(f"stop: it is past {args.stop_at} UTC", flush=True)
                failed = True
                break
            built = await replay.build_context(
                conversation, arms[arm_name], writer=_version_writer(stage1)
            )
            results = await asyncio.to_thread(replay.ask_all, stage1, conversation, built)
            tally = replay.tally(results)
            first_in = results[0].scored["calls"][0].get("in") if results else None
            summary[arm_name][label] = {
                **tally,
                "history": built.report,
                "in": first_in,
            }
            document = {
                "prediction": replay.predict_search_recall(conversation, built)
                if arms[arm_name].search
                else None,
                "conversation": label,
                "arm": arm_name,
                "history": built.report,
                "coverage": built.coverage,
                "tally": tally,
                "answers": [{**r.scored, "needs": r.needs} for r in results],
            }
            target = args.out / f"{label}.{arm_name}.json"
            target.write_text(json.dumps(document, indent=1, ensure_ascii=False), encoding="utf-8")
            review += replay.review_lines(conversation, arm_name, results, label)
            print(
                f"{label:20} {arm_name:13} right {tally['right']} of {tally['total']}"
                f"  prompt tokens {first_in}  stubs {built.report['stubs_in_history']}",
                flush=True,
            )
    (args.out / "review.md").write_text("\n".join(review), encoding="utf-8")
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    for arm_name in args.arms:
        rows = summary[arm_name].values()
        print(
            f"TOTAL {arm_name:13} right {sum(r['right'] for r in rows)} of "
            f"{sum(r['total'] for r in rows)}; without search_logs "
            f"{sum(r['others_right'] for r in rows)} of {sum(r['others_total'] for r in rows)}; "
            f"with search_logs {sum(r['logs_right'] for r in rows)} of "
            f"{sum(r['logs_total'] for r in rows)}"
        )
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point.

    Args:
        argv: The arguments, or ``None`` for ``sys.argv``.

    Returns:
        The exit code.
    """
    args = parse_args(argv)
    if args.predict_only:
        from scripts.eval.fre1990 import offline

        offline.isolate_environment()
        return asyncio.run(predict(args))
    if args.out is None:
        print("refused: --out is required", file=sys.stderr)
        return 2
    reason = guards.real_run_refusal(
        fake=args.fake,
        slot_granted=args.slot_granted,
        wrapper=args.stage1,
        qwen_is_back=args.qwen_is_back,
    )
    if reason:
        print(f"refused: {reason}", file=sys.stderr)
        return 2
    guards.check_out_path(args.out)
    from scripts.eval.fre1990 import offline

    offline.isolate_environment()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
