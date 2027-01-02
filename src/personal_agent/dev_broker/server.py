"""Broker process: startup checks, the two listeners, shutdown (ADR-0159 D4.3, D4.4, D5; FRE-1683).

The broker refuses to start unless:

- it has exactly one address in the ``cloud-sim`` subnet and exactly one other address (its
  ``dev-agent`` address). The control API binds the first, the model route the second, and neither
  binds ``0.0.0.0``;
- the control secret and the key of each provider that one of its models names are set
  (Scaleway, Anthropic and OpenAI for the committed config, FRE-1808);
- the process egress guard allows the host of each of those providers (and, for a model on a local
  provider, the host of the model server: ``AGENT_SLM_BASE_URL``) and refuses every other probe host;
- the budget role declarations agree (``validate_role_totality``).
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Awaitable, Callable, Iterator, Sequence
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import asyncpg  # type: ignore[import-untyped]
import structlog
import uvicorn

from personal_agent.dev_broker.addresses import interface_addresses, select_listen_addresses
from personal_agent.dev_broker.clock import Clock, SystemClock
from personal_agent.dev_broker.config import BrokerConfig, load_broker_config
from personal_agent.dev_broker.dispatch import LiteLLMDispatcher
from personal_agent.dev_broker.ledger import SpendLedger
from personal_agent.dev_broker.model_route import ModelRoute, build_model_app
from personal_agent.dev_broker.overrides import BROKER_OVERRIDES_VIEW, PriceOverrides
from personal_agent.dev_broker.relay import build_control_app, resolve_ipv4
from personal_agent.dev_broker.telemetry import BrokerEventFilter
from personal_agent.exceptions import BrokerStartupError
from personal_agent.llm_client.models import ModelConfig, Placement, litellm_model_string
from personal_agent.llm_client.pricing import price_map_entry
from personal_agent.security import DomainGuard, GuardMode

if TYPE_CHECKING:
    from personal_agent.telemetry.es_handler import ElasticsearchHandler

log = structlog.get_logger(__name__)

#: Hosts that the broker's egress guard must refuse, whatever its models. A sibling and an unrelated
#: ``.ai`` host catch an allowlist entry for a parent domain, because the guard also matches parent
#: domains. The guard matches a host and not a port. When a model's host is ``caddy`` (the model
#: server of FRE-1864, port 8600), ``http://caddy:8601`` (the artifact egress, which adds the
#: Cloudflare credential) is allowed with it, and the check cannot probe it: it filters the hosts
#: of the models, and logs each probe that it drops. What refuses the broker on every Caddy
#: listener but ``:8600`` is the Caddyfile (``broker_refuse``, the broker's pinned cloud-sim
#: address). ``tests/scripts/test_caddy_broker_refuse.py`` proves it on a scratch Caddy.
_ALWAYS_REFUSED = (
    "https://example.ai",
    "https://registry.npmjs.org",
    "https://github.com",
    "http://caddy:8601",
    "http://169.254.169.254",
)
#: The provider hosts. One that no model of the broker needs must be refused too.
_VENDOR_HOSTS = (
    "https://api.scaleway.ai",
    "https://api.anthropic.com",
    "https://api.openai.com",
)


def _host(url: str) -> str:
    return urlsplit(url).hostname or url


def _provider_of(model_config: ModelConfig, key: str) -> str:
    """Return the provider name of a catalog entry.

    Raises:
        BrokerStartupError: The key is not in the catalog, or its entry names no provider.
    """
    entry = model_config.models.get(key)
    if entry is None:
        raise BrokerStartupError(f"the broker's model {key!r} is not in the model catalog")
    if entry.provider is None:
        raise BrokerStartupError(f"the broker's model {key!r} has no provider in the catalog")
    return entry.provider


def provider_urls(config: BrokerConfig, model_config: ModelConfig) -> list[str]:
    """Return the URL that the client dials for each model of the broker.

    The client dials the model's own ``endpoint`` for a local provider, and falls back to the
    provider's base URL (``LiteLLMClient._build_local_request``). It dials the provider's base URL
    for a cloud provider, or the host of its known default. This function follows the same rule, so
    the check reads the URL that is dialled.

    Args:
        config: The broker config.
        model_config: The model catalog.

    Returns:
        The URLs, one for each provider, in the order of the models.

    Raises:
        BrokerStartupError: If a model is not in the catalog, has no provider, or its provider has
            no known URL.
    """
    from personal_agent.llm_client.litellm_client import _KNOWN_DEFAULT_HOSTS  # noqa: PLC0415

    urls: list[str] = []
    for key in config.models:
        name = _provider_of(model_config, key)
        provider = model_config.providers.get(name)
        url = None if provider is None else provider.base_url or _KNOWN_DEFAULT_HOSTS.get(name)
        if provider is not None and provider.placement is Placement.LOCAL:
            url = model_config.models[key].endpoint or url
        if url is None:
            raise BrokerStartupError(f"the provider {name!r} has no known URL")
        if url not in urls:
            urls.append(url)
    return urls


def check_provider_credentials(
    config: BrokerConfig, model_config: ModelConfig, settings: object
) -> None:
    """Refuse to start unless each provider of the broker's models has its key.

    Args:
        config: The broker config.
        model_config: The model catalog.
        settings: The application settings. The check reads the field that each provider names
            in its ``auth_env``.

    Raises:
        BrokerStartupError: If a model is not in the catalog or has no provider, or a key is
            missing. The message names the container variable and the `.env` variable that
            feeds it, never a value.
    """
    missing: list[str] = []
    for key in config.models:
        provider = model_config.providers.get(_provider_of(model_config, key))
        if provider is None or not provider.auth_env:
            continue
        variable = f"AGENT_{provider.auth_env.upper()}"
        if not getattr(settings, provider.auth_env, None) and variable not in missing:
            missing.append(variable)
    if missing:
        # In compose, `DEV_BROKER_<name>` in `.env` feeds `AGENT_<name>` in the container (FRE-1811).
        named = [f"{v} (.env: DEV_BROKER_{v.removeprefix('AGENT_')})" for v in missing]
        raise BrokerStartupError(f"the provider keys are not set: {', '.join(named)}")


def check_egress_guard(guard: DomainGuard, provider_urls: Sequence[str]) -> None:
    """Refuse to start unless the guard allows the providers and nothing else that it probes.

    Args:
        guard: The process egress guard that ``LiteLLMClient`` uses.
        provider_urls: The URL that the client dials for each model of the broker
            (:func:`provider_urls`).

    Raises:
        BrokerStartupError: If the guard is not an allowlist, refuses a provider, or allows any
            probe host.
    """
    if guard.mode is not GuardMode.ALLOWLIST:
        raise BrokerStartupError(
            f"the broker's egress guard must be an allowlist, not {guard.mode}"
        )
    refused = [url for url in provider_urls if not guard.check_url(url).allowed]
    if refused:
        raise BrokerStartupError(f"the egress guard refuses the provider {', '.join(refused)}")
    hosts = {_host(url) for url in provider_urls}
    # A sibling of each provider host catches an allowlist entry for a parent domain.
    siblings = [f"https://other.{host.split('.', 1)[1]}" for host in sorted(hosts) if "." in host]
    probes = [
        url for url in (*_ALWAYS_REFUSED, *_VENDOR_HOSTS, *siblings) if _host(url) not in hosts
    ]
    dropped = [url for url in _ALWAYS_REFUSED if url not in probes]
    if dropped:
        # A probe on the host of a model cannot hold: the guard has no port. Say so.
        log.info("dev_broker_egress_probes_dropped", dropped=dropped, trace_id=None)
    allowed = [url for url in probes if guard.check_url(url).allowed]
    if allowed:
        raise BrokerStartupError(f"the egress guard allows more than the providers: {allowed}")


def check_price_map(config: BrokerConfig, model_config: ModelConfig) -> None:
    """Refuse to start if a model of the broker has a ``tiered_pricing`` table in the price map.

    litellm reads that table before the ``_above_<N>k_tokens`` keys and picks a tier
    of its own (1.106.0 in ``_get_tiered_base_costs``; 1.114.2 in its Rust price engine, FRE-1937). The reservation reads only the
    keys (:mod:`personal_agent.dev_broker.worst_case`), so a model with such a table could be
    under-reserved without any sign.

    Args:
        config: The broker config.
        model_config: The model catalog.

    Raises:
        BrokerStartupError: If a model is not in the catalog, or the price map holds a
            ``tiered_pricing`` table for it. The message names the model key.
    """
    tiered: list[str] = []
    for key in config.models:
        model = model_config.models.get(key)
        if model is None:
            raise BrokerStartupError(f"the broker's model {key!r} is not in the model catalog")
        for map_key in (model.id, litellm_model_string(model.provider or "", model.id)):
            entry = price_map_entry(map_key)
            if entry is not None and entry.get("tiered_pricing") and key not in tiered:
                tiered.append(key)
    if tiered:
        raise BrokerStartupError(
            f"the price map has a tiered_pricing table for {', '.join(tiered)}; "
            "the reservation does not read it"
        )


async def attach_es_handler(
    url: str, index_prefix: str, *, quiet_failure: bool = False
) -> ElasticsearchHandler | None:
    """Ship the broker's events to Elasticsearch, behind :class:`BrokerEventFilter` (FRE-1831).

    The broker works without it: an Elasticsearch that does not answer leaves the events on the
    console only.

    Args:
        url: The Elasticsearch URL.
        index_prefix: The index prefix (``agent-logs``).
        quiet_failure: Log nothing when Elasticsearch does not answer. The endless retry sets it
            after its list of fast tries (FRE-1851).

    Returns:
        The attached handler, or ``None`` when Elasticsearch did not answer.
    """
    from personal_agent.telemetry import add_elasticsearch_handler  # noqa: PLC0415
    from personal_agent.telemetry.es_handler import ElasticsearchHandler  # noqa: PLC0415

    handler = ElasticsearchHandler(url, index_prefix=index_prefix)
    if not await (handler.connect(log_failure=False) if quiet_failure else handler.connect()):
        if not quiet_failure:
            log.warning("dev_broker_es_unavailable", trace_id=None)
        return None
    handler.addFilter(BrokerEventFilter())
    add_elasticsearch_handler(handler)
    log.info("dev_broker_es_attached", trace_id=None)
    return handler


#: Seconds to wait before each further attempt to attach the Elasticsearch handler. The first
#: attempt is at once. The list is the fast start: about nine minutes in all, no wait over a
#: minute. The retries go on after it, each ``ES_ATTACH_STEADY_DELAY`` seconds (FRE-1851).
ES_ATTACH_DELAYS: tuple[float, ...] = (
    2.0,
    4.0,
    8.0,
    15.0,
    30.0,
    60.0,
    60.0,
    60.0,
    60.0,
    60.0,
    60.0,
)

#: Seconds between the tries after the list of delays.
ES_ATTACH_STEADY_DELAY: float = 60.0


async def attach_es_with_retry(
    url: str,
    index_prefix: str,
    *,
    delays: Sequence[float] = ES_ATTACH_DELAYS,
    steady_delay: float = ES_ATTACH_STEADY_DELAY,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> ElasticsearchHandler:
    """Attach the Elasticsearch handler, and retry while Elasticsearch does not answer (FRE-1831).

    Elasticsearch can start after the broker, and the broker must not start later because of it.
    Run this as a background task (:func:`start_es_attach`). The retries do not end: after the
    list of delays it logs one line that it goes on, then tries every ``steady_delay`` seconds
    with no line per try, until it attaches. Cancel the task to stop it (FRE-1851).

    Args:
        url: The Elasticsearch URL.
        index_prefix: The index prefix (``agent-logs``).
        delays: The seconds to wait before each of the first retries.
        steady_delay: The seconds to wait between the tries after ``delays``.
        sleep: The wait. A test passes its own.

    Returns:
        The attached handler.
    """
    for delay in (None, *delays):
        if delay is not None:
            await sleep(delay)
        handler = await attach_es_handler(url, index_prefix)
        if handler is not None:
            return handler
    log.warning("dev_broker_es_attach_continuing", every_seconds=steady_delay, trace_id=None)
    while True:
        await sleep(steady_delay)
        handler = await attach_es_handler(url, index_prefix, quiet_failure=True)
        if handler is not None:
            return handler


def start_es_attach(url: str, index_prefix: str) -> asyncio.Task[ElasticsearchHandler]:
    """Start the attach in the background and return at once.

    Args:
        url: The Elasticsearch URL.
        index_prefix: The index prefix.

    Returns:
        The task. Its result is the handler. It ends only when it attaches or is cancelled.
    """
    return asyncio.create_task(attach_es_with_retry(url, index_prefix))


class _Server(uvicorn.Server):
    """A uvicorn server that leaves signals to the broker.

    Two servers that each capture SIGTERM pass it from one to the other, and the last re-raise
    falls to the default handler, which kills the process before its cleanup runs. The broker
    installs one handler that stops both servers instead.
    """

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Install no signal handler."""
        yield


