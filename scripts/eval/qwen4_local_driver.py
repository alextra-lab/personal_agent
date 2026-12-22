"""FRE-1902, FRE-1903: run an existing eval harness on one local deployment, and nothing else.

The first study asked one question: can ``qwen4-35b-a3b`` do the background jobs that paid
models do today? FRE-1903 asks it again of a second local deployment. Each role already has a
harness and recorded results. This module runs a harness with no edit to it and no edit to
``config/``. Four things hold for every run, and each one refuses before a request leaves the
process when it does not hold:

1. **The deployment is local.** ``--deployment`` (default ``qwen4-35b-a3b``) must be in the
   catalog with placement LOCAL, and it must declare the requested mode.
2. **The mode is the one that the run asks for** (``--mode``): any mode that the deployment
   declares in ``config/models.yaml`` (``qwen4-35b-a3b``: ``default``, ``worker``, ``fast``,
   ``deep``). Every producer in scope called ``resolve_mode()`` with no name when FRE-1902 was
   measured, so a binding's ``mode:`` changed nothing for it (FRE-1907 since made
   ``session_summary`` pass its binding's mode; the driver does not rely on that). The one lever is the catalog in memory: the loader returns
   a copy whose ``default_mode`` is the mode. The files stay as they are. For a dialect that
   the driver knows (``llamacpp_qwen4``), a call whose thinking controls on the wire
   (``enable_thinking`` and ``reasoning_effort``) are not what the dialect sends for the mode
   is refused. For any other dialect the driver records what was sent and does not refuse
   (TODO FRE-1903: add the dialect once its catalog entry exists). In every mode with thinking
   on, a per-call ``max_tokens`` below the deployment's own maximum is raised to it, because
   thinking counts toward ``max_tokens`` and a cap sized for a non-thinking call would fail
   that arm by truncation, not by quality. The original and the raised value are both
   recorded. A mode with thinking off is not changed.
3. **No paid call can leave.** Three layers. (a) The role names that the study moves resolve to
   the deployment key in every loaded module that holds ``resolve_role_model_key`` (the
   captains_log harness patches only the package attribute, which five producers never read).
   (b) Every litellm entry point refuses a call whose model or endpoint is not this
   deployment's. (c) A socket guard refuses a connection to any host except loopback and the
   SLM origin. Layer (c) is defence in depth only. It allows by IP, the SLM origin sits behind
   a CDN whose edge addresses can be shared with other APIs behind it, and loopback is open.
   It does not guard against a shared edge address. The litellm tripwire (b) is the guard.
4. **The substrate is the test stack.** A harness registers a cost gate and writes ledger rows
   to ``settings.database_url``. The run refuses unless the environment is TEST and every
   Postgres, Elasticsearch and Neo4j setting names the test stack (FRE-375).

The tripwire also records each call (mode, latency, finish reason, token counts, reasoning size,
the thinking controls that went out, the token cap before and after), so the run itself is the
evidence for "thinking matches the mode, no truncation, forced tool accepted". No message text
is recorded.

    uv run python -m scripts.eval.qwen4_local_driver span --mode default --run-id R --samples 3
    uv run python -m scripts.eval.qwen4_local_driver entity --mode worker --run-id R --samples 3
    uv run python -m scripts.eval.qwen4_local_driver session --mode worker --run-id R --set ac12
    uv run python -m scripts.eval.qwen4_local_driver captains-log --mode default --run-id R --inputs P
    uv run python -m scripts.eval.qwen4_local_driver span --deployment nemochonk --mode default --run-id R

The captains_log subcommand runs ``generate`` only. ``pull`` reads production Elasticsearch and
overwrites the stored inputs, and ``judge`` calls the paid FRE-1598 panel; the driver exposes
neither. Outputs go to a private directory (mode 700, files 600), one subdirectory per run:
``<harness>/<mode>/<run-id>`` for ``qwen4-35b-a3b`` (so the runs of FRE-1902 stay where they
are) and ``<harness>/<deployment>/<mode>/<run-id>`` for any other deployment, so two modes and
two deployments never meet. A run id that exists is refused, so a run never overwrites another.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Protocol, cast
from urllib.parse import urlparse

if TYPE_CHECKING:
    from personal_agent.llm_client.models import ModeSpec

#: The default deployment. Its runs keep the output layout of FRE-1902.
DEPLOYMENT_KEY = "qwen4-35b-a3b"
WORKER_MODE = "worker"
FAST_MODE = "fast"
#: The thinking controls that the driver compares on the wire for a dialect that it knows.
_WIRE_CONTROLS: tuple[str, ...] = ("enable_thinking", "reasoning_effort")
_DEPLOYMENT_HELP = "catalog key of a local deployment (default: %(default)s)"
#: Keys that may carry a thinking control in a dialect that the driver does not know.
_CONTROL_KEYS: tuple[str, ...] = (
    "reasoning_effort",
    "enable_thinking",
    "thinking",
    "effort",
    "output_config",
    "budget_tokens",
)
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
DEFAULT_OUT_DIR = Path.home() / ".cache" / "seshat-replay" / "fre1902"

#: The test stack (``make test-infra-up``): never the production port of the same service.
TEST_POSTGRES_PORT = 5433
TEST_ELASTICSEARCH_PORT = 9201
TEST_NEO4J_PORT = 7688

#: The roles that this study moves onto Qwen4. ``entailment``, ``compressor`` and ``insights``
#: are out of scope and must keep resolving to their own bindings.
STUDY_ROLES: tuple[str, ...] = (
    "span_extraction",
    "entity_extraction",
    "session_summary",
    "captains_log",
)

#: Every litellm entry point. The first four carry chat. The rest are listed so that a producer
#: which reaches an embedder, a reranker or a text-completion route is refused too.
_LITELLM_ENTRY_POINTS: tuple[str, ...] = (
    "completion",
    "acompletion",
    "responses",
    "aresponses",
    "text_completion",
    "atext_completion",
    "embedding",
    "aembedding",
    "rerank",
    "arerank",
)

_TEST_SUBSTRATE_ENV = {
    "APP_ENV": "test",
    "AGENT_NEO4J_URI": f"bolt://localhost:{TEST_NEO4J_PORT}",
    "AGENT_ELASTICSEARCH_URL": f"http://localhost:{TEST_ELASTICSEARCH_PORT}",
    # The admin and sysgraph DSNs are separate settings and the FRE-375 startup guard checks
    # all three. The fre1281 harness pins all three to the same test-stack role.
    "AGENT_DATABASE_URL": (
        f"postgresql+asyncpg://agent:agent_dev_password@localhost:{TEST_POSTGRES_PORT}/personal_agent"
    ),
    "AGENT_DATABASE_ADMIN_URL": (
        f"postgresql+asyncpg://agent:agent_dev_password@localhost:{TEST_POSTGRES_PORT}/personal_agent"
    ),
    "AGENT_SYSGRAPH_DATABASE_URL": (
        f"postgresql+asyncpg://agent:agent_dev_password@localhost:{TEST_POSTGRES_PORT}/personal_agent"
    ),
    "AGENT_ELASTICSEARCH_INDEX_PREFIX": "agent-logs-test",
    "AGENT_CAPTAINS_LOG_INDEX_PREFIX": "agent-captains-test",
    "AGENT_SUBSTRATE_PROFILE": "test",
}
#: Forced, as ``tests/conftest.py`` forces them: an exported value must not change them.
_FORCED_ENV = {
    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    "LITELLM_MODE": "PRODUCTION",
    "AGENT_PROMPT_DEBUG_CAPTURE_ENABLED": "false",
}


class DriverRefusal(RuntimeError):
    """The run does not hold one of its four guarantees, so it must not start or continue."""


# ── 1. the substrate ──────────────────────────────────────────────────────────


class SubstrateView(Protocol):
    """The settings that decide where a harness writes."""

    environment: object
    neo4j_uri: str
    elasticsearch_url: str
    database_url: str
    database_admin_url: str
    sysgraph_database_url: str
    allow_test_writes_to_prod_substrate: bool


def pin_test_substrate_env() -> None:
    """Point the process at the test stack, before any ``personal_agent`` import.

    ``settings`` is an import-time singleton, so this must run first. A value that the caller
    exported stays (``setdefault``): :func:`check_substrate` is the guard that refuses it when
    it names production. ``AGENT_SLM_BASE_URL`` is not pinned: the local model server is the
    one thing that this study must reach.
    """
    for name, value in _TEST_SUBSTRATE_ENV.items():
        os.environ.setdefault(name, value)
    os.environ.update(_FORCED_ENV)


def check_substrate(view: SubstrateView) -> None:
    """Refuse unless every substrate setting names the test stack (FRE-375).

    Two tests, because each catches what the other misses. The production fingerprint test is
    the one that the application's own startup guard uses. The port pin refuses anything else
    that is not the test stack, such as a remote database.

    Args:
        view: The settings to check.

    Raises:
        DriverRefusal: The environment is not TEST, the escape hatch is set, or one setting
            is not the test stack. The message names the setting and never prints a URL.
    """
    from personal_agent.config._substrate_fingerprint import (  # noqa: PLC0415
        is_prod_elasticsearch_url,
        is_prod_neo4j_uri,
        is_prod_postgres_url,
    )

    if getattr(view.environment, "value", view.environment) != "test":
        raise DriverRefusal("the environment is not TEST: run with APP_ENV=test (FRE-375)")
    if view.allow_test_writes_to_prod_substrate:
        raise DriverRefusal("AGENT_ALLOW_TEST_WRITES_TO_PROD_SUBSTRATE is set: unset it (FRE-375)")
    checks: tuple[tuple[str, str, Callable[[str], bool], int], ...] = (
        ("neo4j_uri", view.neo4j_uri, is_prod_neo4j_uri, TEST_NEO4J_PORT),
        (
            "elasticsearch_url",
            view.elasticsearch_url,
            is_prod_elasticsearch_url,
            TEST_ELASTICSEARCH_PORT,
        ),
        ("database_url", view.database_url, is_prod_postgres_url, TEST_POSTGRES_PORT),
        (
            "database_admin_url",
            view.database_admin_url,
            is_prod_postgres_url,
            TEST_POSTGRES_PORT,
        ),
        (
            "sysgraph_database_url",
            view.sysgraph_database_url,
            is_prod_postgres_url,
            TEST_POSTGRES_PORT,
        ),
    )
    for name, value, is_prod, test_port in checks:
        if is_prod(value):
            raise DriverRefusal(f"{name} names the production substrate (FRE-375)")
        if urlparse(value).port != test_port:
            raise DriverRefusal(f"{name} is not the test stack (port {test_port} expected)")


# ── 2. the deployment ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ModeContract:
    """What a run in one mode must put on the wire, as the deployment's dialect defines it.

    Attributes:
        mode: The mode name.
        thinks: Whether the mode has thinking on. It decides the ``max_tokens`` raise.
        expected: The thinking controls that the dialect sends for the mode
            (``enable_thinking`` and ``reasoning_effort``; ``None`` for "no such key"), or
            ``None`` when the driver does not know the dialect. The tripwire then records what
            was sent and does not refuse.
    """

    mode: str
    thinks: bool
    expected: dict[str, object] | None


def _thinks(spec: ModeSpec) -> bool:
    """Whether a mode has thinking on: its switch, else a reasoning effort other than off."""
    if spec.enable_thinking is not None:
        return spec.enable_thinking
    return spec.reasoning_effort not in (None, "none", "off")


def check_local_target(
    config: object, key: str = DEPLOYMENT_KEY, mode: str = WORKER_MODE
) -> ModeContract:
    """Refuse unless ``key`` is a local deployment that declares ``mode``; return its contract.

    Args:
        config: A :class:`~personal_agent.llm_client.models.ModelConfig`.
        key: The deployment key.
        mode: A mode that the deployment declares.

    Returns:
        The :class:`ModeContract` of the mode.

    Raises:
        DriverRefusal: The key is absent, its placement is not LOCAL, it does not declare the
            mode, or (for ``llamacpp_qwen4``) the mode cannot be sent in a form that the
            template accepts.
    """
    from personal_agent.llm_client.litellm_client import (  # noqa: PLC0415
        declared_chat_template_kwargs,
    )
    from personal_agent.llm_client.models import Dialect, ModelConfig, Placement  # noqa: PLC0415

    catalog = cast("ModelConfig", config)
    definition = catalog.models.get(key)
    if definition is None:
        raise DriverRefusal(f"deployment {key!r} is not in the catalog")
    if definition.provider is None or catalog.placement_of(key) is not Placement.LOCAL:
        raise DriverRefusal(
            f"{key!r} is not local: provider {definition.provider!r} does not place it locally"
        )
    spec = definition.modes.get(mode)
    if spec is None:
        raise DriverRefusal(
            f"{key!r} declares no mode {mode!r}: its declared modes are {sorted(definition.modes)}"
        )
    dialect = definition.resolve_dialect(catalog.providers.get(definition.provider))
    if dialect is not Dialect.LLAMACPP_QWEN4:
        # TODO(FRE-1903): add the dialect of the second local deployment once its catalog entry
        # exists. Until then a call is recorded with the controls it sent and is not refused.
        return ModeContract(mode, _thinks(spec), None)
    try:
        sent = declared_chat_template_kwargs(dialect, spec)
    except Exception as exc:  # noqa: BLE001 - any refusal of the template builder is ours
        raise DriverRefusal(f"the {mode!r} mode cannot be sent: {exc}") from exc
    if not sent:
        raise DriverRefusal(f"the {mode!r} mode sends no thinking control")
    expected: dict[str, object] = {name: sent.get(name) for name in _WIRE_CONTROLS}
    return ModeContract(mode, _thinks(spec), expected)


def _with_mode(config: object, key: str, mode: str) -> object:
    """Return a copy of a catalog whose deployment ``key`` defaults to ``mode``.

    The cached catalog object stays as it was. A catalog without the deployment (a test
    fixture) is returned as it is.
    """
    from personal_agent.llm_client.models import ModelConfig  # noqa: PLC0415

    catalog = cast("ModelConfig", config)
    definition = catalog.models.get(key)
    if definition is None or definition.default_mode == mode:
        return catalog
    moved = definition.model_copy(update={"default_mode": mode})
    return catalog.model_copy(update={"models": {**catalog.models, key: moved}})


def preflight(deployment: str, mode: str) -> ModeContract:
    """Load the catalog and refuse unless ``deployment`` is local and declares ``mode``."""
    from personal_agent.config import model_loader  # noqa: PLC0415

    return check_local_target(model_loader.load_model_config(), deployment, mode)


# ── 3. the call record and the tripwires ──────────────────────────────────────


@dataclass
class CallRecord:
    """One call that reached litellm, with what the study needs and no message text."""

    seq: int
    entry: str
    model: str
    stream: bool
    max_tokens: int | None
    max_tokens_original: int | None
    tool_choice: str | None
    tools: int
    chat_template_kwargs: dict[str, object] | None
    mode: str
    thinking_on_request: bool | None
    #: ``True`` when the controls on the wire were checked against the dialect and matched;
    #: ``None`` when the driver does not know the dialect and only recorded them.
    thinking_matches_mode: bool | None
    #: Every thinking control that the call carried, for a dialect that the driver does not know.
    controls_sent: dict[str, object]
    started_s: float
    latency_s: float | None = None
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    reasoning_chars: int = 0
    truncated: bool = False
    error: str | None = None


@dataclass
class CallLog:
    """What the driver saw: the calls, and every refusal that a producer may have swallowed."""

    calls: list[CallRecord] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)
    rebound_modules: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _t0: float = field(default_factory=time.monotonic, repr=False)

    def refuse(self, message: str) -> DriverRefusal:
        """Record a refusal, and return the exception to raise.

        A producer wraps its call in ``except Exception`` and may fall back to another path.
        The record survives that, and :func:`qwen4_run` raises it again on exit.
        """
        with self._lock:
            self.refusals.append(message)
        return DriverRefusal(message)

    def open_call(self, record: CallRecord) -> CallRecord:
        """Number and store a call before it is sent."""
        with self._lock:
            record.seq = len(self.calls) + 1
            self.calls.append(record)
        return record

    def write_jsonl(self, path: Path) -> None:
        """Write one call per line, then one line per refusal, mode 600.

        A refused call never opened a record, so it is written as ``{"refusal": message}``.
        """
        lines = "".join(json.dumps(asdict(c), default=str) + "\n" for c in self.calls)
        lines += "".join(json.dumps({"refusal": m}) + "\n" for m in self.refusals)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(lines)


def _origin(url: str) -> str:
    """Scheme, host and port of a URL: ``/v1`` and a trailing slash are not part of it."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{(parsed.hostname or '').lower()}:{parsed.port or 0}"


