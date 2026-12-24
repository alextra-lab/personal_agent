# ruff: noqa: D102
"""Broker startup: the two listeners and the egress guard (ADR-0159 D4.3, D5.2; FRE-1683 AC-5).

The live port scan is ``scripts/verify_dev_broker.py``. These tests cover the decision that it
checks: each app binds one interface address, never ``0.0.0.0``, and each app has only its routes.
"""

from __future__ import annotations

from ipaddress import IPv4Address, IPv4Interface, IPv4Network

import litellm
import pytest
from fastapi.routing import APIRoute

from personal_agent.config import load_model_config
from personal_agent.dev_broker.addresses import ListenAddresses, select_listen_addresses
from personal_agent.dev_broker.config import load_broker_config
from personal_agent.dev_broker.server import check_egress_guard, check_price_map
from personal_agent.exceptions import BrokerStartupError
from personal_agent.security import DomainGuard, GuardMode

_CLOUD_SIM = IPv4Network("172.25.0.0/16")
_SCALEWAY = "https://api.scaleway.ai/v1"


class TestListenAddresses:
    def test_one_address_per_network(self) -> None:
        chosen = select_listen_addresses(
            [
                IPv4Interface("127.0.0.1/8"),
                IPv4Interface("172.25.0.14/16"),
                IPv4Interface("172.19.0.3/16"),
            ],
            control_subnet=_CLOUD_SIM,
        )
        assert chosen == ListenAddresses(
            model=IPv4Address("172.19.0.3"),
            control=IPv4Address("172.25.0.14"),
            dev_agent_subnet=IPv4Network("172.19.0.0/16"),
        )

    @pytest.mark.parametrize(
        "interfaces",
        [
            # not on cloud-sim
            [IPv4Interface("172.19.0.3/16")],
            # not on dev-agent
            [IPv4Interface("172.25.0.14/16")],
            # a third network: the dev-agent address is ambiguous
            [
                IPv4Interface("172.25.0.14/16"),
                IPv4Interface("172.19.0.3/16"),
                IPv4Interface("172.21.0.2/16"),
            ],
            # two cloud-sim addresses
            [
                IPv4Interface("172.25.0.14/16"),
                IPv4Interface("172.25.0.15/16"),
                IPv4Interface("172.19.0.3/16"),
            ],
            # a dev-agent subnet that overlaps cloud-sim
            [IPv4Interface("172.25.0.14/16"), IPv4Interface("172.24.0.3/15")],
        ],
    )
    def test_anything_but_exactly_two_networks_refuses_to_start(
        self, interfaces: list[IPv4Interface]
    ) -> None:
        with pytest.raises(BrokerStartupError):
            select_listen_addresses(interfaces, control_subnet=_CLOUD_SIM)

    def test_neither_address_is_the_wildcard(self) -> None:
        chosen = select_listen_addresses(
            [IPv4Interface("172.25.0.14/16"), IPv4Interface("172.19.0.3/16")],
            control_subnet=_CLOUD_SIM,
        )
        assert not chosen.model.is_unspecified
        assert not chosen.control.is_unspecified


_ANTHROPIC = "https://api.anthropic.com"
_OPENAI = "https://api.openai.com"
_ALL_THREE = [_SCALEWAY, _ANTHROPIC, _OPENAI]


