"""Tests for the reflection producer tagging ProposalSource.REFLECTION (ADR-0105 D1).

Since FRE-1938 there is one producer: the model's answer goes through ``_entry_from_output``.
"""

import asyncio

from personal_agent.captains_log import reflection
from personal_agent.captains_log.models import ProposalSource
from tests._helpers.reflection_call import reflection_response, stub_reflection

_PROPOSAL = {
    "proposed_change_what": "Do the thing",
    "proposed_change_why": "It helps",
    "proposed_change_how": "Like this",
    "proposed_change_category": "reliability",
    "proposed_change_scope": "llm_client",
}


def _generate(user_message: str = "hi", **answer: str) -> tuple[object, object]:
    async def _run() -> tuple[object, object]:
        with stub_reflection(response=reflection_response(**answer)) as client:
            entry = await reflection.generate_reflection_entry(
                user_message=user_message,
                trace_id="trace-1",
                steps_count=1,
                final_state="COMPLETED",
                reply_length=5,
                eval_mode=True,
            )
        return entry, client

    return asyncio.run(_run())


class TestReflectionTagsReflectionSource:
    """The proposal of a reflection carries source=REFLECTION."""

    def test_tags_reflection_source(self) -> None:
        entry, _ = _generate(**_PROPOSAL)

        assert entry.proposed_change is not None  # type: ignore[attr-defined]
        assert entry.proposed_change.source == ProposalSource.REFLECTION  # type: ignore[attr-defined]


class TestReflectionMarksLongUserMessage:
    """ADR-0125 D5: the model input is marked, not silently clipped, past the cap."""

    def test_long_user_message_sent_to_the_model_is_marked(self) -> None:
        long_message = "considering the tradeoffs between options " * 20  # > 400 chars

        _, client = _generate(user_message=long_message)

        prompt = client.respond.await_args.kwargs["messages"][0]["content"]  # type: ignore[attr-defined]
        assert long_message not in prompt
        assert "...[truncated" in prompt


class TestReflectionDoesNotTakeTraceIdAsAnInput:
    """FRE-1003 / ADR-0125 audit: trace_id is a random hex string that can only
    consume tokens and invite confabulation — it must not reach the model.
    """

    def test_trace_id_is_not_in_the_prompt(self) -> None:
        _, client = _generate()

        prompt = client.respond.await_args.kwargs["messages"][0]["content"]  # type: ignore[attr-defined]
        assert "trace_id" not in prompt
        assert "trace-1" not in prompt
