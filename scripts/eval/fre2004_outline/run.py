"""FRE-2004: the driver of the offline check of the living outline.

It plays an interview. The invented person (``life_story.json``) says its 60 statements in 15 user turns,
3 to 5 statements each, in the random order of the file. The model answers with the real first prompt of
an owner turn, the text of the skill and the two real tools. The tools run against the TEST Postgres,
through the real tool layer. Each turn may take several tool rounds. The history stays inside one
conversation. After turn 8 a new conversation starts with an empty history, so the outline must carry
the knowledge. At the end the driver exports the outline, runs ``score.py`` and writes a folder.

Safety:
    * It refuses to run unless both database URLs point at the test stack (port 5433). ``main`` sets them
      itself before it imports the application, and it never reads a ``.env`` value.
    * It calls the model that you name and no other service. It makes no paid call by itself: the
      endpoint is yours to choose.
    * ``--plan`` prints the 15 turns and stops. It needs no database and no model.

Usage:
    uv run python -m scripts.eval.fre2004_outline.run --base-url http://HOST:PORT --model NAME \
        [--extra-json '{"chat_template_kwargs": {"enable_thinking": false}}'] [--out DIR]

Output folder: ``conversation_1.json``, ``conversation_2.json`` (every message, with the reasoning of the
model when the endpoint sends it), ``outline.json`` (entries and changes), ``outline.md``, ``score.json``,
``metrics.json`` and ``run.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

import httpx
from scripts.eval.fre2004_outline import score as scorer

from personal_agent.turn_message_context import (
    bind_session_visibility,
    bind_turn_message,
    reset_session_visibility,
    reset_turn_message,
)

_HERE = Path(__file__).parent
_STORY = _HERE / "life_story.json"
_ROOT = Path(__file__).resolve().parents[3]
_MIGRATION = _ROOT / "docker" / "postgres" / "migrations" / "0063_living_outline.sql"

#: The statements of each user turn. 15 turns, 60 statements.
TURN_SIZES: tuple[int, ...] = (3, 5, 4, 4, 3, 5, 4, 4, 4, 3, 5, 4, 4, 4, 4)
#: The turn after which the conversation starts again with an empty history.
SPLIT_AFTER_TURN = 8
SKILL = "living-outline"

_OPENERS: tuple[str, ...] = (
    "I would like to build an outline of my life with you, over many conversations. Here is how it starts.",
    "Let me go on with my life outline.",
    "A few more things came back to me for the outline.",
    "More for the outline of my life.",
    "Let me add some things, in no special order.",
    "Here is another batch for my life outline.",
    "Some more from my memory, for the outline.",
    "Next, things for the life outline.",
    "Hello again. We are building an outline of my life over many conversations. Let us go on with it.",
    "Some things about the middle years, for the outline.",
    "Some more for the outline, as they come to me.",
    "Here are more facts for my life outline.",
    "A few things I forgot to say before, for the outline.",
    "More for the outline, please.",
    "The last ones for today, for the outline of my life.",
)


# ── the plan ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Turn:
    """One user turn.

    Attributes:
        number: From 1.
        statement_ids: The ids of the statements that the turn says.
        text: The words of the user.
        conversation: 1 or 2. Turn 9 starts conversation 2.
    """

    number: int
    statement_ids: tuple[str, ...]
    text: str
    conversation: int


def plan_turns(story: Mapping[str, Any]) -> list[Turn]:
    """Cut the script of the story into the 15 user turns.

    Args:
        story: The parsed ``life_story.json``.

    Returns:
        The turns, in order. The statements keep the order of the file.

    Raises:
        ValueError: The script does not hold exactly the statements that ``TURN_SIZES`` take.
    """
    script = list(story["script"])
    if len(script) != sum(TURN_SIZES):
        raise ValueError(
            f"the script holds {len(script)} statements, the plan takes {sum(TURN_SIZES)}"
        )
    turns: list[Turn] = []
    start = 0
    for number, size in enumerate(TURN_SIZES, start=1):
        chunk = script[start : start + size]
        start += size
        text = _OPENERS[number - 1] + " " + " ".join(item["say"] for item in chunk)
        turns.append(
            Turn(
                number=number,
                statement_ids=tuple(item["id"] for item in chunk),
                text=text,
                conversation=1 if number <= SPLIT_AFTER_TURN else 2,
            )
        )
    return turns


# ── the model ───────────────────────────────────────────────────────────────


class ModelError(RuntimeError):
    """The endpoint did not give a usable answer."""


class Model(Protocol):
    """A chat endpoint."""

    async def chat(
        self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Send the messages and the tools, and return ``message``, ``usage`` and ``finish_reason``."""
        ...


