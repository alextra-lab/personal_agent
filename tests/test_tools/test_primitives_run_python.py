"""Unit tests for the run_python primitive tool (tools/primitives/run_python.py).

All external calls are mocked — no Docker containers or real processes are used.

FRE-261 Step 5.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools.primitives.run_python import (
    _MAX_TIMEOUT,
    _MIN_TIMEOUT,
    RunPythonError,
    run_python_executor,
)
from personal_agent.tools.primitives.sandbox import SandboxResult

_CTX = TraceContext.new_trace()

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _success_result(stdout: str = "", stderr: str = "") -> SandboxResult:
    return SandboxResult(
        exit_code=0,
        stdout=stdout,
        stderr=stderr,
        oom=False,
        timed_out=False,
        scratch_files=[],
    )


def _failure_result(
    exit_code: int = 1,
    stdout: str = "",
    stderr: str = "error",
    oom: bool = False,
    timed_out: bool = False,
) -> SandboxResult:
    return SandboxResult(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        oom=oom,
        timed_out=timed_out,
        scratch_files=[],
    )


# ---------------------------------------------------------------------------
# Pre-flight guard tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_python_no_docker() -> None:
    """When docker binary is absent, raises RunPythonError sandbox_unavailable."""
    with patch("shutil.which", return_value=None):
        with pytest.raises(RunPythonError) as exc_info:
            await run_python_executor(script="print('hello')", ctx=_CTX)

    assert exc_info.value.code == "sandbox_unavailable"
    assert "docker" in exc_info.value.message.lower()


# ---------------------------------------------------------------------------
# Happy-path tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_python_happy_path() -> None:
    """Successful execution returns exit_code 0 and stdout."""
    sandbox_result = _success_result(stdout="42\n")

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=sandbox_result),
        ),
    ):
        result = await run_python_executor(script="print(42)", ctx=_CTX)

    assert result["exit_code"] == 0
    assert result["stdout"] == "42\n"
    assert "timed_out" not in result
    assert "oom" not in result
    assert result["truncated"] is False


# ---------------------------------------------------------------------------
# Timeout clamping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_python_timeout_clamp_high() -> None:
    """timeout_seconds=9999 is clamped to MAX_TIMEOUT."""
    captured_kwargs: dict = {}

    async def capture_sandbox(**kwargs: object) -> SandboxResult:
        captured_kwargs.update(kwargs)
        return _success_result()

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=capture_sandbox,
        ),
    ):
        await run_python_executor(script="pass", timeout_seconds=9999, ctx=_CTX)

    assert captured_kwargs["timeout_seconds"] == _MAX_TIMEOUT


@pytest.mark.asyncio
async def test_run_python_timeout_clamp_low() -> None:
    """timeout_seconds=0 is clamped to MIN_TIMEOUT."""
    captured_kwargs: dict = {}

    async def capture_sandbox(**kwargs: object) -> SandboxResult:
        captured_kwargs.update(kwargs)
        return _success_result()

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=capture_sandbox,
        ),
    ):
        await run_python_executor(script="pass", timeout_seconds=0, ctx=_CTX)

    assert captured_kwargs["timeout_seconds"] == _MIN_TIMEOUT


# ---------------------------------------------------------------------------
# Timeout and OOM propagation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_python_timeout_propagated() -> None:
    """timed_out=True from sandbox is raised as RunPythonError timeout."""
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=_failure_result(timed_out=True)),
        ),
    ):
        with pytest.raises(RunPythonError) as exc_info:
            await run_python_executor(script="import time; time.sleep(999)", ctx=_CTX)

    assert exc_info.value.code == "timeout"


@pytest.mark.asyncio
async def test_run_python_passes_tool_name_to_sandbox() -> None:
    """run_in_sandbox is called with tool="run_python" for durable attribution.

    FRE-1462 AC-4 — sandbox.py is tool-agnostic, so the caller must supply it.
    """
    mock_run_in_sandbox = AsyncMock(return_value=_success_result())
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=mock_run_in_sandbox,
        ),
    ):
        await run_python_executor(script="print(1)", ctx=_CTX)

    assert mock_run_in_sandbox.call_args.kwargs["tool"] == "run_python"


@pytest.mark.asyncio
async def test_run_python_timeout_logs_terminated_event() -> None:
    """A timed-out run emits a durable, tool/turn/limit-named warning log.

    Distinct from the generic per-call info log (FRE-1462 AC-4).
    """
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=_failure_result(timed_out=True)),
        ),
        patch("personal_agent.tools.primitives.run_python.log") as mock_log,
    ):
        with pytest.raises(RunPythonError):
            await run_python_executor(
                script="import time; time.sleep(999)", timeout_seconds=42, ctx=_CTX
            )

    terminated_calls = [
        call for call in mock_log.warning.call_args_list if call.args[0] == "run_python_terminated"
    ]
    assert len(terminated_calls) == 1
    kwargs = terminated_calls[0].kwargs
    assert kwargs["tool"] == "run_python"
    assert kwargs["timeout_seconds"] == 42
    assert kwargs["trace_id"] == _CTX.trace_id


@pytest.mark.asyncio
async def test_run_python_no_terminated_log_on_success() -> None:
    """A normal completion does not emit the terminated-event log.

    Seeded negative for AC-4 — the record must be specific to an actual
    bound firing.
    """
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=_success_result(stdout="ok")),
        ),
        patch("personal_agent.tools.primitives.run_python.log") as mock_log,
    ):
        await run_python_executor(script="print('ok')", ctx=_CTX)

    terminated_calls = [
        call for call in mock_log.warning.call_args_list if call.args[0] == "run_python_terminated"
    ]
    assert terminated_calls == []


@pytest.mark.asyncio
async def test_run_python_oom_propagated() -> None:
    """oom=True from sandbox is raised as RunPythonError out_of_memory."""
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=_failure_result(exit_code=137, oom=True)),
        ),
    ):
        with pytest.raises(RunPythonError) as exc_info:
            await run_python_executor(script="x = bytearray(2**30)", ctx=_CTX)

    assert exc_info.value.code == "out_of_memory"


# ---------------------------------------------------------------------------
# Output truncation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_python_output_truncation() -> None:
    """Output exceeding 50 KiB is truncated and truncated=True is set."""
    big_stdout = "x" * 60_000  # > 50 KiB

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=_success_result(stdout=big_stdout)),
        ),
    ):
        result = await run_python_executor(script="print('x' * 60000)", ctx=_CTX)

    assert result["truncated"] is True
    # stdout should be capped at ~25 KiB
    assert len(result["stdout"].encode("utf-8")) <= 25_601
    # FRE-1419: a cut output carries the true size, so the audit record can state it.
    assert result["original_bytes"] == 60_000


@pytest.mark.asyncio
async def test_run_python_uncut_output_carries_no_size_field() -> None:
    """The model sees one extra field only on a cut output."""
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=_success_result(stdout="ok")),
        ),
    ):
        result = await run_python_executor(script="print('ok')", ctx=_CTX)

    assert "original_bytes" not in result
    assert set(result) == {"exit_code", "stdout", "stderr", "scratch_files", "truncated"}


# ---------------------------------------------------------------------------
# Scratch files propagation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_python_scratch_files_propagated(tmp_path: Path) -> None:
    """scratch_files from sandbox result are returned in executor result."""
    fake_files = ["/tmp/agent_sandbox/test_trace/output.txt"]
    sandbox_result = SandboxResult(
        exit_code=0,
        stdout="done\n",
        stderr="",
        oom=False,
        timed_out=False,
        scratch_files=fake_files,
    )

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=sandbox_result),
        ),
    ):
        result = await run_python_executor(
            script="open('/sandbox/output.txt','w').write('x')", ctx=_CTX
        )

    assert result["scratch_files"] == fake_files


# ---------------------------------------------------------------------------
# Network flag forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_python_network_flag_forwarded() -> None:
    """network=True is forwarded to run_in_sandbox."""
    captured_kwargs: dict = {}

    async def capture_sandbox(**kwargs: object) -> SandboxResult:
        captured_kwargs.update(kwargs)
        return _success_result()

    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=capture_sandbox,
        ),
    ):
        await run_python_executor(script="pass", network=True, ctx=_CTX)

    assert captured_kwargs["network"] is True


# ---------------------------------------------------------------------------
# Integration test (skipped in unit mode)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_run_python_integration() -> None:
    """Actually spawn a Docker container to run a trivial script.

    Requires:
    - PERSONAL_AGENT_INTEGRATION=1
    - docker info succeeds
    - seshat-sandbox-python:0.1 image built (make sandbox-build)
    """
    import os
    import subprocess

    if os.environ.get("PERSONAL_AGENT_INTEGRATION") != "1":
        pytest.skip("PERSONAL_AGENT_INTEGRATION=1 not set")

    try:
        subprocess.run(
            ["docker", "info"],
            check=True,
            capture_output=True,
            timeout=10,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        pytest.skip("docker info failed — Docker not available or not running")

    result = await run_python_executor(script="print(6 * 7)", ctx=_CTX)

    assert result["exit_code"] == 0
    assert "42" in result["stdout"]


@pytest.mark.asyncio
async def test_run_python_raises_sandbox_unavailable_when_the_container_did_not_start() -> None:
    """FRE-1419: exit 1 from a failed mount is not the script's own exit 1."""
    not_started = SandboxResult(
        exit_code=1,
        stdout="",
        stderr="Cannot mount the sandbox scratch dir: bad path",
        oom=False,
        timed_out=False,
        started=False,
    )
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=not_started),
        ),
        pytest.raises(RunPythonError) as caught,
    ):
        await run_python_executor(script="print(1)", ctx=_CTX)

    assert caught.value.code == "sandbox_unavailable"
    assert "Cannot mount the sandbox scratch dir" in caught.value.message


@pytest.mark.asyncio
async def test_run_python_a_script_exit_1_is_still_a_normal_result() -> None:
    started = _failure_result(exit_code=1, stderr="Traceback")
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=started),
        ),
    ):
        result = await run_python_executor(script="raise SystemExit(1)", ctx=_CTX)
    assert result["exit_code"] == 1
@pytest.mark.asyncio
async def test_run_python_not_started_says_a_network_call_can_be_tried_without_it() -> None:
    """FRE-1419: with network=true the cause can be the network alone."""
    not_started = SandboxResult(
        exit_code=125,
        stdout="",
        stderr="docker: network x not found. Run 'docker run --help'",
        oom=False,
        timed_out=False,
        started=False,
    )
    with (
        patch("shutil.which", return_value="/usr/bin/docker"),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=not_started),
        ),
        pytest.raises(RunPythonError) as caught,
    ):
        await run_python_executor(script="print(1)", network=True, ctx=_CTX)

    assert "network=true" in caught.value.next_action
    assert "without" in caught.value.next_action
