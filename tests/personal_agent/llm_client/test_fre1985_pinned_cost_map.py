# ruff: noqa: D101, D102, D103
"""FRE-1985 — the price list of LiteLLM comes from the pinned package, not from the internet.

litellm 1.114.2 loads its bundled map at import and starts a background thread that downloads the
remote map from a public code host, with its own client and outside the egress guard.
``LITELLM_LOCAL_MODEL_COST_MAP=True`` turns the thread off. The gateway and the dev broker compute
spend limits from the map, so both must set it.

AC-1: a start with no internet makes no attempt to load a list (a child process records every
      thread start, and the refresh thread is never started), and the three services that load
      litellm set the switch.
AC-2: a paid model of the catalog with no price in the pinned list and none in our catalog fails.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from personal_agent.config import load_model_config
from personal_agent.llm_client.models import ModelDefinition, ModelKind
from personal_agent.llm_client.pricing import price_map_entry

_ROOT = Path(__file__).resolve().parents[3]
_SWITCH = "LITELLM_LOCAL_MODEL_COST_MAP"
_REFRESH_THREAD = "litellm-model-cost-map-refresh"

# The child records each thread that litellm tries to start and does not start the refresh thread,
# so the test makes no network call even on the old code.
_CHILD = textwrap.dedent(
    """
    import json
    import os
    import sys
    import threading

    started = []
    real_start = threading.Thread.start

    def recording_start(self):
        started.append(self.name)
        if self.name == {thread!r}:
            return None
        return real_start(self)

    threading.Thread.start = recording_start

    import litellm
    from litellm.litellm_core_utils.get_model_cost_map import get_model_cost_map_source_info

    info = get_model_cost_map_source_info()
    print(json.dumps({{
        "started": started,
        "is_env_forced": info["is_env_forced"],
        "url": info["url"],
        "entries": len(litellm.model_cost),
    }}))
    sys.stdout.flush()
    # The refresh thread was never started, so the exit hook that waits for it would wait for ever.
    os._exit(0)
    """
).format(thread=_REFRESH_THREAD)


def _import_litellm_in_a_child(switch: str | None) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if k != _SWITCH}
    if switch is not None:
        env[_SWITCH] = switch
    result = subprocess.run(  # noqa: S603 — fixed argv, no shell
        [sys.executable, "-I", "-c", _CHILD],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    )
    out: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    return out


def test_with_the_switch_litellm_starts_no_download_and_holds_the_bundled_map() -> None:
    out = _import_litellm_in_a_child("True")
    assert _REFRESH_THREAD not in out["started"]
    assert out["is_env_forced"] is True
    assert out["url"] is None
    assert isinstance(out["entries"], int) and out["entries"] > 1000


def test_without_the_switch_litellm_would_start_the_download() -> None:
    """The seeded negative: the probe of the test above sees a download when the switch is off."""
    out = _import_litellm_in_a_child(None)
    assert _REFRESH_THREAD in out["started"]
    assert out["is_env_forced"] is False


# ---------------------------------------------------------------- the three services that load litellm


def _compose(name: str) -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load((_ROOT / name).read_text())
    return doc


def test_the_gateway_and_the_broker_set_the_switch_in_the_cloud_compose_file() -> None:
    services = _compose("docker-compose.cloud.yml")["services"]
    for name in ("seshat-gateway", "seshat-dev-broker"):
        env = services[name]["environment"]
        assert env[_SWITCH] == "True", name


def test_the_image_of_every_service_that_loads_litellm_sets_the_switch() -> None:
    """The cloud gateway, the broker and the eval gateways are built from this one file."""
    lines = (_ROOT / "Dockerfile.gateway").read_text().splitlines()
    assert f"ENV {_SWITCH}=True" in lines


# ---------------------------------------------------------------- AC-2: every paid model has a price


def _has_both_prices(rates: Mapping[str, object] | None) -> bool:
    if rates is None:
        return False
    return all(
        isinstance(rates.get(k), (int, float))
        for k in ("input_cost_per_token", "output_cost_per_token")
    )


def _unpriced_paid_models(models: Mapping[str, ModelDefinition]) -> list[str]:
    """Return the keys of the paid chat models that have no price in the catalog and none in the pinned list.

    A model on a local provider costs nothing and needs no price. For any other chat model, the
    price of our catalog counts, and so does an entry of the pinned list under its id or under
    ``provider/id``.
    """
    missing: list[str] = []
    for key, m in models.items():
        if m.kind is not ModelKind.LLM or m.provider == "slm_local":
            continue
        in_catalog = m.input_cost_per_token is not None and m.output_cost_per_token is not None
        in_pinned = any(
            _has_both_prices(price_map_entry(k)) for k in (m.id, f"{m.provider}/{m.id}")
        )
        if not (in_catalog or in_pinned):
            missing.append(key)
    return missing


def test_every_paid_model_of_the_catalog_has_a_price() -> None:
    # The pinned list is the bundled one: no registration of our own prices runs here.
    assert _unpriced_paid_models(load_model_config().models) == []


def test_a_paid_model_with_no_price_anywhere_is_found() -> None:
    """The seeded negative: a paid model that neither list prices fails the check."""
    paid = ModelDefinition(
        id="no-such-model-fre-1985",
        provider="scaleway",
        context_length=8192,
        max_tokens=1024,
        default_timeout=60,
        max_concurrency=1,
    )
    local = paid.model_copy(update={"provider": "slm_local"})
    priced = paid.model_copy(update={"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6})
    half = paid.model_copy(update={"input_cost_per_token": 1e-6})
    found = _unpriced_paid_models({"paid": paid, "local": local, "priced": priced, "half": half})
    assert found == ["paid", "half"]
