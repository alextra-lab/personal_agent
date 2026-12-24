"""The wait on the turn after a tool turn (FRE-1990, PR 2, part 1).

One run is one session on the local model. It sends, in this order:

1. ``A``, the last request of the tool turn (the real in-turn request, with the real start
   prompt, the real tool list, the reasoning of each tool call and the tool results).
2. For the arm ``a_prefill`` only: ``P``, the silent prefill of the history of the next turn.
3. ``N``, the first request of the next turn. This is the request that the owner waits for.

The requests are built by the real orchestrator and the real history code, then serialised by
the real client. The tools differ in the arm of the history and in the repair:

* ``today``: the history that the service builds with the switch off. No tool exchange.
* ``kept``: the history with the kept tool results (``load_history``), no repair.
* ``a_prefill``: ``kept``, and a silent prefill of the next-turn history after the answer.
* ``b_preserve``: ``kept``, the reasoning of the tool calls stored with the exchange, and
  ``preserve_thinking: true``.
* ``c_exact``: a diagnostic ceiling. The next request repeats the in-turn request byte for byte
  and adds the answer and the new question.

Every run has its own nonce at the start of the conversation, so the server cannot reuse a
prompt of an earlier run. The start prompt and the tool list are shared, as in production.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import statistics
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from scripts.eval.fre1990 import offline
from scripts.eval.fre1990.stream import RequestStats, Sender
from scripts.eval.fre1990.wire import build_body

from personal_agent.config import settings
from personal_agent.llm_client.models import ModelConfig
from personal_agent.orchestrator import Orchestrator
from personal_agent.orchestrator.session_history import load_history, store_turn

ARMS: tuple[str, ...] = ("today", "kept", "a_prefill", "b_preserve", "c_exact")
PLAIN_ARMS: tuple[str, ...] = ("today", "b_preserve")
DEFAULT_SIZES: tuple[int, ...] = (7_500, 14_000, 31_000)

#: A result is sent by the executor at most this long (the tool bound, 18,000 estimated tokens).
_MAX_RESULT_CHARS = 40_000
_QUESTION_1 = "Please look at the page and tell me what it says about the price."
_QUESTION_2 = "And what does it say about the warranty?"
_ANSWER_1 = (
    "The page lists the price as 12.50 per unit, with a bulk rate from ten units. "
    "The warranty is on a different page."
)
_PLACEHOLDER_USER = "[silent prefill of the next turn]"
_REASONING_STEM = (
    "The user asks about the page. I need the text of the page before I can answer. "
    "I will fetch it with the tool, then read the section on the price. "
    "If the page names another page for the warranty, I will say so and not guess. "
)
#: The wire keys that the server renders into the prompt. The rest never reaches the text.
_RENDERED_KEYS = ("role", "content", "tool_calls", "tool_call_id")


@dataclass(frozen=True)
class WaitConfig:
    """What to measure.

    Attributes:
        sizes: The sizes of the last tool exchange, in tokens.
        runs: Runs of each cell.
        arms: The arms of the tool kind.
        include_plain: Also measure the turn after a plain turn.
        chars_per_token: Characters per token of the tool text, for the size target.
        reasoning_words: Words of reasoning that each tool call carries.
        a_max_tokens: Output cap of ``A``. 1 reads the prompt and generates one token.
        n_max_tokens: Output cap of ``N``. The wait ends at the first token, so a few suffice.
        history_limit_tokens: The limit of ``load_history`` (the production default).
        delays_s: Pauses between the answer and the next question for the delay cells.
        delay_runs: Runs of each delay cell.
        delay_size: The size of the last tool exchange of the delay cells, in tokens.
        delay_arms: The arms of the delay cells.
    """

    sizes: tuple[int, ...] = DEFAULT_SIZES
    runs: int = 3
    arms: tuple[str, ...] = ARMS
    include_plain: bool = True
    chars_per_token: float = 2.921
    reasoning_words: int = 120
    a_max_tokens: int = 1
    n_max_tokens: int = 8
    history_limit_tokens: int = 60_000
    delays_s: tuple[int, ...] = (360, 1_800)
    delay_runs: int = 2
    delay_size: int = 14_000
    delay_arms: tuple[str, ...] = ("kept", "c_exact")


@dataclass(frozen=True)
class RunPlan:
    """One run of the measurement.

    Attributes:
        kind: ``tool`` or ``plain``: what the previous turn was.
        size: The target size of the last tool exchange in tokens. 0 for a plain turn.
        arm: The arm.
        run: The index of the run, from 1.
        delay_s: Seconds between the answer and the next question. 0 means no pause.
    """

    kind: str
    size: int
    arm: str
    run: int
    delay_s: int = 0

    @property
    def nonce(self) -> str:
        """A short id that is unique for this run."""
        digest = hashlib.sha256(
            f"{self.kind}:{self.size}:{self.arm}:{self.run}:{self.delay_s}".encode()
        )
        return digest.hexdigest()[:10]


@dataclass
class RunRecord:
    """The measurement of one run.

    Attributes:
        plan: The plan.
        a: The stats of ``A``.
        p: The stats of ``P``, or ``None``.
        n: The stats of ``N``.
        result_chars: The characters of the tool results in ``A``.
        divergence_message: The index of the first message of ``N`` that differs from ``A``
            as the server renders it, or ``None`` when ``N`` extends ``A``.
        messages_a: The number of messages of ``A``.
        messages_n: The number of messages of ``N``.
        disturbed: True when the wrapper waited for Seshat between the requests of the run.
        error: The text of the fault that ended the run, or ``None``.
    """

    plan: RunPlan
    a: RequestStats | None = None
    p: RequestStats | None = None
    n: RequestStats | None = None
    result_chars: int = 0
    divergence_message: int | None = None
    messages_a: int = 0
    messages_n: int = 0
    disturbed: bool = False
    error: str | None = None


def load_corpus(paths: Sequence[Path]) -> list[str]:
    """Read the tool-result texts of probe conversations.

    The conversations stay outside the repository. This reads the text of each ``tool`` message
    and nothing else.

    Args:
        paths: Paths of conversation files (a JSON object with ``messages``).

    Returns:
        The texts, in file order.
    """
    texts: list[str] = []
    for path in paths:
        conversation = json.loads(path.read_text(encoding="utf-8"))
        texts.extend(
            str(m["content"])
            for m in conversation["messages"]
            if m.get("role") == "tool" and m.get("content")
        )
    return texts


def make_result_text(corpus: Sequence[str], nonce: str, index: int, chars: int) -> str:
    """Cut a tool-result text of a given size from the corpus.

    The text starts at an offset that depends on the nonce, so no two runs share a result.

    Args:
        corpus: The source texts.
        nonce: The id of the run.
        index: The index of the result in the turn.
        chars: The size in characters.

    Returns:
        The text. It starts with a line that holds the nonce.
    """
    joined = "\n\n".join(corpus) if corpus else _REASONING_STEM * 400
    start = int(hashlib.sha256(f"{nonce}:{index}".encode()).hexdigest(), 16) % len(joined)
    body = (joined[start:] + "\n\n" + joined)[: max(0, chars)]
    return f"[document {nonce}-{index}]\n{body}"


def make_reasoning(nonce: str, index: int, words: int) -> str:
    """Build the reasoning text of one tool call.

    Args:
        nonce: The id of the run.
        index: The index of the call.
        words: The size in words.

    Returns:
        The text.
    """
    stem = f"Step {index} of {nonce}. " + _REASONING_STEM * math.ceil(words / 40)
    return " ".join(stem.split()[:words])


def first_divergence(
    earlier: Sequence[Mapping[str, Any]], later: Sequence[Mapping[str, Any]]
) -> int | None:
    """Find the first message that differs, in the keys that the server renders.

    Args:
        earlier: The messages of the earlier request.
        later: The messages of the later request.

    Returns:
        The index of the first differing message, or ``None`` when ``later`` extends ``earlier``.
    """

    def _key(message: Mapping[str, Any]) -> str:
        return json.dumps({k: message.get(k) for k in _RENDERED_KEYS}, sort_keys=True)

    for index, message in enumerate(earlier):
        if index >= len(later) or _key(message) != _key(later[index]):
            return index
    return None


def _with_reasoning(
    history: Sequence[Mapping[str, Any]], reasoning: Sequence[str]
) -> list[dict[str, Any]]:
    """Add the stored reasoning to the tool-call messages of a replayed exchange, in order."""
    queue = list(reasoning)
    out: list[dict[str, Any]] = []
    for message in history:
        copy = dict(message)
        if copy.get("role") == "assistant" and copy.get("tool_calls") and queue:
            copy["reasoning_content"] = queue.pop(0)
        out.append(copy)
    return out


@dataclass(frozen=True)
class Scenario:
    """The requests of one run, before they become wire bodies.

    Attributes:
        system_prompt: The static system prompt.
        tools: The tool list.
        request_a: The messages of ``A``.
        request_n: The messages of ``N``.
        request_p: The messages of ``P``, or ``None``.
        preserve_thinking: The value of ``preserve_thinking`` for every request of the run.
        result_chars: The characters of the tool results.
    """

    system_prompt: str | None
    tools: list[dict[str, Any]] | None
    request_a: list[dict[str, Any]]
    request_n: list[dict[str, Any]]
    request_p: list[dict[str, Any]] | None
    preserve_thinking: bool
    result_chars: int


async def build_scenario(
    plan: RunPlan, config: WaitConfig, corpus: Sequence[str], start: offline.CapturedRequest | None
) -> Scenario:
    """Run the real turns offline and take the requests of one run.

    Args:
        plan: The run.
        config: The settings of the measurement.
        corpus: The tool-result source texts.
        start: A captured start prompt and tool list to use in place of the offline build, or
            ``None``.

    Returns:
        The scenario.
    """
    keep_before = settings.conversation_keep_tool_results
    limit_before = settings.conversation_history_limit_tokens
    settings.conversation_keep_tool_results = True
    settings.conversation_history_limit_tokens = config.history_limit_tokens
    try:
        return await _build_scenario(plan, config, corpus, start)
    finally:
        settings.conversation_keep_tool_results = keep_before
        settings.conversation_history_limit_tokens = limit_before


async def _build_scenario(
    plan: RunPlan, config: WaitConfig, corpus: Sequence[str], start: offline.CapturedRequest | None
) -> Scenario:
    session_id = f"fre1990-w-{plan.nonce}"
    total_chars = int(plan.size * config.chars_per_token)
    count = max(1, math.ceil(total_chars / _MAX_RESULT_CHARS)) if plan.kind == "tool" else 0
    per_result = total_chars // count if count else 0
    reasoning = [make_reasoning(plan.nonce, i, config.reasoning_words) for i in range(count)]
    seen = {"calls": 0}

    def _text(arguments: Mapping[str, Any]) -> str:
        index = seen["calls"]
        seen["calls"] += 1
        return make_result_text(corpus, plan.nonce, index, per_result)

    registry = offline.build_registry({"fetch_url": _text})
    orchestrator = Orchestrator()
    trace_0, trace_1, trace_2 = (f"{plan.nonce}-t{n}" for n in range(3))
    rows_0 = [
        offline.history_row("user", f"Hello. Session tag {plan.nonce}.", trace_0),
        offline.history_row("assistant", "Hello. How can I help?", trace_0),
    ]
    offline.seed_session(orchestrator, session_id, rows_0)
    steps = [
        offline.ScriptedStep(
            calls=(("fetch_url", {"url": f"https://example.org/{plan.nonce}/{i}"}),),
            reasoning=reasoning[i],
        )
        for i in range(count)
    ]
    turn_1 = await offline.run_turn(
        orchestrator, session_id, _QUESTION_1, trace_1, steps, _ANSWER_1, registry
    )
    request_a = turn_1.requests[-1]
    rows_1 = [
        *rows_0,
        offline.history_row("user", _QUESTION_1, trace_1),
        offline.history_row("assistant", str(turn_1.result["reply"]), trace_1),
    ]
    exchange = store_turn(turn_1.result.get("tool_rounds", ()), trace_1)
    kept = plan.kind == "tool" and plan.arm != "today"
    history = (
        load_history(
            rows_1, [exchange] if exchange else [], limit_tokens=config.history_limit_tokens
        ).messages
        if kept
        else rows_1
    )
    offline.seed_session(orchestrator, session_id, history)
    turn_2 = await offline.run_turn(
        orchestrator, session_id, _QUESTION_2, trace_2, [], "ok", registry
    )
    request_n = list(turn_2.requests[0].messages)
    request_p: list[dict[str, Any]] | None = None
    preserve = plan.arm in ("b_preserve", "c_exact")
    if plan.arm == "b_preserve" and kept:
        request_n = _with_reasoning(request_n, reasoning)
    if plan.arm == "c_exact":
        request_n = [
            *request_a.messages,
            {"role": "assistant", "content": str(turn_1.result["reply"])},
            request_n[-1],
        ]
    if plan.arm == "a_prefill":
        request_p = [*request_n[:-1], {"role": "user", "content": _PLACEHOLDER_USER}]
    result_chars = sum(
        len(str(m.get("content") or "")) for m in request_a.messages if m.get("role") == "tool"
    )
    return Scenario(
        system_prompt=(start or request_a).system_prompt,
        tools=(start or request_a).tools,
        request_a=list(request_a.messages),
        request_n=request_n,
        request_p=request_p,
        preserve_thinking=preserve,
        result_chars=result_chars,
    )


def plan_runs(config: WaitConfig) -> list[RunPlan]:
    """List the runs in the order that the tool sends them.

    The run index is the outermost loop, so a slow drift of the server spreads over all cells.

    Args:
        config: The settings.

    Returns:
        The plans.
    """
    plans: list[RunPlan] = []
    for run in range(1, config.runs + 1):
        for size in config.sizes:
            plans.extend(RunPlan("tool", size, arm, run) for arm in config.arms)
        if config.include_plain:
            plans.extend(RunPlan("plain", 0, arm, run) for arm in PLAIN_ARMS)
    return plans


def plan_delayed(config: WaitConfig) -> list[RunPlan]:
    """List the runs with a pause before the next question.

    Args:
        config: The settings.

    Returns:
        The plans. The pause is the only difference from the plain cells of the same arm.
    """
    return [
        RunPlan("tool", config.delay_size, arm, run, delay)
        for delay in config.delays_s
        for arm in config.delay_arms
        for run in range(1, config.delay_runs + 1)
    ]


async def prepare_run(
    plan: RunPlan,
    config: WaitConfig,
    corpus: Sequence[str],
    start: offline.CapturedRequest | None = None,
) -> tuple[RunRecord, Scenario | None]:
    """Build the requests of one run offline.

    Args:
        plan: The run.
        config: The settings.
        corpus: The tool-result source texts.
        start: A captured start prompt and tool list, or ``None``.

    Returns:
        The record, and the scenario. The scenario is ``None`` when the build failed.
    """
    record = RunRecord(plan=plan)
    try:
        scenario = await build_scenario(plan, config, corpus, start)
    except Exception as exc:  # noqa: BLE001 - one bad run must not end the series
        record.error = f"{type(exc).__name__}: {exc}"
        return record, None
    record.result_chars = scenario.result_chars
    record.messages_a = len(scenario.request_a)
    record.messages_n = len(scenario.request_n)
    record.divergence_message = first_divergence(scenario.request_a, scenario.request_n)
    return record, scenario


async def send_run(
    record: RunRecord,
    scenario: Scenario,
    config: WaitConfig,
    catalog: ModelConfig,
    send: Sender,
    to_thread: Callable[..., Any],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> RunRecord:
    """Send the requests of one run: ``A``, then ``P`` when the arm has one, then ``N``.

    Args:
        record: The record from :func:`prepare_run`.
        scenario: The scenario from :func:`prepare_run`.
        config: The settings.
        catalog: The model catalog.
        send: The sender.
        to_thread: ``asyncio.to_thread``, or a function with its signature.
        sleep: The pause function. A test passes a fake.

    Returns:
        The record. A fault ends the run and sits in ``error``.
    """
    plan = record.plan
    session = f"fre1990-w-{plan.nonce}"

    async def _body(messages: list[dict[str, Any]], cap: int) -> dict[str, Any]:
        return await build_body(
            catalog,
            messages,
            system_prompt=scenario.system_prompt,
            tools=scenario.tools,
            max_tokens=cap,
            preserve_thinking=scenario.preserve_thinking,
        )

    try:
        record.a = await to_thread(
            send, await _body(scenario.request_a, config.a_max_tokens), session
        )
        if scenario.request_p is not None:
            record.p = await to_thread(send, await _body(scenario.request_p, 1), session)
        if plan.delay_s > 0:
            await sleep(plan.delay_s)
        record.n = await to_thread(
            send, await _body(scenario.request_n, config.n_max_tokens), session
        )
        record.disturbed = any(s is not None and s.waited_s > 1.0 for s in (record.p, record.n))
    except Exception as exc:  # noqa: BLE001 - one bad run must not end the series
        record.error = f"{type(exc).__name__}: {exc}"
    return record


async def execute_run(
    plan: RunPlan,
    config: WaitConfig,
    corpus: Sequence[str],
    catalog: ModelConfig,
    send: Sender,
    to_thread: Callable[..., Any],
    start: offline.CapturedRequest | None = None,
) -> RunRecord:
    """Build one run, send its requests and return the measurement.

    Args:
        plan: The run.
        config: The settings.
        corpus: The tool-result source texts.
        catalog: The model catalog.
        send: The sender.
        to_thread: ``asyncio.to_thread``, or a function with its signature.
        start: A captured start prompt and tool list, or ``None``.

    Returns:
        The record. A fault ends the run and sits in ``error``.
    """
    record, scenario = await prepare_run(plan, config, corpus, start)
    if scenario is None:
        return record
    return await send_run(record, scenario, config, catalog, send, to_thread)


async def execute_delayed(
    plans: Sequence[RunPlan],
    config: WaitConfig,
    corpus: Sequence[str],
    catalog: ModelConfig,
    send: Sender,
    to_thread: Callable[..., Any],
    start: offline.CapturedRequest | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_done: Callable[[RunRecord], None] | None = None,
) -> list[RunRecord]:
    """Run the delay cells together: each run sends ``A``, waits its pause, then sends ``N``.

    The scenarios are built one after the other, because the build sets two global settings.
    The sends run together, and the model sees one request at a time (the polite wrapper).

    Args:
        plans: The runs, from :func:`plan_delayed`.
        config: The settings.
        corpus: The tool-result source texts.
        catalog: The model catalog.
        send: The sender.
        to_thread: ``asyncio.to_thread``, or a function with its signature.
        start: A captured start prompt and tool list, or ``None``.
        sleep: The pause function. A test passes a fake.
        on_done: Called with each finished record.

    Returns:
        The records, in the order of the plans.
    """
    prepared = [await prepare_run(plan, config, corpus, start) for plan in plans]

    async def _one(record: RunRecord, scenario: Scenario | None) -> RunRecord:
        if scenario is not None:
            await send_run(record, scenario, config, catalog, send, to_thread, sleep)
        if on_done is not None:
            on_done(record)
        return record

    return list(await asyncio.gather(*(_one(r, sc) for r, sc in prepared)))


def _spread(values: Sequence[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {"median": statistics.median(values), "min": min(values), "max": max(values)}


@dataclass(frozen=True)
class CellSummary:
    """The median and range of one cell.

    Attributes:
        kind: ``tool`` or ``plain``.
        size: The target size in tokens.
        arm: The arm.
        runs: The runs that count (not disturbed, no fault).
        skipped: The runs that did not count.
        stats: For each measure, the median, the minimum and the maximum.
        delay_s: The pause before the next question, in seconds.
    """

    kind: str
    size: int
    arm: str
    runs: int
    skipped: int
    stats: dict[str, dict[str, float] | None] = field(default_factory=dict)
    delay_s: int = 0


def summarise(records: Sequence[RunRecord]) -> list[CellSummary]:
    """Group the runs by cell and compute the median and the range.

    Args:
        records: The runs.

    Returns:
        One summary per cell, in the order of first appearance.
    """
    cells: dict[tuple[str, int, str, int], list[RunRecord]] = {}
    for record in records:
        key = (record.plan.kind, record.plan.size, record.plan.arm, record.plan.delay_s)
        cells.setdefault(key, []).append(record)
    out: list[CellSummary] = []
    for (kind, size, arm, delay_s), group in cells.items():
        good = [r for r in group if r.error is None and not r.disturbed and r.n is not None]

        def _of(pick: Callable[[RunRecord], float | None], rows: Sequence[RunRecord] = good) -> Any:
            return _spread([v for r in rows if (v := pick(r)) is not None])

        stats = {
            "n_ttft_s": _of(lambda r: r.n.ttft_s if r.n else None),
            "n_prefill_ms": _of(lambda r: r.n.prefill_ms if r.n else None),
            "n_prompt_tokens": _of(lambda r: r.n.prompt_tokens if r.n else None),
            "n_cached_tokens": _of(lambda r: r.n.cached_tokens if r.n else None),
            "n_uncached_tokens": _of(lambda r: r.n.uncached_tokens if r.n else None),
            "a_prompt_tokens": _of(lambda r: r.a.prompt_tokens if r.a else None),
            "a_total_s": _of(lambda r: r.a.total_s if r.a else None),
            "p_total_s": _of(lambda r: r.p.total_s if r.p else None),
            "p_uncached_tokens": _of(lambda r: r.p.uncached_tokens if r.p else None),
        }
        out.append(
            CellSummary(
                kind,
                size,
                arm,
                runs=len(good),
                skipped=len(group) - len(good),
                stats=stats,
                delay_s=delay_s,
            )
        )
    return out


def render_table(summaries: Sequence[CellSummary]) -> str:
    """Render the summaries as a text table.

    Args:
        summaries: The cells.

    Returns:
        The table.
    """

    def _cell(stat: dict[str, float] | None, scale: float = 1.0, digits: int = 1) -> str:
        if stat is None:
            return "-"
        fmt = f"{{:.{digits}f}}"
        return (
            f"{fmt.format(stat['median'] / scale)} "
            f"({fmt.format(stat['min'] / scale)}-{fmt.format(stat['max'] / scale)})"
        )

    lines = [
        "kind  size   arm          wait  runs  N ttft s (range)    N prefill s (range)  "
        "N cached tok (range)      N new tok (range)        P s (range)",
    ]
    for c in summaries:
        lines.append(
            f"{c.kind:5} {c.size:6} {c.arm:12} {c.delay_s // 60:3}m  {c.runs}/{c.runs + c.skipped}   "
            f"{_cell(c.stats['n_ttft_s']):20} {_cell(c.stats['n_prefill_ms'], 1000):20} "
            f"{_cell(c.stats['n_cached_tokens'], 1, 0):25} "
            f"{_cell(c.stats['n_uncached_tokens'], 1, 0):24} {_cell(c.stats['p_total_s'])}"
        )
    return "\n".join(lines)


def records_to_json(config: WaitConfig, records: Sequence[RunRecord]) -> dict[str, Any]:
    """Make the JSON document of a measurement.

    Args:
        config: The settings.
        records: The runs.

    Returns:
        The document. It holds numbers and ids only, no conversation text.
    """

    def _stats(s: RequestStats | None) -> dict[str, Any] | None:
        if s is None:
            return None
        data = asdict(s)
        data.pop("content", None)
        data["reasoning_chars"] = len(s.reasoning)
        data.pop("reasoning", None)
        return data

    return {
        "config": asdict(config),
        "runs": [
            {
                "kind": r.plan.kind,
                "size": r.plan.size,
                "arm": r.plan.arm,
                "run": r.plan.run,
                "delay_s": r.plan.delay_s,
                "a": _stats(r.a),
                "p": _stats(r.p),
                "n": _stats(r.n),
                "result_chars": r.result_chars,
                "divergence_message": r.divergence_message,
                "messages_a": r.messages_a,
                "messages_n": r.messages_n,
                "disturbed": r.disturbed,
                "error": r.error,
            }
            for r in records
        ],
        "summary": [asdict(c) for c in summarise(records)],
    }


def with_waited(send: Sender, waited_total: Callable[[], float]) -> Sender:
    """Wrap a sender so that each result holds the seconds that the polite wrapper waited.

    Args:
        send: A sender, already wrapped by the polite wrapper.
        waited_total: A function that returns the total seconds waited so far.

    Returns:
        The wrapped sender.
    """

    def _send(body: dict[str, Any], session_id: str) -> RequestStats:
        before = waited_total()
        stats = send(body, session_id)
        return replace(stats, waited_s=waited_total() - before)

    return _send
