# ruff: noqa: D101, D102, D103
"""Stage 6 of the Rust and Go jobs: a real Go job, gateway side (ADR-0159 Amendment 2, B8; FRE-1968).

No Docker and no database. The launcher runs against a fake ``docker``. The real containers are in
``test_fre1968_go_job_live.py``. This file mirrors ``test_fre1966_rust_job.py`` for Go.
"""

from __future__ import annotations

import re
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
from personal_agent.dev_agent.repo_pipeline import DEFAULT_GO_TEMPLATE_DIR, GitHubRepoPipeline
from personal_agent.dev_agent.telemetry import label_command
from personal_agent.dev_agent.volume_watch import Sample, volume_watcher_factory
from personal_agent.exceptions import DevAgentLaunchError

from .test_fre1964_volume_watch import _Clock, _job, _Sampler
from .toolkit_fakes import FakeDocker, complete_volume, synthetic_assets

_ROOT = Path(__file__).resolve().parents[3]
_TOKEN = "job-token-secret-value"
_PASSWORD = "server-password-secret-value"
_MIB = 1024 * 1024


def _launcher(fake: FakeDocker, *, go: bool = True) -> DockerLauncher:
    profiles = load_profiles()
    return DockerLauncher(
        profiles.agent,
        network_name="seshat_dev-agent",
        toolkit_volume="toolkit",
        toolkit_assets=synthetic_assets(),
        scope="prod",
        rust_agent_profile=profiles.rust_agent,
        go_agent_profile=profiles.go_agent if go else None,
        runner=fake,
    )


def _fake() -> FakeDocker:
    fake = FakeDocker()
    fake.volumes["toolkit"] = complete_volume()
    return fake


