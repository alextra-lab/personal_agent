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
from collections.abc import Mapping, Sequence
from typing import Literal, Protocol, Self
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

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


class ToolCall(BaseModel):
    """One call of a tool that a model made: the id, the name and the JSON text of the arguments."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    arguments: str

    def to_wire(self) -> dict[str, JsonValue]:
        """Return the form that a request carries inside an assistant message."""
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        }


class Message(BaseModel):
    """One chat message.

    A ``tool`` message answers one call and names it in ``tool_call_id``. An ``assistant``
    message can carry ``tool_calls`` and ``reasoning_content``. A template that renders the
    reasoning of each message needs it sent back, or the prompt changes.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "user", "assistant", "tool"]
    content: str
    tool_call_id: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    reasoning_content: str | None = None

    @model_validator(mode="after")
    def _fields_fit_the_role(self) -> Self:
        if (self.role == "tool") != (self.tool_call_id is not None):
            raise ValueError("a tool message has a tool_call_id, and no other message has one")
        if self.role != "assistant" and (self.tool_calls or self.reasoning_content is not None):
            raise ValueError("only an assistant message has tool_calls or reasoning_content")
        return self

    def to_wire(self) -> dict[str, JsonValue]:
        """Return the message as the request carries it.

        The key order is fixed, and a field that is not set is left out. A plain message is
        ``{"role", "content"}``, as before, so that old prompt hashes stay the same.
        """
        wire: dict[str, JsonValue] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            wire["tool_calls"] = [call.to_wire() for call in self.tool_calls]
        if self.tool_call_id is not None:
            wire["tool_call_id"] = self.tool_call_id
        if self.reasoning_content is not None:
            wire["reasoning_content"] = self.reasoning_content
        return wire


class PartUsage(BaseModel):
    """The usage of one request of a call: the parts that read a long prompt, then the last one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tokens_in: int
    cached: int = 0
    seconds: float
    ttft: float = 0.0
    usage: dict[str, JsonValue] = Field(default_factory=dict)

    @property
    def read(self) -> int:
        """The tokens that the server read new in this request."""
        return max(0, self.tokens_in - self.cached)


class CallResult(BaseModel):
    """What one request gave back, with its measured cost.

    ``ttfb`` is the time to the first ``data:`` line. ``ttft`` is the time to the first token
    (text, reasoning or a tool call). ``tokens_in``, ``cached`` and ``usage`` are those of the
    last request. A call that read in parts also fills ``parts``, with the usage of each request.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    reasoning: str = ""
    reasoning_chars: int = 0
    tool_calls: tuple[ToolCall, ...] = ()
    tokens_in: int
    tokens_out: int
    cached: int = 0
    seconds: float
    ttfb: float = 0.0
    ttft: float = 0.0
    finish: str = "stop"
    usage: dict[str, JsonValue] = Field(default_factory=dict)
    parts: tuple[PartUsage, ...] = ()
    retried: int = 0
    call_id: str = ""

    @property
    def tok_per_s(self) -> float:
        """Output tokens for each second of the last request, after its first token.

        The reads of the parts do not count. With no first-token time, the speed is 0, and the
        cooling rests ignore it.
        """
        seconds = self.parts[-1].seconds if self.parts else self.seconds
        span = seconds - self.ttft if self.ttft > 0 else 0.0
        return round(self.tokens_out / span, 2) if span > 0 and self.tokens_out else 0.0

    @property
    def tokens_read(self) -> int:
        """The new tokens that the server read: ``in`` less ``cached``, summed over the parts."""
        if self.parts:
            return sum(part.read for part in self.parts)
        return max(0, self.tokens_in - self.cached)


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


def est_message_tokens(message: Message) -> int:
    """Estimate the tokens of a message: its text, its reasoning and its tool calls."""
    return est_tokens(message.content) + _extra_tokens(message)


