"""The official price sources of the paid models, and their parsers (FRE-1988).

Each parser takes the bytes of one source and returns every model that it lists, with the base input
and output price per million tokens in the currency that the provider bills. A parser fails closed:
a header that moved, a row with no number or a repeated name raises ``SourceError`` with the kind
``form_changed``. Only numbers leave a parser, so page text never reaches a model. Nothing here
writes a price.
"""

from __future__ import annotations

import asyncio
import functools
import json
import re
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal, Protocol

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, model_validator

from personal_agent.security import create_guarded_http_client

DEFAULT_PLAN_PATH = Path(__file__).resolve().parents[3] / "config" / "pricing_sources.yaml"
_TIMEOUT_SECONDS = 20.0
_MILLION = Decimal(1_000_000)
_MONEY = re.compile(r"\$(\d+(?:\.\d+)?)(?: */ *MTok)?")
_SUP = re.compile(r"<sup>[^<]*</sup>")
_OVH_PLAN = re.compile(r"^ai-endpoints\..+-(input|output)_tokens\.unit\.consumption$")


class SourceError(Exception):
    """A source gave no usable price list.

    Attributes:
        kind: ``unreachable`` (no answer in time) or ``form_changed`` (an answer that the parser
            does not accept).
    """

    def __init__(self, kind: Literal["unreachable", "form_changed"], detail: str) -> None:
        """Store the kind and the detail text."""
        super().__init__(detail)
        self.kind = kind


@dataclass(frozen=True)
class Reading:
    """One listed model.

    Attributes:
        input: Price per million input tokens.
        output: Price per million output tokens, or ``None`` for a model with no output price.
        currency: ``USD`` or ``EUR``.
        status: The status that the source gives to the model (Scaleway), or ``None``.
    """

    input: Decimal
    output: Decimal | None
    currency: str
    status: str | None = None


class SourceSpec(BaseModel):
    """One fixed URL, with the most bytes that its answer may hold."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str = Field(pattern=r"^https://[^@\s]+$")
    max_bytes: int = Field(gt=0)


class ModelSpec(BaseModel):
    """The source of one catalog key. ``name`` is the name in the source, if not the catalog id."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    name: str | None = None


class PricingPlan(BaseModel):
    """``config/pricing_sources.yaml``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sources: dict[str, SourceSpec]
    models: dict[str, ModelSpec]

    @model_validator(mode="after")
    def _known_sources(self) -> PricingPlan:
        unknown = {m.source for m in self.models.values()} | set(self.sources)
        unknown -= set(PARSERS)
        if unknown:
            raise ValueError(f"no parser for: {', '.join(sorted(unknown))}")
        return self


def load_plan(path: Path = DEFAULT_PLAN_PATH) -> PricingPlan:
    """Load and validate the plan file."""
    with path.open(encoding="utf-8") as handle:
        return PricingPlan.model_validate(yaml.safe_load(handle))


async def fetch_bytes(url: str, max_bytes: int) -> bytes:
    """Fetch one URL through the guarded client, with no redirect and a size cap.

    Args:
        url: A URL from the plan file.
        max_bytes: The most bytes to read.

    Returns:
        The body.

    Raises:
        httpx.HTTPError: On a refusal of the guard, a network fault or an HTTP error status.
        SourceError: If the body is larger than ``max_bytes``.
    """
    async with (
        create_guarded_http_client(
            timeout=_TIMEOUT_SECONDS, headers={"User-Agent": "seshat-price-check"}
        ) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > max_bytes:
                raise SourceError("form_changed", f"the answer is larger than {max_bytes} bytes")
        return bytes(body)


def _bad(detail: str) -> SourceError:
    return SourceError("form_changed", detail)


Wanted = AbstractSet[str] | None
_Parse = Callable[[bytes, Wanted], dict[str, Reading]]


class Parser(Protocol):
    """A parser: the bytes of a source, and the names to read (``None`` reads every row)."""

    def __call__(self, body: bytes, wanted: Wanted = None) -> dict[str, Reading]:
        """Return the listed models, keyed by the name in the source."""


def _strict(parse: _Parse) -> Parser:
    """Turn a fault of the parser on an unexpected shape into ``SourceError``."""

    @functools.wraps(parse)
    def run(body: bytes, wanted: Wanted = None) -> dict[str, Reading]:
        try:
            return parse(body, wanted)
        except SourceError:
            raise
        except (
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            AttributeError,
            InvalidOperation,
        ) as exc:
            raise _bad(f"unexpected form ({type(exc).__name__})") from None

    return run


def _skip(name: str, wanted: Wanted) -> bool:
    """Return whether a row is another model's. A fault in such a row does not fail the source."""
    return wanted is not None and name not in wanted