@pytest.mark.asyncio
class TestTheAgentContainerOfAGoJob:
    async def test_it_runs_the_go_agent_image_with_a_build_volume_and_no_toolkit(self) -> None:
        fake = _fake()
        job = uuid4()
        await _launcher(fake).start(
            job, job_token=_TOKEN, server_password=_PASSWORD, workspace=None, kind="go"
        )
        commands = [argv[1:3] for argv, _ in fake.calls]
        # No toolkit volume is read: the Go profile does not mount it.
        assert commands == [
            ["volume", "create"],
            ["volume", "create"],
            ["create", "--name"],
            ["start", f"seshat-dev-agent-{job}"],
        ]
        create = fake.calls[2][0]
        assert create[-len(OPENCODE_COMMAND) - 1] == "seshat-dev-go-agent:0.1"
        assert f"{workspace_volume_name(job)}:/workspace" in create
        assert f"{build_volume_name(job)}:/build" in create
        assert not any("artifact-lib" in arg for arg in create)
        assert "toolkit" not in " ".join(create)
        assert create[create.index("--memory") + 1] == "3072m"
        assert create[create.index("--cpus") + 1] == "2.0"
        assert create[create.index("--cpu-shares") + 1] == "128"
        assert create[create.index("--oom-score-adj") + 1] == "1000"
        assert "GOPATH=/build/go" in create and "CGO_ENABLED=0" in create
        assert create[create.index("--network") + 1] == "seshat_dev-agent"

    async def test_both_volumes_carry_the_job_and_scope_labels(self) -> None:
        fake = _fake()
        job = uuid4()
        await _launcher(fake).start(job, job_token=_TOKEN, server_password=_PASSWORD, kind="go")
        created = [argv for argv, _ in fake.calls if argv[1:3] == ["volume", "create"]]
        assert {argv[-1] for argv in created} == {
            workspace_volume_name(job),
            build_volume_name(job),
        }
        for argv in created:
            assert f"{JOB_LABEL}={job}" in argv and f"{SCOPE_LABEL}=prod" in argv

    async def test_no_secret_is_on_any_command_line(self) -> None:
        fake = _fake()
        await _launcher(fake).start(uuid4(), job_token=_TOKEN, server_password=_PASSWORD, kind="go")
        for argv, _ in fake.calls:
            assert not any(_TOKEN in arg or _PASSWORD in arg for arg in argv)

    async def test_a_launcher_with_no_go_profile_refuses_before_any_docker_call(self) -> None:
        fake = _fake()
        with pytest.raises(DevAgentLaunchError, match="go_agent"):
            await _launcher(fake, go=False).start(
                uuid4(), job_token=_TOKEN, server_password=_PASSWORD, kind="go"
            )
        assert fake.calls == []

    async def test_a_rust_job_still_runs_the_rust_agent_image(self) -> None:
        fake = _fake()
        await _launcher(fake).start(
            uuid4(), job_token=_TOKEN, server_password=_PASSWORD, kind="rust"
        )
        create = fake.calls[2][0]
        assert create[-len(OPENCODE_COMMAND) - 1] == "seshat-dev-rust-agent:0.1"

    @pytest.mark.parametrize("kind", ["page", "python"])
    async def test_a_page_or_python_job_keeps_the_agent_profile_and_the_toolkit(
        self, kind: str
    ) -> None:
        fake = _fake()
        await _launcher(fake).start(
            uuid4(),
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


class TestTheVolumeWatcherOfAGoJob:
    def test_a_go_job_gets_a_watcher_with_the_cap_of_the_go_agent_profile(self) -> None:
        profiles = load_profiles()
        cap_mb = profiles.go_agent.volume_caps_mb["/build"]
        assert cap_mb == 2048
        watcher = volume_watcher_factory(profiles, _Sampler())(_job("go"), _Clock())
        assert watcher is not None
        assert watcher.exceeded(Sample({"/build": cap_mb * _MIB + 1}, None)) == ["/build"]
        assert watcher.exceeded(Sample({"/build": cap_mb * _MIB}, None)) == []

    def test_the_cap_of_a_go_job_is_not_the_cap_of_a_rust_job(self) -> None:
        profiles = load_profiles()
        watcher = volume_watcher_factory(profiles, _Sampler())(_job("go"), _Clock())
        assert watcher is not None
        assert watcher.exceeded(Sample({"/build": 3 * 1024 * _MIB}, None)) == ["/build"]

    def test_a_rust_job_keeps_its_own_cap(self) -> None:
        watcher = volume_watcher_factory(load_profiles(), _Sampler())(_job("rust"), _Clock())
        assert watcher is not None
        assert watcher.exceeded(Sample({"/build": 3 * 1024 * _MIB}, None)) == []

    @pytest.mark.parametrize("kind", ["page", "python"])
    def test_a_kind_without_a_cap_gets_no_watcher(self, kind: str) -> None:
        assert volume_watcher_factory(load_profiles(), _Sampler())(_job(kind), _Clock()) is None


class TestTheGoTemplate:
    TEMPLATE = DEFAULT_GO_TEMPLATE_DIR

    def test_the_pipeline_uses_it_for_a_go_job(self) -> None:
        pipeline = GitHubRepoPipeline(
            pool=None,  # type: ignore[arg-type]
            launcher=None,  # type: ignore[arg-type]
            host=None,  # type: ignore[arg-type]
            pages=None,
        )
        assert pipeline._template_of("go") == self.TEMPLATE
        assert pipeline._template_of("rust") != self.TEMPLATE
        assert self.TEMPLATE == _ROOT / "config" / "dev_agent" / "go_template"

    def test_it_holds_the_files_of_a_go_module(self) -> None:
        for name in (
            "go.mod",
            "AGENTS.md",
            ".gitignore",
            "main.go",
            "program.go",
            "program_test.go",
        ):
            assert (self.TEMPLATE / name).is_file(), name

    def test_the_module_has_no_dependency_so_it_needs_no_go_sum(self) -> None:
        mod = (self.TEMPLATE / "go.mod").read_text()
        assert re.search(r"^module \S+$", mod, re.MULTILINE)
        assert "require" not in mod and "replace" not in mod and "toolchain" not in mod
        assert "go.work" not in {p.name for p in self.TEMPLATE.iterdir()}
        assert not (self.TEMPLATE / "vendor").exists()

    def test_the_module_name_gives_the_name_of_the_program(self) -> None:
        from personal_agent.dev_agent.program_file import go_program_name

        assert go_program_name((self.TEMPLATE / "go.mod").read_bytes()) == "program"

    def test_the_go_line_is_not_above_the_go_of_the_image(self) -> None:
        mod = (self.TEMPLATE / "go.mod").read_text()
        (version,) = re.findall(r"^go (\d+\.\d+(?:\.\d+)?)$", mod, re.MULTILINE)
        pinned = re.search(
            r"^ARG GO_VERSION=(\S+)$",
            (_ROOT / "docker/dev-agent/Dockerfile.toolchains").read_text(),
            re.MULTILINE,
        )
        assert pinned is not None
        have = tuple(int(p) for p in pinned.group(1).split("."))
        want = tuple(int(p) for p in version.split("."))
        assert want <= have

    def test_the_build_output_does_not_stay_in_git_and_the_module_files_do(self) -> None:
        lines = (self.TEMPLATE / ".gitignore").read_text().split()
        assert "vendor/" in lines
        assert "go.mod" not in lines and "go.sum" not in lines

    def test_the_agent_text_states_the_rules_of_the_check(self) -> None:
        text = (self.TEMPLATE / "AGENTS.md").read_text()
        for rule in (
            "go.mod",
            "go.sum",
            "proxy.golang.org",
            "go build -o /build/bin/ ./...",
            "go vet ./...",
            "go test ./...",
            "`--help`",
            "CGO_ENABLED=0",
            "GOOS=darwin GOARCH=arm64",
            "last element of the module path",
        ):
            assert rule in text, rule

    def test_the_agent_text_names_no_python_page_or_rust_tool(self) -> None:
        text = (self.TEMPLATE / "AGENTS.md").read_text()
        for word in ("pytest", "uv ", "Playwright", "npm", "cargo", "Cargo"):
            assert word not in text, word

    def test_the_agent_text_says_how_the_two_programs_are_made(self) -> None:
        text = (self.TEMPLATE / "AGENTS.md").read_text()
        assert "linux-x86_64" in text or "Linux" in text
        assert "macOS" in text or "Mac" in text


class TestTheCommandOfTheTestRun:
    @pytest.mark.parametrize(
        ("command", "test_run"),
        [
            ("go test ./...", True),
            ("go test -count=1 -run TestX ./pkg", True),
            ("cd /workspace && go test ./...", True),
            ("go build -o /build/bin/ ./...", False),
            ("go vet ./...", False),
            ("go run . --help", False),
            ("go mod tidy", False),
        ],
    )
    def test_go_test_counts_as_a_test_run(self, command: str, test_run: bool) -> None:
        assert label_command(command).test_run is test_run, command


class TestGoIsLive:
    def test_the_live_kinds(self) -> None:
        assert LIVE_KINDS == frozenset({"page", "python", "rust", "go"})

    def test_no_text_of_the_tool_says_that_go_is_not_available(self) -> None:
        text = (_ROOT / "src/personal_agent/tools/dev_job.py").read_text()
        assert "not available yet" not in text

    def test_the_gateway_gives_the_launcher_the_go_agent_profile(self) -> None:
        text = (_ROOT / "src/personal_agent/dev_agent/gateway.py").read_text()
        assert "go_agent_profile=profiles.go_agent" in text

    def test_the_start_prompt_limit_is_not_above_the_size_before_stage_4(self) -> None:
        """Criterion 1 of FRE-1968: stage 4 added nothing to the start prompt (it stayed at 62,414 or less).

        FRE-2004 raised the limit by 218 characters, from 62,402 to 62,620, for the skill of the living
        outline. FRE-2015 replaced that skill with a shorter one (168 characters). The skill adds one
        catalog line and one name in the ``read_skill`` list. That is the whole price, and stage 4
        added none of it.
        """
        from tests.personal_agent.orchestrator.test_fre1944_base_prompt_size import LIMIT_CHARS

        # 62,414 before stage 4, the 168 of the outline skill (FRE-2015), the 40 of the web_search rule (FRE-2005), and the
        # 152 of the skill show-pictures (FRE-2006). The 590 of the size option of web_search (FRE-2036).
        assert LIMIT_CHARS <= 62_414 + 168 + 40 + 152 + 590
