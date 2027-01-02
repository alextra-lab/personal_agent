"""Which catalog models the pickers may offer (FRE-1816).

The pickers used to decide per provider: a local deployment passed when the local provider
was reachable, a cloud deployment passed when its credential was set. A model that the
model server no longer serves, or that the provider no longer lists, still passed.

This module adds the per-model check. It is **synchronous to read and filled in the
background**, so the card path (``resolve_options_and_default``) never waits on a network
call:

* **Local.** The scheduled SLM-health tick reads the model server's ``/v1/models`` list and
  records it here (:func:`refresh_local_served`). A local deployment is offered only when
  its id is in a read that is not older than three probe intervals. No read, an empty read
  and an expired read all mean *not offered* (fail closed). The published SLM-health
  verdict (FRE-1435) carries no served list, so this is the one new datum next to it.
* **Cloud.** A background task reads each provider's own model list at start and every few
  hours (:func:`run_cloud_list_refresh_loop`). A cloud deployment is dropped only when a
  list that was read successfully lacks its id. A provider whose list cannot be read, or has
  no list endpoint here, keeps its entries (fail open). A failed refresh keeps the last good
  list.

The id that the catalog stores (``ModelDefinition.id``) is the provider's own model id. The
dispatch prefix (``scaleway/``, ``anthropic/``) is added only at call time, so the id is
compared to the list as it stands.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import structlog

from personal_agent.llm_client.models import ModelConfig, Placement, ProviderDefinition
from personal_agent.llm_client.provider_health import check_local_served_ids
from personal_agent.security import create_guarded_http_client
from personal_agent.telemetry.trace import SystemTraceContext

if TYPE_CHECKING:
    from personal_agent.config.settings import AppConfig

log = structlog.get_logger(__name__)

#: Seconds between background reads of the cloud model lists.
CLOUD_LIST_REFRESH_INTERVAL_S = 3 * 3600.0
_LIST_TIMEOUT_S = 10.0
_MAX_PAGES = 10
_ANTHROPIC_VERSION = "2023-06-01"
#: A served list stays valid for this many probe intervals (the tick that fills it).
_LOCAL_MAX_AGE_INTERVALS = 3.0


@dataclass(frozen=True)
class _Endpoint:
    """How to read one cloud provider's model list.

    Attributes:
        style: ``"bearer"`` (OpenAI-compatible) or ``"anthropic"`` (``x-api-key`` header and a
            paged response).
        default_base_url: Base URL when the catalog provider declares none.
    """

    style: Literal["bearer", "anthropic"]
    default_base_url: str | None = None


#: Cloud providers whose model list this module reads, by catalog provider key. A provider
#: that is absent here has no check: its entries stay offered.
_CLOUD_ENDPOINTS: dict[str, _Endpoint] = {
    "scaleway": _Endpoint("bearer"),
    "nextbit": _Endpoint("bearer"),
    "nextbit_general": _Endpoint("bearer"),
    "ovhcloud": _Endpoint("bearer"),
    "openai": _Endpoint("bearer", "https://api.openai.com/v1"),
    "anthropic": _Endpoint("anthropic", "https://api.anthropic.com/v1"),
}


@dataclass(frozen=True)
class _Read:
    """One successful read of a provider's model ids."""

    ids: frozenset[str]
    observed_monotonic: float


_local_served: dict[str, _Read] = {}
_cloud_listed: dict[str, _Read] = {}


def record_local_served(provider: str, ids: Collection[str]) -> None:
    """Record the ids that a local provider reports as served.

    Args:
        provider: The catalog provider key.
        ids: The served model ids. An empty collection means nothing is served.
    """
    _local_served[provider] = _Read(frozenset(ids), time.monotonic())


def record_cloud_list(provider: str, ids: Collection[str]) -> None:
    """Record a successful read of a cloud provider's model list.

    Args:
        provider: The catalog provider key.
        ids: The model ids that the provider lists.
    """
    _cloud_listed[provider] = _Read(frozenset(ids), time.monotonic())


def clear_offered_models() -> None:
    """Forget every recorded read (test helper)."""
    _local_served.clear()
    _cloud_listed.clear()


def _local_max_age_s() -> float:
    from personal_agent.config import settings  # noqa: PLC0415

    return _LOCAL_MAX_AGE_INTERVALS * float(settings.slm_health_probe_interval_seconds)


def is_cloud_model_listed(key: str, config: ModelConfig) -> bool:
    """Return whether a deployment survives the provider-list check.

    Args:
        key: The catalog deployment key.
        config: The catalog.

    Returns:
        ``False`` only for a cloud deployment whose provider list was read and lacks its
        id. ``True`` for a local deployment, a provider that was never read and an unknown
        key.
    """
    definition = config.models.get(key)
    if definition is None or definition.provider is None:
        return True
    if config.placement_of(key) is Placement.LOCAL:
        return True
    read = _cloud_listed.get(definition.provider)
    return read is None or definition.id in read.ids


def is_model_offered(key: str, config: ModelConfig) -> bool:
    """Return whether a picker may offer a deployment (FRE-1816).

    Synchronous and free of any network call. Provider availability (credential or health)
    is a separate check; this one adds the per-model fact.

    Args:
        key: The catalog deployment key.
        config: The catalog.

    Returns:
        For a local deployment: its id is in a fresh served list. For a cloud deployment:
        :func:`is_cloud_model_listed`. ``False`` for a key that the catalog does not hold.
    """
    definition = config.models.get(key)
    if definition is None or definition.provider is None:
        return False
    if config.placement_of(key) is Placement.LOCAL:
        read = _local_served.get(definition.provider)
        if read is None or time.monotonic() - read.observed_monotonic > _local_max_age_s():
            return False
        return definition.id in read.ids
    return is_cloud_model_listed(key, config)


