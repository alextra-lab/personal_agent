"""The wire forms of the two local models and the call function of the lab (FRE-2040).

The body of a request comes from the catalog fields of ``config/models.yaml``, never from its
comments, and it follows the form that the Seshat client sends:

* Qwen4 (``llamacpp_qwen4``) needs the whole ``chat_template_kwargs`` set on EVERY request,
  or its template answers HTTP 500. The set comes from the public
  ``declared_chat_template_kwargs``. ``top_k``, ``min_p`` and ``cache_prompt`` are top-level
  keys, as the SDK flattens ``extra_body`` onto the wire.
* Glimmer (``splash_glimmer``) needs ``reasoning_effort`` at the top level and sends no
  penalty, no ``min_p``, no ``chat_template_kwargs`` and no ``cache_prompt``.

The call function is injected. Tests and the dry run pass a fake. A real run passes
:class:`HttpCallFn`, which streams from the address that the caller gives.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Sequence
from typing import Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from scripts.lab.core import isolation

# No Seshat module is imported before the test environment stands (FRE-375).
isolation.apply()

from personal_agent.config import load_model_config  # noqa: E402
from personal_agent.llm_client.litellm_client import declared_chat_template_kwargs  # noqa: E402
from personal_agent.llm_client.models import Dialect, ModelDefinition, ModeSpec  # noqa: E402

ModelName = Literal["glimmer", "qwen4"]
MODEL_NAMES: tuple[ModelName, ...] = ("glimmer", "qwen4")
CATALOG_KEYS: dict[ModelName, str] = {"glimmer": "muse-glimmer-1.5", "qwen4": "qwen4-35b-a3b"}
EFFORT_LADDER = ("low", "medium", "high", "xhigh")
# Slm_server, 2026-12-24: a request with 70,000 new tokens can restart the engine.
PART_TOKENS = 40_000
THINKING_OFF = "off"


class Message(BaseModel):
    """One chat message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str


class CallResult(BaseModel):
    """What one request gave back, with its measured cost."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    reasoning_chars: int = 0
    tokens_in: int
    tokens_out: int
    cached: int = 0
    seconds: float
    ttfb: float = 0.0
    finish: str = "stop"
    usage: dict[str, JsonValue] = Field(default_factory=dict)

    @property
    def tok_per_s(self) -> float:
        """Output tokens for each second after the first token."""
        span = self.seconds - self.ttfb
        return round(self.tokens_out / span, 2) if span > 0 and self.tokens_out else 0.0


class WireCall(BaseModel):
    """One request as the call function gets it. Only ``body`` goes on the wire."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    body: dict[str, JsonValue]
    purpose: str
    model: ModelName
    part: int = 0
    of_parts: int = 1


class CallFn(Protocol):
    """Sends one request to a model and returns its answer."""

    async def __call__(self, call: WireCall) -> CallResult:
        """Send ``call.body`` and return the result."""
        ...


def est_tokens(text: str) -> int:
    """Estimate a token count. It runs high on purpose (three characters for a token)."""
    return math.ceil(len(text) / 3)


