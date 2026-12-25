"""Replay a probe conversation through the real history code (FRE-1990, PR 2, part 2).

For each turn of a stored conversation the real orchestrator runs offline. The model is a script
that plays the stored tool calls and the stored answer. The tools are the real definitions with
executors that return the stored result text. After each turn the tool exchange goes through the
real ``store_turn``, and the next turn starts from the real ``load_history``, with the eviction
marks that the service would store. At the end one more turn is built, and the history that its
first request carries is the context in which the questions are asked.

The kept arms store each turn as it was sent: the exchange goes through the real
``store_turn(rounds, trace, sent_turn)``, with the ``sent_turn`` that the orchestrator returned.

Six arms:

* ``today``: the switch is off. The history holds the user and answer rows only.
* ``kept_raised``: the switch is on, with a limit that never binds (400,000 tokens).
* ``kept_60k``: the switch is on, with the production limit (60,000 tokens).
* ``kept_60k_all``: as ``kept_60k``, and every tool is kept. This shows what the tool filter
  costs. The filter keeps ``search_logs`` and other tools out of the stored exchange.
* ``kept_60k_search``: as ``kept_60k``, with the search over the removed results on. The best
  pieces go to the model as an ``earlier_results`` tool result after the question, as in the
  harness (ADR-0140 T2: page text never goes in user text).

* ``kept_60k_versions`` (FRE-1993): as ``kept_60k_search``, and after each turn the writer of the
  short versions runs, as it does in the service. The work list, the instruction, the rule of
  acceptance, the guard of the write, the mark that keeps or drops a version and the floor rule
  are the real ones. Only the model call is passed in (``writer``): a real model for the study,
  a script for a test. A result takes its version in place of the one line when it is evicted.

The tool names of the probe are mapped to the real ones: ``read_file`` becomes ``read`` on a path
under ``/workspace``, and ``search_logs`` gets the real argument names. The result text is the
stored text.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from scripts.eval.fre1990 import offline

from personal_agent.config import settings
from personal_agent.orchestrator import Orchestrator, evicted_search
from personal_agent.orchestrator.result_versions import (
    VersionReply,
    plan_versions,
    write_versions,
)
from personal_agent.orchestrator.session_history import (
    EVICTED_PREFIX,
    REPLAY_HEADER,
    VERSION_NOTICE,
    LoadedHistory,
    PendingResult,
    StoredExchange,
    exchange_with_marks,
    exchange_with_version,
    load_history,
    store_turn,
)
from personal_agent.orchestrator.untrusted_channel import (
    EARLIER_RESULTS_TOOL,
    earlier_results_result,
    harness_call_id,
    harness_tool_exchange,
)

#: The keys that reach the model. The rest of a stored message is bookkeeping.
_WIRE_KEYS = ("role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content")
_RAISED_LIMIT = 400_000
_PRODUCTION_LIMIT = 60_000
_QUESTION_PLACEHOLDER = "(the question comes here)"


@dataclass(frozen=True)
class ArmSpec:
    """One way to build the history.

    Attributes:
        name: The arm name.
        keep: The value of ``conversation_keep_tool_results``.
        limit_tokens: The history limit.
        keep_every_tool: Set every tool to ``session`` retention.
        search: Turn the search over the removed results on.
        versions: Run the writer of the short versions after each turn (FRE-1993).
    """

    name: str
    keep: bool
    limit_tokens: int = _PRODUCTION_LIMIT
    keep_every_tool: bool = False
    search: bool = False
    versions: bool = False


#: The model call of the writer: the instruction in, the reply out.
VersionWriter = Callable[[str], Awaitable[VersionReply]]


def default_arms(production_limit: int = _PRODUCTION_LIMIT) -> dict[str, ArmSpec]:
    """List the arms.

    Args:
        production_limit: The production limit. A test lowers it.

    Returns:
        The arms by name.
    """
    arms = [
        ArmSpec("today", keep=False),
        ArmSpec("kept_raised", keep=True, limit_tokens=_RAISED_LIMIT),
        ArmSpec("kept_60k", keep=True, limit_tokens=production_limit),
        ArmSpec("kept_60k_all", keep=True, limit_tokens=production_limit, keep_every_tool=True),
        ArmSpec("kept_60k_search", keep=True, limit_tokens=production_limit, search=True),
        ArmSpec(
            "kept_60k_versions",
            keep=True,
            limit_tokens=production_limit,
            search=True,
            versions=True,
        ),
    ]
    return {a.name: a for a in arms}


@dataclass(frozen=True)
class StoredCall:
    """One tool call of a stored conversation.

    Attributes:
        call_id: The id in the stored conversation.
        name: The real tool name.
        arguments: The real arguments.
        probe_name: The name in the stored conversation.
        result: The stored result text.
    """

    call_id: str
    name: str
    arguments: Mapping[str, Any]
    probe_name: str
    result: str


@dataclass(frozen=True)
class StoredTurn:
    """One turn of a stored conversation.

    Attributes:
        user: The user message.
        steps: The tool-call steps, each a list of calls.
        final: The answer.
    """

    user: str
    steps: tuple[tuple[StoredCall, ...], ...]
    final: str


def map_call(name: str, arguments: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Map a tool call of the probe to the real tool and its real arguments.

    Args:
        name: The probe tool name.
        arguments: The probe arguments.

    Returns:
        The real name and the real arguments.
    """
    if name == "read_file":
        path = str(arguments.get("path", "")).lstrip("/")
        return "read", {"path": f"/workspace/{path}"}
    if name == "search_logs":
        return "search_logs", {
            "action": "search",
            "index": "agent-logs",
            "query": {"query_string": {"query": str(arguments.get("query", ""))}},
        }
    return name, dict(arguments)


