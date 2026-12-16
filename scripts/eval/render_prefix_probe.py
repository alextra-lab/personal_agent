"""Offline render of a chat template: how much of the cached prefix does a mid-turn note keep?

FRE-1524 and FRE-1865. The Qwen chat templates, with ``preserve_thinking`` off, drop the
reasoning of every assistant message that comes before the last ``user`` message. A note sent as
a ``user`` message after the tool results therefore changes the rendered prefix, and the backend
prefills the whole turn again. The same note on the last tool result keeps the prefix.

The probe renders the history before the note and after it, and prints the share of the
earlier text that the later text keeps. It calls no model and no server. It reads the chat
template from the path in the first argument::

    uv run python -m scripts.eval.render_prefix_probe path/to/chat_template.jinja

Two tails are rendered. ``tool result`` is the tail after a finished tool round (the budget
warning, the broken-call note and the cut-call note). ``pending calls`` is the tail at the tool
limit: the limit fires after the model wrote its calls and before they run, so the last message
is an assistant message with unanswered calls.
"""

from __future__ import annotations

import argparse
import copy
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import jinja2
from jinja2 import nodes
from jinja2.ext import Extension
from jinja2.parser import Parser

Message = dict[str, Any]

LIMIT_NOTE = (
    "You have reached the tool call limit. Do NOT call any more tools. Using only the tool "
    "results already in this conversation, synthesize a complete, helpful answer to the "
    "user's original request."
)
BROKEN_NOTE = (
    "Your last reply held only a tool call written as text, so it did not run. "
    "Answer in plain text, or make a real tool call."
)
CUT_NOTE = (
    "Your last tool call was cut at the output limit, so it did not run. "
    "Split the work into smaller calls."
)
NOT_RUN = "web_search did NOT run: the tool call limit for this turn was reached before it started."


class _GenerationTag(Extension):
    """Pass-through for the ``{% generation %}`` tag of the Hugging Face templates."""

    tags = {"generation"}

    def parse(self, parser: Parser) -> nodes.Node:
        """Parse the tag and keep its body.

        Args:
            parser: The Jinja parser, positioned on the tag.

        Returns:
            A call block that renders the body unchanged.
        """
        lineno = next(parser.stream).lineno
        body = parser.parse_statements(("name:endgeneration",), drop_needle=True)
        return nodes.CallBlock(self.call_method("_pass", []), [], [], body).set_lineno(lineno)

    def _pass(self, caller: Any) -> str:
        return str(caller())


def render(template: str, messages: Sequence[Message], *, generation_prompt: bool) -> str:
    """Render a message list with a chat template, with ``preserve_thinking`` off.

    Args:
        template: The template source.
        messages: The history.
        generation_prompt: Whether to add the generation prompt, as a request does.

    Returns:
        The rendered prompt.

    Raises:
        ValueError: The template rejects the message list.
    """
    env = jinja2.Environment(extensions=[_GenerationTag])

    def raise_exception(message: str) -> None:
        raise ValueError(message)

    env.globals["raise_exception"] = raise_exception
    return env.from_string(template).render(
        messages=copy.deepcopy(list(messages)),
        add_generation_prompt=generation_prompt,
        preserve_thinking=False,
        enable_thinking=True,
        reasoning_effort="high",
    )


def _assistant(n: int) -> Message:
    return {
        "role": "assistant",
        "content": "",
        "reasoning_content": f"I should look up item {n} carefully. " * 8,
        "tool_calls": [
            {
                "id": f"t{n}",
                "type": "function",
                "function": {"name": "web_search", "arguments": {"query": f"q{n}"}},
            }
        ],
    }


def _tool(n: int, text: str) -> Message:
    return {"role": "tool", "tool_call_id": f"t{n}", "name": "web_search", "content": text}


def _on_last(messages: Sequence[Message], note: str) -> list[Message]:
    last = messages[-1]
    return [*messages[:-1], {**last, "content": f"{last['content']}\n\n{note}"}]


def _shared(before: str, after: str) -> float:
    n = min(len(before), len(after))
    i = 0
    while i < n and before[i] == after[i]:
        i += 1
    return i / len(before)


def scenarios() -> dict[str, tuple[list[Message], bool, dict[str, list[Message]]]]:
    """Build the histories and the variants to compare.

    Returns:
        For each tail: the history that the backend cached, whether that cache ended with a
        generation prompt, and the variants of the next request by name.
    """
    head: list[Message] = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Compare two sorting algorithms and report their costs."},
    ]
    rounds: list[Message] = []
    for n in (1, 2, 3):
        rounds += [_assistant(n), _tool(n, f"Result {n}: " + "data " * 40)]
    after_round = head + rounds
    pending = head + rounds + [_assistant(4)]
    user = "user message after the history (old)"
    on_result = "note on the last tool result (new)"
    variants_result: dict[str, list[Message]] = {}
    for label, note in (
        ("forced-synthesis", LIMIT_NOTE),
        ("broken-call", BROKEN_NOTE),
        ("cut-call", CUT_NOTE),
    ):
        variants_result[f"{label}: {user}"] = [*after_round, {"role": "user", "content": note}]
        variants_result[f"{label}: {on_result}"] = _on_last(after_round, note)
    variants_pending = {
        f"forced-synthesis: {user}": [*pending, {"role": "user", "content": LIMIT_NOTE}],
        "forced-synthesis: pending calls answered, note on the last answer (new)": [
            *pending,
            _tool(4, f"{NOT_RUN}\n\n{LIMIT_NOTE}"),
        ],
    }
    return {
        "tail is a tool result": (after_round, True, variants_result),
        "tail is an assistant message with pending calls": (pending, False, variants_pending),
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Print the share of the cached prefix that each variant keeps.

    Args:
        argv: Command-line arguments. Defaults to ``sys.argv``.

    Returns:
        The exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("template", type=Path, help="path to the chat template (a jinja file)")
    args = parser.parse_args(argv)
    template = args.template.read_text(encoding="utf-8")
    lines: list[str] = []
    for tail, (cached_messages, generation_prompt, variants) in scenarios().items():
        cached = render(template, cached_messages, generation_prompt=generation_prompt)
        lines.append(f"{tail}: cached prefix {len(cached)} characters")
        for name, messages in variants.items():
            try:
                after = render(template, messages, generation_prompt=True)
            except ValueError as error:
                lines.append(f"  {name}: the template rejects it ({error})")
                continue
            lines.append(f"  {name}: kept {_shared(cached, after):.0%}")
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
