# ruff: noqa: D101, D102, D103
"""Stage 4 of the Rust and Go jobs: a real Rust job, gateway side (ADR-0159 Amendment 2, B8; FRE-1966).

No Docker and no database. The launcher runs against a fake ``docker``. The whole job through the
supervisor and the pipeline is in ``test_fre1966_rust_job_integration.py``. The real containers are
in ``test_fre1965_rust_check_live.py``.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from uuid import uuid4

import pytest

from personal_agent.dev_agent.container_spec import load_profiles
from personal_agent.dev_agent.jobs import LIVE_KINDS
from personal_agent.dev_agent.launcher import (
    JOB_LABEL,
    OPENCODE_COMMAND,
    SCOPE_LABEL,
    DockerLauncher,
    build_volume_name,
    workspace_volume_name,
)
from personal_agent.dev_agent.repo_pipeline import (
    DEFAULT_RUST_TEMPLATE_DIR,
    GitHubRepoPipeline,
)
from personal_agent.dev_agent.telemetry import label_command
from personal_agent.exceptions import DevAgentLaunchError

from .toolkit_fakes import FakeDocker, complete_volume, synthetic_assets

_ROOT = Path(__file__).resolve().parents[3]
_TOKEN = "job-token-secret-value"
_PASSWORD = "server-password-secret-value"


def _launcher(fake: FakeDocker, *, rust: bool = True) -> DockerLauncher:
    profiles = load_profiles()
    return DockerLauncher(
        profiles.agent,
        network_name="seshat_dev-agent",
        toolkit_volume="toolkit",
        toolkit_assets=synthetic_assets(),
        scope="prod",
        rust_agent_profile=profiles.rust_agent if rust else None,
        runner=fake,
    )


def _fake() -> FakeDocker:
    fake = FakeDocker()
    fake.volumes["toolkit"] = complete_volume()
    return fake


@pytest.mark.asyncio
class TestTheAgentContainerOfARustJob:
    async def test_it_runs_the_rust_agent_image_with_a_build_volume_and_no_toolkit(self) -> None:
        fake = _fake()
        job = uuid4()
        await _launcher(fake).start(
            job, job_token=_TOKEN, server_password=_PASSWORD, workspace=None, kind="rust"
        )
        commands = [argv[1:3] for argv, _ in fake.calls]
        # No toolkit volume is read: the Rust profile does not mount it.
        assert commands == [
            ["volume", "create"],
            ["volume", "create"],
            ["create", "--name"],
            ["start", f"seshat-dev-agent-{job}"],
        ]
        create = fake.calls[2][0]
        assert create[-len(OPENCODE_COMMAND) - 1] == "seshat-dev-rust-agent:0.1"
        assert f"{workspace_volume_name(job)}:/workspace" in create
        assert f"{build_volume_name(job)}:/build" in create
        assert not any("artifact-lib" in arg for arg in create)
        assert "toolkit" not in " ".join(create)
        assert create[create.index("--memory") + 1] == "6144m"
        assert create[create.index("--cpus") + 1] == "3.0"
        assert create[create.index("--cpu-shares") + 1] == "128"
        assert create[create.index("--oom-score-adj") + 1] == "1000"
        assert "CARGO_TARGET_DIR=/build/target" in create
        assert create[create.index("--network") + 1] == "seshat_dev-agent"

    async def test_both_volumes_carry_the_job_and_scope_labels(self) -> None:
        fake = _fake()
        job = uuid4()
        await _launcher(fake).start(job, job_token=_TOKEN, server_password=_PASSWORD, kind="rust")
        created = [argv for argv, _ in fake.calls if argv[1:3] == ["volume", "create"]]
        assert {argv[-1] for argv in created} == {
            workspace_volume_name(job),
            build_volume_name(job),
        }
        for argv in created:
            assert f"{JOB_LABEL}={job}" in argv and f"{SCOPE_LABEL}=prod" in argv

    async def test_no_secret_is_on_any_command_line(self) -> None:
        fake = _fake()
        await _launcher(fake).start(
            uuid4(), job_token=_TOKEN, server_password=_PASSWORD, kind="rust"
        )
        for argv, _ in fake.calls:
            assert not any(_TOKEN in arg or _PASSWORD in arg for arg in argv)

    async def test_a_launcher_with_no_rust_profile_refuses_before_any_docker_call(self) -> None:
        fake = _fake()
        with pytest.raises(DevAgentLaunchError, match="rust_agent"):
            await _launcher(fake, rust=False).start(
                uuid4(), job_token=_TOKEN, server_password=_PASSWORD, kind="rust"
            )
        assert fake.calls == []

    @pytest.mark.parametrize("kind", ["page", "python"])
    async def test_a_page_or_python_job_keeps_the_agent_profile_and_the_toolkit(
        self, kind: str
    ) -> None:
        fake = _fake()
        job = uuid4()
        await _launcher(fake).start(
            job,
            job_token=_TOKEN,
            server_password=_PASSWORD,
            kind=kind,  # type: ignore[arg-type]
        )
        create = next(
            argv
            for argv, _ in fake.calls
            if argv[1:3] == ["create", "--name"] and "toolkit:/srv/artifact-lib:ro" in argv
        )
        assert create[-len(OPENCODE_COMMAND) - 1] == "seshat-dev-agent:0.1"
        assert not any(arg.endswith(":/build") for arg in create)
        volume_creates = [argv for argv, _ in fake.calls if argv[1:3] == ["volume", "create"]]
        assert [argv[-1] for argv in volume_creates] == [workspace_volume_name(job)]

    async def test_the_default_kind_is_a_page(self) -> None:
        fake = _fake()
        await _launcher(fake).start(uuid4(), job_token=_TOKEN, server_password=_PASSWORD)
        assert any("toolkit:/srv/artifact-lib:ro" in argv for argv, _ in fake.calls)


class TestTheRustTemplate:
    TEMPLATE = DEFAULT_RUST_TEMPLATE_DIR

    def test_the_pipeline_uses_it_for_a_rust_job(self) -> None:
        pipeline = GitHubRepoPipeline(
            pool=None,  # type: ignore[arg-type]
            launcher=None,  # type: ignore[arg-type]
            host=None,  # type: ignore[arg-type]
            pages=None,
        )
        assert pipeline._template_of("rust") == self.TEMPLATE
        assert pipeline._template_of("python") != self.TEMPLATE
        assert self.TEMPLATE == _ROOT / "config" / "dev_agent" / "rust_template"

    def test_it_holds_the_files_of_a_cargo_project_with_a_lock(self) -> None:
        for name in (
            "Cargo.toml",
            "Cargo.lock",
            "AGENTS.md",
            ".gitignore",
            "src/main.rs",
            "src/lib.rs",
        ):
            assert (self.TEMPLATE / name).is_file(), name

    def test_the_lock_is_version_4_and_names_only_the_package_itself(self) -> None:
        lock = tomllib.loads((self.TEMPLATE / "Cargo.lock").read_text())
        assert lock["version"] == 4
        assert [p["name"] for p in lock["package"]] == ["program"]
        assert "source" not in lock["package"][0]

    def test_the_manifest_has_no_dependency_and_no_config_that_the_check_must_refuse(self) -> None:
        manifest = tomllib.loads((self.TEMPLATE / "Cargo.toml").read_text())
        assert manifest["package"]["name"] == "program"
        assert manifest["dependencies"] == {}
        for key in ("patch", "replace", "workspace", "build"):
            assert key not in manifest
        assert not (self.TEMPLATE / ".cargo").exists()
        assert not (self.TEMPLATE / "build.rs").exists()
        assert not (self.TEMPLATE / "rust-toolchain.toml").exists()

    def test_the_lock_stays_in_git_and_the_build_output_does_not(self) -> None:
        lines = (self.TEMPLATE / ".gitignore").read_text().split()
        assert "target/" in lines
        assert "Cargo.lock" not in lines

    def test_the_agent_text_states_the_rules_of_the_check(self) -> None:
        text = (self.TEMPLATE / "AGENTS.md").read_text()
        for rule in (
            "Commit `Cargo.lock`",
            "crates.io",
            "cargo build --all-targets",
            "cargo test",
            "cargo clippy --all-targets -- -D warnings",
            "`--help`",
            "`rustls`",
            "ignores `.cargo/config.toml`",
        ):
            assert rule in text, rule

    def test_the_agent_text_names_no_python_or_page_tool(self) -> None:
        text = (self.TEMPLATE / "AGENTS.md").read_text()
        for word in ("pytest", "uv ", "Playwright", "npm"):
            assert word not in text, word


class TestTheCommandOfTheTestRun:
    @pytest.mark.parametrize(
        ("command", "label", "test_run"),
        [
            ("cargo test", "cargo test", True),
            ("cargo test --all-targets -- --nocapture", "cargo test", True),
            ("cargo t", "cargo", True),
            ("cd /workspace && cargo test", "cd; cargo test", True),
            ("cargo build --all-targets", "cargo build", False),
            ("cargo clippy --all-targets -- -D warnings", "cargo", False),
            ("cargo run -- --help", "cargo run", False),
        ],
    )
    def test_cargo_test_counts_as_a_test_run(
        self, command: str, label: str, test_run: bool
    ) -> None:
        result = label_command(command)
        assert result.test_run is test_run, command
        assert result.label == label

    def test_a_secret_in_a_cargo_command_never_reaches_the_label(self) -> None:
        result = label_command(
            "CARGO_REGISTRY_TOKEN=abc123secret cargo publish --token xyz789secret"
        )
        assert "secret" not in result.label


class TestRustIsLiveAndGoIsNot:
    def test_the_live_kinds(self) -> None:
        assert LIVE_KINDS == frozenset({"page", "python", "rust"})

    def test_no_text_of_the_tool_says_that_rust_is_not_available_yet(self) -> None:
        text = (_ROOT / "src/personal_agent/tools/dev_job.py").read_text()
        lines = [line for line in text.splitlines() if "not available yet" in line]
        assert lines, "the refusal of go must stay"
        for line in lines:
            assert "rust" not in line.lower(), line
            assert "'go'" in line or "Go is" in line, line

    def test_the_gateway_gives_the_launcher_the_rust_agent_profile(self) -> None:
        text = (_ROOT / "src/personal_agent/dev_agent/gateway.py").read_text()
        assert "rust_agent_profile=profiles.rust_agent" in text
