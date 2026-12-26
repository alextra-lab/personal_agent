"""FRE-2004: the two tools, with the rules and a store in memory (no database). Invented data only.

The store functions that the tools call are replaced by a small in-memory copy that runs the real rules
(``personal_agent.outline.engine``). The Postgres behaviour is in ``test_fre2004_outline_db.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from personal_agent.outline import store
from personal_agent.outline.engine import OutlineState, Refused, apply_op
from personal_agent.outline.model import Entry, Op, OpInvalid, parse_ops
from personal_agent.telemetry import TraceContext
from personal_agent.tools import outline as tool
from personal_agent.tools.contract import ToolError
from personal_agent.tools.private_arguments import mask_arguments, private_names
from personal_agent.tools.schema_validator import validate_tool_arguments
from personal_agent.tools.types import RESULT_TOKEN_CEILING
from personal_agent.turn_message_context import bind_turn_message, reset_turn_message

SECRET = "Grandmother Zelda baked plum bread in Exampleton"


class _Memory:
    """One user's outlines, in memory."""

    def __init__(self) -> None:
        self.rows: dict[UUID, store.OutlineRow] = {}
        self.states: dict[UUID, OutlineState] = {}
        self.calls: list[str] = []

    def make(self, user_id: UUID, title: str) -> store.OutlineRow:
        from datetime import UTC, datetime

        row = store.OutlineRow(
            id=uuid4(),
            user_id=user_id,
            title=title,
            visibility="private",
            next_num=1,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        self.rows[row.id] = row
        self.states[row.id] = OutlineState(row.id, [], 1)
        return row


@pytest.fixture
def memory(monkeypatch: pytest.MonkeyPatch) -> _Memory:
    mem = _Memory()

    async def find_own(user_id: UUID, ref: str | None) -> Any:
        own = [r for r in mem.rows.values() if r.user_id == user_id]
        if ref is None:
            return (own[0] if len(own) == 1 else None), own
        for row in own:
            if row.title.lower() == ref.lower() or str(row.id) == ref:
                return row, own
        return None, own

    async def create_outline(user_id: UUID, title: str, visibility: str = "private") -> Any:
        return mem.make(user_id, title)

    async def load_entries(user_id: UUID, outline_id: UUID) -> list[Entry] | None:
        row = mem.rows.get(outline_id)
        if row is None or row.user_id != user_id:
            return None
        return sorted(mem.states[outline_id].entries.values(), key=lambda e: e.n)

    async def apply_ops(
        user_id: UUID,
        outline_id: UUID,
        parsed: Sequence[Op | OpInvalid],
        *,
        author: str,
        session_id: UUID | None,
        trace_id: str | None,
        turn_text: str | None = None,
    ) -> store.CallResult | None:
        row = mem.rows.get(outline_id)
        if row is None or row.user_id != user_id:
            return None
        mem.states[outline_id].turn_text = turn_text
        results: list[store.OpResult] = []
        for index, item in enumerate(parsed):
            if isinstance(item, OpInvalid):
                results.append(store.OpResult(index, "", code="invalid", message=str(item)))
                continue
            try:
                applied = apply_op(mem.states[outline_id], item, author)  # type: ignore[arg-type]
                results.append(store.OpResult(index, item.name, applied=applied))
            except Refused as refusal:
                results.append(
                    store.OpResult(
                        index,
                        item.name,
                        code=refusal.code,
                        message=refusal.message,
                        current=refusal.current,
                    )
                )
        return store.CallResult(row, tuple(results))

    async def search_entries(
        user_id: UUID, outline_id: UUID, words: Sequence[str], *, include_retired: bool, limit: int
    ) -> list[Entry] | None:
        entries = await load_entries(user_id, outline_id)
        assert entries is not None
        found = []
        for e in entries:
            blob = " ".join([e.title, e.text, e.when_text, *e.people, *e.places]).lower()
            if all(w.lower() in blob for w in words) and (include_retired or e.state == "active"):
                found.append(e)
        return found[:limit]

    async def list_outlines(user_id: UUID) -> list[store.OutlineSummary]:
        return [store.OutlineSummary(r, 0, 0, 0) for r in mem.rows.values() if r.user_id == user_id]

    for name, fn in (
        ("find_own", find_own),
        ("create_outline", create_outline),
        ("load_entries", load_entries),
        ("apply_ops", apply_ops),
        ("search_entries", search_entries),
        ("list_outlines", list_outlines),
    ):
        monkeypatch.setattr(store, name, fn)
    return mem


@pytest.fixture
def ctx() -> TraceContext:
    return TraceContext(trace_id="a" * 32, user_id=uuid4(), session_id=str(uuid4()))


async def _change(ctx: TraceContext, ops: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    return await tool.outline_change_executor(ctx=ctx, ops=ops, **kw)


def _add(title: str, **more: Any) -> dict[str, Any]:
    return {
        "op": "add",
        "section": "Childhood",
        "title": title,
        "basis": "said",
        "reason": "said",
        **more,
    }


# ── the definitions ─────────────────────────────────────────────────────────


def test_both_tools_are_skill_provided_so_they_are_not_in_the_first_prompt() -> None:
    assert tool.outline_read_tool.skill_provided and tool.outline_change_tool.skill_provided
    assert tool.outline_change_tool.result_retention == "turn"
    assert tool.outline_read_tool.result_retention == "turn"


def test_the_words_of_the_person_are_private_arguments() -> None:
    assert private_names(tool.outline_change_tool) == {"ops", "outline"}
    assert private_names(tool.outline_read_tool) == {"outline", "section", "search"}
    masked = mask_arguments({"ops": [{"title": SECRET}], "create": True}, {"ops"})
    assert SECRET not in json.dumps(masked) and masked["create"] is True
    assert masked["ops"].startswith("[private:list:")


def test_the_description_of_each_tool_names_what_it_is_not_for() -> None:
    for definition in (tool.outline_read_tool, tool.outline_change_tool):
        assert "Not for" in definition.description


def test_the_example_of_the_change_tool_passes_its_own_schema() -> None:
    errors = validate_tool_arguments(
        tool.outline_change_tool,
        {
            "ops": [
                {
                    "op": "add",
                    "section": "Childhood",
                    "title": "Moved to Exampleton",
                    "when": "about 1987",
                    "from": "1987",
                    "to": "1987",
                    "basis": "said",
                    "reason": "the person said it",
                }
            ]
        },
    )
    assert errors == []
    assert validate_tool_arguments(tool.outline_change_tool, {"ops": []}) != []
    # A bad operation passes the outer check and is refused alone, by parse_ops (FRE-2004).
    assert (
        validate_tool_arguments(tool.outline_change_tool, {"ops": [{"op": "fly", "reason": "r"}]})
        == []
    )
    assert isinstance(parse_ops([{"op": "fly", "reason": "r"}])[0], OpInvalid)
    assert validate_tool_arguments(tool.outline_change_tool, {"ops": "x"}) != []
    assert validate_tool_arguments(tool.outline_read_tool, {"kind": "entry"}) != []
    assert validate_tool_arguments(tool.outline_read_tool, {"ids": [1, 2], "page": 2}) == []


# ── outline_change ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_without_an_outline_the_tool_says_how_to_start_one(
    memory: _Memory, ctx: TraceContext
) -> None:
    with pytest.raises(ToolError) as refused:
        await _change(ctx, [_add("First")])
    assert refused.value.code == "no_outline" and "create=true" in refused.value.next_action
    done = await _change(ctx, [_add("First")], outline="My life", create=True)
    assert done["created"] is True and done["applied"] == 1 and done["outline"] == "My life"


@pytest.mark.asyncio
async def test_the_result_gives_numbers_versions_and_one_line_for_each_change(
    memory: _Memory, ctx: TraceContext
) -> None:
    first = await _change(
        ctx, [_add("Moved to Exampleton", when="about 1987")], outline="Life", create=True
    )
    item = first["results"][0]
    assert (item["ok"], item["n"], item["v"]) == (True, 1, 1)
    assert first["lines"] == [item["line"]] and "Moved to Exampleton" in item["line"]
    said = "No, we moved to Exampleton in the summer of 1988, not in 1987."
    token = bind_turn_message(said)
    try:
        second = await _change(
            ctx,
            [
                {
                    "op": "correct",
                    "n": 1,
                    "v": 1,
                    "basis": "said",
                    "when": "summer 1988",
                    "reason": "fix",
                    "quote": said,
                }
            ],
        )
    finally:
        reset_turn_message(token)
    assert second["results"][0]["v"] == 2 and second["results"][0]["changed"] == [
        "when",
        "from",
        "to",
    ]


@pytest.mark.asyncio
async def test_the_tool_checks_the_quote_against_the_message_of_the_turn(
    memory: _Memory, ctx: TraceContext
) -> None:
    await _change(
        ctx, [_add("Moved to Exampleton", when="about 1987")], outline="Life", create=True
    )
    fix = {
        "op": "correct",
        "n": 1,
        "v": 1,
        "basis": "said",
        "when": "summer 1988",
        "reason": "fix",
        "quote": "No, we moved to Exampleton in the summer of 1988, not in 1987.",
    }
    # No message is bound (a page, a job): the quote cannot be checked, so the change is refused.
    refused = await _change(ctx, [fix])
    assert refused["results"][0]["code"] == "not_a_correction"
    token = bind_turn_message("We moved to Exampleton in 1988 and liked it.")
    try:
        other = await _change(ctx, [fix])
    finally:
        reset_turn_message(token)
    assert other["results"][0]["code"] == "not_a_correction", "the quote is not in this message"
    assert "'quote'" in str(tool.outline_change_tool.parameters)


@pytest.mark.asyncio
async def test_a_stale_version_is_refused_with_the_current_entry(
    memory: _Memory, ctx: TraceContext
) -> None:
    await _change(ctx, [_add("Left school")], outline="Life", create=True)
    await _change(
        ctx,
        [{"op": "correct", "n": 1, "v": 1, "basis": "said", "text": "At sixteen.", "reason": "r"}],
    )
    stale = await _change(
        ctx, [{"op": "correct", "n": 1, "v": 1, "basis": "said", "text": "Other.", "reason": "r"}]
    )
    result = stale["results"][0]
    assert stale["applied"] == 0 and stale["refused"] == 1
    assert result["ok"] is False and result["code"] == "stale_version"
    assert result["current"]["v"] == 2 and result["current"]["text"] == "At sixteen."


@pytest.mark.asyncio
async def test_a_refused_operation_does_not_stop_the_others(
    memory: _Memory, ctx: TraceContext
) -> None:
    out = await _change(
        ctx,
        [_add("A"), {"op": "retire", "n": 77, "v": 1, "basis": "said", "reason": "r"}, _add("B")],
        outline="Life",
        create=True,
    )
    assert [r["ok"] for r in out["results"]] == [True, False, True]
    assert out["applied"] == 2 and out["refused"] == 1


@pytest.mark.asyncio
async def test_a_malformed_list_is_a_tool_failure_with_a_next_step(
    memory: _Memory, ctx: TraceContext
) -> None:
    with pytest.raises(ToolError) as refused:
        await _change(
            ctx, [{"op": "ask", "text": "q", "reason": "r"}] * 13, outline="Life", create=True
        )
    assert refused.value.code == "invalid_arguments"


@pytest.mark.asyncio
async def test_the_tools_need_a_signed_in_person(memory: _Memory) -> None:
    anonymous = TraceContext(trace_id="b" * 32)
    for call in (
        tool.outline_change_executor(ctx=anonymous, ops=[_add("A")]),
        tool.outline_read_executor(ctx=anonymous),
    ):
        with pytest.raises(ToolError) as refused:
            await call
        assert refused.value.code == "missing_user_id"


@pytest.mark.asyncio
async def test_another_person_sees_and_changes_nothing(memory: _Memory, ctx: TraceContext) -> None:
    await _change(ctx, [_add(SECRET)], outline="Life", create=True)
    other = TraceContext(trace_id="c" * 32, user_id=uuid4())
    read = await tool.outline_read_executor(ctx=other)
    assert SECRET not in json.dumps(read) and read["outlines"] == []
    refused = await _change(
        other,
        [{"op": "retire", "n": 1, "v": 1, "basis": "said", "reason": "r"}],
        outline="Life",
    )
    assert refused["outlines"] == [] and "Nothing was done" in refused["note"]
    mine = await tool.outline_read_executor(ctx=ctx, ids=[1])
    assert mine["entries"][0]["state"] if "state" in mine["entries"][0] else True
    assert mine["entries"][0]["v"] == 1


# ── outline_read ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_read_without_an_outline_says_so_and_does_not_fail(
    memory: _Memory, ctx: TraceContext
) -> None:
    out = await tool.outline_read_executor(ctx=ctx)
    assert out["outlines"] == [] and "create=true" in out["note"]


