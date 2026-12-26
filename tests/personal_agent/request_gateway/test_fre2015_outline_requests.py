"""FRE-2015: the sentences of the owner about the outline stay with the primary (Stage 4 and 5).

A worker never sees the ``outline`` skill. If one of these sentences went to HYBRID or DECOMPOSE, the
tool would never be called.
"""

import pytest

from personal_agent.governance.models import Mode
from personal_agent.request_gateway.decomposition import assess_decomposition
from personal_agent.request_gateway.intent import classify_intent
from personal_agent.request_gateway.types import DecompositionStrategy, GovernanceContext, TaskType

SENTENCES = [
    "I want to build an outline with you of what I want to cover about the pyramids.",
    "Build an outline with me.",
    "Let's make an outline for my study of Roman history: sources, politics, army, daily life.",
    "Add this item to the outline: the workers.",
    "In the talk, I might ask: what have we covered in the outline?",
    "What have we covered in the outline?",
    "Mark 2 as covered in the outline.",
    "Move item 3 to the top of the outline.",
    "Remove the outline.",
    "Please add 'the workers' to the outline, then mark item 2 as covered, and show me the outline.",
]


@pytest.mark.parametrize("sentence", SENTENCES)
def test_a_sentence_about_the_outline_is_a_plain_talk_turn_and_stays_single(sentence: str) -> None:
    intent = classify_intent(sentence)
    assert intent.task_type == TaskType.CONVERSATIONAL, intent
    result = assess_decomposition(
        intent,
        GovernanceContext(mode=Mode.NORMAL, expansion_permitted=True, expansion_budget=3),
    )
    assert result.strategy == DecompositionStrategy.SINGLE


def test_a_request_to_plan_is_still_a_planning_request() -> None:
    assert classify_intent("Outline the implementation steps").task_type == TaskType.PLANNING
    assert classify_intent("Plan the migration of the database").task_type == TaskType.PLANNING
