"""The writer of the short version of a large tool result (FRE-1993).

When a tool result is large, the local model writes one short version of it, one time, with the
question of that turn in view. When the history limit evicts the result, the version takes the
place of the one line (:func:`~personal_agent.orchestrator.session_history.render_evicted`).

This module holds what the service and the replay of the study share: the instruction, the
rule that decides whether an answer is stored, and the loop over the pending results. It calls no
model and no database. The caller passes both as functions.

The instruction is the form ``K`` of the study of FRE-1986, word for word, with the limit of 450
words (function ``short`` of ``stage1o.py`` in the study). The reply is plain text. The
writer has no tools, and the version stays in a tool message (ADR-0140 T2).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import structlog

from personal_agent.orchestrator.session_history import (
    PendingResult,
    StoredExchange,
    accepted_version,
    load_history,
    pending_results,
)

log = structlog.get_logger(__name__)

#: The limit that the instruction names.
MAX_WORDS = 450
#: The hard limit of the reply. A reply that stops here is cut, and it is not stored.
MAX_OUTPUT_TOKENS = 2_000
#: The writer starts only when the history is above this share of the limit.
HISTORY_SHARE = 0.5
#: The tool call in the instruction is shortened to this many characters, and so is a long
#: question: the prompt must stay small for a call that writes a note.
_LABEL_CHARS = 500
_QUESTION_CHARS = 4_000

#: Form ``K`` of the study, word for word.
FORM_K = (
    "Keep exact values as they are written: numbers with units, prices, dates, times, names, "
    "versions, limits, paths, conditions and exceptions. First what the question needs, then the "
    "other facts in order of importance. Use compact lines like `item: value`."
)


@dataclass(frozen=True)
class VersionReply:
    """What one call of the writer model returned.

    Attributes:
        text: The reply.
        finish_reason: Why the generation stopped (``stop``, ``length``). ``None`` when unknown.
        completion_tokens: The tokens of the reply.
    """

    text: str
    finish_reason: str | None
    completion_tokens: int


@dataclass(frozen=True)
class WriteReport:
    """The outcome of one run of the writer.

    Attributes:
        stored: Versions that were stored.
        rejected: Replies that were not stored (cut, empty, not shorter, refused by the filter).
        refused: Versions that the guard of the table refused (the result was marked meanwhile).
        failed: True when a call raised, and the run stopped.
    """

    stored: int = 0
    rejected: int = 0
    refused: int = 0
    failed: bool = False


def plan_versions(
    rows: Sequence[Mapping[str, Any]], exchanges: Sequence[StoredExchange], *, limit_tokens: int
) -> list[PendingResult]:
    """List the results that the writer should write now.

    The writer starts only when the history, as the next turn loads it, is above ``HISTORY_SHARE``
    of the limit. The work is the whole results of the turns that the history still holds, oldest
    first. The service and the replay of the study both call this, so they use one rule.

    Args:
        rows: The stored user and answer rows of the session.
        exchanges: The stored exchanges of the session, oldest first.
        limit_tokens: The history limit.

    Returns:
        The pending results, or an empty list when the history is small.
    """
    loaded = load_history([dict(row) for row in rows], exchanges, limit_tokens=limit_tokens)
    if loaded.estimated_tokens <= limit_tokens * HISTORY_SHARE:
        return []
    return pending_results(rows, exchanges, skip_traces=loaded.dropped_traces)


def version_prompt(item: PendingResult) -> str:
    """Build the instruction for one result.

    Args:
        item: The pending result.

    Returns:
        The user message of the call: the question of the turn, the call, the result and the form.
    """
    label = f"{item.name} {item.arguments_json}"[:_LABEL_CHARS]
    return (
        f"A user asked an assistant:\n<question>\n{item.question[:_QUESTION_CHARS]}\n</question>\n\n"
        f"The assistant called `{label}` and got this result:\n"
        f'<result id="{item.result_id}">\n{item.text}\n</result>\n\n'
        "Write the short version that replaces this result in the conversation. "
        "The user can ask about any detail later. "
        f"{FORM_K}\n\n"
        "No introduction, no opinion, nothing that is not in the result. "
        f"At most {MAX_WORDS} words."
    )


def accept_reply(reply: VersionReply, item: PendingResult) -> str | None:
    """Decide whether a reply is stored.

    A reply that stopped at the output limit, an empty reply, a reply that is not shorter than its
    original and a reply that the secret filter refuses are not stored. The one line stays.

    Args:
        reply: The reply of the model.
        item: The result that it describes.

    Returns:
        The text to store, or ``None``.
    """
    if reply.finish_reason == "length" or reply.completion_tokens >= MAX_OUTPUT_TOKENS:
        return None
    return accepted_version(reply.text, original_tokens=item.tokens)


async def write_versions(
    pending: Sequence[PendingResult],
    *,
    call: Callable[[str], Awaitable[VersionReply]],
    store: Callable[[PendingResult, str], Awaitable[bool]],
) -> WriteReport:
    """Write the versions of the pending results, one call at a time, oldest first.

    A cancellation passes through: the call that runs stops, and nothing is stored for it. A call
    that raises ends the run (the server is likely down), and the next run lists the work again.
    A reply that is not stored does not end the run.

    Args:
        pending: The results, oldest first.
        call: Sends the instruction to the model and returns its reply.
        store: Stores one version. Returns False when the guard of the table refuses it.

    Returns:
        The counts.
    """
    stored = rejected = refused = 0
    for item in pending:
        try:
            reply = await call(version_prompt(item))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed call ends the run, never the turn
            log.warning(
                "short_version_call_failed",
                trace_id=item.trace_id,
                error_type=type(exc).__name__,
            )
            return WriteReport(stored, rejected, refused, failed=True)
        version = accept_reply(reply, item)
        if version is None:
            rejected += 1
            log.info(
                "short_version_not_stored",
                trace_id=item.trace_id,
                finish_reason=reply.finish_reason,
                output_tokens=reply.completion_tokens,
            )
            continue
        if await store(item, version):
            stored += 1
        else:
            refused += 1
    return WriteReport(stored, rejected, refused)
