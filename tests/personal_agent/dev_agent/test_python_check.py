# ruff: noqa: D101, D102, D103
"""The pure parts of the Python publish check (ADR-0159 A3.4; FRE-1827)."""

from __future__ import annotations

import io
import json
import tarfile

import pytest

from personal_agent.dev_agent.launcher import BytesResult
from personal_agent.dev_agent.publish_check import CheckStep
from personal_agent.dev_agent.python_check import (
    PYTHON_STEPS,
    RUN_SECONDS,
    PythonCheckSetup,
    PythonStepName,
    fetch_inputs_tar,
    python_check_result,
    repo_tar,
    step_from_run,
)

SETUP = PythonCheckSetup(image_id="sha256:" + "a" * 64, fetch_image_id="sha256:" + "b" * 64)


def members(data: bytes) -> dict[str, tuple[bytes, int, int]]:
    out: dict[str, tuple[bytes, int, int]] = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member in tar.getmembers():
            assert member.isfile(), member.name
            handle = tar.extractfile(member)
            assert handle is not None
            out[member.name] = (handle.read(), member.mode, member.mtime)
    return out


class TestFetchInputs:
    """A3.4: the fetch container receives only ``pyproject.toml`` and ``uv.lock``."""

    def test_the_tar_holds_exactly_the_two_files(self) -> None:
        found = members(fetch_inputs_tar(b"[project]\n", b"version = 1\n"))
        assert sorted(found) == ["pyproject.toml", "uv.lock"]
        assert found["uv.lock"][0] == b"version = 1\n"

    def test_a_missing_file_is_left_out_and_the_other_is_kept(self) -> None:
        assert sorted(members(fetch_inputs_tar(b"x", None))) == ["pyproject.toml"]
        assert sorted(members(fetch_inputs_tar(None, b"x"))) == ["uv.lock"]
        assert members(fetch_inputs_tar(None, None)) == {}

    def test_the_tar_depends_on_the_bytes_only(self) -> None:
        assert fetch_inputs_tar(b"a", b"b") == fetch_inputs_tar(b"a", b"b")

    def test_every_entry_is_a_plain_file_with_mode_0644(self) -> None:
        for _data, mode, _mtime in members(fetch_inputs_tar(b"a", b"b")).values():
            assert mode == 0o644


class TestRepoTar:
    def test_it_holds_the_files_with_their_bytes(self) -> None:
        found = members(repo_tar({"src/p/__init__.py": b"", "tests/test_a.py": b"t"}))
        assert sorted(found) == ["src/p/__init__.py", "tests/test_a.py"]
        assert found["tests/test_a.py"][0] == b"t"

    @pytest.mark.parametrize("path", ["../x", "a/../../x", "/etc/passwd", "a//b", "", "a\\b"])
    def test_a_path_outside_the_repo_is_refused(self, path: str) -> None:
        with pytest.raises(ValueError):
            repo_tar({path: b"x"})


def run(code: int, out: str = "", err: str = "") -> BytesResult:
    return BytesResult(code, out.encode(), err)


class TestStepFromRun:
    """The exit status decides the step (A3.4)."""

    def test_exit_zero_passes(self) -> None:
        step = step_from_run("import", run(0, "imported prog\n"))
        assert step == CheckStep("import", True, ("imported prog",))

    def test_exit_nonzero_fails_and_keeps_the_tail_of_the_output(self) -> None:
        out = "\n".join(f"line {i}" for i in range(100))
        step = step_from_run("repo_tests", run(1, out, "boom"))
        assert step.passed is False
        assert step.messages[-1] == "boom"
        assert len(step.messages) <= 12

    def test_a_timeout_fails_with_its_reason(self) -> None:
        step = step_from_run("fetch", run(124))
        assert step.passed is False
        assert "time limit" in step.messages[0]

    def test_output_over_the_cap_fails(self) -> None:
        step = step_from_run("entry_points", BytesResult(125, b"", "output passed 1048576 bytes"))
        assert step.passed is False

    def test_a_nul_byte_in_the_output_is_removed_from_the_messages(self) -> None:
        """Review NOTE 2b: the jsonb cast refuses a NUL byte, so no message may hold one."""
        step = step_from_run("repo_tests", BytesResult(1, b"a\x00b\nc", "d\x00e"))
        assert all("\x00" not in m for m in step.messages), step.messages
        assert "\\u0000" not in json.dumps(list(step.messages))

    def test_output_that_is_not_text_does_not_raise(self) -> None:
        step = step_from_run("import", BytesResult(1, b"\xff\xfe\x00bad", ""))
        assert step.passed is False


class TestResult:
    def _steps(self, **failed: bool) -> list[CheckStep]:
        return [CheckStep(name, not failed.get(name, False), ()) for name in PYTHON_STEPS]

    def test_all_steps_and_both_digests_pass(self) -> None:
        result = python_check_result(SETUP, self._steps())
        assert result.passed is True

    @pytest.mark.parametrize("name", PYTHON_STEPS)
    def test_one_failed_step_fails_the_result(self, name: PythonStepName) -> None:
        assert python_check_result(SETUP, self._steps(**{name: True})).passed is False

    def test_a_missing_step_fails_the_result(self) -> None:
        assert python_check_result(SETUP, self._steps()[:3]).passed is False

    def test_the_stored_result_names_the_kind_and_both_image_digests(self) -> None:
        stored = python_check_result(SETUP, self._steps()).to_json()
        assert stored["kind"] == "python"
        assert stored["passed"] is True
        assert stored["image_digest"] == SETUP.image_id
        assert stored["fetch_image_digest"] == SETUP.fetch_image_id
        assert [s["name"] for s in stored["steps"]] == list(PYTHON_STEPS)  # type: ignore[index, union-attr]

    def test_a_check_that_resolved_no_image_stores_no_digest_and_does_not_pass(self) -> None:
        result = python_check_result(None, self._steps(), problem="the repo passes a cap")
        stored = result.to_json()
        assert result.passed is False
        assert stored["image_digest"] is None and stored["fetch_image_digest"] is None
        assert "cap" in stored["steps"][0]["messages"][0]  # type: ignore[index]

    def test_the_run_limits_stay_under_the_fence_limit(self) -> None:
        from personal_agent.dev_agent.supervisor import SupervisorPolicy

        assert max(RUN_SECONDS.values()) < SupervisorPolicy().action_timeout_seconds
        # D7.3: the three steps of the check fit in its 5 minutes. The fetch has its own limit.
        steps = sum(v for k, v in RUN_SECONDS.items() if k != "fetch")
        assert steps <= 300
