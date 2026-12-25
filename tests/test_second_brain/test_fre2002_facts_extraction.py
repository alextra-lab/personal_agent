"""FRE-2002: the list ``facts`` in the extraction instruction and its normalizer.

The instruction text is the text that the study of FRE-1986 (stage 3) measured. The switch
``memory_facts_enabled`` is off by default, and then the prompt is byte for byte what it was.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, patch

import orjson
import pytest

from personal_agent.config import get_settings
from personal_agent.second_brain import entity_extraction as ex
from personal_agent.second_brain.entity_extraction import (
    MAX_FACTS_PER_TURN,
    _build_extraction_prompt,
    _default_extraction_result,
    extract_entities_and_relationships,
    prompt_material_for_hash,
)

_TURN_TS = datetime(2026, 7, 1, 14, 30, 0, tzinfo=timezone.utc)

# The prompt of ``origin/main`` (before FRE-2002) for ``("Hello {x} there", "Answer {y} here")``.
_OLD_PROMPT_SHA256 = "222ae236857baf7bf677c515054f90529f62810cd46d1a2bf8f5b5ce17883e9a"
_OLD_HASH_MATERIAL_SHA256 = "f84d95d760d65832f2a8bbcd199a92a159b1323c4be4247648a320a5bd2d8938"
# The measured instruction text, with the line ``stated_by`` (stage3/prompts.py of the study).
_FACTS_INSTRUCTION_SHA256 = "9d858191250192bd338cb3276eebeb7b11830cff7ba495d6f2e57c0c01d1673c"


def _switch(monkeypatch: pytest.MonkeyPatch, value: bool) -> None:
    monkeypatch.setattr(get_settings(), "memory_facts_enabled", value, raising=False)


class TestPromptWithTheSwitchOff:
    def test_the_prompt_is_byte_for_byte_the_old_prompt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, False)
        prompt = _build_extraction_prompt("Hello {x} there", "Answer {y} here")
        assert hashlib.sha256(prompt.encode()).hexdigest() == _OLD_PROMPT_SHA256
        assert "FACTS — what this conversation STATES" not in prompt

    def test_the_hash_material_is_the_old_hash_material(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, False)
        material = prompt_material_for_hash()
        assert hashlib.sha256(material.encode()).hexdigest() == _OLD_HASH_MATERIAL_SHA256
        assert material == ex._EXTRACTION_SYSTEM_PROMPT + ex._EXTRACTION_PROMPT_TEMPLATE

    def test_the_default_switch_is_off(self) -> None:
        from personal_agent.config.settings import AppConfig

        assert AppConfig.model_fields["memory_facts_enabled"].default is False


class TestPromptWithTheSwitchOn:
    def test_the_two_blocks_sit_where_the_study_put_them(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, False)
        off = _build_extraction_prompt("u", "a")
        _switch(monkeypatch, True)
        on = _build_extraction_prompt("u", "a")
        # The instruction goes before the line about provenance, the form before "stances".
        instruction_at = on.index("FACTS — what this conversation STATES")
        assert instruction_at < on.index("Do NOT put any provenance, timestamp, id")
        assert on.index('  "facts": [') < on.index('  "stances": [\n    {')
        assert on.index('  "relationships": [') < on.index('  "facts": [')
        # Remove the two blocks again: what is left is the old prompt, to the byte.
        assert on.replace(ex._FACTS_INSTRUCTION, "").replace(ex._FACTS_JSON_FORM, "") == off

    def test_the_instruction_is_the_measured_text(self) -> None:
        digest = hashlib.sha256(ex._FACTS_INSTRUCTION.encode()).hexdigest()
        assert digest == _FACTS_INSTRUCTION_SHA256

    def test_the_form_has_the_three_fields_with_single_braces(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, True)
        prompt = _build_extraction_prompt("my {braces} stay", "reply {too}")
        assert (
            '{"content": "One self-contained declarative sentence", "about": ["Entity Name 1"], '
            '"stated_by": "user|assistant"}' in prompt
        )
        assert "my {braces} stay" in prompt

    def test_the_hash_material_changes_with_the_switch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, False)
        off = prompt_material_for_hash()
        _switch(monkeypatch, True)
        assert prompt_material_for_hash() != off
        assert "FACTS — what this conversation STATES" in prompt_material_for_hash()

    def test_a_reworded_template_fails_loudly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _switch(monkeypatch, True)
        monkeypatch.setattr(
            ex,
            "_EXTRACTION_PROMPT_TEMPLATE",
            ex._EXTRACTION_PROMPT_TEMPLATE.replace("Do NOT put any provenance", "No provenance"),
        )
        with pytest.raises(RuntimeError, match="anchor"):
            _build_extraction_prompt("u", "a")


async def _run(model_json: dict[str, Any], user: str, assistant: str) -> dict[str, Any]:
    """Run the extractor on the local model path with the model call mocked."""
    with (
        patch("personal_agent.second_brain.entity_extraction.load_model_config") as cfg,
        patch(
            "personal_agent.second_brain.entity_extraction.resolve_role_model_key",
            return_value="primary",
        ),
        patch("personal_agent.llm_client.factory.get_llm_client_for_key") as factory,
    ):
        cfg.return_value.models = {}  # no model definition: the local model path
        client = factory.return_value
        client.respond = AsyncMock(
            return_value={
                "content": orjson.dumps(model_json).decode(),
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        )
        result = await extract_entities_and_relationships(
            user,
            assistant,
            trace_id="trace-fre2002",
            session_id="session-fre2002",
            turn_timestamp=_TURN_TS,
        )
        self_kwargs = client.respond.call_args.kwargs
        result["_max_tokens"] = self_kwargs["max_tokens"]
        return result


_USER = "I paid 480 euros for the Kestrel pump on 3 March and I want a receipt."
_ASSISTANT = "The Kestrel pump needs a 12 millimetre hose. I suggest the Harbour shop in town."
_MODEL = {
    "summary": "A pump purchase.",
    "entities": [],
    "relationships": [],
    "stances": [],
    "claims": [],
    "facts": [
        {
            "content": "The user paid 480 euros for the Kestrel pump on 3 March.",
            "about": ["Kestrel pump"],
            "stated_by": "user",
        },
        {
            "content": "The Kestrel pump needs a 12 millimetre hose.",
            "about": ["Kestrel pump", "Kestrel pump", " "],
            "stated_by": "assistant",
        },
    ],
}


@pytest.mark.asyncio
class TestNormalizer:
    async def test_the_switch_off_ignores_what_the_model_wrote(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, False)
        result = await _run(_MODEL, _USER, _ASSISTANT)
        assert result["facts"] == []

    async def test_a_fact_of_the_assistant_is_kept_and_says_who_said_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, True)
        result = await _run(_MODEL, _USER, _ASSISTANT)
        by_text = {f["content"]: f for f in result["facts"]}
        hose = by_text["The Kestrel pump needs a 12 millimetre hose."]
        assert hose["stated_by"] == "assistant"
        assert hose["about"] == ["Kestrel pump"]  # no repeat, no empty name
        paid = by_text["The user paid 480 euros for the Kestrel pump on 3 March."]
        assert paid["stated_by"] == "user"
        assert paid["asserted_by"] == "user"  # derived in Python from the words of the user
        assert paid["provenance"]["observed_at"] == _TURN_TS.isoformat()
        assert paid["provenance"]["session_id"] == "session-fre2002"

    async def test_the_label_user_never_raises_trust_by_itself(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A model that labels a fact ``user`` that only the assistant text grounds."""
        _switch(monkeypatch, True)
        model = {
            **_MODEL,
            "facts": [
                {
                    "content": "The Harbour shop in town sells the Kestrel hose.",
                    "about": ["Harbour shop"],
                    "stated_by": "user",
                }
            ],
        }
        result = await _run(model, _USER, _ASSISTANT)
        (fact,) = result["facts"]
        assert fact["stated_by"] == "user"  # shown as the model said it, as measured
        assert fact["asserted_by"] == "agent"  # the words of the user do not ground it

    async def test_a_missing_or_unknown_label_falls_back_to_the_derived_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, True)
        model = {
            **_MODEL,
            "facts": [
                {"content": "The user paid 480 euros for the Kestrel pump on 3 March."},
                {"content": "The Kestrel pump needs a 12 millimetre hose.", "stated_by": "both"},
            ],
        }
        result = await _run(model, _USER, _ASSISTANT)
        labels = {f["content"]: f["stated_by"] for f in result["facts"]}
        assert labels["The user paid 480 euros for the Kestrel pump on 3 March."] == "user"
        assert labels["The Kestrel pump needs a 12 millimetre hose."] == "assistant"

    async def test_a_shape_that_is_not_understood_gives_no_fact(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, True)
        for bad in ("a string", {"content": "x"}, 7, [None, 3, {"about": ["x"]}, {"content": " "}]):
            result = await _run({**_MODEL, "facts": bad}, _USER, _ASSISTANT)
            assert result["facts"] == []

    async def test_a_text_that_repeats_is_stored_once_and_the_count_is_capped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _switch(monkeypatch, True)
        many = [{"content": f"Fact number {i}.", "stated_by": "user"} for i in range(30)]
        many.append({"content": "FACT NUMBER 0.", "stated_by": "user"})
        result = await _run({**_MODEL, "facts": many}, _USER, _ASSISTANT)
        assert len(result["facts"]) == MAX_FACTS_PER_TURN
        assert [f["content"] for f in result["facts"]][:2] == ["Fact number 0.", "Fact number 1."]

    async def test_the_local_model_path_works_with_the_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The local model returns the JSON, and the call allows at least 7,000 output tokens."""
        _switch(monkeypatch, True)
        result = await _run(_MODEL, _USER, _ASSISTANT)
        assert len(result["facts"]) == 2
        assert result["_max_tokens"] >= 7_000


def test_the_fallback_result_holds_an_empty_list() -> None:
    assert _default_extraction_result("hello")["facts"] == []
