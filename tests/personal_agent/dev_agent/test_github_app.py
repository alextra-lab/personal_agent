"""The dev-agent GitHub App client (ADR-0159 D8.1–D8.3; FRE-1685).

No network: every call goes to an ``httpx.MockTransport`` that records it.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from datetime import date
from uuid import UUID

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from structlog.testing import capture_logs

from personal_agent.dev_agent.github_app import (
    CONVENTION_NAME,
    REPO_NAME,
    GitHubAppConfig,
    GitHubAppHost,
    app_jwt,
    repo_description,
    repo_name,
)
from personal_agent.exceptions import DevAgentRepoError

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PEM = _KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
_TOKEN = "ghs_secret_installation_token_value"
_JOB = UUID("1234abcd-0000-4000-8000-000000000000")


def _config() -> GitHubAppConfig:
    return GitHubAppConfig(
        app_id=42,
        installation_id=7,
        org="example-org",
        private_key_pem=_PEM,
        api_url="https://api.github.test",
    )


Handler = Callable[[httpx.Request], httpx.Response]


def _host(handler: Handler, calls: list[httpx.Request]) -> GitHubAppHost:
    def record(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/app/installations/7/access_tokens":
            return httpx.Response(201, json={"token": _TOKEN, "expires_at": "2026-11-07T14:00:00Z"})
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(record))
    return GitHubAppHost(_config(), client)


def _repo_body(name: str, *, private: bool = True, owner: str = "example-org") -> dict[str, object]:
    return {"name": name, "private": private, "owner": {"login": owner}}


class TestRepoName:
    """FRE-1828: ``<type>-<name>-<8 hex of the job id>``."""

    def test_type_name_and_short_job_id(self) -> None:
        assert repo_name("page", "click-counter", _JOB) == "page-click-counter-1234abcd"

    @pytest.mark.parametrize("repo_type", ["page", "app", "script", "lib"])
    def test_each_type_of_the_list(self, repo_type: str) -> None:
        assert repo_name(repo_type, "two-words", _JOB) == f"{repo_type}-two-words-1234abcd"

    @pytest.mark.parametrize("repo_type", ["python", "Page", "", "web", None, 3, "page-", "page "])
    def test_a_type_outside_the_list_is_refused(self, repo_type: object) -> None:
        with pytest.raises(ValueError, match="type"):
            repo_name(repo_type, "click-counter", _JOB)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "name",
        [
            "",
            None,
            "counter",  # one word
            "a-b-c-d-e-f",  # six words
            "Click-Counter",  # upper case
            "click counter",  # a space
            "click_counter",  # an underscore
            "click-counter!",  # a bad character
            "-click-counter",  # leading hyphen
            "click-counter-",  # trailing hyphen
            "click--counter",  # empty word
            "../evil-name",
            "klick-zähler",  # not a-z
            "a-" + "b" * 40,  # 41+ characters
            "click-counter\n",  # "$" would match before a final newline
            "click-counter\r",
            7,
        ],
    )
    def test_a_name_outside_the_rules_is_refused(self, name: object) -> None:
        with pytest.raises(ValueError, match="name"):
            repo_name("page", name, _JOB)  # type: ignore[arg-type]

    def test_the_longest_name_passes(self) -> None:
        name = "a" * 20 + "-" + "b" * 19  # 40 characters, 2 words
        assert len(name) == 40
        result = repo_name("script", name, _JOB)
        assert result == f"script-{name}-1234abcd"
        assert CONVENTION_NAME.match(result)

    def test_five_words_pass_and_a_name_of_41_characters_does_not(self) -> None:
        assert repo_name("app", "a-b-c-d-e", _JOB) == "app-a-b-c-d-e-1234abcd"
        with pytest.raises(ValueError, match="name"):
            repo_name("app", "a" * 20 + "-" + "b" * 20, _JOB)

    def test_every_new_name_also_passes_the_host_guard(self) -> None:
        assert REPO_NAME.match(repo_name("script", "a" * 20 + "-" + "b" * 19, _JOB))

    def test_the_old_names_still_pass_the_host_guard_but_not_the_convention(self) -> None:
        for old in ("page-35bf5246", "page-6d94d440", "sales-dashboard-1234abcd"):
            assert REPO_NAME.match(old)
            assert not CONVENTION_NAME.match(old)

    def test_the_host_guard_refuses_a_path(self) -> None:
        for bad in ("../evil", "a/b-1234abcd", "page-click-counter-1234ABCD", "x"):
            assert not REPO_NAME.match(bad)

    def test_a_final_newline_fails_every_guard(self) -> None:
        """``$`` matches before a final newline: the guards must not."""
        for good in ("page-click-counter-1234abcd", "page-1234abcd"):
            assert REPO_NAME.match(good)
            assert not REPO_NAME.match(good + "\n")
        assert not CONVENTION_NAME.match("page-click-counter-1234abcd\n")

    def test_the_host_guard_limit_is_the_longest_convention_name(self) -> None:
        longest = repo_name("script", "a" * 20 + "-" + "b" * 19, _JOB)
        assert len(longest) == 56
        assert REPO_NAME.match(longest)
        assert not REPO_NAME.match("a" * 48 + "-1234abcd")  # 57 characters


class TestRepoDescription:
    """FRE-1828 AC-3: the first line of the task, the job id and the date."""

    def test_it_holds_the_first_line_the_job_id_and_the_date(self) -> None:
        text = repo_description(
            "Build a counter.\nIt must count.\n\nRequirements: x", _JOB, date(2026, 12, 6)
        )
        assert text.startswith("Build a counter.")
        assert str(_JOB) in text
        assert "2026-12-06" in text
        assert "It must count" not in text
        assert "Requirements" not in text

    def test_a_long_first_line_is_cut_and_the_whole_stays_under_the_limit(self) -> None:
        text = repo_description("x" * 5000, _JOB, date(2026, 12, 6))
        assert len(text) <= 350
        assert str(_JOB) in text and "2026-12-06" in text

    def test_control_characters_are_removed(self) -> None:
        text = repo_description("a\x00b\x07c\x1b[31m", _JOB, date(2026, 12, 6))
        assert not any(ord(ch) < 32 or ord(ch) == 127 for ch in text)

    def test_leading_blank_lines_are_skipped(self) -> None:
        assert repo_description("\n\n  Real line\nmore", _JOB, date(2026, 12, 6)).startswith(
            "Real line"
        )


class TestAppJwt:
    def test_claims_and_signature(self) -> None:
        token = app_jwt(_config(), now=1_000_000.0)
        claims = jwt.decode(
            token,
            _KEY.public_key(),
            algorithms=["RS256"],
            options={"verify_exp": False, "verify_iat": False},
        )
        assert claims == {"iss": "42", "iat": 1_000_000 - 60, "exp": 1_000_000 + 540}


@pytest.mark.asyncio
class TestCreatePrivateRepo:
    async def test_creates_a_private_repo_with_a_scoped_token(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == _ALERTS:  # FRE-1832: see TestDependabotAlerts
                return httpx.Response(204)
            assert request.url.path == "/orgs/example-org/repos"
            return httpx.Response(201, json=_repo_body("page-1234abcd"))

        host = _host(handler, calls)
        await host.create_private_repo("page-1234abcd")

        token_call, create_call, _alerts_call = calls
        assert token_call.headers["authorization"].startswith("Bearer ")
        assert json.loads(token_call.content) == {
            "permissions": {"administration": "write", "metadata": "read"}
        }
        body = json.loads(create_call.content)
        assert body["name"] == "page-1234abcd"
        assert body["private"] is True
        assert body["auto_init"] is False
        assert create_call.headers["authorization"] == f"Bearer {_TOKEN}"

    async def test_the_description_is_sent_with_the_repo(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == _ALERTS:
                return httpx.Response(204)
            return httpx.Response(201, json=_repo_body("page-1234abcd"))

        await _host(handler, calls).create_private_repo(
            "page-1234abcd", description="Build a counter. | job x | 2026-12-06"
        )
        assert json.loads(calls[1].content)["description"] == (
            "Build a counter. | job x | 2026-12-06"
        )

    async def test_no_description_sends_no_key(self) -> None:
        calls: list[httpx.Request] = []
        await _host(
            lambda r: httpx.Response(201, json=_repo_body("page-1234abcd")), calls
        ).create_private_repo("page-1234abcd")
        assert "description" not in json.loads(calls[1].content)

    async def test_a_new_name_of_56_characters_is_accepted(self) -> None:
        name = repo_name("script", "a" * 20 + "-" + "b" * 19, _JOB)
        assert len(name) == 56
        await _host(lambda r: httpx.Response(201, json=_repo_body(name)), []).create_private_repo(
            name
        )

    async def test_existing_private_repo_of_the_org_is_accepted(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(422, json={"errors": [{"message": "name already exists"}]})
            if request.method == "PUT":
                return httpx.Response(204)
            assert request.url.path == "/repos/example-org/page-1234abcd"
            return httpx.Response(200, json=_repo_body("page-1234abcd"))

        await _host(handler, calls).create_private_repo("page-1234abcd")

    async def test_existing_public_repo_is_refused(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(422, json={"errors": [{"message": "name already exists"}]})
            return httpx.Response(200, json=_repo_body("page-1234abcd", private=False))

        with pytest.raises(DevAgentRepoError, match="not private"):
            await _host(handler, []).create_private_repo("page-1234abcd")

    async def test_created_repo_that_is_not_private_is_refused(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(201, json=_repo_body("page-1234abcd", private=False))

        with pytest.raises(DevAgentRepoError, match="not private"):
            await _host(handler, []).create_private_repo("page-1234abcd")

    async def test_bad_name_is_refused_before_any_call(self) -> None:
        calls: list[httpx.Request] = []
        with pytest.raises(ValueError):
            await _host(lambda r: httpx.Response(500), calls).create_private_repo("../evil")
        assert calls == []

    async def test_error_text_never_holds_the_token(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text=f"echo {request.headers['authorization']}")

        with pytest.raises(DevAgentRepoError) as caught:
            await _host(handler, []).create_private_repo("page-1234abcd")
        assert _TOKEN not in str(caught.value)


_ALERTS = "/repos/example-org/page-1234abcd/vulnerability-alerts"


def _alerts_handler(alerts: httpx.Response | Exception) -> Handler:
    """A fake GitHub: repo creation answers 201, the alerts call answers ``alerts``."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/orgs/example-org/repos":
            return httpx.Response(201, json=_repo_body("page-1234abcd"))
        assert request.url.path == _ALERTS
        if isinstance(alerts, Exception):
            raise alerts
        return alerts

    return handler


