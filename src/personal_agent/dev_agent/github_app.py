"""The dev-agent GitHub App: private repos and scoped git access (ADR-0159 D8.1–D8.3; FRE-1685).

Only the gateway holds the App's private key, and only the gateway writes to GitHub (D8.2). The
agent container gets no GitHub credential.

Each operation mints a new installation token, scoped down to what it needs:

* repo creation: ``administration: write`` and ``metadata: read``, on the installation;
* repo deletion (FRE-1976): ``administration: write`` and ``metadata: read``, on the installation.
  The token names no repo: GitHub refuses a token call that lists a repo it no longer has, and the
  404 of a repo that is gone must stay visible;
* git fetch and push: ``contents: write`` and ``metadata: read``, on one named repo.

The token reaches git only as an ``http.extraHeader`` in the environment of one git process
(:class:`GitRemote`). It is never in a URL, on a command line or on disk, and never in ``repr``.
"""

from __future__ import annotations

import base64
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Literal, Protocol
from uuid import UUID

import httpx
import jwt
import structlog

from personal_agent.exceptions import DevAgentRepoError
from personal_agent.security import check_egress_or_raise

log = structlog.get_logger(__name__)

#: The guard of every GitHub call: a lowercase slug of at most 47 characters, a dash, and 8 hex
#: (56 characters in all). ``\Z``, not ``$``: ``$`` also matches before a final newline.
#: It accepts the convention (``CONVENTION_NAME``, up to 56 characters) and the names that jobs
#: had before FRE-1828 (``page-<8 hex>``), so a fix of an old artifact still finds its repo until
#: the rename script has run. It refuses anything that could form a path.
REPO_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,45}[a-z0-9])?-[0-9a-f]{8}\Z")

#: What a repo contains (FRE-1828). It is not the language, and it is not the job's ``kind``.
REPO_TYPES: tuple[str, ...] = ("page", "app", "script", "lib")

#: The convention for a new repo: ``<type>-<name>-<8 hex of the job id>``. The name is 2 to 5
#: words of ``a-z0-9``, at most 40 characters (checked by :func:`check_repo_parts`).
CONVENTION_NAME = re.compile(r"^(?:page|app|script|lib)-[a-z0-9]+(?:-[a-z0-9]+){1,4}-[0-9a-f]{8}\Z")
_NAME_WORDS = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+){1,4}\Z")
_NAME_MAX = 40
_DESCRIPTION_MAX = 350
_FIRST_LINE_MAX = 200
_API_VERSION = "2022-11-28"
_HTTP_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class GitRemote:
    """A git remote and the environment that authenticates one git process to it.

    Attributes:
        url: The remote URL. It never holds a credential.
        env: Extra environment variables for the git process. They may hold a credential.
    """

    url: str
    env: Mapping[str, str] = field(default_factory=dict, repr=False)


class RepoHost(Protocol):
    """Where the dev-agent repos live. :class:`GitHubAppHost` in production."""

    async def create_private_repo(self, name: str, description: str | None = None) -> None:
        """Create the private repo ``name``, or accept it if it exists and is private."""
        ...

    async def remote(self, name: str) -> GitRemote:
        """Return git access to the repo ``name`` (fetch and push)."""
        ...

    async def is_private(self, name: str) -> bool:
        """Return whether the repo ``name`` is private."""
        ...


RepoDeleteReason = Literal["org_policy", "not_private", "conflict", "redirect", "failed"]


class RepoDeleteRefused(DevAgentRepoError):
    """GitHub, or the guard before the call, refused to delete a repo (FRE-1976).

    Attributes:
        reason: Why. ``org_policy``: the organization blocks the deletion (HTTP 403).
            ``not_private``: the repo is not a private repo of the organization, so nothing was
            sent. ``conflict`` (409), ``redirect`` (307) and ``failed`` (any other status).
    """

    def __init__(self, reason: RepoDeleteReason, message: str) -> None:
        """Create the error.

        Args:
            reason: Why the deletion did not happen.
            message: A text without any response body.
        """
        super().__init__(message)
        self.reason: RepoDeleteReason = reason


