# ruff: noqa: D101, D102, D103
"""The App deletes one repo of the organization (ADR-0159 D8.3, FRE-1976).

No network. Every call goes to an ``httpx.MockTransport`` that records it. The App's real key
signs nothing here: the test key is generated in the test.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from personal_agent.dev_agent.github_app import GitHubAppConfig, GitHubAppHost, RepoDeleteRefused
from personal_agent.exceptions import DevAgentRepoError

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PEM = _KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
_TOKEN = "ghs_secret_installation_token_value"
_REPO = "page-click-counter-1234abcd"

pytestmark = pytest.mark.asyncio

Handler = Callable[[httpx.Request], httpx.Response]


def _host(handler: Handler, calls: list[httpx.Request]) -> GitHubAppHost:
    def record(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/app/installations/7/access_tokens":
            return httpx.Response(201, json={"token": _TOKEN})
        return handler(request)

    config = GitHubAppConfig(
        app_id=42,
        installation_id=7,
        org="example-org",
        private_key_pem=_PEM,
        api_url="https://api.github.test",
    )
    return GitHubAppHost(config, httpx.AsyncClient(transport=httpx.MockTransport(record)))


def _repo(*, private: bool = True, owner: str = "example-org") -> dict[str, object]:
    return {"name": _REPO, "private": private, "owner": {"login": owner}}


def _routes(*, get: httpx.Response, delete: httpx.Response | None = None) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return get
        if request.method == "DELETE" and delete is not None:
            return delete
        raise AssertionError(f"unexpected call {request.method} {request.url.path}")

    return handler


def _methods(calls: list[httpx.Request]) -> list[tuple[str, str]]:
    return [(c.method, c.url.path) for c in calls if "access_tokens" not in c.url.path]


class TestDeleteRepo:
    async def test_a_private_repo_of_the_organization_is_deleted(self) -> None:
        calls: list[httpx.Request] = []
        host = _host(
            _routes(get=httpx.Response(200, json=_repo()), delete=httpx.Response(204)), calls
        )

        assert await host.delete_repo(_REPO) == "deleted"

        assert _methods(calls) == [
            ("GET", f"/repos/example-org/{_REPO}"),
            ("DELETE", f"/repos/example-org/{_REPO}"),
        ]

    async def test_the_token_asks_for_administration_write_and_no_repo_list(self) -> None:
        """A listed repo that GitHub no longer has makes the token call fail (HTTP 422).

        The 404 of an already deleted repo could then never be seen. The token therefore covers
        the installation, as the one of the creation of a repo does.
        """
        calls: list[httpx.Request] = []
        host = _host(
            _routes(get=httpx.Response(200, json=_repo()), delete=httpx.Response(204)), calls
        )

        await host.delete_repo(_REPO)

        (mint,) = [c for c in calls if "access_tokens" in c.url.path]
        body = json.loads(mint.content)
        assert body == {"permissions": {"administration": "write", "metadata": "read"}}

    async def test_a_repo_that_github_no_longer_has_is_gone_and_nothing_is_deleted(self) -> None:
        calls: list[httpx.Request] = []
        host = _host(_routes(get=httpx.Response(404)), calls)

        assert await host.delete_repo(_REPO) == "already_gone"

        assert [m for m, _ in _methods(calls)] == ["GET"]

    async def test_a_404_on_the_delete_itself_is_gone_too(self) -> None:
        calls: list[httpx.Request] = []
        host = _host(
            _routes(get=httpx.Response(200, json=_repo()), delete=httpx.Response(404)), calls
        )

        assert await host.delete_repo(_REPO) == "already_gone"

    @pytest.mark.parametrize(
        ("status", "reason"),
        [(403, "org_policy"), (409, "conflict"), (307, "redirect"), (500, "failed")],
    )
    async def test_a_refusal_has_a_reason_and_never_quotes_the_body(
        self, status: int, reason: str
    ) -> None:
        calls: list[httpx.Request] = []
        refusal = httpx.Response(status, text=f"echo {_TOKEN} Authorization")
        host = _host(_routes(get=httpx.Response(200, json=_repo()), delete=refusal), calls)

        with pytest.raises(RepoDeleteRefused) as refused:
            await host.delete_repo(_REPO)

        assert refused.value.reason == reason
        assert _TOKEN not in str(refused.value)
        assert str(status) in str(refused.value)

    async def test_a_failed_read_is_a_repo_error_and_nothing_is_deleted(self) -> None:
        calls: list[httpx.Request] = []
        host = _host(_routes(get=httpx.Response(500)), calls)

        with pytest.raises(DevAgentRepoError):
            await host.delete_repo(_REPO)

        assert [m for m, _ in _methods(calls)] == ["GET"]

    @pytest.mark.parametrize(
        "body",
        [_repo(private=False), _repo(owner="another-org"), {"private": True}],
    )
    async def test_a_repo_that_is_not_private_in_the_organization_is_never_deleted(
        self, body: dict[str, object]
    ) -> None:
        calls: list[httpx.Request] = []
        host = _host(_routes(get=httpx.Response(200, json=body)), calls)

        with pytest.raises(RepoDeleteRefused) as refused:
            await host.delete_repo(_REPO)

        assert refused.value.reason == "not_private"
        assert [m for m, _ in _methods(calls)] == ["GET"]

    @pytest.mark.parametrize(
        "name",
        [
            "",
            "../orgs/example-org",
            "example-org/page-click-counter-1234abcd",
            "page-click-counter-1234abcd\n",
            "Page-Click-1234abcd",
            "page-click-counter",
            "page-click-counter-1234abcd/../x",
        ],
    )
    async def test_a_name_that_is_not_a_dev_agent_repo_makes_no_call(self, name: str) -> None:
        calls: list[httpx.Request] = []
        host = _host(
            _routes(get=httpx.Response(200, json=_repo()), delete=httpx.Response(204)), calls
        )

        with pytest.raises(ValueError):
            await host.delete_repo(name)

        assert calls == []
