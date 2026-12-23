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
from personal_agent.orchestrator import prefix_warmup
from personal_agent.orchestrator.prefix_warmup import (
    cancel_startup_warmup,
    schedule_startup_warmup,
    warm_at_gateway_start,
)
from personal_agent.owner_context import is_owner_turn

# The fixture patches the module's function: keep the real one for the test of the path.
_REAL_PATH_FN = prefix_start_record_path

_OWNER_EMAIL = "owner@example.invalid"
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
    assert len(failed) == 2
    assert all(
        kw["trigger"] == "startup" and kw["error_type"] == "ConnectionError" for kw in failed
    )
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


def _reusable_tokens(
    old_prompt: list[str], new_prompt: list[str], old_checkpoints: list[int]
) -> int:
    """How much of an old saved state a new request can use, on a hybrid model.

    The model keeps a recurrent state, so the server can restore a state only at a checkpoint.
    FRE-1952 read the checkpoint rule in the engine source: checkpoints sit at user messages and
    near the end of the prompt. A request can use the last checkpoint that sits at or before the
    first position where the two prompts differ.
    """
    common = 0
    for a, b in zip(old_prompt, new_prompt, strict=False):
        if a != b:
            break
        common += 1
    return max((c for c in old_checkpoints if c <= common), default=0)


def _render(
    system: str, tools: list[dict[str, Any]], turns: list[tuple[str, str]], order: str
) -> list[str]:
    """A rendered prompt as one unit per character, with the chat template's two orders."""
    tool_text = json.dumps(tools)
    start = f"{tool_text}{system}" if order == "tools_first" else f"{system}{tool_text}"
    text = start + "".join(f"<{role}>{content}</{role}>" for role, content in turns)
    return list(text)


def _start_and_checkpoints(
    system: str, tools: list[dict[str, Any]], order: str, turns: list[tuple[str, str]]
) -> tuple[list[str], list[int], int]:
    start_len = len(_render(system, tools, [], order))
    prompt = _render(system, tools, turns, order)
    checkpoints: list[int] = []
    position = start_len
    for role, content in turns:
        position += len(f"<{role}>{content}</{role}>")
        if role == "user":
            checkpoints.append(position)
    checkpoints.append(len(prompt))  # near the end of the prompt
    return prompt, checkpoints, start_len


@pytest.mark.parametrize("order", ["tools_first", "system_first"])
def test_a_changed_start_cannot_use_or_cut_any_old_slot(order: str) -> None:
    """The proof of the rule, for both orders of the template.

    An old slot holds the old start O and a chat. The new start N differs from O at position d,
    and d is smaller than the length of O. Every checkpoint of the slot sits after O. So the slot
    gives a request that begins with N nothing to reuse, and the warm-up has nothing to cut.
    """
    chat = [("user", "q1"), ("assistant", "a1"), ("user", "q2")]
    old_system, new_system = "You are Seshat.", "You are Seshat. A new rule."
    old_tools = [{"name": "a", "description": "Do a."}]
    new_tools = [{"name": "a", "description": "Do a, then b."}]
    old_prompt, old_checkpoints, old_start_len = _start_and_checkpoints(
        old_system, old_tools, order, chat
    )
    assert min(old_checkpoints) > old_start_len  # every checkpoint sits after the start

    for system, tools in ((new_system, old_tools), (old_system, new_tools)):
        new_prompt = _render(system, tools, [("user", "ready")], order)
        assert _reusable_tokens(old_prompt, new_prompt, old_checkpoints) == 0


@pytest.mark.parametrize("order", ["tools_first", "system_first"])
def test_an_unchanged_start_would_match_the_slot_of_a_live_chat(order: str) -> None:
    """The other half: with an equal start the warm-up would land in a live slot. It is not sent."""
    chat = [("user", "q1"), ("assistant", "a1"), ("user", "q2")]
    system, tools = "You are Seshat.", [{"name": "a", "description": "Do a."}]
    old_prompt, checkpoints, _ = _start_and_checkpoints(system, tools, order, chat)
    # The warm-up request is the start, then one short user message. The old slot has the start
    # and the first user message "q1": the first checkpoint is after "<user>q1</user>".
    warm = _render(system, tools, [("user", "q1")], order)
    assert _reusable_tokens(old_prompt, warm, checkpoints) > 0


@pytest.mark.asyncio
async def test_the_start_that_the_check_reads_is_the_start_of_a_turn(recorder: _Recorder) -> None:
    """The hash and the request come from one builder: the warm-up sends what it hashed."""
    assert await _start() == "skipped_start_recorded"
    reset_prefix_warm_state()
    reset_prefix_start_record()
    with patch("personal_agent.orchestrator.prompts.WHO_YOU_ARE_PROMPT", "Changed."):
        assert await _start() == "sent"
    call = recorder.calls[0]
    client: LiteLLMClient = call["client"]
    sent_hash = client.wire_start_hash(
        messages=call["messages"],
        system_prompt=call["system_prompt"],
        tools=call["tools"],
        trace_id="t",
    )
    # A real turn: the same system prompt and tools, a long chat after them.
    turn_hash = client.wire_start_hash(
        messages=[
            {"role": "user", "content": "What is today's date?"},
            {"role": "assistant", "content": "x"},
            {"role": "user", "content": "And tomorrow?"},
        ],
        system_prompt=call["system_prompt"],
        tools=call["tools"],
        trace_id="t",
    )
    assert sent_hash == turn_hash
    assert _record().get(client.model_key, client.mode_name) == sent_hash
