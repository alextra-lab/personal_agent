"""Sonnet's thinking blocks between the calls of a tool loop (ADR-0159 D5.13; FRE-1808 review).

With adaptive thinking on, Anthropic needs the signed thinking blocks of the last assistant turn
back on the next call of a tool loop. The OpenAI-compatible route between the agent and the broker
has nowhere to carry them, so the broker keeps them. It stores the blocks of each response that has
tool calls, under the job and each tool call id, and puts them back before the matching assistant
turn of the next request. A block carries a signature that only Anthropic can make. The agent's
own ``thinking_blocks`` never reach the provider (:mod:`personal_agent.dev_broker.request_filter`).

If a block is missing (the broker restarted, or the entry left the bounded store), the call goes
out with thinking off, because Anthropic refuses a tool turn without its thinking when thinking is
on. A response that had no thinking is stored as empty, so it needs none back.
"""

from __future__ import annotations

import copy
from collections import OrderedDict
from collections.abc import Mapping, Sequence

from personal_agent.llm_client.types import LLMResponse

#: The most tool calls that the store keeps. A response holds at most 8192 output tokens, so its
#: thinking is about 32 KB at most: the store stays under about 32 MB.
DEFAULT_MAX_ENTRIES = 1024

_Blocks = tuple[dict[str, object], ...]
#: What the store keeps for a response that was made with thinking off: the loop stays off.
_OFF: _Blocks | None = None


def _blocks_of(response: LLMResponse) -> _Blocks:
    """Return the thinking blocks of a normalized response, from litellm's own message dump."""
    raw = response.get("raw")
    choices = raw.get("choices") if isinstance(raw, Mapping) else None
    message = choices[0].get("message") if isinstance(choices, list) and choices else None
    blocks = message.get("thinking_blocks") if isinstance(message, Mapping) else None
    if not isinstance(blocks, list):
        return ()
    return tuple(copy.deepcopy(dict(b)) for b in blocks if isinstance(b, Mapping))


class ThinkingStore:
    """A bounded, in-memory store of thinking blocks, keyed by job and tool call id."""

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        """Initialise an empty store.

        Args:
            max_entries: The most entries to keep. The oldest entry unread is dropped first.
        """
        self._max_entries = max_entries
        self._entries: OrderedDict[tuple[str, str], _Blocks | None] = OrderedDict()

    def __len__(self) -> int:
        """Return the number of stored tool call ids."""
        return len(self._entries)

    def remember(
        self, job_key: str, response: LLMResponse, *, thinking_was_off: bool = False
    ) -> None:
        """Store the thinking blocks of a response that has tool calls.

        Args:
            job_key: Names the job (the hash of its token).
            response: The normalized response.
            thinking_was_off: The call went out with thinking off. Its tool turn has no thinking
                block and never will, so the rest of the loop stays off too.
        """
        calls = response.get("tool_calls") or []
        if not calls:
            return
        blocks = _OFF if thinking_was_off else _blocks_of(response)
        for call in calls:
            self._entries[(job_key, str(call["id"]))] = blocks
            self._entries.move_to_end((job_key, str(call["id"])))
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def _find(self, job_key: str, message: Mapping[str, object]) -> _Blocks | None:
        """Return the stored blocks of an assistant turn, or ``None`` when it needs thinking off."""
        calls = message.get("tool_calls")
        for call in calls if isinstance(calls, list) else []:
            key = (job_key, str(call.get("id")))
            if key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
        return None

    def prepare(
        self, job_key: str, messages: Sequence[Mapping[str, object]]
    ) -> tuple[list[dict[str, object]], bool]:
        """Put stored blocks back into the assistant turns of a request.

        The last tool loop is the assistant turns after the last user message. If one of them has
        no stored entry, thinking must be off for the call, and no block is sent at all, because
        Anthropic refuses a thinking block when thinking is off.

        Args:
            job_key: Names the job.
            messages: The request's messages after :func:`clean_messages`.

        Returns:
            ``(messages, thinking_off)``. The messages are copies.
        """
        # A user text that directly follows tool messages is merged by litellm into the same
        # Anthropic user turn as their tool_results, so the assistant tool turn before it is still
        # part of the current loop. Only another kind of user message starts a new one.
        last_user = max(
            (
                i
                for i, m in enumerate(messages)
                if m.get("role") == "user" and (i == 0 or messages[i - 1].get("role") != "tool")
            ),
            default=-1,
        )
        prepared: list[dict[str, object]] = []
        thinking_off = False
        for index, message in enumerate(messages):
            turn = dict(message)
            if message.get("role") == "assistant" and message.get("tool_calls"):
                blocks = self._find(job_key, message)
                if blocks is None:
                    thinking_off = thinking_off or index > last_user
                elif blocks:
                    turn["thinking_blocks"] = [copy.deepcopy(dict(b)) for b in blocks]
            prepared.append(turn)
        if thinking_off:
            for turn in prepared:
                turn.pop("thinking_blocks", None)
        return prepared, thinking_off