def _money(cell: str) -> Decimal | None:
    """Return the number of a price cell, ``None`` for a ``-`` cell, or raise."""
    text = _SUP.sub("", cell).strip()
    if text == "-":
        return None
    match = _MONEY.fullmatch(text)
    if match is None or Decimal(match.group(1)) <= 0:
        raise _bad(f"a price cell holds {text[:30]!r}")
    return Decimal(match.group(1))


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _table_rows(lines: list[str], start: int) -> list[list[str]]:
    """Return the data rows of the table whose header is at ``start``."""
    rows: list[list[str]] = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        rows.append(_cells(line))
    return rows


def _add(table: dict[str, Reading], name: str, reading: Reading) -> None:
    if name in table:
        raise _bad(f"the name {name!r} appears twice")
    table[name] = reading


@_strict
def parse_anthropic(body: bytes, wanted: Wanted = None) -> dict[str, Reading]:
    """Parse the model pricing table of the Anthropic pricing page (Markdown)."""
    lines = body.decode("utf-8", errors="replace").splitlines()
    table: dict[str, Reading] = {}
    seen = False
    for i, line in enumerate(lines):
        cells = _cells(line) if line.startswith("|") else []
        if len(cells) < 3 or cells[:2] != ["Model", "Base input tokens"]:
            continue
        if cells[-1] != "Output tokens":
            raise _bad("the output column moved")
        seen = True
        for row in _table_rows(lines, i):
            name = row[0].split(" ([", 1)[0].strip()
            if _skip(name, wanted):
                continue
            low, out = _money(row[1]), _money(row[-1])
            if low is not None and out is not None:
                _add(table, name, Reading(low, out, "USD"))
    if not seen:
        raise _bad("no model pricing table")
    return table


@_strict
def parse_openai(body: bytes, wanted: Wanted = None) -> dict[str, Reading]:
    """Parse the Standard section of the OpenAI pricing page (Markdown).

    Each model appears in several sections (Fast, Batch, Flex). Only ``### Standard pricing data``
    counts, and only its input and output columns.
    """
    lines = body.decode("utf-8", errors="replace").splitlines()
    if "### Standard pricing data" not in lines:
        raise _bad("no Standard pricing section")
    start = lines.index("### Standard pricing data") + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("### ")), len(lines))
    section = lines[start:end]
    table: dict[str, Reading] = {}
    seen = False
    for i, line in enumerate(section):
        cells = _cells(line) if line.startswith("| Model |") else []
        if not cells:
            continue
        if cells[1].lower() not in {"input", "short context input"} or cells[2].lower() not in {
            "output",
            "short context output",
        }:
            raise _bad("the input or output column moved")
        seen = True
        for row in _table_rows(section, i):
            if _skip(row[0], wanted):
                continue
            low, out = _money(row[1]), _money(row[2])
            if low is not None and out is not None:
                _add(table, row[0], Reading(low, out, "USD"))
    if not seen:
        raise _bad("no model table in the Standard section")
    return table


@_strict
def parse_voyage(body: bytes, wanted: Wanted = None) -> dict[str, Reading]:
    """Parse the price per million tokens of the Voyage pricing page (Markdown)."""
    lines = body.decode("utf-8", errors="replace").splitlines()
    table: dict[str, Reading] = {}
    seen = False
    for i, line in enumerate(lines):
        cells = _cells(line) if line.startswith("|") else []
        if not cells or cells[0] != "Model" or "Price per million tokens" not in cells:
            continue
        seen = True
        column = cells.index("Price per million tokens")
        for row in _table_rows(lines, i):
            names = [n for n in re.findall(r"`([^`]+)`", row[0]) if not _skip(n, wanted)]
            price = _money(row[column]) if names else None
            if price is None:
                continue
            for name in names:
                _add(table, name, Reading(price, None, "USD"))
    if not seen:
        raise _bad("no price per million tokens")
    return table


