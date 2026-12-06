# ruff: noqa: D101, D102
"""The Docker launcher's calls (ADR-0159 D3.1–D3.4, D6, D8.4, D8.8.2; FRE-1684, FRE-1685).

A fake runner records every ``docker`` call. The live behaviour is in ``test_supervisor_live.py``.
"""

from __future__ import annotations

import asyncio
import io
import tarfile
from collections.abc import Mapping, Sequence
from uuid import uuid4

import pytest

from personal_agent.dev_agent.container_spec import agent_container_name, load_profiles
from personal_agent.dev_agent.launcher import (
    CHECK_COMMAND,
    JOB_LABEL,
    OPENCODE_COMMAND,
    PYTHON_FETCH_COMMAND,
    SCOPE_LABEL,
    BytesResult,
    CommandResult,
    DockerLauncher,
    check_container_name,
    check_volume_names,
    handoff_container_name,
    handoff_volume_name,
    parse_single_file_tar,
    python_check_command,
    python_check_container_name,
    python_fetch_container_name,
    python_volume_names,
    run_bytes,
    workspace_volume_name,
)
from personal_agent.dev_agent.publish_check import CheckSetup
from personal_agent.dev_agent.python_check import PythonCheckSetup
from personal_agent.dev_agent.toolkit import toolkit_digest
from personal_agent.exceptions import DevAgentLaunchError, DevAgentToolkitError

from .toolkit_fakes import (
    FakeDocker,
    complete_volume,
    synthetic_assets,
)

pytestmark = pytest.mark.asyncio

_TOKEN = "job-token-secret-value"
_PASSWORD = "server-password-secret-value"


def _fake() -> FakeDocker:
    """A fake Docker whose ``toolkit`` volume holds the correct synthetic toolkit."""
    fake = FakeDocker()
    fake.volumes["toolkit"] = complete_volume()
    return fake


def _launcher(fake: FakeDocker) -> DockerLauncher:
    return DockerLauncher(
        load_profiles().agent,
        network_name="seshat_dev-agent",
        toolkit_volume="toolkit",
        toolkit_assets=synthetic_assets(),
        scope="prod",
        runner=fake,
    )


class TestStart:
    async def test_the_container_is_created_from_the_spec_with_the_job_label(self) -> None:
        fake = _fake()
        job = uuid4()
        await _launcher(fake).start(job, job_token=_TOKEN, server_password=_PASSWORD)
        commands = [argv[1:3] for argv, _ in fake.calls]
        helper = fake.calls[1][0][fake.calls[1][0].index("--name") + 1]
        assert helper.startswith("seshat-dev-toolkit-")
        assert commands == [
            ["volume", "inspect"],
            ["create", "--network"],  # the helper that reads the toolkit volume
            ["cp", f"{helper}:/srv/artifact-lib/."],
            ["rm", "-f"],
            ["volume", "create"],
            ["create", "--name"],
            ["start", agent_container_name(job)],
        ]
        create, env = fake.calls[5]
        assert create[create.index("--name") + 1] == agent_container_name(job)
        assert f"{JOB_LABEL}={job}" in create
        assert f"{SCOPE_LABEL}=prod" in create
        assert f"{SCOPE_LABEL}=prod" in fake.calls[4][0]
        assert create[create.index("--network") + 1] == "seshat_dev-agent"
        assert f"{workspace_volume_name(job)}:/workspace" in create
        assert "toolkit:/srv/artifact-lib:ro" in create
        assert tuple(create[-len(OPENCODE_COMMAND) :]) == OPENCODE_COMMAND
        assert create[-len(OPENCODE_COMMAND) - 1] == "seshat-dev-agent:0.1"
        assert env is not None
        assert env["SESHAT_JOB_TOKEN"] == _TOKEN
        assert env["OPENCODE_SERVER_PASSWORD"] == _PASSWORD

    async def test_no_secret_is_on_any_command_line(self) -> None:
        fake = _fake()
        await _launcher(fake).start(uuid4(), job_token=_TOKEN, server_password=_PASSWORD)
        for argv, _ in fake.calls:
            assert not any(_TOKEN in arg or _PASSWORD in arg for arg in argv)
        create = fake.calls[5][0]
        assert "SESHAT_JOB_TOKEN" in create and "OPENCODE_SERVER_PASSWORD" in create

    async def test_a_missing_toolkit_volume_starts_nothing(self) -> None:
        fake = _fake()
        fake.fail.add("volume inspect")
        with pytest.raises(DevAgentLaunchError, match="toolkit"):
            await _launcher(fake).start(uuid4(), job_token=_TOKEN, server_password=_PASSWORD)
        assert [argv[1:3] for argv, _ in fake.calls] == [["volume", "inspect"]]

    async def test_a_failed_create_raises(self) -> None:
        fake = _fake()
        fake.fail.add("create --name")
        with pytest.raises(DevAgentLaunchError, match="docker create"):
            await _launcher(fake).start(uuid4(), job_token=_TOKEN, server_password=_PASSWORD)

    @pytest.mark.parametrize(
        ("damage", "message"),
        [
            ("change", "differs from the pin"),
            ("extra", "unexpected file"),
            ("half", "missing"),
            ("empty", "missing"),
        ],
    )
    async def test_a_wrong_toolkit_volume_starts_nothing(self, damage: str, message: str) -> None:
        fake = _fake()
        files = fake.volumes["toolkit"]
        first = sorted(files)[0]
        if damage == "change":
            files[first] += b"!"
        elif damage == "extra":
            files["planted.js"] = b"evil()"
        elif damage == "half":
            del files[sorted(files)[-1]]
        else:
            files.clear()
        with pytest.raises(DevAgentToolkitError, match=message):
            await _launcher(fake).start(uuid4(), job_token=_TOKEN, server_password=_PASSWORD)
        assert ["volume", "create"] not in [argv[1:3] for argv in fake.argvs()]
        assert not any(argv[1] == "start" for argv in fake.argvs())
        assert fake.containers == {}, "the helper container is removed"


