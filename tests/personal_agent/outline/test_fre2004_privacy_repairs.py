"""Privacy repairs of the living outline after the second opinion (FRE-2004).

Six points: the turn capture and its Elasticsearch copy hold no outline text; the outline tools refuse a
group conversation; an outline is always private; a failed write shows no entry text; no error text carries
a title; a one-line field has no line break and the Markdown export shows each text as text.

Only invented stories: a person who bakes plum bread in a place called Exampleton.
"""

# ruff: noqa: D103

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

import personal_agent.orchestrator.executor as ex
from personal_agent.captains_log.es_indexer import normalize_capture_doc_for_es
from personal_agent.governance.models import Mode
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.outline import render
from personal_agent.outline.model import OpInvalid, clean_text, parse_ops
from personal_agent.telemetry import TraceContext
from personal_agent.tools import ToolRegistry
from personal_agent.tools import outline as tool
from personal_agent.turn_message_context import (
    bind_session_visibility,
    current_session_visibility,
    reset_session_visibility,
)

TITLE = "Grandmother Zelda baked plum bread"
WORDS = "Zelda baked plum bread every Sunday in Exampleton."
USER = UUID("00000000-0000-4000-8000-0000000000a1")
SESSION = "00000000-0000-4000-8000-0000000000b1"


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> ToolRegistry:
    """A registry that holds the two outline tools, as the registry of the gateway does with the switch on."""
    reg = ToolRegistry()
    reg.register(tool.outline_read_tool, tool.outline_read_executor)
    reg.register(tool.outline_change_tool, tool.outline_change_executor)
    monkeypatch.setattr(ex, "_tool_registry", reg)
    return reg


def _ctx(
    arguments: str, name: str = "outline_change", visibility: str = "private"
) -> ExecutionContext:
    ctx = ExecutionContext(
        session_id=SESSION,
        trace_id="trace-fre2004-capture",
        user_message="Tell me about my grandmother.",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
    )
    ctx.user_id = USER
    ctx.session_visibility = visibility
    ctx.revealed_tools = {"outline_read", "outline_change"}  # the person loaded the skill
    ctx.messages = [
        {"role": "user", "content": ctx.user_message},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "tc-1", "function": {"name": name, "arguments": arguments}}],
        },
    ]
    return ctx


def _dispatch(content: str, seen: list[str | None] | None = None) -> Any:
    async def fake(
        tool_call_id, tool_name, arguments, args_hash, gate_result, loop_policy, *a, **k
    ):
        if seen is not None:
            seen.append(current_session_visibility())
        return {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "content": content,
            "success": True,
            "latency_ms": 1.0,
            "output_hash": "h",
            "gate_result": gate_result,
            "args_hash": args_hash,
            "loop_policy": loop_policy,
            "tool_layer_output": content,
            "tool_layer_error": None,
            "terminal": False,
            "terminal_reason": None,
            "terminal_next_step": None,
        }

    return fake


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: object())
    monkeypatch.setattr(ex, "_is_turn_cancelled", lambda _sid: False)
    monkeypatch.setattr(ex, "_report_turn_progress", AsyncMock())


# ── 1: the capture and its Elasticsearch copy ───────────────────────────────


@pytest.mark.asyncio
@pytest.mark.usefixtures("seams", "registry")
async def test_a_complete_outline_call_leaves_no_outline_text_in_the_capture_or_the_es_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arguments = json.dumps(
        {
            "outline": "Zelda story",
            "ops": [{"op": "add", "section": "Childhood", "title": TITLE, "text": WORDS}],
        }
    )
    result = json.dumps({"outline": "Zelda story", "lines": [f"Added: {TITLE}"], "text": WORDS})
    monkeypatch.setattr(ex, "dispatch_tool_call", _dispatch(result))
    ctx = _ctx(arguments)

    await ex.step_tool_execution(ctx, MagicMock(), AsyncMock())

    # The model still reads the whole result.
    tool_message = [m for m in ctx.messages if m.get("role") == "tool"][0]
    assert TITLE in tool_message["content"] and WORDS in tool_message["content"]

    ctx.state = TaskState.SYNTHESIS
    ctx.final_reply = "Done."
    ctx.messages.append({"role": "assistant", "content": "Done."})
    written: list[Any] = []
    session_manager = AsyncMock()
    session_manager.update_session = lambda *a, **k: None
    with (
        patch.object(ex.settings, "grounding_verification_mode", "off"),
        patch.object(ex.settings, "request_monitoring_enabled", False),
        patch("personal_agent.captains_log.capture.write_capture", side_effect=written.append),
        patch(
            "personal_agent.events.bus.get_event_bus",
            return_value=MagicMock(publish=AsyncMock()),
        ),
        patch(
            "personal_agent.orchestrator.executor._trigger_captains_log_reflection",
            new_callable=AsyncMock,
        ),
    ):
        await ex.execute_task_safe(ctx, session_manager)

    assert len(written) == 1
    capture = written[0]
    document = normalize_capture_doc_for_es(capture.model_dump(mode="json"))
    for text in (json.dumps(capture.tool_results), json.dumps(document["tool_results"])):
        assert TITLE not in text and "plum" not in text and "Zelda" not in text
        assert "Exampleton" not in text
    entry = capture.tool_results[0]
    assert entry["tool_name"] == "outline_change" and entry["success"] is True
    assert entry["output"].startswith("[private:str:")
    assert entry["arguments"]["ops"].startswith("[private:list:")
    assert entry["arguments"]["outline"].startswith("[private:str:")


