"""The stored form of a turn record and a helper record is filtered (FRE-1799).

``write_capture``, ``write_sub_agent_capture`` and ``run_backfill`` store records that hold the
arguments and the full output of tool calls. Before FRE-1799 none of them passed the secret
filter that ``agent-logs-*`` has. These tests assert what the *store* holds, not what a helper
function returns: the file on disk, and the document that Elasticsearch receives through the
real ``schedule_es_index``.

Every secret-shaped value below is synthetic.
"""

from __future__ import annotations

import ast
import asyncio
import json
import pathlib
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import orjson
import pytest

from personal_agent.captains_log import capture as capture_mod
from personal_agent.captains_log.backfill import run_backfill
from personal_agent.captains_log.capture import (
    CAPTURES_INDEX_PREFIX,
    SUBAGENT_CAPTURES_INDEX_PREFIX,
    SubAgentCapture,
    TaskCapture,
    _parse_capture_file,
    stored_capture_doc,
    write_capture,
    write_sub_agent_capture,
)
from personal_agent.captains_log.turn_evidence import (
    AssembledContextRecord,
    EvidenceState,
    GroundedSpanRecord,
    GroundingRecord,
    RecallAdmissionRecord,
)
from personal_agent.telemetry.redaction import redact_mapping


def _shaped(prefix: str, body: str) -> str:
    """Assemble a secret-shaped fixture so that no source line holds a whole one."""
    return prefix + body


GITHUB_PAT = _shaped("ghp_", "0000EXAMPLE0000EXAMPLE0000EXAMPLE000")
PASSWORD = "Pl4ntedS3cretValue"
DB_PASSWORD = "n3st3dS3cretValue"
BEARER = _shaped("Zq8rT5vX", "2mK9pL4wN7")
EMAIL = "susan.example@contoso.com"
SECRETS = (GITHUB_PAT, PASSWORD, DB_PASSWORD, BEARER)


def _turn(**overrides: Any) -> TaskCapture:
    base: dict[str, Any] = {
        "trace_id": "trace-1799",
        "session_id": "session-1799",
        "timestamp": datetime(2026, 12, 3, 14, 0, 0, 123456, tzinfo=timezone.utc),
        "user_message": f"mail {EMAIL} and use PGPASSWORD={PASSWORD} for the run",
        "assistant_response": "Done.",
        "steps": [{"type": "tool", "detail": f"export TOKEN={GITHUB_PAT}"}],
        "tools_used": ["bash"],
        "tool_results": [
            {
                "tool_name": "bash",
                "success": True,
                "arguments": {
                    "command": f"PGPASSWORD={PASSWORD} psql -h db",
                    "env": {"db_password": DB_PASSWORD},
                },
                "output": f'{{"Authorization": "Bearer {BEARER}", "owner": "{EMAIL}"}}',
                "error": None,
                "latency_ms": 12.5,
            }
        ],
        "outcome": "completed",
        "user_id": UUID("12345678-1234-5678-1234-567812345678"),
        "grounding": GroundingRecord(
            mode="observe",
            spans=[
                GroundedSpanRecord(
                    text="a claim", identifier="mem-1", outcome="passed", detail="ok"
                )
            ],
        ),
        "recall_admission": RecallAdmissionRecord(
            state=EvidenceState.PRESENT, candidate_count=2, admitted_count=1
        ),
        "assembled_context": AssembledContextRecord(
            state=EvidenceState.PRESENT, message_count=3, system_prompt_chars=100
        ),
        "evidence_presence": {"grounding": EvidenceState.PRESENT},
    }
    base.update(overrides)
    return TaskCapture(**base)


def _clean_turn() -> TaskCapture:
    """A turn with no secret: every type that the stored form must leave alone."""
    return _turn(
        user_message=f"mail {EMAIL} about the invoice",
        steps=[{"type": "tool", "detail": "ls", "nested": [1, 2.5, None, True, {"k": "v"}]}],
        tool_results=[
            {
                "tool_name": "bash",
                "success": True,
                "arguments": {"command": "ls -la", "max_token": 4096, "retries": 3},
                "output": "total 0",
                "error": None,
                "latency_ms": 1.0,
            }
        ],
        metrics_summary={"cpu": 0.5, "tags": ["a", "b"]},
    )