class TestEgressGuard:
    def test_an_allowlist_of_scaleway_only_passes_when_only_scaleway_models_run(self) -> None:
        guard = DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset({"api.scaleway.ai"}))
        check_egress_guard(guard, [_SCALEWAY])

    def test_an_allowlist_of_the_three_provider_hosts_passes(self) -> None:
        hosts = frozenset({"api.scaleway.ai", "api.anthropic.com", "api.openai.com"})
        check_egress_guard(DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=hosts), _ALL_THREE)

    @pytest.mark.parametrize(
        "guard",
        [
            DomainGuard(mode=GuardMode.BLOCKLIST),
            DomainGuard(mode=GuardMode.OFF),
            DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset()),
            # a host that no model of the broker needs
            DomainGuard(
                mode=GuardMode.ALLOWLIST,
                allowlist=frozenset({"api.scaleway.ai", "api.anthropic.com"}),
            ),
            # a parent domain allows its siblings
            DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset({"scaleway.ai", "ai"})),
        ],
    )
    def test_any_other_guard_refuses_to_start_with_scaleway_models_only(
        self, guard: DomainGuard
    ) -> None:
        with pytest.raises(BrokerStartupError):
            check_egress_guard(guard, [_SCALEWAY])

    @pytest.mark.parametrize(
        "allowlist",
        [
            # a provider host is missing
            {"api.scaleway.ai", "api.anthropic.com"},
            {"api.scaleway.ai", "api.openai.com"},
            # a parent domain of a provider host
            {"api.scaleway.ai", "api.openai.com", "anthropic.com"},
            {"api.scaleway.ai", "api.anthropic.com", "openai.com"},
            {"scaleway.ai", "api.anthropic.com", "api.openai.com"},
            # a TLD
            {"api.scaleway.ai", "api.anthropic.com", "api.openai.com", "com"},
            # an extra host
            {"api.scaleway.ai", "api.anthropic.com", "api.openai.com", "github.com"},
            {"api.scaleway.ai", "api.anthropic.com", "api.openai.com", "registry.npmjs.org"},
        ],
    )
    def test_with_three_providers_the_guard_allows_exactly_their_hosts(
        self, allowlist: set[str]
    ) -> None:
        guard = DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset(allowlist))
        with pytest.raises(BrokerStartupError):
            check_egress_guard(guard, _ALL_THREE)


