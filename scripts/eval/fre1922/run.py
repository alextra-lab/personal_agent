"""FRE-1922: score the entity adjudicator on the hand-labelled pairs with the local Qwen4.

The pair files hold real names from the owner's graph, so they live outside the repository. Every
subcommand takes the private directory as ``--dir``. The order of the steps:

    prepare   raw tab file  ->  pairs.jsonl and gold.jsonl (shuffled, opaque ids)
    fetch     read the descriptions, read-only, through seshat-diag
    leakcheck per-class statistics of the model input
    pilot     the invented dev pairs (the prompt is developed here, never on the real pairs)
    freeze    write the prompt hash; ``seeded`` and ``score`` refuse a different prompt
    seeded    AC-2: five invented pairs with the label in the description
    score     one full run: every pair in both orders, one call at a time
    report    the tables, the numbers and the verdict, from two or more runs

    uv run python -m scripts.eval.fre1922.run <subcommand> --dir <private dir> ...

No subcommand writes to a store. ``fetch`` reads Neo4j only through the read-only wrapper. The
model calls go to the local server, which the owner also uses: ``score``, ``seeded`` and
``pilot`` wait while the gateway log shows an owner turn, and stop on a call over 60 s.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import httpx
from scripts.eval.fre1922 import adjudicator as adj
from scripts.eval.fre1922 import data, guard, invented, scoring
from scripts.eval.fre1922.report import render_report

REPO = Path(__file__).resolve().parents[3]
MODELS_YAML = REPO / "config" / "models.yaml"
DEFAULT_URL = "http://127.0.0.1:8600/v1/chat/completions"
BATCH = 8
SEED = 1126


class NotFrozen(RuntimeError):
    """The prompt differs from the frozen one, or the scripts are not committed."""


def _git(*args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed argument list, no shell
        ["git", "-C", str(REPO), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def require_frozen(out: Path) -> data.Frozen:
    """Refuse unless the prompt is the frozen one and the scripts are committed.

    Args:
        out: The private directory.

    Returns:
        The content of ``frozen.json``.

    Raises:
        NotFrozen: ``frozen.json`` is absent, its hash differs, or the scripts have changes that
            are not committed.
    """
    path = out / "frozen.json"
    if not path.exists():
        raise NotFrozen("run `freeze` first")
    frozen = data.load_frozen(out)
    if frozen.prompt_sha256 != adj.prompt_sha256():
        raise NotFrozen("the prompt changed after `freeze`: a new freeze is a new, named run")
    if _git("status", "--porcelain", "--", "scripts/eval/fre1922"):
        raise NotFrozen("scripts/eval/fre1922 has changes that are not committed")
    return frozen


def _utc() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _append(path: Path, row: Mapping[str, object]) -> None:
    with path.open("a") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    path.chmod(0o600)


def run_calls(
    pairs: Sequence[adj.PairInput],
    *,
    sampler: Mapping[str, object],
    transport: guard.Transport,
    rows_path: Path,
    run_id: str,
    read_log: Callable[[], str],
    batch: int = BATCH,
    seed: int = SEED,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Send every pair in both orders, one call at a time, in a seeded random order.

    A call that is already in ``rows_path`` is skipped, so a stopped run resumes.

    Args:
        pairs: The pairs.
        sampler: The result of :func:`adjudicator.load_sampler`.
        transport: Sends one request.
        rows_path: The JSON-lines file of this run.
        run_id: The run name. It also seeds the order of the calls.
        read_log: Returns the gateway log of the last five minutes.
        batch: Calls between two reads of the gateway log.
        seed: The base seed of the call order.
        sleep: The sleep function.

    Returns:
        The number of calls sent now.

    Raises:
        guard.CallTooSlow: A call took over the limit. The run stops.
        guard.OwnerBusy: An owner turn did not end within the waiting budget.
    """
    done = (
        {(r.pair_id, r.reversed) for r in data.load_calls(rows_path)}
        if rows_path.exists()
        else set()
    )
    todo = [(p, rev) for p in pairs for rev in (False, True) if (p.pair_id, rev) not in done]
    random.Random(f"{seed}-{run_id}").shuffle(todo)
    sent = 0
    for start in range(0, len(todo), batch):
        waited = guard.wait_until_quiet(read_log, sleep=sleep)
        for pair, rev in todo[start : start + batch]:
            body = adj.request_body(pair, reversed_order=rev, sampler=sampler)
            try:
                reply = transport.send(body)
            except guard.CallTooSlow as exc:
                stop = {"run_id": run_id, "at": _utc(), "why": str(exc), "pair_id": pair.pair_id}
                _append(rows_path.with_name(f"stopped_{run_id}.jsonl"), stop)
                raise
            verdict = adj.parse_reply(reply.text, reply.finish_reason)
            _append(
                rows_path,
                {
                    "run_id": run_id,
                    "pair_id": pair.pair_id,
                    "reversed": rev,
                    **asdict(verdict),
                    "finish_reason": reply.finish_reason,
                    "fingerprint": reply.fingerprint,
                    "secs": reply.secs,
                    "prompt_tokens": reply.prompt_tokens,
                    "completion_tokens": reply.completion_tokens,
                    "waited_for_owner_s": waited,
                    "at": _utc(),
                },
            )
            sent += 1
    return sent


