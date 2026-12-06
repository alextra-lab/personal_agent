# ruff: noqa: D102
"""The launcher spec for the dev-agent containers (ADR-0159 D3.3, D7.3, D8.8; FRE-1682)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from personal_agent.dev_agent.container_spec import (
    ContainerProfile,
    ContainerProfiles,
    agent_container_name,
    build_create_args,
    load_profiles,
)

_VOLUMES = {"/workspace": "job-ws-1", "/srv/artifact-lib": "toolkit-1"}


@pytest.fixture(scope="module")
def profiles() -> ContainerProfiles:
    """The committed spec."""
    return load_profiles()


def _flag_values(args: list[str], flag: str) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args[:-1]) if a == flag]


def _agent_args(profiles: ContainerProfiles) -> list[str]:
    return build_create_args(
        profiles.agent,
        name="seshat-dev-agent-job1",
        network_name="seshat_dev-agent",
        labels={"seshat.dev_agent.job": "job1"},
        volumes=_VOLUMES,
    )


class TestAgentProfileIsD33:
    """D3.3: the container boundary of the agent."""

    def test_non_root_user(self, profiles: ContainerProfiles) -> None:
        assert profiles.agent.user == "10001:10001"

    def test_limits(self, profiles: ContainerProfiles) -> None:
        agent = profiles.agent
        assert (agent.memory_mb, agent.cpus) == (3072, 2.0)
        assert agent.pids_limit > 0

    def test_capabilities_dropped_and_no_new_privileges(self, profiles: ContainerProfiles) -> None:
        assert profiles.agent.cap_drop == ("ALL",)
        assert profiles.agent.no_new_privileges is True

    def test_the_agent_may_run_60_minutes(self, profiles: ContainerProfiles) -> None:
        """FRE-1823 (ADR-0159 A1 Q3): the job time limit is 60 minutes."""
        assert profiles.agent.wall_clock_seconds == 3600

    def test_read_only_root_with_declared_writable_paths(self, profiles: ContainerProfiles) -> None:
        agent = profiles.agent
        assert agent.read_only_root is True
        assert {t.path for t in agent.tmpfs} == {"/tmp", "/devagent-home"}
        writable = {m.target for m in agent.mounts if not m.read_only}
        assert writable == {"/workspace"}

    def test_toolkit_mount_is_read_only(self, profiles: ContainerProfiles) -> None:
        readonly = {m.target for m in profiles.agent.mounts if m.read_only}
        assert readonly == {"/srv/artifact-lib"}

    def test_environment_is_a_declared_allowlist(self, profiles: ContainerProfiles) -> None:
        agent = profiles.agent
        assert set(agent.env_from_launcher) == {"SESHAT_JOB_TOKEN", "OPENCODE_SERVER_PASSWORD"}
        for name in ("PATH", "HOME", "LANG", "TZ", "NODE_ENV", "OPENCODE_CONFIG", "HTTPS_PROXY"):
            assert name in agent.env_fixed

    def test_runs_on_the_dev_agent_network(self, profiles: ContainerProfiles) -> None:
        assert profiles.agent.network == "dev-agent"


class TestCheckAndHandoffProfiles:
    """D7.3 and D8.8: the check and handoff containers have no network."""

    def test_check_container(self, profiles: ContainerProfiles) -> None:
        check = profiles.check
        assert check.network == "none"
        assert (check.memory_mb, check.cpus, check.wall_clock_seconds) == (2048, 1.0, 300)
        assert check.read_only_root is True
        assert check.cap_drop == ("ALL",)
        assert check.no_new_privileges is True
        assert [m.read_only for m in check.mounts] == [True] * len(check.mounts)
        assert [t.path for t in check.tmpfs] == ["/tmp"]  # D7.3: one bounded tmpfs

    def test_handoff_has_check_limits_and_hostile_repo_defaults(
        self, profiles: ContainerProfiles
    ) -> None:
        handoff = profiles.handoff
        check = profiles.check
        assert handoff.network == "none"
        assert (handoff.memory_mb, handoff.cpus) == (check.memory_mb, check.cpus)
        assert handoff.wall_clock_seconds == check.wall_clock_seconds
        assert handoff.env_fixed["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert handoff.env_fixed["GIT_CONFIG_SYSTEM"] == "/dev/null"
        workspace = next(m for m in handoff.mounts if m.target == "/workspace")
        assert workspace.read_only is True


class TestCreateArgs:
    """build_create_args renders a profile into docker create arguments."""

    def test_carries_every_boundary_flag(self, profiles: ContainerProfiles) -> None:
        args = _agent_args(profiles)
        assert args[:2] == ["docker", "create"]
        assert _flag_values(args, "--cap-drop") == ["ALL"]
        assert _flag_values(args, "--security-opt") == ["no-new-privileges"]
        assert _flag_values(args, "--memory") == ["3072m"]
        assert _flag_values(args, "--memory-swap") == ["3072m"]
        assert _flag_values(args, "--cpus") == ["2.0"]
        assert _flag_values(args, "--network") == ["seshat_dev-agent"]
        assert _flag_values(args, "-u") == ["10001:10001"]
        assert "--read-only" in args
        assert "--privileged" not in args
        assert args[-1] == profiles.agent.image

    def test_mounts_are_named_volumes_only(self, profiles: ContainerProfiles) -> None:
        args = _agent_args(profiles)
        assert sorted(_flag_values(args, "-v")) == [
            "job-ws-1:/workspace",
            "toolkit-1:/srv/artifact-lib:ro",
        ]
        assert "docker.sock" not in " ".join(args)

    def test_none_network_ignores_the_network_name(self, profiles: ContainerProfiles) -> None:
        args = build_create_args(
            profiles.check,
            name="seshat-dev-check-job1",
            network_name="seshat_dev-agent",
            labels={},
            volumes={m.target: f"vol-{i}" for i, m in enumerate(profiles.check.mounts)},
        )
        assert _flag_values(args, "--network") == ["none"]

    def test_launcher_credentials_never_appear_with_a_value(
        self, profiles: ContainerProfiles
    ) -> None:
        envs = _flag_values(_agent_args(profiles), "-e")
        assert "SESHAT_JOB_TOKEN" in envs
        assert "OPENCODE_SERVER_PASSWORD" in envs
        assert not any(
            e.startswith(("SESHAT_JOB_TOKEN=", "OPENCODE_SERVER_PASSWORD=")) for e in envs
        )

    def test_tmpfs_is_owned_by_the_container_user(self, profiles: ContainerProfiles) -> None:
        options = " ".join(_flag_values(_agent_args(profiles), "--tmpfs"))
        assert "uid=10001" in options and "gid=10001" in options

    def test_a_missing_volume_is_an_error(self, profiles: ContainerProfiles) -> None:
        with pytest.raises(ValueError, match="/workspace"):
            build_create_args(
                profiles.agent,
                name="n",
                network_name="net",
                labels={},
                volumes={"/srv/artifact-lib": "toolkit-1"},
            )

    @pytest.mark.parametrize("source", ["/var/run/docker.sock", "./rel", "a/b", "/host/path"])
    def test_a_host_path_is_refused_as_a_volume_source(
        self, profiles: ContainerProfiles, source: str
    ) -> None:
        with pytest.raises(ValueError, match="named volume"):
            build_create_args(
                profiles.agent,
                name="n",
                network_name="net",
                labels={},
                volumes={"/workspace": source, "/srv/artifact-lib": "toolkit-1"},
            )


class TestModelIsStrict:
    """The spec is immutable data and rejects unknown keys."""

    def test_profile_is_frozen(self, profiles: ContainerProfiles) -> None:
        with pytest.raises(ValidationError):
            profiles.agent.memory_mb = 1  # type: ignore[misc]

    def test_unknown_key_is_rejected(self, profiles: ContainerProfiles) -> None:
        data = profiles.agent.model_dump() | {"privileged": True}
        with pytest.raises(ValidationError):
            ContainerProfile.model_validate(data)

    def test_opencode_pin_is_a_released_2x_version(self, profiles: ContainerProfiles) -> None:
        assert profiles.opencode_version.startswith("2.")


class TestOpenCodePinMatchesTheDockerfile:
    """The agent image and the spec name the same OpenCode version."""

    def test_dockerfile_arg_equals_the_spec(self, profiles: ContainerProfiles) -> None:
        dockerfile = (
            Path(__file__).resolve().parents[3] / "docker" / "dev-agent" / "Dockerfile.browser"
        )
        match = re.search(r"^ARG OPENCODE_VERSION=(\S+)$", dockerfile.read_text(), re.MULTILINE)
        assert match is not None
        assert match.group(1) == profiles.opencode_version


_DOCKER_DIR = Path(__file__).resolve().parents[3] / "docker" / "dev-agent"
_UV_ENV = {"UV_PYTHON_DOWNLOADS": "never", "UV_PYTHON_PREFERENCE": "only-system"}


def _dockerfile() -> str:
    return (_DOCKER_DIR / "Dockerfile.browser").read_text(encoding="utf-8")


def _stage(name: str) -> str:
    """The text of one build stage of Dockerfile.browser (from its FROM line to the next one)."""
    parts = re.split(r"^(?=FROM )", _dockerfile(), flags=re.MULTILINE)
    found = [p for p in parts if re.match(rf"FROM \S+ AS {name}\b", p)]
    assert len(found) == 1, name
    return found[0]


class TestUvInTheAgentAndFetchImages:
    """ADR-0159 A4.3 (FRE-1825): one pinned uv, only the image's Python, the cache in the workspace."""

    def test_the_agent_declares_the_uv_variables(self, profiles: ContainerProfiles) -> None:
        env = profiles.agent.env_fixed
        for name, value in _UV_ENV.items():
            assert env[name] == value
        assert env["UV_CACHE_DIR"] == "/workspace/.uv-cache"

    def test_the_uv_cache_is_on_a_writable_mount_of_the_agent(
        self, profiles: ContainerProfiles
    ) -> None:
        cache = profiles.agent.env_fixed["UV_CACHE_DIR"]
        writable = [m.target for m in profiles.agent.mounts if not m.read_only]
        assert any(cache.startswith(t + "/") for t in writable)

    def test_the_check_and_handoff_do_not_get_uv_variables(
        self, profiles: ContainerProfiles
    ) -> None:
        for profile in (profiles.check, profiles.handoff):
            assert not [n for n in profile.env_fixed if n.startswith("UV_")]

    def test_the_dockerfile_env_equals_the_profile_env(self, profiles: ContainerProfiles) -> None:
        """The image ENV is part of the container environment, so both must agree."""
        for stage, profile in (("agent", profiles.agent), ("fetch", profiles.fetch)):
            text = _stage(stage)
            found = dict(re.findall(r"^ENV (UV_\w+)=(\S+)$", text, flags=re.MULTILINE))
            declared = {k: v for k, v in profile.env_fixed.items() if k.startswith("UV_")}
            assert found == declared, stage
        assert not re.search(r"^ENV UV_", _stage("check"), flags=re.MULTILINE)

    def test_one_uv_pin_in_the_dockerfile_the_gateway_and_the_inventory(self) -> None:
        pin = re.compile(r"ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)@(sha256:[0-9a-f]{64})")
        browser = pin.findall(_dockerfile())
        gateway = pin.findall((_DOCKER_DIR.parents[1] / "Dockerfile.gateway").read_text())
        assert len(browser) == 1 and len(gateway) == 1
        assert browser == gateway
        inventory = (_DOCKER_DIR.parents[1] / "config" / "third_party_inventory.yaml").read_text()
        assert f"ghcr.io/astral-sh/uv:{browser[0][0]}@{browser[0][1]}" in inventory

    def test_the_agent_and_the_fetch_stage_copy_the_same_uv_stage(self) -> None:
        assert re.search(r"^FROM ghcr\.io/astral-sh/uv:\S+ AS uv$", _dockerfile(), re.MULTILINE)
        for stage in ("agent", "fetch"):
            assert "COPY --from=uv /uv /usr/local/bin/uv" in _stage(stage)
        assert "/usr/local/bin/uv" not in _stage("check")

    def test_the_fetch_image_has_the_same_base_and_so_the_same_python(self) -> None:
        base = re.compile(
            r"^FROM (mcr\.microsoft\.com/playwright:\S+@sha256:[0-9a-f]{64}) AS", re.M
        )
        found = base.findall(_dockerfile())
        assert len(found) == 2 and found[0] == found[1]
        assert _stage("fetch").startswith(f"FROM {found[0]} AS fetch")

    def test_the_fetch_image_holds_the_probe_and_runs_as_the_job_user(self) -> None:
        text = _stage("fetch")
        assert "COPY probe.py /opt/probe/" in text
        assert "USER 10001:10001" in text
        assert "opencode" not in text.lower()