class TestTheModelServerHost:
    """FRE-1864 AC-1: the guard allows the model server host (the deployment's own) and no other."""

    @staticmethod
    def _slm_url() -> str:
        from personal_agent.config import settings

        return settings.resolved_slm_base_url

    @staticmethod
    def _slm_host() -> str:
        from urllib.parse import urlsplit

        host = urlsplit(TestTheModelServerHost._slm_url()).hostname
        assert host
        return host

    def test_the_committed_broker_reaches_the_model_server_at_the_slm_base_url(self) -> None:
        from urllib.parse import urlsplit

        from personal_agent.dev_broker.server import provider_urls

        urls = provider_urls(load_broker_config(), load_model_config())

        slm = [url for url in urls if url not in _ALL_THREE]
        assert [urlsplit(url).hostname for url in slm] == [self._slm_host()]
        assert urlsplit(slm[0]).netloc == urlsplit(self._slm_url()).netloc

    def test_the_four_hosts_pass_and_nothing_else_is_allowed(self) -> None:
        from personal_agent.dev_broker.server import provider_urls

        urls = provider_urls(load_broker_config(), load_model_config())
        hosts = {"api.scaleway.ai", "api.anthropic.com", "api.openai.com", self._slm_host()}

        check_egress_guard(DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset(hosts)), urls)

    @pytest.mark.parametrize("extra", ["github.com", "registry.npmjs.org", "example.ai"])
    def test_a_host_beyond_the_four_is_refused(self, extra: str) -> None:
        from personal_agent.dev_broker.server import provider_urls

        urls = provider_urls(load_broker_config(), load_model_config())
        hosts = {"api.scaleway.ai", "api.anthropic.com", "api.openai.com", self._slm_host(), extra}

        with pytest.raises(BrokerStartupError):
            check_egress_guard(
                DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset(hosts)), urls
            )

    def test_without_the_model_server_host_the_broker_refuses_to_start(self) -> None:
        from personal_agent.dev_broker.server import provider_urls

        urls = provider_urls(load_broker_config(), load_model_config())
        hosts = {"api.scaleway.ai", "api.anthropic.com", "api.openai.com"}

        with pytest.raises(BrokerStartupError, match="refuses the provider"):
            check_egress_guard(
                DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset(hosts)), urls
            )

    def test_the_guard_checks_the_host_only_so_another_port_of_that_host_is_allowed_too(
        self,
    ) -> None:
        """A known limit, stated so that it is not read as a protection. The guard has no port.

        Before FRE-1864 the probe ``http://caddy:8601`` (the artifact egress, which adds the
        Cloudflare credential) proved that the guard refused it. When the model server is behind
        that same host (the Caddy model listener, port 8600), the probe cannot hold: the host is
        allowed. What stops a call to the other listener is that the broker dials only the base
        URLs of its providers, and that Caddy answers 403 off the paths of the model listener.
        """
        guard = DomainGuard(mode=GuardMode.ALLOWLIST, allowlist=frozenset({"caddy"}))

        assert guard.check_url("http://caddy:8600/v1").allowed
        assert guard.check_url("http://caddy:8601/lib/x").allowed
        assert not guard.check_url("http://caddy-other:8601").allowed

    def test_the_compose_environment_passes_the_startup_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The broker's own compose values (origin and allowlist) pass the check together."""
        import json
        from pathlib import Path

        import yaml

        from personal_agent.config import settings
        from personal_agent.dev_broker.server import provider_urls

        compose = Path(__file__).resolve().parents[3] / "docker-compose.cloud.yml"
        environment = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"][
            "seshat-dev-broker"
        ]["environment"]
        monkeypatch.setattr(settings, "slm_base_url", environment["AGENT_SLM_BASE_URL"])
        guard = DomainGuard(
            mode=GuardMode.ALLOWLIST,
            allowlist=frozenset(json.loads(environment["AGENT_URL_GUARD_ALLOWLIST"])),
        )

        urls = provider_urls(load_broker_config(), load_model_config())

        assert "http://caddy:8600/v1" in urls
        check_egress_guard(guard, urls)

    def test_a_broker_with_no_model_server_origin_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without the origin the catalog keeps its placeholder host, and the guard refuses it."""
        from personal_agent.config import settings
        from personal_agent.dev_broker.server import provider_urls

        monkeypatch.setattr(settings, "slm_base_url", None)
        guard = DomainGuard(
            mode=GuardMode.ALLOWLIST,
            allowlist=frozenset(
                {"api.scaleway.ai", "api.anthropic.com", "api.openai.com", "caddy"}
            ),
        )

        urls = provider_urls(load_broker_config(), load_model_config())

        with pytest.raises(BrokerStartupError, match="refuses the provider"):
            check_egress_guard(guard, urls)

    def test_a_probe_on_the_model_server_host_is_dropped_not_run(self) -> None:
        """With ``caddy`` allowed, the startup check does not probe ``http://caddy:8601``."""
        guard = DomainGuard(
            mode=GuardMode.ALLOWLIST,
            allowlist=frozenset(
                {"api.scaleway.ai", "api.anthropic.com", "api.openai.com", "caddy"}
            ),
        )

        check_egress_guard(guard, [*_ALL_THREE, "http://caddy:8600/v1"])

    def test_a_dropped_probe_is_logged_not_silent(self) -> None:
        """FRE-1864 review: the startup check says which probe it could not run."""
        from structlog.testing import capture_logs

        guard = DomainGuard(
            mode=GuardMode.ALLOWLIST,
            allowlist=frozenset(
                {"api.scaleway.ai", "api.anthropic.com", "api.openai.com", "caddy"}
            ),
        )

        with capture_logs() as logs:
            check_egress_guard(guard, [*_ALL_THREE, "http://caddy:8600/v1"])

        [event] = [e for e in logs if e["event"] == "dev_broker_egress_probes_dropped"]
        assert "http://caddy:8601" in event["dropped"]

    def test_no_probe_is_dropped_without_a_local_host(self) -> None:
        from structlog.testing import capture_logs

        guard = DomainGuard(
            mode=GuardMode.ALLOWLIST,
            allowlist=frozenset({"api.scaleway.ai", "api.anthropic.com", "api.openai.com"}),
        )

        with capture_logs() as logs:
            check_egress_guard(guard, _ALL_THREE)

        assert [e for e in logs if e["event"] == "dev_broker_egress_probes_dropped"] == []


