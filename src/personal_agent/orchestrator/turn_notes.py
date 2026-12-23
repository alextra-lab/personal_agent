"""Notes: the texts the model writes before a tool call (FRE-1953).

Before a tool call the model often writes a sentence or two to the owner. Until FRE-1953 the
turn took that text back, and only the final answer was stored. A note is now part of the
conversation: the live view keeps it, the turn stores it, and the model reads it in later
turns.

Two pure functions live here:

* :func:`clean_note_text` filters the text of a reply that carries tool calls, so that a note
  holds no ``<think>`` content and no tool-call markup.
* :func:`history_with_turn_notes` renders the stored notes into the history form that the
  model reads.

**The history form.** A stored assistant message that has notes becomes one assistant message
whose content is the notes and the answer, in order, joined by a blank line (the form the
duplicate-role merge of the request builder uses). One stored row stays one history message, so
the history window and every counter stay as they were. The form is a pure function of the
stored message. It does not depend on the turns around it, on the window or on the time. So the
bytes of an earlier turn are the same in every later request, and the local prompt cache keeps
its prefix.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

#: Joins the notes and the answer. The same separator as the duplicate-role merge of the request
#: builder (``merge_content``), so a history that was merged elsewhere reads the same.
NOTE_SEPARATOR = "\n\n"

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
_THINK_TAIL = re.compile(r"<think>.*\Z", re.DOTALL)
_TOOL_CALL_BLOCK = re.compile(r"<tool_call>.*?</tool_call>", re.DOTALL)
_TOOL_CALL_TAIL = re.compile(r"<tool_call>.*\Z", re.DOTALL)
_TOOL_REQUEST_BLOCK = re.compile(
    r"\[TOOL_REQUEST\].*?\[(?:END_TOOL_REQUEST|END_TOOL_RESULT)\]", re.DOTALL
)
_TOOL_REQUEST_TAIL = re.compile(r"\[TOOL_REQUEST\].*\Z", re.DOTALL)
_CONTROL_TOKEN = re.compile(r"<\|[^|>]+\|>")


def clean_note_text(content: str) -> str:
    """Return the part of a reply that may stand as a note.

    The reply carries tool calls. A local model can write a call as text inside the content, and
    some models write their reasoning in ``<think>`` blocks. Neither is a note. An unclosed
    block takes the rest of the text with it.

    Args:
        content: The content of the reply, as the turn holds it.

    Returns:
        The text without reasoning blocks, tool-call markup and control tokens, stripped.
        An empty string when nothing is left.
    """
    text = _THINK_BLOCK.sub("", content)
    text = _THINK_TAIL.sub("", text)
    text = _TOOL_CALL_BLOCK.sub("", text)
    text = _TOOL_CALL_TAIL.sub("", text)
    text = _TOOL_REQUEST_BLOCK.sub("", text)
    text = _TOOL_REQUEST_TAIL.sub("", text)
    text = _CONTROL_TOKEN.sub("", text)
    return text.strip()


def _stored_note_texts(message: dict[str, Any]) -> list[str]:
    """Read the note texts of a stored message, in order. Malformed entries are skipped."""
    raw = message.get("notes")
    if not isinstance(raw, list):
        return []
    texts: list[str] = []
    for entry in raw:
        text = entry.get("text") if isinstance(entry, dict) else None
        if isinstance(text, str) and text.strip():
            texts.append(text.strip())
    return texts


def history_with_turn_notes(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Render the stored notes of each assistant message into its content.

    Args:
        messages: The stored history. Not changed.

    Returns:
        A new list. An assistant message with notes becomes a copy whose ``content`` is the notes
        and the answer joined by :data:`NOTE_SEPARATOR` (a blank part is left out), and whose
        ``notes`` key is gone, so a second pass changes nothing. Every other message is the same
        object as before. A message whose content is not a string is left as it is.
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") != "assistant" or "notes" not in message:
            out.append(message)
            continue
        rendered = {key: value for key, value in message.items() if key != "notes"}
        content = message.get("content", "")
        texts = _stored_note_texts(message)
        if isinstance(content, str) and texts:
            parts = [*texts, content.strip()] if content.strip() else texts
            rendered["content"] = NOTE_SEPARATOR.join(parts)
        out.append(rendered)
    return out