_DELETE_REFUSALS: dict[int, RepoDeleteReason] = {
    403: "org_policy",
    409: "conflict",
    307: "redirect",
}


@dataclass(frozen=True)
class GitHubAppConfig:
    """The GitHub App of the dev agent.

    Attributes:
        app_id: The App ID.
        installation_id: The installation on the organization.
        org: The organization that holds every repo.
        private_key_pem: The App's private key (PEM).
        api_url: The REST API base URL.
        git_url: The git HTTPS base URL.
    """

    app_id: int
    installation_id: int
    org: str
    private_key_pem: str = field(repr=False)
    api_url: str = "https://api.github.com"
    git_url: str = "https://github.com"

    @classmethod
    def from_base64_key(
        cls, *, app_id: int, installation_id: int, org: str, private_key_b64: str, api_url: str
    ) -> GitHubAppConfig:
        """Build the config from a base64-encoded PEM key (the form of the ``.env`` value).

        Args:
            app_id: The App ID.
            installation_id: The installation ID.
            org: The organization.
            private_key_b64: The PEM file, base64-encoded.
            api_url: The REST API base URL.

        Returns:
            The config.

        Raises:
            ValueError: If the value does not decode to a PEM private key.
        """
        pem = base64.b64decode(private_key_b64.strip(), validate=True).decode("ascii")
        if "PRIVATE KEY-----" not in pem:
            raise ValueError("the GitHub App key does not decode to a PEM private key")
        return cls(
            app_id=app_id,
            installation_id=installation_id,
            org=org,
            private_key_pem=pem,
            api_url=api_url,
        )


def check_repo_parts(repo_type: object, name: object) -> tuple[str, str]:
    """Check the type and the name of a new repo (FRE-1828).

    Args:
        repo_type: What the repo contains. One of :data:`REPO_TYPES`.
        name: 2 to 5 words of ``a-z0-9`` joined by single hyphens, at most 40 characters.

    Returns:
        The type and the name.

    Raises:
        ValueError: If the type is not in the list, or the name breaks a rule. The message says
            which one.
    """
    if not isinstance(repo_type, str) or repo_type not in REPO_TYPES:
        raise ValueError(f"type must be one of {', '.join(REPO_TYPES)}")
    if not isinstance(name, str) or len(name) > _NAME_MAX or not _NAME_WORDS.match(name):
        raise ValueError(
            "name must be 2 to 5 words of a-z and 0-9 joined by single hyphens, "
            f"at most {_NAME_MAX} characters"
        )
    return repo_type, name


def repo_name(repo_type: str, name: str, job_id: UUID) -> str:
    """Return the repo name of a new job: ``<type>-<name>-<first 8 hex of the job id>`` (D8.3).

    Args:
        repo_type: What the repo contains: ``page``, ``app``, ``script`` or ``lib``.
        name: The content in 2 to 5 words (see :func:`check_repo_parts`).
        job_id: The job.

    Returns:
        A name that matches :data:`CONVENTION_NAME` and :data:`REPO_NAME`.

    Raises:
        ValueError: If the type or the name breaks a rule.
    """
    checked_type, checked_name = check_repo_parts(repo_type, name)
    return f"{checked_type}-{checked_name}-{job_id.hex[:8]}"


def repo_description(task_text: str, job_id: UUID, day: date) -> str:
    """Return the GitHub description of a job repo: the task's first line, the job id, the date.

    Args:
        task_text: The task. Only its first non-empty line is used.
        job_id: The job.
        day: The date of the repo's creation (UTC).

    Returns:
        One line of at most 350 characters, with no control character.
    """
    lines = (line.strip() for line in task_text.splitlines())
    first = next((line for line in lines if line), "")
    first = re.sub(r"[\x00-\x1f\x7f]", "", first)[:_FIRST_LINE_MAX].strip()
    text = f"{first} | job {job_id} | {day.isoformat()}" if first else f"job {job_id} | {day}"
    return text[:_DESCRIPTION_MAX]


