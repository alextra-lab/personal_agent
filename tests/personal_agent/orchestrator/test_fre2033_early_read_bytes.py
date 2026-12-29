"""FRE-2033 criterion 1: the early read sends the start that the next real turn sends.

The test plays a conversation on the offline harness (the real orchestrator, a scripted model),
keeps its stored rows and exchanges in an in-memory stand-in of the table, and then builds two
requests from that state:

* the early read (``early_read._build_request``, sent through the real client with
  ``prefill_only``), and
* the next real turn (the history of ``_history_for_orchestrator`` and the real orchestrator,
  sent through the real client with ``respond``).

Both go through the real Glimmer client on a stubbed transport. The bodies are compared message
by message, whole, up to the new user message. No projection of the keys is used: a stored id
that differed would show as a difference.

Only made-up text. Nothing leaves the process.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest

from personal_agent.config import settings
from personal_agent.config.model_loader import load_model_config
from personal_agent.config.selection import reset_current_selection, set_current_selection
from personal_agent.llm_client.factory import get_llm_client_for_key
from personal_agent.orchestrator.session_history import StoredExchange, load_history, store_turn
from tests.personal_agent.llm_client.wire_harness import send_mode, wire_env

KEY = "muse-glimmer-1.5"
_THOUGHT = "I will compare the pages and then answer. " * 20
_QUESTION = "Which of the two pages is longer?"


# ── An in-memory stand-in of the table of tool exchanges ──────────────────────────────────


@dataclass
class _Store:
    """The stored exchanges of one session, with the mark rules of ``SessionRepository``."""

    exchanges: list[StoredExchange]
    mark_writes: int = 0

    def clone(self) -> _Store:
        return _Store(list(self.exchanges))


class _Repo:
    """Stands for ``SessionRepository``: it reads and marks the exchanges of the store."""

    def __init__(self, db: _Store) -> None:
        self._store = db

    async def list_tool_exchanges(
        self, _session_id: UUID, *, with_versions: bool = False
    ) -> list[StoredExchange]:
        return [e if with_versions else replace(e, versions={}) for e in self._store.exchanges]

    async def mark_tool_results_evicted(
        self,
        _session_id: UUID,
        marks: Any,
        *,
        keep_versions: Any = None,
    ) -> None:
        """The rule of the SQL statement: add the marks; drop the version of a mark not kept."""
        if not marks:
            return
        self._store.mark_writes += 1
        kept = set(keep_versions or ())
        by_trace: dict[str, set[str]] = {}
        for trace_id, call_id in marks:
            by_trace.setdefault(trace_id, set()).add(call_id)
        for index, exchange in enumerate(self._store.exchanges):
            calls = by_trace.get(exchange.trace_id)
            if not calls:
                continue
            versions = dict(exchange.versions)
            if keep_versions is not None:
                for call_id in calls:
                    if (exchange.trace_id, call_id) not in kept:
                        versions.pop(call_id, None)
            self._store.exchanges[index] = replace(
                exchange, evicted=exchange.evicted | frozenset(calls), versions=versions
            )


@pytest.fixture
def patched_store() -> Iterator[Any]:
    """Make ``session_exchanges`` read and write the store that the test names."""
    from personal_agent.service import session_exchanges

    holder: dict[str, _Store] = {}

    @asynccontextmanager
    async def _session() -> AsyncIterator[_Store]:
        yield holder["store"]

    with (
        patch.object(session_exchanges, "AsyncSessionLocal", _session),
        patch.object(session_exchanges, "SessionRepository", _Repo),
    ):

        def use(store: _Store) -> None:
            holder["store"] = store

        yield use


@pytest.fixture(autouse=True)
def _kept_results(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "conversation_keep_tool_results", True)
    monkeypatch.setattr(settings, "conversation_history_limit_tokens", 200_000)
    monkeypatch.setattr(settings, "conversation_short_versions", False)
    monkeypatch.setattr(settings, "conversation_search_evicted_results", False)
    token = set_current_selection({"primary": KEY})
    try:
        yield
    finally:
        reset_current_selection(token)


# ── The conversation, played on the offline harness ───────────────────────────────────────


@dataclass(frozen=True)
class _Plan:
    """What one scripted turn does: the rounds of calls, and the size of each result."""

    rounds: tuple[int, ...]  # calls in each round
    words: int = 300
    note: str | None = None  # a note that the stored answer row carries


async def _play(plans: list[_Plan]) -> tuple[list[dict[str, Any]], list[StoredExchange]]:
    """Play the turns of ``plans`` and return the stored rows and exchanges after the last."""
    from scripts.eval.fre1990 import offline

    from personal_agent.orchestrator import Orchestrator

    counter = iter(range(10_000))
    registry = offline.build_registry(
        {"fetch_url": lambda args: f"PAGE {args['url']} " + "lorem ipsum dolor " * 150}
    )
    orchestrator = Orchestrator()
    session_id = f"fre2033-{uuid4().hex[:8]}"
    rows = [
        offline.history_row("user", "Hello.", "t0"),
        offline.history_row("assistant", "Hello. How can I help?", "t0"),
    ]
    exchanges: list[StoredExchange] = []
    offline.seed_session(orchestrator, session_id, rows)
    for number, plan in enumerate(plans, start=1):
        trace = f"t{number}"
        steps = [
            offline.ScriptedStep(
                calls=tuple(
                    ("fetch_url", {"url": f"https://example.org/{next(counter)}"})
                    for _ in range(calls)
                ),
                reasoning=_THOUGHT,
                text="Reading." if index == 0 else "",
            )
            for index, calls in enumerate(plan.rounds)
        ]
        turn = await offline.run_turn(
            orchestrator,
            session_id,
            f"Please compare the pages, round {number}.",
            trace,
            steps,
            f"They differ, answer {number}.",
            registry,
        )
        answer = offline.history_row("assistant", str(turn.result["reply"]), trace)
        if plan.note:
            answer["notes"] = [{"text": plan.note}]
        rows = [
            *rows,
            offline.history_row("user", f"Please compare the pages, round {number}.", trace),
            answer,
        ]
        exchange = store_turn(
            turn.result.get("tool_rounds", ()), trace, turn.result.get("sent_turn")
        )
        if exchange is not None:
            exchanges.append(exchange)
        history = load_history(rows, exchanges, limit_tokens=10_000_000).messages
        offline.seed_session(orchestrator, session_id, history)
    return rows, exchanges


def _with_versions(exchanges: list[StoredExchange]) -> list[StoredExchange]:
    """Give each stored result of every exchange a short version, as the writer would."""
    out = []
    for exchange in exchanges:
        calls = [m["tool_call_id"] for m in exchange.messages if m.get("role") == "tool"]
        out.append(replace(exchange, versions={c: f"A short version of {c}." for c in calls}))
    return out


# ── The two requests ──────────────────────────────────────────────────────────────────────


async def _early_body(rows: list[dict[str, Any]], user_id: UUID, session_uuid: UUID) -> Any:
    """Build the early read from the state and send it through the real client."""
    from personal_agent.orchestrator import early_read

    window = load_model_config().models[KEY]
    with patch(
        "personal_agent.orchestrator.executor._populate_operator_identity",
        new=AsyncMock(return_value=None),
    ):
        built = await early_read._build_request(
            session_uuid=session_uuid,
            user_id=user_id,
            rows=rows,
            email=None,
            display_name=None,
            selection=KEY,
            client_window=(window.context_length, window.max_tokens or 0),
            trace_id="early",
        )
    assert not isinstance(built, str), built
    bodies: list[dict[str, Any]] = []
    with wire_env(load_model_config(), bodies, window.id):
        client = get_llm_client_for_key(KEY, budget_role="main_inference", mode="default")
        await client.prefill_only(
            messages=built.messages,
            system_prompt=built.system_prompt,
            tools=built.tools,
            trace_id="early",
            timeout_s=30.0,
            priority="background",
        )
    assert len(bodies) == 1
    return bodies[0]


async def _turn_body(
    rows: list[dict[str, Any]], user_id: UUID, session_uuid: UUID
) -> dict[str, Any]:
    """Run the next real turn on the offline harness and return its first request on the wire."""
    from scripts.eval.fre1990 import offline

    from personal_agent.orchestrator import Orchestrator
    from personal_agent.service import app as service_app

    window, dropped = service_app._apply_history_window(
        rows, settings.conversation_max_history_messages
    )
    history, _dropped, pieces = await service_app._history_for_orchestrator(
        session_uuid, rows, window, dropped, trace_id="turn", question=_QUESTION
    )
    orchestrator = Orchestrator()
    registry = offline.build_registry({"fetch_url": lambda _args: "PAGE"})
    offline.seed_session(orchestrator, str(session_uuid), history)
    turn = await offline.run_turn(
        orchestrator,
        str(session_uuid),
        _QUESTION,
        "tnext",
        [],
        "ok",
        registry,
        retrieved_pieces=pieces,
    )
    first = turn.requests[0]
    return await send_mode(
        load_model_config(),
        KEY,
        "default",
        messages=first.messages,
        tools=first.tools,
        system_prompt=first.system_prompt,
    )


def _check_same_start(early: dict[str, Any], turn: dict[str, Any]) -> int:
    """Assert that every byte before the new user message is equal. Return how many messages."""
    early_messages = early["messages"]
    turn_messages = turn["messages"]
    # The read ends with its own short user message, where the question will stand.
    assert early_messages[-1] == {"role": "user", "content": "ready"}
    start = early_messages[:-1]
    assert len(turn_messages) > len(start)
    for position, (a, b) in enumerate(zip(start, turn_messages, strict=False)):
        assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True), (
            f"message {position} differs"
        )
    assert turn_messages[len(start)]["role"] == "user"
    assert _QUESTION in str(turn_messages[len(start)]["content"])
    # The part of the body that is not the messages: tools, effort, sampling.
    for key in ("tools", "reasoning_effort", "temperature", "top_p", "top_k", "model"):
        assert early.get(key) == turn.get(key), key
    assert early["max_tokens"] == 1
    assert early["priority"] == "background"
    assert "priority" not in turn
    return len(start)


SCENARIOS: dict[str, dict[str, Any]] = {
    "short_history_no_tools": {"plans": [_Plan(rounds=())]},
    "one_round_of_one_call": {"plans": [_Plan(rounds=(1,))]},
    "several_calls_in_one_round": {"plans": [_Plan(rounds=(3,)), _Plan(rounds=(2, 2))]},
    "answer_row_with_a_note": {"plans": [_Plan(rounds=(1,), note="A note of the model.")]},
    "over_the_limit": {
        "plans": [_Plan(rounds=(2,)), _Plan(rounds=(2,)), _Plan(rounds=(2,)), _Plan(rounds=(2,))],
        "limit": 2_500,
        "expect_marks": True,
    },
    # The search reserves 6,000 tokens and lowers the target when a question is given. At this limit
    # a load with no question removes nothing, and a load with a question removes seven results.
    "over_the_limit_with_the_search_on": {
        "plans": [_Plan(rounds=(2,)), _Plan(rounds=(2,)), _Plan(rounds=(2,)), _Plan(rounds=(2,))],
        "limit": 10_000,
        "search": True,
        "expect_marks": True,
    },
    "over_the_limit_with_short_versions": {
        "plans": [_Plan(rounds=(2,)), _Plan(rounds=(2,)), _Plan(rounds=(2,)), _Plan(rounds=(2,))],
        "limit": 2_500,
        "versions": True,
        "expect_marks": True,
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(SCENARIOS))
async def test_the_early_read_starts_with_every_byte_that_the_next_turn_sends(
    name: str, patched_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = SCENARIOS[name]
    rows, exchanges = await _play(scenario["plans"])
    if scenario.get("versions"):
        monkeypatch.setattr(settings, "conversation_short_versions", True)
        exchanges = _with_versions(exchanges)
    monkeypatch.setattr(
        settings, "conversation_search_evicted_results", bool(scenario.get("search"))
    )
    monkeypatch.setattr(
        settings, "conversation_history_limit_tokens", scenario.get("limit", 200_000)
    )
    user_id, session_uuid = uuid4(), uuid4()

    # Path A: the early read first, then the turn on the state that the read left.
    after_read = _Store(list(exchanges))
    patched_store(after_read)
    early = await _early_body(rows, user_id, session_uuid)
    marks_after_read = [(e.trace_id, sorted(e.evicted)) for e in after_read.exchanges]
    turn_after_read = await _turn_body(rows, user_id, session_uuid)

    # Path B: the turn alone, on the state before any read.
    alone = _Store(list(exchanges))
    patched_store(alone)
    turn_alone = await _turn_body(rows, user_id, session_uuid)

    count = _check_same_start(early, turn_after_read)
    assert count >= 3, "the history and the system block must be on the wire"
    if scenario.get("expect_marks"):
        assert any(calls for _trace, calls in marks_after_read), "the limit must remove a result"
    # The read changes nothing that the turn sees: the turn after the read sends what it sends alone.
    # (The new user message holds the time of its turn, to the second, so only the start is compared.)
    assert turn_after_read["messages"][:count] == turn_alone["messages"][:count]
    assert turn_after_read["tools"] == turn_alone["tools"]
    # And the read stored the same marks that the turn stores.
    assert [(e.trace_id, sorted(e.evicted)) for e in alone.exchanges] == marks_after_read
    assert [dict(e.versions) for e in alone.exchanges] == [
        dict(e.versions) for e in after_read.exchanges
    ]


@pytest.mark.asyncio
async def test_a_session_that_revealed_a_tool_sends_the_same_tool_array(
    patched_store: Any,
) -> None:
    """A turn lists the revealed tools after the base tools. The read must list them too."""
    from personal_agent.tools import get_default_registry

    revealed = sorted(
        t.name
        for t in get_default_registry().list_tools(include_worker_only=True, revealed=None)
        if t.skill_provided
    )
    assert revealed, "the default registry must hold a skill-provided tool"
    rows, exchanges = await _play([_Plan(rounds=(1,))])
    store = _Store(list(exchanges))
    patched_store(store)
    user_id, session_uuid = uuid4(), uuid4()
    with patch(
        "personal_agent.orchestrator.executor._load_revealed_tools",
        new=AsyncMock(return_value={revealed[0]}),
    ):
        early = await _early_body(rows, user_id, session_uuid)
        turn = await _turn_body(rows, user_id, session_uuid)
    names = [t["function"]["name"] for t in early["tools"]]
    assert revealed[0] in names
    assert early["tools"] == turn["tools"]
    _check_same_start(early, turn)


@pytest.mark.asyncio
async def test_the_read_and_a_turn_at_the_same_time_leave_one_set_of_marks(
    patched_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A question that arrives between the load and the mark never sees half of a change.

    The two loads read the same exchanges, so they compute the same marks. The marks are one
    statement for each trace in one transaction, so the table holds all of them or none.
    """
    import asyncio

    monkeypatch.setattr(settings, "conversation_history_limit_tokens", 2_500)
    rows, exchanges = await _play([_Plan(rounds=(2,))] * 4)
    store = _Store(list(exchanges))
    patched_store(store)
    user_id, session_uuid = uuid4(), uuid4()
    early, turn = await asyncio.gather(
        _early_body(rows, user_id, session_uuid), _turn_body(rows, user_id, session_uuid)
    )
    count = _check_same_start(early, turn)
    alone = _Store(list(exchanges))
    patched_store(alone)
    turn_alone = await _turn_body(rows, user_id, session_uuid)
    assert turn["messages"][:count] == turn_alone["messages"][:count]
    assert [(e.trace_id, sorted(e.evicted)) for e in store.exchanges] == [
        (e.trace_id, sorted(e.evicted)) for e in alone.exchanges
    ]