@pytest.mark.asyncio
async def test_several_outlines_are_listed_and_one_must_be_named(
    memory: _Memory, ctx: TraceContext
) -> None:
    await _change(ctx, [_add("A")], outline="Life", create=True)
    await _change(ctx, [_add("B")], outline="Garden", create=True)
    out = await tool.outline_read_executor(ctx=ctx)
    assert {o["title"] for o in out["outlines"]} == {"Life", "Garden"}
    named = await tool.outline_read_executor(ctx=ctx, outline="garden")
    assert named["outline"] == "Garden" and named["counts"]["entries"] == 1


@pytest.mark.asyncio
async def test_the_overview_then_a_section_then_ids_then_a_search(
    memory: _Memory, ctx: TraceContext
) -> None:
    await _change(
        ctx,
        [
            _add("Moved to Exampleton", text="By train.", people=["Aunt Ada"]),
            _add("First job", section="Work", text="At the harbour."),
            {"op": "ask", "text": "Which year was the first job?", "reason": "r"},
        ],
        outline="Life",
        create=True,
    )
    overview = await tool.outline_read_executor(ctx=ctx)
    assert [s["section"] for s in overview["sections"]] == ["Childhood", "Work"]
    assert overview["open_questions"][0]["text"].startswith("Which year")
    section = await tool.outline_read_executor(ctx=ctx, section="work")
    assert [e["title"] for e in section["entries"]] == ["First job"]
    assert section["entries"][0]["text"] == "At the harbour."
    ids = await tool.outline_read_executor(ctx=ctx, ids=[1, 9])
    assert [e["n"] for e in ids["entries"]] == [1] and "9" in ids["notes"][0]
    found = await tool.outline_read_executor(ctx=ctx, search="aunt ada")
    assert [e["n"] for e in found["entries"]] == [1]
    questions = await tool.outline_read_executor(ctx=ctx, kind="question")
    assert [e["n"] for e in questions["entries"]] == [3]
    unknown = await tool.outline_read_executor(ctx=ctx, section="Nowhere")
    assert "There is no such section" in unknown["notes"][0]


