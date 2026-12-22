# ruff: noqa: D101, D102, D103
"""The agent's shell actions as telemetry (FRE-1831 AC-2).

For each shell action of a job: a bounded, redacted label of the command and its exit code, and
the job's totals of test runs and failed test runs. A secret in a command line never reaches an
event. The OpenCode stream is the recorded 2.6.6 session with the shell command and exit swapped.
"""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
import structlog

from personal_agent.delegation.adapters.opencode import OpenCodeAdapter
from personal_agent.dev_agent.telemetry import ShellLog, ShellTotals, label_command
from personal_agent.dev_broker.relay import SECRET_HEADER
from personal_agent.telemetry.trace import TraceContext
from personal_agent.telemetry.vocabulary import validate_document

from ..delegation.test_opencode_adapter import (
    _FIXTURE,
    _MODEL,
    FakeServer,
    _package,
)

pytestmark = pytest.mark.asyncio

_RECORDED_COMMAND = "echo hi > /workspace/made.txt"


class TestTheLabel:
    @pytest.mark.parametrize(
        ("command", "label", "test_run"),
        [
            ("pytest -q tests/", "pytest", True),
            ("uv run pytest -x", "uv run", True),
            ("python -m pytest tests/test_a.py", "python -m", True),
            ("python3 -m pytest", "python3 -m", True),
            ("uv run python -m pytest", "uv run", True),
            ("cd /workspace && uv run pytest -q", "cd; uv run", True),
            ("npm test", "npm test", True),
            ("npm run test -- --watch=false", "npm run", True),
            ("make test", "make test", True),
            ("tox -e py313", "tox", True),
            ("uv run ruff check src", "uv run", False),
            ("pip install pytest", "pip install", False),
            ("grep pytest pyproject.toml", "grep", False),
            ("cat pytest.ini", "cat", False),
            ("echo pytest", "echo", False),
            ("ls -la", "ls", False),
            ("git status", "git status", False),
            ("python -c 'print(1)'", "python -c", False),
            ("./scripts/run_checks.sh --all", "other", False),
            ("/usr/bin/python3 -m pytest", "python3 -m", True),
        ],
    )
    def test_it_names_the_program_and_a_known_first_argument(
        self, command: str, label: str, test_run: bool
    ) -> None:
        result = label_command(command)
        assert (result.label, result.test_run) == (label, test_run)

    @pytest.mark.parametrize(
        ("command", "label"),
        [
            # An environment assignment before the program is dropped, with its value.
            ("API_KEY=sk-live-9f8e7d6c pytest -q", "pytest"),
            ("A=1 B=2 uv run pytest", "uv run"),
            ("env TOKEN=abc123secret pytest", "pytest"),
            # A first argument that is not a known subcommand is dropped.
            ("deploy --token=sk-live-9f8e7d6c", "other"),
            ("echo sk-live-9f8e7d6c", "echo"),
            ("curl -H 'Authorization: Bearer sk-live-9f8e7d6c' https://x.example/api", "curl"),
            ("curl --header=Authorization:sk-live-9f8e7d6c https://x.example", "curl"),
            ("export TOKEN=sk-live-9f8e7d6c && pytest", "export; pytest"),
            ("cat .env | grep KEY=sk-live-9f8e7d6c", "cat; grep"),
            ("pytest > sk-live-9f8e7d6c.log", "pytest"),
            ("git -c http.extraheader=sk-live-9f8e7d6c fetch", "git -c"),
            # A program name that does not look like a program is not recorded.
            ("sk-live-9f8e7d6c/x --flag", "other"),
            ("$(cat /workspace/key) run", "other; cat; other"),
            ("'sk live 9f8e7d6c' arg", "other"),
            # B1: the words that shlex puts where a program would stand are not programs. A heredoc
            # body, a call, a list and a subshell all put arbitrary words there.
            ("python - <<'EOF'\nc = Client(\"sk-live-9f8e7d6c\")\nEOF", "python"),
            ("cat <<EOF > out.txt\nsk-live-9f8e7d6c\nEOF", "cat"),
            ("python - <<-'EOF'\n\tx; sk-live-9f8e7d6c\nEOF", "python"),
            ("f(sk-live-9f8e7d6c)", "other; other"),
            ('f("sk-live-9f8e7d6c")', "other; other"),
            ("x; sk-live-9f8e7d6c", "other; other"),
            ("(sk-live-9f8e7d6c)", "other"),
            ("ls; (sk-live-9f8e7d6c); echo ok", "ls; other; echo"),
            ("pytest | sk-live-9f8e7d6c", "pytest; other"),
            ("sk-live-9f8e7d6c && pytest", "other; pytest"),
            ("bash -c 'sk-live-9f8e7d6c --token=x'", "other"),
            ('sh -c "cat <<EOF\nsk-live-9f8e7d6c\nEOF"', "cat"),
        ],
    )
    def test_a_secret_never_reaches_the_label(self, command: str, label: str) -> None:
        result = label_command(command)
        assert result.label == label
        assert "sk-live" not in result.label
        assert "9f8e7d6c" not in result.label

    @pytest.mark.parametrize(
        ("command", "label", "test_run", "unknown"),
        [
            # N1: wrappers. The label names the program inside, and the test run is still seen.
            ("timeout 600 pytest -q", "pytest", True, False),
            ("timeout -k 5 600 uv run pytest", "uv run", True, False),
            ("bash -c 'pytest -q tests/'", "pytest", True, False),
            ('sh -c "cd /workspace && uv run pytest"', "cd; uv run", True, False),
            ("npx playwright test", "npx", True, False),
            ("playwright test --project=chromium", "playwright test", True, False),
            ("python -m unittest discover", "python -m", True, False),
            ("uv run python -m unittest", "uv run", True, False),
            ("python3 -m pytest -x", "python3 -m", True, False),
            ("uv run pytest", "uv run", True, False),
            # N1: a test program that something follows has no exit code of its own.
            ("pytest | tail -5", "pytest; tail", True, True),
            ("pytest; echo done", "pytest; echo", True, True),
            ("pytest && echo ok", "pytest; echo", True, True),
            ("pytest || true", "pytest; true", True, True),
            ("pytest &", "pytest", True, True),
            ("bash -c 'pytest | tail'", "pytest; tail", True, True),
            ("bash -c 'pytest' | tail", "pytest; tail", True, True),
            ("uv run pytest 2>&1 | tail -20", "uv run; tail", True, True),
            # A test program that nothing follows keeps its own exit code.
            ("cd /workspace && pytest", "cd; pytest", True, False),
            ("echo go | pytest", "echo; pytest", True, False),
            ("ls | tail", "ls; tail", False, False),
        ],
    )
    def test_wrappers_and_a_following_command(
        self, command: str, label: str, test_run: bool, unknown: bool
    ) -> None:
        result = label_command(command)
        assert (result.label, result.test_run, result.test_unknown) == (label, test_run, unknown)

    def test_the_label_is_bounded(self) -> None:
        many = " ; ".join(f"prog{i} run" for i in range(50))
        assert len(label_command(many).label) <= 96
        assert len(label_command("x" * 100_000).label) <= 96

    @pytest.mark.parametrize("command", ["", "   ", "pytest 'unclosed", "\x00\x01", ";;;"])
    def test_a_command_that_does_not_parse_gives_a_safe_label(self, command: str) -> None:
        result = label_command(command)
        assert result.label in {"other", "unparsed", "pytest"}

    def test_an_unbalanced_quote_still_counts_a_pytest_run(self) -> None:
        assert label_command("pytest 'unclosed").test_run is True

    def test_only_a_known_program_is_ever_named(self) -> None:
        result = label_command("sk-live-9f8e7d6c run; sk-live-9f8e7d6c test")
        assert result.label == "other; other"


