"""The highest price that a request of the broker can bill (ADR-0159 D5.8; FRE-1808 review).

The reservation of a call is its worst case. Pricing it at the catalog's base rates under-reserves
when a provider bills more for the same tokens:

- Anthropic bills a five-minute cache write at 1.25x the input price.
- OpenAI bills Sol's prompt above 272,000 tokens at twice the input price, its output at 1.5x, and a
  cache write above that size at a rate of its own.

litellm's price map holds these rates. The catalog rate stays the floor, because the catalog is the
owner's own record and some models (Scaleway's) are not in the map at all.

Only rates that a request of the broker can reach count. The broker sends no service tier, no batch
call and no extended cache lifetime: :mod:`personal_agent.dev_broker.request_filter` drops the
agent's markers, and the client marks only five-minute breakpoints. A key with such a suffix in the
map is therefore not a price of this route.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal

from personal_agent.llm_client.models import ModelDefinition
from personal_agent.llm_client.pricing import price_map_entry

#: A prompt-size tier is the one suffix that the model's own price list can reach: the same request
#: bills more when its prompt is longer. ``_above_1hr`` and ``_above_12hr`` (cache lifetime) and
#: ``_priority``, ``_flex``, ``_batches``, ``_ultrafast`` (service tier) are not here on purpose.
_TIER = r"(_above_\d+k_tokens)?"
_INPUT = re.compile(rf"^(input_cost_per_token|cache_creation_input_token_cost){_TIER}$")
_OUTPUT = re.compile(rf"^output_cost_per_token{_TIER}$")


def _highest(entry: Mapping[str, object], pattern: re.Pattern[str], floor: Decimal) -> Decimal:
    best = floor
    for key, value in entry.items():
        if pattern.match(key) and isinstance(value, (int, float)) and not isinstance(value, bool):
            best = max(best, Decimal(str(value)))
    return best


def worst_case_rates(model: ModelDefinition) -> tuple[Decimal, Decimal]:
    """Return the highest input and output price per token that a call to ``model`` can bill.

    Args:
        model: The catalog entry. It must carry an input and an output price.

    Returns:
        ``(input_rate, output_rate)`` in USD per token. Neither is below the catalog price.
    """
    input_floor = Decimal(str(model.input_cost_per_token or 0))
    output_floor = Decimal(str(model.output_cost_per_token or 0))
    keys = [model.id, f"{model.provider}/{model.id}"]
    input_rate, output_rate = input_floor, output_floor
    for key in keys:
        entry = price_map_entry(key)
        if entry is not None:
            input_rate = _highest(entry, _INPUT, input_rate)
            output_rate = _highest(entry, _OUTPUT, output_rate)
    return input_rate, output_rate
