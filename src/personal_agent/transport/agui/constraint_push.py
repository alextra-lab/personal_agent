"""The owner push line of a constraint card (FRE-1998 part C).

A constraint card (the model question, the tool call limit, the cost of an attachment) is a
question that the owner can miss. Its push has "Open" only, and its line comes from the fixed table
here. The line never holds the card's context, the options, an argument or any text of the
conversation: it is one sentence per constraint, the time that is left and the session link.
"""

from __future__ import annotations

from personal_agent.config import settings

#: One plain sentence for each constraint (the names of ``ConstraintName``). A test fails when a
#: name is missing, so a new constraint cannot go out with no line. The default of the card builds
#: or applies when nobody answers, and the sentence says what the card asks, not what it holds.
CONSTRAINT_PUSH_SENTENCES: dict[str, str] = {
    "artifact_builder": "Seshat asks which model should build your page.",
    "tool_iteration_limit": "Seshat reached its tool call limit and asks if it may go on.",
    "context_compression": "Seshat asks if it may shorten the conversation.",
    "attachment_cost": "Seshat asks if a cloud model, which costs money, may read your attachment.",
    "sub_agent_fanout_incomplete": "Some helper tasks did not finish. Seshat asks how to go on.",
    "spend_threshold": "Seshat reached its review point for this turn and asks if it may go on.",
}

#: The line for a constraint that the table does not know. It names nothing.
_GENERIC_SENTENCE = "Seshat has a question for you."


def constraint_push_message(constraint: str, session_id: str, seconds_left: float) -> str:
    """Build the one-line push for a pending constraint card.

    Args:
        constraint: The constraint name. A name that is not in the table gets a generic line, and
            the name is not in the push.
        session_id: The session of the card.
        seconds_left: The time that the card stays open after the push goes.

    Returns:
        The sentence, the time that is left and the session link.
    """
    sentence = CONSTRAINT_PUSH_SENTENCES.get(constraint, _GENERIC_SENTENCE)
    seconds = max(1, round(seconds_left))
    window = f"{seconds // 60} minutes" if seconds >= 120 and seconds % 60 == 0 else f"{seconds} s"
    link = f"{settings.pwa_public_origin.rstrip('/')}/c/{session_id}"
    return f"{sentence} The card stays open for {window}. {link}"