class TestTheTotals:
    async def test_it_counts_test_runs_and_failed_test_runs(self) -> None:
        job_id, trace_id = uuid4(), uuid4()
        log = ShellLog()
        with structlog.testing.capture_logs():
            await log.record(job_id, trace_id, "ls", 0)
            await log.record(job_id, trace_id, "pytest -q", 1)
            await log.record(job_id, trace_id, "uv run pytest", 0)
            await log.record(job_id, trace_id, "pytest tests/a.py", None)  # the tool itself failed
            await log.record(job_id, trace_id, "git status", 128)

        assert log.totals(job_id) == ShellTotals(actions=5, test_runs=3, test_failures=2)

    async def test_a_test_run_with_an_unknown_result_is_counted_apart_never_as_passed(self) -> None:
        job_id, trace_id = uuid4(), uuid4()
        log = ShellLog()
        with structlog.testing.capture_logs() as captured:
            await log.record(job_id, trace_id, "pytest | tail", 0)  # tail's code, not pytest's
            await log.record(job_id, trace_id, "pytest | tail", 1)
            await log.record(job_id, trace_id, "timeout 60 pytest", 124)
            await log.record(job_id, trace_id, "pytest", 0)

        assert log.totals(job_id) == ShellTotals(
            actions=4, test_runs=4, test_failures=1, test_unknown=2
        )
        events = [e for e in captured if e["event"] == "dev_job_shell_action"]
        assert [e["test_unknown"] for e in events] == [True, True, False, False]
        for event in events:
            validate_document(
                {
                    "@timestamp": "2026-12-06T12:00:00Z",
                    "event_type": event["event"],
                    **{k: v for k, v in event.items() if k not in ("event", "log_level")},
                }
            )

    async def test_a_job_with_no_action_has_no_totals_and_forget_clears_them(self) -> None:
        log = ShellLog()
        job_id = uuid4()
        assert log.totals(job_id) is None
        with structlog.testing.capture_logs():
            await log.record(job_id, uuid4(), "ls", 0)
        log.forget(job_id)
        assert log.totals(job_id) is None

    async def test_each_action_emits_one_event_that_passes_the_vocabulary(self) -> None:
        job_id, trace_id = uuid4(), uuid4()
        log = ShellLog()
        with structlog.testing.capture_logs() as captured:
            await log.record(job_id, trace_id, "uv run pytest -q", 1)

        [event] = [e for e in captured if e["event"] == "dev_job_shell_action"]
        assert event["job_id"] == str(job_id)
        assert event["trace_id"] == trace_id.hex
        assert event["command_label"] == "uv run"
        assert event["exit_code"] == 1
        assert event["test_run"] is True
        validate_document(
            {
                "@timestamp": "2026-12-06T12:00:00Z",
                "event_type": event["event"],
                **{k: v for k, v in event.items() if k not in ("event", "log_level")},
            }
        )


