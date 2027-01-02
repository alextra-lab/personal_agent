# ruff: noqa: D101, D102, D103
"""FRE-1937 — Seshat's own prices survive litellm 1.114.2's background cost-map refresh.

litellm 1.114.2 loads the bundled cost map at import and fetches the remote one on a background
thread, so a refresh can land after ``register_model_pricing`` ran. ``register_model`` moved into
Rust. The owner's budget gate prices a call with ``litellm.completion_cost`` and the registered
rates, so a refresh that replaced them would change what a call costs.

The test runs in a child process. It registers prices that differ from the bundled map, installs a
"remote" document with other prices through litellm's own installer (the call that the refresh
makes), and prices a recorded usage with cache reads before and after. The child has its own
``litellm.model_cost``, so no registration leaks into the other tests of the session.

Expected cost, by hand: every uncached prompt token at the input rate, cache reads at the map's
cache-read rate and cache writes at its cache-write rate, each falling back to the input rate
where the map has none (the Scaleway and OVHcloud models are not in the map), and the output
tokens at the output rate.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]

_PRICE_FACTOR = 3  # Seshat's registered price, as a multiple of the catalog's
_VENDOR_FACTOR = 5  # the "remote" map's price, as a multiple of the bundled one

_CHILD = textwrap.dedent(
    """
    import json
    import litellm
    from litellm import ModelResponse
    from litellm.litellm_core_utils.get_model_cost_map import (
        GetModelCostMap,
        install_model_cost_map,
    )
    from litellm.types.utils import PromptTokensDetailsWrapper, Usage

    from personal_agent.config import load_model_config
    from personal_agent.llm_client.models import ModelKind, litellm_model_string
    from personal_agent.llm_client.pricing import register_model_pricing

    FACTOR = {factor}
    VENDOR = {vendor}
    CACHE_READ, CACHE_WRITE, PROMPT, OUT = 13916, 1921, 27691, 500

    config = load_model_config()
    priced = {{
        key: m
        for key, m in config.models.items()
        if m.input_cost_per_token is not None and m.kind is ModelKind.LLM
    }}
    bundled = json.loads(GetModelCostMap.read_local_model_cost_map_bytes())
    for m in priced.values():
        m.input_cost_per_token *= FACTOR
        m.output_cost_per_token = (m.output_cost_per_token or 0.0) * FACTOR
    register_model_pricing(config)

    def usage() -> Usage:
        return Usage(
            prompt_tokens=PROMPT,
            completion_tokens=OUT,
            total_tokens=PROMPT + OUT,
            prompt_tokens_details=PromptTokensDetailsWrapper(cached_tokens=CACHE_READ),
            cache_read_input_tokens=CACHE_READ,
            cache_creation_input_tokens=CACHE_WRITE,
        )

    def snapshot() -> dict:
        rows = {{}}
        for key, m in priced.items():
            name = litellm_model_string(m.provider, m.id)  # FRE-2047: Nextbit dispatches as openai/
            row = litellm.model_cost.get(name) or litellm.model_cost.get(m.id) or {{}}
            cost = litellm.completion_cost(
                completion_response=ModelResponse(model=m.id, usage=usage()), model=name
            )
            rows[key] = {{
                "input": row.get("input_cost_per_token"),
                "output": row.get("output_cost_per_token"),
                "cache_read": bundled.get(m.id, {{}}).get("cache_read_input_token_cost"),
                "cache_write": bundled.get(m.id, {{}}).get("cache_creation_input_token_cost"),
                "cost": cost,
                "registered_input": m.input_cost_per_token,
                "registered_cache_read": m.cached_input_cost_per_token,
                "registered_output": m.output_cost_per_token,
            }}
        return rows

    before = snapshot()

    # A "remote" map: the bundled one, with a vendor price that Seshat did not register.
    document = json.loads(GetModelCostMap.read_local_model_cost_map_bytes())
    touched = []
    for m in priced.values():
        entry = document.get(m.id)
        if entry is not None:
            entry["input_cost_per_token"] = entry["input_cost_per_token"] * VENDOR
            entry["output_cost_per_token"] = entry["output_cost_per_token"] * VENDOR
            touched.append(m.id)
    result = install_model_cost_map(json.dumps(document).encode("utf-8"))
    after = snapshot()

    # A synthetic row with a ``tiered_pricing`` table next to flat rates: which does litellm read?
    litellm.register_model({{"openai/fre-tier-test": {{
        "input_cost_per_token": 2e-6, "output_cost_per_token": 1e-5,
        "litellm_provider": "openai", "mode": "chat",
        "tiered_pricing": [
            {{"range": [0, 32000], "input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6}}
        ],
    }}}})
    tier_cost = litellm.completion_cost(
        completion_response=ModelResponse(
            model="fre-tier-test",
            usage=Usage(prompt_tokens=10000, completion_tokens=1000, total_tokens=11000),
        ),
        model="openai/fre-tier-test",
    )
    print("RESULT:" + json.dumps({{
        "installed": type(result).__name__,
        "touched": touched,
        "before": before,
        "after": after,
        "tier_cost": tier_cost,
    }}))
    """
)


@pytest.fixture(scope="module")
def _refresh_result() -> dict[str, Any]:
    """Run the child once and return its before/after prices and costs."""
    env = {**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"}
    child = subprocess.run(  # noqa: S603 — fixed argv, no shell, no user input
        [sys.executable, "-c", _CHILD.format(factor=_PRICE_FACTOR, vendor=_VENDOR_FACTOR)],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    lines = [line for line in child.stdout.splitlines() if line.startswith("RESULT:")]
    assert child.returncode == 0 and lines, child.stderr[-2000:]
    result: dict[str, Any] = json.loads(lines[-1][len("RESULT:") :])
    return result


def _expected_cost(row: dict[str, Any]) -> float:
    """The cost by hand, from the registered rates, and the map's cache rates for the rest."""
    input_rate = row["registered_input"]
    # A cached price of the catalog comes first (FRE-2047), then the map's.
    rates = (row["registered_cache_read"], row["cache_read"], input_rate)
    read_rate = next(rate for rate in rates if rate is not None)
    write_rate = row["cache_write"] if row["cache_write"] is not None else input_rate
    uncached = 27691 - 13916 - 1921
    return float(
        uncached * input_rate
        + 13916 * read_rate
        + 1921 * write_rate
        + 500 * row["registered_output"]
    )


def test_the_refresh_installed(_refresh_result: dict[str, Any]) -> None:
    """The premise: litellm accepted the document, and it changed vendor prices of real models."""
    assert _refresh_result["installed"] == "ModelCostMapReloaded"
    assert {"claude-sonnet-5-6", "gpt-6.1-sol"} <= set(_refresh_result["touched"])


def test_registered_prices_survive_the_refresh(_refresh_result: dict[str, Any]) -> None:
    for key, row in _refresh_result["after"].items():
        assert row["input"] == pytest.approx(row["registered_input"]), key
        assert row["output"] == pytest.approx(row["registered_output"]), key


def test_the_registered_prices_differ_from_the_vendor_prices(
    _refresh_result: dict[str, Any],
) -> None:
    """Seeded negative: a survived price is not the vendor's by coincidence."""
    keys = [k for k, r in _refresh_result["after"].items() if r["cache_read"] is not None]
    assert keys, "no catalog model has a bundled cache-read rate"
    for key in keys:
        row = _refresh_result["after"][key]
        assert row["input"] != pytest.approx(
            row["registered_input"] * _VENDOR_FACTOR / _PRICE_FACTOR
        )


def test_completion_cost_with_cache_reads_is_unchanged_by_the_refresh(
    _refresh_result: dict[str, Any],
) -> None:
    for key, row in _refresh_result["before"].items():
        assert _refresh_result["after"][key]["cost"] == pytest.approx(row["cost"]), key


def test_completion_cost_with_cache_reads_matches_the_hand_computation(
    _refresh_result: dict[str, Any],
) -> None:
    for phase in ("before", "after"):
        for key, row in _refresh_result[phase].items():
            assert row["cost"] == pytest.approx(_expected_cost(row)), f"{phase} {key}"


def test_litellm_still_reads_a_tiered_pricing_table_before_the_flat_rates(
    _refresh_result: dict[str, Any],
) -> None:
    """Why ``dev_broker.server.check_price_map`` refuses a model with such a table (FRE-1810).

    The table says 1e-6 in and 5e-6 out for this call (10,000 and 1,000 tokens): 0.015. The flat
    rates would give 0.03. The reservation reads only the flat keys.
    """
    assert _refresh_result["tier_cost"] == pytest.approx(0.015)