class TestRemove:
    async def test_it_removes_by_label_and_verifies(self) -> None:
        fake = FakeDocker()
        job = uuid4()
        fake.listing = {"ps -aq": ["c1"], "volume ls": ["v1"]}
        await _launcher(fake).remove(job)
        argvs = [argv for argv, _ in fake.calls]
        assert ["docker", "rm", "-f", "c1"] in argvs
        assert ["docker", "volume", "rm", "-f", "v1"] in argvs
        listings = [argv for argv in argvs if argv[1] == "ps" or argv[1:3] == ["volume", "ls"]]
        assert len(listings) == 4
        assert all(f"label={JOB_LABEL}={job}" in argv for argv in listings)
        assert all(f"label={SCOPE_LABEL}=prod" in argv for argv in listings)

    async def test_a_remaining_container_raises(self) -> None:
        job = uuid4()

        async def sticky(
            args: Sequence[str], *, env: Mapping[str, str] | None = None
        ) -> CommandResult:
            if list(args[1:3]) == ["ps", "-aq"]:
                return CommandResult(0, "stuck", "")
            return CommandResult(0, "", "")

        launcher = DockerLauncher(
            load_profiles().agent,
            network_name="n",
            toolkit_volume="t",
            toolkit_assets=synthetic_assets(),
            scope="prod",
            runner=sticky,
        )
        with pytest.raises(DevAgentLaunchError, match="still has"):
            await launcher.remove(job)


class TestLabels:
    async def test_it_parses_job_ids_from_containers_and_volumes(self) -> None:
        a, b = uuid4(), uuid4()

        async def listing(
            args: Sequence[str], *, env: Mapping[str, str] | None = None
        ) -> CommandResult:
            if args[1] == "ps":
                return CommandResult(0, f"{a}\nnot-a-uuid\n", "")
            return CommandResult(0, f"{a}\n{b}\n", "")

        launcher = DockerLauncher(
            load_profiles().agent,
            network_name="n",
            toolkit_volume="t",
            toolkit_assets=synthetic_assets(),
            scope="prod",
            runner=listing,
        )
        assert await launcher.labelled_job_ids() == {a, b}


