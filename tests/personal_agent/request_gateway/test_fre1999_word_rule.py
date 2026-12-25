"""FRE-1999 -- the word rule knows a few more names for a page, and a plain question stays plain.

The late card at the build is the safety net. This rule only makes the early card more likely
for a request in the owner's own words. A message that names no page, or that asks a question,
carries no ``artifact_build_intent``.
"""

from __future__ import annotations

import pytest

from personal_agent.request_gateway.intent import classify_intent


@pytest.mark.parametrize(
    "message",
    [
        "Make me an itinerary for the trip",
        "Create a handbook for the new team",
        "Write me a guide to the neighbourhood",
        "Put together a page for the family",
        "Generate a document with the schedule",
    ],
)
def test_a_request_with_a_new_name_for_a_page_carries_the_signal(message: str) -> None:
    """The owner's own names for a page reach the early card."""
    assert "artifact_build_intent" in classify_intent(message).signals


@pytest.mark.parametrize(
    "message",
    [
        "What is a good itinerary for three days?",
        "Is this document correct?",
        "Can you explain how a handbook is written?",
        "Write me a short poem about autumn",
        "I wrote a guide yesterday, what do you think?",
        "What should I put together for dinner?",
    ],
)
def test_a_normal_question_carries_no_signal(message: str) -> None:
    """A question, a poem or a remark about a past guide shows no card."""
    assert "artifact_build_intent" not in classify_intent(message).signals
