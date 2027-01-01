"""A token counter for the lab (FRE-2040, stage 4a).

A driver needs the true token count of a prompt: the trigger of a compaction, the first changed
token and the tokens of a turn all depend on it. The estimate of the lab (three characters for a
token) runs high and is not good enough for those.

The counter asks the model server: ``/apply-template`` renders the messages (and the tools) with
the served chat template, and ``/tokenize`` counts the text. When the server refuses, or cannot
be reached, the count falls back to the estimate, and the result says ``exact=False``. A report
must show that mark. Seshat's router on the VPS refuses both paths with HTTP 403 (FRE-1615), so
the counter works only where the server answers them.

The HTTP function is injected. Tests pass a fake.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Protocol

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, JsonValue

from scripts.lab.core.wire import (
    Catalog,
    Message,
    ModelName,
    est_message_tokens,
    est_tokens,
    plain_origin,
)

log = structlog.get_logger(__name__)


class TokenCount(BaseModel):
    """A count of tokens. ``exact`` is False for an estimate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tokens: int
    exact: bool


class PostFn(Protocol):
    """Sends one JSON request to a path of the model server and returns the JSON answer."""

    async def __call__(self, path: str, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """POST ``payload`` to ``path`` and return the parsed answer."""
        ...


class TokenCounter(Protocol):
    """Counts the tokens of a text or of a request."""

    async def count_text(self, model: ModelName, text: str) -> TokenCount:
        """Count the tokens of a plain text."""
        ...

    async def count(
        self,
        model: ModelName,
        messages: Sequence[Message],
        tools: Sequence[Mapping[str, JsonValue]] | None = None,
    ) -> TokenCount:
        """Count the tokens of the prompt that a request with these messages and tools renders."""
        ...


class EstimateCounter:
    """The fallback: an estimate that runs high. It never says ``exact``."""

    async def count_text(self, model: ModelName, text: str) -> TokenCount:
        """Estimate the tokens of a text."""
        return TokenCount(tokens=est_tokens(text), exact=False)

    async def count(
        self,
        model: ModelName,
        messages: Sequence[Message],
        tools: Sequence[Mapping[str, JsonValue]] | None = None,
    ) -> TokenCount:
        """Estimate the tokens of the messages and the tools."""
        total = sum(est_message_tokens(m) for m in messages)
        if tools:
            total += est_tokens(json.dumps(list(tools), ensure_ascii=False))
        return TokenCount(tokens=total, exact=False)


class ServerTokenCounter:
    """Counts with the model server, and falls back to the estimate when it cannot.

    Args:
        post: The injected HTTP function.
        catalog: The catalog, for the model ids.
        fallback: The counter for a refused or failed request.
    """

    def __init__(
        self, post: PostFn, catalog: Catalog, fallback: TokenCounter | None = None
    ) -> None:
        """Hold the parts."""
        self._post = post
        self._catalog = catalog
        self._fallback: TokenCounter = fallback or EstimateCounter()
        self._warned = False

    def _warn(self, exc: Exception) -> None:
        if not self._warned:
            self._warned = True
            log.warning("lab_token_count_fell_back_to_estimate", error=type(exc).__name__)

    async def _tokenize(self, model: ModelName, text: str, *, special: bool) -> int:
        payload: dict[str, JsonValue] = {
            "model": self._catalog.definition(model).id,
            "content": text,
            "add_special": special,
            "parse_special": True,
        }
        answer = await self._post("/tokenize", payload)
        tokens = answer["tokens"]
        if not isinstance(tokens, list):
            raise ValueError("the tokenize answer has no token list")
        return len(tokens)

    async def count_text(self, model: ModelName, text: str) -> TokenCount:
        """Count a plain text with the server, or estimate it."""
        try:
            return TokenCount(tokens=await self._tokenize(model, text, special=True), exact=True)
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            self._warn(exc)
            return await self._fallback.count_text(model, text)

    async def count(
        self,
        model: ModelName,
        messages: Sequence[Message],
        tools: Sequence[Mapping[str, JsonValue]] | None = None,
    ) -> TokenCount:
        """Render the request with the served template, then count the text."""
        payload: dict[str, JsonValue] = {
            "model": self._catalog.definition(model).id,
            "messages": [m.to_wire() for m in messages],
        }
        if tools is not None:
            payload["tools"] = [dict(t) for t in tools]
        try:
            rendered = (await self._post("/apply-template", payload))["prompt"]
            if not isinstance(rendered, str):
                raise ValueError("the template answer has no prompt text")
            # The template writes its own special tokens, so none are added here.
            return TokenCount(
                tokens=await self._tokenize(model, rendered, special=False), exact=True
            )
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            self._warn(exc)
            return await self._fallback.count(model, messages, tools)


class HttpPostFn:
    """Posts JSON to a path of the model server. A real run passes it to the counter.

    Args:
        server: The origin of the server, without ``/v1``. It comes from ``--server``.
        timeout_s: The time limit of one request.
    """

    def __init__(self, server: str, timeout_s: float = 120.0) -> None:
        """Check the origin.

        Raises:
            ValueError: The address is not a plain http or https origin.
        """
        self._origin = plain_origin(server)
        self._timeout = timeout_s

    async def __call__(self, path: str, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """POST the payload and return the JSON object of the answer.

        Raises:
            httpx.HTTPStatusError: The server refused (HTTP 403 on some routers).
            ValueError: The answer is not a JSON object.
        """
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(f"{self._origin}{path}", json=payload)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("the answer is not a JSON object")
        return data