@_strict
def parse_scaleway(body: bytes, wanted: Wanted = None) -> dict[str, Reading]:
    """Parse the Scaleway public catalog of Generative APIs (JSON, ``v2alpha1``).

    The answer must hold every product (``total_count``), or a model that the page cut off would
    read as gone. Only the real-time, ``fr-par`` prices count. A price is in EUR per ``size`` tokens.
    """
    data = json.loads(body)
    products = data["products"]
    if data["total_count"] != len(products):
        raise _bad("the answer holds fewer products than total_count")
    found: dict[tuple[str, str], Decimal] = {}
    status: dict[str, str | None] = {}
    seen = False
    for product in products:
        api = product.get("properties", {}).get("generative_apis", {})
        kind = {"input_token": "input", "output_token": "output"}.get(api.get("token_type"))
        if "price" not in product or kind is None or api.get("consumption_mode") != "realtime":
            continue
        if product["locality"].get("region") != "fr-par":
            continue
        seen = True
        name = product["product"]
        if _skip(name, wanted):
            continue
        retail = product["price"]["retail_price"]
        unit = product["unit_of_measure"]
        if retail["currency_code"] != "EUR" or unit["unit"] != "token":
            raise _bad("the price is not in EUR per token")
        amount = Decimal(int(retail["units"])) + Decimal(retail["nanos"]) / Decimal(1_000_000_000)
        if (name, kind) in found or amount <= 0:
            raise _bad(f"the price of {name!r} is repeated or not positive")
        found[(name, kind)] = amount / Decimal(unit["size"]) * _MILLION
        status[name] = product.get("status")
    table = {
        name: Reading(found[(name, "input")], found.get((name, "output")), "EUR", status[name])
        for name in status
        if (name, "input") in found
    }
    if not seen or len(table) != len(status):
        raise _bad("no realtime price, or an output price with no input price")
    return table


@_strict
def parse_ovh(body: bytes, wanted: Wanted = None) -> dict[str, Reading]:
    """Parse the OVHcloud public catalog for AI Endpoints (JSON, 8 MB).

    ``price`` is an integer in units of 1e-8 EUR per token, so ``price / 100`` is EUR per million
    tokens. The unit follows from values that match the public price page (40 is EUR 0.40).
    ``formattedPrice`` is not used: it rounds to "0.00".
    """
    data = json.loads(body)
    if data["locale"]["currencyCode"] != "EUR":
        raise _bad("the catalog is not in EUR")
    found: dict[tuple[str, str], Decimal] = {}
    seen = False
    for addon in data["addons"]:
        match = _OVH_PLAN.match(addon["planCode"])
        if match is None:
            continue
        blobs = addon.get("blobs") or {}
        name = (blobs.get("technical") or {}).get("name") or (blobs.get("commercial") or {}).get(
            "name"
        )
        if name is None:
            continue
        seen = True
        if _skip(name, wanted):
            continue
        price = addon["pricings"][0]["price"]
        if not isinstance(price, int) or isinstance(price, bool) or price <= 0:
            raise _bad(f"the price of {name!r} is not a whole positive number")
        if (name, match.group(1)) in found:
            raise _bad(f"the name {name!r} appears twice")
        found[(name, match.group(1))] = Decimal(price) / 100
    table = {
        name: Reading(found[(name, "input")], found.get((name, "output")), "EUR")
        for name, kind in found
        if kind == "input"
    }
    if not seen:
        raise _bad("no AI Endpoints price")
    return table


@_strict
def parse_nextbit(body: bytes, wanted: Wanted = None) -> dict[str, Reading]:
    """Parse the public model list of a Nextbit address (JSON, ``/v1/models``, no key needed).

    ``pricing.prompt`` and ``pricing.completion`` are USD per token, as decimal text, so the
    price per million tokens is that number times one million. The cached input price
    (``input_cache_read``) is not read: the catalog does not model it (FRE-2047).
    """
    data = json.loads(body)
    table: dict[str, Reading] = {}
    seen = False
    for model in data["data"]:
        name = model["id"]
        seen = True
        if _skip(name, wanted):
            continue
        pricing = model["pricing"]
        prompt = Decimal(pricing["prompt"])
        completion = Decimal(pricing["completion"])
        if name in table or prompt <= 0 or completion <= 0:
            raise _bad(f"the price of {name!r} is repeated or not positive")
        table[name] = Reading(prompt * _MILLION, completion * _MILLION, "USD")
    if not seen:
        raise _bad("no model in the list")
    return table


PARSERS: Mapping[str, Parser] = {
    "anthropic": parse_anthropic,
    "openai": parse_openai,
    "scaleway": parse_scaleway,
    "ovh": parse_ovh,
    "voyage": parse_voyage,
    # FRE-2047: one list and one parser for each address. A model is checked against the address
    # that it is called on.
    "nextbit": parse_nextbit,
    "nextbit_general": parse_nextbit,
}


async def read_source(name: str, body: bytes, wanted: Wanted = None) -> dict[str, Reading]:
    """Parse a source in a thread, because the OVH answer is 8 MB.

    Args:
        name: The source name in the plan.
        body: The answer.
        wanted: The names of the models to read. A row of any other name is skipped, also when it
            holds a fault. ``None`` reads every row and refuses any fault.
    """
    return await asyncio.to_thread(PARSERS[name], body, wanted)