@pytest.mark.usefixtures("registry")
def test_a_call_that_never_ran_leaves_no_outline_text_in_the_capture() -> None:
    ctx = _ctx("{}")
    ex._record_undispatched_invocation(
        ctx,
        tool_name="outline_change",
        arguments={"ops": [{"op": "add", "title": TITLE}], "outline": "Zelda story"},
        error="blocked",
    )
    ex._record_undispatched_invocation(
        ctx, tool_name="outline_change", arguments='{"ops": [{"title": "' + TITLE, error="bad json"
    )
    assert TITLE not in json.dumps(ctx.tool_results) and "Zelda" not in json.dumps(ctx.tool_results)
    assert ctx.tool_results[1]["arguments"].startswith("[private:str:")


def test_a_tool_without_a_private_parameter_keeps_its_capture_as_it_was(
    registry: ToolRegistry,
) -> None:
    ctx = _ctx("{}")
    ex._record_undispatched_invocation(
        ctx, tool_name="read_file", arguments={"path": "/etc/hosts"}, error="blocked"
    )
    assert ctx.tool_results[0]["arguments"] == {"path": "/etc/hosts"}


# ── 2: a group conversation ─────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.usefixtures("seams", "registry")
@pytest.mark.parametrize("visibility", ["private", "group"])
async def test_the_executor_binds_the_visibility_of_the_session_row(
    monkeypatch: pytest.MonkeyPatch, visibility: str
) -> None:
    seen: list[str | None] = []
    monkeypatch.setattr(ex, "dispatch_tool_call", _dispatch("{}", seen))
    ctx = _ctx("{}", visibility=visibility)
    await ex.step_tool_execution(ctx, MagicMock(), AsyncMock())
    assert seen == [visibility]