class TestProviders:
    def test_the_committed_broker_names_the_three_providers_and_the_model_server(self) -> None:
        from urllib.parse import urlsplit

        from personal_agent.config import load_model_config
        from personal_agent.dev_broker.config import load_broker_config
        from personal_agent.dev_broker.server import provider_urls

        urls = provider_urls(load_broker_config(), load_model_config())

        assert sorted(url for url in urls if url in _ALL_THREE) == sorted(_ALL_THREE)
        assert len(urls) == len(_ALL_THREE) + 1
        from personal_agent.config import settings

        slm_netloc = urlsplit(settings.resolved_slm_base_url).netloc
        assert [urlsplit(u).netloc for u in urls if u not in _ALL_THREE] == [slm_netloc]

    def test_the_urls_follow_the_models_of_the_config(self) -> None:
        from personal_agent.config import load_model_config
        from personal_agent.dev_broker.config import load_broker_config
        from personal_agent.dev_broker.server import provider_urls

        config = load_broker_config().model_copy(
            update={"models": ("glm-5.3-scaleway",), "default_model": "glm-5.3-scaleway"}
        )

        assert provider_urls(config, load_model_config()) == [_SCALEWAY]

    def test_a_local_model_is_checked_at_the_url_that_the_client_dials(self) -> None:
        """FRE-1864 review: the client dials ``endpoint or provider.base_url`` for a local model."""
        from personal_agent.config import load_model_config
        from personal_agent.dev_broker.config import load_broker_config
        from personal_agent.dev_broker.server import provider_urls

        model_config = load_model_config()
        entry = model_config.models["qwen4-35b-a3b"]
        moved = entry.model_copy(update={"endpoint": "http://model-host.test:8600"})
        model_config = model_config.model_copy(
            update={"models": {**model_config.models, "qwen4-35b-a3b": moved}}
        )
        config = load_broker_config().model_copy(
            update={"models": ("qwen4-35b-a3b",), "default_model": "qwen4-35b-a3b"}
        )

        assert provider_urls(config, model_config) == ["http://model-host.test:8600"]

    def test_a_cloud_model_keeps_the_provider_url_whatever_its_endpoint(self) -> None:
        from personal_agent.config import load_model_config
        from personal_agent.dev_broker.config import load_broker_config
        from personal_agent.dev_broker.server import provider_urls

        model_config = load_model_config()
        entry = model_config.models["glm-5.3-scaleway"]
        moved = entry.model_copy(update={"endpoint": "http://elsewhere.test"})
        model_config = model_config.model_copy(
            update={"models": {**model_config.models, "glm-5.3-scaleway": moved}}
        )
        config = load_broker_config().model_copy(
            update={"models": ("glm-5.3-scaleway",), "default_model": "glm-5.3-scaleway"}
        )

        assert provider_urls(config, model_config) == [_SCALEWAY]

    def test_a_missing_key_refuses_to_start_and_names_the_setting_not_the_value(self) -> None:
        from types import SimpleNamespace

        from personal_agent.config import load_model_config
        from personal_agent.dev_broker.config import load_broker_config
        from personal_agent.dev_broker.server import check_provider_credentials

        secrets = SimpleNamespace(
            scaleway_secret_key="sk-scaleway-value",
            anthropic_api_key=None,
            openai_api_key="",
        )

        with pytest.raises(BrokerStartupError) as raised:
            check_provider_credentials(load_broker_config(), load_model_config(), secrets)

        message = str(raised.value)
        assert "AGENT_ANTHROPIC_API_KEY" in message
        assert "AGENT_OPENAI_API_KEY" in message
        assert "AGENT_SCALEWAY_SECRET_KEY" not in message
        # FRE-1811: the message also names the `.env` variable that feeds each container name.
        assert "DEV_BROKER_ANTHROPIC_API_KEY" in message
        assert "DEV_BROKER_OPENAI_API_KEY" in message
        assert "DEV_BROKER_SCALEWAY_SECRET_KEY" not in message
        assert "sk-scaleway-value" not in message

    def test_all_keys_set_passes(self) -> None:
        from types import SimpleNamespace

        from personal_agent.config import load_model_config
        from personal_agent.dev_broker.config import load_broker_config
        from personal_agent.dev_broker.server import check_provider_credentials

        secrets = SimpleNamespace(
            scaleway_secret_key="a", anthropic_api_key="b", openai_api_key="c"
        )

        check_provider_credentials(load_broker_config(), load_model_config(), secrets)

    @pytest.mark.parametrize("check", ["urls", "credentials"])
    def test_a_model_that_is_not_in_the_catalog_is_a_startup_error_not_a_key_error(
        self, check: str
    ) -> None:
        from types import SimpleNamespace

        from personal_agent.config import load_model_config
        from personal_agent.dev_broker.config import load_broker_config
        from personal_agent.dev_broker.server import check_provider_credentials, provider_urls

        config = load_broker_config().model_copy(update={"models": ("glm-5.3-scalewya",)})
        secrets = SimpleNamespace(scaleway_secret_key="a")

        with pytest.raises(BrokerStartupError, match="glm-5.3-scalewya") as raised:
            if check == "urls":
                provider_urls(config, load_model_config())
            else:
                check_provider_credentials(config, load_model_config(), secrets)

        assert "not in the model catalog" in str(raised.value)

    @pytest.mark.parametrize("check", ["urls", "credentials"])
    def test_a_catalog_entry_without_a_provider_has_its_own_message(self, check: str) -> None:
        from types import SimpleNamespace

        from personal_agent.dev_broker.config import load_broker_config
        from personal_agent.dev_broker.server import check_provider_credentials, provider_urls

        config = load_broker_config().model_copy(update={"models": ("local-model",)})
        catalog = SimpleNamespace(
            models={"local-model": SimpleNamespace(provider=None)}, providers={}
        )

        with pytest.raises(BrokerStartupError, match="local-model") as raised:
            if check == "urls":
                provider_urls(config, catalog)  # type: ignore[arg-type]
            else:
                check_provider_credentials(config, catalog, SimpleNamespace())  # type: ignore[arg-type]

        assert "no provider" in str(raised.value)
        assert "not in the model catalog" not in str(raised.value)


