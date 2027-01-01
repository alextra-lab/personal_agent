"""The model caller of the lab: one gate, one record, reads in parts (FRE-2040).

Every request to a model goes through :meth:`Caller.call`, so no path skips the control files.
The caller reads a long prompt in parts of at most ``part_tokens`` new tokens (40,000 by
default), gates EACH request, and writes one ``model_call`` event with the hashes of the prompt
and the answer.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from typing import Literal

import httpx
import structlog
from pydantic import JsonValue

from scripts.lab.core.control import Control, SleepFn
from scripts.lab.core.cooling import TEST_MAX_TOKENS, TEST_PROMPT, TEST_PURPOSE, Cooler
from scripts.lab.core.events import EventLog, ModelCallDone, ModelCallFailed, PartRecord
from scripts.lab.core.wire import (
    PART_TOKENS,
    CallFn,
    CallResult,
    Catalog,
    Message,
    ModelName,
    PartUsage,
    WireCall,
    build_body,
    split_in_parts,
)

log = structlog.get_logger(__name__)
RETRIES = 2  # retries after the first attempt, so three attempts in all
RETRY_WAIT_S = 30.0
USAGE_INLINE_CHARS = 2_000
REASONING_INLINE_CHARS = 2_000
Marker = Literal["new", "none"] | str


class CallFailed(RuntimeError):
    """A request failed on every attempt. The run stops, and a second start goes on."""


def new_nonce() -> str:
    """Return a random marker line, so that the cache of the server starts empty."""
    return uuid.uuid4().hex[:16]


def with_nonce(messages: Sequence[Message], nonce: str) -> list[Message]:
    """Put a random first line into the system message (or add a system message)."""
    marker = f"[run marker {nonce}]"
    if messages and messages[0].role == "system":
        first = Message(role="system", content=f"{marker}\n{messages[0].content}")
        return [first, *messages[1:]]
    return [Message(role="system", content=marker), *messages]


class Caller:
    """Sends requests through the control gate and records them.

    Args:
        events: The event log.
        control: The control files of the run.
        catalog: The catalog with the two models.
        call_fn: The injected call function.
        sleep: Async sleep for the retry wait.
        part_tokens: The most new tokens that one request may add.
        cooler: The cooling rests. ``None`` means no rests.
    """

    def __init__(
        self,
        events: EventLog,
        control: Control,
        catalog: Catalog,
        call_fn: CallFn,
        sleep: SleepFn,
        part_tokens: int = PART_TOKENS,
        cooler: Cooler | None = None,
    ) -> None:
        """Hold the parts of the call path."""
        self._events = events
        self._control = control
        self._catalog = catalog
        self._call_fn = call_fn
        self._sleep = sleep
        self._part_tokens = part_tokens
        self._cooler = cooler
        self.last_speed: dict[str, float] = {}

    async def call(
        self,
        *,
        purpose: str,
        prompt_name: str,
        model: ModelName,
        setting: str | None = None,
        messages: Sequence[Message],
        max_tokens: int,
        marker: Marker = "new",
        retries: int = RETRIES,
        temperature: float | None = None,
        mode: str | None = None,
        tools: Sequence[Mapping[str, JsonValue]] | None = None,
    ) -> CallResult:
        """Send one prompt to a model and return its answer.

        Args:
            purpose: An internal tag for the record. It is not sent on the wire.
            prompt_name: The name of the prompt template, for the check of the rendered prompts.
            model: The model.
            setting: A setting from the catalog (an effort, or ``off``). Give it, or ``mode``.
            messages: The prompt. Assistant messages can carry tool calls and reasoning, and
                ``tool`` messages carry their results.
            max_tokens: The output cap.
            marker: ``"new"`` puts a random marker line first, so that the cache of the server
                starts empty. ``"none"`` sends the messages as they are. Any other string is
                used as the marker, so that calls with the same string share the cache.
            retries: Retries after a failed first attempt. ``0`` makes one attempt.
            temperature: Replaces the temperature of the catalog mode. It is recorded.
            mode: The name of a catalog mode (``worker``, ``fast``, ``default``, ``deep``, ...).
                It takes the place of ``setting`` and is recorded by name.
            tools: The tool definitions. They go into every request of the call, after the
                messages, and the record keeps them by hash.

        Returns:
            The answer. ``seconds`` is the sum over the parts and the final request. ``parts``
            holds the usage of each request, the last one included. ``tokens_read`` is the sum
            of in less cached.

        Raises:
            ValueError: Both or neither of ``setting`` and ``mode`` is given.
            StopRun: The owner's ``STOP`` file stands.
            CallFailed: The request failed on every attempt.
        """
        if (setting is None) == (mode is None):
            raise ValueError("give either a setting or a mode name")
        used_setting = (
            setting if setting is not None else self._catalog.setting_of_mode(model, mode or "")
        )
        is_test = purpose.startswith(TEST_PURPOSE)
        if self._cooler is not None and not is_test:
            due = self._cooler.take_test()
            if due is not None:
                await self.call(
                    purpose=f"{TEST_PURPOSE}:{due}",
                    prompt_name=TEST_PURPOSE,
                    model=due,
                    setting=self._catalog.settings(due)[0],
                    messages=[Message(role="user", content=TEST_PROMPT)],
                    max_tokens=TEST_MAX_TOKENS,
                )
        used = "" if marker == "none" else (new_nonce() if marker == "new" else marker)
        prompt = list(messages) if marker == "none" else with_nonce(messages, used)
        prefixes = split_in_parts(prompt, self._part_tokens)
        call_id = uuid.uuid4().hex[:12]
        total = len(prefixes) + 1
        usages: list[PartUsage] = []
        result: CallResult | None = None
        failed = 0
        for index, part in enumerate([*prefixes, prompt]):
            last = index == len(prefixes)
            body = build_body(
                self._catalog,
                model,
                setting,
                part,
                max_tokens if last else 1,
                temperature,
                tools=tools,
                mode=mode,
            )
            wire = WireCall(body=body, purpose=purpose, model=model, part=index, of_parts=total)
            result, tries = await self._send(wire, call_id, retries)
            failed += tries
            usages.append(
                PartUsage(
                    tokens_in=result.tokens_in,
                    cached=result.cached,
                    seconds=result.seconds,
                    ttft=result.ttft,
                    usage=result.usage,
                )
            )
        assert result is not None  # the loop runs at least once
        final = result.model_copy(
            update={
                "seconds": round(sum(u.seconds for u in usages), 3),
                "parts": tuple(usages),
                "retried": failed,
                "call_id": call_id,
            }
        )
        usage_text = json.dumps(final.usage, ensure_ascii=False, sort_keys=True)
        inline = len(usage_text) <= USAGE_INLINE_CHARS
        reasoning_inline = len(final.reasoning) <= REASONING_INLINE_CHARS
        self._events.emit(
            ModelCallDone(
                call_id=call_id,
                purpose=purpose,
                prompt_name=prompt_name,
                model=model,
                setting=used_setting,
                prompt_hash=self._events.blob(
                    json.dumps([m.to_wire() for m in prompt], ensure_ascii=False)
                ),
                response_hash=self._events.blob(final.text),
                tokens_in=final.tokens_in,
                tokens_out=final.tokens_out,
                cached=final.cached,
                seconds=final.seconds,
                ttfb=final.ttfb,
                tok_per_s=final.tok_per_s,
                finish=final.finish,
                nonce=used,
                parts=total,
                retried=failed,
                temperature=temperature,
                usage=final.usage if inline else None,
                usage_hash=None if inline else self._events.blob(usage_text),
                mode=mode,
                ttft=final.ttft,
                tokens_read=final.tokens_read,
                parts_usage=tuple(self._part_record(u) for u in usages),
                reasoning_chars=final.reasoning_chars,
                reasoning=final.reasoning if reasoning_inline else None,
                reasoning_hash=None if reasoning_inline else self._events.blob(final.reasoning),
                tool_call_names=tuple(c.name for c in final.tool_calls),
                tool_calls_hash=(
                    self._events.blob(
                        json.dumps([c.to_wire() for c in final.tool_calls], ensure_ascii=False)
                    )
                    if final.tool_calls
                    else None
                ),
                tools_hash=(
                    self._events.blob(json.dumps(tools, ensure_ascii=False))
                    if tools is not None
                    else None
                ),
            )
        )
        if is_test:
            return final
        if final.tok_per_s:
            self.last_speed[model] = final.tok_per_s
        if self._cooler is not None:
            await self._cooler.after_call(model, final)
        return final

    def _part_record(self, part: PartUsage) -> PartRecord:
        """Make the record of one request: the raw usage inline, or by hash when it is large."""
        text = json.dumps(part.usage, ensure_ascii=False, sort_keys=True)
        inline = len(text) <= USAGE_INLINE_CHARS
        return PartRecord(
            tokens_in=part.tokens_in,
            cached=part.cached,
            seconds=part.seconds,
            ttft=part.ttft,
            usage=part.usage if inline else None,
            usage_hash=None if inline else self._events.blob(text),
        )

    async def _send(self, wire: WireCall, call_id: str, retries: int) -> tuple[CallResult, int]:
        """Send one request. Returns the result and the number of failed attempts before it."""
        error = "no attempt"
        for attempt in range(retries + 1):
            await self._control.before_call(wire.purpose)
            try:
                return await self._call_fn(wire), attempt
            except (RuntimeError, OSError, ValueError, httpx.HTTPError) as exc:
                error = f"{type(exc).__name__}: {exc}"[:300]
                log.warning("lab_call_failed", purpose=wire.purpose, attempt=attempt + 1)
                self._events.emit(
                    ModelCallFailed(
                        call_id=call_id, purpose=wire.purpose, model=wire.model, error=error
                    )
                )
                if attempt < retries:
                    await self._sleep(RETRY_WAIT_S)
        raise CallFailed(error)
