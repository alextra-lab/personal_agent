"""Tests for the wire forms and the caller of the model lab (FRE-2040)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import JsonValue
from scripts.lab.core.caller import Caller, CallFailed
from scripts.lab.core.control import Control, StopRun
from scripts.lab.core.events import EventLog, ModelCallDone, ModelCallFailed, read_blob, read_events
from scripts.lab.core.wire import (
    THINKING_OFF,
    CallResult,
    Catalog,
    HttpCallFn,
    Message,
    ModelName,
    WireCall,
    build_body,
    est_tokens,
    parse_stream,
)

from personal_agent.config import settings
from personal_agent.llm_client.litellm_client import (
    _dialect_params,
    declared_chat_template_kwargs,
)
from personal_agent.llm_client.models import Dialect

MESSAGES = [Message(role="system", content="s"), Message(role="user", content="hello")]


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog()


def _flat_client_body(catalog: Catalog, name: str, setting: str) -> dict[str, object]:
    """The keys that the Seshat client puts on the wire for this mode, flattened."""
    params = dict(_dialect_params(catalog.dialect(name), catalog.mode(name, setting)))  # type: ignore[arg-type]
    extra = params.pop("extra_body", {})
    return {**params, **extra}


def test_qwen4_sends_the_whole_template_kwargs_on_every_request(catalog: Catalog) -> None:
    dialect = catalog.dialect("qwen4")
    assert dialect is Dialect.LLAMACPP_QWEN4
    for setting in catalog.settings("qwen4"):
        body = build_body(catalog, "qwen4", setting, MESSAGES, 100)
        mode = catalog.mode("qwen4", setting)
        assert body["chat_template_kwargs"] == declared_chat_template_kwargs(dialect, mode)
        kwargs = body["chat_template_kwargs"]
        assert isinstance(kwargs, dict)
        assert "enable_thinking" in kwargs and "preserve_thinking" in kwargs
        assert kwargs["preserve_thinking"] == (
            settings.conversation_keep_tool_results if setting != THINKING_OFF else False
        )
        # the effort lives inside the template kwargs, and never at the top level
        assert "reasoning_effort" not in body
        assert body["model"] == catalog.definition("qwen4").id
        assert body["stream"] is True and body["max_tokens"] == 100
        assert body["cache_prompt"] is True
        assert body["top_k"] == mode.top_k and body["min_p"] == mode.min_p
        assert body["temperature"] == mode.temperature and body["top_p"] == mode.top_p
        assert body["presence_penalty"] == mode.presence_penalty


def test_qwen4_thinking_off_has_no_effort_and_thinking_on_has_one(catalog: Catalog) -> None:
    off = build_body(catalog, "qwen4", THINKING_OFF, MESSAGES, 100)["chat_template_kwargs"]
    on = build_body(catalog, "qwen4", "high", MESSAGES, 100)["chat_template_kwargs"]
    assert isinstance(off, dict) and isinstance(on, dict)
    assert off["enable_thinking"] is False and "reasoning_effort" not in off
    assert on["enable_thinking"] is True and on["reasoning_effort"] == "high"


def test_glimmer_sends_the_effort_at_the_top_level_and_no_penalty(catalog: Catalog) -> None:
    assert catalog.dialect("glimmer") is Dialect.SPLASH_GLIMMER
    for setting in catalog.settings("glimmer"):
        body = build_body(catalog, "glimmer", setting, MESSAGES, 100)
        mode = catalog.mode("glimmer", setting)
        assert body["reasoning_effort"] == setting == mode.reasoning_effort
        assert body["top_k"] == mode.top_k
        for forbidden in (
            "chat_template_kwargs",
            "cache_prompt",
            "min_p",
            "presence_penalty",
            "frequency_penalty",
            "repetition_penalty",
        ):
            assert forbidden not in body


@pytest.mark.parametrize("name", ["glimmer", "qwen4"])
def test_the_body_follows_the_keys_of_the_seshat_client(catalog: Catalog, name: ModelName) -> None:
    """Drift guard: every key that the client sends for the mode is in the lab body, as equal."""
    for setting in catalog.settings(name):
        body = build_body(catalog, name, setting, MESSAGES, 100)
        client = _flat_client_body(catalog, name, setting)
        for key, value in client.items():
            wire_key = key
            assert body.get(wire_key) == value, (name, setting, key)


def test_settings_come_from_catalog_fields(catalog: Catalog) -> None:
    assert catalog.settings("glimmer") == ("low", "medium", "high")
    assert catalog.settings("qwen4")[0] == THINKING_OFF
    assert "builder" not in " ".join(catalog.settings("qwen4"))
    assert catalog.thinking_setting("qwen4", thinking=False) == THINKING_OFF
    assert catalog.thinking_setting("glimmer", thinking=False) == "low"
    assert catalog.thinking_setting("glimmer", thinking=True) == "medium"
    with pytest.raises(ValueError):
        catalog.mode("glimmer", "xhigh")


def test_the_server_address_must_be_a_plain_origin() -> None:
    HttpCallFn("http://127.0.0.1:1")
    for bad in ("ftp://host", "http://user:pw@host", "http://host/v1", "http://host?x=1", ""):
        with pytest.raises(ValueError):
            HttpCallFn(bad)


def test_parse_stream_reads_text_usage_and_speed() -> None:
    lines = [
        'data: {"choices": [{"delta": {"reasoning_content": "abc"}}]}',
        'data: {"choices": [{"delta": {"content": "Hi "}}]}',
        'data: {"choices": [{"delta": {"content": "there"}, "finish_reason": "stop"}], '
        '"usage": {"prompt_tokens": 50, "completion_tokens": 20, '
        '"prompt_tokens_details": {"cached_tokens": 5}}}',
        "data: [DONE]",
    ]
    result = parse_stream(lines, seconds=2.0, ttfb=0.5, stamps=[1.0, 1.2, 1.4, 1.5])
    assert result.text == "Hi there" and result.reasoning_chars == 3
    assert (result.tokens_in, result.tokens_out, result.cached) == (50, 20, 5)
    assert result.tok_per_s == 20.0
    with pytest.raises(RuntimeError):
        parse_stream(['data: {"choices": [{"delta": {"content": "x"}}]}'], seconds=1, ttfb=0)
    with pytest.raises(RuntimeError):
        parse_stream(['data: {"error": "boom"}'], seconds=1, ttfb=0)


# --------------------------------------------------------------------------- the caller
def _clock() -> datetime:
    return datetime(2027, 1, 1, tzinfo=UTC)


class _Recorder:
    def __init__(self, fail_first: int = 0, on_call: object = None) -> None:
        self.calls: list[WireCall] = []
        self.fail_first = fail_first
        self.on_call = on_call

    async def __call__(self, call: WireCall) -> CallResult:
        self.calls.append(call)
        if callable(self.on_call):
            self.on_call(len(self.calls))
        if len(self.calls) <= self.fail_first:
            raise RuntimeError("boom")
        return CallResult(text="ok", tokens_in=10, tokens_out=2, seconds=1.0, ttfb=0.5)


async def _nosleep(_s: float) -> None:
    return None


def _caller(
    tmp_path: Path, fn: _Recorder, catalog: Catalog, part: int = 40_000
) -> tuple[Caller, EventLog]:
    log = EventLog.open(tmp_path, _clock)
    control = Control(tmp_path, log, sleep=_nosleep, clock=_clock)
    return Caller(log, control, catalog, fn, _nosleep, part_tokens=part), log


def _prompt_tokens(call: WireCall) -> int:
    messages = call.body["messages"]
    assert isinstance(messages, list)
    return sum(est_tokens(str(m["content"])) for m in messages if isinstance(m, dict))


def _messages(call: WireCall) -> list[JsonValue]:
    messages = call.body["messages"]
    assert isinstance(messages, list)
    return messages


@pytest.mark.asyncio
async def test_a_long_prompt_is_read_in_parts_with_one_marker_and_each_part_is_gated(
    tmp_path: Path, catalog: Catalog
) -> None:
    body = "\n".join("line " + "x" * 90 for _ in range(3000))
    fn = _Recorder()
    caller, log = _caller(tmp_path, fn, catalog, part=10_000)
    result = await caller.call(
        purpose="t",
        prompt_name="n",
        model="glimmer",
        setting="low",
        messages=[Message(role="user", content=body)],
        max_tokens=50,
    )
    log.close()
    assert len(fn.calls) >= 3
    assert [c.part for c in fn.calls] == list(range(len(fn.calls)))
    assert all(c.of_parts == len(fn.calls) for c in fn.calls)
    assert [c.body["max_tokens"] for c in fn.calls[:-1]] == [1] * (len(fn.calls) - 1)
    assert fn.calls[-1].body["max_tokens"] == 50
    markers = {json.dumps(_messages(c)[0]) for c in fn.calls}
    assert len(markers) == 1  # one random first line for all the parts of one call
    sizes = [_prompt_tokens(c) for c in fn.calls]
    assert all(b - a <= 10_000 for a, b in zip([0, *sizes], sizes, strict=False))
    assert result.seconds == len(fn.calls) * 1.0
    (done,) = [e for e in read_events(tmp_path) if isinstance(e, ModelCallDone)]
    assert done.parts == len(fn.calls) and done.tokens_in == 10
    assert read_blob(tmp_path, done.response_hash) == "ok"


@pytest.mark.asyncio
async def test_two_calls_get_two_different_markers(tmp_path: Path, catalog: Catalog) -> None:
    fn = _Recorder()
    caller, log = _caller(tmp_path, fn, catalog)
    for _ in range(2):
        await caller.call(
            purpose="t",
            prompt_name="n",
            model="qwen4",
            setting="off",
            messages=MESSAGES,
            max_tokens=5,
        )
    log.close()
    first, second = (_messages(c)[0] for c in fn.calls)
    assert first != second


@pytest.mark.asyncio
async def test_stop_is_checked_before_each_part_not_only_the_first(
    tmp_path: Path, catalog: Catalog
) -> None:
    body = "\n".join("line " + "x" * 90 for _ in range(3000))
    fn = _Recorder(on_call=lambda n: (tmp_path / "STOP").write_text("") if n == 1 else None)
    caller, log = _caller(tmp_path, fn, catalog, part=10_000)
    with pytest.raises(StopRun):
        await caller.call(
            purpose="t",
            prompt_name="n",
            model="glimmer",
            setting="low",
            messages=[Message(role="user", content=body)],
            max_tokens=50,
        )
    log.close()
    assert len(fn.calls) == 1


@pytest.mark.asyncio
async def test_a_failed_request_is_tried_again_and_then_fails_loudly(
    tmp_path: Path, catalog: Catalog
) -> None:
    fn = _Recorder(fail_first=2)
    caller, log = _caller(tmp_path, fn, catalog)
    result = await caller.call(
        purpose="t", prompt_name="n", model="qwen4", setting="off", messages=MESSAGES, max_tokens=5
    )
    assert result.text == "ok" and len(fn.calls) == 3
    worse = _Recorder(fail_first=9)
    caller2 = Caller(
        log, Control(tmp_path, log, sleep=_nosleep, clock=_clock), catalog, worse, _nosleep
    )
    with pytest.raises(CallFailed):
        await caller2.call(
            purpose="t",
            prompt_name="n",
            model="qwen4",
            setting="off",
            messages=MESSAGES,
            max_tokens=5,
        )
    log.close()
    assert sum(isinstance(e, ModelCallFailed) for e in read_events(tmp_path)) == 5
