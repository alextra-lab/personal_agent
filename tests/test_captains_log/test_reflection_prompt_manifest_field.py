"""Tests verifying prompt_manifest is wired into the reflection pipeline (FRE-409).

Pre-merge ACs:
  - The reflection prompt gains a prompt_manifest input, with its guidance text.
  - generate_reflection_entry builds and passes a non-empty manifest when
    the trace has an identity-bearing model_call_completed event.
"""

from __future__ import annotations

from typing import Any

import pytest

from personal_agent.captains_log.reflection import generate_reflection_entry
from personal_agent.captains_log.reflection_output import ReflectionInputs
from tests._helpers.reflection_call import stub_reflection


class TestReflectionPromptField:
    """prompt_manifest must be an input of the reflection prompt."""

    def test_prompt_declares_prompt_manifest_input_field(self) -> None:
        fields = ReflectionInputs.model_fields

        assert "prompt_manifest" in fields
        assert "component_id" in str(fields["prompt_manifest"].description), (
            "the guidance on naming the component_id must reach the model"
        )


class TestGenerateReflectionEntryBuildsManifest:
    """generate_reflection_entry builds a manifest from trace events and threads it."""

    @pytest.mark.asyncio
    async def test_non_empty_manifest_when_trace_has_identity_event(self) -> None:
        """When the trace-events fetch returns an identity event, manifest is non-empty."""
        identity_event: dict[str, Any] = {
            "event_type": "model_call_completed",
            "prompt_callsite": "orchestrator.primary",
            "prompt_component_ids": ["tool_awareness", "skill_index"],
            "prompt_static_prefix_hash": "aabbccddeeff0011",
            "prompt_dynamic_hash": "0011223344556677",
        }

        with stub_reflection(events=[identity_event]) as client:
            await generate_reflection_entry(
                user_message="hi",
                trace_id="trace-test",
                steps_count=1,
                final_state="COMPLETED",
                reply_length=5,
                eval_mode=True,
            )

        prompt = client.respond.await_args.kwargs["messages"][0]["content"]
        assert "Prompt manifest: unavailable" not in prompt, (
            "Expected a non-unavailable manifest when identity event is present"
        )
        assert "tool_awareness" in prompt
        assert "aabbccddeeff0011" in prompt