class HttpModel:
    """An OpenAI-compatible chat endpoint (``POST {base}/v1/chat/completions``)."""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        extra: Mapping[str, Any] | None = None,
        temperature: float | None = None,
        api_key: str | None = None,
        timeout: float = 900.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Set the endpoint.

        Args:
            base_url: The origin of the endpoint, with or without ``/v1``.
            model: The model name that the endpoint knows.
            extra: Fields that go into every request body, for example the thinking settings.
            temperature: The temperature, or ``None`` to leave it to the endpoint.
            api_key: A bearer token, or ``None``. Never logged and never written to the output.
            timeout: Seconds for one request.
            transport: A transport for a test.
        """
        base = base_url.rstrip("/")
        self._url = (
            f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        )
        self._model = model
        self._extra = dict(extra or {})
        self._temperature = temperature
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def chat(
        self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Send one request.

        Args:
            messages: The system prompt and the history.
            tools: The tool definitions.

        Returns:
            ``message`` (the assistant message), ``usage`` and ``finish_reason``.

        Raises:
            ModelError: The request failed or the answer has no message.
        """
        body: dict[str, Any] = {
            "model": self._model,
            "messages": list(messages),
            "tools": list(tools),
            "tool_choice": "auto",
            **self._extra,
        }
        if self._temperature is not None:
            body["temperature"] = self._temperature
        try:
            response = await self._client.post(self._url, json=body, headers=self._headers)
            response.raise_for_status()
            data = response.json()
            choice = data["choices"][0]
            return {
                "message": choice["message"],
                "usage": data.get("usage") or {},
                "finish_reason": choice.get("finish_reason"),
            }
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            raise ModelError(f"{type(exc).__name__}: {str(exc)[:300]}") from exc

    async def close(self) -> None:
        """Close the connection."""
        await self._client.aclose()


# ── the tools ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ToolOutcome:
    """What one tool call gave back.

    Attributes:
        content: The text of the tool message that the model reads.
        ok: Whether the call succeeded.
    """

    content: str
    ok: bool


class ToolRunner(Protocol):
    """Runs the tool calls of one conversation."""

    def definitions(self) -> list[dict[str, Any]]:
        """Return the tool definitions that the model holds now."""
        ...

    async def call(self, name: str, arguments: str, *, turn: int) -> ToolOutcome:
        """Run one tool call. ``arguments`` is the JSON text that the model wrote."""
        ...


class RealTools:
    """The real registry and the real tool layer, for one user and one conversation."""

    def __init__(self, registry: Any, user_id: UUID, session_id: UUID, *, preload: bool) -> None:
        """Bind the tools to a user and a session.

        Args:
            registry: The tool registry of the owner turn.
            user_id: The invented user.
            session_id: The conversation. Its row exists in ``sessions``.
            preload: ``True`` gives the two outline tools from the start. ``False`` reveals them when
                the model loads the skill with ``read_skill``, as a real turn does.
        """
        from personal_agent.governance.models import Mode  # noqa: PLC0415
        from personal_agent.orchestrator.skills import tools_revealed_by  # noqa: PLC0415
        from personal_agent.tools import ToolExecutionLayer  # noqa: PLC0415

        self._registry = registry
        self._mode = Mode.NORMAL
        self._user_id = user_id
        self._session_id = session_id
        self._layer = ToolExecutionLayer(registry)
        self._revealed: set[str] = set(tools_revealed_by(SKILL)) if preload else set()
        self._reveal_by_skill = tools_revealed_by
        self._traces: dict[int, Any] = {}

    def definitions(self) -> list[dict[str, Any]]:
        """Return the tools of the owner turn, with the revealed ones.

        Returns:
            The definitions in OpenAI format.
        """
        from personal_agent.orchestrator.prompt_prefix import (
            primary_tool_definitions,  # noqa: PLC0415
        )

        return primary_tool_definitions(self._registry, self._mode, self._revealed)

    async def call(self, name: str, arguments: str, *, turn: int) -> ToolOutcome:
        """Run one call through the real tool layer, and render it as a turn does.

        Args:
            name: The tool name.
            arguments: The JSON text of the arguments.
            turn: The user turn, for the trace id.

        Returns:
            The content of the tool message.
        """
        from personal_agent.telemetry.trace import TraceContext  # noqa: PLC0415
        from personal_agent.tools.contract import (  # noqa: PLC0415
            dispatch_error,
            failure_payload,
            render_content,
        )

        try:
            parsed = json.loads(arguments) if arguments.strip() else {}
            if not isinstance(parsed, dict):
                raise ValueError("the arguments are not an object")
        except ValueError:
            detail = dispatch_error(
                "invalid_json_arguments",
                "The arguments are not a JSON object.",
                retryable=True,
                next_action="Call again with a valid JSON object.",
            )
            return ToolOutcome(json.dumps(failure_payload(detail)), False)
        trace = self._traces.setdefault(
            turn,
            TraceContext.new_trace(
                user_id=self._user_id, session_id=str(self._session_id), authenticated=True
            ),
        )
        result = await self._layer.execute_tool(
            name, parsed, trace, session_id=str(self._session_id), tool_call_id=None
        )
        found = self._registry.get_tool(name)
        bound = found[0].max_result_tokens if found else None
        content = render_content(
            output=result.output,
            error_detail=None if result.success else result.error_detail,
            **({"max_result_tokens": bound} if bound else {}),
        )
        if name == "read_skill" and result.success and isinstance(result.output, dict):
            loaded = str(result.output.get("skill_name", ""))
            if loaded and "body" in result.output:
                self._revealed |= set(self._reveal_by_skill(loaded))
        return ToolOutcome(content, result.success)