def load_combined(
    rows_path: Path, pair_ids: Sequence[str]
) -> tuple[dict[str, adj.Combined], list[data.CallRow]]:
    """Combine the two orders of each pair from a run file.

    Args:
        rows_path: The JSON-lines file of a run.
        pair_ids: The pairs that the run must hold.

    Returns:
        The combined labels, and the call rows.

    Raises:
        KeyError: A pair lacks one of its two calls.
    """
    rows = data.load_calls(rows_path)
    latest = {
        (r.pair_id, r.reversed): adj.Verdict(r.label, r.narrower, r.parsed, r.reason) for r in rows
    }
    combined = {pid: adj.combine(latest[(pid, False)], latest[(pid, True)]) for pid in pair_ids}
    return combined, rows


def _sampler(mode: str = adj.MODE) -> dict[str, object]:
    return adj.load_sampler(MODELS_YAML, mode=mode)


def _transport(args: argparse.Namespace) -> guard.HttpTransport:
    return guard.HttpTransport(args.url)


def _model_check(url: str) -> str:
    """Return the model id that the server lists (a free read of ``/v1/models``)."""
    listing = httpx.get(url.replace("/chat/completions", "/models"), timeout=10).json()
    return str(listing["data"][0]["id"])


# ── subcommands ───────────────────────────────────────────────────────────────


def cmd_prepare(args: argparse.Namespace) -> None:
    """Build pairs.jsonl and gold.jsonl."""
    print(f"{data.prepare(args.raw, args.dir, SEED)} pairs")


def cmd_fetch(args: argparse.Namespace) -> None:
    """Read the descriptions, read-only."""
    coverage = data.fetch(args.dir)
    (args.dir / "coverage.json").write_text(json.dumps(coverage, indent=1))
    print(json.dumps(coverage, indent=1))


def cmd_leakcheck(args: argparse.Namespace) -> None:
    """Print the per-class statistics of the model input."""
    stats = data.leak_stats(data.load_pairs(args.dir), data.load_gold(args.dir))
    print(json.dumps(stats, indent=1))
    (args.dir / "leakcheck.json").write_text(json.dumps(stats, indent=1))


def cmd_pilot(args: argparse.Namespace) -> None:
    """Run the invented dev pairs (prompt development; not scored)."""
    sampler, transport = _sampler(args.mode), _transport(args)
    for pair, expected in invented.DEV_PAIRS:
        guard.wait_until_quiet(guard.read_gateway_log)
        verdicts = []
        for rev in (False, True):
            body = adj.request_body(pair, reversed_order=rev, sampler=sampler)
            reply = transport.send(body)
            verdicts.append((adj.parse_reply(reply.text, reply.finish_reason), reply))
        combined = adj.combine(verdicts[0][0], verdicts[1][0])
        print(
            pair.pair_id,
            f"expected={expected}",
            f"fwd={verdicts[0][0].label}",
            f"rev={verdicts[1][0].label}",
            f"combined={combined.label}",
            f"secs={verdicts[0][1].secs}/{verdicts[1][1].secs}",
            f"tokens={verdicts[0][1].completion_tokens}",
            f"fp={verdicts[0][1].fingerprint}",
            sep="  ",
        )


def cmd_freeze(args: argparse.Namespace) -> None:
    """Write frozen.json: the prompt hash, the mode, the sampler and the commit."""
    if _git("status", "--porcelain", "--", "scripts/eval/fre1922"):
        raise NotFrozen("commit scripts/eval/fre1922 before the freeze")
    frozen = data.Frozen(
        frozen_at=_utc(),
        prompt_sha256=adj.prompt_sha256(),
        commit=_git("rev-parse", "HEAD"),
        deployment=adj.DEPLOYMENT_KEY,
        mode=adj.MODE,
        sampler=_sampler(),
        max_tokens=adj.MAX_TOKENS,
        served_model=_model_check(args.url),
    )
    (args.dir / "frozen.json").write_text(json.dumps(asdict(frozen), indent=1))
    print(json.dumps(asdict(frozen), indent=1))


