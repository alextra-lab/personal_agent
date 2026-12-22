"""Tests for the failure-path fields of a reflection (ADR-0056 §D6).

Tests verify:
1. The failure excerpt and ``had_errors`` are inputs of the prompt
2. ``failure_path_fix_what`` and ``failure_path_fix_location`` are outputs of the schema
"""

from __future__ import annotations

from personal_agent.captains_log.reflection_output import (
    ReflectionInputs,
    ReflectionOutput,
    reflection_tool,
    render_reflection_prompt,
)

_INPUTS = ReflectionInputs(
    **{
        "user_message": "u",
        "steps_count": 1,
        "final_state": "COMPLETED",
        "reply_length": 5,
        "telemetry_summary": "t",
        "metrics_summary": "m",
        "failure_excerpt": '{"error_summary": "boom"}',
        "had_errors": True,
        "prompt_manifest": "p",
    }
)


def test_reflection_has_failure_excerpt_input() -> None:
    """The prompt carries failure_excerpt as an input."""
    prompt = render_reflection_prompt(_INPUTS)

    assert "[failure_excerpt]" in prompt
    assert '{"error_summary": "boom"}' in prompt


def test_reflection_has_had_errors_input() -> None:
    """The prompt carries had_errors as an input."""
    assert "[had_errors]" in render_reflection_prompt(_INPUTS)


def test_reflection_has_failure_path_fix_what_output() -> None:
    """The schema has failure_path_fix_what as an output field."""
    properties = reflection_tool()["function"]["parameters"]["properties"]

    assert "failure_path_fix_what" in properties
    assert "failure_path_fix_what" in ReflectionOutput.model_fields


def test_reflection_has_failure_path_fix_location_output() -> None:
    """The schema has failure_path_fix_location as an output field."""
    properties = reflection_tool()["function"]["parameters"]["properties"]

    assert "failure_path_fix_location" in properties
