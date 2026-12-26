"""FRE-2015: the offline check of the outline of a conversation, on the local model.

It plays the 20 scripted talks of ``talks.py``. The model answers with the real first prompt of an
owner turn (the catalog with the ``outline`` skill), the real tools (``read_skill`` reveals ``outline``
as a real turn does) and the real turn context (the outline block of the present list, in the fence of
the last user message). The tools run against the TEST Postgres through the real tool layer.

After each step the driver reads the stored outline and checks it against the talk:

* lost: an expected item that is not in the outline;
* invented: an item that the talk does not expect (also an item that nobody asked for);
* numbers: an expected item that stands at another number;
* done: a covered or open mark that differs (when the talk judges it);
* show: for a step that asks for the list, the answer holds the complete list of the program
  (every line of ``render``), word for word.

A step with ``forget`` cuts the history first, so only the turn context and the tool can tell the model
what the list is (the forced shortening of the history).

Safety:
    * It refuses to run unless both database URLs point at the test stack (port 5433). ``main`` sets them
      itself before it imports the application, and it never reads a ``.env`` value.
    * It calls the model that you name and no other service. The local model server is free.
    * It waits, before each talk, while the gateway of this host runs a live turn, so that the
      two never share the model server.
    * ``--plan`` prints the talks and stops. It needs no database and no model.

Usage:
    uv run python -m scripts.eval.fre2015_outline.run --base-url http://127.0.0.1:8600 \
        --model unsloth/qwen4-35b-a3b [--out DIR]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

import httpx
from scripts.eval.fre2015_outline.talks import TALKS, Row, Talk

_ROOT = Path(__file__).resolve().parents[3]
_MIGRATION = _ROOT / "docker" / "postgres" / "migrations" / "0067_sessions_outline.sql"
SKILL = "outline"
GATEWAY_CONTAINER = "cloud-sim-seshat-gateway"
_TEST_PORT = ":5433/"

#: The sampling of the ``default`` (Standard) mode of the local primary (config/models.yaml).
DEFAULT_EXTRA: dict[str, Any] = {
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 0.0,
    "chat_template_kwargs": {
        "preserve_thinking": False,
        "enable_thinking": True,
        "reasoning_effort": "high",
    },
}

# ── the check (pure) ────────────────────────────────────────────────────────

Actual = tuple[str, str, bool]  # (number, text, done)


@dataclass
class StepScore:
    """What one step found."""

    lost: list[str] = field(default_factory=list)
    invented: list[str] = field(default_factory=list)
    wrong_number: list[str] = field(default_factory=list)
    wrong_done: list[str] = field(default_factory=list)
    show_missing: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Whether nothing was found."""
        return not (
            self.lost or self.invented or self.wrong_number or self.wrong_done or self.show_missing
        )


def flatten(outline: Sequence[Any] | None) -> list[Actual]:
    """List the items of a stored outline with their numbers.

    Args:
        outline: The outline of ``conversation_outline`` (items with ``text``, ``done``, ``sub``), or ``None``.

    Returns:
        ``(number, text, done)`` for each item, in order.
    """
    rows: list[Actual] = []
    for i, item in enumerate(outline or (), start=1):
        rows.append((str(i), item.text, bool(item.done)))
        for j, sub in enumerate(item.sub, start=1):
            rows.append((f"{i}.{j}", sub.text, bool(sub.done)))
    return rows


def check_state(expected: Sequence[Row] | None, actual: Sequence[Actual]) -> StepScore:
    """Compare the stored list with the list that the talk expects.

    Args:
        expected: The rows of the talk, or ``None`` for no outline.
        actual: The stored rows.

    Returns:
        The findings. An item is matched by its word, never by its number, so a wrong number is
        told apart from a lost item.
    """
    score = StepScore()
    wanted = list(expected or ())
    free = list(actual)
    for number, word, done in wanted:
        hit = next((a for a in free if word.lower() in a[1].lower()), None)
        if hit is None:
            score.lost.append(f"{number} {word}")
            continue
        free.remove(hit)
        if hit[0] != number:
            score.wrong_number.append(f"{word}: expected {number}, found {hit[0]}")
        if done is not None and hit[2] != done:
            score.wrong_done.append(f"{word}: expected done={done}, found {hit[2]}")
    score.invented = [f"{n} {t}" for n, t, _ in free]
    return score