#: Seconds past the call limit after which a ``reserved`` call is stale, and the sweep interval.
STALE_MARGIN_SECONDS = 60.0
SWEEP_INTERVAL_SECONDS = 60.0


async def reconcile_forever(
    ledger: SpendLedger, clock: Clock, *, older_than_seconds: float, interval_seconds: float
) -> None:
    """Settle stale reservations at once, then on every interval, until cancelled.

    Args:
        ledger: The spend ledger.
        clock: The time source.
        older_than_seconds: The age past which a ``reserved`` call is stale.
        interval_seconds: Time between sweeps.
    """
    while True:
        try:
            swept = await ledger.settle_stale(
                now=clock.now(), older_than_seconds=older_than_seconds
            )
            if swept:
                log.warning("dev_broker_stale_reservations_settled", count=swept, trace_id=None)
        except Exception as exc:  # noqa: BLE001 — a failed sweep retries at the next interval
            log.error(
                "dev_broker_stale_sweep_failed",
                error_type=type(exc).__name__,
                trace_id=None,
            )
        await clock.sleep(interval_seconds)


async def sweep_before_serving(
    ledger: SpendLedger, clock: Clock, *, older_than_seconds: float
) -> int:
    """Settle the stale reservations once, before any listener binds (FRE-1984).

    The gateway stops the broker when no job needs it and starts it for the next job. A stop that
    killed a call, or a crash, leaves a ``reserved`` row that nothing settles while the broker is
    off. This sweep runs first, so the first call of a new job sees settled counters. A failed
    sweep is logged and the broker still starts: the periodic sweep retries it.

    Args:
        ledger: The spend ledger.
        clock: The time source.
        older_than_seconds: The age past which a ``reserved`` call is stale.

    Returns:
        The number of calls settled, or 0 when the sweep failed.
    """
    try:
        swept = await ledger.settle_stale(now=clock.now(), older_than_seconds=older_than_seconds)
    except Exception as exc:  # noqa: BLE001 — the periodic sweep retries
        log.error("dev_broker_stale_sweep_failed", error_type=type(exc).__name__, trace_id=None)
        return 0
    if swept:
        log.warning("dev_broker_stale_reservations_settled", count=swept, trace_id=None)
    return swept


