"""The highest price that a call of the broker can bill (ADR-0159 D5.8; FRE-1808 review; FRE-1810).

The reservation of a call is its worst case. Pricing it at the catalog's base rates under-reserves
when a provider bills more for the same tokens:

- Anthropic bills a five-minute cache write at 1.25x the input price.
- OpenAI bills Sol's prompt above 272,000 tokens at twice the input price, its output at 1.5x, and a
  cache write above that size at a rate of its own.

litellm's price map holds these rates. The catalog rate stays the floor, because the catalog is the
owner's own record and some models (Scaleway's) are not in the map at all.

Only rates that a call can reach count. The broker sends no service tier, no batch call and no
extended cache lifetime: :mod:`personal_agent.dev_broker.request_filter` drops the agent's markers,
and the client marks only five-minute breakpoints. A key with such a suffix in the map is therefore
not a price of this route.

A prompt-size tier counts only when the call's prompt bound reaches it. The bound is an upper bound
on the prompt tokens, so a tier above N tokens is out of reach when the bound is not above N. The
rule is the one of litellm 1.116.0, which settles the cost of the call. Its price engine is in Rust
(``litellm/cost``); the xAI exception is ``uses_inclusive_token_thresholds`` in
``litellm/cost/shared/rate_keys.py`` (it was in ``litellm/cost/shared/utils.py`` on 1.114.2). On 1.106.0
the rule was ``_get_token_base_cost`` in
``litellm_core_utils/llm_cost_calc/utils.py``. A test runs litellm's own cost on both sides of a boundary.

- A tier exists when ``input_cost_per_token_above_<N>k_tokens`` has a value. The output and the
  cache-write rates of the same N belong to that tier.
- litellm compares ``usage.prompt_tokens`` with N and applies the tier when the count is above N
  (``_prompt_exceeds_threshold``). For xAI it is at or above N (``_INCLUSIVE_THRESHOLD_PROVIDERS``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal

from personal_agent.llm_client.models import ModelDefinition, litellm_model_string
from personal_agent.llm_client.pricing import price_map_entry

#: The providers whose tier applies at N tokens and above, not only above N. It is litellm's
#: ``_INCLUSIVE_THRESHOLD_PROVIDERS``; a test pins this copy to litellm's own answer.
_INCLUSIVE_PROVIDERS = frozenset({"xai"})

#: A prompt-size tier is the one suffix that the model's own price list can reach: the same request
#: bills more when its prompt is longer. litellm finds a tier through the input key alone. A key
#: with a service tier or batch suffix (``_priority``, ``_flex``, ``_batches``, ``_ultrafast``) does
#: not match, and neither does a cache lifetime (``_above_1hr``, ``_above_12hr``): the broker
#: cannot ask for them.
_TIER_KEY = re.compile(r"^input_cost_per_token_above_(\d+(?:\.\d+)?)(k?)_tokens$")
_INPUT_BASE = ("input_cost_per_token", "cache_creation_input_token_cost")


def tier_is_inclusive(provider: str | None) -> bool:
    """Return whether litellm applies a tier at N tokens and above for this provider.

    Args:
        provider: The provider of the model, as litellm names it.

    Returns:
        ``True`` for the providers that bill the tier from N tokens; ``False`` when it starts
        above N.
    """
    return provider in _INCLUSIVE_PROVIDERS


def _price(entry: Mapping[str, object], key: str) -> Decimal | None:
    value = entry.get(key)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return Decimal(str(value))
    return None


def _reachable_rates(
    entry: Mapping[str, object], prompt_bound: int, *, inclusive: bool
) -> tuple[list[Decimal], list[Decimal]]:
    """Return the input prices and the output prices that a call of this bound can bill."""
    inputs = [p for key in _INPUT_BASE if (p := _price(entry, key)) is not None]
    outputs = [p for p in (_price(entry, "output_cost_per_token"),) if p is not None]
    for key in entry:
        match = _TIER_KEY.fullmatch(key)
        if match is None or _price(entry, key) is None:
            continue
        number, kilo = match.groups()
        threshold = Decimal(number) * (1000 if kilo else 1)
        if not (prompt_bound > threshold or (inclusive and prompt_bound == threshold)):
            continue
        label = f"{number}{kilo}"
        for rates, name in (
            (inputs, key),
            (inputs, f"cache_creation_input_token_cost_above_{label}_tokens"),
            (outputs, f"output_cost_per_token_above_{label}_tokens"),
        ):
            if (price := _price(entry, name)) is not None:
                rates.append(price)
    return inputs, outputs


def worst_case_rates(model: ModelDefinition, prompt_bound: int) -> tuple[Decimal, Decimal]:
    """Return the highest input and output price per token that a call to ``model`` can bill.

    Args:
        model: The catalog entry. It must carry an input and an output price.
        prompt_bound: An upper bound on the call's prompt tokens. A prompt-size tier counts only
            when the bound reaches it.

    Returns:
        ``(input_rate, output_rate)`` in USD per token. Neither is below the catalog price.
    """
    input_rates = [Decimal(str(model.input_cost_per_token or 0))]
    output_rates = [Decimal(str(model.output_cost_per_token or 0))]
    inclusive = tier_is_inclusive(model.provider)
    for key in (model.id, litellm_model_string(model.provider or "", model.id)):
        entry = price_map_entry(key)
        if entry is not None:
            inputs, outputs = _reachable_rates(entry, prompt_bound, inclusive=inclusive)
            input_rates += inputs
            output_rates += outputs
    return max(input_rates), max(output_rates)