def split_turns(conversation: Mapping[str, Any]) -> list[StoredTurn]:
    """Cut a stored conversation into turns.

    Args:
        conversation: The parsed conversation file.

    Returns:
        The turns. A turn starts at a user message and ends at the answer.

    Raises:
        ValueError: A turn has no answer, or a tool result has no call.
    """
    messages = conversation["messages"]
    results = {
        m["tool_call_id"]: str(m.get("content") or "") for m in messages if m["role"] == "tool"
    }
    turns: list[StoredTurn] = []
    user: str | None = None
    steps: list[tuple[StoredCall, ...]] = []
    for message in messages:
        role = message["role"]
        if role == "user":
            user, steps = str(message["content"]), []
        elif role == "assistant" and message.get("tool_calls"):
            calls = []
            for raw in message["tool_calls"]:
                function = raw["function"]
                real_name, real_args = map_call(function["name"], json.loads(function["arguments"]))
                calls.append(
                    StoredCall(
                        call_id=raw["id"],
                        name=real_name,
                        arguments=real_args,
                        probe_name=function["name"],
                        result=results[raw["id"]],
                    )
                )
            steps.append(tuple(calls))
        elif role == "assistant" and message.get("content"):
            if user is None:
                raise ValueError("an answer comes before any user message")
            turns.append(StoredTurn(user=user, steps=tuple(steps), final=str(message["content"])))
            user = None
    if user is not None:
        raise ValueError("the last turn has no answer")
    return turns


def _arguments_key(name: str, arguments: Mapping[str, Any]) -> str:
    return f"{name}:{json.dumps(dict(arguments), sort_keys=True)}"


def _apply_marks(
    exchanges: dict[str, StoredExchange],
    marks: Sequence[tuple[str, str]],
    keep_versions: Sequence[tuple[str, str]] = (),
) -> None:
    """Add eviction marks to the stored exchanges, as ``mark_tool_results_evicted`` does.

    A mark removes the short version of its result, except a mark that the load made while it
    showed that version (``keep_versions``).
    """
    kept = set(keep_versions)
    for trace, call_id in marks:
        current = exchanges.get(trace)
        if current is not None:
            keep = [call_id] if (trace, call_id) in kept else []
            exchanges[trace] = exchange_with_marks(current, [call_id], keep)