@pytest.mark.asyncio
async def test_a_read_uses_one_mode_only(memory: _Memory, ctx: TraceContext) -> None:
    await _change(ctx, [_add("A")], outline="Life", create=True)
    with pytest.raises(ToolError) as refused:
        await tool.outline_read_executor(ctx=ctx, section="Childhood", search="a")
    assert refused.value.code == "invalid_arguments"


@pytest.mark.asyncio
async def test_retired_entries_stay_readable_when_asked(memory: _Memory, ctx: TraceContext) -> None:
    await _change(ctx, [_add("Had a red bicycle")], outline="Life", create=True)
    await _change(ctx, [{"op": "retire", "n": 1, "v": 1, "basis": "said", "reason": "r"}])
    hidden = await tool.outline_read_executor(ctx=ctx, section="Childhood")
    assert hidden["entries"] == []
    shown = await tool.outline_read_executor(ctx=ctx, section="Childhood", retired=True)
    assert shown["entries"][0]["state"] == "retired"
    by_id = await tool.outline_read_executor(ctx=ctx, ids=[1])
    assert by_id["entries"][0]["title"] == "Had a red bicycle"


@pytest.mark.asyncio
async def test_500_entries_read_in_pages_under_the_result_limit(
    memory: _Memory, ctx: TraceContext
) -> None:
    row = memory.make(ctx.user_id, "Big")  # type: ignore[arg-type]
    state = memory.states[row.id]
    from personal_agent.outline.model import parse_op

    for n in range(500):
        apply_op(
            state,
            parse_op(
                {
                    "op": "add",
                    "section": f"Section {n % 8}",
                    "title": f"Event number {n} of the invented life",
                    "text": "Something happened that day. " * 20,
                    "when": "about 1987",
                    "basis": "said",
                    "reason": "r",
                },
                0,
            ),
            "owner",
        )
    seen: list[int] = []
    page = 1
    while True:
        out = await tool.outline_read_executor(ctx=ctx, page=page)
        assert len(json.dumps(out)) // 3 < RESULT_TOKEN_CEILING // 2
        seen += [e["n"] for s in out["sections"] for e in s["entries"]]
        if out["page"]["page"] >= out["page"]["of"]:
            break
        assert any("not shown" in note for note in out["notes"])
        page += 1
    assert sorted(seen) == list(range(1, 501))
    section = await tool.outline_read_executor(ctx=ctx, section="Section 1")
    assert len(json.dumps(section)) // 3 < RESULT_TOKEN_CEILING // 2
    assert section["page"]["total"] == 63 and "next" in section