def app_jwt(config: GitHubAppConfig, *, now: float | None = None) -> str:
    """Return a JWT that authenticates as the App, valid for 9 minutes.

    ``iat`` is 60 seconds in the past, as GitHub recommends against clock drift.

    Args:
        config: The App.
        now: The current Unix time. Defaults to the system clock.

    Returns:
        The RS256-signed token.
    """
    issued = int(now if now is not None else time.time())
    claims = {"iss": str(config.app_id), "iat": issued - 60, "exp": issued + 540}
    return jwt.encode(claims, config.private_key_pem, algorithm="RS256")


def _check_name(name: str) -> None:
    if not REPO_NAME.match(name):
        raise ValueError(f"{name!r} is not a dev-agent repo name")


class GitHubAppHost:
    """The dev-agent repos in the App's organization."""

    def __init__(self, config: GitHubAppConfig, client: httpx.AsyncClient) -> None:
        """Create the host.

        Args:
            config: The App.
            client: The HTTP client. The caller closes it.
        """
        self._config = config
        self._client = client

    def _headers(self, bearer: str) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {bearer}",
            "X-GitHub-Api-Version": _API_VERSION,
            "User-Agent": "seshat-dev-agent",
        }

    async def _request(
        self, method: str, path: str, bearer: str, body: Mapping[str, object] | None = None
    ) -> httpx.Response:
        try:
            return await self._client.request(
                method,
                f"{self._config.api_url.rstrip('/')}{path}",
                headers=self._headers(bearer),
                json=body,
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise DevAgentRepoError(f"GitHub {method} {path}: {type(exc).__name__}") from None

    @staticmethod
    def _fail(response: httpx.Response, what: str) -> DevAgentRepoError:
        # The body is never quoted: an error page could echo a request header.
        return DevAgentRepoError(f"GitHub {what} failed with HTTP {response.status_code}")

    async def _token(
        self, permissions: Mapping[str, str], repositories: list[str] | None = None
    ) -> str:
        body: dict[str, object] = {"permissions": dict(permissions)}
        if repositories is not None:
            body = {"repositories": repositories, **body}
        response = await self._request(
            "POST",
            f"/app/installations/{self._config.installation_id}/access_tokens",
            app_jwt(self._config),
            body,
        )
        if response.status_code != 201:
            raise self._fail(response, "installation token")
        token = response.json().get("token")
        if not isinstance(token, str) or not token:
            raise DevAgentRepoError("GitHub returned no installation token")
        return token

    def _private_of_org(self, body: object) -> bool:
        if not isinstance(body, dict):
            return False
        owner = body.get("owner")
        login = owner.get("login") if isinstance(owner, dict) else None
        return (
            body.get("private") is True
            and isinstance(login, str)
            and login.lower() == self._config.org.lower()
        )

    async def create_private_repo(self, name: str, description: str | None = None) -> None:
        """Create the private repo ``name`` in the organization (D8.2).

        A repo of that name that exists already is accepted only if it is private and in the
        organization. A retry of the same job therefore finds its own repo.

        Args:
            name: The repo name. It must match :data:`REPO_NAME`.
            description: The repo description (FRE-1828), or ``None`` for none.

        Raises:
            ValueError: If the name is not a dev-agent repo name. No call was made.
            DevAgentRepoError: If a call fails, or the repo is not private.
        """
        _check_name(name)
        token = await self._token({"administration": "write", "metadata": "read"})
        payload: dict[str, object] = {
            "name": name,
            "private": True,
            "auto_init": False,
            "has_issues": False,
            "has_projects": False,
            "has_wiki": False,
        }
        if description is not None:
            payload["description"] = description
        response = await self._request("POST", f"/orgs/{self._config.org}/repos", token, payload)
        if response.status_code == 201:
            body = response.json()
        elif response.status_code == 422:
            existing = await self._request("GET", f"/repos/{self._config.org}/{name}", token)
            if existing.status_code != 200:
                raise self._fail(existing, "repo read")
            body = existing.json()
        else:
            raise self._fail(response, "repo creation")
        if not self._private_of_org(body):
            raise DevAgentRepoError(f"repo {name} is not private in {self._config.org}")
        log.info(
            "dev_agent_repo_ready",
            repo=name,
            created=response.status_code == 201,
            trace_id=None,
        )
        # FRE-1832: Dependabot alerts are a convenience, not a gate (D8.9). A failure is logged
        # and the job goes on. The same call is safe to repeat, so a retried job tries again.
        try:
            await self._put_alerts(token, name)
        except DevAgentRepoError as exc:
            log.warning(
                "dev_agent_dependabot_alerts_failed", repo=name, error=str(exc), trace_id=None
            )
        else:
            log.info("dev_agent_dependabot_alerts_enabled", repo=name, trace_id=None)

    async def _put_alerts(self, token: str, name: str) -> None:
        response = await self._request(
            "PUT", f"/repos/{self._config.org}/{name}/vulnerability-alerts", token
        )
        # 204: on. 202: GitHub restores the alerts in the background (GitHub REST docs).
        if response.status_code not in (202, 204):
            raise self._fail(response, "Dependabot alerts")

    async def enable_dependabot_alerts(self, name: str) -> None:
        """Turn on Dependabot alerts for one repo (FRE-1832, the one-time step).

        ``PUT /repos/{owner}/{repo}/vulnerability-alerts`` needs ``administration: write``
        ("Permissions required for GitHub Apps"), which the App holds already. GitHub turns on
        the dependency graph in the same call. The call is safe to repeat.

        Args:
            name: The repo name.

        Raises:
            ValueError: If the name is not a dev-agent repo name. No call was made.
            DevAgentRepoError: If a call fails.
        """
        _check_name(name)
        token = await self._token({"administration": "write", "metadata": "read"}, [name])
        await self._put_alerts(token, name)
        log.info("dev_agent_dependabot_alerts_enabled", repo=name, trace_id=None)

    async def dependabot_alerts_enabled(self, name: str) -> bool:
        """Return whether Dependabot alerts are on for one repo.

        ``GET /repos/{owner}/{repo}/vulnerability-alerts`` needs ``administration: read``. GitHub
        answers 204 when the alerts are on and 404 when they are off.

        Args:
            name: The repo name.

        Returns:
            ``True`` when the alerts are on.

        Raises:
            ValueError: If the name is not a dev-agent repo name. No call was made.
            DevAgentRepoError: If a call fails, or GitHub gives another answer.
        """
        _check_name(name)
        token = await self._token({"administration": "read", "metadata": "read"}, [name])
        response = await self._request(
            "GET", f"/repos/{self._config.org}/{name}/vulnerability-alerts", token
        )
        if response.status_code == 204:
            return True
        if response.status_code == 404:
            return False
        raise self._fail(response, "Dependabot alerts read")

    async def rename_repo(
        self, old: str, new: str, description: str | None = None
    ) -> Literal["renamed", "already_renamed"]:
        """Rename a repo of the organization (FRE-1828, the one-time rename script).

        The rename needs ``administration: write``, the permission that the creation of a repo
        uses already ("Permissions required for GitHub Apps": ``PATCH /repos/{owner}/{repo}``).
        GitHub keeps a redirect from the old name. The call is safe to repeat: when the new name
        exists already, nothing is changed.

        Args:
            old: The current repo name.
            new: The new repo name.
            description: The repo description to set in the same call (the convention's
                description, :func:`repo_description`), or ``None`` to keep the old one.

        Returns:
            ``renamed``, or ``already_renamed`` when a private repo of the organization holds the
            new name already (only its description is set then).

        Raises:
            ValueError: If a name is not a dev-agent repo name. No call was made.
            DevAgentRepoError: If a call fails, or the repo is not private.
        """
        _check_name(old)
        _check_name(new)
        token = await self._token({"administration": "write", "metadata": "read"})
        existing = await self._request("GET", f"/repos/{self._config.org}/{new}", token)
        if existing.status_code == 200:
            if not self._private_of_org(existing.json()):
                raise DevAgentRepoError(f"repo {new} is not private in {self._config.org}")
            if description is not None:
                # A re-run after a lost commit: the rename was done, the description may not be.
                described = await self._request(
                    "PATCH",
                    f"/repos/{self._config.org}/{new}",
                    token,
                    {"description": description},
                )
                if described.status_code != 200:
                    raise self._fail(described, "repo description")
            return "already_renamed"
        if existing.status_code != 404:
            raise self._fail(existing, "repo read")
        patch: dict[str, object] = {"name": new}
        if description is not None:
            patch["description"] = description
        response = await self._request("PATCH", f"/repos/{self._config.org}/{old}", token, patch)
        if response.status_code != 200:
            raise self._fail(response, "repo rename")
        if not self._private_of_org(response.json()):
            raise DevAgentRepoError(f"repo {new} is not private in {self._config.org}")
        log.info("dev_agent_repo_renamed", old=old, new=new, trace_id=None)
        return "renamed"

    async def delete_repo(self, name: str) -> Literal["deleted", "already_gone"]:
        """Delete one private repo of the organization (FRE-1976).

        ``DELETE /repos/{owner}/{repo}`` needs ``administration: write``, the permission that the
        creation of a repo uses already (GitHub REST docs, "Delete a repository"). GitHub answers
        204 on success, and 403 when the organization has blocked the deletion. A deleted repo
        can be restored for 90 days by an owner of the organization, in the organization's
        settings. This call cannot restore it.

        The repo is read first. A repo that is not private in the organization is never deleted,
        also if a job row names it. A repo that GitHub no longer has (404, on the read or on the
        delete) is reported as ``already_gone``: the caller then marks its own rows. That is also
        the way back after a delete that GitHub did and the database did not record.

        Args:
            name: The repo name. It must match :data:`REPO_NAME`.

        Returns:
            ``deleted``, or ``already_gone`` when GitHub has no such repo.

        Raises:
            ValueError: If the name is not a dev-agent repo name. No call was made.
            RepoDeleteRefused: If the repo is not private in the organization (no delete was
                sent), or GitHub refused the delete. The error text holds the status and no body.
            DevAgentRepoError: If a call fails.
        """
        _check_name(name)
        token = await self._token({"administration": "write", "metadata": "read"})
        path = f"/repos/{self._config.org}/{name}"
        existing = await self._request("GET", path, token)
        if existing.status_code == 404:
            log.info("dev_agent_repo_delete_gone", repo=name, trace_id=None)
            return "already_gone"
        if existing.status_code != 200:
            raise self._fail(existing, "repo read")
        if not self._private_of_org(existing.json()):
            raise RepoDeleteRefused(
                "not_private", f"repo {name} is not private in {self._config.org}"
            )
        response = await self._request("DELETE", path, token)
        if response.status_code == 204:
            log.info("dev_agent_repo_deleted", repo=name, trace_id=None)
            return "deleted"
        if response.status_code == 404:
            log.info("dev_agent_repo_delete_gone", repo=name, trace_id=None)
            return "already_gone"
        raise RepoDeleteRefused(
            _DELETE_REFUSALS.get(response.status_code, "failed"),
            f"GitHub repo deletion failed with HTTP {response.status_code}",
        )

    async def is_private(self, name: str) -> bool:
        """Return whether the repo is private, as the GitHub API reports it.

        Args:
            name: The repo name.

        Returns:
            ``True`` only for a private repo of the organization.

        Raises:
            DevAgentRepoError: If the read fails.
        """
        _check_name(name)
        token = await self._token({"metadata": "read"}, [name])
        response = await self._request("GET", f"/repos/{self._config.org}/{name}", token)
        if response.status_code != 200:
            raise self._fail(response, "repo read")
        return self._private_of_org(response.json())

    async def remote(self, name: str) -> GitRemote:
        """Return git access to one repo, with a token scoped to it.

        Args:
            name: The repo name.

        Returns:
            The HTTPS remote and the environment that carries the token as a header.

        Raises:
            DevAgentRepoError: If the token cannot be minted.
        """
        _check_name(name)
        url = f"{self._config.git_url}/{self._config.org}/{name}.git"
        # ADR-0132 D2: git's egress gets the same DomainGuard check as the API client.
        check_egress_or_raise(url)
        token = await self._token({"contents": "write", "metadata": "read"}, [name])
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        return GitRemote(
            url=url,
            env={
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.{self._config.git_url}/.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            },
        )