class TestApps:
    def test_the_model_app_has_only_the_chat_route(self) -> None:
        from personal_agent.dev_broker.model_route import build_model_app

        app = build_model_app(object())  # type: ignore[arg-type]
        assert {r.path for r in app.routes if isinstance(r, APIRoute)} == {"/v1/chat/completions"}
        assert app.openapi_url is None and app.docs_url is None

    def test_the_control_app_has_only_the_relay_and_health(self) -> None:
        from personal_agent.dev_broker.relay import build_control_app

        app = build_control_app(
            secret="s",
            ledger=object(),  # type: ignore[arg-type]
            resolver=object(),  # type: ignore[arg-type]
            subnet=IPv4Network("172.19.0.0/16"),
            opencode_port=4096,
            clock=object(),  # type: ignore[arg-type]
        )
        assert {r.path for r in app.routes if isinstance(r, APIRoute)} == {
            "/healthz",
            "/relay/{job_id}/{path:path}",
        }
        assert app.openapi_url is None and app.docs_url is None

    def test_the_control_app_needs_a_secret(self) -> None:
        from personal_agent.dev_broker.relay import build_control_app

        with pytest.raises(ValueError, match="secret"):
            build_control_app(
                secret="",
                ledger=object(),  # type: ignore[arg-type]
                resolver=object(),  # type: ignore[arg-type]
                subnet=IPv4Network("172.19.0.0/16"),
                opencode_port=4096,
                clock=object(),  # type: ignore[arg-type]
            )


class TestReconciler:
    @pytest.mark.asyncio
    async def test_sweeps_at_once_and_survives_a_failed_sweep(self) -> None:
        import asyncio
        from datetime import datetime, timezone

        from personal_agent.dev_broker.server import reconcile_forever

        from .fakes import FakeClock

        calls: list[float] = []

        class _Ledger:
            async def settle_stale(self, *, now: datetime, older_than_seconds: float) -> int:
                calls.append(older_than_seconds)
                if len(calls) == 1:
                    raise RuntimeError("database down")
                if len(calls) == 3:
                    raise asyncio.CancelledError
                return 2

        with pytest.raises(asyncio.CancelledError):
            await reconcile_forever(
                _Ledger(),  # type: ignore[arg-type]
                FakeClock(datetime(2026, 11, 7, tzinfo=timezone.utc)),
                older_than_seconds=210,
                interval_seconds=60,
            )
        assert calls == [210, 210, 210]


