"""FRE-1419 — a helper's audit record holds the code and the output of each ``run_python`` call.

The unit tests drive :func:`build_run_python_audit` with the shapes that the tool and the
dispatch boundary produce. The worker tests run the real worker loop, the real
``dispatch_tool_call``, the real registry and the real ``run_python_executor``. Only the
sandbox and the model are scripted.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

import personal_agent.orchestrator.sub_agent as sub_agent_module
from personal_agent.captains_log.capture import SubAgentCapture
from personal_agent.orchestrator.run_python_audit import (
    FIELD_CAP_BYTES,
    build_run_python_audit,
    in_flight_run_python_audit,
)
from personal_agent.orchestrator.sub_agent import run_sub_agent
from personal_agent.orchestrator.sub_agent_types import SubAgentSpec
from personal_agent.orchestrator.worker_types import WorkerType
from personal_agent.tools.primitives.sandbox import SandboxResult
from tests._helpers.worker_run import run_worker, shared_layer, worker_layer

# A fake secret, in the shape that the redaction corpus already uses.
_SECRET = "PGPASSWORD=hunter2hunter2"
_SECRET_VALUE = "hunter2hunter2"
_CODE_MARKER = "ZQCODE1419"
_OUT_MARKER = "ZQOUT1419"


def _failure_content(code: str, message: str = "m") -> str:
    return json.dumps(
        {
            "ok": False,
            "error": {"code": code, "message": message, "retryable": False, "next_action": "n"},
        }
    )


def _ran_output(stdout: str = "", stderr: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "exit_code": 0,
        "stdout": stdout,
        "stderr": stderr,
        "scratch_files": [],
        "truncated": False,
        **extra,
    }


def _args(script: str) -> str:
    return json.dumps({"script": script})


class TestBuildAudit:
    def test_code_comes_from_the_raw_arguments_not_the_clipped_copy(self) -> None:
        script = "print(1)\n" + "# pad\n" * 1000  # longer than the ledger's 1,000-char clip
        audit = build_run_python_audit(
            _args(script), json.dumps({"ok": True}), _ran_output("1\n"), None
        )
        assert audit.code == script
        assert audit.code_truncated is False
        assert audit.code_original_bytes == len(script.encode())
        assert audit.outcome == "ran"
        assert audit.output == "1\n"

    def test_malformed_arguments_still_give_a_record(self) -> None:
        audit = build_run_python_audit(
            '{"script": "print(', _failure_content("invalid_json_arguments"), None, None
        )
        assert audit.outcome == "not_run"
        assert audit.error_code == "invalid_json_arguments"
        assert audit.code is None
        assert audit.code_original_bytes is None

    @pytest.mark.parametrize("raw", ["{}", "[]", '{"script": 5}', '"text"'])
    def test_an_absent_or_non_string_script_gives_no_code(self, raw: str) -> None:
        audit = build_run_python_audit(raw, _failure_content("missing_parameter"), None, None)
        assert audit.code is None
        assert audit.outcome == "not_run"

    def test_stderr_follows_stdout_after_a_label(self) -> None:
        audit = build_run_python_audit(_args("x"), "{}", _ran_output("out", "bad"), None)
        assert audit.output == "out\n[stderr]\nbad"
        assert audit.output_original_bytes == len(b"out") + len(b"bad")

    def test_a_non_zero_exit_is_a_call_that_ran(self) -> None:
        output = {**_ran_output("", "Traceback"), "exit_code": 1}
        audit = build_run_python_audit(_args("raise SystemExit(1)"), "{}", output, None)
        assert audit.outcome == "ran"
        assert audit.exit_code == 1

    def test_a_tool_cut_output_keeps_the_true_size_and_says_so(self) -> None:
        output = _ran_output("x" * 25_600, "", truncated=True, original_bytes=60_000)
        audit = build_run_python_audit(_args("x"), "{}", output, None)
        assert audit.output_truncated is True
        assert audit.output_original_bytes == 60_000
        assert len(audit.output or "") == 25_600

    def test_an_uncut_output_is_not_flagged(self) -> None:
        audit = build_run_python_audit(_args("x"), "{}", _ran_output("short"), None)
        assert audit.output_truncated is False
        assert audit.output_cut_for_helper is False

    def test_the_field_cap_cuts_and_flags_a_long_script(self) -> None:
        script = "a" * (FIELD_CAP_BYTES + 100)
        audit = build_run_python_audit(_args(script), "{}", _ran_output(), None)
        assert audit.code is not None
        assert len(audit.code.encode()) <= FIELD_CAP_BYTES
        assert audit.code_truncated is True
        assert audit.code_original_bytes == FIELD_CAP_BYTES + 100

    def test_the_cut_never_splits_a_multibyte_character(self) -> None:
        script = "é" * FIELD_CAP_BYTES  # two bytes each
        audit = build_run_python_audit(_args(script), "{}", _ran_output(), None)
        assert audit.code is not None
        assert len(audit.code.encode()) <= FIELD_CAP_BYTES
        assert "�" not in audit.code

    def test_a_secret_on_the_cut_boundary_does_not_survive_in_part(self) -> None:
        """The filter runs before the cut, so the cut cannot leave the head of a secret."""
        prefix = "a" * (FIELD_CAP_BYTES - 9)
        audit = build_run_python_audit(_args(prefix + _SECRET), "{}", _ran_output(), None)
        assert audit.code is not None
        assert "hunter" not in audit.code
        assert "hunt" not in audit.code

    def test_the_render_cut_is_told_apart_from_the_tools_own_cut(self) -> None:
        tool_cut_only = json.dumps({"ok": True, "truncated": True, "stdout": "x"})
        render_cut = json.dumps(
            {"ok": True, "truncated": True, "result_tokens": 17_000, "partial": "x"}
        )
        output = _ran_output("x", truncated=True, original_bytes=60_000)
        tool_only = build_run_python_audit(_args("x"), tool_cut_only, output, None)
        both = build_run_python_audit(_args("x"), render_cut, output, None)
        assert tool_only.output_cut_for_helper is False
        assert both.output_cut_for_helper is True

    @pytest.mark.parametrize(
        ("code", "outcome"),
        [
            ("timeout", "stopped"),
            ("out_of_memory", "stopped"),
            ("sandbox_unavailable", "not_run"),
            ("denied_by_user", "not_run"),
            ("permission_denied", "not_run"),
            ("not_available_to_worker", "not_run"),
            ("tool_exception", "error"),
            ("a_code_nobody_listed", "error"),
        ],
    )
    def test_the_outcome_follows_the_error_code(self, code: str, outcome: str) -> None:
        audit = build_run_python_audit(_args("x"), _failure_content(code), None, "the error text")
        assert audit.outcome == outcome
        assert audit.error_code == code
        assert audit.code == "x"
        # The tool's own text only for a failure that the tool raised. A refusal or a
        # dispatch failure never reached the tool: the helper's message is the record.
        tool_owned = code in {"timeout", "out_of_memory", "sandbox_unavailable"}
        assert audit.output == ("the error text" if tool_owned else "m")

    def test_a_failure_text_keeps_the_tool_error_size_not_the_bounded_message(self) -> None:
        text = "e" * 3_000
        audit = build_run_python_audit(
            _args("x"),
            _failure_content("sandbox_unavailable", text[:1_988] + " [truncated]"),
            None,
            text,
        )
        assert audit.output_original_bytes == 3_000

    def test_content_that_is_not_the_contract_shape_is_an_unknown_outcome(self) -> None:
        audit = build_run_python_audit(_args("x"), "not json", None, None)
        assert audit.outcome == "error"
        assert audit.code == "x"

    def test_an_in_flight_call_holds_the_code_and_no_output(self) -> None:
        audit = in_flight_run_python_audit(_args("print(7)"))
        assert audit.outcome == "interrupted"
        assert audit.code == "print(7)"
        assert audit.output is None


# --------------------------------------------------------------------------- #
# The worker loop on the real dispatch path
# --------------------------------------------------------------------------- #


def _spec(tools: tuple[str, ...] = ("run_python",)) -> SubAgentSpec:
    return SubAgentSpec(
        task="measure it",
        context=[],
        timeout_seconds=30.0,
        tools=list(tools),
        worker_type=WorkerType.GENERAL,
    )


def _sandbox(**fields: Any) -> SandboxResult:
    base: dict[str, Any] = {
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "oom": False,
        "timed_out": False,
        "scratch_files": [],
    }
    return SandboxResult(**{**base, **fields})


@contextmanager
def _real_tool(result: SandboxResult, *, docker: bool = True) -> Iterator[list[SubAgentCapture]]:
    """Real loop, dispatch and executor; scripted sandbox. Yields the written captures."""
    captured: list[SubAgentCapture] = []
    with (
        shared_layer(worker_layer()),
        patch.object(sub_agent_module, "write_sub_agent_capture", captured.append),
        patch("shutil.which", return_value="/usr/bin/docker" if docker else None),
        patch(
            "personal_agent.tools.primitives.run_python.run_in_sandbox",
            new=AsyncMock(return_value=result),
        ),
    ):
        yield captured


def _round(capture: SubAgentCapture) -> dict[str, Any]:
    runs = [r for r in capture.rounds if r["tool"] == "run_python"]
    assert len(runs) == 1, capture.rounds
    return runs[0]


class TestWorkerRecordsRunPython:
    @pytest.mark.asyncio
    async def test_a_completed_call_holds_its_code_and_output_and_is_attributed(self) -> None:
        script = f"print('{_CODE_MARKER}')"
        with _real_tool(_sandbox(stdout=f"{_OUT_MARKER}\n")) as captured:
            run = await run_worker(_spec(), [("run_python", {"script": script})])
        assert run.payload("c0")["ok"] is True
        capture = captured[0]
        # AC-2: the record names the helper itself, with no time comparison.
        assert capture.task_id == str(run.result.task_id)
        assert capture.trace_id == "t-1580"
        row = _round(capture)
        assert row["outcome"] == "ran"
        assert row["exit_code"] == 0
        assert row["code"] == script
        assert row["output"] == f"{_OUT_MARKER}\n"
        assert row["output_truncated"] is False
        assert row["code_truncated"] is False

    @pytest.mark.asyncio
    async def test_an_over_cap_output_is_marked_cut_with_the_true_size(self) -> None:
        """AC-3, on the real tool: 60,000 bytes in, a cut record out."""
        with _real_tool(_sandbox(stdout="x" * 60_000)) as captured:
            await run_worker(_spec(), [("run_python", {"script": "print('x' * 60000)"})])
        row = _round(captured[0])
        assert row["output_truncated"] is True
        assert row["output_original_bytes"] == 60_000
        assert len(row["output"].encode()) < 60_000

    @pytest.mark.asyncio
    async def test_a_result_cut_again_for_the_helper_is_flagged(self) -> None:
        """Both streams at their cap are over the 16,000-token result bound."""
        result = _sandbox(stdout="x" * 30_000, stderr="y" * 30_000)
        with _real_tool(result) as captured:
            run = await run_worker(_spec(), [("run_python", {"script": "pass"})])
        assert "partial" in run.payload("c0")  # the helper saw a cut copy
        row = _round(captured[0])
        assert row["output_cut_for_helper"] is True
        assert row["output_original_bytes"] == 60_000
        assert row["output_truncated"] is True
        # The record holds the tool's output, which is longer than the copy that the helper read.
        assert len(row["output"]) > len(run.payload("c0")["partial"])

    @pytest.mark.asyncio
    async def test_a_seeded_secret_is_absent_from_code_and_output(self) -> None:
        """AC-5."""
        script = f"import os\n{_SECRET}\nprint('{_CODE_MARKER}')"
        with _real_tool(_sandbox(stdout=f"{_SECRET}\n{_OUT_MARKER}\n")) as captured:
            await run_worker(_spec(), [("run_python", {"script": script})])
        row = _round(captured[0])
        assert _SECRET_VALUE not in json.dumps(captured[0].model_dump(mode="json"))
        assert "[REDACTED:" in row["code"]
        assert "[REDACTED:" in row["output"]
        assert _CODE_MARKER in row["code"]  # the rest of the text is kept
        assert _OUT_MARKER in row["output"]

    @pytest.mark.asyncio
    async def test_an_unavailable_sandbox_is_a_call_that_did_not_run(self) -> None:
        with _real_tool(_sandbox(), docker=False) as captured:
            await run_worker(_spec(), [("run_python", {"script": "print(1)"})])
        row = _round(captured[0])
        assert row["outcome"] == "not_run"
        assert row["error_code"] == "sandbox_unavailable"
        assert row["code"] == "print(1)"
        assert row["exit_code"] is None

    @pytest.mark.asyncio
    async def test_a_missing_script_still_writes_the_record(self) -> None:
        with _real_tool(_sandbox()) as captured:
            await run_worker(_spec(), [("run_python", {})])
        row = _round(captured[0])
        assert row["outcome"] == "not_run"
        assert row["error_code"] == "missing_parameter"
        assert row["code"] is None

    @pytest.mark.asyncio
    async def test_a_call_outside_the_grant_is_refused_and_recorded_as_not_run(self) -> None:
        with _real_tool(_sandbox()) as captured:
            await run_worker(_spec(tools=("read_skill",)), [("run_python", {"script": "x=1"})])
        row = _round(captured[0])
        assert row["outcome"] == "not_run"
        assert row["error_code"] == "not_available_to_worker"
        assert row["code"] == "x=1"

    @pytest.mark.asyncio
    async def test_other_tools_keep_the_sizes_only(self) -> None:
        with _real_tool(_sandbox()) as captured:
            await run_worker(
                _spec(tools=("run_python", "read_skill")),
                [("read_skill", {"name": "no-such-skill"})],
            )
        row = captured[0].rounds[0]
        assert row["tool"] == "read_skill"
        assert "code" not in row
        assert "output" not in row

    @pytest.mark.asyncio
    async def test_the_payload_reaches_only_the_record(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Seeded negative: the output marker is in the record and in no other sink."""
        script = f"print('{_CODE_MARKER}')"
        caplog.set_level("DEBUG")
        with _real_tool(_sandbox(stdout=f"{_OUT_MARKER}\n")) as captured:
            run = await run_worker(_spec(), [("run_python", {"script": script})])
        capture = captured[0]
        assert _OUT_MARKER in json.dumps(capture.rounds)
        assert _CODE_MARKER in json.dumps(capture.rounds)
        for marker in (_OUT_MARKER, _CODE_MARKER):
            assert marker not in run.result.summary
            assert marker not in run.result.full_output
            assert marker not in capture.injected_digest
            assert marker not in capture.full_output
        # No log event carries the output. The tool logs sizes, never stdout. The first
        # assert shows that the capture saw the run, so the second is not vacuous.
        assert "sub_agent_complete" in caplog.text
        assert _OUT_MARKER not in caplog.text


