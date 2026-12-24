"""Compare the price in use with the official price, one row for each priced deployment (FRE-1988).

A source that does not answer, or that changed its form, gives a row with that status and no
comparison. A configured id that a source's list does not hold gives ``id_gone``. Each source fails
alone. The comparison is in the currency that the provider bills, so a change of the euro rate
cannot show as a price change.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

import httpx

from personal_agent.pricing_check.sources import (
    PricingPlan,
    Reading,
    SourceError,
    fetch_bytes,
    read_source,
)

if TYPE_CHECKING:
    from personal_agent.llm_client.models import ModelConfig

Status = Literal["same", "differs", "id_gone", "form_changed", "unreachable"]
#: A change above this many percent moves the spending limits, so the table marks it.
MARK_PERCENT = Decimal(10)
_MILLION = Decimal(1_000_000)
_ENDED = frozenset({"end_of_life", "retired"})
_LABEL: Mapping[Status, str] = {
    "same": "same",
    "differs": "differs",
    "id_gone": "id gone",
    "form_changed": "form changed",
    "unreachable": "no reading",
}

Fetch = Callable[[str, int], Awaitable[bytes]]


@dataclass(frozen=True)
class InUse:
    """The price that a deployment has in the file, per million tokens, in its billing currency."""

    id: str
    currency: Literal["USD", "EUR"]
    input: Decimal
    output: Decimal | None


@dataclass(frozen=True)
class PriceRow:
    """The result for one deployment."""

    key: str
    source: str
    url: str
    status: Status
    currency: str
    in_use: InUse
    official: Reading | None
    read_at: str
    detail: str = ""
    difference_percent: Mapping[str, Decimal] = field(default_factory=dict)
    above_10_percent: bool = False

    def as_dict(self) -> dict[str, object]:
        """Return the row as JSON-safe values (a number is text, so that it stays exact)."""

        def text(value: Decimal | None) -> str | None:
            return None if value is None else format(value.normalize(), "f")

        return {
            "key": self.key,
            "id": self.in_use.id,
            "source": self.source,
            "url": self.url,
            "status": self.status,
            "currency": self.currency,
            "in_use": {"input": text(self.in_use.input), "output": text(self.in_use.output)},
            "official": None
            if self.official is None
            else {"input": text(self.official.input), "output": text(self.official.output)},
            "difference_percent": {
                k: float(round(v, 2)) for k, v in self.difference_percent.items()
            },
            "above_10_percent": self.above_10_percent,
            "detail": self.detail,
            "read_at": self.read_at,
        }


def in_use_prices(config: ModelConfig) -> dict[str, InUse]:
    """Return the price of each deployment that has one in the catalog.

    A deployment that bills in EUR has its EUR price (the USD price follows it at the one rate).

    Args:
        config: The catalog. Pass the file catalog to compare the file.

    Returns:
        The prices keyed by catalog key. A local deployment has none and is not listed.
    """

    def per_mtok(per_token: float | None) -> Decimal | None:
        return None if per_token is None else (Decimal(str(per_token)) * _MILLION).normalize()

    prices: dict[str, InUse] = {}
    for key, model in config.models.items():
        eur = per_mtok(model.input_cost_per_token_eur)
        if eur is not None:
            prices[key] = InUse(model.id, "EUR", eur, per_mtok(model.output_cost_per_token_eur))
            continue
        usd = per_mtok(model.input_cost_per_token)
        if usd is not None:
            prices[key] = InUse(model.id, "USD", usd, per_mtok(model.output_cost_per_token))
    return prices


async def _read(
    name: str, url: str, max_bytes: int, wanted: frozenset[str], fetch: Fetch
) -> dict[str, Reading] | SourceError:
    try:
        return await read_source(name, await fetch(url, max_bytes), wanted)
    except SourceError as exc:
        return exc
    except (OSError, TimeoutError, httpx.HTTPError) as exc:
        return SourceError("unreachable", type(exc).__name__)


def _compare(old: InUse, new: Reading) -> tuple[Status, dict[str, Decimal], str]:
    if new.currency != old.currency:
        return "form_changed", {}, f"the source bills in {new.currency}, the file in {old.currency}"
    if old.output is not None and new.output is None:
        return "form_changed", {}, "the source lists no output price for this model"
    pairs = {"input": (old.input, new.input)}
    if old.output is not None and new.output is not None:
        pairs["output"] = (old.output, new.output)
    diff = {k: (b - a) / a * 100 for k, (a, b) in pairs.items()}
    return ("differs" if any(v != 0 for v in diff.values()) else "same"), diff, ""


async def check_prices(
    in_use: Mapping[str, InUse],
    plan: PricingPlan,
    *,
    fetch: Fetch = fetch_bytes,
    read_at: str,
) -> list[PriceRow]:
    """Read each source once and compare it with the prices in use.

    Args:
        in_use: The price of each deployment, from :func:`in_use_prices`.
        plan: The source of each deployment.
        fetch: Returns the bytes of a URL. A test replaces it.
        read_at: The day of the reading, ``YYYY-MM-DD``.

    Returns:
        One row for each deployment that the plan and ``in_use`` both hold, in plan order.
    """
    wanted: dict[str, set[str]] = {}
    for key, spec in plan.models.items():
        if key in in_use:
            wanted.setdefault(spec.source, set()).add(spec.name or in_use[key].id)
    names = sorted(wanted)
    results = await asyncio.gather(
        *(
            _read(n, plan.sources[n].url, plan.sources[n].max_bytes, frozenset(wanted[n]), fetch)
            for n in names
        )
    )
    answers = dict(zip(names, results, strict=True))
    rows: list[PriceRow] = []
    for key, spec in plan.models.items():
        if key not in in_use:
            continue
        old, source = in_use[key], plan.sources[spec.source]
        name, answer = spec.name or old.id, answers[spec.source]
        row = functools.partial(
            PriceRow,
            key=key,
            source=spec.source,
            url=source.url,
            currency=old.currency,
            in_use=old,
            read_at=read_at,
        )
        if isinstance(answer, SourceError):
            how = "did not answer" if answer.kind == "unreachable" else "changed its form"
            detail = (
                f"The {spec.source} source {how} ({answer}). Nothing is compared for {key}. "
                f"Check {source.url}"
            )
            rows.append(row(status=answer.kind, official=None, detail=detail))
        elif name not in answer or answer[name].status in _ENDED:
            ended = f", listed as {answer[name].status}" if name in answer else ""
            detail = (
                f"The {spec.source} list does not hold the id {name!r}{ended}. Check {source.url}"
            )
            rows.append(row(status="id_gone", official=None, detail=detail))
        else:
            status, diff, detail = _compare(old, answer[name])
            official = None if status == "form_changed" else answer[name]
            rows.append(
                row(
                    status=status,
                    official=official,
                    detail=detail,
                    difference_percent=diff,
                    above_10_percent=any(abs(v) > MARK_PERCENT for v in diff.values()),
                )
            )
    return rows


def _num(value: Decimal | None) -> str:
    return "-" if value is None else format(value.normalize(), "f")


def _pair(input_: Decimal, output: Decimal | None, currency: str) -> str:
    both = _num(input_) if output is None else f"{_num(input_)} / {_num(output)}"
    return f"{both} {currency}"


def render_table(rows: list[PriceRow]) -> str:
    """Render the rows as a Markdown table, and a note for each row that has no comparison.

    Prices are per million tokens, input / output, in the billing currency. A difference above
    10 percent has a ``!``.
    """
    lines = [
        "| Model | In use | Official | Difference | Status |",
        "| --- | --- | --- | --- | --- |",
    ]
    notes: list[str] = []
    for row in rows:
        official = (
            "-"
            if row.official is None
            else _pair(row.official.input, row.official.output, row.currency)
        )
        percent = ", ".join(f"{v:+.1f}%" for v in row.difference_percent.values() if v != 0)
        mark = " !" if row.above_10_percent else ""
        lines.append(
            f"| {row.key} | {_pair(row.in_use.input, row.in_use.output, row.currency)} "
            f"| {official} | {percent or '-'}{mark} | {_LABEL[row.status]} |"
        )
        if row.status in {"id_gone", "form_changed", "unreachable"}:
            notes.append(f"- {row.key}: {row.detail}")
    return "\n".join([*lines, *([""] if notes else []), *notes])