class Catalog:
    """The two local deployments of the catalog, with their dialects.

    Args:
        keys: The catalog key of each model name.
    """

    def __init__(self, keys: dict[ModelName, str] | None = None) -> None:
        """Load ``config/models.yaml`` and resolve both deployments."""
        config = load_model_config()
        self._defs: dict[ModelName, ModelDefinition] = {}
        self._dialects: dict[ModelName, Dialect] = {}
        for name, key in (keys or CATALOG_KEYS).items():
            definition = config.models[key]
            dialect = definition.resolve_dialect(config.providers.get(definition.provider or ""))
            if dialect not in (Dialect.LLAMACPP_QWEN4, Dialect.SPLASH_GLIMMER):
                raise ValueError(f"{name}: the lab knows no wire form for dialect {dialect}")
            self._defs[name] = definition
            self._dialects[name] = dialect

    def definition(self, name: ModelName) -> ModelDefinition:
        """Return the catalog entry of a model."""
        return self._defs[name]

    def dialect(self, name: ModelName) -> Dialect:
        """Return the wire dialect of a model."""
        return self._dialects[name]

    def settings(self, name: ModelName) -> tuple[str, ...]:
        """Return the settings that a request may choose, from the catalog modes.

        Glimmer has an effort. Qwen4 has thinking off, or an effort with thinking on. The
        ``builder`` mode of Qwen4 is left out, because it has a thinking budget.
        """
        efforts = {
            mode.reasoning_effort
            for mode in self._defs[name].modes.values()
            if mode.reasoning_effort and mode.thinking_budget_tokens is None
        }
        ordered = tuple(e for e in EFFORT_LADDER if e in efforts)
        if self._dialects[name] is Dialect.LLAMACPP_QWEN4:
            off = any(m.enable_thinking is False for m in self._defs[name].modes.values())
            return ((THINKING_OFF,) if off else ()) + ordered
        return ordered

    def mode(self, name: ModelName, setting: str) -> ModeSpec:
        """Return the catalog mode for a setting.

        Raises:
            ValueError: No mode of the catalog has this setting.
        """
        definition = self._defs[name]
        qwen4 = self._dialects[name] is Dialect.LLAMACPP_QWEN4
        for mode_name, mode in definition.modes.items():
            if mode.thinking_budget_tokens is not None:
                continue
            if qwen4 and setting == THINKING_OFF and mode.enable_thinking is False:
                return definition.modes[mode_name]
            if mode.reasoning_effort == setting and (not qwen4 or mode.enable_thinking):
                return definition.modes[mode_name]
        raise ValueError(f"{name} has no mode for setting {setting!r}")

    def thinking_setting(self, name: ModelName, *, thinking: bool) -> str:
        """Map the ``thinking`` flag of a plan step to a setting.

        Qwen4: true is the effort of its default mode, false is ``off``. Glimmer cannot turn
        its thinking off: true is the effort of its default mode, false is its lowest effort.
        """
        definition = self._defs[name]
        default = definition.resolve_mode().reasoning_effort or self.settings(name)[-1]
        if thinking:
            return default
        if self._dialects[name] is Dialect.LLAMACPP_QWEN4:
            return THINKING_OFF
        return self.settings(name)[0]