def _helper(**overrides: Any) -> SubAgentCapture:
    base: dict[str, Any] = {
        "trace_id": "trace-1799",
        "session_id": "session-1799",
        "task_id": "sub-1",
        "timestamp": datetime(2026, 12, 3, 14, 0, 0, 123456, tzinfo=timezone.utc),
        "system_prompt_chars": 120,
        "skill_index_block_chars": 0,
        "spec_task": "run the script",
        "context_message_count": 1,
        "context_chars": 40,
        "context_messages": [{"role": "user", "chars": 40, "content_preview": "hi"}],
        "mode": "PARALLEL_INFERENCE",
        "model_role": "sub_agent",
        "tools_used": ["run_python"],
        "rounds": [{"round": 1, "tool": "run_python", "code": "print(1)", "output": "1"}],
        "full_output": f"stopped on a deadline; last call: os.environ['API_KEY'] = '{BEARER}'",
        "full_output_chars": 70,
        "injected_digest": f"digest: PGPASSWORD={PASSWORD} psql; contact {EMAIL}",
        "digest_chars": 60,
        "truncation_ratio": 0.9,
        "success": False,
        "error": "deadline",
        "duration_ms": 12.0,
    }
    base.update(overrides)
    return SubAgentCapture(**base)


def _handler() -> tuple[MagicMock, AsyncMock]:
    """A connected Elasticsearch handler whose ``index_document`` records its input."""
    es_logger = AsyncMock()
    es_logger.index_document = AsyncMock(return_value="id")
    handler = MagicMock()
    handler._connected = True
    handler.es_logger = es_logger
    return handler, es_logger.index_document


async def _drain() -> None:
    """Let the tasks that ``schedule_es_index`` created run."""
    for _ in range(3):
        await asyncio.sleep(0)