# ── no text in a log line ───────────────────────────────────────────────────


class _Recorder:
    def __init__(self) -> None:
        self.lines: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _record(self, name: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> None:
            self.lines.append((name, args, kwargs))

        return call

    def __getattr__(self, name: str) -> Any:
        return self._record(name)


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Recorder]:
    rec = _Recorder()
    monkeypatch.setattr(tool, "log", rec)
    monkeypatch.setattr(store, "log", rec)
    yield rec


@pytest.mark.asyncio
async def test_no_log_line_holds_the_text_of_an_entry(
    memory: _Memory, ctx: TraceContext, recorder: _Recorder
) -> None:
    await _change(ctx, [_add(SECRET, text=SECRET, people=[SECRET])], outline=SECRET, create=True)
    await tool.outline_read_executor(ctx=ctx, search="plum bread")
    await tool.outline_read_executor(ctx=ctx, section="Childhood")
    refused = await _change(
        ctx,
        [{"op": "correct", "n": 9, "v": 1, "basis": "said", "text": SECRET, "reason": SECRET}],
    )
    assert refused["refused"] == 1
    # A wrong name is a normal result now, not an error that carries the titles (FRE-2004).
    listed = await _change(ctx, [_add("x")], outline=SECRET + " other")
    assert "Nothing was done" in listed["note"]
    assert recorder.lines, "the read logs a line"
    assert SECRET.split()[1] not in repr(recorder.lines)
    assert "plum" not in repr(recorder.lines)


def test_the_store_and_the_tool_log_only_counts_and_ids() -> None:
    """The modules never pass an entry, a title or a text to a logger: read the log calls."""
    import ast
    import inspect

    from personal_agent.outline import engine, model, render

    forbidden = {"title", "text", "note", "section", "reason", "people", "places", "when_text"}
    for module in (tool, store, engine, model, render):
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "log"
            ):
                keys = {kw.arg for kw in node.keywords}
                assert not keys & forbidden, (module.__name__, keys & forbidden)
    assert MagicMock  # keep the import used
