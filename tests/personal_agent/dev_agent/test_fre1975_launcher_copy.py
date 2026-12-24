# ruff: noqa: D101, D102, D103, D107
"""The read of one file of the check volume, launcher side (ADR-0159 D8.3, status update of 2026-12-24, FRE-1975).

No Docker is needed. The real ``docker cp`` against a real volume is in
``test_fre1975_program_live.py``.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from personal_agent.dev_agent.launcher import (
    JOB_LABEL,
    SCOPE_LABEL,
    BytesResult,
    toolchain_volume_names,
)
from personal_agent.exceptions import DevAgentLaunchError

from .test_fre1965_rust_check import SETUP, _rust_launcher
from .test_launcher import FakeBytes, ImageIds

pytestmark = pytest.mark.asyncio


class Recorded(FakeBytes):
    """``docker cp`` prints what the test chose, and the call is recorded with its limits."""

    def __init__(self, result: BytesResult) -> None:
        super().__init__()
        self.result = result
        self.limits: list[int] = []

    async def __call__(self, args, *, env=None, stdin=None, timeout=60.0, max_stdout=1 << 26):  # type: ignore[no-untyped-def, override]
        if list(args)[1] == "cp":
            self.calls.append((list(args), stdin, timeout))
            self.limits.append(max_stdout)
            return self.result
        return await super().__call__(
            args, env=env, stdin=stdin, timeout=timeout, max_stdout=max_stdout
        )


async def _copy(fake: ImageIds, raw: Recorded, job, path: str = "/build/target/debug/prog"):  # type: ignore[no-untyped-def]
    return await _rust_launcher(fake, raw).copy_toolchain_file(job, "rust", SETUP, path, 1000)


class TestTheHelperContainer:
    async def test_it_is_created_never_started_with_no_network_and_a_read_only_build_volume(
        self,
    ) -> None:
        fake, raw, job = ImageIds(), Recorded(BytesResult(0, b"TAR", "")), uuid4()
        await _copy(fake, raw, job)
        creates = [a for a in fake.argvs() if a[1] == "create"]
        assert len(creates) == 1
        create = creates[0]
        assert create[create.index("--network") + 1] == "none"
        assert f"{toolchain_volume_names(job)['/build']}:/build:ro" in create
        assert create[-1] == SETUP.image_id, "created from the check image id, with no command"
        assert f"{JOB_LABEL}={job}" in create and f"{SCOPE_LABEL}=prod" in create
        # Nothing starts or runs: the repo's code and the image's code never execute here.
        assert all(a[1] not in ("start", "run", "exec") for a in fake.argvs())
        assert all(c[0][1] != "start" for c in raw.calls)

    async def test_it_copies_one_path_to_stdout_with_the_size_limit(self) -> None:
        fake, raw, job = ImageIds(), Recorded(BytesResult(0, b"TAR", "")), uuid4()
        result = await _copy(fake, raw, job)
        assert result.stdout == b"TAR"
        ((argv, _, _),) = raw.calls
        helper = [a for a in fake.argvs() if a[1] == "create"][0]
        name = helper[helper.index("--name") + 1]
        assert argv == ["docker", "cp", f"{name}:/build/target/debug/prog", "-"]
        assert raw.limits == [1000]

    async def test_the_helper_is_removed_after_the_copy_and_after_a_failure(self) -> None:
        for result in (BytesResult(0, b"T", ""), BytesResult(1, b"", "Could not find the file")):
            fake, raw, job = ImageIds(), Recorded(result), uuid4()
            await _copy(fake, raw, job)
            assert fake.argvs()[-1][1:3] == ["rm", "-f"]

    async def test_a_cancelled_copy_still_removes_the_helper(self) -> None:
        started = asyncio.Event()

        class Hang(Recorded):
            async def __call__(self, args, **kwargs):  # type: ignore[no-untyped-def, override]
                if list(args)[1] == "cp":
                    started.set()
                    await asyncio.sleep(60)
                return await super().__call__(args, **kwargs)

        fake, raw = ImageIds(), Hang(BytesResult(0, b"", ""))
        task = asyncio.create_task(_copy(fake, raw, uuid4()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert fake.argvs()[-1][1:3] == ["rm", "-f"]

    async def test_a_failed_create_is_a_launch_error(self) -> None:
        class NoCreate(ImageIds):
            async def __call__(self, args, *, env=None):  # type: ignore[no-untyped-def, override]
                if list(args)[1] == "create":
                    self.calls.append((list(args), env))
                    from personal_agent.dev_agent.launcher import CommandResult

                    return CommandResult(1, "", "no such image")
                return await super().__call__(args, env=env)

        fake, raw = NoCreate(), Recorded(BytesResult(0, b"", ""))
        with pytest.raises(DevAgentLaunchError, match="create"):
            await _copy(fake, raw, uuid4())
        assert raw.calls == []


class TestThePathRule:
    @pytest.mark.parametrize(
        "path",
        ["/etc/passwd", "/build", "build/target/prog", "/build/../etc/passwd", "/buildx/a", "/build/a/../../x"],
    )  # fmt: skip
    async def test_only_a_path_below_build_is_read(self, path: str) -> None:
        fake, raw = ImageIds(), Recorded(BytesResult(0, b"", ""))
        with pytest.raises(DevAgentLaunchError, match="below /build"):
            await _copy(fake, raw, uuid4(), path)
        assert fake.argvs() == [] and raw.calls == []

    async def test_a_kind_without_a_check_is_refused(self) -> None:
        fake, raw = ImageIds(), Recorded(BytesResult(0, b"", ""))
        with pytest.raises(DevAgentLaunchError, match="no toolchain check"):
            await _rust_launcher(fake, raw).copy_toolchain_file(
                uuid4(), "python", SETUP, "/build/x", 10
            )


class TestTheCleanup:
    async def test_remove_also_removes_the_output_helper(self) -> None:
        fake, raw, job = ImageIds(), FakeBytes(), uuid4()
        await _rust_launcher(fake, raw).remove_toolchain_check(job, "rust")
        removed = {name for a in fake.argvs() if a[1] == "rm" for name in a[3:]}
        assert f"seshat-dev-tcout-helper-{job}" in removed
