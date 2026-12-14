"""The one place that builds an Elasticsearch client (FRE-361).

Elasticsearch runs with security on. Each client has its own user (``seshat_gateway``,
``seshat_dev_broker`` and so on), and the credential is sent as ``basic_auth``: the client puts it
in the ``Authorization`` header, and ``elastic_transport`` hides that header in its own output.

The credential never goes in a URL, a log line or an exception message. Every in-process client and
every host script builds its client here, so one place decides how a credential is sent.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from personal_agent.config.settings import get_settings
from personal_agent.exceptions import ElasticsearchCredentialsMissingError
from personal_agent.telemetry import get_logger

if TYPE_CHECKING:
    from elasticsearch import AsyncElasticsearch

    from personal_agent.config.settings import AppConfig

log = get_logger(__name__)


class _ClientOptions(TypedDict, total=False):
    """The keyword arguments that ``build_es_client`` passes on, when they are set."""

    request_timeout: float
    max_retries: int
    retry_on_timeout: bool
    connections_per_node: int
    basic_auth: tuple[str, str]


#: The message of the refusal. It is fixed on purpose: it names the settings, never a value.
MISSING_CREDENTIALS_MESSAGE = (
    "The cloud gateway has no Elasticsearch credential. Set ES_GATEWAY_PASSWORD in .env "
    "(docs/guides/ES_SECURITY.md), then start the gateway again."
)


def es_basic_auth(config: AppConfig | None = None) -> tuple[str, str] | None:
    """Return the Elasticsearch user and password of this process, or ``None``.

    A user without a password, or a password without a user, gives ``None``: half a credential is
    never sent.

    Args:
        config: The settings to read. Defaults to ``get_settings()``.

    Returns:
        ``(username, password)``, or ``None`` when no credential is set.
    """
    cfg = config or get_settings()
    username = cfg.elasticsearch_username
    password = cfg.elasticsearch_password
    if not username or password is None:
        return None
    secret = password.get_secret_value()
    if not secret:
        return None
    return username, secret


def build_es_client(
    url: str | None = None,
    *,
    config: AppConfig | None = None,
    request_timeout: float | None = None,
    max_retries: int | None = None,
    retry_on_timeout: bool | None = None,
    connections_per_node: int | None = None,
) -> AsyncElasticsearch:
    """Build an ``AsyncElasticsearch`` client with the credential of this process.

    The URL is passed as given. The credential is never added to it.

    Args:
        url: The Elasticsearch URL. Defaults to ``settings.elasticsearch_url``.
        config: The settings to read. Defaults to ``get_settings()``.
        request_timeout: Seconds for one request. Unset keeps the client default.
        max_retries: Retries of a failed request. Unset keeps the client default.
        retry_on_timeout: Whether a timeout is retried. Unset keeps the client default.
        connections_per_node: Size of the connection pool. Unset keeps the client default.

    Returns:
        A client. The caller owns it and closes it.
    """
    from elasticsearch import AsyncElasticsearch as ESClient  # noqa: PLC0415

    cfg = config or get_settings()
    options: _ClientOptions = {}
    if request_timeout is not None:
        options["request_timeout"] = request_timeout
    if max_retries is not None:
        options["max_retries"] = max_retries
    if retry_on_timeout is not None:
        options["retry_on_timeout"] = retry_on_timeout
    if connections_per_node is not None:
        options["connections_per_node"] = connections_per_node
    auth = es_basic_auth(cfg)
    if auth is not None:
        options["basic_auth"] = auth
    return ESClient([url if url is not None else cfg.elasticsearch_url], **options)


def require_es_credentials(config: AppConfig | None = None) -> None:
    """Refuse to go on when the cloud gateway has no Elasticsearch credential and security is on.

    With security off, Elasticsearch ignores a credential, so a gateway that starts before the
    secret exists is harmless. It logs a warning, with names only, and goes on.

    This is a plain check that the lifespan calls, not a pydantic validator: the error of a
    validator prints a tail of the raw settings, and the settings hold secrets.

    Args:
        config: The settings to read. Defaults to ``get_settings()``.

    Raises:
        ElasticsearchCredentialsMissingError: On the ``cloud`` profile with security on and no
            credential. The message is fixed and holds no value.
    """
    cfg = config or get_settings()
    if cfg.deployment_profile != "cloud" or es_basic_auth(cfg) is not None:
        return
    if cfg.elasticsearch_security_enabled:
        raise ElasticsearchCredentialsMissingError(MISSING_CREDENTIALS_MESSAGE)
    log.warning(
        "elasticsearch_credential_missing_security_off",
        setting="AGENT_ELASTICSEARCH_PASSWORD",
        source="ES_GATEWAY_PASSWORD",
        trace_id=None,
    )
