#!/usr/bin/env python3
"""Update the one EUR to USD rate of Seshat from the European Central Bank (FRE-1927).

The rate lives in ``config/fx/eur_usd.yaml``. This script fetches the monthly average of the last
complete month (series ``EXR.M.USD.EUR.SP00.A``, no key), prints the old and the new value and each
limit and price that the change moves, and writes the file. It commits nothing: the change is a
reviewed commit that the owner makes, so each change of a spending limit has a trace.

Usage::

    uv run python scripts/fx/update_eur_usd.py            # fetch, print, write the file
    uv run python scripts/fx/update_eur_usd.py --check    # fetch, print JSON, change nothing

A change above 10 percent is refused unless ``--allow-large-change`` is set. If the source does not
answer, or answers with something that is not a monthly average, the file stays as it is (exit 2).

``--check`` prints one JSON object: ``old`` and ``new`` (rate and month), ``difference_percent``,
``changed``, ``refused`` (with ``reason``) and ``limits`` (name, unit, old, new). It always exits 0
when the source answers, also when the change would be refused.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

import structlog
import yaml  # type: ignore[import-untyped]

# The import of the settings below logs. A log line on stdout breaks the JSON of --check (FRE-1988).
if __name__ == "__main__":  # a test that imports this file keeps its own logging
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))

from personal_agent.config.fx import DEFAULT_EUR_USD_PATH, EurUsdRate  # noqa: E402

#: The one source. It is fixed here and not an argument, so that the script reaches one host only.
ECB_URL = (
    "https://data-api.ecb.europa.eu/service/data/EXR/M.USD.EUR.SP00.A"
    "?lastNObservations=3&format=csvdata"
)
SERIES = "EXR.M.USD.EUR.SP00.A"
MAX_CHANGE_PERCENT = Decimal("10")
_TIMEOUT_SECONDS = 20
_MAX_BYTES = 65_536
#: The ECB gives the average of the daily rates with many digits. The file holds five decimals.
_PLACES = Decimal("0.00001")
#: The limits and prices print with six decimals.
_SHOW = Decimal("0.000001")
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class FxUpdateError(Exception):
    """The source gave no usable monthly average."""


def fetch_csv(url: str) -> str:
    """Fetch the CSV text of the ECB series.

    Args:
        url: The URL. Only ``ECB_URL`` is used by ``main``.

    Returns:
        The response text.

    Raises:
        OSError: If the host does not answer in time or refuses.
    """
    if not url.startswith("https://data-api.ecb.europa.eu/"):
        raise OSError("refusing a URL outside the ECB data API")
    request = urllib.request.Request(  # noqa: S310 - the scheme and host are fixed above
        url, headers={"Accept": "text/csv", "User-Agent": "seshat-fx-update"}
    )
    with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:  # noqa: S310
        return str(response.read(_MAX_BYTES).decode("utf-8", errors="replace"))


def last_complete_month(body: str, *, today: str) -> tuple[str, Decimal]:
    """Return the newest month before the running month, with its average.

    Args:
        body: The CSV text of the ECB.
        today: The day, ``YYYY-MM-DD``.

    Returns:
        ``(month, rate)``: the month as ``YYYY-MM`` and USD per EUR, rounded to five decimals.

    Raises:
        FxUpdateError: If no row of the series holds a positive number for a complete month.
    """
    running = today[:7]
    best: tuple[str, Decimal] | None = None
    for row in csv.DictReader(io.StringIO(body)):
        month = (row.get("TIME_PERIOD") or "").strip()
        if (row.get("KEY") or "").strip() != SERIES or not _MONTH.match(month) or month >= running:
            continue
        try:
            rate = Decimal((row.get("OBS_VALUE") or "").strip())
        except InvalidOperation:
            continue
        if rate.is_finite() and rate > 0:
            rate = rate.quantize(_PLACES, rounding=ROUND_HALF_UP).normalize()
            if rate > 0 and (best is None or month > best[0]):
                best = (month, rate)
    if best is None:
        raise FxUpdateError("the answer holds no monthly average of a complete month")
    return best


def read_current(path: Path) -> EurUsdRate:
    """Read and validate the file with no cache."""
    return EurUsdRate.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def changed_limits(old: Decimal, new: Decimal) -> list[dict[str, str]]:
    """List each limit and price that moves with the rate.

    Args:
        old: The rate in the file.
        new: The rate that would replace it.

    Returns:
        One entry for the dev broker month limit and one for each EUR price of the catalog, with
        ``name``, ``unit``, ``old`` and ``new``.
    """
    from personal_agent.config.model_loader import file_model_config
    from personal_agent.dev_broker.config import load_broker_config

    cap = load_broker_config().month_cap_eur
    items: list[tuple[str, str, Decimal]] = [
        (f"dev broker month limit (EUR {cap:.2f})", "USD", cap)
    ]
    for key, model in file_model_config().models.items():
        for label, eur in (
            ("input", model.input_cost_per_token_eur),
            ("output", model.output_cost_per_token_eur),
        ):
            if eur is not None:
                per_mtok = Decimal(str(eur)) * 1_000_000
                items.append(
                    (
                        f"price {key} {label} (EUR {per_mtok.normalize():f}/MTok)",
                        "USD/MTok",
                        per_mtok,
                    )
                )
    return [
        {
            "name": name,
            "unit": unit,
            "old": f"{(base * old).quantize(_SHOW, rounding=ROUND_HALF_UP):f}",
            "new": f"{(base * new).quantize(_SHOW, rounding=ROUND_HALF_UP):f}",
        }
        for name, unit, base in items
    ]


def _write(path: Path, rate: str, month: str) -> None:
    text = path.read_text(encoding="utf-8")
    text, n_rate = re.subn(r'(?m)^rate: ".*"$', f'rate: "{rate}"', text)
    text, n_month = re.subn(r'(?m)^month: ".*"$', f'month: "{month}"', text)
    if n_rate != 1 or n_month != 1:
        raise FxUpdateError(f"{path} does not hold one `rate:` line and one `month:` line")
    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".eur_usd.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        # mkstemp gives mode 0600. The file goes into an image, where another user must read it.
        os.chmod(temp_name, path.stat().st_mode & 0o777)
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise
    written = read_current(path)
    if written.rate != Decimal(rate) or written.month != month:
        raise FxUpdateError("the file does not read back as written")


def main(
    argv: Sequence[str] | None = None,
    *,
    fetch: Callable[[str], str] = fetch_csv,
    today: str | None = None,
) -> int:
    """Run the script.

    Args:
        argv: The arguments. ``None`` means ``sys.argv``.
        fetch: Returns the CSV text of a URL. A test replaces it.
        today: The day, ``YYYY-MM-DD``. ``None`` means today in UTC.

    Returns:
        0 on success (also for ``--check``), 1 if the change is refused, 2 if the source gave
        nothing usable.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--check", action="store_true", help="print JSON, change nothing")
    parser.add_argument(
        "--allow-large-change", action="store_true", help="allow a change above 10 percent"
    )
    parser.add_argument("--file", type=Path, default=DEFAULT_EUR_USD_PATH, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    day = today or datetime.now(UTC).strftime("%Y-%m-%d")
    current = read_current(args.file)
    old_view = {"rate": str(current.rate), "month": current.month}

    try:
        month, rate = last_complete_month(fetch(ECB_URL), today=day)
    except (OSError, FxUpdateError) as exc:
        message = f"the source gave nothing usable ({exc}); the last rate stays"
        if args.check:
            print(json.dumps({"old": old_view, "error": message}, indent=2))
        else:
            print(f"update_eur_usd: {message}", file=sys.stderr)
        return 2

    rate_text = f"{rate:f}"
    difference = (rate - current.rate) / current.rate * 100
    changed = rate != current.rate or month != current.month
    refusal: str | None = None
    if month < current.month:
        refusal = f"the month {month} is older than the month {current.month} in the file"
    elif abs(difference) > MAX_CHANGE_PERCENT and not args.allow_large_change:
        refusal = (
            f"the change is {difference:.2f} percent, above {MAX_CHANGE_PERCENT} percent; "
            "check the value, then use --allow-large-change"
        )
    limits = changed_limits(current.rate, rate) if changed and rate != current.rate else []

    if args.check:
        report = {
            "old": old_view,
            "new": {"rate": rate_text, "month": month},
            "difference_percent": float(round(difference, 4)),
            "changed": changed,
            "refused": refusal is not None,
            "reason": refusal,
            "limits": limits,
        }
        print(json.dumps(report, indent=2))
        return 0

    print(f"old: {current.rate} ({current.month})")
    print(f"new: {rate_text} ({month})   difference {difference:+.2f} percent")
    if refusal is not None:
        print(f"update_eur_usd: refused: {refusal}", file=sys.stderr)
        return 1
    if not changed:
        print("no change: the file already holds this value")
        return 0
    for item in limits:
        print(f"  {item['name']}: {item['old']} -> {item['new']} {item['unit']}")
    _write(args.file, rate_text, month)
    print(
        f"wrote {args.file}. Nothing is committed: review the diff, then `git commit` it "
        "(each change of a spending limit has a trace)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
