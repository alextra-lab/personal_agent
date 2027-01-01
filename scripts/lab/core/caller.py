"""The model caller of the lab: one gate, one record, reads in parts (FRE-2040).

Every request to a model goes through :meth:`Caller.call`, so no path skips the control files.
The caller reads a long prompt in parts of at most 40,000 new tokens, gates EACH request, and
writes one ``model_call`` event with the hashes of the prompt and the answer.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence

import httpx
import structlog

from scripts.lab.core.control import Control, SleepFn
from scripts.lab.core.events import EventLog, ModelCallDone, ModelCallFailed
from scripts.lab.core.wire import (
    PART_TOKENS,
    CallFn,
    CallResult,
    Catalog,
    Message,
    ModelName,
    WireCall,
    build_body,
    split_in_parts,
)

log = structlog.get_logger(__name__)
RETRIES = 3
RETRY_WAIT_S = 30.0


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
    """

    def __init__(
        self,
        events: EventLog,
        control: Control,
        catalog: Catalog,
        call_fn: CallFn,
        sleep: SleepFn,
        part_tokens: int = PART_TOKENS,
    ) -> None:
        """Hold the parts of the call path."""
        self._events = events
        self._control = control
        self._catalog = catalog
        self._call_fn = call_fn
        self._sleep = sleep
        self._part_tokens = part_tokens
        self.last_speed: dict[str, float] = {}

    async def call(
        self,
        *,
        purpose: str,
        prompt_name: str,
        model: ModelName,
        setting: str,
        messages: Sequence[Message],
        max_tokens: int,
        nonce: str | None = None,
    ) -> CallResult:
        """Send one prompt to a model and return its answer.

        Args:
            purpose: An internal tag for the record. It is not sent on the wire.
            prompt_name: The name of the prompt template, for the check of the rendered prompts.
            model: The model.
            setting: A setting from the catalog.
            messages: The prompt.
            max_tokens: The output cap.
            nonce: A marker line for the system message. Use one value for all the requests of
                one task run, so that the parts of a long prompt share the cache.

        Returns:
            The answer. ``seconds`` is the sum over the parts and the final request.

        Raises:
            StopRun: The owner's ``STOP`` file stands.
            CallFailed: The request failed on every attempt.
        """
        marker = nonce or new_nonce()
        prompt = with_nonce(messages, marker)
        prefixes = split_in_parts(prompt, self._part_tokens)
        call_id = uuid.uuid4().hex[:12]
        total = len(prefixes) + 1
        seconds = 0.0
        result: CallResult | None = None
        for index, part in enumerate([*prefixes, prompt]):
            last = index == len(prefixes)
            body = build_body(self._catalog, model, setting, part, max_tokens if last else 1)
            wire = WireCall(body=body, purpose=purpose, model=model, part=index, of_parts=total)
            result = await self._send(wire, call_id)
            seconds += result.seconds
        assert result is not None  # the loop runs at least once
        final = result.model_copy(update={"seconds": round(seconds, 3)})
        self._events.emit(
            ModelCallDone(
                call_id=call_id,
                purpose=purpose,
                prompt_name=prompt_name,
                model=model,
                setting=setting,
                prompt_hash=self._events.blob(
                    json.dumps([m.model_dump() for m in prompt], ensure_ascii=False)
                ),
                response_hash=self._events.blob(final.text),
                tokens_in=final.tokens_in,
                tokens_out=final.tokens_out,
                cached=final.cached,
                seconds=final.seconds,
                ttfb=final.ttfb,
                tok_per_s=final.tok_per_s,
                finish=final.finish,
                nonce=marker,
                parts=total,
            )
        )
        if final.tok_per_s:
            self.last_speed[model] = final.tok_per_s
        return final

    async def _send(self, wire: WireCall, call_id: str) -> CallResult:
        error = "no attempt"
        for attempt in range(1, RETRIES + 1):
            await self._control.before_call(wire.purpose)
            try:
                return await self._call_fn(wire)
            except (RuntimeError, OSError, ValueError, httpx.HTTPError) as exc:
                error = f"{type(exc).__name__}: {exc}"[:300]
                log.warning("lab_call_failed", purpose=wire.purpose, attempt=attempt)
                self._events.emit(
                    ModelCallFailed(
                        call_id=call_id, purpose=wire.purpose, model=wire.model, error=error
                    )
                )
                if attempt < RETRIES:
                    await self._sleep(RETRY_WAIT_S)
        raise CallFailed(error)
