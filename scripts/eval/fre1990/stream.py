"""Send one streaming chat request and measure it (FRE-1990).

The measuring tools take a ``Sender``: a function from a wire body and a session id to a
:class:`RequestStats`. The command-line tools build one with :func:`http_sender` and wrap it so
that it waits while Seshat works. The tests pass a fake model.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass(frozen=True)
class RequestStats:
    """What one request measured.

    Attributes:
        prompt_tokens: The size of the prompt, as the server counted it.
        cached_tokens: The prompt tokens that the server reused.
        completion_tokens: The generated tokens.
        ttft_s: Seconds from the send to the first generated token, thinking included.
        ttft_content_s: Seconds to the first token of the visible answer, or ``None``.
        total_s: Seconds from the send to the end of the stream.
        prefill_ms: The server's own prefill time, or ``None`` when the server reports none.
        content: The visible answer.
        reasoning: The reasoning text.
        finish_reason: The finish reason of the last choice.
        waited_s: Seconds that the polite wrapper waited before the send.
    """

    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    ttft_s: float | None
    ttft_content_s: float | None
    total_s: float
    prefill_ms: float | None
    content: str
    reasoning: str
    finish_reason: str | None
    waited_s: float = 0.0

    @property
    def uncached_tokens(self) -> int:
        """The prompt tokens that the server had to read again."""
        return max(0, self.prompt_tokens - self.cached_tokens)


Sender = Callable[[dict[str, Any], str], RequestStats]


def parse_stream(lines: Any, started: float) -> RequestStats:
    """Read the server-sent events of one stream.

    Args:
        lines: An iterable of text lines.
        started: The ``time.monotonic()`` value of the send.

    Returns:
        The measured request.
    """
    content: list[str] = []
    reasoning: list[str] = []
    usage: dict[str, Any] = {}
    timings: dict[str, Any] = {}
    first: float | None = None
    first_content: float | None = None
    finish: str | None = None
    for raw in lines:
        line = raw.strip() if isinstance(raw, str) else raw.decode("utf-8", "replace").strip()
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        event = json.loads(line[6:])
        usage = event.get("usage") or usage
        timings = event.get("timings") or timings
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or {}
            finish = choice.get("finish_reason") or finish
            text = delta.get("content") or ""
            thought = delta.get("reasoning_content") or ""
            now = time.monotonic()
            if (text or thought or delta.get("tool_calls")) and first is None:
                first = now
            if text and first_content is None:
                first_content = now
            content.append(text)
            reasoning.append(thought)
    ended = time.monotonic()
    details = usage.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens")
    if cached is None:
        cached = timings.get("cache_n") or 0
    prefill = timings.get("prompt_ms")
    return RequestStats(
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        cached_tokens=int(cached or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        ttft_s=None if first is None else first - started,
        ttft_content_s=None if first_content is None else first_content - started,
        total_s=ended - started,
        prefill_ms=None if prefill is None else float(prefill),
        content="".join(content).strip(),
        reasoning="".join(reasoning).strip(),
        finish_reason=finish,
    )


def http_sender(url: str, *, read_timeout_s: float = 900.0) -> Sender:
    """Build a sender that posts to a chat-completions URL.

    Args:
        url: The full chat-completions URL.
        read_timeout_s: The read timeout of one request.

    Returns:
        The sender. It sets ``X-Session-Id`` to the session id, as the service does.
    """

    def _send(body: dict[str, Any], session_id: str) -> RequestStats:
        started = time.monotonic()
        timeout = httpx.Timeout(connect=10.0, read=read_timeout_s, write=60.0, pool=10.0)
        headers = {"Content-Type": "application/json", "X-Session-Id": session_id}
        with httpx.Client(timeout=timeout) as client:
            with client.stream("POST", url, json=body, headers=headers) as response:
                response.raise_for_status()
                return parse_stream(response.iter_lines(), started)

    return _send