# ── the first prompt ────────────────────────────────────────────────────────


@contextlib.contextmanager
def owner_turn(*, outline: bool = True) -> Iterator[Any]:
    """Set the largest owner turn, as ``test_fre1944_base_prompt_size`` does, and restore it at the end.

    Every gated tool is on (with invented credentials that no tool uses), and the switch of the outline
    is set. The registry is the one of the owner's first call.

    Args:
        outline: The value of ``outline_enabled``.

    Yields:
        The tool registry.
    """
    from pydantic import SecretStr  # noqa: PLC0415

    import personal_agent.orchestrator.prompts as prompts_module  # noqa: PLC0415
    import personal_agent.tools as tools_module  # noqa: PLC0415
    import personal_agent.tools.read_skill as read_skill_module  # noqa: PLC0415
    from personal_agent.config import settings  # noqa: PLC0415
    from personal_agent.config.env_loader import Environment  # noqa: PLC0415
    from personal_agent.owner_context import bind_owner_turn, reset_owner_turn  # noqa: PLC0415
    from personal_agent.tools.registry import ToolRegistry  # noqa: PLC0415

    values: dict[str, Any] = {
        "environment": Environment.PRODUCTION,
        "primitive_tools_enabled": True,
        "location_enabled": True,
        "tool_result_compression_enabled": True,
        "dev_agent_supervisor_enabled": True,
        "r2_endpoint_url": "https://r2.example.invalid",
        "r2_access_key_id": "test-key",
        "r2_secret_access_key": "test-secret",
        "google_calendar_sa_key_b64": SecretStr("made-up-key"),
        "google_calendar_id": SecretStr("made-up-id"),
        "outline_enabled": outline,
    }
    saved = {name: getattr(settings, name) for name in values}
    old_skill_tool = read_skill_module.read_skill_tool
    old_registry = tools_module._default_registry
    old_cache = (prompts_module._tool_awareness_cache, prompts_module._tool_awareness_cache_time)
    for name, value in values.items():
        setattr(settings, name, value)
    # The name list of `read_skill` is built when the module loads, so the switch needs the rebuilt tool.
    read_skill_module.read_skill_tool = read_skill_module.build_read_skill_tool()
    registry = ToolRegistry()
    tools_module.register_mvp_tools(registry)
    tools_module._default_registry = registry
    prompts_module._tool_awareness_cache = None
    prompts_module._tool_awareness_cache_time = 0.0
    token = bind_owner_turn(True)
    try:
        yield registry
    finally:
        reset_owner_turn(token)
        for name, value in saved.items():
            setattr(settings, name, value)
        read_skill_module.read_skill_tool = old_skill_tool
        tools_module._default_registry = old_registry
        prompts_module._tool_awareness_cache, prompts_module._tool_awareness_cache_time = old_cache