async def refresh_local_served(config: ModelConfig, *, trace_id: str | None = None) -> None:
    """Read each local provider's served list and record it.

    A failed read comes back from the helper as an empty set. That replaces the previous
    list, so a model server that stopped answering stops offering its models (fail closed).
    Never raises.

    Args:
        config: The catalog whose local providers are read.
        trace_id: Optional trace id for log correlation.
    """
    try:
        served = await check_local_served_ids(config, trace_id=trace_id)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "served_models_refresh_failed",
            error_type=type(exc).__name__,
            trace_id=trace_id,
            component="offered_models",
        )
        return
    for provider, ids in served.items():
        record_local_served(provider, ids)


def _parse_ids(body: Any) -> list[str] | None:
    """Return the model ids of a list response, or ``None`` when it is malformed or empty."""
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    if not isinstance(data, list):
        return None
    ids: list[str] = []
    for entry in data:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            return None
        ids.append(entry["id"])
    return ids


async def _fetch_provider_ids(
    provider_key: str,
    provider: ProviderDefinition,
    endpoint: _Endpoint,
    credential: str,
    *,
    trace_id: str,
) -> frozenset[str] | None:
    """Read one provider's model ids. ``None`` on any failure or an empty list. Never raises."""
    base_url = provider.base_url or endpoint.default_base_url
    if not base_url:
        return None
    url = f"{base_url.rstrip('/')}/models"
    if endpoint.style == "anthropic":
        headers = {"x-api-key": credential, "anthropic-version": _ANTHROPIC_VERSION}
    else:
        headers = {"Authorization": f"Bearer {credential}"}
    ids: list[str] = []
    try:
        async with create_guarded_http_client(timeout=_LIST_TIMEOUT_S) as client:
            after_id: str | None = None
            for _ in range(_MAX_PAGES):
                params: dict[str, str | int] = {}
                if endpoint.style == "anthropic":
                    params["limit"] = 1000
                    if after_id:
                        params["after_id"] = after_id
                resp = await client.get(url, headers=headers, params=params)
                resp.raise_for_status()
                body = resp.json()
                page = _parse_ids(body)
                if page is None:
                    raise ValueError("response is not a model list")
                ids.extend(page)
                if endpoint.style != "anthropic" or not body.get("has_more"):
                    break
                after_id = body.get("last_id")
                if not isinstance(after_id, str):
                    break
    except Exception as exc:  # noqa: BLE001
        # Log the status or the error class only. The request headers hold the credential.
        status = getattr(getattr(exc, "response", None), "status_code", None)
        log.warning(
            "model_list_read_failed",
            provider=provider_key,
            error_type=type(exc).__name__,
            status_code=status,
            trace_id=trace_id,
            component="offered_models",
        )
        return None
    if not ids:
        log.warning(
            "model_list_read_empty",
            provider=provider_key,
            trace_id=trace_id,
            component="offered_models",
        )
        return None
    return frozenset(ids)


async def refresh_cloud_lists(
    config: ModelConfig, settings: AppConfig, *, trace_id: str | None = None
) -> None:
    """Read the model list of each cloud provider that has a credential and record it.

    A provider whose read fails keeps its previous list, or none. Never raises.

    Args:
        config: The catalog whose providers and models are checked.
        settings: Live ``AppConfig``, read by each provider's ``auth_env`` field name.
        trace_id: Optional trace id for log correlation.
    """
    tid = trace_id or SystemTraceContext.new("model_list_refresh").trace_id
    used = {m.provider for m in config.models.values()}
    jobs: list[tuple[str, ProviderDefinition, _Endpoint, str]] = []
    for key, provider in config.providers.items():
        endpoint = _CLOUD_ENDPOINTS.get(key)
        if endpoint is None or key not in used or provider.placement is not Placement.CLOUD:
            continue
        credential = getattr(settings, provider.auth_env, None) if provider.auth_env else None
        if not credential:
            continue
        jobs.append((key, provider, endpoint, str(credential)))
    results = await asyncio.gather(
        *(_fetch_provider_ids(k, p, e, c, trace_id=tid) for k, p, e, c in jobs)
    )
    for (key, _provider, _endpoint, _credential), ids in zip(jobs, results, strict=True):
        if ids is None:
            continue
        record_cloud_list(key, ids)
        missing = sorted(
            model_key
            for model_key, model in config.models.items()
            if model.provider == key and model.id not in ids
        )
        if missing:
            log.warning(
                "model_list_entries_missing",
                provider=key,
                model_keys=missing,
                trace_id=tid,
                component="offered_models",
            )


async def run_cloud_list_refresh_loop(*, interval_s: float = CLOUD_LIST_REFRESH_INTERVAL_S) -> None:
    """Refresh the cloud model lists now and then every ``interval_s`` seconds, until cancelled.

    A failure of one round is logged and does not stop the loop.

    Args:
        interval_s: Seconds between rounds.
    """
    from personal_agent.config import (
        load_model_config,  # noqa: PLC0415
        settings,  # noqa: PLC0415
    )

    while True:
        try:
            await refresh_cloud_lists(load_model_config(), settings)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "model_list_refresh_round_failed",
                error_type=type(exc).__name__,
                component="offered_models",
            )
        await asyncio.sleep(interval_s)
