"""FRE-1915: Redis runs with a password, and every client sends it as a setting, not in the URL.

A stub server speaks enough RESP to answer ``AUTH`` and ``PING``. It records each command, so the
tests see what the real redis-py client sends on the wire. Nothing here touches a real Redis
(tests/CLAUDE.md, FRE-375).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from pydantic import SecretStr

from personal_agent.config.settings import get_settings
from personal_agent.events.redis_backend import RedisStreamBus, redis_auth_kwargs
from personal_agent.observability.joinability import scheduler_runner

# A made-up password. It must reach the wire as an AUTH argument and nowhere else.
_PASSWORD = "seeded-redis-pw-Tq7x91"
_HELLO_REPLY = b"%2\r\n$6\r\nserver\r\n$5\r\nredis\r\n$5\r\nproto\r\n:3\r\n"


class _StubRedis:
    """A minimal RESP server. With ``password`` set it answers ``NOAUTH`` until ``AUTH`` matches."""

    def __init__(self, password: str | None) -> None:
        self.password = password
        self.commands: list[list[str]] = []
        # The password of each login. redis-py 8 logs in with ``HELLO 3 AUTH default <pw>``.
        self.logins: list[str] = []
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    @property
    def url(self) -> str:
        return f"redis://127.0.0.1:{self.port}/0"

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        authed = self.password is None
        try:
            while True:
                head = await reader.readline()
                if not head:
                    return
                assert head.startswith(b"*"), head
                words: list[str] = []
                for _ in range(int(head[1:])):
                    size = int((await reader.readline())[1:])
                    words.append((await reader.readexactly(size + 2))[:-2].decode())
                self.commands.append(words)
                name = words[0].upper()
                if name == "HELLO" and "AUTH" in words:
                    sent = words[words.index("AUTH") + 2]
                    self.logins.append(sent)
                    authed = sent == self.password
                    reply = (
                        _HELLO_REPLY if authed else b"-WRONGPASS invalid username-password pair\r\n"
                    )
                elif name == "AUTH":
                    self.logins.append(words[-1])
                    authed = len(words) > 1 and words[-1] == self.password
                    reply = b"+OK\r\n" if authed else b"-WRONGPASS invalid password\r\n"
                elif not authed:
                    reply = b"-NOAUTH Authentication required.\r\n"
                elif name == "HELLO":
                    reply = _HELLO_REPLY
                elif name == "PING":
                    reply = b"+PONG\r\n"
                else:
                    reply = b"+OK\r\n"
                writer.write(reply)
                await writer.drain()
        finally:
            writer.close()


@pytest_asyncio.fixture
async def with_password() -> AsyncIterator[_StubRedis]:
    stub = _StubRedis(_PASSWORD)
    await stub.start()
    yield stub
    await stub.stop()


@pytest_asyncio.fixture
async def without_password() -> AsyncIterator[_StubRedis]:
    stub = _StubRedis(None)
    await stub.start()
    yield stub
    await stub.stop()


def _configure(monkeypatch: pytest.MonkeyPatch, url: str, password: str | None) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "event_bus_redis_url", url)
    monkeypatch.setattr(
        settings, "event_bus_redis_password", None if password is None else SecretStr(password)
    )
    monkeypatch.setattr(settings, "event_bus_enabled", True)


def _logins(stub: _StubRedis) -> list[str]:
    """The passwords that the client sent, by ``AUTH`` or by ``HELLO ... AUTH``."""
    return stub.logins


# -- the helper ---------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, SecretStr("")])
def test_no_password_gives_no_kwarg(
    monkeypatch: pytest.MonkeyPatch, value: SecretStr | None
) -> None:
    """None, and the empty value that compose gives for an unset ``${VAR:-}``, send nothing."""
    monkeypatch.setattr(get_settings(), "event_bus_redis_password", value)
    assert redis_auth_kwargs() == {}


def test_a_password_is_a_kwarg_and_the_setting_never_shows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "event_bus_redis_password", SecretStr(_PASSWORD))
    assert redis_auth_kwargs() == {"password": _PASSWORD}
    assert _PASSWORD not in repr(get_settings().event_bus_redis_password)
    assert _PASSWORD not in get_settings().model_dump_json()


# -- criterion 1: the event bus connects with the password setting ------------------------------


@pytest.mark.asyncio
async def test_the_event_bus_authenticates_with_the_password_setting(
    monkeypatch: pytest.MonkeyPatch, with_password: _StubRedis
) -> None:
    """The URL has no password. The bus still logs in, so the password came from the setting."""
    assert "@" not in with_password.url
    _configure(monkeypatch, with_password.url, _PASSWORD)

    bus = await RedisStreamBus.connect()
    try:
        assert bus._client.connection_pool.connection_kwargs["password"] == _PASSWORD
        assert _logins(with_password) == [_PASSWORD]
        assert await bus._client.ping() is True
    finally:
        await bus.close()


@pytest.mark.asyncio
async def test_a_failed_login_does_not_put_the_password_in_the_error_or_the_log(
    monkeypatch: pytest.MonkeyPatch, with_password: _StubRedis
) -> None:
    from personal_agent.events import redis_backend  # noqa: PLC0415

    _configure(monkeypatch, with_password.url, "wrong-" + _PASSWORD)
    logged: list[Any] = []
    monkeypatch.setattr(
        redis_backend.log, "info", lambda *a, **kw: logged.append((a, kw)), raising=False
    )

    with pytest.raises(Exception) as caught:  # noqa: PT011 - redis.AuthenticationError
        await RedisStreamBus.connect()

    assert _PASSWORD not in str(caught.value)
    assert _PASSWORD not in repr(logged)


# -- criterion 2: with no password set, the client still connects -------------------------------


@pytest.mark.asyncio
async def test_with_no_password_the_event_bus_connects_and_sends_no_auth(
    monkeypatch: pytest.MonkeyPatch, without_password: _StubRedis
) -> None:
    _configure(monkeypatch, without_password.url, None)

    bus = await RedisStreamBus.connect()
    try:
        assert bus._client.connection_pool.connection_kwargs.get("password") is None
        assert await bus._client.ping() is True
        assert _logins(without_password) == []
    finally:
        await bus.close()


@pytest.mark.asyncio
async def test_an_empty_password_from_compose_sends_no_auth(
    monkeypatch: pytest.MonkeyPatch, without_password: _StubRedis
) -> None:
    """``AGENT_EVENT_BUS_REDIS_PASSWORD=`` (an unset ``${REDIS_PASSWORD:-}``) is the same as unset."""
    _configure(monkeypatch, without_password.url, "")

    bus = await RedisStreamBus.connect()
    try:
        assert _logins(without_password) == []
    finally:
        await bus.close()


# -- the other clients --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_joinability_scheduler_client_authenticates(
    monkeypatch: pytest.MonkeyPatch, with_password: _StubRedis
) -> None:
    _configure(monkeypatch, with_password.url, _PASSWORD)

    client = await scheduler_runner._open_redis()

    assert client is not None
    await client.aclose()
    assert _logins(with_password) == [_PASSWORD]


@pytest.mark.asyncio
async def test_the_joinability_scheduler_client_connects_with_no_password(
    monkeypatch: pytest.MonkeyPatch, without_password: _StubRedis
) -> None:
    _configure(monkeypatch, without_password.url, None)

    client = await scheduler_runner._open_redis()

    assert client is not None
    await client.aclose()
    assert _logins(without_password) == []


@pytest.mark.asyncio
async def test_the_joinability_probe_script_client_authenticates(
    monkeypatch: pytest.MonkeyPatch, with_password: _StubRedis
) -> None:
    """The host script opens its four clients. The other three are replaced, only Redis is real."""
    import asyncpg  # type: ignore[import-untyped]  # noqa: PLC0415
    import neo4j  # noqa: PLC0415
    from scripts.monitors import joinability_probe  # noqa: PLC0415

    from personal_agent.telemetry import es_client  # noqa: PLC0415

    _configure(monkeypatch, with_password.url, _PASSWORD)
    monkeypatch.setattr(asyncpg, "create_pool", AsyncMock(side_effect=OSError("no postgres")))
    monkeypatch.setattr(es_client, "build_es_client", MagicMock())
    monkeypatch.setattr(neo4j.AsyncGraphDatabase, "driver", MagicMock())

    *_, opened = await joinability_probe._open_clients()

    client: Any = opened
    assert client is not None
    assert await client.ping() is True
    await client.aclose()
    assert _logins(with_password) == [_PASSWORD]