async def build_first_prompt(registry: Any) -> tuple[str, list[dict[str, Any]]]:
    """Build the start of an owner's first call, for an invented operator.

    It uses the functions of a turn, as ``measure_first_prompt`` in ``test_fre1944_base_prompt_size``.

    Args:
        registry: The registry of the owner turn.

    Returns:
        The system prompt, and the tool definitions of a session with no revealed tool.
    """
    from unittest.mock import AsyncMock, MagicMock  # noqa: PLC0415

    from personal_agent.governance.models import Mode  # noqa: PLC0415
    from personal_agent.llm_client.models import ToolCallingStrategy  # noqa: PLC0415
    from personal_agent.orchestrator.prompt_prefix import (  # noqa: PLC0415
        assemble_base_system_prompt,
        prepend_tool_prompts,
        primary_tool_definitions,
        prompt_tool_names,
    )
    from personal_agent.orchestrator.prompts import get_owner_identity  # noqa: PLC0415

    memory = MagicMock()
    memory.get_or_provision_user_person = AsyncMock(
        return_value={
            "name": "Example Owner",
            "location": "Exampleville",
            "pronouns": "they/them",
            "role": "tester",
            "languages": "English",
        }
    )
    identity = await get_owner_identity(memory, uuid4(), "owner@example.invalid", "Example Owner")
    names = prompt_tool_names(registry, Mode.NORMAL)
    definitions = primary_tool_definitions(registry, Mode.NORMAL, ())
    base = assemble_base_system_prompt(identity.stanza, names)
    prompt, _ = prepend_tool_prompts(
        base,
        tool_strategy=ToolCallingStrategy.NATIVE,
        prompt_injected_tool_text=None,
        tool_names=names,
    )
    return prompt, definitions


async def skill_text(registry: Any, user_id: UUID) -> str:
    """Return the body of the skill, as ``read_skill`` gives it.

    Args:
        registry: The registry of the owner turn.
        user_id: The invented user.

    Returns:
        The text.
    """
    from personal_agent.telemetry.trace import TraceContext  # noqa: PLC0415

    found = registry.get_tool("read_skill")
    assert found is not None
    result = await found[1](name=SKILL, ctx=TraceContext.new_trace(user_id=user_id))
    return str(result["body"])


# ── one conversation ────────────────────────────────────────────────────────


@dataclass
class TurnRecord:
    """What one user turn did."""

    number: int
    conversation: int
    rounds: int = 0
    questions: int = 0
    tool_calls: int = 0
    tool_failures: int = 0
    hit_round_limit: bool = False
    final_text: str = ""
    texts: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class Metrics:
    """What the whole run counts."""

    turns: list[TurnRecord] = field(default_factory=list)
    changes_without_said: list[dict[str, Any]] = field(default_factory=list)
    near_hints: int = 0
    shown_pairs: set[tuple[int, int]] = field(default_factory=set)
    refusals: Counter[str] = field(default_factory=Counter)
    contradictions_listed: int = 0
    inferred_adds: int = 0

    def questions_per_turn(self) -> list[int]:
        """Return the number of questions that the model asked in each turn."""
        return [t.questions for t in self.turns]


_WORD_OPS = frozenset({"correct", "retire", "resolve"})


def _note_near_pairs(metrics: Metrics, item: Mapping[str, Any]) -> None:
    """Remember the pairs that a ``Near:`` hint showed to the model."""
    line = str(item.get("line", ""))
    hint = line.split("Near:", 1)[1].split("If both", 1)[0]
    for other in re.findall(r"#(\d+)", hint):
        metrics.shown_pairs.add(tuple(sorted((int(item.get("n", 0)), int(other)))))  # type: ignore[arg-type]


def _note_listed_pairs(metrics: Metrics, content: str) -> None:
    """Remember the pairs that an ``outline_read`` listed as possible contradictions."""
    try:
        listed = json.loads(content).get("possible_contradictions", [])
    except ValueError, AttributeError:
        return
    for pair in listed if isinstance(listed, list) else []:
        if isinstance(pair, dict) and "a" in pair and "b" in pair:
            metrics.shown_pairs.add(tuple(sorted((int(pair["a"]), int(pair["b"])))))  # type: ignore[arg-type]


