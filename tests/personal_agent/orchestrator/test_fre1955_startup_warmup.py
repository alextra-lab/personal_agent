"""The warm-up at gateway start (FRE-1955).

The tests drive ``warm_at_gateway_start`` against the real catalog (the bound primary, at its
Standard mode) with the model server replaced by a recorder. No request leaves the process. The
record file lives in a temporary directory.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.config import settings
from personal_agent.config.env_loader import Environment
from personal_agent.governance.models import Mode
from personal_agent.llm_client.litellm_client import LiteLLMClient, PrefillResult
from personal_agent.llm_client.prefix_start_record import (
    PrefixStartRecord,
    get_prefix_start_record,
    prefix_start_record_path,
    reset_prefix_start_record,
)
from personal_agent.llm_client.prefix_warm_state import (
    get_prefix_warm_state,
    reset_prefix_warm_state,
)
from personal_agent.llm_client.prompt_identity import derive_wire_start_hash
from personal_agent.orchestrator import Channel, prefix_warmup
from personal_agent.orchestrator.executor import execute_task_safe
from personal_agent.orchestrator.prefix_warmup import (
    cancel_startup_warmup,
    schedule_startup_warmup,
    warm_at_gateway_start,
)
from personal_agent.orchestrator.session import SessionManager
from personal_agent.orchestrator.types import ExecutionContext
from personal_agent.owner_context import (
    bind_owner_turn,
    is_owner_email,
    is_owner_turn,
    reset_owner_turn,
)
from personal_agent.telemetry.trace import TraceContext
from tests.test_orchestrator.conftest import configure_mock_llm_client_model_configs

# The fixture patches the module's function: keep the real one for the test of the path.
_REAL_PATH_FN = prefix_start_record_path

_OWNER_EMAIL = "owner@example.invalid"


@pytest.fixture(autouse=True)
def _owner_turn_by_default() -> Iterator[None]:
    """No owner mark outside the code under test: the warm-up and the turns bind their own."""
    token = bind_owner_turn(False)
    try:
        yield
    finally:
        reset_owner_turn(token)


_STANZA = "## Operator\nYou are assisting Test User."


class _Recorder:
    """Stands for the model server: records the prefill-only calls."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error: Exception | None = None

    async def prefill_only(self, client: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        self.calls.append({"client": client, **kwargs})
        if self.error is not None:
            raise self.error
        return PrefillResult(prompt_tokens=12000, cached_tokens=0)


@pytest.fixture(autouse=True)
def _fresh_state(tmp_path: pathlib.Path) -> Iterator[None]:
    reset_prefix_warm_state()
    reset_prefix_start_record()
    with (
        # The test environment turns the warm-up off (tests/conftest.py); these tests turn it on.
        patch.object(settings, "prefix_warmup_enabled", True),
        patch(
            "personal_agent.llm_client.prefix_start_record.prefix_start_record_path",
            return_value=tmp_path / "prefix_start_record.json",
        ),
    ):
        yield
    reset_prefix_warm_state()
    reset_prefix_start_record()


@pytest.fixture
def memory() -> MagicMock:
    return MagicMock(connected=True)


@pytest.fixture
def recorder(memory: MagicMock) -> Iterator[_Recorder]:
    rec = _Recorder()

    async def _prefill(self: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        return await rec.prefill_only(self, **kwargs)

    async def _fake_identity(ctx: Any, memory_service: Any) -> None:
        ctx.operator_stanza = _STANZA

    with (
        patch.object(LiteLLMClient, "prefill_only", _prefill),
        patch(
            "personal_agent.orchestrator.prefix_warmup._load_owner",
            new=AsyncMock(return_value=(uuid4(), _OWNER_EMAIL, "Test User")),
        ),
        patch(
            "personal_agent.orchestrator.executor._populate_operator_identity", new=_fake_identity
        ),
        patch("personal_agent.service.app.memory_service", memory),
    ):
        yield rec


async def _start(level: str = "standard") -> str:
    return await warm_at_gateway_start(effort_level=level, trace_id="t1")  # type: ignore[arg-type]


def _record() -> PrefixStartRecord:
    return get_prefix_start_record()


# ── The decision: record, compare, send ───────────────────────────────────


@pytest.mark.asyncio
async def test_no_record_records_the_start_and_sends_nothing(recorder: _Recorder) -> None:
    """The first start with this record: the live slots probably hold this very start."""
    assert await _start() == "skipped_start_recorded"
    assert recorder.calls == []
    state = get_prefix_warm_state()
    # Both are for the same deployment and mode.
    client = prefix_warmup._local_primary_client(None, "standard")
    assert isinstance(client, LiteLLMClient)
    expected = state.expected_start(client.model_key, client.mode_name)
    assert expected is not None
    assert _record().get(client.model_key, client.mode_name) == expected


@pytest.mark.asyncio
async def test_an_unchanged_start_sends_nothing(recorder: _Recorder) -> None:
    """AC-1, second half: a start with no change sends no warm-up (empty in-process state)."""
    assert await _start() == "skipped_start_recorded"
    reset_prefix_warm_state()  # a new process: nothing in memory, only the file
    reset_prefix_start_record()
    assert await _start() == "skipped_start_unchanged"
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_a_changed_system_prompt_sends_one_warmup(recorder: _Recorder) -> None:
    """AC-1, first half, for the system prompt."""
    assert await _start() == "skipped_start_recorded"
    reset_prefix_warm_state()
    reset_prefix_start_record()
    with patch(
        "personal_agent.orchestrator.prompts.WHO_YOU_ARE_PROMPT", "A changed identity text."
    ):
        assert await _start() == "sent"
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert "A changed identity text." in call["system_prompt"]
    assert _STANZA in call["system_prompt"]  # the owner's form
    assert call["messages"] == [{"role": "user", "content": "ready"}]
    assert (
        call["client"].mode_name == prefix_warmup._local_primary_client(None, "standard").mode_name
    )
    # The new start is now the record: the same version, restarted, sends nothing.
    reset_prefix_warm_state()
    reset_prefix_start_record()
    with patch(
        "personal_agent.orchestrator.prompts.WHO_YOU_ARE_PROMPT", "A changed identity text."
    ):
        assert await _start() == "skipped_start_unchanged"
    assert len(recorder.calls) == 1


def _with_changed_tool_text(real: Callable[..., Any]) -> Callable[..., Any]:
    def _changed(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        tools = real(*args, **kwargs)
        first = {**tools[0], "function": {**tools[0]["function"]}}
        first["function"]["description"] += " A changed sentence."
        return [first, *tools[1:]]

    return _changed


@pytest.mark.asyncio
async def test_a_changed_tool_text_sends_one_warmup(recorder: _Recorder) -> None:
    """AC-1 for a tool text: the old ``prompt_static_prefix_hash`` could not see this change."""
    from personal_agent.orchestrator import prompt_prefix

    assert await _start() == "skipped_start_recorded"
    reset_prefix_warm_state()
    reset_prefix_start_record()
    real = prompt_prefix.primary_tool_definitions
    with patch.object(prompt_prefix, "primary_tool_definitions", _with_changed_tool_text(real)):
        assert await _start() == "sent"
    assert len(recorder.calls) == 1
    assert "A changed sentence." in recorder.calls[0]["tools"][0]["function"]["description"]


@pytest.mark.asyncio
async def test_only_the_standard_level_is_read_at_start() -> None:
    assert prefix_warmup._STARTUP_LEVELS == ("standard",)


# ── The owner's form ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_warmup_builds_the_tools_of_an_owner_turn(recorder: _Recorder) -> None:
    """A turn of the owner lists the owner-only tools (FRE-1747), so the warm-up must too."""
    from personal_agent.orchestrator import prompt_prefix

    seen: list[bool] = []
    real = prompt_prefix.primary_tool_definitions

    def _spy(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        seen.append(is_owner_turn())
        return real(*args, **kwargs)

    with (
        patch.object(settings, "gateway_auth_enabled", True),
        patch.object(settings, "agent_owner_email", _OWNER_EMAIL),
        patch.object(prompt_prefix, "primary_tool_definitions", _spy),
    ):
        await _start()
    assert seen and all(seen)
    assert not is_owner_turn()  # the mark does not leak out of the warm-up


@pytest.mark.asyncio
async def test_no_owner_row_sends_nothing(recorder: _Recorder) -> None:
    with patch(
        "personal_agent.orchestrator.prefix_warmup._load_owner", new=AsyncMock(return_value=None)
    ):
        assert await _start() == "skipped_no_owner"
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_a_down_memory_service_reads_nothing_and_records_nothing(
    recorder: _Recorder, memory: MagicMock
) -> None:
    """With the memory service down the operator stanza is empty, which is not the owner's form."""
    memory.connected = False
    assert await _start() == "skipped_identity_unavailable"
    assert recorder.calls == []
    client = prefix_warmup._local_primary_client(None, "standard")
    assert isinstance(client, LiteLLMClient)
    assert _record().get(client.model_key, client.mode_name) is None


# ── The rules that held before ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_call_in_flight_skips_the_warmup(recorder: _Recorder) -> None:
    assert await _start() == "skipped_start_recorded"
    reset_prefix_warm_state()
    reset_prefix_start_record()
    client = prefix_warmup._local_primary_client(None, "standard")
    assert isinstance(client, LiteLLMClient)
    status = {"models": {client.model_key: {"active": 1, "limit": 3}}, "providers": {}}
    with (
        patch("personal_agent.orchestrator.prompts.WHO_YOU_ARE_PROMPT", "Changed."),
        patch(
            "personal_agent.llm_client.concurrency.InferenceConcurrencyController.get_status",
            return_value=status,
        ),
    ):
        assert await _start() == "skipped_call_in_flight"
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_a_cloud_primary_is_not_warmed(recorder: _Recorder) -> None:
    with patch("personal_agent.llm_client.factory.get_llm_client", return_value=MagicMock()):
        assert await _start() == "skipped_not_local"
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_the_off_switch(recorder: _Recorder) -> None:
    with patch.object(settings, "prefix_warmup_enabled", False):
        assert await _start() == "skipped_disabled"
        assert schedule_startup_warmup() is None
    assert recorder.calls == []


# ── The gates of the scheduler ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_nothing_is_scheduled_in_a_test_environment() -> None:
    with (
        patch.object(settings, "environment", Environment.TEST),
        patch.object(prefix_warmup, "_run_startup", new=AsyncMock()) as run,
    ):
        assert schedule_startup_warmup() is None
    run.assert_not_called()


@pytest.mark.asyncio
async def test_nothing_is_scheduled_in_the_eval_stack() -> None:
    with (
        patch.object(settings, "environment", Environment.DEVELOPMENT),
        patch.object(settings, "deployment_profile", "eval"),
        patch.object(prefix_warmup, "_run_startup", new=AsyncMock()) as run,
    ):
        assert schedule_startup_warmup() is None
    run.assert_not_called()


@pytest.mark.asyncio
async def test_the_production_gateway_schedules_it_in_the_background() -> None:
    started = asyncio.Event()

    async def _run() -> None:
        started.set()

    with (
        patch.object(settings, "environment", Environment.PRODUCTION),
        patch.object(settings, "deployment_profile", "cloud"),
        patch.object(prefix_warmup, "_run_startup", new=_run),
    ):
        task = schedule_startup_warmup()
        assert task is not None  # it returned at once, with the work still to do
        assert not started.is_set()
        await task
    assert started.is_set()
    await cancel_startup_warmup()


# ── The Mac is off, and a real call during the warm-up ────────────────────


@pytest.fixture
def no_delay() -> Iterator[None]:
    with (
        patch.object(prefix_warmup, "_STARTUP_DELAY_S", 0.0),
        patch.object(prefix_warmup, "_STARTUP_RETRY_DELAY_S", 0.0),
    ):
        yield


@pytest.mark.asyncio
async def test_a_mac_that_is_off_gives_one_log_line_and_one_later_try(
    recorder: _Recorder, no_delay: None
) -> None:
    """AC-3: the start does not slow down; the failure is one line; there is no loop."""
    assert await _start() == "skipped_start_recorded"
    reset_prefix_warm_state()
    reset_prefix_start_record()
    recorder.error = ConnectionError("the server is off")
    lines: list[tuple[str, dict[str, Any]]] = []
    real_warning = prefix_warmup.log.warning

    def _spy(event: str, **kw: Any) -> Any:
        lines.append((event, kw))
        return real_warning(event, **kw)

    with (
        patch("personal_agent.orchestrator.prompts.WHO_YOU_ARE_PROMPT", "Changed."),
        patch.object(prefix_warmup.log, "warning", _spy),
    ):
        # The scheduler returns at once: the work runs in a task.
        task = schedule_startup_warmup_for_test()
        await task
    failed = [kw for event, kw in lines if event == "prefix_warmup_failed"]
    assert len(recorder.calls) == 2  # the start, and one later try; not a loop
    # One warning line for this gateway start. The failure of the later try is a debug line.
    assert len(failed) == 1
    assert failed[0]["trigger"] == "startup"
    assert failed[0]["error_type"] == "ConnectionError"
    assert failed[0]["retry_in_s"] == prefix_warmup._STARTUP_RETRY_DELAY_S
    client = prefix_warmup._local_primary_client(None, "standard")
    assert isinstance(client, LiteLLMClient)
    stored = _record().get(client.model_key, client.mode_name)
    # A failed read does not record the new start: the record still holds the old one.
    assert stored is not None
    assert stored != get_prefix_warm_state().expected_start(client.model_key, client.mode_name)


def schedule_startup_warmup_for_test() -> asyncio.Task[None]:
    with (
        patch.object(settings, "environment", Environment.PRODUCTION),
        patch.object(settings, "deployment_profile", "cloud"),
    ):
        task = schedule_startup_warmup()
    assert task is not None
    return task


@pytest.mark.asyncio
async def test_a_real_call_cancels_the_warmup_and_no_later_try_follows(
    recorder: _Recorder, no_delay: None
) -> None:
    """AC-2: a question that arrives during the warm-up cancels it and does not wait."""
    assert await _start() == "skipped_start_recorded"
    reset_prefix_warm_state()
    reset_prefix_start_record()
    client = prefix_warmup._local_primary_client(None, "standard")
    assert isinstance(client, LiteLLMClient)
    started = asyncio.Event()

    async def _blocked(self: LiteLLMClient, **kwargs: Any) -> PrefillResult:
        recorder.calls.append(kwargs)
        started.set()
        await asyncio.sleep(60)
        return PrefillResult(prompt_tokens=1, cached_tokens=0)

    with (
        patch("personal_agent.orchestrator.prompts.WHO_YOU_ARE_PROMPT", "Changed."),
        patch.object(LiteLLMClient, "prefill_only", _blocked),
    ):
        task = schedule_startup_warmup_for_test()
        await asyncio.wait_for(started.wait(), 5)
        # The call that ``LiteLLMClient._respond_local`` makes before it takes its slot.
        assert get_prefix_warm_state().cancel_warmups(client.model_key) == 1
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(recorder.calls) == 1  # cancelled, and no later try
    assert not get_prefix_warm_state().prefix_recently_used(client.model_key, client.mode_name, 600)


@pytest.mark.asyncio
async def test_a_slow_start_never_blocks_the_caller(recorder: _Recorder) -> None:
    """The scheduler only creates a task: it takes no await, so the start cannot wait on it."""
    assert not asyncio.iscoroutinefunction(schedule_startup_warmup)
    with (
        patch.object(settings, "environment", Environment.PRODUCTION),
        patch.object(settings, "deployment_profile", "cloud"),
    ):
        task = schedule_startup_warmup()
    assert task is not None and not task.done()
    await cancel_startup_warmup()
    assert task.cancelled()
    assert recorder.calls == []


# ── The record ────────────────────────────────────────────────────────────


def test_the_record_survives_a_new_process(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "rec.json"
    assert PrefixStartRecord(path).put("dep", "standard", "abc123") is True
    assert PrefixStartRecord(path).get("dep", "standard") == "abc123"
    assert PrefixStartRecord(path).get("dep", "deep") is None
    assert json.loads(path.read_text()) == {"dep|standard": "abc123"}
    assert not list(tmp_path.glob("*.tmp"))  # the write was atomic: no temporary file is left


def test_the_record_writes_only_a_changed_value(tmp_path: pathlib.Path) -> None:
    record = PrefixStartRecord(tmp_path / "rec.json")
    assert record.put("dep", "m", "h1") is True
    assert record.put("dep", "m", "h1") is False
    assert record.put("dep", "m", "h2") is True


def test_an_unreadable_record_counts_as_no_record(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "rec.json"
    path.write_text("{not json")
    assert PrefixStartRecord(path).get("dep", "m") is None


def test_the_record_lives_under_the_telemetry_folder() -> None:
    """The production gateway mounts a volume over ``/app/telemetry`` (FRE-910)."""
    path = _REAL_PATH_FN()
    assert path.parent.name == "telemetry"
    assert path.name == "prefix_start_record.json"


# ── The hash ──────────────────────────────────────────────────────────────

_TOOLS: list[dict[str, Any]] = [
    {"type": "function", "function": {"name": "a", "description": "Do a.", "parameters": {}}},
    {"type": "function", "function": {"name": "b", "description": "Do b.", "parameters": {}}},
]
_KW = {"enable_thinking": True, "reasoning_effort": "high"}


def _hash(
    messages: list[dict[str, Any]] | None = None,
    tools: list[dict[str, Any]] | None = None,
    kwargs: dict[str, Any] | None = None,
    deployment: str = "dep",
) -> str:
    return derive_wire_start_hash(
        deployment=deployment,
        request_messages=messages
        or [{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}],
        tools=_TOOLS if tools is None else tools,
        chat_template_kwargs=_KW if kwargs is None else kwargs,
    )


def test_the_hash_ignores_everything_from_the_first_user_message_on() -> None:
    long = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "second"},
    ]
    assert _hash(long) == _hash()


def test_the_hash_changes_with_each_part_of_the_start() -> None:
    base = _hash()
    changed_tool = [{**_TOOLS[0], "function": {**_TOOLS[0]["function"], "description": "Do A."}}]
    assert _hash(tools=[*changed_tool, _TOOLS[1]]) != base  # AC-4: a tool text
    assert _hash(tools=[_TOOLS[1], _TOOLS[0]]) != base  # the order of the tools
    assert _hash(kwargs={**_KW, "reasoning_effort": "low"}) != base  # the effort level
    assert _hash(deployment="other") != base
    changed_system = [{"role": "system", "content": "S2"}, {"role": "user", "content": "hi"}]
    assert _hash(changed_system) != base


# ── The trap: the warm-up must not cut the slot of a live chat ────────────
#
# Two steps decide the harm, and the tests model them apart:
#   1. which slot a request lands in (the longest common prefix wins, else the first slot);
#   2. what that slot was worth to the next request of the owner (a hybrid model restores a state
#      only at a checkpoint, and the checkpoints sit at user messages and near the prompt end).
# The warm-up then replaces the slot's content with its own short prompt.


def _common(a: list[str], b: list[str]) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def _reusable_tokens(slot_prompt: list[str], request: list[str], checkpoints: list[int]) -> int:
    """What a slot is worth to a request: the last checkpoint at or before the first difference."""
    common = _common(slot_prompt, request)
    return max((c for c in checkpoints if c <= common), default=0)


def _render(
    system: str, tools: list[dict[str, Any]], turns: list[tuple[str, str]], order: str
) -> list[str]:
    """A rendered prompt, one unit per character, in the two orders that a template may use."""
    tool_text = json.dumps(tools)
    start = f"{tool_text}{system}" if order == "tools_first" else f"{system}{tool_text}"
    return list(start + "".join(f"<{role}>{content}</{role}>" for role, content in turns))


def _slot(
    system: str, tools: list[dict[str, Any]], order: str, turns: list[tuple[str, str]]
) -> tuple[list[str], list[int], int]:
    """A slot's prompt, its checkpoints, and the length of its start."""
    start_len = len(_render(system, tools, [], order))
    prompt = _render(system, tools, turns, order)
    checkpoints: list[int] = []
    position = start_len
    for role, content in turns:
        position += len(f"<{role}>{content}</{role}>")
        if role == "user":
            checkpoints.append(position)
    checkpoints.append(len(prompt))
    return prompt, checkpoints, start_len


_CHAT = [("user", "q1"), ("assistant", "a1"), ("user", "q2")]
_NEXT = [*_CHAT, ("assistant", "a2"), ("user", "q3")]
_SYSTEM = "You are Seshat."
_SLOT_TOOLS = [{"name": "a", "description": "Do a."}]


@pytest.mark.parametrize("order", ["tools_first", "system_first"])
def test_a_changed_start_cannot_use_or_cut_any_old_slot(order: str) -> None:
    """New start N differs from old start O before the end of O, so every O slot is worth nothing.

    Every checkpoint of an O slot sits after the end of O. The warm-up lands in an O slot (the
    longest common prefix), and the content that it replaces gave the next request of this version
    (which begins with N) nothing to reuse.
    """
    for system, tools in (
        (_SYSTEM + " A new rule.", _SLOT_TOOLS),
        (_SYSTEM, [{"name": "a", "description": "Do a, b."}]),
    ):
        slots = [_slot(_SYSTEM, _SLOT_TOOLS, order, _CHAT) for _ in range(3)]
        assert min(min(cp) for _p, cp, _n in slots) > slots[0][2]
        warm = _render(system, tools, [("user", "ready")], order)
        landed = max(range(3), key=lambda i: _common(slots[i][0], warm))
        nxt = _render(system, tools, _NEXT, order)  # the next question of the owner, version N
        assert _reusable_tokens(slots[landed][0], nxt, slots[landed][1]) == 0
        assert all(_reusable_tokens(p, nxt, cp) == 0 for p, cp, _n in slots)


@pytest.mark.parametrize("order", ["tools_first", "system_first"])
def test_an_unchanged_start_would_cut_the_slot_of_a_live_chat(order: str) -> None:
    """With an equal start the warm-up lands in the live slot and ruins it. So it is not sent."""
    live, live_cp, _n = _slot(_SYSTEM, _SLOT_TOOLS, order, _CHAT)
    idle, idle_cp, _m = _slot("Another chat.", _SLOT_TOOLS, order, _CHAT)
    slots = [(idle, idle_cp), (live, live_cp)]
    warm = _render(_SYSTEM, _SLOT_TOOLS, [("user", "ready")], order)
    landed = max(range(2), key=lambda i: _common(slots[i][0], warm))
    assert landed == 1  # the live chat's slot has the longest common prefix
    nxt = _render(_SYSTEM, _SLOT_TOOLS, _NEXT, order)
    before = _reusable_tokens(live, nxt, live_cp)
    assert before > 0  # the live chat was about to reuse its history
    cut, cut_cp, _k = _slot(
        _SYSTEM, _SLOT_TOOLS, order, [("user", "ready")]
    )  # the slot, after the warm-up
    assert _reusable_tokens(cut, nxt, cut_cp) == 0


@pytest.mark.asyncio
async def test_the_startup_hash_equals_the_hash_of_a_real_owner_turn(recorder: _Recorder) -> None:
    """The property that the confirm rule and the live check rest on.

    A real turn of the owner (the owner mark bound, the stanza set) goes through ``execute_task_safe``.
    The arguments that it hands to the client, hashed by the client that the check uses, give the
    hash that the check computed and expects.
    """
    mock_client = AsyncMock()
    configure_mock_llm_client_model_configs(mock_client)
    mock_client.respond.return_value = {
        "role": "assistant",
        "content": "Done.",
        "tool_calls": [],
        "reasoning_trace": None,
        "usage": {"total_tokens": 10, "prompt_tokens": 8, "completion_tokens": 2},
        "raw": {},
        "cost_usd": 0.0,
    }
    manager = SessionManager()
    session_id = manager.create_session(Mode.NORMAL, Channel.CHAT)
    ctx = ExecutionContext(
        session_id=session_id,
        trace_id=TraceContext.new_trace().trace_id,
        user_message="What is today's date?",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
        operator_stanza=_STANZA,
    )
    with (
        patch.object(settings, "gateway_auth_enabled", True),
        patch.object(settings, "agent_owner_email", _OWNER_EMAIL),
        patch("personal_agent.llm_client.factory.get_llm_client", return_value=mock_client),
    ):
        token = bind_owner_turn(is_owner_email(_OWNER_EMAIL))
        try:
            await execute_task_safe(ctx, manager)
        finally:
            reset_owner_turn(token)
    real = mock_client.respond.call_args_list[0].kwargs
    # The warm-up builds the owner's tools (FRE-1747, FRE-2007), as the real turn above did.
    with (
        patch.object(settings, "gateway_auth_enabled", True),
        patch.object(settings, "agent_owner_email", _OWNER_EMAIL),
    ):
        assert await _start() == "skipped_start_recorded"
    client = prefix_warmup._local_primary_client(None, "standard")
    assert isinstance(client, LiteLLMClient)
    expected = get_prefix_warm_state().expected_start(client.model_key, client.mode_name)
    real_hash = client.wire_start_hash(
        messages=real["messages"],
        system_prompt=real["system_prompt"],
        tools=real["tools"],
        trace_id="t",
    )
    assert expected is not None
    assert real_hash == expected


@pytest.mark.asyncio
async def test_the_startup_events_name_the_hash_that_the_owners_call_logs(
    recorder: _Recorder,
) -> None:
    """The live check compares ``wire_start_hash`` of the warm-up with the one of the first call."""
    assert await _start() == "skipped_start_recorded"
    reset_prefix_warm_state()
    reset_prefix_start_record()
    seen: list[tuple[str, dict[str, Any]]] = []
    real_info = prefix_warmup.log.info

    def _spy(event: str, **kw: Any) -> Any:
        seen.append((event, kw))
        return real_info(event, **kw)

    with (
        patch("personal_agent.orchestrator.prompts.WHO_YOU_ARE_PROMPT", "Changed."),
        patch.object(prefix_warmup.log, "info", _spy),
    ):
        details: dict[str, str] = {}
        assert (
            await warm_at_gateway_start(effort_level="standard", trace_id="t", details=details)
            == "sent"
        )
    client = prefix_warmup._local_primary_client(None, "standard")
    assert isinstance(client, LiteLLMClient)
    expected = get_prefix_warm_state().expected_start(client.model_key, client.mode_name)
    events = {event: kw for event, kw in seen if event.startswith("prefix_warmup_")}
    assert events["prefix_warmup_started"]["wire_start_hash"] == expected
    assert events["prefix_warmup_completed"]["wire_start_hash"] == expected
    assert details["wire_start_hash"] == expected
    assert details["recorded_start_hash"] != expected  # the old start, which the record held