def _stream(
    command: str, *, exit_code: int | None, tool: str = "shell", failed: bool = False
) -> str:
    """The recorded session with its one shell action swapped for ``command``."""
    text = _FIXTURE.replace(
        json.dumps(_RECORDED_COMMAND).strip('"'), json.dumps(command).strip('"')
    ).replace('"name":"shell"', f'"name":"{tool}"')
    if failed:
        text = text.replace("session.tool.success", "session.tool.failed")
    return text.replace('"exit":0', f'"exit":{json.dumps(exit_code)}')


def _adapter(
    server: FakeServer, log: ShellLog, job_id: object, trace_id: object
) -> OpenCodeAdapter:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(server.handler),
        base_url="http://dev-broker:8701/relay/job",
        headers={SECRET_HEADER: "s3cret", "Authorization": "Basic x"},
    )

    async def progress(step: str) -> None:
        structlog.get_logger("test").info("dev_job_progress", job_id=str(job_id), step=step)

    async def on_shell(command: str, exit_code: int | None) -> None:
        await log.record(job_id, trace_id, command, exit_code)  # type: ignore[arg-type]

    return OpenCodeAdapter(
        client, model_id=_MODEL, on_progress=progress, on_shell=on_shell, poll_seconds=0.01
    )


class TestTheStream:
    async def test_a_shell_action_gives_its_label_and_exit_code(self) -> None:
        job_id, trace_id = uuid4(), uuid4()
        log = ShellLog()
        server = FakeServer([_stream("uv run pytest -q", exit_code=2)])
        with structlog.testing.capture_logs() as captured:
            outcome = await _adapter(server, log, job_id, trace_id).delegate(
                _package(), 30, TraceContext.new_trace()
            )

        assert outcome.success is True
        [event] = [e for e in captured if e["event"] == "dev_job_shell_action"]
        assert (event["command_label"], event["exit_code"], event["test_run"]) == (
            "uv run",
            2,
            True,
        )
        assert log.totals(job_id) == ShellTotals(actions=1, test_runs=1, test_failures=1)

    async def test_a_tool_that_fails_has_no_exit_code_and_counts_as_a_failed_run(self) -> None:
        job_id, trace_id = uuid4(), uuid4()
        log = ShellLog()
        server = FakeServer([_stream("pytest -q", exit_code=None, failed=True)])
        with structlog.testing.capture_logs() as captured:
            await _adapter(server, log, job_id, trace_id).delegate(
                _package(), 30, TraceContext.new_trace()
            )

        [event] = [e for e in captured if e["event"] == "dev_job_shell_action"]
        assert event["exit_code"] is None
        assert log.totals(job_id) == ShellTotals(actions=1, test_runs=1, test_failures=1)

    async def test_a_tool_that_is_not_a_shell_is_not_a_shell_action(self) -> None:
        job_id, trace_id = uuid4(), uuid4()
        log = ShellLog()
        server = FakeServer([_stream("pytest -q", exit_code=0, tool="edit")])
        with structlog.testing.capture_logs() as captured:
            await _adapter(server, log, job_id, trace_id).delegate(
                _package(), 30, TraceContext.new_trace()
            )

        assert [e for e in captured if e["event"] == "dev_job_shell_action"] == []
        assert log.totals(job_id) is None

    async def test_a_callback_that_raises_never_ends_the_run(self) -> None:
        async def boom(command: str, exit_code: int | None) -> None:
            raise RuntimeError("telemetry down")

        client = httpx.AsyncClient(
            transport=httpx.MockTransport(FakeServer([_stream("ls", exit_code=0)]).handler),
            base_url="http://dev-broker:8701/relay/job",
            headers={SECRET_HEADER: "s3cret", "Authorization": "Basic x"},
        )
        adapter = OpenCodeAdapter(client, model_id=_MODEL, on_shell=boom, poll_seconds=0.01)

        outcome = await adapter.delegate(_package(), 30, TraceContext.new_trace())

        assert outcome.success is True

    @pytest.mark.parametrize(
        "command",
        [
            "API_KEY=sk-live-9f8e7d6c pytest -q",
            "pytest --token=sk-live-9f8e7d6c",
            "curl -H 'Authorization: Bearer sk-live-9f8e7d6c' https://x.example",
            "echo sk-live-9f8e7d6c",
            "export TOKEN=sk-live-9f8e7d6c && pytest",
            "python - <<'EOF'\nc = Client(\"sk-live-9f8e7d6c\")\nEOF",
            'f("sk-live-9f8e7d6c")',
            "x; sk-live-9f8e7d6c",
            "(sk-live-9f8e7d6c)",
        ],
    )
    async def test_a_seeded_secret_in_a_command_line_never_appears_in_any_event(
        self, command: str
    ) -> None:
        job_id, trace_id = uuid4(), uuid4()
        log = ShellLog()
        server = FakeServer([_stream(command, exit_code=1)])
        with structlog.testing.capture_logs() as captured:
            await _adapter(server, log, job_id, trace_id).delegate(
                _package(), 30, TraceContext.new_trace()
            )

        shell_events = [e for e in captured if e["event"] == "dev_job_shell_action"]
        assert len(shell_events) == 1
        assert captured  # the progress events are in the same capture
        everything = json.dumps(captured, default=str)
        assert "sk-live" not in everything
        assert "9f8e7d6c" not in everything
