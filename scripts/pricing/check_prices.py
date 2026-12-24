#!/usr/bin/env python3
"""Compare the prices in config/models.yaml with the official price sources (FRE-1988).

Read only: it fetches each source once, with no key, prints the comparison and writes nothing.

Usage::

    uv run python scripts/pricing/check_prices.py            # a Markdown table
    uv run python scripts/pricing/check_prices.py --json     # one JSON object
    uv run python scripts/pricing/check_prices.py --from-dir DIR   # read DIR/<source>.* (no network)

The sources and the name of each model in them are in ``config/pricing_sources.yaml``. A source that
does not answer, or that changed its form, gives a row with that status and no comparison. Log lines
go to stderr, so that stdout holds the table or the JSON only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import structlog

# The import of the settings below logs. A log line on stdout breaks the JSON (FRE-1988).
if __name__ == "__main__":  # a test that imports this file keeps its own logging
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))

from personal_agent.config.model_loader import file_model_config  # noqa: E402
from personal_agent.pricing_check.compare import (  # noqa: E402
    check_prices,
    in_use_prices,
    render_table,
)
from personal_agent.pricing_check.sources import fetch_bytes, load_plan  # noqa: E402


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check. Returns 0 whenever it ran, also when a source failed (the rows say so)."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    parser.add_argument("--from-dir", type=Path, help="read DIR/<source>.* instead of the network")
    args = parser.parse_args(argv)
    plan = load_plan()
    fetch = fetch_bytes
    if args.from_dir is not None:
        from_dir: Path = args.from_dir
        by_url = {spec.url: name for name, spec in plan.sources.items()}

        async def fetch(url: str, max_bytes: int) -> bytes:  # noqa: ARG001
            return next(from_dir.glob(f"{by_url[url]}.*")).read_bytes()

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    rows = asyncio.run(
        check_prices(in_use_prices(file_model_config()), plan, fetch=fetch, read_at=today)
    )
    if args.json:
        print(json.dumps({"read_at": today, "rows": [row.as_dict() for row in rows]}, indent=2))
    else:
        print(render_table(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