def _field(obj: object, name: str) -> object:
    """Read ``name`` from a mapping or an object; ``None`` when it is not there."""
    if isinstance(obj, dict):
        return cast("dict[str, object]", obj).get(name)
    return getattr(obj, name, None)


def _template_kwargs(kwargs: dict[str, object]) -> dict[str, object] | None:
    """The ``chat_template_kwargs`` of a litellm call (``extra_body`` is flattened by the SDK)."""
    extra = kwargs.get("extra_body")
    block = extra.get("chat_template_kwargs") if isinstance(extra, dict) else None
    block = block if block is not None else kwargs.get("chat_template_kwargs")
    return cast("dict[str, object]", block) if isinstance(block, dict) else None


def _controls_sent(kwargs: dict[str, object], block: dict[str, object] | None) -> dict[str, object]:
    """Every thinking control of a call, from the top level, ``extra_body`` and the template block."""
    extra = kwargs.get("extra_body")
    sources = [kwargs, cast("dict[str, object]", extra) if isinstance(extra, dict) else {}]
    found = {name: source[name] for source in sources for name in _CONTROL_KEYS if name in source}
    if block is not None:
        found["chat_template_kwargs"] = block
    return found


def _tool_choice(value: object) -> str | None:
    if isinstance(value, dict):
        name = _field(_field(value, "function"), "name")
        return f"forced:{name}" if name else "forced"
    return None if value is None else str(value)