class TestKilledMidCall:
    @staticmethod
    def _client(script: str) -> AsyncMock:
        client = AsyncMock()
        client.respond = AsyncMock(
            return_value={
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c0", "name": "run_python", "arguments": json.dumps({"script": script})}
                ],
                "usage": {},
                "response_id": None,
                "raw": {},
            }
        )
        return client

    @pytest.mark.asyncio
    async def test_a_cancelled_call_writes_its_code_and_stays_out_of_the_ledger(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[SubAgentCapture] = []
        monkeypatch.setattr(sub_agent_module, "write_sub_agent_capture", captured.append)
        script = f"print('{_CODE_MARKER}')"
        with (
            shared_layer(worker_layer()),
            patch.object(
                sub_agent_module,
                "dispatch_tool_call",
                AsyncMock(side_effect=asyncio.CancelledError()),
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await run_sub_agent(spec=_spec(), llm_client=self._client(script), trace_id="t-kill")
        capture = captured[0]
        assert capture.stop_reason == "cancelled"
        row = _round(capture)
        assert row["outcome"] == "interrupted"
        assert row["code"] == script
        assert row["output"] is None
        assert row["wall_s"] is None
        assert _CODE_MARKER not in capture.full_output

    @pytest.mark.asyncio
    async def test_a_deadline_that_fires_during_the_call_writes_the_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[SubAgentCapture] = []
        monkeypatch.setattr(sub_agent_module, "write_sub_agent_capture", captured.append)

        async def _hang(**_: Any) -> dict[str, Any]:
            await asyncio.Event().wait()
            raise AssertionError("the event is never set")

        spec = SubAgentSpec(
            task="t",
            context=[],
            timeout_seconds=0.3,
            hard_deadline_seconds=0.3,
            tools=["run_python"],
            worker_type=WorkerType.GENERAL,
        )
        with (
            shared_layer(worker_layer()),
            patch.object(sub_agent_module, "dispatch_tool_call", _hang),
        ):
            await run_sub_agent(
                spec=spec, llm_client=self._client("print(7)"), trace_id="t-deadline"
            )
        row = _round(captured[0])
        assert row["outcome"] == "interrupted"
        assert row["code"] == "print(7)"


class TestTheTwoHelpersAreSeparable:
    """AC-4: the records alone tell a helper that measured from one that only claimed to."""

    @staticmethod
    def _ran_python(capture: SubAgentCapture) -> list[dict[str, Any]]:
        return [r for r in capture.rounds if r["tool"] == "run_python" and r["outcome"] == "ran"]

    @pytest.mark.asyncio
    async def test_the_claim_without_a_call_differs_from_the_real_execution(self) -> None:
        with _real_tool(_sandbox(stdout="3.55\n")) as captured:
            await run_worker(_spec(), [("run_python", {"script": "import time\nprint(3.55)"})])
            # The second helper made no tool call. Its answer text is not read below.
            await run_worker(_spec(), [])
        measured_capture, claimed_capture = captured
        assert self._ran_python(claimed_capture) == []
        assert claimed_capture.rounds == []
        assert claimed_capture.tools_used == []
        (row,) = self._ran_python(measured_capture)
        assert row["code"] == "import time\nprint(3.55)"
        assert row["output"] == "3.55\n"


# --------------------------------------------------------------------------- #
# Review round 1 (FRE-1419)
# --------------------------------------------------------------------------- #

_LONE = "\ud83d"  # a lone surrogate: valid in a JSON string, not encodable as UTF-8


def _storable(capture: SubAgentCapture) -> None:
    """The record must serialise to UTF-8 JSON, as the index write does."""
    json.dumps(capture.model_dump(mode="json"), ensure_ascii=False).encode("utf-8")


class TestInvalidUnicode:
    @pytest.mark.asyncio
    async def test_a_lone_surrogate_in_the_script_does_not_kill_the_helper(self) -> None:
        with _real_tool(_sandbox(stdout="ok\n")) as captured:
            run = await run_worker(_spec(), [("run_python", {"script": f"print('{_LONE}')"})])
        assert run.result.stop_reason == "completed"
        row = _round(captured[0])
        assert row["outcome"] == "ran"
        assert row["code"].encode("utf-8")  # cannot raise
        _storable(captured[0])

    def test_a_lone_surrogate_in_the_output_is_cleaned_and_sized(self) -> None:
        audit = build_run_python_audit(
            _args("x"), "{}", _ran_output(f"a{_LONE}b", f"c{_LONE}"), None
        )
        assert audit.output is not None
        audit.output.encode("utf-8")
        assert audit.output_original_bytes == 1 + 3 + 1 + 1 + 3  # a, lone, b, c, lone
        assert audit.outcome == "ran"

    def test_a_lone_surrogate_in_the_error_text_is_cleaned(self) -> None:
        audit = build_run_python_audit(
            _args(f"{_LONE}"), _failure_content("timeout"), None, f"tail {_LONE}"
        )
        assert audit.output is not None
        audit.output.encode("utf-8")
        assert audit.code is not None
        audit.code.encode("utf-8")

    def test_the_in_flight_builder_does_not_raise_on_a_surrogate(self) -> None:
        assert in_flight_run_python_audit(_args(_LONE)).outcome == "interrupted"

    @pytest.mark.asyncio
    async def test_a_surrogate_in_the_tool_output_reaches_a_storable_record(self) -> None:
        dispatched = {
            "tool_call_id": "c",
            "tool_name": "run_python",
            "content": json.dumps({"ok": True}),
            "success": True,
            "tool_layer_output": _ran_output(f"x{_LONE}"),
            "tool_layer_error": None,
        }
        captured: list[SubAgentCapture] = []
        with (
            shared_layer(worker_layer()),
            patch.object(sub_agent_module, "write_sub_agent_capture", captured.append),
            patch.object(
                sub_agent_module, "dispatch_tool_call", AsyncMock(return_value=dispatched)
            ),
        ):
            run = await run_worker(_spec(), [("run_python", {"script": "x"})])
        assert run.result.stop_reason == "completed"
        _storable(captured[0])


class TestBuilderFailureNeverReachesTheLoop:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["build_run_python_audit", "in_flight_run_python_audit"])
    async def test_a_raising_builder_is_logged_without_payload_and_the_round_is_kept(
        self, name: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _boom(*_: Any, **__: Any) -> Any:
            raise RuntimeError(f"boom {_CODE_MARKER}")

        monkeypatch.setattr(sub_agent_module, name, _boom)
        caplog.set_level("DEBUG")
        with _real_tool(_sandbox(stdout="ok\n")) as captured:
            run = await run_worker(_spec(), [("run_python", {"script": "print(1)"})])
        assert run.result.stop_reason == "completed"
        row = _round(captured[0])
        assert row["tool"] == "run_python"
        assert row["result_chars"] > 0
        # The completed call builds its own audit, so only that builder's failure drops it.
        assert ("code" in row) == (name == "in_flight_run_python_audit")
        assert "sub_agent_run_python_audit_failed" in caplog.text
        assert "t-1580" in caplog.text
        assert _CODE_MARKER not in caplog.text


class TestReviewRound1:
    @pytest.mark.asyncio
    async def test_a_missing_script_records_the_message_that_the_helper_saw(self) -> None:
        with _real_tool(_sandbox()) as captured:
            run = await run_worker(_spec(), [("run_python", {})])
        row = _round(captured[0])
        assert row["output"] == run.payload("c0")["error"]["message"]
        assert "script" in row["output"]

    @pytest.mark.asyncio
    async def test_a_script_that_never_started_is_not_recorded_as_ran(self) -> None:
        not_started = _sandbox(
            exit_code=1, stderr="Failed to create sandbox scratch dir: x", started=False
        )
        with _real_tool(not_started) as captured:
            await run_worker(_spec(), [("run_python", {"script": "print(1)"})])
        row = _round(captured[0])
        assert row["outcome"] == "not_run"
        assert row["error_code"] == "sandbox_unavailable"
        assert row["code"] == "print(1)"
        assert "scratch dir" in row["output"]

    @pytest.mark.asyncio
    async def test_two_streams_that_the_tool_did_not_cut_are_not_cut_by_the_record(self) -> None:
        result = _sandbox(stdout="o" * 25_600, stderr="e" * 25_600)
        with _real_tool(result) as captured:
            await run_worker(_spec(), [("run_python", {"script": "pass"})])
        row = _round(captured[0])
        assert row["output"] == "o" * 25_600 + "\n[stderr]\n" + "e" * 25_600
        assert row["output_truncated"] is False
        assert row["output_original_bytes"] == 51_200

    def test_a_marker_longer_than_the_secret_that_pushes_text_past_the_cap_says_cut(self) -> None:
        stdout = "a" * (51_200 - len(_SECRET)) + _SECRET
        audit = build_run_python_audit(_args("x"), "{}", _ran_output(stdout), None)
        assert audit.output is not None
        assert "[REDACTED:" in audit.output
        assert audit.output_truncated is True  # the end of the redacted text is missing
        assert audit.output_original_bytes == 51_200

    def test_a_marker_shorter_than_the_secret_does_not_say_cut_when_nothing_is_missing(
        self,
    ) -> None:
        script = "a" * (FIELD_CAP_BYTES - 100) + "PGPASSWORD=" + "q" * 200
        audit = build_run_python_audit(_args(script), "{}", _ran_output(), None)
        assert audit.code is not None
        assert audit.code.endswith("[REDACTED:credential_assignment]")
        assert audit.code_truncated is False
        assert audit.code_original_bytes == len(script)

    def test_text_at_the_cap_with_nothing_redacted_is_not_flagged(self) -> None:
        audit = build_run_python_audit(
            _args("a" * FIELD_CAP_BYTES), "{}", _ran_output("b" * 51_200), None
        )
        assert audit.code_truncated is False
        assert audit.output_truncated is False


class TestStoppedScriptsDoNotClaimAFullOutput:
    @pytest.mark.parametrize("code", ["timeout", "out_of_memory"])
    def test_a_stopped_call_is_cut_and_its_true_size_is_unknown(self, code: str) -> None:
        audit = build_run_python_audit(
            _args("x"), _failure_content(code), None, "Output tail: ...800 characters"
        )
        assert audit.outcome == "stopped"
        assert audit.output_truncated is True
        assert audit.output_original_bytes is None

    def test_a_failure_that_is_not_a_stop_keeps_the_size_of_its_text(self) -> None:
        audit = build_run_python_audit(
            _args("x"), _failure_content("sandbox_unavailable"), None, "no docker"
        )
        assert audit.output_truncated is False
        assert audit.output_original_bytes == len(b"no docker")

    @pytest.mark.asyncio
    async def test_a_timeout_from_the_real_sandbox_shape(self) -> None:
        """The sandbox discards all output on a timeout and returns one message."""
        timed_out = _sandbox(
            timed_out=True,
            exit_code=1,
            stderr="Execution exceeded the 5s limit and was terminated.",
        )
        with _real_tool(timed_out) as captured:
            await run_worker(_spec(), [("run_python", {"script": "while True: pass"})])
        row = _round(captured[0])
        assert row["outcome"] == "stopped"
        assert row["error_code"] == "timeout"
        assert row["code"] == "while True: pass"
        assert "did not finish within" in row["output"]
        assert row["output_truncated"] is True
        assert row["output_original_bytes"] is None

    @pytest.mark.asyncio
    async def test_an_out_of_memory_call_holds_only_the_tail_and_says_cut(self) -> None:
        oom = _sandbox(oom=True, exit_code=137, stdout="line\n" * 2_000)
        with _real_tool(oom) as captured:
            await run_worker(_spec(), [("run_python", {"script": "x = [0] * 10**10"})])
        row = _round(captured[0])
        assert row["outcome"] == "stopped"
        assert row["error_code"] == "out_of_memory"
        assert row["output_truncated"] is True
        assert row["output_original_bytes"] is None
        assert len(row["output"]) < 2_000