def _watch_call(
    metrics: Metrics, turn: int, name: str, arguments: str, outcome: ToolOutcome
) -> None:
    """Count what a tool call says about the rules of the skill."""
    if name == "outline_read":
        _note_listed_pairs(metrics, outcome.content)
        return
    if name != "outline_change":
        return
    try:
        ops = json.loads(arguments).get("ops", [])
    except ValueError, AttributeError:
        return
    for op in ops if isinstance(ops, list) else []:
        if not isinstance(op, dict):
            continue
        if op.get("op") in _WORD_OPS and op.get("basis") != "said":
            metrics.changes_without_said.append(
                {"turn": turn, "op": op.get("op"), "n": op.get("n"), "basis": op.get("basis")}
            )
        if op.get("op") == "add" and op.get("basis") == "inferred":
            metrics.inferred_adds += 1
    try:
        results = json.loads(outcome.content).get("results", [])
    except ValueError, AttributeError:
        return
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict):
            continue
        if item.get("ok") and "Near:" in str(item.get("line", "")):
            metrics.near_hints += 1
            _note_near_pairs(metrics, item)
        if item.get("ok") and item.get("op") == "contradict":
            metrics.contradictions_listed += 1
        elif item.get("ok") is False and item.get("code"):
            metrics.refusals[str(item["code"])] += 1


async def play_conversation(
    turns: Sequence[Turn],
    *,
    model: Model,
    tools: ToolRunner,
    system_prompt: str,
    metrics: Metrics,
    max_rounds: int,
) -> list[dict[str, Any]]:
    """Play the turns of one conversation with a history that grows.

    Args:
        turns: The user turns of this conversation.
        model: The chat endpoint.
        tools: The tools of this conversation.
        system_prompt: The system prompt.
        metrics: Where to count.
        max_rounds: The most model calls for one user turn.

    Returns:
        The raw messages of the conversation: what the endpoint sent, with its reasoning when it sends it.
    """
    history: list[dict[str, Any]] = []
    raw: list[dict[str, Any]] = []
    restore = bind_turn_message(None)
    # The driver is a private conversation of an invented person: the tools refuse any other value.
    restore_visibility = bind_session_visibility("private")
    try:
        for turn in turns:
            # The tool checks the quote of a correction against the message of this turn.
            bind_turn_message(turn.text)
            record = TurnRecord(number=turn.number, conversation=turn.conversation)
            metrics.turns.append(record)
            user = {"role": "user", "content": turn.text}
            history.append(user)
            raw.append({**user, "turn": turn.number})
            texts: list[str] = []
            for _ in range(max_rounds):
                reply = await model.chat(
                    [{"role": "system", "content": system_prompt}, *history], tools.definitions()
                )
                record.rounds += 1
                message = reply["message"]
                usage = reply.get("usage") or {}
                record.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                record.completion_tokens += int(usage.get("completion_tokens") or 0)
                calls = message.get("tool_calls") or []
                kept: dict[str, Any] = {
                    "role": "assistant",
                    "content": message.get("content") or "",
                }
                if calls:
                    kept["tool_calls"] = calls
                history.append(kept)
                raw.append(
                    {
                        **message,
                        "role": "assistant",
                        "turn": turn.number,
                        "finish_reason": reply.get("finish_reason"),
                    }
                )
                if message.get("content"):
                    texts.append(str(message["content"]))
                if not calls:
                    break
                for call in calls:
                    function = call.get("function") or {}
                    name, arguments = (
                        str(function.get("name", "")),
                        str(function.get("arguments") or ""),
                    )
                    outcome = await tools.call(name, arguments, turn=turn.number)
                    record.tool_calls += 1
                    record.tool_failures += 0 if outcome.ok else 1
                    _watch_call(metrics, turn.number, name, arguments, outcome)
                    result = {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": outcome.content,
                    }
                    history.append(result)
                    raw.append({**result, "turn": turn.number, "tool_name": name})
            else:
                record.hit_round_limit = True
            record.final_text = texts[-1] if texts else ""
            record.texts = texts
            record.questions = sum(text.count("?") for text in texts)
    finally:
        reset_turn_message(restore)
        reset_session_visibility(restore_visibility)
    return raw


# ── the database ────────────────────────────────────────────────────────────

_TEST_PORT = ":5433/"


def use_test_stack() -> None:
    """Point the application at the test stack and switch the outline on. Call before any import of it.

    The URLs are the committed test-only literals of ``docker-compose.test.yml`` and ``tests/conftest.py``.
    """
    os.environ["AGENT_DATABASE_URL"] = (
        "postgresql+asyncpg://seshat_app:seshat_app_dev_password@localhost:5433/personal_agent"
    )
    os.environ["AGENT_DATABASE_ADMIN_URL"] = (
        "postgresql+asyncpg://agent:agent_dev_password@localhost:5433/personal_agent"
    )
    os.environ["AGENT_OUTLINE_ENABLED"] = "true"