async def _write_versions(
    rows: Sequence[Mapping[str, Any]],
    exchanges: dict[str, StoredExchange],
    limit_tokens: int,
    writer: VersionWriter,
) -> int:
    """Run the writer of the short versions once, as the service does after a turn.

    Args:
        rows: The stored rows of the conversation.
        exchanges: The stored exchanges by trace. Updated in place.
        limit_tokens: The history limit of the arm.
        writer: The model call.

    Returns:
        The number of versions that were stored.
    """
    pending = plan_versions(rows, list(exchanges.values()), limit_tokens=limit_tokens)

    async def store(item: PendingResult, version: str) -> bool:
        updated = exchange_with_version(exchanges[item.trace_id], item.call_id, version)
        if updated is None:
            return False
        exchanges[item.trace_id] = updated
        return True

    report = await write_versions(pending, call=writer, store=store)
    return report.stored


@dataclass
class BuiltContext:
    """The history of one conversation under one arm.

    Attributes:
        history: The messages that the question turn sent as history, in wire form.
        report: Counts that explain the arm.
        coverage: For each probe call id, ``full``, ``version``, ``stub`` or ``absent`` in the
            history.
        search_results: The originals that the search of this arm looks in. Empty for an arm
            without the search.
    """

    history: list[dict[str, Any]]
    report: dict[str, Any] = field(default_factory=dict)
    coverage: dict[str, str] = field(default_factory=dict)
    search_results: tuple[Any, ...] = ()


