"""A fake model server for the tests and for a dry run of the tools (FRE-1990).

It models the prompt cache of a hybrid model on llama.cpp, as the project notes describe it:

* A new prompt that extends the live state of the session reuses the whole state.
* Any other prompt restores the last checkpoint at or before the common prefix. A checkpoint
  sits at the start of the last user message and a few tokens before the end of the prompt.
* With no such checkpoint the whole prompt is read again.
* The chat template drops the reasoning of the assistant messages that come before the last user
  message, unless ``preserve_thinking`` is true.

This is a MODEL of the server, built from a hypothesis. It checks that the tools build the
requests that they should, and that they read the numbers right. It is no evidence about the
real server. A token is three characters here. A real tokenizer gives other counts.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from scripts.eval.fre1990.stream import RequestStats

_CHARS_PER_TOKEN = 3
_CHECKPOINT_BEFORE_END_TOKENS = 4
#: Seconds to read one token of prompt, as a model of the real speed (about 1,100 tokens/s).
_PREFILL_S_PER_TOKEN = 1 / 1100


def render_prompt(body: dict[str, Any]) -> tuple[str, int]:
    """Render a wire body the way the chat template does, in a simple form.

    Args:
        body: The request body.

    Returns:
        The prompt text, and the character offset of the start of the last user message.
    """
    messages = body["messages"]
    preserve = bool((body.get("chat_template_kwargs") or {}).get("preserve_thinking"))
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    parts = ["<tools>" + json.dumps(body.get("tools"), sort_keys=True) + "</tools>"]
    last_user_offset = 0
    for index, message in enumerate(messages):
        if index == last_user:
            last_user_offset = sum(len(p) for p in parts)
        text = f"<{message.get('role')}>"
        reasoning = message.get("reasoning_content")
        if message.get("role") == "assistant" and reasoning and (preserve or index > last_user):
            text += f"<think>{reasoning}</think>"
        text += str(message.get("content") or "")
        if message.get("tool_calls"):
            text += json.dumps(message["tool_calls"], sort_keys=True)
        if message.get("tool_call_id"):
            text += f"<id {message['tool_call_id']}>"
        parts.append(text + "</>")
    parts.append("<assistant><think>")
    return "".join(parts), last_user_offset


@dataclass
class _Slot:
    live: str = ""
    checkpoints: list[int] = field(default_factory=list)


@dataclass
class FakeModel:
    """A sender that answers from the cache model above.

    Attributes:
        calls: Each request, as ``(session id, body, stats)``.
    """

    calls: list[tuple[str, dict[str, Any], RequestStats]] = field(default_factory=list)
    _slots: dict[str, _Slot] = field(default_factory=dict)

    def __call__(self, body: dict[str, Any], session_id: str) -> RequestStats:
        """Answer one request from the cache model.

        Args:
            body: The wire body.
            session_id: The session of the run.

        Returns:
            The measured request.
        """
        prompt, last_user_offset = render_prompt(body)
        slot = self._slots.setdefault(session_id, _Slot())
        common = 0
        for left, right in zip(slot.live, prompt, strict=False):
            if left != right:
                break
            common += 1
        if slot.live and common == len(slot.live):
            cached_chars = common
        else:
            usable = [c for c in slot.checkpoints if c <= common]
            cached_chars = max(usable, default=0)
        prompt_tokens = len(prompt) // _CHARS_PER_TOKEN
        cached_tokens = min(prompt_tokens, cached_chars // _CHARS_PER_TOKEN)
        uncached = prompt_tokens - cached_tokens
        prefill_s = uncached * _PREFILL_S_PER_TOKEN
        slot.live = prompt + "x"
        slot.checkpoints = [
            last_user_offset,
            max(0, len(prompt) - _CHECKPOINT_BEFORE_END_TOKENS * _CHARS_PER_TOKEN),
        ]
        stats = RequestStats(
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=1,
            ttft_s=prefill_s + 0.05,
            ttft_content_s=None,
            total_s=prefill_s + 0.1,
            prefill_ms=prefill_s * 1000,
            content="",
            reasoning="x",
            finish_reason="length",
        )
        self.calls.append((session_id, body, stats))
        return stats


class FakeStage1:
    """A stand-in for ``stage1.py`` in a dry run: the same two functions, no model.

    ``ask`` answers right when the history holds a tool result, so the dry run shows that the
    tool passes the history on.
    """

    @staticmethod
    def index(messages: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
        """Index the tool results of a conversation, as ``stage1.index`` does.

        Args:
            messages: The stored messages.

        Returns:
            The call id mapped to the call text and the result.
        """
        names = {
            c["id"]: c["function"]["name"] + " " + c["function"]["arguments"]
            for m in messages
            for c in (m.get("tool_calls") or [])
        }
        return {
            m["tool_call_id"]: (names.get(m["tool_call_id"], ""), m["content"])
            for m in messages
            if m["role"] == "tool"
        }

    @staticmethod
    def ask(
        context: list[dict[str, Any]],
        question: dict[str, Any],
        index: dict[str, tuple[str, str]],
        can_open: bool,
    ) -> dict[str, Any]:
        """Answer one question with no model.

        Args:
            context: The messages before the question.
            question: The question record.
            index: The result index.
            can_open: Unused.

        Returns:
            A record with the keys that ``stage1.ask`` returns.
        """
        del index, can_open
        has_result = any(m.get("role") == "tool" for m in context)
        return {
            "id": question["id"],
            "kind": question["kind"],
            "answer": "fake answer",
            "right": has_result,
            "accept": has_result,
            "reject": False,
            "says_unknown": False,
            "opened": [],
            "calls": [{"in": 0, "cached": 0, "out": 0, "s": 0.0, "ttfb": 0.0, "finish": "stop"}],
            "s": 0.0,
        }


async def fake_version_writer(prompt: str) -> Any:
    """Stand in for the model that writes a short version (FRE-1993), with no model.

    It keeps the first words of the result in the instruction. A test and a dry run use it to
    drive the real work list, size rules and marks. The text carries no meaning about the real
    model.

    Args:
        prompt: The instruction of the writer.

    Returns:
        A reply that the rule of acceptance takes: short, and not cut.
    """
    from personal_agent.orchestrator.result_versions import VersionReply

    body = prompt.partition("<result id=")[2].partition(">\n")[2].partition("\n</result>")[0]
    return VersionReply(" ".join(body.split()[:60]), "stop", 80)