def build_body(
    catalog: Catalog,
    name: ModelName,
    setting: str,
    messages: Sequence[Message],
    max_tokens: int,
    temperature: float | None = None,
) -> dict[str, JsonValue]:
    """Build the JSON body of one streaming request.

    Args:
        catalog: The loaded catalog.
        name: The model.
        setting: One of ``catalog.settings(name)``.
        messages: The chat messages.
        max_tokens: The output cap of this request.
        temperature: Replaces the temperature of the catalog mode. ``None`` keeps the mode.

    Returns:
        The body. Values that the catalog mode does not declare are left out.
    """
    definition = catalog.definition(name)
    dialect = catalog.dialect(name)
    mode = catalog.mode(name, setting)
    body: dict[str, JsonValue] = {
        "model": definition.id,
        "messages": [{"role": m.role, "content": m.content} for m in messages],
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }

    def put(key: str, value: JsonValue | None) -> None:
        if value is not None:
            body[key] = value

    def body_for(final: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if temperature is not None:
            final["temperature"] = temperature
        return final

    if dialect is Dialect.SPLASH_GLIMMER:
        put("reasoning_effort", mode.reasoning_effort)
        put("top_k", mode.top_k)
        put("temperature", mode.temperature)
        put("top_p", mode.top_p)
        put("seed", mode.seed)
        return body_for(body)
    body["cache_prompt"] = True
    put("top_k", mode.top_k)
    put("min_p", mode.min_p)
    put("repetition_penalty", mode.repeat_penalty)
    kwargs = declared_chat_template_kwargs(dialect, mode)
    put("chat_template_kwargs", dict(kwargs) if kwargs is not None else None)
    put("temperature", mode.temperature)
    put("top_p", mode.top_p)
    put("presence_penalty", mode.presence_penalty)
    put("frequency_penalty", mode.frequency_penalty)
    put("seed", mode.seed)
    return body_for(body)


def split_in_parts(
    messages: Sequence[Message], part_tokens: int = PART_TOKENS
) -> list[list[Message]]:
    """Cut a long prompt into prefixes that each add at most ``part_tokens`` new tokens.

    Every message can be cut, at a line end when there is one. A prefix holds the messages
    before the cut and the cut message up to it. The caller sends each prefix with a cap of
    one output token, so that the server caches it, and then sends the whole prompt.

    Args:
        messages: The whole prompt.
        part_tokens: The most new tokens that one request may add.

    Returns:
        The prefixes, shortest first. The list is empty when one request is enough.
    """
    if sum(est_tokens(m.content) for m in messages) <= part_tokens:
        return []
    prefixes: list[list[Message]] = []
    added = 0  # the tokens that the next request adds, counted from the last prefix
    for at, message in enumerate(messages):
        cut = 0
        while added + est_tokens(message.content[cut:]) > part_tokens:
            room = (part_tokens - added) * 3  # characters that still fit
            if room > 0:
                newline = message.content.rfind("\n", cut + 1, cut + room)
                cut = newline + 1 if newline > cut else cut + room
            cut_message = [Message(role=message.role, content=message.content[:cut])] if cut else []
            prefixes.append([*messages[:at], *cut_message])
            added = 0
        added += est_tokens(message.content[cut:])
    return prefixes


class HttpCallFn:
    """Streams one request to an OpenAI-style chat endpoint on the model server.

    Args:
        server: The origin of the server, without ``/v1``. It comes from the ``--server``
            argument of a real run. The code holds no address.
        timeout_s: The time limit of one request.
    """

    def __init__(self, server: str, timeout_s: float = 900.0) -> None:
        """Check the origin.

        Raises:
            ValueError: The address is not a plain http or https origin.
        """
        parts = urlsplit(server)
        plain = parts.scheme in ("http", "https") and parts.hostname and not parts.username
        if not plain or parts.query or parts.fragment or parts.path not in ("", "/"):
            raise ValueError("the server address must be a plain http or https origin")
        self._url = f"{parts.scheme}://{parts.netloc}/v1/chat/completions"
        self._timeout = timeout_s

    async def __call__(self, call: WireCall) -> CallResult:
        """Send the request and read the stream to its end.

        Raises:
            RuntimeError: The stream has an error or ends with no finish reason.
            httpx.HTTPStatusError: The server answered with an error status.
        """
        started = time.monotonic()
        lines: list[str] = []
        first: float | None = None
        async with (
            httpx.AsyncClient(timeout=self._timeout) as client,
            client.stream("POST", self._url, json=call.body) as response,
        ):
            response.raise_for_status()
            async for line in response.aiter_lines():
                lines.append(line)
                if first is None and line.startswith("data: ") and line != "data: [DONE]":
                    first = time.monotonic() - started
        return parse_stream(lines, seconds=time.monotonic() - started, ttfb=first or 0.0)


def _int(value: JsonValue | None) -> int:
    """Return a count from a JSON value, 0 when it is not a number."""
    return int(value) if isinstance(value, int | float) else 0


def parse_stream(lines: Sequence[str], *, seconds: float, ttfb: float) -> CallResult:
    """Read the server-sent events of one streamed answer.

    Raises:
        RuntimeError: An event carries an error, or the stream has no finish reason.
    """
    text = ""
    reasoning = 0
    usage: dict[str, JsonValue] = {}
    finish: str | None = None
    for line in lines:
        line = line.strip()
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        data = json.loads(line[6:])
        if data.get("error"):
            raise RuntimeError(str(data["error"])[:300])
        usage = data.get("usage") or usage
        for choice in data.get("choices") or []:
            delta = choice.get("delta") or {}
            finish = choice.get("finish_reason") or finish
            text += delta.get("content") or ""
            reasoning += len(delta.get("reasoning_content") or delta.get("reasoning") or "")
    if finish is None:
        raise RuntimeError("the stream ended with no finish reason")
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else 0
    return CallResult(
        text=text.strip(),
        reasoning_chars=reasoning,
        tokens_in=_int(usage.get("prompt_tokens")),
        tokens_out=_int(usage.get("completion_tokens")),
        cached=_int(cached),
        seconds=round(seconds, 3),
        ttfb=round(ttfb, 3),
        finish=finish,
        usage=usage,
    )