@pytest.fixture
def no_store(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """A store that fails the test when a refused call reaches it."""
    from personal_agent.outline import store

    boom = AsyncMock(side_effect=AssertionError("the store was reached"))
    for name in ("find_own", "list_outlines", "apply_ops", "load_entries", "create_outline"):
        monkeypatch.setattr(store, name, boom)
    return boom


@pytest.fixture
def visibility(request: pytest.FixtureRequest) -> Iterator[str | None]:
    token = bind_session_visibility(request.param)
    try:
        yield request.param
    finally:
        reset_session_visibility(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", ["group", None, "shared"], indirect=True)
@pytest.mark.usefixtures("visibility", "no_store")
async def test_both_tools_refuse_a_conversation_that_is_not_private(
    visibility: str | None,
) -> None:
    ctx = TraceContext(trace_id="a" * 32, user_id=USER, session_id=SESSION)
    ops = [{"op": "add", "section": "Childhood", "title": TITLE, "basis": "said", "reason": "r"}]
    for call in (
        tool.outline_change_executor(ctx=ctx, ops=ops, outline="Zelda story", create=True),
        tool.outline_read_executor(ctx=ctx),
    ):
        with pytest.raises(tool.OutlineToolError) as refused:
            await call
        assert refused.value.code == "outline_is_private"
        assert "The outline is private. Open a private conversation for it." in str(refused.value)


# ── 3: an outline is always private (the router, the store and the table are in the db tests) ──


def test_the_visibility_type_holds_private_only() -> None:
    from personal_agent.service.outline_router import OutlineCreate, OutlinePatch

    with pytest.raises(ValueError):
        OutlineCreate(title="Zelda story", visibility="group")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        OutlinePatch(visibility="group")  # type: ignore[arg-type]
    assert OutlineCreate(title="Zelda story").visibility == "private"


# ── 4: a failed write shows no entry text ───────────────────────────────────


def test_the_engine_hides_the_bound_parameters_of_a_failed_statement() -> None:
    from personal_agent.service import database

    assert database.engine.sync_engine.hide_parameters is True


# ── 5: no title in an error ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_wrong_or_missing_outline_name_lists_the_outlines_as_a_result_not_as_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime
    from uuid import uuid4

    from personal_agent.outline import store

    rows = [
        store.OutlineRow(uuid4(), USER, title, "private", 1, datetime.now(UTC), datetime.now(UTC))
        for title in ("Zelda story", "Garden notes")
    ]

    async def find_own(user_id: UUID, ref: str | None) -> Any:
        return None, rows

    async def list_outlines(user_id: UUID) -> list[store.OutlineSummary]:
        return [store.OutlineSummary(r, 0, 0, 0) for r in rows]

    monkeypatch.setattr(store, "find_own", find_own)
    monkeypatch.setattr(store, "list_outlines", list_outlines)
    ctx = TraceContext(trace_id="a" * 32, user_id=USER, session_id=SESSION)
    ops = [{"op": "add", "section": "Childhood", "title": "X", "basis": "said", "reason": "r"}]
    for result in (
        await tool.outline_change_executor(ctx=ctx, ops=ops),
        await tool.outline_change_executor(ctx=ctx, ops=ops, outline="No such title"),
        await tool.outline_read_executor(ctx=ctx, outline="No such title"),
        await tool.outline_read_executor(ctx=ctx),
    ):
        assert {o["title"] for o in result["outlines"]} == {"Zelda story", "Garden notes"}
        assert "Nothing was done" in result["note"] or "Several outlines" in result["note"]


# ── 6: one-line fields and the Markdown export ──────────────────────────────


@pytest.mark.parametrize("bad", ["Two\nlines", "Two\rlines", "Tab\there", "Sep here"])
def test_a_one_line_field_refuses_a_line_break(bad: str) -> None:
    with pytest.raises(OpInvalid):
        clean_text(bad, "title", 100)
    assert clean_text("Plain title", "title", 100) == "Plain title"
    assert clean_text("Line one\nline two", "text", 100, multiline=True) == "Line one\nline two"


@pytest.mark.parametrize("field", ["title", "section", "when"])
def test_the_title_the_section_and_the_date_text_of_an_operation_are_one_line(field: str) -> None:
    raw = {"op": "add", "section": "Childhood", "title": "Moved", "basis": "said", "reason": "r"}
    parsed = parse_ops([{**raw, field: "First line\n# A heading"}])
    assert isinstance(parsed[0], OpInvalid)
    ok = parse_ops([{**raw, "text": "First line\nsecond line"}])
    assert not isinstance(ok[0], OpInvalid)


def test_the_markdown_export_shows_every_text_as_text() -> None:
    from datetime import UTC, datetime

    from personal_agent.outline.model import Entry

    now = datetime(2026, 1, 1, tzinfo=UTC)
    entry = Entry(
        id=UUID("00000000-0000-4000-8000-0000000000c1"),
        outline_id=UUID("00000000-0000-4000-8000-0000000000c2"),
        n=1,
        kind="entry",
        section="Childhood",
        position=1,
        title='<img src=x onerror="alert(1)"> **bold**',
        text="First line\n# Not a heading\n- not a list\n[click](javascript:alert(1)) <script>x</script>",
        when_text="",
        when_from=None,
        when_to=None,
        people=("<b>Ada</b>",),
        places=(),
        certainty="sure",
        state="active",
        links=(),
        version=1,
        created_at=now,
        updated_at=now,
    )
    out = render.to_markdown("Zelda <story>", [entry])
    assert "<" not in out and ">" not in out
    lines = out.splitlines()
    assert [ln for ln in lines if ln.startswith("#")] == ["# Zelda &lt;story&gt;", "## Childhood"]
    assert [ln for ln in lines if ln.startswith("- ")] == [lines[4]]  # one entry, one line
    assert "\\[click\\]" in out and "\\*\\*bold\\*\\*" in out


# ── 4 again: a write that fails (needs the test Postgres) ───────────────────


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_failed_write_puts_no_entry_text_in_the_error() -> None:
    import traceback

    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from personal_agent.config import settings
    from personal_agent.service.database import AsyncSessionLocal

    assert ":5433/" in settings.database_url, "this test runs on the test stack"
    try:
        async with AsyncSessionLocal() as db, db.begin():
            # The title is longer than the CHECK allows, so the statement fails with the value bound.
            await db.execute(
                text("INSERT INTO outlines (user_id, title) VALUES (:u, :t)"),
                {"u": USER, "t": "Zelda baked plum bread " * 20},
            )
    except DBAPIError as exc:
        shown = "".join(traceback.format_exception(exc)) + str(exc) + repr(exc)
        assert "plum bread" not in shown and "Zelda" not in shown
        assert "[parameters:" not in shown
    else:
        pytest.fail("the write should have failed")
