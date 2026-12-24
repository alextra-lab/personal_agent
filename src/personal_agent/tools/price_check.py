"""The ``price_check`` tool: compare the model prices in use with the official sources (FRE-1988).

It reads each provider's public price source (``config/pricing_sources.yaml``), compares it with
the catalog that Seshat bills with (the file and the owner's edits of the settings menu), and
returns one table. It changes nothing. The owner changes a price in the settings menu, by hand.
The comparison is in ``personal_agent.pricing_check``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

import yaml  # type: ignore[import-untyped]

from personal_agent.config import load_model_config
from personal_agent.config.loader import ConfigLoadError
from personal_agent.pricing_check.compare import check_prices, in_use_prices, render_table
from personal_agent.pricing_check.sources import fetch_bytes, load_plan
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.types import ToolDefinition

log = get_logger(__name__)

PriceCheckCode = Literal["unavailable"]


class PriceCheckError(ToolError[PriceCheckCode]):
    """A ``price_check`` failure: the source list or the catalog could not be read."""


_CLEAR = "Clear in the same row removes the owner's edit, and the price of the file applies again."


async def price_check_executor(*, ctx: TraceContext) -> dict[str, object]:
    """Compare the prices in use with the official sources.

    Args:
        ctx: Trace context for logging.

    Returns:
        ``table``: the Markdown table to show unchanged. ``read_at``: the date of the reading.
        ``statuses``: the status of each priced deployment. ``to_change``: one line
        for each price that differs, with the row of the settings menu. A source that does not
        answer is a row with its status, not an error.

    Raises:
        PriceCheckError: ``unavailable`` when the source list or the catalog cannot be read.
    """
    try:
        plan = load_plan()
        in_use = in_use_prices(load_model_config())
    except (OSError, ValueError, yaml.YAMLError, ConfigLoadError) as exc:
        log.error("price_check_unavailable", trace_id=ctx.trace_id, error_type=type(exc).__name__)
        raise PriceCheckError(
            "unavailable",
            "The list of price sources or the model catalog could not be read.",
            retryable=False,
            next_action="Say that the price check could not run. Do not give prices from memory.",
        ) from exc
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    rows = await check_prices(in_use, plan, fetch=fetch_bytes, read_at=today)
    to_change = [
        f"{row.key}: change it in the settings menu, row deployment.{row.key}. {_CLEAR}"
        for row in rows
        if row.status == "differs"
    ]
    log.info(
        "price_check_completed",
        trace_id=ctx.trace_id,
        statuses={row.key: row.status for row in rows},
    )
    return {
        "read_at": today,
        "table": render_table(rows),
        "statuses": {row.key: row.status for row in rows},
        "to_change": to_change,
    }


price_check_tool = ToolDefinition(
    name="price_check",
    description=(
        "Compare the model prices that Seshat bills with the prices that each provider publishes. "
        "It returns a Markdown table: model, price in use, official price, difference and status "
        "(same, differs, id gone, source changed, no answer). "
        "Show the table unchanged. "
        "It checks the input and output price of each priced model, in the billing currency. "
        "It does not check the cached-input price, the euro rate or a web search price. "
        "For a price that differs, `to_change` says which row of the settings menu to edit. "
        "It takes no parameter and changes nothing. "
        "Not for token or spend figures, which `search_logs` gives. "
        "Example: price_check()."
    ),
    category="read_only",
    parameters=[],
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=60,
    error_codes=error_codes(PriceCheckError),
    max_result_tokens=2_500,
    truncation_next_action="Call price_check again.",
    skill_provided=True,
)