def _no_secret_in(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, "a seeded secret reached the store"


@pytest.fixture
def captures_dir(tmp_path: pathlib.Path) -> Iterator[pathlib.Path]:
    """Redirect the file store to a temporary directory (never the production tree)."""
    with patch(
        "personal_agent.captains_log.capture._get_captures_dir",
        return_value=tmp_path / "captures",
    ):
        yield tmp_path / "captures"


# --------------------------------------------------------------------------
# AC-1: a seeded secret does not reach any store
# --------------------------------------------------------------------------


def test_the_file_on_disk_holds_no_secret_and_keeps_the_email(captures_dir: pathlib.Path) -> None:
    """The file on disk holds no secret and keeps the email."""
    capture = _turn()

    path = write_capture(capture)

    text = path.read_text(encoding="utf-8")
    _no_secret_in(text)
    assert "[REDACTED:" in text
    assert EMAIL in text  # the records keep email addresses (the memory reads them)
    loaded = _parse_capture_file(path)
    assert loaded is not None, "the stored file must load again as a TaskCapture"
    assert loaded.trace_id == "trace-1799"


@pytest.mark.asyncio
async def test_the_turn_document_in_elasticsearch_holds_no_secret(
    captures_dir: pathlib.Path,
) -> None:
    """The turn document in elasticsearch holds no secret."""
    handler, index_document = _handler()

    write_capture(_turn(), es_handler=handler)
    await _drain()

    index_document.assert_awaited_once()
    assert index_document.await_args is not None
    index_name, doc = index_document.await_args.args[:2]
    assert index_name == f"{CAPTURES_INDEX_PREFIX}-2026-12"
    text = json.dumps(doc)
    _no_secret_in(text)
    assert "[REDACTED:" in text
    assert EMAIL in text
    # The tool arguments keep their normal ES form (a JSON string), only filtered.
    assert isinstance(doc["tool_results"][0]["arguments"], str)


@pytest.mark.asyncio
async def test_the_helper_document_in_elasticsearch_holds_no_secret() -> None:
    """The helper document in elasticsearch holds no secret."""
    handler, index_document = _handler()

    write_sub_agent_capture(_helper(), es_handler=handler)
    await _drain()

    index_document.assert_awaited_once()
    assert index_document.await_args is not None
    index_name, doc = index_document.await_args.args[:2]
    assert index_name == f"{SUBAGENT_CAPTURES_INDEX_PREFIX}-2026-12"
    # The two fields that a helper stopped early fills from its ledger.
    assert BEARER not in doc["full_output"]
    assert PASSWORD not in doc["injected_digest"]
    assert "[REDACTED:" in doc["full_output"]
    assert "[REDACTED:" in doc["injected_digest"]
    assert EMAIL in doc["injected_digest"]
    _no_secret_in(json.dumps(doc))


@pytest.mark.asyncio
async def test_the_helper_rounds_and_the_context_preview_hold_no_secret() -> None:
    """AC-1 for the fields that hold the code, its output and the context of a helper."""
    handler, index_document = _handler()
    record = _helper(
        context_messages=[
            {"role": "user", "chars": 60, "content_preview": f"use PGPASSWORD={PASSWORD} here"}
        ],
        rounds=[
            {
                "round": 1,
                "tool": "run_python",
                "code": f"os.environ['API_KEY'] = '{BEARER}'",
                "output": f'{{"password": "{DB_PASSWORD}", "Authorization": "Bearer {BEARER}"}}',
            }
        ],
    )

    write_sub_agent_capture(record, es_handler=handler)
    await _drain()

    index_document.assert_awaited_once()
    assert index_document.await_args is not None
    doc = index_document.await_args.args[1]
    assert "[REDACTED:" in doc["rounds"][0]["code"]
    assert "[REDACTED:" in doc["rounds"][0]["output"]
    assert "[REDACTED:" in doc["context_messages"][0]["content_preview"]
    _no_secret_in(json.dumps(doc))
    # The object in memory keeps its text.
    assert BEARER in record.rounds[0]["code"]


@pytest.mark.asyncio
async def test_the_backfill_of_an_old_file_with_a_secret_stores_it_filtered(
    tmp_path: pathlib.Path,
) -> None:
    """The backfill of an old file with a secret stores it filtered."""
    base = tmp_path / "telemetry" / "captains_log"
    day = base / "captures" / "2026-02-22"
    day.mkdir(parents=True)
    old_file = day / "trace-old.json"
    old_file.write_text(
        json.dumps(
            {
                "trace_id": "trace-old",
                "session_id": "s1",
                "timestamp": "2026-02-22T14:00:00+00:00",
                "user_message": f"run PGPASSWORD={PASSWORD} psql, mail {EMAIL}",
                "outcome": "completed",
                "user_id": None,
                "tool_results": [{"tool_name": "bash", "output": f"token {GITHUB_PAT}"}],
            }
        ),
        encoding="utf-8",
    )
    before = old_file.read_bytes()
    es_logger = AsyncMock()
    es_logger.index_document = AsyncMock(return_value="trace-old")

    with patch("personal_agent.captains_log.backfill._project_root", return_value=tmp_path):
        result = await run_backfill(es_logger)

    assert result.indexed_count == 1
    doc = es_logger.index_document.call_args.args[1]
    text = json.dumps(doc)
    _no_secret_in(text)
    assert "[REDACTED:" in text
    assert EMAIL in text
    assert old_file.read_bytes() == before, "the backfill never rewrites a stored file"


def test_a_key_named_for_a_credential_is_redacted_by_its_name(
    captures_dir: pathlib.Path,
) -> None:
    """``arguments.env.db_password`` has no secret shape; its field name is the evidence."""
    path = write_capture(_turn())

    assert DB_PASSWORD not in path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# AC-2: a record without a secret is stored byte for byte as before
# --------------------------------------------------------------------------


def test_a_clean_turn_file_is_byte_identical_to_the_old_form(captures_dir: pathlib.Path) -> None:
    """A clean turn file is byte identical to the old form."""
    capture = _clean_turn()
    old_bytes = orjson.dumps(
        capture.model_dump(), option=orjson.OPT_INDENT_2 | orjson.OPT_APPEND_NEWLINE
    )

    path = write_capture(capture)

    assert path.read_bytes() == old_bytes


def _clean_helper() -> SubAgentCapture:
    return _helper(
        full_output="found nothing",
        injected_digest="nothing",
        rounds=[{"round": 1, "n": 2.5}],
    )


@pytest.mark.parametrize("make", [_clean_turn, _clean_helper])
def test_a_clean_record_has_the_same_json_document_as_the_old_form(
    make: Callable[[], TaskCapture | SubAgentCapture],
) -> None:
    """A clean record has the same json document as the old form."""
    capture = make()
    old = capture.model_dump(mode="json")

    new = stored_capture_doc(capture, mode="json")

    assert new == old
    assert list(new) == list(old), "key order must not change"
    # The text that Elasticsearch gets is the same string, so types and order hold.
    assert json.dumps(new) == json.dumps(old)
    assert orjson.dumps(new) == orjson.dumps(old)


def test_the_filter_does_not_change_the_object_in_memory(captures_dir: pathlib.Path) -> None:
    """The filter does not change the object in memory."""
    capture = _turn()
    snapshot = capture.model_dump()

    write_capture(capture)

    assert capture.model_dump() == snapshot
    assert PASSWORD in capture.user_message  # the main model and the chat keep the text


def test_the_helper_object_in_memory_keeps_its_text() -> None:
    """The helper object in memory keeps its text."""
    capture = _helper()
    stored_capture_doc(capture, mode="json")

    assert PASSWORD in capture.injected_digest
    assert BEARER in capture.full_output


# --------------------------------------------------------------------------
# Fail closed
# --------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["grounding", "recall_admission", "assembled_context"])
def test_a_failed_evidence_field_is_stored_as_none_so_the_record_still_loads(
    captures_dir: pathlib.Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """These models have required fields: ``{}`` would make the whole record unreadable."""
    real = redact_mapping

    def failing(data: Any, **kwargs: Any) -> Any:
        if field in data:
            raise RuntimeError("filter exploded")
        return real(data, **kwargs)

    monkeypatch.setattr(capture_mod, "redact_mapping", failing)
    path = write_capture(_turn())

    stored = orjson.loads(path.read_text(encoding="utf-8"))
    assert stored[field] is None
    loaded = _parse_capture_file(path)
    assert loaded is not None, "the record must still load"
    assert getattr(loaded, field) is None


def test_a_filter_error_keeps_the_record_and_never_stores_the_raw_text(
    captures_dir: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filter error keeps the record and never stores the raw text."""
    real = redact_mapping

    def failing(data: Any, **kwargs: Any) -> Any:
        if "user_message" in data or "steps" in data:
            raise RuntimeError("filter exploded")
        return real(data, **kwargs)

    monkeypatch.setattr(capture_mod, "redact_mapping", failing)

    path = write_capture(_turn())

    text = path.read_text(encoding="utf-8")
    _no_secret_in(text)
    stored = orjson.loads(text)
    assert stored["user_message"] == "[REDACTED:error]"
    assert stored["steps"] == []
    assert stored["trace_id"] == "trace-1799", "the record is not lost"
    assert _parse_capture_file(path) is not None, "and it still loads"


# --------------------------------------------------------------------------
# AC-3: a new writer cannot go around the filter
# --------------------------------------------------------------------------

_WRITE_CALLS = {"schedule_es_index", "index_document", "index", "bulk"}
_INDEX_NAMES = {"CAPTURES_INDEX_PREFIX", "SUBAGENT_CAPTURES_INDEX_PREFIX"}


def _callee(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _bypassing_functions(source: str) -> list[str]:
    """Name each function that writes to a captures index, or dumps a capture, unfiltered."""
    offenders: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name == "stored_capture_doc":
            continue
        callees: set[str] = set()
        names_index = False
        dumps_capture = False
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call):
                name = _callee(inner)
                if name:
                    callees.add(name)
                if (
                    name == "model_dump"
                    and isinstance(inner.func, ast.Attribute)
                    and isinstance(inner.func.value, ast.Name)
                    and inner.func.value.id == "capture"
                ):
                    dumps_capture = True
            if isinstance(inner, ast.Name) and inner.id in _INDEX_NAMES:
                names_index = True
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                if inner.value.startswith("agent-captains-captures"):
                    names_index = True
        writes = bool(callees & _WRITE_CALLS)
        filtered = "stored_capture_doc" in callees
        if (writes and names_index and not filtered) or dumps_capture:
            offenders.append(f"{node.name}:{node.lineno}")
    return offenders


def test_no_capture_write_bypasses_the_filter() -> None:
    """Every writer of a turn or helper record stores ``stored_capture_doc`` (FRE-1799).

    A function fails here when it writes to a captures index without calling the filter, or
    when it dumps a ``capture`` object itself. Read-only code (the readers, the API of the
    helper records) names the prefix and does not write, so it passes.
    """
    package = pathlib.Path(capture_mod.__file__).resolve().parents[1]  # not the cwd
    files = sorted(package.rglob("*.py"))
    # The scan cannot pass by finding nothing: the writers must be in it, and must call the filter.
    for writer in ("captains_log/capture.py", "captains_log/backfill.py"):
        text = (package / writer).read_text()
        assert "stored_capture_doc(" in text, f"{writer} no longer calls the filter"
        assert (package / writer) in files
    assert len(files) > 100

    offenders: list[str] = []
    for path in files:
        offenders += [f"{path.name}:{o}" for o in _bypassing_functions(path.read_text())]

    assert not offenders, "writes of capture records that go around the filter: " + ", ".join(
        offenders
    )


def test_the_structural_test_sees_a_seeded_bypass() -> None:
    """A guard needs a seeded negative: the checker must flag a writer that skips the filter."""
    bypass = (
        "def write_it(capture, handler):\n"
        "    index = f'{CAPTURES_INDEX_PREFIX}-2026-12'\n"
        "    schedule_es_index(index, capture.model_dump(mode='json'))\n"
    )
    dump_only = "def build(capture):\n    return capture.model_dump()\n"
    filtered = (
        "def write_it(capture):\n"
        "    index = f'{CAPTURES_INDEX_PREFIX}-2026-12'\n"
        "    schedule_es_index(index, stored_capture_doc(capture, mode='json'))\n"
    )
    reader = "def read_it(es):\n    return es.search(index=f'{CAPTURES_INDEX_PREFIX}-*')\n"

    assert _bypassing_functions(bypass) == ["write_it:1"]
    assert _bypassing_functions(dump_only) == ["build:1"]
    assert _bypassing_functions(filtered) == []
    assert _bypassing_functions(reader) == []