class TestRunCommand:
    async def test_a_cancelled_call_kills_and_reaps_its_child(self) -> None:
        """Review finding 5: a cancelled caller leaves no CLI process behind."""
        import asyncio

        import psutil  # type: ignore[import-untyped]

        from personal_agent.dev_agent.launcher import run_command

        marker = "31.4159"
        task = asyncio.create_task(run_command(["sleep", marker]))
        await asyncio.sleep(0.3)
        children = [p for p in psutil.Process().children() if p.cmdline()[-1:] == [marker]]
        assert len(children) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not children[0].is_running() or children[0].status() == psutil.STATUS_ZOMBIE
        assert not [p for p in psutil.Process().children() if p.cmdline()[-1:] == [marker]]


class FakeBytes:
    """Records every binary ``docker`` call. ``cp`` from a container returns ``tar``."""

    def __init__(self, tar: bytes = b"", start_status: int = 0) -> None:
        self.calls: list[tuple[list[str], bytes | None, float]] = []
        self.tar = tar
        self.start_status = start_status

    async def __call__(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        timeout: float = 60.0,
        max_stdout: int = 1 << 26,
    ) -> BytesResult:
        argv = list(args)
        self.calls.append((argv, stdin, timeout))
        if argv[1] == "start":
            return BytesResult(self.start_status, b"", "seeded" if self.start_status else "")
        if argv[1] == "cp" and argv[-1] == "-":
            return BytesResult(0, self.tar, "")
        return BytesResult(0, b"", "")