def _absorb(record: CallRecord, source: object) -> None:
    """Read finish reason, usage and reasoning size from a response or a stream chunk."""
    choices = _field(source, "choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    if choice is not None:
        finish = _field(choice, "finish_reason")
        if finish:
            record.finish_reason = str(finish)
        for holder in (_field(choice, "message"), _field(choice, "delta")):
            reasoning = _field(holder, "reasoning_content") if holder is not None else None
            if isinstance(reasoning, str):
                record.reasoning_chars += len(reasoning)
    usage = _field(source, "usage")
    if usage is not None:
        prompt, completion = _field(usage, "prompt_tokens"), _field(usage, "completion_tokens")
        record.prompt_tokens = prompt if isinstance(prompt, int) else record.prompt_tokens
        record.completion_tokens = (
            completion if isinstance(completion, int) else record.completion_tokens
        )
        details = _field(usage, "completion_tokens_details")
        reasoning_tokens = _field(details, "reasoning_tokens") if details is not None else None
        if isinstance(reasoning_tokens, int):
            record.reasoning_tokens = reasoning_tokens


def _close(record: CallRecord, error: BaseException | None = None) -> None:
    record.latency_s = round(time.monotonic() - record.started_s, 3)
    record.truncated = record.finish_reason == "length"
    if error is not None:
        record.error = type(error).__name__


class _StreamTap:
    """Pass a litellm stream through unchanged while the call record reads its chunks."""

    def __init__(self, stream: object, record: CallRecord) -> None:
        self._stream = stream
        self._record = record

    def __getattr__(self, name: str) -> object:
        return getattr(self._stream, name)

    def __aiter__(self) -> AsyncIterator[object]:
        return self._tap_async()

    def __iter__(self) -> Iterator[object]:
        return self._tap_sync()

    async def _tap_async(self) -> AsyncIterator[object]:
        try:
            async for chunk in cast("AsyncIterator[object]", self._stream):
                _absorb(self._record, chunk)
                yield chunk
        except BaseException as exc:
            _close(self._record, exc)
            raise
        _close(self._record)

    def _tap_sync(self) -> Iterator[object]:
        try:
            yield from cast("Iterator[object]", self._stream)
        except BaseException as exc:
            _close(self._record, exc)
            raise
        _close(self._record)


def _raise_token_cap(kwargs: dict[str, object], cap: int) -> int | None:
    """Raise a per-call token cap below ``cap`` to ``cap``, in place; return the original.

    Returns:
        The cap that the caller asked for, or ``None`` when it asked for none.
    """
    original: int | None = None
    for name in ("max_tokens", "max_completion_tokens"):
        value = kwargs.get(name)
        if isinstance(value, int):
            original = value if original is None else max(original, value)
            if value < cap:
                kwargs[name] = cap
    return original


def _guard_call(
    log: CallLog,
    entry: str,
    kwargs: dict[str, object],
    *,
    local_origin: str,
    local_model: str,
    contract: ModeContract,
    token_cap: int | None = None,
) -> CallRecord:
    """Refuse a call that is not this deployment's local call in this mode; else open its record.

    With thinking on, a per-call ``max_tokens`` below ``token_cap`` is raised to it, in place.
    """
    model = str(kwargs.get("model"))
    api_base = kwargs.get("api_base")
    if model != local_model:
        raise log.refuse(f"{entry}: model {model!r} is not the local deployment {local_model!r}")
    if not isinstance(api_base, str) or _origin(api_base) != local_origin:
        raise log.refuse(f"{entry}: the endpoint of a {model!r} call is not the local origin")
    block = _template_kwargs(kwargs)
    sent = block.get("enable_thinking") if block is not None else None
    thinking = sent if isinstance(sent, bool) else None
    matches: bool | None = None
    if contract.expected is not None:
        wire = {name: (block or {}).get(name) for name in contract.expected}
        if wire != contract.expected:
            raise log.refuse(
                f"{entry}: thinking controls on the wire are {wire!r}, "
                f"not the {contract.mode!r} mode's {contract.expected!r}"
            )
        matches = True
    tools = kwargs.get("tools")
    original = (
        _raise_token_cap(kwargs, token_cap) if contract.thinks and token_cap is not None else None
    )
    max_tokens = kwargs.get("max_tokens", kwargs.get("max_completion_tokens"))
    if original is None and isinstance(max_tokens, int):
        original = max_tokens
    return log.open_call(
        CallRecord(
            seq=0,
            entry=entry,
            model=model,
            stream=bool(kwargs.get("stream")),
            max_tokens=max_tokens if isinstance(max_tokens, int) else None,
            max_tokens_original=original,
            tool_choice=_tool_choice(kwargs.get("tool_choice")),
            tools=len(tools) if isinstance(tools, list) else 0,
            chat_template_kwargs=block,
            mode=contract.mode,
            thinking_on_request=thinking,
            thinking_matches_mode=matches,
            controls_sent=_controls_sent(kwargs, block),
            started_s=time.monotonic(),
        )
    )


def _make_tripwire(
    log: CallLog,
    entry: str,
    original: Callable[..., object],
    *,
    local_origin: str,
    local_model: str,
    contract: ModeContract,
    token_cap: int | None = None,
) -> Callable[..., object]:
    """Wrap one litellm entry point: guard the call, then record its outcome."""
    is_async = inspect.iscoroutinefunction(original)

    def finish(record: CallRecord, result: object) -> object:
        if record.stream:
            return _StreamTap(result, record)
        _absorb(record, result)
        _close(record)
        return result

    if is_async:

        async def guarded_async(*args: object, **kwargs: object) -> object:
            if args:
                raise log.refuse(f"{entry}: a positional call cannot be checked")
            record = _guard_call(
                log,
                entry,
                kwargs,
                local_origin=local_origin,
                local_model=local_model,
                contract=contract,
                token_cap=token_cap,
            )
            try:
                return finish(record, await cast("Awaitable[object]", original(**kwargs)))
            except BaseException as exc:
                _close(record, exc)
                raise

        return guarded_async

    def guarded_sync(*args: object, **kwargs: object) -> object:
        if args:
            raise log.refuse(f"{entry}: a positional call cannot be checked")
        record = _guard_call(
            log,
            entry,
            kwargs,
            local_origin=local_origin,
            local_model=local_model,
            contract=contract,
            token_cap=token_cap,
        )
        try:
            return finish(record, original(**kwargs))
        except BaseException as exc:
            _close(record, exc)
            raise

    return guarded_sync


def _address_is_allowed(
    address: object, allowed_ips: frozenset[str], allowed_names: set[str]
) -> bool:
    """Loopback, a unix socket, or the SLM origin: nothing else.

    Defence in depth only. It allows by IP, so it does not guard against another API on a CDN
    edge address that the SLM origin shares, and loopback is open. The litellm tripwire is the
    guard.
    """
    if isinstance(address, (str, bytes)):  # AF_UNIX
        return True
    if not isinstance(address, tuple) or not address:
        return False
    host = str(address[0])
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return host.lower() in allowed_names
    return ip.is_loopback or str(ip) in allowed_ips


# ── 4. the context ────────────────────────────────────────────────────────────


@contextmanager
def qwen4_run(
    roles: Sequence[str] = STUDY_ROLES,
    *,
    mode: str,
    deployment: str = DEPLOYMENT_KEY,
    calls_path: Path | None = None,
) -> Iterator[CallLog]:
    """Run the body on one local deployment in ``mode``, with the four guarantees in force.

    Args:
        mode: A mode that the deployment declares. Any other mode is refused.
        roles: The role names that resolve to ``deployment`` inside the body. Any other role
            keeps its own binding.
        deployment: The catalog key of the local deployment (default :data:`DEPLOYMENT_KEY`).
            A deployment whose placement is not LOCAL is refused.
        calls_path: Where to write the call record. It is written when the body ends, however
            it ends: a harness error or a swallowed refusal must not lose the record of the
            run that needs it most.

    Yields:
        The :class:`CallLog` that the tripwires fill.

    Raises:
        DriverRefusal: On entry, a guarantee does not hold. On exit, a refusal happened inside
            the body, even if a producer caught the exception that carried it.
    """
    from personal_agent.config import model_loader, settings  # noqa: PLC0415
    from personal_agent.config.setting_overrides import (  # noqa: PLC0415
        deployment_overrides,
        role_overrides,
    )

    check_substrate(cast("SubstrateView", settings))
    if role_overrides() or deployment_overrides():
        raise DriverRefusal("a stored role or deployment override is loaded: it could move a role")
    config = model_loader.load_model_config()
    contract = check_local_target(config, deployment, mode)
    definition = config.models[deployment]
    if not definition.endpoint:
        raise DriverRefusal(f"{deployment!r} resolves no local endpoint")
    local_origin, local_model = _origin(definition.endpoint), f"openai/{definition.id}"
    endpoint = urlparse(definition.endpoint)
    names_to_allow = {(endpoint.hostname or "").lower()}
    allowed_ips = _resolve_ips(endpoint.hostname or "", endpoint.port)

    log = CallLog()
    restore: list[Callable[[], None]] = []

    def patch(owner: object, name: str, value: object) -> None:
        original, own = getattr(owner, name), name in vars(owner)
        setattr(owner, name, value)
        restore.append(
            (lambda: setattr(owner, name, original)) if own else (lambda: delattr(owner, name))
        )

    try:
        # (1) The mode: the loader returns the copy with this default mode to every caller.
        for loader in ("_load_model_config_at_path", "_load_model_config_with_overrides"):
            original_loader = getattr(model_loader, loader)
            patch(
                model_loader,
                loader,
                lambda *a, _o=original_loader, **k: _with_mode(_o(*a, **k), deployment, mode),
            )

        # (2) The route: every loaded module that holds the resolver gets the redirecting one.
        original_resolver = model_loader.resolve_role_model_key
        moved = frozenset(roles)
        active = [True]
        # A module that is first imported inside the body keeps this function after the exit,
        # so it must stop redirecting when the run ends.
        restore.append(lambda: active.__setitem__(0, False))

        def resolver(
            role: str, *, config_path: Path | str | None = None, root: Path | None = None
        ) -> str:
            if active[0] and role in moved:
                return deployment
            return original_resolver(role, config_path=config_path, root=root)

        # Only our own packages: getattr on a lazy third-party module would import it.
        ours = [
            m
            for n, m in list(sys.modules.items())
            if n.split(".")[0] in ("personal_agent", "scripts") and isinstance(m, ModuleType)
        ]
        for module in ours:
            if getattr(module, "resolve_role_model_key", None) is original_resolver:
                patch(module, "resolve_role_model_key", resolver)
                log.rebound_modules += 1
        for role in moved:
            if resolver(role) != deployment:
                raise DriverRefusal(f"role {role!r} does not resolve to {deployment!r}")
        stale = [
            m.__name__
            for m in ours
            if getattr(m, "resolve_role_model_key", resolver) is original_resolver
        ]
        if stale:
            raise DriverRefusal(f"a module still holds the original resolver: {stale[:3]}")
        _check_producer_view(moved, deployment, mode, definition.modes[mode])

        # (3) The tripwires, at every litellm entry point and at the socket.
        import litellm  # noqa: PLC0415

        for entry in _LITELLM_ENTRY_POINTS:
            if hasattr(litellm, entry):
                patch(
                    litellm,
                    entry,
                    _make_tripwire(
                        log,
                        entry,
                        getattr(litellm, entry),
                        local_origin=local_origin,
                        local_model=local_model,
                        contract=contract,
                        token_cap=definition.max_tokens,
                    ),
                )

        def guard_socket(method: Callable[..., object]) -> Callable[..., object]:
            def guarded(self: socket.socket, address: object, *rest: object) -> object:
                if not _address_is_allowed(address, allowed_ips, names_to_allow | {"localhost"}):
                    raise log.refuse(
                        "a connection to a host that is not loopback or the SLM origin"
                    )
                return method(self, address, *rest)

            return guarded

        patch(socket.socket, "connect", guard_socket(socket.socket.connect))
        patch(socket.socket, "connect_ex", guard_socket(socket.socket.connect_ex))

        yield log
    finally:
        if calls_path is not None:
            log.write_jsonl(calls_path)
        for undo in reversed(restore):
            undo()
    if log.refusals:
        raise DriverRefusal(
            f"{len(log.refusals)} call(s) refused inside the run: {log.refusals[0]}"
        )


def _resolve_ips(host: str, port: int | None) -> frozenset[str]:
    """Addresses of the SLM host, or none when it does not resolve (the guard then fails closed)."""
    try:
        infos = socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
    except OSError:
        return frozenset()
    return frozenset(str(info[4][0]).split("%", 1)[0] for info in infos)


def _check_producer_view(roles: frozenset[str], deployment: str, mode: str, spec: ModeSpec) -> None:
    """Call the names that the producers hold and check what the reflection client resolves.

    The reflection (FRE-1938) builds its client with ``get_llm_client_for_key`` from the key
    that ``reflection.py`` resolves. That client must see the local deployment in ``mode``, with
    the mode's own spec.
    """
    from personal_agent.llm_client.factory import get_llm_client_for_key  # noqa: PLC0415
    from personal_agent.llm_client.models import Placement  # noqa: PLC0415

    client = get_llm_client_for_key(deployment, budget_role="captains_log", mode=mode)
    definition = getattr(client, "model_def", None)
    if (
        definition is None
        or getattr(client, "placement", None) is not Placement.LOCAL
        or definition.resolve_mode() != spec
    ):
        raise DriverRefusal(
            f"the reflection client does not see a local deployment in {mode!r} mode"
        )
    for name in (
        "personal_agent.second_brain.session_summary",
        "personal_agent.second_brain.entity_extraction",
    ):
        held = getattr(sys.modules.get(name), "resolve_role_model_key", None)
        role = "session_summary" if name.endswith("session_summary") else "entity_extraction"
        if held is not None and role in roles and held(role) != deployment:
            raise DriverRefusal(f"{name} resolves {role!r} to another deployment")


# ── 5. runners ────────────────────────────────────────────────────────────────


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def _seal(directory: Path) -> None:
    """Set every file below ``directory`` to mode 600 and every directory to 700."""
    for entry in directory.rglob("*"):
        entry.chmod(0o700 if entry.is_dir() else 0o600)


def new_run_dir(
    out_dir: Path, harness: str, mode: str, run_id: str, deployment: str = DEPLOYMENT_KEY
) -> Path:
    """Create the private directory of one run, and refuse if it exists.

    A second run must not overwrite the first, and runs of two modes or two deployments with
    the same id must not meet. The directory is ``<harness>/<mode>/<run_id>`` for the default
    deployment (the layout of FRE-1902) and ``<harness>/<deployment>/<mode>/<run_id>`` for any
    other.

    Args:
        out_dir: The private output root.
        harness: The harness name, one directory level.
        mode: The run's mode, one directory level.
        run_id: The run identifier: letters, digits, dot, dash and underscore.
        deployment: The catalog key of the deployment, one directory level when it is not the
            default.

    Returns:
        The new directory, mode 700.

    Raises:
        DriverRefusal: The mode, the deployment or the run id is not a plain name, or the
            directory exists.
    """
    for label, value in (("mode", mode), ("deployment", deployment), ("run id", run_id)):
        if not _RUN_ID.fullmatch(value):
            raise DriverRefusal(f"{label} {value!r} is not a plain name")
    parts = (harness, mode) if deployment == DEPLOYMENT_KEY else (harness, deployment, mode)
    target = out_dir.joinpath(*parts, run_id)
    shown = "/".join((*parts, run_id))
    if target.exists():
        raise DriverRefusal(f"{shown} exists: a run never overwrites another")
    for depth in range(1, len(parts) + 1):
        _private_dir(out_dir.joinpath(*parts[:depth]))
    target.mkdir(mode=0o700)
    return target


def _start_run(out_dir: Path, harness: str, deployment: str, mode: str, run_id: str) -> Path:
    """Refuse a deployment or mode that cannot run, then create the run directory."""
    preflight(deployment, mode)
    return new_run_dir(out_dir, harness, mode, run_id, deployment)


def run_span(
    out_dir: Path,
    *,
    run_id: str,
    mode: str,
    samples: int,
    limit: int | None,
    deployment: str = DEPLOYMENT_KEY,
) -> int:
    """The FRE-1281 span-extraction corpus, all partitions, like for like with October."""
    target = _start_run(out_dir, "span", deployment, mode, run_id)
    with qwen4_run(mode=mode, deployment=deployment, calls_path=target / "calls.jsonl"):
        from scripts.eval.fre1281_span_extraction import harness  # noqa: PLC0415
        from scripts.eval.fre1281_span_extraction.corpus import DEFAULT_CORPUS_PATH  # noqa: PLC0415

        harness.OUTPUT_DIR = target
        code = asyncio.run(
            harness.run(
                run_id=run_id,
                partition=None,
                corpus_path=DEFAULT_CORPUS_PATH,
                limit=limit,
                samples=samples,
                model_key=deployment,
            )
        )
    return code


def run_entity(
    out_dir: Path,
    *,
    run_id: str,
    mode: str,
    samples: int,
    limit: int | None,
    deployment: str = DEPLOYMENT_KEY,
) -> int:
    """The FRE-630 gold set. Absolute numbers only: the prompt changed after October (FRE-1739)."""
    target = _start_run(out_dir, "entity", deployment, mode, run_id)
    with qwen4_run(mode=mode, deployment=deployment, calls_path=target / "calls.jsonl"):
        from scripts.eval.fre630_extraction_quality import harness  # noqa: PLC0415
        from scripts.eval.fre630_extraction_quality.matching import (  # noqa: PLC0415
            DEFAULT_FUZZY_THRESHOLD,
        )

        args = argparse.Namespace(
            run_id=run_id,
            gold_set=harness.DEFAULT_GOLD_SET,
            samples=samples,
            limit=limit or 0,
            fuzzy_threshold=DEFAULT_FUZZY_THRESHOLD,
            out=str(target),
        )
        report = asyncio.run(harness._run(args))
        harness._write_outputs(report, str(target))
    return 0


def run_session(
    out_dir: Path,
    *,
    run_id: str,
    mode: str,
    only: str | None,
    limit: int | None,
    deployment: str = DEPLOYMENT_KEY,
) -> int:
    """The session-digest fixture sets under the test substrate (AC-8, AC-10, AC-12, AC-13)."""
    target = _start_run(out_dir, "session", deployment, mode, run_id)
    with qwen4_run(mode=mode, deployment=deployment, calls_path=target / "calls.jsonl"):
        from scripts.eval import session_digest_eval  # noqa: PLC0415

        if limit is not None:
            loader = session_digest_eval._load

            def truncated(name: str) -> dict[str, object]:
                payload = loader(name)
                payload["cases"] = payload["cases"][:limit]
                return cast("dict[str, object]", payload)

            session_digest_eval._load = truncated
        argv = ["session_digest_eval", "--out", str(target / "report.json")]
        argv += ["--set", only] if only else []
        sys.argv = argv
        code = asyncio.run(session_digest_eval.main())
    return code


CAPTAINS_LOG_SIDE_B = "outputs-sonnet.jsonl"


def stage_captains_log_inputs(target: Path, inputs: Path) -> Path:
    """Copy the stored turns c01 to c10, and side B (the Sonnet outputs), into ``target``.

    The copy is the only read of the archive. ``pull`` is never run: it overwrites the inputs
    with new production turns. Side B must sit beside the inputs, and the run refuses without
    it, because a run that cannot be judged as a pair is not worth the Mac's time.

    Args:
        target: The private run directory.
        inputs: The archived ``inputs.jsonl``.

    Returns:
        The path of the staged inputs.

    Raises:
        DriverRefusal: Side B is missing, or a turn of c01 to c10 is missing from a file.
    """
    side_b = inputs.parent / CAPTAINS_LOG_SIDE_B
    if not side_b.is_file():
        raise DriverRefusal(f"side B ({CAPTAINS_LOG_SIDE_B}) is not beside the inputs")
    wanted = [f"c{n:02d}" for n in range(1, 11)]
    for source in (inputs, side_b):
        rows = [
            json.loads(line) for line in source.read_text(encoding="utf-8").splitlines() if line
        ]
        kept = [r for r in rows if r.get("rid") in wanted]
        missing = sorted(set(wanted) - {str(r["rid"]) for r in kept})
        if missing:
            raise DriverRefusal(f"{source.name} lacks {missing}")
        path = target / source.name
        path.write_text("".join(json.dumps(r) + "\n" for r in kept), encoding="utf-8")
        path.chmod(0o600)
    return target / inputs.name


def run_captains_log(
    out_dir: Path,
    *,
    run_id: str,
    mode: str,
    inputs: Path,
    limit: int | None,
    deployment: str = DEPLOYMENT_KEY,
) -> int:
    """``generate`` on the stored turns c01 to c10. Never ``pull`` and never ``judge``."""
    target = _start_run(out_dir, "captains-log", deployment, mode, run_id)
    staged = stage_captains_log_inputs(target, inputs)
    with qwen4_run(mode=mode, deployment=deployment, calls_path=target / "calls.jsonl"):
        from scripts.eval.fre1628_captains_log_ab import harness  # noqa: PLC0415

        arm = "qwen4" if deployment == DEPLOYMENT_KEY else deployment
        harness.ARMS[arm] = deployment
        harness.OUT_DIR = target
        harness.INPUTS = staged
        code = asyncio.run(harness.generate(arm, limit=limit))
    return code


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the subcommand, pin the test substrate, and run one harness on a local deployment."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    sub = parser.add_subparsers(dest="harness", required=True)
    for name in ("span", "entity"):
        p = sub.add_parser(name)
        p.add_argument("--run-id", required=True)
        p.add_argument("--mode", required=True, help="a mode that the deployment declares")
        p.add_argument("--deployment", default=DEPLOYMENT_KEY, help=_DEPLOYMENT_HELP)
        p.add_argument("--samples", type=int, default=1)
        p.add_argument("--limit", type=int, default=None)
    p_session = sub.add_parser("session")
    p_session.add_argument("--run-id", required=True)
    p_session.add_argument("--mode", required=True, help="a mode that the deployment declares")
    p_session.add_argument("--deployment", default=DEPLOYMENT_KEY, help=_DEPLOYMENT_HELP)
    p_session.add_argument("--set", dest="only", choices=["ac8", "ac10", "ac12", "ac13"])
    p_session.add_argument("--limit", type=int, default=None)
    p_cl = sub.add_parser("captains-log")
    p_cl.add_argument("--run-id", required=True)
    p_cl.add_argument("--mode", required=True, help="a mode that the deployment declares")
    p_cl.add_argument("--deployment", default=DEPLOYMENT_KEY, help=_DEPLOYMENT_HELP)
    p_cl.add_argument("--inputs", type=Path, required=True)
    p_cl.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(argv)

    os.umask(0o077)
    pin_test_substrate_env()
    try:
        preflight(args.deployment, args.mode)
    except DriverRefusal as exc:
        parser.error(str(exc))
    out_dir = _private_dir(args.out_dir)
    code = 1
    try:
        match args.harness:
            case "span":
                code = run_span(
                    out_dir,
                    run_id=args.run_id,
                    mode=args.mode,
                    samples=args.samples,
                    limit=args.limit,
                    deployment=args.deployment,
                )
            case "entity":
                code = run_entity(
                    out_dir,
                    run_id=args.run_id,
                    mode=args.mode,
                    samples=args.samples,
                    limit=args.limit,
                    deployment=args.deployment,
                )
            case "session":
                code = run_session(
                    out_dir,
                    run_id=args.run_id,
                    mode=args.mode,
                    only=args.only,
                    limit=args.limit,
                    deployment=args.deployment,
                )
            case "captains-log":
                code = run_captains_log(
                    out_dir,
                    run_id=args.run_id,
                    mode=args.mode,
                    inputs=args.inputs,
                    limit=args.limit,
                    deployment=args.deployment,
                )
    finally:
        with contextlib.suppress(OSError):
            _seal(out_dir)
    return code


if __name__ == "__main__":
    sys.exit(main())