def _extra_tokens(message: Message) -> int:
    """The estimate for what a cut cannot split: the reasoning and the tool calls."""
    extra = est_tokens(message.reasoning_content or "")
    return extra + sum(est_tokens(c.name) + est_tokens(c.arguments) + 8 for c in message.tool_calls)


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

    def mode_names(self, name: ModelName) -> tuple[str, ...]:
        """Return the names of all modes of a model in the catalog."""
        return tuple(self._defs[name].modes)

    def named_mode(self, name: ModelName, mode: str) -> ModeSpec:
        """Return a catalog mode by its name (``worker``, ``fast``, ``default``, ``deep``, ...).

        Raises:
            ValueError: The catalog has no mode of this name for the model.
        """
        modes = self._defs[name].modes
        if mode not in modes:
            raise ValueError(f"{name} has no mode named {mode!r}: {sorted(modes)}")
        return modes[mode]

    def setting_of_mode(self, name: ModelName, mode: str) -> str:
        """Return the setting of a named mode: its effort, ``off`` for thinking off, else ``""``."""
        spec = self.named_mode(name, mode)
        if spec.reasoning_effort:
            return spec.reasoning_effort
        qwen4 = self._dialects[name] is Dialect.LLAMACPP_QWEN4
        return THINKING_OFF if qwen4 and spec.enable_thinking is False else ""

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
    setting: str | None,
    messages: Sequence[Message],
    max_tokens: int,
    temperature: float | None = None,
    *,
    tools: Sequence[Mapping[str, JsonValue]] | None = None,
    mode: str | None = None,
) -> dict[str, JsonValue]:
    """Build the JSON body of one streaming request.

    Args:
        catalog: The loaded catalog.
        name: The model.
        setting: One of ``catalog.settings(name)``. ``None`` when ``mode`` names the mode.
        messages: The chat messages.
        max_tokens: The output cap of this request.
        temperature: Replaces the temperature of the catalog mode. ``None`` keeps the mode.
        tools: The tool definitions, sent as they are after the messages. ``None`` sends none.
        mode: The name of a catalog mode. It takes the place of ``setting``.

    Returns:
        The body. Values that the catalog mode does not declare are left out. The keys come
        in a fixed order, so that the same input gives the same bytes.

    Raises:
        ValueError: Both or neither of ``setting`` and ``mode`` is given, or the name is unknown.
    """
    if (setting is None) == (mode is None):
        raise ValueError("give either a setting or a mode name")
    definition = catalog.definition(name)
    dialect = catalog.dialect(name)
    spec = catalog.named_mode(name, mode) if mode is not None else catalog.mode(name, setting or "")
    body: dict[str, JsonValue] = {
        "model": definition.id,
        "messages": [m.to_wire() for m in messages],
    }
    if tools is not None:
        body["tools"] = [dict(tool) for tool in tools]
    body |= {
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
        put("reasoning_effort", spec.reasoning_effort)
        put("top_k", spec.top_k)
        put("temperature", spec.temperature)
        put("top_p", spec.top_p)
        put("seed", spec.seed)
        return body_for(body)
    body["cache_prompt"] = True
    put("top_k", spec.top_k)
    put("min_p", spec.min_p)
    put("repetition_penalty", spec.repeat_penalty)
    kwargs = declared_chat_template_kwargs(dialect, spec)
    put("chat_template_kwargs", dict(kwargs) if kwargs is not None else None)
    put("temperature", spec.temperature)
    put("top_p", spec.top_p)
    put("presence_penalty", spec.presence_penalty)
    put("frequency_penalty", spec.frequency_penalty)
    put("seed", spec.seed)
    return body_for(body)


def split_in_parts(
    messages: Sequence[Message], part_tokens: int = PART_TOKENS
) -> list[list[Message]]:
    """Cut a long prompt into prefixes that each add at most ``part_tokens`` new tokens.

    Every message with no reasoning and no tool calls can be cut, at a line end when there is
    one. A cut message keeps its role and its ``tool_call_id``. A message with reasoning or
    tool calls is never cut: a cut would leave tool calls that the rest of the text does not
    follow, and the prefix would not be a prefix of the whole prompt. Its size counts in full.
    A prefix holds the messages before the cut and the cut message up to it. It can end with
    an assistant message that has tool calls and with no result yet, or inside the first
    result. The caller sends each prefix with a cap of one output token, so that the server
    caches it, and then sends the whole prompt.

    Args:
        messages: The whole prompt.
        part_tokens: The most new tokens that one request may add.

    Returns:
        The prefixes, shortest first. The list is empty when one request is enough.
    """
    if sum(est_message_tokens(m) for m in messages) <= part_tokens:
        return []
    prefixes: list[list[Message]] = []
    added = 0  # the tokens that the next request adds, counted from the last prefix
    for at, message in enumerate(messages):
        cut = 0
        extra = _extra_tokens(message)
        cuttable = not message.tool_calls and message.reasoning_content is None
        while cuttable and added + est_tokens(message.content[cut:]) > part_tokens:
            room = (part_tokens - added) * 3  # characters that still fit
            if room > 0:
                newline = message.content.rfind("\n", cut + 1, cut + room)
                cut = newline + 1 if newline > cut else cut + room
            cut_message = (
                [message.model_copy(update={"content": message.content[:cut]})] if cut else []
            )
            prefixes.append([*messages[:at], *cut_message])
            added = 0
        if not cuttable and added and added + est_message_tokens(message) > part_tokens:
            prefixes.append(list(messages[:at]))  # the whole message starts the next request
            added = 0
        added += est_tokens(message.content[cut:]) + extra
    return prefixes


def plain_origin(server: str) -> str:
    """Return the origin of a server address, after a check that it is plain.

    Raises:
        ValueError: The address is not a plain http or https origin.
    """
    parts = urlsplit(server)
    plain = parts.scheme in ("http", "https") and parts.hostname and not parts.username
    if not plain or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError("the server address must be a plain http or https origin")
    return f"{parts.scheme}://{parts.netloc}"


def encode_body(body: dict[str, JsonValue]) -> bytes:
    """Encode a request body to the bytes that go on the wire.

    One form for all requests: the key order of the dict, fixed separators, no escaping of
    non-ASCII text. Two bodies that are equal as dicts and in key order give equal bytes, which
    a prefix cache needs.
    """
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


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
        self._url = f"{plain_origin(server)}/v1/chat/completions"
        self._timeout = timeout_s

    async def __call__(self, call: WireCall) -> CallResult:
        """Send the request and read the stream to its end.

        Raises:
            RuntimeError: The stream has an error or ends with no finish reason.
            httpx.HTTPStatusError: The server answered with an error status.
        """
        started = time.monotonic()
        lines: list[str] = []
        stamps: list[float] = []
        first: float | None = None
        async with (
            httpx.AsyncClient(timeout=self._timeout) as client,
            client.stream(
                "POST",
                self._url,
                content=encode_body(call.body),
                headers={"Content-Type": "application/json"},
            ) as response,
        ):
            response.raise_for_status()
            async for line in response.aiter_lines():
                lines.append(line)
                stamps.append(time.monotonic() - started)
                if first is None and line.startswith("data: ") and line != "data: [DONE]":
                    first = stamps[-1]
        return parse_stream(
            lines, seconds=time.monotonic() - started, ttfb=first or 0.0, stamps=stamps
        )


def _int(value: JsonValue | None) -> int:
    """Return a count from a JSON value, 0 when it is not a number."""
    return int(value) if isinstance(value, int | float) else 0


def parse_stream(
    lines: Sequence[str],
    *,
    seconds: float,
    ttfb: float,
    stamps: Sequence[float] | None = None,
) -> CallResult:
    """Read the server-sent events of one streamed answer.

    Args:
        lines: The lines of the stream.
        seconds: The time of the whole request.
        ttfb: The time to the first ``data:`` line.
        stamps: The time of each line, counted from the start. With it, ``ttft`` is the time
            of the first line that carries text, reasoning or a tool call. Without it, 0.

    Raises:
        RuntimeError: An event carries an error, or the stream has no finish reason.
    """
    text = ""
    reasoning = ""
    calls: dict[int, dict[str, str]] = {}
    usage: dict[str, JsonValue] = {}
    finish: str | None = None
    ttft: float | None = None
    for at, line in enumerate(lines):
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
            content = delta.get("content") or ""
            think = delta.get("reasoning_content") or delta.get("reasoning") or ""
            text += content
            reasoning += think
            deltas = delta.get("tool_calls") or []
            for piece in deltas:
                entry = calls.setdefault(
                    piece.get("index") or 0, {"id": "", "name": "", "args": ""}
                )
                entry["id"] = entry["id"] or piece.get("id") or ""
                function = piece.get("function") or {}
                entry["name"] += function.get("name") or ""
                entry["args"] += function.get("arguments") or ""
            if ttft is None and stamps is not None and (content or think or deltas):
                ttft = stamps[at]
    if finish is None:
        raise RuntimeError("the stream ended with no finish reason")
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else 0
    return CallResult(
        text=text.strip(),
        reasoning=reasoning,
        reasoning_chars=len(reasoning),
        tool_calls=tuple(
            ToolCall(id=c["id"], name=c["name"], arguments=c["args"])
            for _, c in sorted(calls.items())
        ),
        tokens_in=_int(usage.get("prompt_tokens")),
        tokens_out=_int(usage.get("completion_tokens")),
        cached=_int(cached),
        seconds=round(seconds, 3),
        ttfb=round(ttfb, 3),
        ttft=round(ttft or 0.0, 3),
        finish=finish,
        usage=usage,
    )