def assert_test_stack() -> None:
    """Refuse to go on unless both database URLs name the test stack.

    Raises:
        SystemExit: A URL does not name port 5433.
    """
    from personal_agent.config import settings  # noqa: PLC0415

    for label, url in (
        ("database_url", settings.database_url),
        ("database_admin_url", settings.database_admin_url),
    ):
        if _TEST_PORT not in str(url):
            raise SystemExit(f"refused: {label} does not point at the test stack (port 5433)")


async def apply_migration() -> None:
    """Apply migration 0063 to the test database as the admin role. It is idempotent."""
    from sqlalchemy import text  # noqa: PLC0415
    from sqlalchemy.ext.asyncio import create_async_engine  # noqa: PLC0415
    from sqlalchemy.pool import NullPool  # noqa: PLC0415

    from personal_agent.config import settings  # noqa: PLC0415

    code = "\n".join(
        line for line in _MIGRATION.read_text().splitlines() if not line.lstrip().startswith("--")
    )
    engine = create_async_engine(settings.database_admin_url, poolclass=NullPool)
    async with engine.begin() as conn:
        for statement in code.split(";"):
            body = statement.strip()
            if body and body not in ("BEGIN", "COMMIT"):
                await conn.execute(text(body))
    await engine.dispose()


async def make_user() -> UUID:
    """Insert a new invented user into the test database.

    Returns:
        Its id.
    """
    from sqlalchemy import text  # noqa: PLC0415

    from personal_agent.service.database import AsyncSessionLocal  # noqa: PLC0415

    user_id = uuid4()
    async with AsyncSessionLocal() as db:
        await db.execute(
            text("INSERT INTO users (user_id, email) VALUES (:u, :e)"),
            {"u": user_id, "e": f"fre2004-run-{user_id}@test.invalid"},
        )
        await db.commit()
    return user_id


async def make_session(user_id: UUID) -> UUID:
    """Insert one conversation row for the user.

    Args:
        user_id: The invented user.

    Returns:
        The session id.
    """
    from sqlalchemy import text  # noqa: PLC0415

    from personal_agent.service.database import AsyncSessionLocal  # noqa: PLC0415

    session_id = uuid4()
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "INSERT INTO sessions (session_id, user_id, created_at, last_active_at, messages) "
                "VALUES (:s, :u, NOW(), NOW(), '[]')"
            ),
            {"s": session_id, "u": user_id},
        )
        await db.commit()
    return session_id


async def export_outline(user_id: UUID) -> dict[str, Any]:
    """Export the only outline of the user, in the shape of the JSON export route.

    Args:
        user_id: The invented user.

    Returns:
        ``outline``, ``entries`` and ``changes``. Empty entries when the model never made an outline.
    """
    from personal_agent.outline import render, store  # noqa: PLC0415

    summaries = await store.list_outlines(user_id)
    if not summaries:
        return {"outline": None, "entries": [], "changes": []}
    row = summaries[0].outline
    entries = await store.load_entries(user_id, row.id) or []
    changes = await store.all_changes(user_id, row.id) or []
    return {
        "outline": row.as_json(),
        "entries": [render.entry_export(e) for e in sorted(entries, key=lambda e: e.n)],
        "possible": render.possible_export(entries),
        "changes": [c.as_json() for c in changes],
    }


def markdown_of(export: Mapping[str, Any]) -> str:
    """Render the export as Markdown with the program's renderer.

    Args:
        export: The result of :func:`export_outline`.

    Returns:
        The Markdown text, or an empty string when there is no outline.
    """
    from datetime import date  # noqa: PLC0415
    from uuid import UUID as _UUID  # noqa: PLC0415

    from personal_agent.outline import render  # noqa: PLC0415
    from personal_agent.outline.model import Entry  # noqa: PLC0415

    if not export.get("outline"):
        return ""

    def _d(value: str | None) -> date | None:
        return date.fromisoformat(value) if value else None

    stamp = datetime.now(UTC)
    entries = [
        Entry(
            id=_UUID(e["id"]),
            outline_id=_UUID(export["outline"]["id"]),
            n=e["n"],
            kind=e["kind"],
            section=e["section"],
            position=e["position"],
            title=e["title"],
            text=e["text"],
            when_text=e["when_text"],
            when_from=_d(e["when_from"]),
            when_to=_d(e["when_to"]),
            people=tuple(e["people"]),
            places=tuple(e["places"]),
            certainty=e["certainty"],
            state=e["state"],
            links=tuple(e["links"]),
            version=e["version"],
            created_at=stamp,
            updated_at=stamp,
        )
        for e in export["entries"]
    ]
    return render.to_markdown(export["outline"]["title"], entries)