@pytest.mark.asyncio
class TestDependabotAlerts:
    """FRE-1832 AC-1: a new job repo gets Dependabot alerts, with the App's own permissions."""

    @pytest.mark.parametrize("status", [204, 202])
    async def test_a_new_repo_gets_the_alerts_with_the_administration_token(
        self, status: int
    ) -> None:
        calls: list[httpx.Request] = []
        await _host(_alerts_handler(httpx.Response(status)), calls).create_private_repo(
            "page-1234abcd"
        )
        # token, repo creation, alerts: one token, no wider permission than before.
        token_call, create_call, alerts_call = calls
        assert json.loads(token_call.content) == {
            "permissions": {"administration": "write", "metadata": "read"}
        }
        assert create_call.url.path == "/orgs/example-org/repos"
        assert alerts_call.method == "PUT"
        assert alerts_call.url.path == _ALERTS
        assert alerts_call.headers["authorization"] == f"Bearer {_TOKEN}"
        assert alerts_call.content == b""

    @pytest.mark.parametrize(
        "alerts",
        [
            httpx.Response(403, text="Resource not accessible by integration"),
            httpx.Response(404),
            httpx.Response(500),
            httpx.Response(200),  # not the 202/204 of the docs: not "on"
            httpx.ConnectError("boom"),
        ],
    )
    async def test_a_failure_is_logged_and_does_not_fail_the_job(
        self, alerts: httpx.Response | Exception
    ) -> None:
        with capture_logs() as logs:
            await _host(_alerts_handler(alerts), []).create_private_repo("page-1234abcd")
        failed = [e for e in logs if e["event"] == "dev_agent_dependabot_alerts_failed"]
        assert len(failed) == 1
        assert failed[0]["repo"] == "page-1234abcd"
        assert failed[0]["log_level"] == "warning"
        assert _TOKEN not in str(failed[0])
        assert not [e for e in logs if e["event"] == "dev_agent_dependabot_alerts_enabled"]

    async def test_success_is_logged(self) -> None:
        with capture_logs() as logs:
            await _host(_alerts_handler(httpx.Response(204)), []).create_private_repo(
                "page-1234abcd"
            )
        assert [e for e in logs if e["event"] == "dev_agent_dependabot_alerts_enabled"]

    async def test_a_retried_job_finds_its_repo_and_gets_the_alerts(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(422, json={"errors": [{"message": "name already exists"}]})
            if request.method == "GET":
                return httpx.Response(200, json=_repo_body("page-1234abcd"))
            assert request.url.path == _ALERTS
            return httpx.Response(204)

        await _host(handler, calls).create_private_repo("page-1234abcd")
        assert calls[-1].method == "PUT"
        assert calls[-1].url.path == _ALERTS

    async def test_a_public_repo_is_refused_and_gets_no_alerts_call(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path != _ALERTS
            return httpx.Response(201, json=_repo_body("page-1234abcd", private=False))

        with pytest.raises(DevAgentRepoError, match="not private"):
            await _host(handler, calls).create_private_repo("page-1234abcd")
        assert all(c.url.path != _ALERTS for c in calls)

    async def test_the_public_method_raises_on_a_refusal(self) -> None:
        host = _host(lambda r: httpx.Response(403), [])
        with pytest.raises(DevAgentRepoError, match="HTTP 403"):
            await host.enable_dependabot_alerts("page-1234abcd")

    async def test_the_public_method_mints_a_token_scoped_to_the_repo(self) -> None:
        calls: list[httpx.Request] = []
        await _host(lambda r: httpx.Response(204), calls).enable_dependabot_alerts("page-1234abcd")
        token_call, alerts_call = calls
        assert json.loads(token_call.content) == {
            "repositories": ["page-1234abcd"],
            "permissions": {"administration": "write", "metadata": "read"},
        }
        assert (alerts_call.method, alerts_call.url.path) == ("PUT", _ALERTS)

    @pytest.mark.parametrize(("status", "expected"), [(204, True), (404, False)])
    async def test_the_read_answers_204_on_and_404_off(self, status: int, expected: bool) -> None:
        calls: list[httpx.Request] = []
        host = _host(lambda r: httpx.Response(status), calls)
        assert await host.dependabot_alerts_enabled("page-1234abcd") is expected
        token_call, read_call = calls
        assert json.loads(token_call.content) == {
            "repositories": ["page-1234abcd"],
            "permissions": {"administration": "read", "metadata": "read"},
        }
        assert (read_call.method, read_call.url.path) == ("GET", _ALERTS)

    async def test_the_read_raises_on_any_other_answer(self) -> None:
        host = _host(lambda r: httpx.Response(403), [])
        with pytest.raises(DevAgentRepoError, match="HTTP 403"):
            await host.dependabot_alerts_enabled("page-1234abcd")

    async def test_a_bad_name_is_refused_before_any_call(self) -> None:
        calls: list[httpx.Request] = []
        host = _host(lambda r: httpx.Response(500), calls)
        with pytest.raises(ValueError):
            await host.enable_dependabot_alerts("../evil")
        with pytest.raises(ValueError):
            await host.dependabot_alerts_enabled("../evil")
        assert calls == []


@pytest.mark.asyncio
class TestRenameRepo:
    """FRE-1828 D3: the App renames a repo with ``administration: write`` (one-time script)."""

    async def test_it_patches_the_name_with_the_administration_token(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(404, json={})
            return httpx.Response(200, json=_repo_body("page-click-counter-35bf5246"))

        outcome = await _host(handler, calls).rename_repo(
            "page-35bf5246", "page-click-counter-35bf5246"
        )

        assert outcome == "renamed"
        token_call = next(c for c in calls if c.url.path.endswith("/access_tokens"))
        assert json.loads(token_call.content) == {
            "permissions": {"administration": "write", "metadata": "read"}
        }
        patch_call = next(c for c in calls if c.method == "PATCH")
        assert patch_call.url.path == "/repos/example-org/page-35bf5246"
        assert json.loads(patch_call.content) == {"name": "page-click-counter-35bf5246"}

    async def test_the_description_goes_in_the_same_call(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(404, json={})
            return httpx.Response(200, json=_repo_body("page-c-35bf5246"))

        await _host(handler, calls).rename_repo(
            "page-35bf5246", "page-c-35bf5246", "Count clicks. | job x | 2026-12-06"
        )

        patch_call = next(c for c in calls if c.method == "PATCH")
        assert json.loads(patch_call.content) == {
            "name": "page-c-35bf5246",
            "description": "Count clicks. | job x | 2026-12-06",
        }

    async def test_an_already_renamed_repo_still_gets_the_description(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json=_repo_body("page-click-counter-35bf5246"))
            return httpx.Response(200, json=_repo_body("page-click-counter-35bf5246"))

        outcome = await _host(handler, calls).rename_repo(
            "page-35bf5246", "page-click-counter-35bf5246", "Count clicks. | job x | 2026-12-06"
        )

        assert outcome == "already_renamed"
        (patch_call,) = [c for c in calls if c.method == "PATCH"]
        assert patch_call.url.path == "/repos/example-org/page-click-counter-35bf5246"
        assert json.loads(patch_call.content) == {
            "description": "Count clicks. | job x | 2026-12-06"
        }

    async def test_a_repo_that_has_the_new_name_already_is_not_renamed_again(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            return httpx.Response(200, json=_repo_body("page-click-counter-35bf5246"))

        outcome = await _host(handler, calls).rename_repo(
            "page-35bf5246", "page-click-counter-35bf5246"
        )

        assert outcome == "already_renamed"
        assert not [c for c in calls if c.method == "PATCH"]

    async def test_a_public_repo_under_the_new_name_is_refused(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_repo_body("page-c-35bf5246", private=False))

        with pytest.raises(DevAgentRepoError, match="not private"):
            await _host(handler, []).rename_repo("page-35bf5246", "page-c-35bf5246")

    async def test_a_refusal_by_github_is_an_error_with_no_body(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(404, json={})
            return httpx.Response(403, text=f"echo {request.headers['authorization']}")

        with pytest.raises(DevAgentRepoError, match="403") as caught:
            await _host(handler, []).rename_repo("page-35bf5246", "page-c-35bf5246")
        assert _TOKEN not in str(caught.value)

    async def test_a_renamed_repo_that_is_not_private_is_refused(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(404, json={})
            return httpx.Response(200, json=_repo_body("page-c-35bf5246", private=False))

        with pytest.raises(DevAgentRepoError, match="not private"):
            await _host(handler, []).rename_repo("page-35bf5246", "page-c-35bf5246")

    async def test_a_bad_name_is_refused_before_any_call(self) -> None:
        calls: list[httpx.Request] = []
        with pytest.raises(ValueError):
            await _host(lambda r: httpx.Response(500), calls).rename_repo(
                "page-35bf5246", "../evil"
            )
        assert calls == []


@pytest.mark.asyncio
class TestIsPrivate:
    async def test_reads_the_private_flag(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_repo_body("page-1234abcd"))

        assert await _host(handler, []).is_private("page-1234abcd") is True


@pytest.mark.asyncio
class TestRemote:
    async def test_token_is_scoped_to_the_repo_and_kept_out_of_the_url(self) -> None:
        calls: list[httpx.Request] = []
        remote = await _host(lambda r: httpx.Response(500), calls).remote("page-1234abcd")

        assert json.loads(calls[0].content) == {
            "repositories": ["page-1234abcd"],
            "permissions": {"contents": "write", "metadata": "read"},
        }
        assert remote.url == "https://github.com/example-org/page-1234abcd.git"
        assert _TOKEN not in remote.url
        assert _TOKEN not in repr(remote)
        basic = base64.b64encode(f"x-access-token:{_TOKEN}".encode()).decode()
        assert remote.env == {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        }


def test_config_repr_hides_the_key() -> None:
    assert "PRIVATE KEY" not in repr(_config())
