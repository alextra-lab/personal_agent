"""Report of the judge trial of the facts check (FRE-2011, FRE-2023): counts only, read only.

For each item the report shows which judges read it (``read_by``, names in alphabetical order, joined by ``+``),
which judges raised an alarm (a red verdict: ``wrong`` or ``values_differ``), and what the user did with it
(``open``, ``corrected``, ``kept``, ``unimportant``). ``raised_by`` names the exact combination of judges that
raised: ``none``, ``<judge> only``, ``<judge>+<judge> only``, and so on for any number of judges. An item that
only some judges read is a different row from an item that all of them read, so that a judge that was down
never looks like a judge that did not raise. Only the main judge decides the verdict of an item. The alarms of
the further judges are for this report. An item of before migration 0065 has no judge data and shows as "no
judge data".

The report holds no statement, no quote, no page text and no id. It runs one SELECT in a READ ONLY transaction.

Usage (the credentials come from the settings of the process, ``AGENT_DATABASE_URL``)::

    uv run python scripts/diag/fact_check_judges.py                                   # all items
    uv run python scripts/diag/fact_check_judges.py --from 2026-12-28 --to 2027-01-04 # [from, to), UTC dates
    uv run python scripts/diag/fact_check_judges.py --by day                          # day, week or none
    uv run python scripts/diag/fact_check_judges.py --json                            # machine-readable
    uv run python scripts/diag/fact_check_judges.py --sql                             # print the query only

``--sql`` prints the one query, so that it can also run through ``seshat-diag pg``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import text

BUCKETS: tuple[str, ...] = ("none", "day", "week")
COLUMNS: tuple[str, ...] = (
    "bucket",
    "read_by",
    "raised_by",
    "items",
    "open",
    "corrected",
    "kept",
    "unimportant",
)


def render_sql(start: date | None = None, end: date | None = None, by: str = "none") -> str:
    """Return the one query of the report.

    Args:
        start: The first day, included (UTC). ``None`` for no lower bound.
        end: The last day, excluded (UTC). ``None`` for no upper bound.
        by: ``none``, ``day`` or ``week`` (the week starts on Monday).

    Returns:
        A SELECT. Dates are checked ``date`` values, so the text holds no free input.

    Raises:
        ValueError: ``by`` is not one of :data:`BUCKETS`.
    """
    if by not in BUCKETS:
        raise ValueError(f"by must be one of {BUCKETS}")
    bounds = []
    if start is not None:
        bounds.append(f"i.created_at >= TIMESTAMPTZ '{start.isoformat()} 00:00:00+00'")
    if end is not None:
        bounds.append(f"i.created_at < TIMESTAMPTZ '{end.isoformat()} 00:00:00+00'")
    where = " AND ".join(bounds) or "TRUE"
    bucket = (
        "'all'"
        if by == "none"
        else f"(date_trunc('{by}', i.created_at AT TIME ZONE 'UTC'))::date::text"
    )
    return f"""
WITH judged AS (
    SELECT {bucket} AS bucket,
           i.decision,
           COALESCE(
               (SELECT string_agg(j->>'name', '+' ORDER BY j->>'name')
                  FROM jsonb_array_elements(COALESCE(i.judges, '[]'::jsonb)) AS j),
               '') AS read_by,
           COALESCE(
               (SELECT string_agg(j->>'name', '+' ORDER BY j->>'name')
                  FROM jsonb_array_elements(COALESCE(i.judges, '[]'::jsonb)) AS j
                 WHERE j->>'verdict' IN ('wrong', 'values_differ')),
               '') AS raisers
      FROM fact_items i
     WHERE {where}
)
SELECT bucket,
       CASE WHEN read_by = '' THEN 'no judge data' ELSE read_by END AS read_by,
       CASE WHEN raisers = '' THEN 'none' ELSE raisers || ' only' END AS raised_by,
       count(*) AS items,
       count(*) FILTER (WHERE decision = 'open') AS open,
       count(*) FILTER (WHERE decision = 'corrected') AS corrected,
       count(*) FILTER (WHERE decision = 'kept') AS kept,
       count(*) FILTER (WHERE decision = 'unimportant') AS unimportant
  FROM judged
 GROUP BY bucket, read_by, raisers
 ORDER BY bucket, read_by, (raisers <> ''), raisers
""".strip()


async def fetch(
    start: date | None = None, end: date | None = None, by: str = "none"
) -> list[dict[str, Any]]:
    """Run the report on the database of the settings, in a READ ONLY transaction.

    Args:
        start: The first day, included (UTC).
        end: The last day, excluded (UTC).
        by: ``none``, ``day`` or ``week``.

    Returns:
        One dict for each row, with the keys of :data:`COLUMNS`.
    """
    from personal_agent.service.database import AsyncSessionLocal  # noqa: PLC0415

    sql = render_sql(start, end, by)
    async with AsyncSessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        rows = (await db.execute(text(sql))).mappings().all()
        await db.rollback()
    return [{column: row[column] for column in COLUMNS} for row in rows]


def format_table(rows: Sequence[dict[str, Any]]) -> str:
    """Return the rows as a plain text table."""
    cells = [list(COLUMNS)] + [[str(row[c]) for c in COLUMNS] for row in rows]
    widths = [max(len(line[n]) for line in cells) for n in range(len(COLUMNS))]
    return "\n".join(
        "  ".join(v.ljust(w) for v, w in zip(line, widths, strict=True)).rstrip() for line in cells
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the report.

    Args:
        argv: The arguments. Defaults to ``sys.argv``.

    Returns:
        The exit code.
    """
    parser = argparse.ArgumentParser(
        description="Judge trial of the facts check: counts only, read only."
    )
    parser.add_argument(
        "--from", dest="start", type=date.fromisoformat, help="first day, included (UTC)"
    )
    parser.add_argument(
        "--to", dest="end", type=date.fromisoformat, help="last day, excluded (UTC)"
    )
    parser.add_argument("--by", choices=BUCKETS, default="none", help="group by day or week")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--sql", action="store_true", help="print the query and stop")
    args = parser.parse_args(argv)
    if args.sql:
        print(render_sql(args.start, args.end, args.by))  # noqa: T201 - a command line tool
        return 0
    rows = asyncio.run(fetch(args.start, args.end, args.by))
    print(json.dumps(rows, indent=2) if args.json else format_table(rows))  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
