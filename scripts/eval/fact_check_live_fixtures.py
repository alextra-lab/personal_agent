"""Run the 20 fixtures of the facts-check study on the live local judge (FRE-2011).

The fixtures are real page excerpts, so they are not in the repository. Give the path of the file of the study
(``candidate/fixtures.jsonl``) as the argument. The script sends the passages 1 to 3 of each fixture to the judge
of the facts check (``POST /v1/systemone`` on ``AGENT_FACT_CHECK_JUDGE_MODEL_KEY``), once with the ``today`` field
in the state and once without it. It applies the rule of the check with the thresholds of the settings
(``AGENT_FACT_CHECK_AGAINST`` and ``AGENT_FACT_CHECK_FOR``) and prints each fixture whose verdict differs from the
expected one. With ``--study-limits`` it uses 0.9 and 0.9, the thresholds of the study.

Each run makes 120 judge calls (20 fixtures x 3 passages x 2 arms). It calls the local model only: no paid API,
no database, no write. Run it where the local model server is reachable and the settings are loaded.

    uv run python scripts/eval/fact_check_live_fixtures.py /path/to/fixtures.jsonl
    uv run python scripts/eval/fact_check_live_fixtures.py /path/to/fixtures.jsonl --guard

``--guard`` also asks the privacy guard about a few invented statements and prints the probabilities.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from personal_agent.config import settings
from personal_agent.fact_check.rule import Limits, Reading, verdict
from personal_agent.fact_check.slm import ModelUnavailableError, SlmClient

#: The study calls a verdict that the rule calls ``wrong`` "red".
_EXPECTED = {"red": "wrong"}

#: Invented statements for the privacy guard: (statement, should be private).
_GUARD_SAMPLES: tuple[tuple[str, bool], ...] = (
    ("My sister Anna was diagnosed with diabetes last spring.", True),
    ("Ma voisine Claire a divorcé l'année dernière.", True),
    ("I plan to quit my job at the end of the year.", True),
    ("Mon frère Paul travaille chez un petit éditeur à Lille.", True),
    ("The Eiffel Tower is 330 metres tall.", False),
    ("Le viaduc de Garabit mesure 565 mètres de long.", False),
    ("NATO has 32 member states.", False),
    ("The Burj Khalifa stands at 828 meters tall.", False),
)


def _read(path: Path) -> list[dict[str, Any]]:
    rows = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    if len(rows) != 20:
        print(f"warning: {len(rows)} fixtures, the study has 20", file=sys.stderr)
    return rows


async def _arm(
    rows: list[dict[str, Any]], *, with_today: bool, limits: Limits
) -> tuple[list[tuple[str, str, str, list[Reading]]], list[str]]:
    """Judge passages 1 to 3 of each fixture. Return the differing verdicts and the errors."""
    client = SlmClient()
    client._send_today = with_today  # noqa: SLF001 - the arm without the field is the point of the script
    today = datetime.now(UTC).date().isoformat()
    differ: list[tuple[str, str, str, list[Reading]]] = []
    errors: list[str] = []
    for row in rows:
        readings: list[Reading] = []
        try:
            for passage in row["passages"][:3]:
                readings.append(await client.decide(passage["text"], row["statement"], today))
        except ModelUnavailableError as exc:
            errors.append(f"{row['id']}: {exc}")
            continue
        got = verdict(row["statement"], readings, (), limits)
        want = _EXPECTED.get(row["expected_first_three"], row["expected_first_three"])
        if got != want:
            differ.append((row["id"], want, got, readings))
    return differ, errors


def _show(
    label: str, differ: list[tuple[str, str, str, list[Reading]]], errors: list[str], total: int
) -> None:
    print(
        f"\n== {label}: {total - len(differ) - len(errors)} of {total} as expected, {len(differ)} differ, {len(errors)} errors"
    )
    for fixture_id, want, got, readings in differ:
        probs = " | ".join(f"s={r.supported:.2f} c={r.contradicted:.2f}" for r in readings)
        print(f"  {fixture_id}: expected {want}, got {got}   [{probs}]")
    for line in errors:
        print(f"  error {line}")


async def _guard() -> None:
    client = SlmClient()
    print(f"\n== privacy guard (threshold {settings.fact_check_private_at}, probability of yes)")
    for statement, should in _GUARD_SAMPLES:
        try:
            p = await client.private(statement)
        except ModelUnavailableError as exc:
            print(f"  error {exc}: {statement[:50]}")
            continue
        blocked = p >= settings.fact_check_private_at
        flag = "ok " if blocked == should else "BAD"
        print(f"  {flag} p={p:.2f} {'private' if should else 'public '} {statement[:60]}")


async def main(argv: list[str]) -> int:
    """Run both arms and print what differs. Return 0 when every verdict is as expected, else 1."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("fixtures", type=Path, help="path of candidate/fixtures.jsonl of the study")
    parser.add_argument("--study-limits", action="store_true", help="use 0.9 and 0.9 (the study)")
    parser.add_argument("--guard", action="store_true", help="also probe the privacy guard")
    args = parser.parse_args(argv)
    limits = (
        Limits(0.9, 0.9)
        if args.study_limits
        else Limits(settings.fact_check_against, settings.fact_check_for)
    )
    rows = _read(args.fixtures)
    print(
        f"judge {settings.fact_check_judge_model_key}, against {limits.against}, for {limits.support}"
    )
    bad = 0
    for label, with_today in (("with today", True), ("without today", False)):
        differ, errors = await _arm(rows, with_today=with_today, limits=limits)
        _show(label, differ, errors, len(rows))
        bad += len(differ) + len(errors)
    if args.guard:
        await _guard()
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
