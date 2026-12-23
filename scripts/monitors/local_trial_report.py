r"""Read-only report of local-model quality, one row for each day and each engine (FRE-1971).

It exists for the trial of a second local inference server (Splash). The same report gives the
baseline on llama.cpp (the days before the trial) and the trial itself, so the owner can read one
table, trial against baseline.

Run it. The Elasticsearch password arrives on **stdin**, first line only. It is never in argv or
in the environment, and a redactor removes it from every message::

    pass show seshat/ES_TOOLS_RO_PASSWORD | head -n1 | \
        uv run python -m scripts.monitors.local_trial_report --days 14
    ... --since 2026-12-01 --until 2026-12-22          # a window, in whole UTC days
    ... --since 2026-12-20 --trial-start 2026-12-23    # adds baseline and trial summary rows
    ... --json                                         # the same numbers, as JSON

The user is ``seshat_tools_ro`` (read on ``agent-*``). The script sends only searches. It prints
numbers only. Conversation text is read in memory for one measure and is never printed or kept.
All days are UTC. The window ends at ``--until`` (default: today), and the last day is partial.

Scope
-----
A *turn* is one trace with at least one ``model_call_completed`` event of provider ``slm_local``
and role ``primary``. Probe turns (``probe_turn`` true) are left out and counted in ``probe_turns``,
because the owner's own turns are the question. ``--include-probe`` keeps them. A turn belongs to
the day of its first local primary call.

The engine of a turn comes from the ``system_fingerprint`` that the server reported on its calls
(never from configuration): ``b<digits>-<hash>`` is ``llama.cpp``, ``splash-...`` is ``splash``,
no value is ``unknown``, and two engines in one turn give ``mixed``. When FRE-1972 lands, the
field ``inference_server`` on the call wins over the fingerprint.

The four measures, with the exact field and what it cannot see
--------------------------------------------------------------
1. Broken tool calls (``broken_calls``, rate on ``tool_calls`` + ``broken_reply``):

   * ``broken_args``: events ``tool_call_completed`` with ``success`` false, ``executed`` false
     and ``error_code`` in ``BROKEN_ARGUMENT_CODES`` (``invalid_arguments``, ``missing_parameter``).
     The dispatcher refused the call before it ran.
   * ``broken_reply``: events ``broken_tool_call_reply`` (markup that no parser could read).
   * ``params_filtered`` (shown, not added): events ``tool_call_invalid_parameters_filtered``, a
     wrong parameter name that was dropped while the call still ran.
   * ``tool_calls``: all ``tool_call_completed`` events of the turns.

   It cannot see a wrong *value* of the right type, a call to a wrong tool, or a call that one tool
   itself refused with its own error code. The tool events hold no deployment, so the turn's
   engine (above) is joined through ``trace_id``. A turn with a sub-agent counts the
   sub-agent's tool calls too.

2. Answers that end inside the thinking (``ended_thinking``, the number of distinct turns):

   * ``ended_empty``: the last local primary call has ``tool_calls`` 0 and
     ``reasoning_content_chars`` > 0, and the turn's capture (``agent-captains-captures-2*``,
     ``outcome`` ``completed``) has an empty ``assistant_response``.
   * ``ended_trace``: the same call, and the reply is the reasoning itself: its length is at most
     ``REPLY_IS_TRACE_TOLERANCE`` characters below ``reasoning_content_chars``, and not above
     (the executor shows the reasoning trace when the content is empty).
   * ``hit_bound``: events ``primary_generation_hit_bound`` (the call stopped at its token bound).

   It cannot see an answer that holds some text and then stops in the thinking, because no log
   field holds the length of the answer. A capture whose ``outcome`` is not ``completed`` (a failed
   turn) is left out. A reply that was changed after the model wrote it is not equal to the trace,
   so ``ended_trace`` can miss it.

3. Long new reads (``long_new_reads``, of ``later_calls``): a local primary call that is not the
   first of its chat (``session_id``) and has ``input_tokens`` - ``cache_read_tokens`` above
   ``LONG_NEW_READ_TOKENS`` (5,000). A missing ``cache_read_tokens`` counts as 0, because the
   client leaves the field out when the server reported no cached token. ``later_no_cache`` counts
   those calls, so a server that never reports a cache shows at once. It cannot see why the read
   was long: a planned compaction (FRE-1863) and a first call after a restart look the same. A
   chat that began before the window counts its first call in the window as a later call, because
   the script looks up the earlier calls of each chat.

4. Repeated planning sentences (``repeat_in_reply``, ``repeat_across``, of ``replies``): in
   ``assistant_response`` of the capture, a sentence that starts like ``PLANNING_OPENERS`` (for
   example "Let me ...") and, after lower-casing and white-space folding, occurs twice in one
   reply, or in a reply that follows an earlier reply of the same ``session_id``. The openers are
   a constant, fixed before the trial. It cannot see planning in other words, planning in an
   intermediate message of a tool round (only the final reply is stored), or a repeat that
   differs by one word.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Final, TextIO

import aiohttp

from scripts.probe.credentials import Redactor

ES_USER: Final = "seshat_tools_ro"
_LOG_INDEX: Final = "agent-logs-*"
# The dated pattern: ``agent-captains-captures-*`` also matches the ``-subagents-`` indices.
_CAPTURE_INDEX: Final = "agent-captains-captures-2*"
_PAGE: Final = 10_000
_MIN_SPLIT: Final = timedelta(minutes=1)

LONG_NEW_READ_TOKENS: Final = 5_000
REPLY_IS_TRACE_TOLERANCE: Final = 8
BROKEN_ARGUMENT_CODES: Final = frozenset({"invalid_arguments", "missing_parameter"})
_SENTENCE_MIN_CHARS: Final = 12
# Fixed before the trial (FRE-1971). A change of this list makes the two arms incomparable.
PLANNING_OPENERS: Final = re.compile(
    r"^(let me|let's|i'll|i will|i'm going to|i am going to|i need to|i should|i can see|"
    r"now i|now let me|first,? i|next,? i|okay,? (let|i))\b"
)
_SPLIT_SENTENCES: Final = re.compile(r"(?<=[.!?:])\s+|\n+")
_MARKUP: Final = re.compile(r"[`*_#>]")
_FINGERPRINT_LLAMACPP: Final = re.compile(r"^b\d+-")

_TOOL_EVENTS: Final = (
    "tool_call_completed",
    "broken_tool_call_reply",
    "tool_call_invalid_parameters_filtered",
    "primary_generation_hit_bound",
)

Doc = dict[str, Any]


class ReportInputError(Exception):
    """The input is malformed. The message holds no secret value."""


class ReportReadError(Exception):
    """A read failed, or it returned less than the index holds. The message is redacted."""


@dataclass(frozen=True)
class LocalCall:
    """One ``model_call_completed`` event of a local primary call.

    Attributes:
        at: Event time.
        trace_id: The turn's trace id, 32 hex characters.
        session_id: The chat's session id.
        tool_calls: Number of tool calls in the reply, or ``None`` when the log has none.
        reasoning_chars: ``reasoning_content_chars``, or ``None``.
        input_tokens: Prompt tokens, or ``None``.
        cache_read_tokens: Cached prompt tokens, or ``None`` (the client leaves out a zero).
        engine: The engine name that the call reports (see :func:`engine_of`).
        probe: Whether the turn is a probe turn.
    """

    at: datetime
    trace_id: str
    session_id: str
    tool_calls: int | None
    reasoning_chars: int | None
    input_tokens: int | None
    cache_read_tokens: int | None
    engine: str
    probe: bool


@dataclass(frozen=True)
class ToolEvent:
    """One tool-side or bound event of a turn.

    Attributes:
        trace_id: The turn's trace id, 32 hex characters.
        event_type: One of ``_TOOL_EVENTS``.
        success: ``success`` of a ``tool_call_completed`` event, else ``None``.
        executed: ``executed`` of a ``tool_call_completed`` event, else ``None``.
        error_code: ``error_code`` of a ``tool_call_completed`` event, else ``None``.
    """

    trace_id: str
    event_type: str
    success: bool | None = None
    executed: bool | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class Reply:
    """The capture of one turn. ``text`` is read in memory and never printed.

    Attributes:
        trace_id: The turn's trace id, 32 hex characters.
        session_id: The chat's session id.
        at: Capture time.
        outcome: ``outcome`` of the capture, or ``None``.
        text: ``assistant_response``; empty when the capture holds none.
    """

    trace_id: str
    session_id: str
    at: datetime
    outcome: str | None
    text: str = field(repr=False)


@dataclass
class Row:
    """The numbers of one group. Every field is a count.

    Attributes:
        turns: Local primary turns.
        probe_turns: Probe turns that were left out (set on the day row of the engine).
        replies: Turns with a completed capture.
        tool_calls: ``tool_call_completed`` events of the turns.
        broken_args: Refused calls with a broken-argument code.
        broken_reply: ``broken_tool_call_reply`` events.
        params_filtered: ``tool_call_invalid_parameters_filtered`` events.
        ended_empty: Last call reasoned, no tool call, empty reply.
        ended_trace: Last call reasoned, no tool call, reply equals the reasoning.
        hit_bound: ``primary_generation_hit_bound`` events.
        ended_thinking: Distinct turns of the three counts above.
        later_calls: Calls that are not the first of their chat.
        long_new_reads: Later calls above ``LONG_NEW_READ_TOKENS`` new tokens.
        later_no_cache: Later calls without ``cache_read_tokens``.
        repeat_in_reply: Replies with a planning sentence twice.
        repeat_across: Replies that repeat a planning sentence of an earlier reply of the chat.
    """

    turns: int = 0
    probe_turns: int = 0
    replies: int = 0
    tool_calls: int = 0
    broken_args: int = 0
    broken_reply: int = 0
    params_filtered: int = 0
    ended_empty: int = 0
    ended_trace: int = 0
    hit_bound: int = 0
    ended_thinking: int = 0
    later_calls: int = 0
    long_new_reads: int = 0
    later_no_cache: int = 0
    repeat_in_reply: int = 0
    repeat_across: int = 0

    def add(self, other: Row) -> None:
        """Add the counts of ``other`` to this row.

        Args:
            other: The row to add.
        """
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))


def engine_of(fingerprint: str | None, server: str | None = None) -> str:
    """Name the engine that a call reports.

    Args:
        fingerprint: ``system_fingerprint`` of the call, as the server reported it.
        server: ``inference_server`` of the call, when the log has the field (FRE-1972).

    Returns:
        ``server`` when given, else ``llama.cpp`` for ``b<digits>-...``, ``splash`` for
        ``splash-...``, ``other`` for another value and ``unknown`` for none.
    """
    if server:
        return server
    if not fingerprint:
        return "unknown"
    if _FINGERPRINT_LLAMACPP.match(fingerprint):
        return "llama.cpp"
    if fingerprint.startswith("splash-"):
        return "splash"
    return "other"


def planning_sentences(text: str) -> list[str]:
    """List the normalised planning sentences of a reply, in order, with repeats.

    Args:
        text: The visible reply.

    Returns:
        The sentences that start like ``PLANNING_OPENERS``, lower-cased and folded.
    """
    cleaned = _MARKUP.sub(" ", text)
    found: list[str] = []
    for part in _SPLIT_SENTENCES.split(cleaned):
        sentence = re.sub(r"\s+", " ", part).strip().lower().rstrip(".!:")
        if len(sentence) >= _SENTENCE_MIN_CHARS and PLANNING_OPENERS.match(sentence):
            found.append(sentence)
    return found


def _turn_engine(engines: Iterable[str]) -> str:
    known = {e for e in engines if e != "unknown"}
    if not known:
        return "unknown"
    return next(iter(known)) if len(known) == 1 else "mixed"


def build_rows(
    calls: Sequence[LocalCall],
    events: Sequence[ToolEvent],
    replies: Sequence[Reply],
    *,
    chats_seen_before: frozenset[str] = frozenset(),
    include_probe: bool = False,
) -> dict[tuple[date, str], Row]:
    """Compute the rows, one for each UTC day and engine.

    Args:
        calls: Local primary calls of the window.
        events: Tool and bound events of the window.
        replies: Captures of the window.
        chats_seen_before: ``session_id`` values that had a local primary call before the window.
        include_probe: Keep probe turns. Otherwise they are only counted.

    Returns:
        A row for each ``(day, engine)`` that has a turn.
    """
    by_trace: dict[str, list[LocalCall]] = {}
    for call in sorted(calls, key=lambda c: c.at):
        by_trace.setdefault(call.trace_id, []).append(call)
    probe_traces = {t for t, cs in by_trace.items() if any(c.probe for c in cs)}
    kept = {t: cs for t, cs in by_trace.items() if include_probe or t not in probe_traces}
    day_of = {t: cs[0].at.astimezone(timezone.utc).date() for t, cs in kept.items()}
    engine = {t: _turn_engine(c.engine for c in cs) for t, cs in kept.items()}
    rows: dict[tuple[date, str], Row] = {}

    def row_of(trace: str) -> Row:
        return rows.setdefault((day_of[trace], engine[trace]), Row())

    for trace in kept:
        row_of(trace).turns += 1
    if not include_probe:
        for trace in probe_traces:
            first = by_trace[trace][0]
            key = (
                first.at.astimezone(timezone.utc).date(),
                _turn_engine(c.engine for c in by_trace[trace]),
            )
            rows.setdefault(key, Row()).probe_turns += 1

    thinking: dict[str, set[str]] = {t: set() for t in kept}
    for event in events:
        if event.trace_id not in kept:
            continue
        row = row_of(event.trace_id)
        if event.event_type == "tool_call_completed":
            row.tool_calls += 1
            if (
                event.success is False
                and event.executed is False
                and event.error_code in BROKEN_ARGUMENT_CODES
            ):
                row.broken_args += 1
        elif event.event_type == "broken_tool_call_reply":
            row.broken_reply += 1
        elif event.event_type == "tool_call_invalid_parameters_filtered":
            row.params_filtered += 1
        elif event.event_type == "primary_generation_hit_bound":
            row.hit_bound += 1
            thinking[event.trace_id].add("hit_bound")

    reply_of = {r.trace_id: r for r in replies if r.trace_id in kept and r.outcome == "completed"}
    for trace, reply in reply_of.items():
        row = row_of(trace)
        row.replies += 1
        last = kept[trace][-1]
        if last.tool_calls == 0 and (last.reasoning_chars or 0) > 0:
            reasoning = last.reasoning_chars or 0
            length = len(reply.text.strip())
            if length == 0:
                row.ended_empty += 1
                thinking[trace].add("empty")
            elif 0 <= reasoning - length <= REPLY_IS_TRACE_TOLERANCE:
                row.ended_trace += 1
                thinking[trace].add("trace")
    for trace, reasons in thinking.items():
        if reasons:
            row_of(trace).ended_thinking += 1

    seen_chats: set[str] = set(chats_seen_before)
    for call in sorted((c for cs in kept.values() for c in cs), key=lambda c: c.at):
        later = call.session_id in seen_chats
        seen_chats.add(call.session_id)
        if not later:
            continue
        row = rows.setdefault(
            (call.at.astimezone(timezone.utc).date(), engine[call.trace_id]), Row()
        )
        row.later_calls += 1
        if call.cache_read_tokens is None:
            row.later_no_cache += 1
        if (call.input_tokens or 0) - (call.cache_read_tokens or 0) > LONG_NEW_READ_TOKENS:
            row.long_new_reads += 1

    earlier_planning: dict[str, set[str]] = {}
    for reply in sorted(reply_of.values(), key=lambda r: r.at):
        sentences = planning_sentences(reply.text)
        row = row_of(reply.trace_id)
        counts = Counter(sentences)
        if any(n > 1 for n in counts.values()):
            row.repeat_in_reply += 1
        prior = earlier_planning.setdefault(reply.session_id, set())
        if prior.intersection(counts):
            row.repeat_across += 1
        prior.update(counts)
    return rows


def summarise(
    rows: Mapping[tuple[date, str], Row], trial_start: date | None
) -> dict[tuple[str, str], Row]:
    """Add the day rows into one row for each period and engine.

    Args:
        rows: The result of :func:`build_rows`.
        trial_start: First day of the trial. ``None`` gives one period named ``window``.

    Returns:
        A row for each ``(period, engine)``. The period is ``baseline``, ``trial`` or ``window``.
    """
    out: dict[tuple[str, str], Row] = {}
    for (day, engine), row in rows.items():
        period = (
            "window" if trial_start is None else ("trial" if day >= trial_start else "baseline")
        )
        out.setdefault((period, engine), Row()).add(row)
    return out


def _rate(part: int, whole: int) -> str:
    return "n/a" if whole == 0 else f"{100 * part / whole:.1f}%"


_COLUMNS: Final = (
    ("turns", "turns"),
    ("probe_turns", "probe_out"),
    ("tool_calls", "tool_calls"),
    ("broken_args", "bad_args"),
    ("broken_reply", "bad_reply"),
    ("params_filtered", "filtered"),
    ("ended_thinking", "ended_thinking"),
    ("later_calls", "later_calls"),
    ("long_new_reads", "long_reads"),
    ("later_no_cache", "no_cache"),
    ("replies", "replies"),
    ("repeat_in_reply", "repeat_in"),
    ("repeat_across", "repeat_across"),
)


def render_table(
    rows: Mapping[tuple[date, str], Row], summary: Mapping[tuple[str, str], Row]
) -> str:
    """Render the day rows and the summary rows as text. It holds numbers only.

    Args:
        rows: The day rows.
        summary: The period rows.

    Returns:
        The table, with one line for each row.
    """
    header = ["group", "engine", *(label for _, label in _COLUMNS), "broken_rate", "long_rate"]
    lines = [" | ".join(header)]

    def line(group: str, engine: str, row: Row) -> str:
        cells = [group, engine, *(str(getattr(row, name)) for name, _ in _COLUMNS)]
        cells.append(_rate(row.broken_args + row.broken_reply, row.tool_calls + row.broken_reply))
        cells.append(_rate(row.long_new_reads, row.later_calls))
        return " | ".join(cells)

    for (day, engine), row in sorted(rows.items()):
        lines.append(line(day.isoformat(), engine, row))
    for (period, engine), row in sorted(summary.items()):
        lines.append(line(period.upper(), engine, row))
    return "\n".join(lines)


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _int(doc: Mapping[str, Any], key: str) -> int | None:
    value = doc.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(doc: Mapping[str, Any], key: str) -> str | None:
    value = doc.get(key)
    return value if isinstance(value, str) and value else None


def _bool(doc: Mapping[str, Any], key: str) -> bool | None:
    value = doc.get(key)
    return value if isinstance(value, bool) else None


def _hex(trace_id: str) -> str | None:
    try:
        return uuid.UUID(trace_id).hex
    except ValueError:
        return None


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class EsReader:
    """Searches Elasticsearch as ``seshat_tools_ro`` and checks that it read every hit."""

    def __init__(self, http: aiohttp.ClientSession, es_url: str, redact: Redactor) -> None:
        """Create the reader.

        Args:
            http: A session that carries the Authorization header.
            es_url: Elasticsearch base URL.
            redact: Redactor that holds the password.
        """
        self._http = http
        self._url = es_url.rstrip("/")
        self._redact = redact
        self.searches = 0

    async def _search(self, index: str, body: Doc) -> Doc:
        self.searches += 1
        try:
            async with self._http.post(
                f"{self._url}/{index}/_search",
                json=body,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as resp:
                text = await resp.text()
                if resp.status != 200:
                    # Redact the whole body first. A secret that straddles the cut would leak.
                    raise ReportReadError(
                        f"Elasticsearch {index}: HTTP {resp.status}: {self._redact(text)[:200]}"
                    )
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise ReportReadError(self._redact(f"{type(exc).__name__}: {exc}")) from exc
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise ReportReadError(f"Elasticsearch {index}: the answer is not JSON") from exc
        return parsed if isinstance(parsed, dict) else {}

    async def window(
        self,
        index: str,
        time_field: str,
        start: datetime,
        end: datetime,
        filters: Sequence[Doc],
        source: Sequence[str],
    ) -> list[Doc]:
        """Read every document in ``[start, end)``. Split the window until a page holds it all.

        Args:
            index: Index pattern.
            time_field: The date field of the index.
            start: Window start (inclusive).
            end: Window end (exclusive).
            filters: Extra ``filter`` clauses.
            source: Fields to return.

        Returns:
            The ``_source`` of each hit.

        Raises:
            ReportReadError: A read failed, or a window of one minute holds more than a page.
        """
        body: Doc = {
            "size": _PAGE,
            "track_total_hits": True,
            "_source": list(source),
            "sort": [{time_field: "asc"}],
            "query": {
                "bool": {
                    "filter": [
                        {"range": {time_field: {"gte": _iso(start), "lt": _iso(end)}}},
                        *filters,
                    ]
                }
            },
        }
        hits = (await self._search(index, body)).get("hits", {})
        total = hits.get("total", {}).get("value", 0)
        docs = [h.get("_source", {}) for h in hits.get("hits", [])]
        if total <= len(docs):
            return docs
        if end - start <= _MIN_SPLIT:
            raise ReportReadError(f"{index}: more than {_PAGE} documents in one minute")
        middle = start + (end - start) / 2
        return [
            *await self.window(index, time_field, start, middle, filters, source),
            *await self.window(index, time_field, middle, end, filters, source),
        ]

    async def chats_before(self, sessions: Sequence[str], before: datetime) -> frozenset[str]:
        """Find the chats that had a local primary call before ``before``.

        Args:
            sessions: ``session_id`` values to look up.
            before: The window start.

        Returns:
            The subset of ``sessions`` with an earlier call.
        """
        found: set[str] = set()
        for offset in range(0, len(sessions), 1000):
            chunk = list(sessions[offset : offset + 1000])
            body: Doc = {
                "size": 0,
                "query": {
                    "bool": {
                        "filter": [
                            {"range": {"@timestamp": {"lt": _iso(before)}}},
                            {"term": {"event_type": "model_call_completed"}},
                            {"term": {"provider": "slm_local"}},
                            {"term": {"role": "primary"}},
                            {"terms": {"session_id": chunk}},
                        ]
                    }
                },
                "aggs": {"s": {"terms": {"field": "session_id", "size": len(chunk)}}},
            }
            aggs = (await self._search(_LOG_INDEX, body)).get("aggregations", {})
            found.update(str(b["key"]) for b in aggs.get("s", {}).get("buckets", []))
        return frozenset(found)


_CALL_FIELDS: Final = (
    "@timestamp",
    "trace_id",
    "session_id",
    "tool_calls",
    "reasoning_content_chars",
    "input_tokens",
    "cache_read_tokens",
    "system_fingerprint",
    "inference_server",
    "probe_turn",
)


def parse_call(doc: Mapping[str, Any]) -> LocalCall | None:
    """Parse one ``model_call_completed`` document.

    Args:
        doc: The ``_source`` of the hit.

    Returns:
        The call, or ``None`` when the trace id, the session id or the time is missing.
    """
    trace = _hex(_str(doc, "trace_id") or "")
    session = _str(doc, "session_id")
    at = _when(_str(doc, "@timestamp"))
    if not (trace and session and at):
        return None
    return LocalCall(
        at=at,
        trace_id=trace,
        session_id=session,
        tool_calls=_int(doc, "tool_calls"),
        reasoning_chars=_int(doc, "reasoning_content_chars"),
        input_tokens=_int(doc, "input_tokens"),
        cache_read_tokens=_int(doc, "cache_read_tokens"),
        engine=engine_of(_str(doc, "system_fingerprint"), _str(doc, "inference_server")),
        probe=bool(doc.get("probe_turn")),
    )


async def collect(
    reader: EsReader, since: date, until: date
) -> tuple[list[LocalCall], list[ToolEvent], list[Reply], frozenset[str]]:
    """Read the calls, the tool events and the captures of the days ``since`` to ``until``.

    Args:
        reader: The Elasticsearch reader.
        since: First day (UTC), inclusive.
        until: Last day (UTC), inclusive.

    Returns:
        The calls, the events, the captures and the chats with an earlier call.

    Raises:
        ReportReadError: A read failed.
    """
    start, end = _day_start(since), _day_start(until + timedelta(days=1))
    log_filters: Sequence[Doc] = [
        {"term": {"event_type": "model_call_completed"}},
        {"term": {"provider": "slm_local"}},
        {"term": {"role": "primary"}},
    ]
    call_docs = await reader.window(_LOG_INDEX, "@timestamp", start, end, log_filters, _CALL_FIELDS)
    calls = [c for c in (parse_call(d) for d in call_docs) if c]
    event_docs = await reader.window(
        _LOG_INDEX,
        "@timestamp",
        start,
        end,
        [{"terms": {"event_type": list(_TOOL_EVENTS)}}],
        ("trace_id", "event_type", "success", "executed", "error_code"),
    )
    events = [
        ToolEvent(
            trace_id=t,
            event_type=str(d["event_type"]),
            success=_bool(d, "success"),
            executed=_bool(d, "executed"),
            error_code=_str(d, "error_code"),
        )
        for d in event_docs
        if (t := _hex(_str(d, "trace_id") or "")) and _str(d, "event_type")
    ]
    reply_docs = await reader.window(
        _CAPTURE_INDEX,
        "timestamp",
        start,
        end,
        [],
        ("trace_id", "session_id", "timestamp", "outcome", "assistant_response"),
    )
    replies = [
        Reply(
            trace_id=t,
            session_id=_str(d, "session_id") or "",
            at=at,
            outcome=_str(d, "outcome"),
            text=_str(d, "assistant_response") or "",
        )
        for d in reply_docs
        if (t := _hex(_str(d, "trace_id") or "")) and (at := _when(_str(d, "timestamp")))
    ]
    sessions = sorted({c.session_id for c in calls})
    return calls, events, replies, await reader.chats_before(sessions, start)


def read_password(stream: TextIO) -> str:
    """Read the Elasticsearch password from the first line of ``stream``.

    Args:
        stream: Usually ``sys.stdin``.

    Returns:
        The password.

    Raises:
        ReportInputError: The first line is empty.
    """
    line = stream.readline().rstrip("\r\n")
    if not line.strip():
        raise ReportInputError("stdin must hold the Elasticsearch password on its first line")
    return line


def _parse_day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{text!r} is not a date (YYYY-MM-DD)") from exc


async def run(
    *,
    password: str,
    es_url: str,
    since: date,
    until: date,
    trial_start: date | None,
    include_probe: bool,
) -> tuple[dict[tuple[date, str], Row], dict[tuple[str, str], Row]]:
    """Read the logs and compute the rows and the summary.

    Args:
        password: Password of ``seshat_tools_ro``.
        es_url: Elasticsearch base URL.
        since: First day (UTC), inclusive.
        until: Last day (UTC), inclusive.
        trial_start: First day of the trial, or ``None``.
        include_probe: Keep probe turns.

    Returns:
        The day rows and the summary rows.

    Raises:
        ReportReadError: A read failed.
    """
    auth = aiohttp.encode_basic_auth(ES_USER, password)
    redact = Redactor((password,))
    async with aiohttp.ClientSession(headers={"Authorization": auth}) as http:
        calls, events, replies, earlier = await collect(
            EsReader(http, es_url, redact), since, until
        )
    rows = build_rows(
        calls, events, replies, chats_seen_before=earlier, include_probe=include_probe
    )
    return rows, summarise(rows, trial_start)


def main(argv: Sequence[str] | None = None, *, stdin: TextIO | None = None) -> int:
    """Run the CLI.

    Args:
        argv: Arguments without the program name. ``None`` reads ``sys.argv``.
        stdin: Stream of the password. ``None`` reads ``sys.stdin``.

    Returns:
        0 when the report was read in full, 1 when a read failed, 2 for bad input.
    """
    parser = argparse.ArgumentParser(
        prog="local-trial-report", description="Local-model trial report (FRE-1971)."
    )
    parser.add_argument("--days", type=int, default=14, help="Days back from --until (default 14).")
    parser.add_argument("--since", type=_parse_day, help="First day, UTC. Overrides --days.")
    parser.add_argument("--until", type=_parse_day, help="Last day, UTC (default: today).")
    parser.add_argument("--trial-start", type=_parse_day, help="First day of the trial.")
    parser.add_argument("--include-probe", action="store_true", help="Keep probe turns.")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of the table.")
    parser.add_argument("--es-url", default="http://127.0.0.1:9200")
    args = parser.parse_args(argv)
    until: date = args.until or datetime.now(timezone.utc).date()
    since: date = args.since or until - timedelta(days=max(args.days, 1) - 1)
    if since > until:
        print("local-trial-report: --since is after --until", file=sys.stderr)
        return 2
    try:
        password = read_password(stdin or sys.stdin)
    except ReportInputError as exc:
        print(f"local-trial-report: {exc}", file=sys.stderr)
        return 2
    try:
        rows, summary = asyncio.run(
            run(
                password=password,
                es_url=args.es_url,
                since=since,
                until=until,
                trial_start=args.trial_start,
                include_probe=args.include_probe,
            )
        )
    except ReportReadError as exc:
        print(f"local-trial-report: {exc}", file=sys.stderr)
        return 1
    if args.json:
        document = {
            "since": since.isoformat(),
            "until": until.isoformat(),
            "days": [
                {"day": d.isoformat(), "engine": e, **asdict(r)}
                for (d, e), r in sorted(rows.items())
            ],
            "summary": [
                {"period": p, "engine": e, **asdict(r)} for (p, e), r in sorted(summary.items())
            ],
        }
        print(json.dumps(document, indent=2, sort_keys=True))
    else:
        print(f"window {since.isoformat()} to {until.isoformat()} (UTC days)")
        print(render_table(rows, summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