async def run(config: BrokerConfig) -> None:
    """Start the broker and serve until a signal stops it.

    Args:
        config: The broker config.

    Raises:
        BrokerStartupError: If a startup check fails.
    """
    from personal_agent.config import load_model_config  # noqa: PLC0415
    from personal_agent.config.settings import get_settings  # noqa: PLC0415
    from personal_agent.cost_gate import (  # noqa: PLC0415
        CostGate,
        load_budget_config,
        set_default_gate,
        validate_role_totality,
    )
    from personal_agent.llm_client.cost_tracker import (  # noqa: PLC0415
        _normalize_asyncpg_dsn,
        get_cost_tracker_service,
    )
    from personal_agent.llm_client.pricing import register_model_pricing  # noqa: PLC0415
    from personal_agent.security import get_domain_guard  # noqa: PLC0415

    settings = get_settings()
    secret = settings.dev_broker_control_secret
    if not secret:
        raise BrokerStartupError("AGENT_DEV_BROKER_CONTROL_SECRET is not set")

    addresses = select_listen_addresses(interface_addresses(), control_subnet=config.control_subnet)
    model_config = load_model_config()
    check_provider_credentials(config, model_config, settings)
    check_egress_guard(get_domain_guard(), provider_urls(config, model_config))
    register_model_pricing(model_config)
    check_price_map(config, model_config)

    budget_config = load_budget_config()
    validate_role_totality(budget_config)
    # The broker's role has no grant on settings_overrides: it reads the owner's caps and prices
    # through the view broker_overrides (FRE-1988).
    gate = CostGate(
        config=budget_config,
        db_url=settings.database_url,
        overrides_relation=BROKER_OVERRIDES_VIEW,
    )
    await gate.connect()
    set_default_gate(gate)
    cost_tracker = get_cost_tracker_service()
    await cost_tracker.connect()
    pool = await asyncpg.create_pool(
        _normalize_asyncpg_dsn(settings.database_url), min_size=1, max_size=10, command_timeout=10
    )
    es_attach = start_es_attach(settings.elasticsearch_url, settings.elasticsearch_index_prefix)
    clock = SystemClock()
    ledger = SpendLedger(pool, month_cap_usd=config.month_cap_usd)
    stale_after = (
        max(config.call_timeout_seconds, config.local_call_timeout_seconds) + STALE_MARGIN_SECONDS
    )
    await sweep_before_serving(ledger, clock, older_than_seconds=stale_after)
    price_overrides = PriceOverrides(pool, clock)
    await price_overrides.catalog(model_config.models)  # read the owner's edits before serving
    route = ModelRoute(
        config=config,
        ledger=ledger,
        dispatcher=LiteLLMDispatcher(config.models),
        catalog=model_config.models,
        clock=clock,
        providers=model_config.providers,
        overrides=price_overrides,
    )
    control_app = build_control_app(
        secret=secret,
        ledger=ledger,
        resolver=resolve_ipv4,
        subnet=addresses.dev_agent_subnet,
        opencode_port=config.opencode_port,
        clock=clock,
    )
    servers = [
        _Server(
            uvicorn.Config(
                build_model_app(route),
                host=str(addresses.model),
                port=config.model_port,
                lifespan="off",
                access_log=False,
                log_config=None,
                # In-flight model calls finish and settle before the process exits.
                timeout_graceful_shutdown=int(
                    max(config.call_timeout_seconds, config.local_call_timeout_seconds)
                )
                + 10,
            )
        ),
        _Server(
            uvicorn.Config(
                control_app,
                host=str(addresses.control),
                port=config.control_port,
                lifespan="off",
                access_log=False,
                log_config=None,
                # Relayed event streams never end on their own.
                timeout_graceful_shutdown=5,
            )
        ),
    ]

    def stop() -> None:
        for server in servers:
            server.should_exit = True

    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop)
    log.info(
        "dev_broker_started",
        model_listener=f"{addresses.model}:{config.model_port}",
        control_listener=f"{addresses.control}:{config.control_port}",
        job_cap_usd=float(config.job_cap_usd),
        month_cap_usd=float(config.month_cap_usd),
        models=list(config.models),
        trace_id=None,
    )
    sweeper = asyncio.create_task(
        reconcile_forever(
            ledger,
            clock,
            older_than_seconds=stale_after,
            interval_seconds=SWEEP_INTERVAL_SECONDS,
        )
    )
    try:
        await asyncio.gather(*(server.serve() for server in servers))
    finally:
        sweeper.cancel()
        await pool.close()
        await cost_tracker.disconnect()
        await gate.disconnect()
        log.info("dev_broker_stopped", trace_id=None)
        es_handler = None
        if es_attach.done() and not es_attach.cancelled() and es_attach.exception() is None:
            es_handler = es_attach.result()
        else:
            es_attach.cancel()
        if es_handler is not None:
            from personal_agent.telemetry import detach_elasticsearch_handler  # noqa: PLC0415

            await detach_elasticsearch_handler(es_handler)


def main(argv: Sequence[str]) -> int:
    """Run the broker. ``--health`` never reaches here (see ``__main__`` and ``health``).

    Args:
        argv: Command-line arguments without the program name. Unused.

    Returns:
        The exit status.
    """
    from personal_agent.telemetry.logger import configure_logging  # noqa: PLC0415

    del argv
    config = load_broker_config()
    configure_logging()
    asyncio.run(run(config))
    return 0