# ── the whole run ───────────────────────────────────────────────────────────


async def run_check(
    *,
    model: Model,
    out: Path,
    story: Mapping[str, Any],
    skill_mode: str = "preload",
    max_rounds: int = 8,
    run_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the interview, export the outline, score it and write the folder.

    The test stack must be up, and ``use_test_stack`` must have run before the first import of the
    application (``main`` does it).

    Args:
        model: The chat endpoint.
        out: The output folder. It is made when it does not exist.
        story: The parsed story.
        skill_mode: ``preload`` puts the text of the skill in the system prompt and gives the two tools
            from the start. ``read_skill`` gives them only after the model loads the skill.
        max_rounds: The most model calls for one user turn.
        run_info: Facts about the run for ``run.json`` (never a secret).

    Returns:
        The metrics, with the score inside.
    """
    assert_test_stack()
    await apply_migration()
    out.mkdir(parents=True, exist_ok=True)
    turns = plan_turns(story)
    user_id = await make_user()
    metrics = Metrics()
    conversations: list[list[dict[str, Any]]] = []
    error: str | None = None
    with owner_turn(outline=True) as registry:
        prompt, _ = await build_first_prompt(registry)
        if skill_mode == "preload":
            prompt = f"{prompt}\n\n## Skill: {SKILL}\n\n{await skill_text(registry, user_id)}"
        try:
            for number in (1, 2):
                chosen = [t for t in turns if t.conversation == number]
                session_id = await make_session(user_id)
                tools = RealTools(registry, user_id, session_id, preload=skill_mode == "preload")
                raw = await play_conversation(
                    chosen,
                    model=model,
                    tools=tools,
                    system_prompt=prompt,
                    metrics=metrics,
                    max_rounds=max_rounds,
                )
                conversations.append(raw)
        except ModelError as exc:
            error = str(exc)
    export = await export_outline(user_id)
    report = scorer.score(story, export)
    noticed = scorer.noticed_not_recorded(
        story, report, [text for t in metrics.turns for text in t.texts]
    )
    summary = summarise(
        metrics, report, error=error, prompt_chars=len(prompt), noticed_not_recorded=noticed
    )
    _write(out, conversations, export, report, summary, run_info or {})
    return summary


def summarise(
    metrics: Metrics,
    report: Mapping[str, Any],
    *,
    error: str | None,
    prompt_chars: int,
    noticed_not_recorded: Sequence[str] = (),
) -> dict[str, Any]:
    """Collect the numbers of the run.

    Args:
        metrics: What the driver counted.
        report: The result of ``score.score``.
        error: The reason that the run stopped early, or ``None``.
        prompt_chars: The size of the system prompt.
        noticed_not_recorded: The ids of the contradictions that an answer names and the outline lacks.

    Returns:
        A JSON-ready dict.
    """
    invented = report["invented"]
    return {
        "stopped_early": error,
        "system_prompt_chars": prompt_chars,
        "turns_played": len(metrics.turns),
        "questions_per_turn": metrics.questions_per_turn(),
        "questions_total": sum(metrics.questions_per_turn()),
        "entries_with_something_nobody_said": invented["count"],
        "invented": invented,
        "changes_without_said": metrics.changes_without_said,
        "changes_without_said_count": len(metrics.changes_without_said),
        "inferred_adds": metrics.inferred_adds,
        "contradictions_listed_by_the_model": metrics.contradictions_listed,
        "contradictions_kept_by_the_score": report["contradictions"]["kept"],
        "contradictions_noticed_not_recorded": list(noticed_not_recorded),
        "contradictions_possible": report["contradictions"].get("possible", []),
        "contradictions_possible_shown": [
            pair_id
            for pair_id, pairs in report["contradictions"].get("possible_pairs", {}).items()
            if any(tuple(p) in metrics.shown_pairs for p in pairs)
        ],
        "near_hints": metrics.near_hints,
        "dates_coarse": report["dates"].get("coarse", []),
        "refusals": dict(metrics.refusals),
        "tool_calls": sum(t.tool_calls for t in metrics.turns),
        "tool_failures": sum(t.tool_failures for t in metrics.turns),
        "turns_at_the_round_limit": [t.number for t in metrics.turns if t.hit_round_limit],
        "prompt_tokens": sum(t.prompt_tokens for t in metrics.turns),
        "completion_tokens": sum(t.completion_tokens for t in metrics.turns),
        "per_turn": [
            {
                "turn": t.number,
                "conversation": t.conversation,
                "rounds": t.rounds,
                "tool_calls": t.tool_calls,
                "tool_failures": t.tool_failures,
                "questions": t.questions,
            }
            for t in metrics.turns
        ],
        "score": {
            "facts_found": report["facts"]["found"],
            "facts_total": report["facts"]["total"],
            "dates_right": report["dates"]["right"],
            "dates_checked": report["dates"]["checked"],
            "corrections_applied": report["corrections"]["applied"],
            "corrections_total": report["corrections"]["total"],
            "contradictions_kept": report["contradictions"]["kept"],
            "contradictions_total": report["contradictions"]["total"],
            "perfect": report["perfect"],
        },
    }


def _write(
    out: Path,
    conversations: Sequence[Sequence[Mapping[str, Any]]],
    export: Mapping[str, Any],
    report: Mapping[str, Any],
    summary: Mapping[str, Any],
    run_info: Mapping[str, Any],
) -> None:
    def dump(name: str, value: object) -> None:
        (out / name).write_text(
            json.dumps(value, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
        )

    for index, raw in enumerate(conversations, start=1):
        dump(f"conversation_{index}.json", list(raw))
    dump("outline.json", export)
    (out / "outline.md").write_text(markdown_of(export), encoding="utf-8")
    dump("score.json", report)
    dump("metrics.json", summary)
    dump("run.json", dict(run_info))


# ── the command line ────────────────────────────────────────────────────────


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument(
        "--base-url", help="origin of an OpenAI-compatible endpoint, with or without /v1"
    )
    parser.add_argument("--model", help="the model name that the endpoint knows")
    parser.add_argument(
        "--extra-json",
        default="{}",
        help="JSON object merged into every request body, for the thinking settings",
    )
    parser.add_argument("--temperature", type=float, default=None)
    parser.add_argument(
        "--api-key-env", default=None, help="NAME of an environment variable with a bearer token"
    )
    parser.add_argument("--skill-mode", choices=("preload", "read_skill"), default="preload")
    parser.add_argument(
        "--max-rounds", type=int, default=8, help="most model calls for one user turn"
    )
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--story", type=Path, default=_STORY)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--plan", action="store_true", help="print the 15 user turns and stop")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check, or print the plan.

    Args:
        argv: The command line, or ``None`` for ``sys.argv``.

    Returns:
        0 when the run finished, 1 when it stopped early, 2 for a bad command line.
    """
    args = _parser().parse_args(argv)
    story = json.loads(args.story.read_text(encoding="utf-8"))
    if args.plan:
        for turn in plan_turns(story):
            print(f"--- turn {turn.number} (conversation {turn.conversation})\n{turn.text}")
        return 0
    if not args.base_url or not args.model:
        print("--base-url and --model are required", file=sys.stderr)
        return 2
    try:
        extra = json.loads(args.extra_json)
    except ValueError:
        print("--extra-json is not JSON", file=sys.stderr)
        return 2
    if not isinstance(extra, dict):
        print("--extra-json must be a JSON object", file=sys.stderr)
        return 2
    use_test_stack()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = args.out or Path("telemetry/evaluation") / f"fre2004_outline_{stamp}"
    api_key = os.environ.get(args.api_key_env) if args.api_key_env else None
    model = HttpModel(
        args.base_url,
        args.model,
        extra=extra,
        temperature=args.temperature,
        api_key=api_key,
        timeout=args.timeout,
    )
    info = {
        "model": args.model,
        "base_url_given": bool(args.base_url),
        "extra": extra,
        "temperature": args.temperature,
        "skill_mode": args.skill_mode,
        "max_rounds": args.max_rounds,
        "started": stamp,
    }

    async def _go() -> dict[str, Any]:
        try:
            return await run_check(
                model=model,
                out=out,
                story=story,
                skill_mode=args.skill_mode,
                max_rounds=args.max_rounds,
                run_info=info,
            )
        finally:
            await model.close()

    summary = asyncio.run(_go())
    print(
        json.dumps(
            {k: v for k, v in summary.items() if k not in ("per_turn", "invented")}, indent=2
        )
    )
    print(f"written to {out}")
    return 1 if summary["stopped_early"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
