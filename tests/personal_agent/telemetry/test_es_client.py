"""The Elasticsearch client factory and its settings (FRE-361)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from personal_agent.config.settings import AppConfig
from personal_agent.exceptions import ElasticsearchCredentialsMissingError
from personal_agent.telemetry import es_client
from personal_agent.telemetry.es_client import (
    MISSING_CREDENTIALS_MESSAGE,
    build_es_client,
    es_basic_auth,
    require_es_credentials,
)

_PASSWORD = "s3cret-value-for-test-only"  # noqa: S105


def _config(**fields: Any) -> AppConfig:
    return AppConfig(**fields)


class _FakeClient:
    """Stands in for ``AsyncElasticsearch`` and records how it was built."""

    def __init__(self, hosts: list[str], **options: Any) -> None:
        self.hosts = hosts
        self.options = options


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> type[_FakeClient]:
    import elasticsearch

    monkeypatch.setattr(elasticsearch, "AsyncElasticsearch", _FakeClient)
    return _FakeClient


class TestBasicAuth:
    def test_none_when_nothing_is_set(self) -> None:
        assert es_basic_auth(_config()) is None

    def test_pair_when_both_are_set(self) -> None:
        cfg = _config(elasticsearch_username="seshat_gateway", elasticsearch_password=_PASSWORD)
        assert es_basic_auth(cfg) == ("seshat_gateway", _PASSWORD)

    def test_half_a_credential_is_not_sent(self) -> None:
        assert es_basic_auth(_config(elasticsearch_username="seshat_gateway")) is None
        assert es_basic_auth(_config(elasticsearch_password=_PASSWORD)) is None

    def test_empty_password_is_not_sent(self) -> None:
        cfg = _config(elasticsearch_username="seshat_gateway", elasticsearch_password="")
        assert es_basic_auth(cfg) is None

    def test_password_is_a_secret_in_every_rendering(self) -> None:
        cfg = _config(elasticsearch_username="seshat_gateway", elasticsearch_password=_PASSWORD)
        assert isinstance(cfg.elasticsearch_password, SecretStr)
        for text in (repr(cfg), str(cfg), cfg.model_dump_json(), repr(cfg.model_dump())):
            assert _PASSWORD not in text


class TestFactory:
    def test_credential_goes_as_basic_auth_and_never_in_the_url(
        self, fake_client: type[_FakeClient]
    ) -> None:
        cfg = _config(elasticsearch_username="seshat_gateway", elasticsearch_password=_PASSWORD)
        client = build_es_client("http://elasticsearch:9200", config=cfg, request_timeout=30)
        assert isinstance(client, _FakeClient)
        assert client.hosts == ["http://elasticsearch:9200"]
        assert client.options["basic_auth"] == ("seshat_gateway", _PASSWORD)
        assert client.options["request_timeout"] == 30
        assert _PASSWORD not in "".join(client.hosts)

    def test_no_basic_auth_option_without_a_credential(
        self, fake_client: type[_FakeClient]
    ) -> None:
        client = build_es_client("http://localhost:9201", config=_config())
        assert isinstance(client, _FakeClient)
        assert "basic_auth" not in client.options

    def test_options_are_passed_only_when_given(self, fake_client: type[_FakeClient]) -> None:
        client = build_es_client("http://localhost:9201", config=_config())
        assert isinstance(client, _FakeClient)
        assert client.options == {}

    def test_url_defaults_to_the_setting(self, fake_client: type[_FakeClient]) -> None:
        cfg = _config(elasticsearch_url="http://es.internal:9200")
        client = build_es_client(config=cfg)
        assert isinstance(client, _FakeClient)
        assert client.hosts == ["http://es.internal:9200"]

    def test_real_client_carries_the_authorization_header(self) -> None:
        cfg = _config(elasticsearch_username="seshat_gateway", elasticsearch_password=_PASSWORD)
        client = build_es_client("http://localhost:9201", config=cfg)
        headers = client._headers  # type: ignore[attr-defined]
        assert str(headers.get("authorization", "")).startswith("Basic ")
        assert _PASSWORD not in repr(client)


class TestCloudRefusal:
    def test_cloud_without_a_password_is_refused_with_the_fixed_message(self) -> None:
        cfg = _config(
            deployment_profile="cloud",
            elasticsearch_username="seshat_gateway",
            elasticsearch_security_enabled=True,
        )
        with pytest.raises(ElasticsearchCredentialsMissingError) as raised:
            require_es_credentials(cfg)
        assert str(raised.value) == MISSING_CREDENTIALS_MESSAGE

    def test_the_refusal_is_not_a_pydantic_error(self) -> None:
        """A ``ValidationError`` prints a tail of the raw settings. Building the config must work."""
        cfg = _config(deployment_profile="cloud", elasticsearch_security_enabled=True)
        assert cfg.elasticsearch_password is None
        with pytest.raises(ElasticsearchCredentialsMissingError):
            require_es_credentials(cfg)

    def test_the_message_holds_no_setting_value(self) -> None:
        cfg = _config(
            deployment_profile="cloud",
            elasticsearch_username="seshat_gateway",
            elasticsearch_security_enabled=True,
            neo4j_password="neo4j-secret-value-for-test",  # noqa: S106
        )
        with pytest.raises(ElasticsearchCredentialsMissingError) as raised:
            require_es_credentials(cfg)
        assert "neo4j-secret-value-for-test" not in str(raised.value)
        assert "seshat_gateway" not in str(raised.value)

    def test_cloud_without_a_password_starts_while_security_is_off(self) -> None:
        """A rebuild before the secret exists must not stop the gateway (FRE-361 review)."""
        from tests._helpers.log_capture import capture_log_records

        cfg = _config(deployment_profile="cloud", elasticsearch_username="seshat_gateway")
        assert cfg.elasticsearch_security_enabled is False
        with capture_log_records() as records:
            require_es_credentials(cfg)
        warned = [r for r in records if r.get("event") == "elasticsearch_credential_missing_security_off"]
        assert len(warned) == 1
        assert warned[0]["setting"] == "AGENT_ELASTICSEARCH_PASSWORD"
        assert "seshat_gateway" not in str(warned[0])

    def test_security_is_off_unless_the_setting_says_on(self) -> None:
        assert _config().elasticsearch_security_enabled is False

    def test_cloud_with_a_credential_starts(self) -> None:
        cfg = _config(
            deployment_profile="cloud",
            elasticsearch_username="seshat_gateway",
            elasticsearch_password=_PASSWORD,
            elasticsearch_security_enabled=True,
        )
        require_es_credentials(cfg)

    @pytest.mark.parametrize("profile", ["local", "eval"])
    def test_other_profiles_need_none(self, profile: str) -> None:
        require_es_credentials(_config(deployment_profile=profile))


def test_module_has_no_model_validator() -> None:
    """The refusal must stay a plain function (see the docstring of ``require_es_credentials``)."""
    source = open(es_client.__file__, encoding="utf-8").read()
    assert "model_validator" not in source