class TestFetchProfile:
    """ADR-0159 A4.2 (FRE-1825): the fetch container runs on its own network, with a hard boundary."""

    def test_network_and_image(self, profiles: ContainerProfiles) -> None:
        assert profiles.fetch.network == "dev-fetch"
        assert profiles.fetch.image == "seshat-dev-fetch:0.1"
        assert profiles.fetch.name == "fetch"

    def test_the_proxy_is_the_fetch_proxy(self, profiles: ContainerProfiles) -> None:
        assert profiles.fetch.env_fixed["HTTPS_PROXY"] == "http://dev-fetch-proxy:3128"
        assert profiles.agent.env_fixed["HTTPS_PROXY"] == "http://dev-agent-proxy:3128"

    def test_the_boundary_flags_match_the_other_containers(
        self, profiles: ContainerProfiles
    ) -> None:
        fetch = profiles.fetch
        assert fetch.user == "10001:10001"
        assert fetch.cap_drop == ("ALL",)
        assert fetch.no_new_privileges is True
        assert fetch.read_only_root is True
        assert fetch.pids_limit <= 256 and fetch.memory_mb <= 2048
        assert fetch.env_from_launcher == ()
        assert all(not t.exec for t in fetch.tmpfs)

    def test_it_holds_no_job_credential_and_no_toolkit(self, profiles: ContainerProfiles) -> None:
        assert not {m.target for m in profiles.fetch.mounts} & {"/srv/artifact-lib", "/workspace"}

    def test_same_uv_variables_as_the_agent(self, profiles: ContainerProfiles) -> None:
        for name, value in _UV_ENV.items():
            assert profiles.fetch.env_fixed[name] == value

    def test_create_args_use_the_fetch_network_name(self, profiles: ContainerProfiles) -> None:
        args = build_create_args(
            profiles.fetch,
            name="fetch-1",
            network_name="seshat_dev-fetch",
            labels={},
            volumes={m.target: f"vol-{i}" for i, m in enumerate(profiles.fetch.mounts)},
        )
        assert _flag_values(args, "--network") == ["seshat_dev-fetch"]
        assert args[-1] == profiles.fetch.image