class TestSweepBeforeServing:
    """FRE-1984: the broker starts for a job. A stopped broker settles nothing, so a start does."""

    @pytest.mark.asyncio
    async def test_the_start_sweep_settles_stale_calls_with_the_stale_age(self) -> None:
        from datetime import datetime, timezone

        from personal_agent.dev_broker.server import sweep_before_serving

        from .fakes import FakeClock

        seen: list[float] = []

        class _Ledger:
            async def settle_stale(self, *, now: datetime, older_than_seconds: float) -> int:
                seen.append(older_than_seconds)
                return 3

        swept = await sweep_before_serving(
            _Ledger(),  # type: ignore[arg-type]
            FakeClock(datetime(2026, 12, 24, tzinfo=timezone.utc)),
            older_than_seconds=210,
        )
        assert (swept, seen) == (3, [210])

    @pytest.mark.asyncio
    async def test_a_failed_start_sweep_does_not_stop_the_broker_from_starting(self) -> None:
        from datetime import datetime, timezone

        from personal_agent.dev_broker.server import sweep_before_serving

        from .fakes import FakeClock

        class _Ledger:
            async def settle_stale(self, *, now: datetime, older_than_seconds: float) -> int:
                raise RuntimeError("database down")

        assert (
            await sweep_before_serving(
                _Ledger(),  # type: ignore[arg-type]
                FakeClock(datetime(2026, 12, 24, tzinfo=timezone.utc)),
                older_than_seconds=210,
            )
            == 0
        )

    def test_run_sweeps_before_it_builds_the_listeners(self) -> None:
        import inspect

        from personal_agent.dev_broker import server

        source = inspect.getsource(server.run)
        assert source.index("await sweep_before_serving(") < source.index("servers = [")
        assert source.index("await sweep_before_serving(") < source.index("asyncio.gather(")


class TestSignals:
    def test_the_servers_install_no_signal_handler(self) -> None:
        """One broker handler stops both servers; uvicorn's own capture would kill the process."""
        import signal

        import uvicorn

        from personal_agent.dev_broker.server import _Server

        before = signal.getsignal(signal.SIGTERM)
        server = _Server(uvicorn.Config(app=lambda *_: None, host="127.0.0.1", port=1))
        with server.capture_signals():
            assert signal.getsignal(signal.SIGTERM) is before


class TestPriceMapCheck:
    """FRE-1810 review: a model with a ``tiered_pricing`` table would be under-reserved.

    litellm reads that table before the ``_above_<N>k_tokens`` keys (1.106.0 in
    ``_get_tiered_base_costs``; 1.114.2 in its Rust price engine, FRE-1937), and the reservation
    reads only the keys.
    """

    def test_the_committed_models_have_no_tiered_pricing(self) -> None:
        check_price_map(load_broker_config(), load_model_config())

    @pytest.mark.parametrize("key", ["claude_sonnet", "gpt-6.1-sol"])
    @pytest.mark.parametrize("map_key_of", ["id", "provider/id"])
    def test_a_tiered_pricing_entry_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, key: str, map_key_of: str
    ) -> None:
        model_config = load_model_config()
        entry = model_config.models[key]
        map_key = entry.id if map_key_of == "id" else f"{entry.provider}/{entry.id}"
        monkeypatch.setitem(
            litellm.model_cost,
            map_key,
            {
                **litellm.model_cost.get(map_key, {}),
                "tiered_pricing": [{"range": [0, 32000], "input_cost_per_token": 1e-06}],
            },
        )

        with pytest.raises(BrokerStartupError, match=key):
            check_price_map(load_broker_config(), model_config)

    def test_an_empty_table_is_not_a_tier(self, monkeypatch: pytest.MonkeyPatch) -> None:
        model_config = load_model_config()
        entry = model_config.models["claude_sonnet"]
        monkeypatch.setitem(
            litellm.model_cost, entry.id, {**litellm.model_cost[entry.id], "tiered_pricing": []}
        )

        check_price_map(load_broker_config(), model_config)