def _wire(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [{k: m[k] for k in _WIRE_KEYS if k in m} for m in messages]


def _payload_text(content: str) -> str:
    """Return the text of a replayed tool message, without the header and the JSON frame."""
    body = content[len(REPLAY_HEADER) :] if content.startswith(REPLAY_HEADER) else content
    try:
        payload = json.loads(body)
    except ValueError:
        return body
    if isinstance(payload, dict) and isinstance(payload.get("text"), str):
        return str(payload["text"])
    return body


def _coverage(history: Sequence[Mapping[str, Any]], turns: Sequence[StoredTurn]) -> dict[str, str]:
    tool_texts = [
        _payload_text(str(m.get("content") or "")) for m in history if m.get("role") == "tool"
    ]
    out: dict[str, str] = {}
    for turn in turns:
        for step in turn.steps:
            for call in step:
                probe = call.result.strip()[:160]
                value = next(iter(call.arguments.values()), "")
                if probe and any(probe in text for text in tool_texts):
                    out[call.call_id] = "full"
                elif any(
                    t.startswith(EVICTED_PREFIX) and VERSION_NOTICE in t and str(value)[:60] in t
                    for t in tool_texts
                ):
                    out[call.call_id] = "version"
                elif any(t.startswith(EVICTED_PREFIX) and str(value)[:60] in t for t in tool_texts):
                    out[call.call_id] = "stub"
                else:
                    out[call.call_id] = "absent"
    return out


async def build_context(
    conversation: Mapping[str, Any],
    arm: ArmSpec,
    *,
    reasoning: Mapping[str, str] | None = None,
    memory: Sequence[dict[str, Any]] = (),
    writer: VersionWriter | None = None,
) -> BuiltContext:
    """Replay a conversation under one arm and return the history of the question turn.

    Args:
        conversation: The parsed conversation file.
        arm: The arm.
        reasoning: For arm (b): the reasoning text to store with each tool-call message,
            by probe call id. ``None`` stores none.
        memory: Recalled memory items for every turn. With items, each turn carries a
            ``memory_recall`` exchange, as a turn with memory does in production.
        writer: The model call of the writer of the short versions. Required for an arm with
            ``versions``, and ignored by any other arm.

    Returns:
        The context.

    Raises:
        ValueError: The arm has ``versions`` and no writer is given.
    """
    if arm.versions and writer is None:
        raise ValueError(f"the arm {arm.name} writes short versions, so it needs a writer")
    keep_before = settings.conversation_keep_tool_results
    limit_before = settings.conversation_history_limit_tokens
    search_before = settings.conversation_search_evicted_results
    settings.conversation_keep_tool_results = arm.keep
    settings.conversation_history_limit_tokens = arm.limit_tokens
    settings.conversation_search_evicted_results = arm.search
    try:
        return await _build_context(conversation, arm, reasoning or {}, memory, writer)
    finally:
        settings.conversation_keep_tool_results = keep_before
        settings.conversation_history_limit_tokens = limit_before
        settings.conversation_search_evicted_results = search_before


async def _build_context(
    conversation: Mapping[str, Any],
    arm: ArmSpec,
    reasoning: Mapping[str, str],
    memory: Sequence[dict[str, Any]],
    writer: VersionWriter | None,
) -> BuiltContext:
    turns = split_turns(conversation)
    nonce = hashlib.sha256(f"{conversation['id']}:{arm.name}".encode()).hexdigest()[:8]
    session_id = f"fre1990-r-{nonce}"
    orchestrator = Orchestrator()
    rows: list[dict[str, Any]] = []
    exchanges: dict[str, StoredExchange] = {}
    queues: dict[str, deque[str]] = defaultdict(deque)
    names = sorted({c.name for t in turns for step in t.steps for c in step})

    def _result_for(name: str) -> Callable[[Mapping[str, Any]], str]:
        def _next(arguments: Mapping[str, Any]) -> str:
            queue = queues[_arguments_key(name, arguments)]
            return queue.popleft() if queue else "[no stored result]"

        return _next

    registry = offline.build_registry(
        {name: _result_for(name) for name in names},
        retention="session" if arm.keep_every_tool else None,
    )
    start = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    evicted_total = 0
    versions_written = 0
    corpus: tuple[Any, ...] = ()

    async def _history(trace: str, question: str | None = None) -> LoadedHistory | None:
        nonlocal evicted_total
        if not arm.keep:
            return None
        loaded = load_history(
            rows,
            list(exchanges.values()),
            limit_tokens=arm.limit_tokens,
            trace_id=trace,
            question=question if arm.search else None,
        )
        _apply_marks(exchanges, loaded.newly_evicted, loaded.newly_versioned)
        evicted_total += len(loaded.newly_evicted)
        return loaded

    for index, turn in enumerate(turns):
        trace = f"{nonce}-t{index}"
        for step in turn.steps:
            for call in step:
                queues[_arguments_key(call.name, call.arguments)].append(call.result)
        loaded = await _history(trace, turn.user)
        offline.seed_session(orchestrator, session_id, loaded.messages if loaded else rows)
        steps = [
            offline.ScriptedStep(
                calls=tuple((c.name, c.arguments) for c in step),
                reasoning=next(
                    (reasoning[c.call_id] for c in step if c.call_id in reasoning), None
                ),
            )
            for step in turn.steps
        ]
        record = await offline.run_turn(
            orchestrator,
            session_id,
            turn.user,
            trace,
            steps,
            turn.final,
            registry,
            memory=memory,
            retrieved_pieces=loaded.search_block if loaded else None,
        )
        stamp = start + timedelta(minutes=4 * index)
        rows += [
            offline.history_row("user", turn.user, trace, stamp),
            offline.history_row("assistant", turn.final, trace, stamp),
        ]
        if arm.keep:
            exchange = store_turn(
                record.result.get("tool_rounds", ()), trace, record.result.get("sent_turn")
            )
            if exchange is not None:
                exchanges[trace] = exchange
            marks = record.result.get("evicted_results") or ()
            _apply_marks(exchanges, list(marks))
            evicted_total += len(marks)
            if arm.versions and writer is not None:
                # After the answer, as in the service: the writer runs while the owner reads.
                versions_written += await _write_versions(rows, exchanges, arm.limit_tokens, writer)
    final_trace = f"{nonce}-q"
    final = await _history(final_trace, _QUESTION_PLACEHOLDER)
    corpus = final.search_results if final else ()
    offline.seed_session(orchestrator, session_id, final.messages if final else rows)
    question = await offline.run_turn(
        orchestrator,
        session_id,
        _QUESTION_PLACEHOLDER,
        final_trace,
        [],
        "ok",
        registry,
        memory=memory,
    )
    sent = question.requests[0].messages
    # The request ends with the question and, with memory, the recalled-memory exchange.
    last_user = max(i for i, m in enumerate(sent) if m["role"] == "user")
    history = _wire(sent[:last_user])
    tool_messages = [m for m in history if m["role"] == "tool"]
    stubs = [m for m in tool_messages if str(m.get("content", "")).startswith(EVICTED_PREFIX)]
    report = {
        "messages": len(history),
        "tool_messages": len(tool_messages),
        "stubs_in_history": len(stubs),
        "versions_in_history": sum(VERSION_NOTICE in str(m.get("content", "")) for m in stubs),
        "versions_written": versions_written,
        "marks_made": evicted_total,
        "history_chars": sum(len(json.dumps(m)) for m in history),
    }
    return BuiltContext(
        history=history,
        report=report,
        coverage=_coverage(history, turns),
        search_results=corpus,
    )


@dataclass
class QuestionResult:
    """The answer to one question, with the evidence for a reader.

    Attributes:
        scored: The record that ``stage1.ask`` returned.
        needs: ``full``, ``stub`` or ``absent`` for each result that the question needs.
        uses_logs: True when the question needs a ``search_logs`` result. That tool is turn-only
            by the filter, so no kept arm can hold its result.
    """

    scored: dict[str, Any]
    needs: dict[str, str]
    uses_logs: bool = False


def search_exchange(built: BuiltContext, question: str) -> list[dict[str, Any]]:
    """Build the ``earlier_results`` exchange that the harness adds for a question.

    Args:
        built: The context. An arm without the search has no originals to look in.
        question: The question text.

    Returns:
        The assistant call and the tool result, or an empty list when nothing is found.
    """
    pieces = evicted_search.find_pieces(question, built.search_results)
    block = evicted_search.render_pieces(pieces)
    if not block:
        return []
    call, result = harness_tool_exchange(
        call_id=harness_call_id("fnd", "replay-question"),
        tool_name=EARLIER_RESULTS_TOOL,
        content=earlier_results_result(block),
    )
    return [dict(call), dict(result)]


@contextmanager
def _exchange_after_the_question(stage1: Any, exchange: Sequence[dict[str, Any]]) -> Iterator[None]:
    """Put the exchange after the user message of each request that ``stage1.ask`` sends.

    The harness adds the exchange after the user message and before the first round
    (``earlier_results``). ``stage1.ask`` appends the question as the last message, so the
    exchange goes in at the call.

    Args:
        stage1: The loaded ``stage1.py`` module.
        exchange: The messages to add. Empty changes nothing.
    """
    original = getattr(stage1, "call", None)
    if not exchange or original is None:  # the fake scorer of a dry run has no ``call``
        yield
        return

    def _call(messages: list[dict[str, Any]], *args: Any, **kwargs: Any) -> Any:
        return original([*messages, *exchange], *args, **kwargs)

    stage1.call = _call
    try:
        yield
    finally:
        stage1.call = original


def predict_search_recall(
    conversation: Mapping[str, Any], built: BuiltContext
) -> dict[str, dict[str, bool]]:
    """Check offline, per question, where the accept pattern is: whole results or pieces.

    This is a prediction with no model. A pattern in the text does not mean that the model
    reads it, and a pattern can sit in a wrong place. It tells which arm can answer at all.

    Args:
        conversation: The parsed conversation file.
        built: The context.

    Returns:
        For each question id: ``whole`` (a result whole in the history holds a pattern) and
        ``pieces`` (the 8 pieces hold one).
    """
    whole_text = "\n".join(
        _payload_text(str(m.get("content") or "")) for m in built.history if m["role"] == "tool"
    )
    out: dict[str, dict[str, bool]] = {}
    for question in conversation["questions"]:
        pieces = evicted_search.find_pieces(question["ask"], built.search_results)
        piece_text = "\n".join(p.text for p in pieces)
        patterns = question["accept"]
        out[question["id"]] = {
            "whole": any(re.search(p, whole_text, re.I | re.S) for p in patterns),
            "pieces": any(re.search(p, piece_text, re.I | re.S) for p in patterns),
        }
    return out


def ask_all(
    stage1: Any,
    conversation: Mapping[str, Any],
    built: BuiltContext,
) -> list[QuestionResult]:
    """Ask every question of a conversation in the built context.

    Args:
        stage1: The loaded ``stage1.py`` module. Its ``ask`` scores the answer.
        conversation: The parsed conversation file.
        built: The context.

    Returns:
        One result per question.
    """
    system = [
        {"role": "system", "content": conversation.get("system") or "You are a helpful assistant."}
    ]
    context = system + built.history
    index = stage1.index(conversation["messages"])
    log_calls = {
        c.call_id
        for turn in split_turns(conversation)
        for step in turn.steps
        for c in step
        if c.probe_name == "search_logs"
    }
    results = []
    for question in conversation["questions"]:
        exchange = search_exchange(built, question["ask"])
        with _exchange_after_the_question(stage1, exchange):
            scored = stage1.ask(list(context), question, index, False)
        needs = {n: built.coverage.get(n, "absent") for n in question.get("needs", [])}
        results.append(
            QuestionResult(
                scored=scored,
                needs=needs,
                uses_logs=any(n in log_calls for n in question.get("needs", [])),
            )
        )
    return results


_NEEDS_EYE_KINDS = frozenset({"absent"})


def review_lines(
    conversation: Mapping[str, Any], arm: str, results: Sequence[QuestionResult], label: str
) -> list[str]:
    """List the answers that a reader must read: every wrong one and every ``absent`` question.

    ``stage1.ask`` matches the answer with a pattern. It can miss a right value that the answer
    names after its inputs, and it counts a "not there" answer by a phrase.

    Args:
        conversation: The parsed conversation file.
        arm: The arm name.
        results: The question results.
        label: The name of the conversation in the report.

    Returns:
        Markdown lines.
    """
    lines: list[str] = []
    for question, result in zip(conversation["questions"], results, strict=True):
        scored = result.scored
        if scored["right"] and question["kind"] not in _NEEDS_EYE_KINDS:
            continue
        verdict = "RIGHT" if scored["right"] else "WRONG"
        text = re.sub(r"\s+", " ", str(scored["answer"]))
        lines += [
            f"### {label} / {arm} / {question['id']} ({question['kind']}): {verdict} by pattern",
            f"- question: {question['ask']}",
            f"- accept: {question['accept']}  reject: {question.get('reject') or []}",
            f"- the results it needs: {result.needs}",
            f"- note: {question.get('note', '')}",
            f"- answer: {text}",
            "",
        ]
    return lines


def tally(results: Sequence[QuestionResult]) -> dict[str, Any]:
    """Count the right answers of one conversation under one arm.

    Args:
        results: The question results.

    Returns:
        The counts: right and total, the same without and with the questions that need a
        ``search_logs`` result, and by kind.
    """
    by_kind: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in results:
        kind = str(r.scored["kind"])
        by_kind[kind][1] += 1
        by_kind[kind][0] += int(bool(r.scored["right"]))
    logs = [r for r in results if r.uses_logs]
    others = [r for r in results if not r.uses_logs]
    return {
        "right": sum(int(bool(r.scored["right"])) for r in results),
        "total": len(results),
        "logs_right": sum(int(bool(r.scored["right"])) for r in logs),
        "logs_total": len(logs),
        "others_right": sum(int(bool(r.scored["right"])) for r in others),
        "others_total": len(others),
        "by_kind": {k: tuple(v) for k, v in by_kind.items()},
    }
