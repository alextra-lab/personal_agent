"""Tests for the core stage 4a of the model lab (FRE-2040): what driver 2 needs.

Items 1 to 8 of the stage: tools, reasoning, parts with usage, a true first-token time, a mode by
name, a token counter, a public hold point and the events of a compaction. No test reaches a model
server: the call function and the HTTP function of the token counter are fakes.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import JsonValue, ValidationError
from scripts.lab.core.cache import (
    PREFIX_STEP,
    mark_contamination,
    predicted_cached,
    record_compaction,
)
from scripts.lab.core.caller import Caller
from scripts.lab.core.control import Control, StopRun
from scripts.lab.core.events import (
    Compaction,
    Contaminated,
    EventLog,
    ModelCallDone,
    read_blob,
    read_events,
)
from scripts.lab.core.tokens import EstimateCounter, ServerTokenCounter
from scripts.lab.core.wire import (
    CallResult,
    Catalog,
    HttpCallFn,
    Message,
    PartUsage,
    ToolCall,
    WireCall,
    build_body,
    encode_body,
    est_message_tokens,
    parse_stream,
    split_in_parts,
)

TOOLS: list[dict[str, JsonValue]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file.",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            "strict": True,
        },
    },
    {"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}},
]
CALL = ToolCall(id="call_1", name="read_file", arguments='{"path": "a.txt"}')


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog()


def _clock() -> datetime:
    return datetime(2027, 1, 1, tzinfo=UTC)


async def _nosleep(_s: float) -> None:
    return None


class _Fn:
    """A call function that returns scripted results, one for each request."""

    def __init__(self, results: Sequence[CallResult] | None = None) -> None:
        self.calls: list[WireCall] = []
        self._results = list(results or [])

    async def __call__(self, call: WireCall) -> CallResult:
        self.calls.append(call)
        if self._results:
            return self._results[min(len(self.calls), len(self._results)) - 1]
        return CallResult(text="ok", tokens_in=10, tokens_out=2, seconds=1.0, ttfb=0.5)


def _caller(
    tmp_path: Path, fn: _Fn, catalog: Catalog, part: int = 40_000
) -> tuple[Caller, EventLog]:
    log = EventLog.open(tmp_path, _clock)
    control = Control(tmp_path, log, sleep=_nosleep, clock=_clock)
    return Caller(log, control, catalog, fn, _nosleep, part_tokens=part), log


# --------------------------------------------------------------------------- item 1: tools
CHAT = [
    Message(role="system", content="s"),
    Message(role="user", content="find it"),
    Message(role="assistant", content="", tool_calls=(CALL,), reasoning_content="I read a.txt."),
    Message(role="tool", content="the text", tool_call_id="call_1"),
]


@pytest.mark.parametrize("name,setting", [("glimmer", "medium"), ("qwen4", "high")])
def test_tools_and_tool_messages_are_in_the_body_of_both_dialects(
    catalog: Catalog, name: str, setting: str
) -> None:
    body = build_body(catalog, name, setting, CHAT, 100, tools=TOOLS)  # type: ignore[arg-type]
    assert body["tools"] == TOOLS
    assert list(body)[:3] == ["model", "messages", "tools"]  # a fixed place
    assert body["messages"][2] == {  # type: ignore[index]
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
            }
        ],
        "reasoning_content": "I read a.txt.",
    }
    assert body["messages"][3] == {  # type: ignore[index]
        "role": "tool",
        "content": "the text",
        "tool_call_id": "call_1",
    }
    if name == "qwen4":  # the whole template kwargs stay with tools
        kwargs = body["chat_template_kwargs"]
        assert (
            isinstance(kwargs, dict)
            and "enable_thinking" in kwargs
            and "preserve_thinking" in kwargs
        )
    else:
        assert body["reasoning_effort"] == "medium" and "chat_template_kwargs" not in body


def test_a_plain_message_and_a_body_without_tools_stay_as_before(catalog: Catalog) -> None:
    body = build_body(catalog, "glimmer", "low", CHAT[:2], 5)
    assert "tools" not in body
    assert body["messages"] == [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "find it"},
    ]


def test_message_fields_are_checked() -> None:
    with pytest.raises(ValidationError):
        Message(role="tool", content="x")  # a result needs the id of its call
    with pytest.raises(ValidationError):
        Message(role="user", content="x", tool_call_id="c")
    with pytest.raises(ValidationError):
        Message(role="user", content="x", tool_calls=(CALL,))
    with pytest.raises(ValidationError):
        Message(role="user", content="x", reasoning_content="r")
    with pytest.raises(ValidationError):
        Message(role="user", content="x", other="y")  # type: ignore[call-arg]


def test_parse_stream_joins_streamed_tool_call_deltas() -> None:
    lines = [
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", '
        '"function": {"name": "read_", "arguments": ""}}]}}]}',
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, '
        '"function": {"name": "file", "arguments": "{\\"path\\": "}}]}}]}',
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "c2", '
        '"function": {"name": "web_search", "arguments": "{}"}}]}}]}',
        'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, '
        '"function": {"arguments": "\\"a.txt\\"}"}}]}, "finish_reason": "tool_calls"}], '
        '"usage": {"prompt_tokens": 5, "completion_tokens": 9}}',
    ]
    result = parse_stream(lines, seconds=1.0, ttfb=0.1)
    assert result.tool_calls == (
        ToolCall(id="c1", name="read_file", arguments='{"path": "a.txt"}'),
        ToolCall(id="c2", name="web_search", arguments="{}"),
    )
    assert result.finish == "tool_calls" and result.text == ""


@pytest.mark.asyncio
async def test_two_calls_with_the_same_messages_send_the_same_bytes(
    tmp_path: Path, catalog: Catalog
) -> None:
    """The prefix cache needs byte-equal bodies: tools and key order included."""
    fn = _Fn()
    caller, log = _caller(tmp_path, fn, catalog)
    for _ in range(2):
        await caller.call(
            purpose="t",
            prompt_name="n",
            model="glimmer",
            mode="worker",
            messages=CHAT,
            tools=TOOLS,
            max_tokens=1,
            marker="none",
            retries=0,
        )
    log.close()
    first, second = (c.body for c in fn.calls)
    assert json.dumps(first) == json.dumps(second)  # no sort_keys: the key order is equal
    assert encode_body(first) == encode_body(second)
    assert json.loads(encode_body(first)) == first
    assert b'"tools"' in encode_body(first)


def test_the_http_function_sends_the_encoded_bytes() -> None:
    assert isinstance(HttpCallFn("http://127.0.0.1:1"), HttpCallFn)
    body: dict[str, JsonValue] = {"b": 1, "a": "é"}
    assert encode_body(body) == b'{"b":1,"a":"\xc3\xa9"}'  # fixed separators, key order kept


def test_parts_keep_the_tool_fields_and_count_reasoning_and_arguments() -> None:
    big = "\n".join("line " + "x" * 90 for _ in range(600))
    chat = [
        Message(role="user", content="go"),
        Message(role="assistant", content="", tool_calls=(CALL,), reasoning_content="r" * 3000),
        Message(role="tool", content=big, tool_call_id="call_1"),
        Message(role="user", content="next"),
    ]
    assert est_message_tokens(chat[1]) > est_message_tokens(Message(role="assistant", content=""))
    prefixes = split_in_parts(chat, 5_000)
    assert prefixes
    for prefix in prefixes:
        for message in prefix:
            if message.role == "tool":
                assert message.tool_call_id == "call_1"  # a cut keeps the id
            if message.tool_calls:
                assert message.reasoning_content == "r" * 3000  # an assistant message is not cut
    sizes = [sum(est_message_tokens(m) for m in prefix) for prefix in prefixes]
    assert all(b - a <= 5_000 for a, b in zip([0, *sizes], sizes, strict=False))


# --------------------------------------------------------------------------- item 2: reasoning
def test_parse_stream_keeps_the_reasoning_text() -> None:
    lines = [
        'data: {"choices": [{"delta": {"reasoning_content": "ab"}}]}',
        'data: {"choices": [{"delta": {"reasoning": "c"}}]}',
        'data: {"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}]}',
    ]
    result = parse_stream(lines, seconds=1.0, ttfb=0.1)
    assert result.reasoning == "abc" and result.reasoning_chars == 3


@pytest.mark.asyncio
async def test_the_event_holds_small_reasoning_inline_and_large_reasoning_as_a_blob(
    tmp_path: Path, catalog: Catalog
) -> None:
    small = CallResult(
        text="a", reasoning="short", reasoning_chars=5, tokens_in=1, tokens_out=1, seconds=1.0
    )
    large_text = "think " * 1000
    large = small.model_copy(update={"reasoning": large_text, "reasoning_chars": len(large_text)})
    fn = _Fn([small, large])
    caller, log = _caller(tmp_path, fn, catalog)
    for _ in range(2):
        await caller.call(
            purpose="t", prompt_name="n", model="glimmer", setting="low", messages=CHAT[:2],
            max_tokens=5,
        )  # fmt: skip
    log.close()
    first, second = (e for e in read_events(tmp_path) if isinstance(e, ModelCallDone))
    assert first.reasoning == "short" and first.reasoning_hash is None
    assert second.reasoning is None and second.reasoning_chars == len(large_text)
    assert second.reasoning_hash is not None
    assert read_blob(tmp_path, second.reasoning_hash) == large_text


@pytest.mark.asyncio
async def test_the_event_names_the_tool_calls_and_keeps_the_tools_by_hash(
    tmp_path: Path, catalog: Catalog
) -> None:
    answer = CallResult(text="", tool_calls=(CALL,), tokens_in=1, tokens_out=1, seconds=1.0)
    caller, log = _caller(tmp_path, _Fn([answer]), catalog)
    result = await caller.call(
        purpose="t", prompt_name="n", model="glimmer", setting="low", messages=CHAT[:2],
        max_tokens=5, tools=TOOLS,
    )  # fmt: skip
    log.close()
    assert result.tool_calls == (CALL,)
    (done,) = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert done.tool_call_names == ("read_file",)
    assert done.tool_calls_hash is not None and done.tools_hash is not None
    assert json.loads(read_blob(tmp_path, done.tools_hash)) == TOOLS
    assert json.loads(read_blob(tmp_path, done.tool_calls_hash))[0]["id"] == "call_1"


# --------------------------------------------------------------------------- items 3 and 4
def _part(tokens_in: int, cached: int, seconds: float) -> CallResult:
    usage: dict[str, JsonValue] = {
        "prompt_tokens": tokens_in,
        "prompt_tokens_details": {"cached_tokens": cached},
    }
    return CallResult(
        text="", tokens_in=tokens_in, cached=cached, tokens_out=1, seconds=seconds, usage=usage,
        ttft=0.4,
    )  # fmt: skip


@pytest.mark.asyncio
async def test_every_part_returns_its_usage_and_the_record_sums_them(
    tmp_path: Path, catalog: Catalog
) -> None:
    body = "\n".join("line " + "x" * 90 for _ in range(330))
    fn = _Fn([_part(5_000, 0, 10.0), _part(10_000, 5_000, 12.0), _part(11_000, 10_000, 3.0)])
    caller, log = _caller(tmp_path, fn, catalog, part=5_000)
    result = await caller.call(
        purpose="t", prompt_name="n", model="glimmer", setting="low",
        messages=[Message(role="user", content=body)], max_tokens=5, marker="none",
    )  # fmt: skip
    log.close()
    assert len(fn.calls) == 3
    assert result.parts == (
        PartUsage(tokens_in=5_000, cached=0, seconds=10.0, ttft=0.4, usage=fn._results[0].usage),
        PartUsage(tokens_in=10_000, cached=5_000, seconds=12.0, ttft=0.4, usage=fn._results[1].usage),
        PartUsage(tokens_in=11_000, cached=10_000, seconds=3.0, ttft=0.4, usage=fn._results[2].usage),
    )  # fmt: skip
    assert result.seconds == 25.0
    assert result.tokens_read == 11_000  # the sum of in less cached, never the sum of in
    (done,) = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert done.tokens_read == 11_000 and done.seconds == 25.0
    assert [(p.tokens_in, p.cached, p.seconds) for p in done.parts_usage] == [
        (5_000, 0, 10.0),
        (10_000, 5_000, 12.0),
        (11_000, 10_000, 3.0),
    ]
    assert done.parts_usage[1].usage == fn._results[1].usage  # the raw usage of each part
    assert (done.tokens_in, done.cached) == (11_000, 10_000)  # the meaning of these is unchanged


def test_the_first_token_time_is_the_first_delta_with_text_reasoning_or_a_call() -> None:
    lines = [
        'data: {"choices": [{"delta": {"role": "assistant"}}]}',
        'data: {"choices": [{"delta": {}}]}',
        'data: {"choices": [{"delta": {"reasoning_content": "t"}}]}',
        'data: {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}',
    ]
    result = parse_stream(lines, seconds=5.0, ttfb=1.0, stamps=[1.0, 2.0, 3.5, 4.0])
    assert result.ttfb == 1.0 and result.ttft == 3.5
    assert parse_stream(lines, seconds=5.0, ttfb=1.0).ttft == 0.0  # no stamps, no claim


@pytest.mark.asyncio
async def test_a_single_request_has_one_part(tmp_path: Path, catalog: Catalog) -> None:
    caller, log = _caller(tmp_path, _Fn([_part(100, 64, 2.0)]), catalog)
    result = await caller.call(
        purpose="t", prompt_name="n", model="qwen4", setting="off", messages=CHAT[:2], max_tokens=1
    )
    log.close()
    assert len(result.parts) == 1 and result.tokens_read == 36
    (done,) = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert done.ttft == 0.4 and len(done.parts_usage) == 1


# --------------------------------------------------------------------------- item 5: mode by name
@pytest.mark.asyncio
async def test_a_call_names_its_mode_and_the_event_records_it(
    tmp_path: Path, catalog: Catalog
) -> None:
    assert {"default", "fast", "deep", "worker"} <= set(catalog.mode_names("glimmer"))
    fn = _Fn()
    caller, log = _caller(tmp_path, fn, catalog)
    for mode in ("worker", "fast", "deep", "default"):
        await caller.call(
            purpose="t", prompt_name="n", model="glimmer", mode=mode, messages=CHAT[:2],
            max_tokens=5,
        )  # fmt: skip
    await caller.call(
        purpose="t",
        prompt_name="n",
        model="glimmer",
        setting="low",
        messages=CHAT[:2],
        max_tokens=5,
    )
    log.close()
    done = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert [e.mode for e in done] == ["worker", "fast", "deep", "default", None]
    assert [e.setting for e in done] == ["low", "low", "high", "medium", "low"]
    efforts = [c.body["reasoning_effort"] for c in fn.calls]
    assert efforts == ["low", "low", "high", "medium", "low"]


@pytest.mark.asyncio
async def test_a_mode_of_qwen4_by_name_and_wrong_choices(tmp_path: Path, catalog: Catalog) -> None:
    body = build_body(catalog, "qwen4", None, CHAT[:2], 5, mode="worker")
    assert body["chat_template_kwargs"]["enable_thinking"] is False  # type: ignore[index]
    assert catalog.setting_of_mode("qwen4", "worker") == "off"
    with pytest.raises(ValueError):
        catalog.named_mode("glimmer", "builder")
    caller, log = _caller(tmp_path, _Fn(), catalog)
    kwargs = {"purpose": "t", "prompt_name": "n", "model": "glimmer", "messages": CHAT[:2]}
    with pytest.raises(ValueError):
        await caller.call(**kwargs, max_tokens=5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await caller.call(**kwargs, max_tokens=5, setting="low", mode="worker")  # type: ignore[arg-type]
    log.close()


# --------------------------------------------------------------------------- item 6: tokens
class _Post:
    """A fake HTTP function of the token counter."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, JsonValue]]] = []
        self.fail = fail

    async def __call__(self, path: str, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        self.calls.append((path, payload))
        if self.fail:
            raise OSError("refused")
        if path == "/apply-template":
            return {"prompt": "<rendered>" + json.dumps(payload["messages"])}
        content = payload["content"]
        assert isinstance(content, str)
        return {"tokens": list(range(len(content.split())))}


@pytest.mark.asyncio
async def test_the_counter_asks_the_server_and_marks_the_count_as_exact(catalog: Catalog) -> None:
    post = _Post()
    counter = ServerTokenCounter(post, catalog)
    text = await counter.count_text("glimmer", "one two three")
    assert (text.tokens, text.exact) == (3, True)
    assert post.calls[0][0] == "/tokenize"
    assert post.calls[0][1]["content"] == "one two three"
    chat = await counter.count("qwen4", CHAT, TOOLS)
    assert chat.exact is True and chat.tokens > 0
    paths = [p for p, _ in post.calls]
    assert paths[1:] == ["/apply-template", "/tokenize"]  # the template first, then the tokens
    assert post.calls[1][1]["tools"] == TOOLS
    assert post.calls[1][1]["messages"][3] == CHAT[3].to_wire()  # type: ignore[index]


@pytest.mark.asyncio
async def test_the_counter_falls_back_to_an_estimate_and_says_so(catalog: Catalog) -> None:
    counter = ServerTokenCounter(_Post(fail=True), catalog)
    text = await counter.count_text("glimmer", "x" * 30)
    assert (text.tokens, text.exact) == (10, False)
    chat = await counter.count("glimmer", CHAT, TOOLS)
    assert chat.exact is False
    assert chat.tokens == (await EstimateCounter().count("glimmer", CHAT, TOOLS)).tokens
    assert chat.tokens >= sum(est_message_tokens(m) for m in CHAT)


# --------------------------------------------------------------------------- item 7: hold
class _Sleeper:
    def __init__(self, actions: dict[int, object] | None = None) -> None:
        self.calls = 0
        self.actions = actions or {}

    async def __call__(self, _seconds: float) -> None:
        self.calls += 1
        action = self.actions.get(self.calls)
        if callable(action):
            action()


@pytest.mark.asyncio
async def test_a_driver_holds_between_arms_by_name(tmp_path: Path) -> None:
    log = EventLog.open(tmp_path, _clock)
    sleeper = _Sleeper({3: lambda: (tmp_path / "HOLD").unlink()})
    control = Control(tmp_path, log, sleep=sleeper, clock=_clock)
    await control.hold("arm-B/end")  # no HOLD file: it returns at once
    assert sleeper.calls == 0
    (tmp_path / "HOLD").write_text("")
    await control.hold("arm-B/end")
    assert sleeper.calls == 3
    stop = Control(
        tmp_path, log, sleep=_Sleeper({1: lambda: (tmp_path / "STOP").write_text("")}), clock=_clock
    )
    (tmp_path / "HOLD").write_text("")
    with pytest.raises(StopRun):
        await stop.hold("arm-C/end")
    log.close()
    states = [(e.signal, e.state, e.where) for e in read_events(tmp_path) if e.kind == "control"]
    assert states[:2] == [("HOLD", "seen", "arm-B/end"), ("HOLD", "released", "arm-B/end")]
    assert ("STOP", "seen", "arm-C/end") in states


# --------------------------------------------------------------------------- item 8: events
def test_the_step_of_the_prefix_cache_is_32_tokens() -> None:
    assert PREFIX_STEP == 32
    assert predicted_cached(22_500) == 22_496
    assert predicted_cached(31) == 0 and predicted_cached(32) == 32


def _result(tokens_in: int, cached: int, *, retried: int = 0, later: bool = False) -> CallResult:
    parts = (PartUsage(tokens_in=tokens_in, cached=cached, seconds=2.0, usage={}),)
    if later:  # a second part that found the first one in the cache
        parts = (
            *parts,
            PartUsage(tokens_in=tokens_in + 100, cached=tokens_in, seconds=1.0, usage={}),
        )
    return CallResult(
        text="", tokens_in=parts[-1].tokens_in, cached=parts[-1].cached, tokens_out=1, seconds=3.0,
        parts=parts, retried=retried, call_id="c1",
    )  # fmt: skip


def test_a_compaction_event_holds_in_cached_prediction_and_gap(tmp_path: Path) -> None:
    log = EventLog.open(tmp_path, _clock)
    event = record_compaction(
        log,
        _result(50_000, 22_400, later=True),
        case="long3",
        arm="B",
        n=1,
        first_changed_token=22_500,
        list_hash=log.blob("the list"),
    )
    log.close()
    # the first part counts: the later parts found the first one in the cache
    assert (event.tokens_in, event.cached) == (50_000, 22_400)
    assert event.predicted_cached == 22_496 and event.gap == 22_400 - 22_496
    assert event.read_again == (50_000 - 22_400) + 100  # in less cached, summed over the parts
    assert event.call_id == "c1" and event.estimate is False
    (stored,) = [e for e in read_events(tmp_path) if isinstance(e, Compaction)]
    assert stored == event and stored.seq == 1


def test_a_compaction_with_an_estimated_first_token_is_marked() -> None:
    event = Compaction(
        call_id="c", case="a", arm="B", n=1, tokens_in=10, cached=0, first_changed_token=None,
        predicted_cached=None, gap=None, read_again=10, estimate=True,
    )  # fmt: skip
    assert event.estimate and event.gap is None


def test_a_call_above_the_prediction_or_after_a_retry_or_a_restart_is_marked(
    tmp_path: Path,
) -> None:
    log = EventLog.open(tmp_path, _clock)
    assert mark_contamination(log, _result(1000, 992), predicted_cached=992) == ()  # on the mark
    assert mark_contamination(log, _result(1000, 900), predicted_cached=992) == ()  # below it
    above = mark_contamination(log, _result(1000, 1000), predicted_cached=992)
    assert [(e.reason, e.cached, e.predicted_cached) for e in above] == [
        ("cached_above_prediction", 1000, 992)
    ]
    retried = mark_contamination(log, _result(1000, 0, retried=1), predicted_cached=None)
    assert [e.reason for e in retried] == ["after_retry"]
    both = mark_contamination(
        log, _result(1000, 1000, retried=2), predicted_cached=992, restarted=True
    )
    assert [e.reason for e in both] == ["cached_above_prediction", "after_retry", "after_restart"]
    log.close()
    stored = [e for e in read_events(tmp_path) if isinstance(e, Contaminated)]
    assert len(stored) == 5 and stored[0].call_id == "c1"


@pytest.mark.asyncio
async def test_a_run_knows_that_it_was_taken_over(tmp_path: Path, catalog: Catalog) -> None:
    from scripts.lab.core.events import RunStarted
    from scripts.lab.core.run import Run

    def assemble(resumed: bool) -> Run:
        log = EventLog.open(tmp_path, _clock)
        log.emit(RunStarted(scenario="s", scenario_hash="h", commit="c", dry=True, resumed=resumed))
        control = Control(tmp_path, log, sleep=_nosleep, clock=_clock)
        caller = Caller(log, control, catalog, _Fn(), _nosleep)
        run = Run.assemble(tmp_path, log, control, caller, _clock)
        log.close()
        return run

    assert assemble(resumed=False).restarted is False
    assert assemble(resumed=True).restarted is True