def test_the_agent_container_name_is_a_dns_label() -> None:
    """The broker's relay resolves this name on dev-agent (FRE-1683), so it must be a DNS label."""
    from uuid import UUID

    name = agent_container_name(UUID(int=0))
    assert name == "seshat-dev-agent-00000000-0000-0000-0000-000000000000"
    assert len(name) <= 63
    assert re.fullmatch(r"[a-z0-9-]+", name)


class TestPythonCheckProfile:
    """ADR-0159 A3.4 (FRE-1827): the check containers of a Python job have the D7.3 boundary."""

    def test_the_boundary_equals_the_page_check(self, profiles: ContainerProfiles) -> None:
        page, py = profiles.check, profiles.python_check
        assert py.name == "python_check"
        assert py.network == "none"
        assert py.image == page.image  # one check image: the script is in it
        for field in (
            "user",
            "memory_mb",
            "cpus",
            "pids_limit",
            "read_only_root",
            "cap_drop",
            "no_new_privileges",
            "init",
            "wall_clock_seconds",
        ):
            assert getattr(py, field) == getattr(page, field), field

    def test_the_environment_and_the_repo_are_read_only_and_at_the_fetch_path(
        self, profiles: ContainerProfiles
    ) -> None:
        mounts = {m.target: m.read_only for m in profiles.python_check.mounts}
        assert mounts == {"/env": True, "/repo": True}
        # The environment keeps its path: the venv's own files name it.
        assert any(m.target == "/env" for m in profiles.fetch.mounts)

    def test_one_bounded_tmpfs_and_no_uv_variables(self, profiles: ContainerProfiles) -> None:
        py = profiles.python_check
        assert [t.path for t in py.tmpfs] == ["/tmp"]
        assert all(not t.exec for t in py.tmpfs)
        assert not [n for n in py.env_fixed if n.startswith("UV_")]
        assert py.env_from_launcher == ()
        assert py.env_fixed["PYTHONDONTWRITEBYTECODE"] == "1"

    def test_the_fetch_container_has_no_repo_and_a_writable_environment_only(
        self, profiles: ContainerProfiles
    ) -> None:
        writable = {m.target for m in profiles.fetch.mounts if not m.read_only}
        assert writable == {"/env"}
        assert {m.target for m in profiles.fetch.mounts if m.read_only} == {"/input"}


class TestPythonCheckImages:
    """The scripts of A3.4 are in the images that run them."""

    def test_the_check_image_holds_the_step_script_and_the_mount_points(self) -> None:
        text = _stage("check")
        assert "COPY publish-check.mjs repo-tests.config.mjs py-check.py /opt/check/" in text
        assert "/env" in text and "/repo" in text

    def test_the_fetch_image_holds_the_fetch_script_and_the_input_mount_point(self) -> None:
        text = _stage("fetch")
        assert "COPY fetch-env.py /opt/fetch/fetch-env.py" in text
        assert "/input" in text and "/env" in text