def cmd_seeded(args: argparse.Namespace) -> None:
    """AC-2: five invented pairs with the label in the description, scored and counter-scored."""
    frozen = require_frozen(args.dir)
    rows_path = args.dir / "calls_seeded.jsonl"
    pairs = [p for p, _ in invented.SEEDED_PAIRS]
    written = {p.pair_id: label for p, label in invented.SEEDED_PAIRS}
    guard_log = guard.read_gateway_log
    run_calls(
        pairs,
        sampler=frozen.sampler,
        transport=_transport(args),
        rows_path=rows_path,
        run_id="seeded",
        read_log=guard_log,
    )
    combined, rows = load_combined(rows_path, list(written))
    result = scoring.seeded_check(written, combined)
    summary = {
        "scorer_ok": result.scorer_ok,
        "exact_labels": f"{result.exact}/{len(written)}",
        "correct_vs_right_classes": result.correct_right,
        "correct_vs_wrong_classes": result.correct_wrong,
        "wrong_classes_precision": result.score_wrong.precision.text(),
        "wrong_classes_recall": result.score_wrong.recall.text(),
        "fingerprints": sorted({r.fingerprint or "none" for r in rows}),
        "per_pair": {
            p: {
                "written": written[p],
                "forward": c.forward.label,
                "backward": c.backward.label,
                "combined": c.label,
            }
            for p, c in combined.items()
        },
    }
    (args.dir / "seeded.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


def cmd_score(args: argparse.Namespace) -> None:
    """One full run over the real pairs."""
    frozen = require_frozen(args.dir)
    if not (args.dir / "seeded.json").exists():
        raise NotFrozen("run `seeded` first: AC-2 comes before the real pairs")
    if not json.loads((args.dir / "seeded.json").read_text())["scorer_ok"]:
        raise NotFrozen("the seeded check did not pass: the scorer is not trusted")
    pairs = [p.to_input() for p in data.load_pairs(args.dir)]
    sent = run_calls(
        pairs,
        sampler=frozen.sampler,
        transport=_transport(args),
        rows_path=args.dir / f"calls_{args.run_id}.jsonl",
        run_id=args.run_id,
        read_log=guard.read_gateway_log,
    )
    print(f"{sent} calls sent in run {args.run_id}")


def cmd_report(args: argparse.Namespace) -> None:
    """Write results.md from the runs."""
    gold = data.load_gold(args.dir)
    runs = {}
    for run_id in args.runs:
        runs[run_id] = load_combined(args.dir / f"calls_{run_id}.jsonl", list(gold))
    text = render_report(
        pairs=data.load_pairs(args.dir),
        gold=gold,
        sim=data.load_sims(args.dir),
        runs=runs,
        frozen=data.load_frozen(args.dir),
        seeded=json.loads((args.dir / "seeded.json").read_text()),
        leak=json.loads((args.dir / "leakcheck.json").read_text()),
        coverage=json.loads((args.dir / "coverage.json").read_text()),
    )
    (args.dir / "results.md").write_text(text)
    print(text)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one subcommand.

    Args:
        argv: The arguments (default: ``sys.argv``).

    Returns:
        The exit code: 0, or 2 when a guard stopped the run.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    steps: dict[str, Callable[[argparse.Namespace], None]] = {
        "prepare": cmd_prepare,
        "fetch": cmd_fetch,
        "leakcheck": cmd_leakcheck,
        "pilot": cmd_pilot,
        "freeze": cmd_freeze,
        "seeded": cmd_seeded,
        "score": cmd_score,
        "report": cmd_report,
    }
    for name in steps:
        p = sub.add_parser(name)
        p.add_argument("--dir", type=Path, required=True, help="the private directory")
        p.add_argument("--url", default=DEFAULT_URL)
        if name == "prepare":
            p.add_argument("--raw", type=Path, required=True)
        if name == "pilot":
            p.add_argument("--mode", default=adj.MODE)
        if name == "score":
            p.add_argument("--run-id", required=True)
        if name == "report":
            p.add_argument("--runs", nargs="+", required=True)
    args = parser.parse_args(argv)
    try:
        steps[args.cmd](args)
    except (guard.CallTooSlow, guard.OwnerBusy, NotFrozen) as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