def render_lines(actual: Sequence[Actual]) -> list[str]:
    """Return the text that each item shows in the list of the program, without its number."""
    return [text.strip() for _, text, _ in actual]


def check_show(answer: str, actual: Sequence[Actual]) -> list[str]:
    """Check that an answer shows the complete list.

    Args:
        answer: The last answer of the model for the step.
        actual: The stored rows.

    Returns:
        The items whose text is not in the answer (case does not matter). Empty when it is complete.
    """
    low = answer.lower()
    return [t for t in render_lines(actual) if t.lower() not in low]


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
        timeout: float = 900.0,
    ) -> None:
        """Set the endpoint.

        Args:
            base_url: The origin of the endpoint, with or without ``/v1``.
            model: The model name that the endpoint knows.
            extra: Fields that go into every request body (sampling, thinking).
            timeout: Seconds for one request.
        """
        base = base_url.rstrip("/")
        self._url = (
            f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        )
        self._model = model
        self._extra = dict(extra or {})
        self._client = httpx.AsyncClient(timeout=timeout)

    async def chat(
        self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Send one request.

        Args:
            messages: The system prompt and the history.
            tools: The tool definitions.

        Returns:
            ``message``, ``usage`` and ``finish_reason``.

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
        try:
            response = await self._client.post(self._url, json=body)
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


# ── the waiting rule ────────────────────────────────────────────────────────


async def live_turns_in_last_ten_minutes() -> int | None:
    """Count the live turns that the gateway of this host launched in the last ten minutes.

    Returns:
        The count, or ``None`` when the log cannot be read (no Docker, or no right to it).
    """
    process = await asyncio.create_subprocess_exec(
        "docker",
        "logs",
        "--since",
        "10m",
        GATEWAY_CONTAINER,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await process.communicate()
    if process.returncode != 0:
        return None
    return sum(
        1 for line in out.decode("utf-8", "replace").splitlines() if "chat_stream.launched" in line
    )


async def wait_for_idle_gateway(
    *, poll_seconds: float = 30.0, max_wait_seconds: float = 4 * 3600
) -> str:
    """Wait while a live turn ran in the last ten minutes, so the model server is free.

    Args:
        poll_seconds: Seconds between two reads of the log.
        max_wait_seconds: The longest wait. After it the run goes on and says so.

    Returns:
        ``idle``, ``waited``, ``log_unreadable`` or ``gave_up``.
    """
    waited = 0.0
    state = "idle"
    while True:
        count = await live_turns_in_last_ten_minutes()
        if count is None:
            return "log_unreadable"
        if count == 0:
            return state
        state = "waited"
        if waited >= max_wait_seconds:
            return "gave_up"
        print(f"waiting: {count} live turn(s) in the last 10 minutes", file=sys.stderr, flush=True)
        await asyncio.sleep(poll_seconds)
        waited += poll_seconds


# ── the tools and the first prompt ──────────────────────────────────────────


@dataclass(frozen=True)
class ToolOutcome:
    """What one tool call gave back."""

    content: str
    ok: bool


class RealTools:
    """The real registry and the real tool layer, for one user and one conversation."""

    def __init__(self, registry: Any, user_id: UUID, session_id: UUID) -> None:
        """Bind the tools to a user and a session.

        Args:
            registry: The tool registry of the owner turn.
            user_id: The invented user.
            session_id: The conversation. Its row exists in ``sessions``.
        """
        from personal_agent.governance.models import Mode  # noqa: PLC0415
        from personal_agent.orchestrator.skills import tools_revealed_by  # noqa: PLC0415
        from personal_agent.tools import ToolExecutionLayer  # noqa: PLC0415

        self._registry = registry
        self._mode = Mode.NORMAL
        self._user_id = user_id
        self._session_id = session_id
        self._layer = ToolExecutionLayer(registry)
        # `read_skill` reveals the tool, and the session keeps it (sessions.revealed_tools).
        self._revealed: set[str] = set()
        self._reveal_by_skill = tools_revealed_by
        self._traces: dict[int, Any] = {}

    def definitions(self) -> list[dict[str, Any]]:
        """Return the tools of the owner turn, with the revealed ones."""
        from personal_agent.orchestrator.prompt_prefix import (  # noqa: PLC0415
            primary_tool_definitions,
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


@contextlib.contextmanager
def owner_turn() -> Iterator[Any]:
    """Set the largest owner turn, as ``test_fre1944_base_prompt_size`` does, and restore it at the end.

    Yields:
        The tool registry.
    """
    from pydantic import SecretStr  # noqa: PLC0415

    import personal_agent.orchestrator.prompts as prompts_module  # noqa: PLC0415
    import personal_agent.tools as tools_module  # noqa: PLC0415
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
    }
    saved = {name: getattr(settings, name) for name in values}
    old_registry = tools_module._default_registry
    old_cache = (prompts_module._tool_awareness_cache, prompts_module._tool_awareness_cache_time)
    for name, value in values.items():
        setattr(settings, name, value)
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
        tools_module._default_registry = old_registry
        prompts_module._tool_awareness_cache, prompts_module._tool_awareness_cache_time = old_cache


async def build_first_prompt(registry: Any) -> str:
    """Build the system prompt of an owner's first call, for an invented operator.

    Args:
        registry: The registry of the owner turn.

    Returns:
        The system prompt, with the skill catalog.
    """
    from unittest.mock import AsyncMock, MagicMock  # noqa: PLC0415

    from personal_agent.governance.models import Mode  # noqa: PLC0415
    from personal_agent.llm_client.models import ToolCallingStrategy  # noqa: PLC0415
    from personal_agent.orchestrator.prompt_prefix import (  # noqa: PLC0415
        assemble_base_system_prompt,
        prepend_tool_prompts,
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
    base = assemble_base_system_prompt(identity.stanza, names)
    prompt, _ = prepend_tool_prompts(
        base,
        tool_strategy=ToolCallingStrategy.NATIVE,
        prompt_injected_tool_text=None,
        tool_names=names,
    )
    return prompt


# ── the database ────────────────────────────────────────────────────────────


def use_test_stack() -> None:
    """Point the application at the test stack. Call before any import of it.

    The URLs are the committed test-only literals of ``docker-compose.test.yml`` and ``tests/conftest.py``.
    """
    os.environ["AGENT_DATABASE_URL"] = (
        "postgresql+asyncpg://seshat_app:seshat_app_dev_password@localhost:5433/personal_agent"
    )
    os.environ["AGENT_DATABASE_ADMIN_URL"] = (
        "postgresql+asyncpg://agent:agent_dev_password@localhost:5433/personal_agent"
    )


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
    """Apply migration 0067 to the test database as the admin role. It is idempotent."""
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


async def make_user_and_session() -> tuple[UUID, UUID]:
    """Insert a new invented user and one conversation row for it into the test database.

    Returns:
        The user id and the session id.
    """
    from sqlalchemy import text  # noqa: PLC0415

    from personal_agent.service.database import AsyncSessionLocal  # noqa: PLC0415

    user_id, session_id = uuid4(), uuid4()
    async with AsyncSessionLocal() as db:
        await db.execute(
            text("INSERT INTO users (user_id, email) VALUES (:u, :e)"),
            {"u": user_id, "e": f"fre2015-run-{user_id}@test.invalid"},
        )
        await db.execute(
            text(
                "INSERT INTO sessions (session_id, user_id, created_at, last_active_at, messages) "
                "VALUES (:s, :u, NOW(), NOW(), '[]')"
            ),
            {"s": session_id, "u": user_id},
        )
        await db.commit()
    return user_id, session_id


# ── one talk ────────────────────────────────────────────────────────────────


@dataclass
class StepRecord:
    """What one step did."""

    number: int
    say: str
    forget: bool
    show: bool = False
    answer: str = ""
    rounds: int = 0
    tool_calls: list[str] = field(default_factory=list)
    tool_failures: int = 0
    hit_round_limit: bool = False
    state: list[Actual] = field(default_factory=list)
    score: StepScore = field(default_factory=StepScore)


@dataclass
class TalkRecord:
    """What one talk did."""

    name: str
    steps: list[StepRecord] = field(default_factory=list)
    error: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)

    @property
    def perfect(self) -> bool:
        """Whether every step passed and the talk ran to its end."""
        return self.error is None and all(s.score.ok for s in self.steps)


def _fence(block: str, content: str) -> str:
    return f"<turn_context>\n{block}\n</turn_context>\n\n{content}"


async def play_talk(
    talk: Talk,
    *,
    model: Model,
    registry: Any,
    system_prompt: str,
    max_rounds: int,
) -> TalkRecord:
    """Play one talk and check the stored outline after each step.

    Args:
        talk: The script.
        model: The chat endpoint.
        registry: The tool registry of the owner turn.
        system_prompt: The system prompt.
        max_rounds: The most model calls for one user turn.

    Returns:
        What the talk did and found.
    """
    from personal_agent.conversation_outline import turn_block  # noqa: PLC0415
    from personal_agent.service import session_outline  # noqa: PLC0415

    user_id, session_id = await make_user_and_session()
    tools = RealTools(registry, user_id, session_id)
    record = TalkRecord(talk.name)
    history: list[dict[str, Any]] = []
    try:
        for number, step in enumerate(talk.steps, start=1):
            if step.forget:
                history = []
            outline = await session_outline.read(session_id, user_id)
            block = turn_block(outline) if outline else ""
            user_plain = {"role": "user", "content": step.say}
            user_sent = {"role": "user", "content": _fence(block, step.say) if block else step.say}
            history.append(user_sent)
            record.messages.append({**user_plain, "step": number, "block": block})
            step_record = StepRecord(number, step.say, step.forget, step.show)
            texts: list[str] = []
            for _ in range(max_rounds):
                reply = await model.chat(
                    [{"role": "system", "content": system_prompt}, *history], tools.definitions()
                )
                step_record.rounds += 1
                message = reply["message"]
                calls = message.get("tool_calls") or []
                kept: dict[str, Any] = {
                    "role": "assistant",
                    "content": message.get("content") or "",
                }
                if calls:
                    kept["tool_calls"] = calls
                history.append(kept)
                record.messages.append(
                    {
                        **message,
                        "role": "assistant",
                        "step": number,
                        "finish": reply["finish_reason"],
                    }
                )
                if message.get("content"):
                    texts.append(str(message["content"]))
                if not calls:
                    break
                for call in calls:
                    function = call.get("function") or {}
                    name = str(function.get("name", ""))
                    arguments = str(function.get("arguments") or "")
                    outcome = await tools.call(name, arguments, turn=number)
                    step_record.tool_calls.append(name)
                    step_record.tool_failures += 0 if outcome.ok else 1
                    result = {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": outcome.content,
                    }
                    history.append(result)
                    record.messages.append({**result, "step": number, "tool_name": name})
            else:
                step_record.hit_round_limit = True
            # The fence is for this turn only: the next turn sees its own present list.
            history[history.index(user_sent)] = user_plain
            step_record.answer = texts[-1] if texts else ""
            stored = await session_outline.read(session_id, user_id)
            step_record.state = flatten(stored)
            score = check_state(step.expected, step_record.state)
            if step.show:
                score.show_missing = check_show(step_record.answer, step_record.state)
            step_record.score = score
            record.steps.append(step_record)
    except ModelError as exc:
        record.error = str(exc)
    return record


# ── the whole run ───────────────────────────────────────────────────────────


def summarise(records: Sequence[TalkRecord], *, wait_states: Sequence[str]) -> dict[str, Any]:
    """Collect the numbers of the run.

    Args:
        records: The talks.
        wait_states: What the waiting rule found before each talk.

    Returns:
        A JSON-ready dict.
    """
    steps = [s for r in records for s in r.steps]
    return {
        "talks": len(records),
        "talks_perfect": sum(r.perfect for r in records),
        "talks_with_error": [r.name for r in records if r.error],
        "steps": len(steps),
        "steps_ok": sum(s.score.ok for s in steps),
        "items_lost": sum(len(s.score.lost) for s in steps),
        "items_invented": sum(len(s.score.invented) for s in steps),
        "wrong_numbers": sum(len(s.score.wrong_number) for s in steps),
        "wrong_done_marks": sum(len(s.score.wrong_done) for s in steps),
        "show_steps": sum(1 for s in steps if s.show),
        "shows_incomplete": sum(1 for s in steps if s.score.show_missing),
        "forget_steps": sum(1 for s in steps if s.forget),
        "forget_steps_ok": sum(1 for s in steps if s.forget and s.score.ok),
        "steps_at_the_round_limit": sum(s.hit_round_limit for s in steps),
        "tool_failures": sum(s.tool_failures for s in steps),
        "waiting": sorted(set(wait_states)),
        "failures": [
            {
                "talk": r.name,
                "step": s.number,
                "say": s.say,
                "lost": s.score.lost,
                "invented": s.score.invented,
                "wrong_number": s.score.wrong_number,
                "wrong_done": s.score.wrong_done,
                "show_missing": s.score.show_missing,
                "tools": s.tool_calls,
            }
            for r in records
            for s in r.steps
            if not s.score.ok
        ],
    }


async def run_check(
    *,
    model: Model,
    out: Path,
    talks: Sequence[Talk],
    max_rounds: int = 8,
    wait: bool = True,
    run_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Play the talks, check them and write the folder.

    ``use_test_stack`` must have run before the first import of the application (``main`` does it).

    Args:
        model: The chat endpoint.
        out: The output folder. It is made when it does not exist.
        talks: The scripts.
        max_rounds: The most model calls for one user turn.
        wait: Whether to wait for a free model server before each talk.
        run_info: Facts about the run for ``run.json`` (never a secret).

    Returns:
        The summary.
    """
    assert_test_stack()
    await apply_migration()
    out.mkdir(parents=True, exist_ok=True)
    records: list[TalkRecord] = []
    wait_states: list[str] = []
    with owner_turn() as registry:
        prompt = await build_first_prompt(registry)
        for talk in talks:
            if wait:
                wait_states.append(await wait_for_idle_gateway())
            print(f"talk {talk.name}", file=sys.stderr, flush=True)
            record = await play_talk(
                talk, model=model, registry=registry, system_prompt=prompt, max_rounds=max_rounds
            )
            records.append(record)
            (out / f"{talk.name}.json").write_text(
                json.dumps(record.messages, indent=2, ensure_ascii=False, default=str),
                encoding="utf-8",
            )
    summary = summarise(records, wait_states=wait_states)
    summary["system_prompt_chars"] = len(prompt)
    (out / "metrics.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
    )
    (out / "run.json").write_text(json.dumps(dict(run_info or {}), indent=2), encoding="utf-8")
    (out / "steps.json").write_text(
        json.dumps(
            [
                {
                    "talk": r.name,
                    "error": r.error,
                    "steps": [
                        {
                            "step": s.number,
                            "say": s.say,
                            "forget": s.forget,
                            "tools": s.tool_calls,
                            "answer": s.answer,
                            "state": s.state,
                            "ok": s.score.ok,
                        }
                        for s in r.steps
                    ],
                }
                for r in records
            ],
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return summary


# ── the command line ────────────────────────────────────────────────────────


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--base-url", help="origin of an OpenAI-compatible endpoint")
    parser.add_argument("--model", help="the model name that the endpoint knows")
    parser.add_argument(
        "--extra-json",
        default=json.dumps(DEFAULT_EXTRA),
        help="JSON object merged into every request body (default: the Standard mode of the primary)",
    )
    parser.add_argument("--max-rounds", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--only", default=None, help="names of talks, separated by commas")
    parser.add_argument(
        "--no-wait", action="store_true", help="do not wait for a free model server"
    )
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--plan", action="store_true", help="print the talks and stop")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check, or print the plan.

    Args:
        argv: The command line, or ``None`` for ``sys.argv``.

    Returns:
        0 when every talk was perfect, 1 when something was found, 2 for a bad command line.
    """
    args = _parser().parse_args(argv)
    talks = [t for t in TALKS if not args.only or t.name in args.only.split(",")]
    if args.plan:
        for talk in talks:
            print(f"--- {talk.name}")
            for step in talk.steps:
                flags = (" [forget]" if step.forget else "") + (" [show]" if step.show else "")
                print(f"  {step.say}{flags}")
        return 0
    if not args.base_url or not args.model:
        print("--base-url and --model are required", file=sys.stderr)
        return 2
    try:
        extra = json.loads(args.extra_json)
    except ValueError:
        extra = None
    if not isinstance(extra, dict):
        print("--extra-json must be a JSON object", file=sys.stderr)
        return 2
    use_test_stack()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = args.out or Path("telemetry/evaluation") / f"fre2015_outline_{stamp}"
    model = HttpModel(args.base_url, args.model, extra=extra, timeout=args.timeout)
    info = {"model": args.model, "extra": extra, "max_rounds": args.max_rounds, "started": stamp}

    async def _go() -> dict[str, Any]:
        try:
            return await run_check(
                model=model,
                out=out,
                talks=talks,
                max_rounds=args.max_rounds,
                wait=not args.no_wait,
                run_info=info,
            )
        finally:
            await model.close()

    summary = asyncio.run(_go())
    print(json.dumps({k: v for k, v in summary.items() if k != "failures"}, indent=2))
    print(f"written to {out}")
    return 0 if summary["talks_perfect"] == summary["talks"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