def _tar_of(name: str, data: bytes, kind: bytes = tarfile.REGTYPE) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo(name)
        info.type = kind
        if kind == tarfile.SYMTYPE:
            info.linkname = "/etc/passwd"
            tar.addfile(info)
        else:
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _two_files() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name in ("job.bundle", "extra"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    return buffer.getvalue()


def _full_launcher(fake: FakeDocker, raw: FakeBytes) -> DockerLauncher:
    profiles = load_profiles()
    return DockerLauncher(
        profiles.agent,
        network_name="seshat_dev-agent",
        toolkit_volume="toolkit",
        toolkit_assets=synthetic_assets(),
        scope="prod",
        handoff_profile=profiles.handoff,
        runner=fake,
        bytes_runner=raw,
    )


class TestWorkspaceCopy:
    async def test_the_clone_is_copied_in_between_create_and_start(self) -> None:
        fake, raw = _fake(), FakeBytes()
        job = uuid4()
        await _full_launcher(fake, raw).start(
            job, job_token=_TOKEN, server_password=_PASSWORD, workspace=b"TAR"
        )
        ((cp, stdin, _),) = raw.calls
        assert cp == ["docker", "cp", "-a", "-", f"{agent_container_name(job)}:/workspace"]
        assert stdin == b"TAR"
        # The copy came after the agent container's create and before its start.
        tail = [argv[1:3] for argv, _ in fake.calls[-2:]]
        assert tail == [["create", "--name"], ["start", agent_container_name(job)]]


class TestBundleWorkspace:
    async def test_the_handoff_container_has_the_profile_and_returns_the_bundle(self) -> None:
        job = uuid4()
        fake, raw = FakeDocker(), FakeBytes(tar=_tar_of("job.bundle", b"BUNDLE"))
        bundle = await _full_launcher(fake, raw).bundle_workspace(job, f"job/{job}")
        assert bundle == b"BUNDLE"
        create = next(argv for argv, _ in fake.calls if argv[1] == "create")
        assert create[create.index("--name") + 1] == handoff_container_name(job)
        assert create[create.index("--network") + 1] == "none"
        assert f"{workspace_volume_name(job)}:/workspace:ro" in create
        assert f"{handoff_volume_name(job)}:/out" in create
        assert f"{JOB_LABEL}={job}" in create and f"{SCOPE_LABEL}=prod" in create
        assert create[-2:] == ["seshat-dev-handoff:0.1", f"job/{job}"]
        start = next(c for c in raw.calls if c[0][1] == "start")
        assert start[0] == ["docker", "start", "-a", handoff_container_name(job)]
        assert start[2] == 300.0
        # Removed after, container and output volume.
        tail = [argv[1:3] for argv, _ in fake.calls[-2:]]
        assert tail == [["rm", "-f"], ["volume", "rm"]]

    async def test_a_failed_handoff_raises_and_still_cleans_up(self) -> None:
        job = uuid4()
        fake, raw = FakeDocker(), FakeBytes(start_status=3)
        with pytest.raises(DevAgentLaunchError, match="handoff run"):
            await _full_launcher(fake, raw).bundle_workspace(job, f"job/{job}")
        assert [argv[1:3] for argv, _ in fake.calls[-2:]] == [["rm", "-f"], ["volume", "rm"]]

    @pytest.mark.parametrize(
        "tar",
        [
            _tar_of("job.bundle", b"x", tarfile.SYMTYPE),
            _tar_of("other", b"x"),
            _two_files(),
            b"not a tar",
        ],
    )
    async def test_only_one_regular_bundle_file_is_accepted(self, tar: bytes) -> None:
        job = uuid4()
        with pytest.raises(DevAgentLaunchError):
            await _full_launcher(FakeDocker(), FakeBytes(tar=tar)).bundle_workspace(
                job, f"job/{job}"
            )


async def test_parse_single_file_tar_refuses_an_oversized_member() -> None:
    with pytest.raises(DevAgentLaunchError):
        parse_single_file_tar(_tar_of("job.bundle", b"x" * 11), "job.bundle", 10)


class TestRunBytes:
    async def test_stdin_and_stdout_are_binary(self) -> None:
        result = await run_bytes(["cat"], stdin=b"\x00\xffdata")
        assert (result.returncode, result.stdout) == (0, b"\x00\xffdata")

    async def test_output_past_the_cap_is_refused(self) -> None:
        result = await run_bytes(["head", "-c", "5000", "/dev/zero"], max_stdout=100)
        assert (result.returncode, result.stdout) == (125, b"")

    async def test_output_past_the_cap_kills_a_child_that_keeps_running(self) -> None:
        """Code review finding 1: the cap ends the call at once, not at the timeout."""
        import time

        script = (
            "import sys, time; sys.stdout.write('x' * 200000); sys.stdout.flush(); time.sleep(30)"
        )
        started = time.monotonic()
        result = await run_bytes(["python3", "-c", script], max_stdout=1000, timeout=20)
        assert (result.returncode, result.stdout) == (125, b"")
        assert time.monotonic() - started < 5

    async def test_a_timeout_returns_124(self) -> None:
        result = await run_bytes(["sleep", "5"], timeout=0.2)
        assert result.returncode == 124

    async def test_large_stderr_does_not_block(self) -> None:
        script = "import sys; sys.stderr.write('e' * 300000); print('done')"
        result = await run_bytes(["python3", "-c", script], timeout=10)
        assert result.stdout.strip() == b"done"
        assert len(result.stderr) == 65536


class HangingStart(FakeBytes):
    """A check run whose ``docker start -a`` never returns, until the caller is cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def __call__(self, args: Sequence[str], **kwargs: object) -> BytesResult:  # type: ignore[override]
        if list(args[1:3]) == ["start", "-a"]:
            self.started.set()
            await asyncio.Event().wait()
        return await super().__call__(args, **kwargs)  # type: ignore[arg-type]


def _check_launcher(fake: FakeDocker, raw: FakeBytes) -> DockerLauncher:
    profiles = load_profiles()
    return DockerLauncher(
        profiles.agent,
        network_name="seshat_dev-agent",
        toolkit_volume="toolkit",
        toolkit_assets=synthetic_assets(),
        scope="prod",
        check_profile=profiles.check,
        runner=fake,
        bytes_runner=raw,
    )


_SETUP = CheckSetup(image_id="sha256:" + "1" * 64, toolkit_digest="sha256:" + "2" * 64)


class TestPublishCheck:
    """The Docker calls of the publish check (ADR-0159 D7.3; FRE-1686)."""

    async def test_prepare_checks_the_toolkit_and_fills_labelled_input_volumes(self) -> None:
        fake, raw = _fake(), FakeBytes()
        job = uuid4()
        setup = await _check_launcher(fake, raw).prepare_check(job, b"INPUTS")
        assert setup.toolkit_digest == toolkit_digest(synthetic_assets())
        created = [a for a in fake.argvs() if a[1:3] == ["volume", "create"]]
        names = sorted(check_volume_names(job).values())
        assert sorted(a[-1] for a in created[-2:]) == names
        assert all(f"{SCOPE_LABEL}=prod" in a and f"{JOB_LABEL}={job}" in a for a in created[-2:])
        ((cp, stdin, _),) = raw.calls
        assert cp[1:3] == ["cp", "-"] and stdin == b"INPUTS"
        helper = [a for a in fake.argvs() if a[1] == "create"][-1]
        assert helper[helper.index("--network") + 1] == "none"
        assert fake.argvs()[-1][:3] == ["docker", "rm", "-f"], "the helper is removed"

    async def test_a_wrong_toolkit_stops_the_check_before_any_volume(self) -> None:
        fake, raw = FakeDocker(), FakeBytes()
        fake.volumes["toolkit"] = {}
        with pytest.raises(DevAgentToolkitError):
            await _check_launcher(fake, raw).prepare_check(uuid4(), b"x")
        assert not [a for a in fake.argvs() if a[1:3] == ["volume", "create"]]

    async def test_a_run_starts_from_the_image_id_with_no_network_and_is_removed(self) -> None:
        fake, raw = _fake(), FakeBytes()
        job = uuid4()
        await _check_launcher(fake, raw).run_check(job, _SETUP, "page", 90.0)
        create = [a for a in fake.argvs() if a[1] == "create"][-1]
        assert create[-4:] == [_SETUP.image_id, *CHECK_COMMAND, "page"]
        assert create[create.index("--network") + 1] == "none"
        ((start, _, timeout),) = raw.calls
        assert (
            start == ["docker", "start", "-a", check_container_name(job, "page")]
            and timeout == 90.0
        )
        assert fake.argvs()[-1] == ["docker", "rm", "-f", check_container_name(job, "page")]

    async def test_a_cancelled_run_still_removes_its_container(self) -> None:
        """Codex plan review finding 4: a fence cancel must not leave the container."""
        fake, raw = _fake(), HangingStart()
        job = uuid4()
        run = asyncio.create_task(_check_launcher(fake, raw).run_check(job, _SETUP, "tests", 200.0))
        await raw.started.wait()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert fake.argvs()[-1] == ["docker", "rm", "-f", check_container_name(job, "tests")]

    async def test_remove_check_removes_both_runs_the_helper_and_both_volumes(self) -> None:
        fake, raw = _fake(), FakeBytes()
        job = uuid4()
        await _check_launcher(fake, raw).remove_check(job)
        removed = [name for a in fake.argvs() for name in a[3:] if a[1] in ("rm", "volume")]
        for name in [check_container_name(job, "page"), check_container_name(job, "tests")]:
            assert name in removed
        assert set(check_volume_names(job).values()) <= set(removed)

    async def test_a_docker_start_error_is_not_a_page_fail(self) -> None:
        """/code-review finding 3: exit 125 from Docker raises, so the job ends check_unavailable."""
        fake, raw = _fake(), FakeBytes(start_status=125)
        job = uuid4()
        with pytest.raises(DevAgentLaunchError, match="check start failed"):
            await _check_launcher(fake, raw).run_check(job, _SETUP, "page", 90.0)
        assert fake.argvs()[-1] == ["docker", "rm", "-f", check_container_name(job, "page")]

    async def test_the_output_cap_is_the_run_result(self) -> None:
        """Exit 125 from the output cap is the run's own result: a fail of its steps."""
        fake = _fake()

        class Capped(FakeBytes):
            async def __call__(self, args: Sequence[str], **kwargs: object) -> BytesResult:  # type: ignore[override]
                if list(args[1:3]) == ["start", "-a"]:
                    return BytesResult(125, b"", "output passed 1048576 bytes")
                return await super().__call__(args, **kwargs)  # type: ignore[arg-type]

        result = await _check_launcher(fake, Capped()).run_check(uuid4(), _SETUP, "tests", 200.0)
        assert result.returncode == 125


class TestSaveWorkspace:
    """The second handoff run (ADR-0159 A2.2; FRE-1822)."""

    async def test_the_save_run_has_the_same_profile_and_the_save_command(self) -> None:
        job = uuid4()
        fake, raw = FakeDocker(), FakeBytes(tar=_tar_of("save.bundle", b"SAVE"))
        result = await _full_launcher(fake, raw).save_workspace(job, f"job/{job}")
        assert (result.bundle, result.problem) == (b"SAVE", None)
        create = next(argv for argv, _ in fake.calls if argv[1] == "create")
        assert create[create.index("--network") + 1] == "none"
        assert f"{workspace_volume_name(job)}:/workspace:ro" in create
        assert create[-3:] == ["seshat-dev-handoff:0.1", "--save", f"job/{job}"]
        copy = next(c for c in raw.calls if c[0][1] == "cp")
        assert copy[0][2] == f"{handoff_container_name(job)}:/out/save.bundle"
        assert [argv[1:3] for argv, _ in fake.calls[-2:]] == [["rm", "-f"], ["volume", "rm"]]

    async def test_the_first_bundle_is_out_before_the_save_run_creates_its_volume(self) -> None:
        job = uuid4()
        fake = FakeDocker()
        raw = FakeBytes(tar=_tar_of("job.bundle", b"B"))
        launcher = _full_launcher(fake, raw)
        assert await launcher.bundle_workspace(job, f"job/{job}") == b"B"
        raw.tar = _tar_of("save.bundle", b"S")
        await launcher.save_workspace(job, f"job/{job}")
        volume_ops = [argv[2:4] for argv in fake.argvs() if argv[1] == "volume"]
        # Each run: rm (a volume that a gateway kill left), create, rm. The first output volume is
        # gone before the second run starts.
        assert [op[0] for op in volume_ops] == ["rm", "create", "rm", "rm", "create", "rm"]

    async def test_an_old_output_volume_is_removed_before_the_run_creates_its_own(self) -> None:
        """A gateway kill leaves ``/out`` of an earlier run. Its files must not reach this run."""
        job = uuid4()
        fake = FakeDocker()
        await _full_launcher(fake, FakeBytes(tar=_tar_of("save.bundle", b"S"))).save_workspace(
            job, f"job/{job}"
        )
        volume_ops = [argv[2:] for argv in fake.argvs() if argv[1] == "volume"]
        assert volume_ops[0] == ["rm", "-f", handoff_volume_name(job)]
        assert volume_ops[1][0] == "create"

    @pytest.mark.parametrize(
        ("status", "problem"), [(10, None), (12, "save_too_large"), (3, "save_failed")]
    )
    async def test_an_exit_status_is_a_result_not_a_raise(
        self, status: int, problem: str | None
    ) -> None:
        job = uuid4()
        fake, raw = FakeDocker(), FakeBytes(start_status=status)
        result = await _full_launcher(fake, raw).save_workspace(job, f"job/{job}")
        assert (result.bundle, result.problem) == (None, problem)
        assert [argv[1:3] for argv, _ in fake.calls[-2:]] == [["rm", "-f"], ["volume", "rm"]]

    async def test_a_save_that_passes_the_wall_clock_limit_is_save_failed(self) -> None:
        job = uuid4()
        fake, raw = FakeDocker(), FakeBytes(start_status=124)
        result = await _full_launcher(fake, raw).save_workspace(job, f"job/{job}")
        assert (result.bundle, result.problem) == (None, "save_failed")

    async def test_an_oversized_save_bundle_is_save_too_large(self) -> None:
        job = uuid4()
        tar = _tar_of("save.bundle", b"x" * 11)
        launcher = _full_launcher(FakeDocker(), FakeBytes(tar=tar))
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("personal_agent.dev_agent.launcher.MAX_BUNDLE_BYTES", 10)
            result = await launcher.save_workspace(job, f"job/{job}")
        assert (result.bundle, result.problem) == (None, "save_too_large")

    async def test_a_save_without_a_file_is_save_failed(self) -> None:
        job = uuid4()
        launcher = _full_launcher(FakeDocker(), FakeBytes(tar=_tar_of("other", b"x")))
        result = await launcher.save_workspace(job, f"job/{job}")
        assert (result.bundle, result.problem) == (None, "save_failed")


class TestWorkspaceExists:
    async def test_the_volume_decides(self) -> None:
        job = uuid4()
        fake = FakeDocker()
        launcher = _full_launcher(fake, FakeBytes())
        assert await launcher.workspace_exists(job) is False
        fake.volumes[workspace_volume_name(job)] = {}
        assert await launcher.workspace_exists(job) is True

    async def test_another_docker_error_is_raised(self) -> None:
        fake = FakeDocker()
        fake.fail.add("volume inspect")
        with pytest.raises(DevAgentLaunchError, match="inspect"):
            await _full_launcher(fake, FakeBytes()).workspace_exists(uuid4())


class ImageIds(FakeDocker):
    """A fake Docker that answers ``image inspect`` with an id for each image."""

    async def __call__(  # type: ignore[override]
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> CommandResult:
        if list(args[1:3]) == ["image", "inspect"]:
            self.calls.append((list(args), env))
            return CommandResult(
                0, "sha256:" + args[-1].encode().hex().ljust(64, "0")[:64] + "\n", ""
            )
        return await super().__call__(args, env=env)


def _py_launcher(fake: FakeDocker, raw: FakeBytes) -> DockerLauncher:
    profiles = load_profiles()
    return DockerLauncher(
        profiles.agent,
        network_name="seshat_dev-agent",
        toolkit_volume="toolkit",
        toolkit_assets=synthetic_assets(),
        scope="prod",
        python_check_profile=profiles.python_check,
        fetch_profile=profiles.fetch,
        fetch_network_name="seshat_dev-fetch",
        runner=fake,
        bytes_runner=raw,
    )


_PY_SETUP = PythonCheckSetup(image_id="sha256:" + "3" * 64, fetch_image_id="sha256:" + "4" * 64)


class TestPythonCheck:
    """The Docker calls of the Python publish check (ADR-0159 A3.4, A4.2; FRE-1827)."""

    async def test_prepare_resolves_both_image_ids_and_fills_labelled_volumes(self) -> None:
        fake, raw = ImageIds(), FakeBytes()  # no toolkit volume: the Python check needs none
        job = uuid4()
        setup = await _py_launcher(fake, raw).prepare_python_check(job, b"INPUTS", b"REPO")
        profiles = load_profiles()
        inspected = [a[-1] for a in fake.argvs() if a[1:3] == ["image", "inspect"]]
        assert sorted(inspected) == sorted([profiles.fetch.image, profiles.python_check.image])
        assert setup.image_id != setup.fetch_image_id
        names = python_volume_names(job)
        created = [a for a in fake.argvs() if a[1:3] == ["volume", "create"]]
        assert sorted(a[-1] for a in created) == sorted(names.values())
        assert all(f"{SCOPE_LABEL}=prod" in a and f"{JOB_LABEL}={job}" in a for a in created)
        helper = [a for a in fake.argvs() if a[1] == "create"][-1]
        assert helper[helper.index("--network") + 1] == "none"
        copies = {c[0][-1]: c[1] for c in raw.calls if c[0][1] == "cp"}
        assert sorted(copies.values()) == [b"INPUTS", b"REPO"]
        assert sorted(copies) == [
            f"{helper[helper.index('--name') + 1]}:/input",
            f"{helper[helper.index('--name') + 1]}:/repo",
        ]
        assert fake.argvs()[-1][:3] == ["docker", "rm", "-f"], "the helper is removed"

    async def test_prepare_starts_clean_after_an_earlier_attempt(self) -> None:
        """A resumed check removes the volumes of the attempt that stopped, before it creates."""
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _py_launcher(fake, raw).prepare_python_check(job, b"I", b"R")
        argvs = fake.argvs()
        first_create = next(i for i, a in enumerate(argvs) if a[1:3] == ["volume", "create"])
        removed_before = {a[-1] for a in argvs[:first_create] if a[1:3] == ["volume", "rm"]}
        assert removed_before == set(python_volume_names(job).values())

    async def test_the_fetch_runs_on_the_fetch_network_from_its_image_id(self) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _py_launcher(fake, raw).run_python_fetch(job, _PY_SETUP, 200.0)
        create = [a for a in fake.argvs() if a[1] == "create"][-1]
        assert create[create.index("--network") + 1] == "seshat_dev-fetch"
        assert create[create.index("--name") + 1] == python_fetch_container_name(job)
        assert tuple(create[-len(PYTHON_FETCH_COMMAND) :]) == PYTHON_FETCH_COMMAND
        assert create[-len(PYTHON_FETCH_COMMAND) - 1] == _PY_SETUP.fetch_image_id
        names = python_volume_names(job)
        assert f"{names['/input']}:/input:ro" in create
        assert f"{names['/env']}:/env" in create
        assert not any(a.startswith(f"{names['/repo']}") for a in create), "no repo is mounted"
        ((start, _, timeout),) = raw.calls
        assert start == ["docker", "start", "-a", python_fetch_container_name(job)]
        assert timeout == 200.0
        assert fake.argvs()[-1] == ["docker", "rm", "-f", python_fetch_container_name(job)]

    @pytest.mark.parametrize("step", ["import", "entry_points", "repo_tests"])
    async def test_each_step_has_its_own_networkless_container_with_read_only_mounts(
        self, step: str
    ) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _py_launcher(fake, raw).run_python_step(job, _PY_SETUP, step, 40.0)  # type: ignore[arg-type]
        create = [a for a in fake.argvs() if a[1] == "create"][-1]
        assert create[create.index("--network") + 1] == "none"
        assert create[create.index("--name") + 1] == python_check_container_name(job, step)  # type: ignore[arg-type]
        assert tuple(create[-3:]) == (*python_check_command(step),)  # type: ignore[arg-type]
        assert create[-4] == _PY_SETUP.image_id
        names = python_volume_names(job)
        assert f"{names['/env']}:/env:ro" in create and f"{names['/repo']}:/repo:ro" in create
        assert fake.argvs()[-1] == ["docker", "rm", "-f", python_check_container_name(job, step)]  # type: ignore[arg-type]

    async def test_the_step_containers_have_distinct_names(self) -> None:
        job = uuid4()
        names = {
            python_check_container_name(job, s) for s in ("import", "entry_points", "repo_tests")
        }  # type: ignore[arg-type]
        assert len(names) == 3 and python_fetch_container_name(job) not in names

    async def test_a_cancelled_step_still_removes_its_container(self) -> None:
        fake, raw = ImageIds(), HangingStart()
        job = uuid4()
        run = asyncio.create_task(
            _py_launcher(fake, raw).run_python_step(job, _PY_SETUP, "repo_tests", 150.0)
        )
        await raw.started.wait()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert fake.argvs()[-1] == [
            "docker",
            "rm",
            "-f",
            python_check_container_name(job, "repo_tests"),
        ]

    async def test_a_docker_start_error_is_unavailable_not_a_failed_step(self) -> None:
        fake, raw = ImageIds(), FakeBytes(start_status=125)
        with pytest.raises(DevAgentLaunchError, match="start failed"):
            await _py_launcher(fake, raw).run_python_step(uuid4(), _PY_SETUP, "import", 40.0)
        with pytest.raises(DevAgentLaunchError, match="start failed"):
            await _py_launcher(fake, raw).run_python_fetch(uuid4(), _PY_SETUP, 200.0)

    async def test_remove_removes_every_python_check_container_and_volume(self) -> None:
        fake, raw = ImageIds(), FakeBytes()
        job = uuid4()
        await _py_launcher(fake, raw).remove_python_check(job)
        removed = [name for a in fake.argvs() for name in a[3:] if a[1] in ("rm", "volume")]
        assert python_fetch_container_name(job) in removed
        for step in ("import", "entry_points", "repo_tests"):
            assert python_check_container_name(job, step) in removed  # type: ignore[arg-type]
        assert set(python_volume_names(job).values()) <= set(removed)

    async def test_a_launcher_without_the_python_profiles_refuses(self) -> None:
        with pytest.raises(DevAgentLaunchError, match="python"):
            await _launcher(ImageIds()).prepare_python_check(uuid4(), b"", b"")
