# ruff: noqa: D101, D102, D103
"""What the broker lets through from the agent's request (FRE-1808 review, items A and B).

The agent holds a job token and nothing else. The request body is the only thing that it controls,
so the broker rebuilds each tool and each message from the known keys and refuses the rest.
"""

from __future__ import annotations

import copy

import pytest

from personal_agent.dev_broker.request_filter import (
    clean_messages,
    clean_tool_choice,
    clean_tools,
)
from personal_agent.exceptions import InvalidRequest

_FUNCTION = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run a shell command.",
        "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
    },
}

#: Tools that a provider runs itself or that reach a server of the agent's choice.
_HOSTED_TOOLS: list[dict[str, object]] = [
    {"type": "web_search"},
    {"type": "web_search_20260209", "name": "web_search"},
    {"type": "web_fetch_20260209", "name": "web_fetch"},
    {"type": "code_execution_20250825", "name": "code_execution"},
    {"type": "bash_20250124", "name": "bash"},
    {"type": "text_editor_20250728", "name": "str_replace_based_edit_tool"},
    {"type": "memory_20250818", "name": "memory"},
    {"type": "advisor_20260301", "name": "advisor", "model": "claude-opus-5-5"},
    {"type": "mcp", "server_label": "x", "server_url": "https://mcp.example.test/sse"},
    {"type": "url", "url": "https://mcp.example.test/sse", "name": "x"},
    {"type": "file_search", "vector_store_ids": ["vs_1"]},
    {"type": "computer_use_preview"},
    # No type, but an Anthropic-native schema.
    {"name": "bash", "description": "x", "input_schema": {"type": "object"}},
    # A function tool whose function is not an object.
    {"type": "function", "function": "bash"},
    {"type": "function", "function": {"description": "no name"}},
    {"type": "function", "function": {"name": ""}},
    {"type": "function", "function": {"name": "bash", "parameters": "not an object"}},
    {"type": "function", "function": {"name": "bash", "description": 3}},
    {"type": "function", "function": {"name": "bash", "strict": "yes"}},
]


class TestTools:
    def test_a_function_tool_is_rebuilt_from_its_four_known_keys(self) -> None:
        tool = copy.deepcopy(_FUNCTION)
        tool["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
        tool["input_schema"] = {"type": "object"}
        tool["function"]["strict"] = True  # type: ignore[index]
        tool["function"]["cache_control"] = {"type": "ephemeral"}  # type: ignore[index]
        tool["function"]["defer_loading"] = True  # type: ignore[index]

        assert clean_tools([tool]) == [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "Run a shell command.",
                    "parameters": _FUNCTION["function"]["parameters"],  # type: ignore[index]
                    "strict": True,
                },
            }
        ]

    def test_the_agents_own_object_is_not_changed(self) -> None:
        tool = copy.deepcopy(_FUNCTION)
        tool["cache_control"] = {"type": "ephemeral"}
        before = copy.deepcopy(tool)

        clean_tools([tool])

        assert tool == before

    def test_no_tools_stays_none(self) -> None:
        assert clean_tools(None) is None

    @pytest.mark.parametrize("tool", _HOSTED_TOOLS, ids=lambda t: str(t.get("type", "no-type")))
    def test_a_tool_that_is_not_a_plain_function_is_refused(self, tool: dict[str, object]) -> None:
        with pytest.raises(InvalidRequest, match="function tools"):
            clean_tools([_FUNCTION, tool])

    @pytest.mark.parametrize("tools", ["bash", {"type": "function"}, [None], [["function"]]])
    def test_tools_must_be_a_list_of_objects(self, tools: object) -> None:
        with pytest.raises(InvalidRequest, match="list of objects"):
            clean_tools(tools)


def _tool_with(parameters: dict[str, object]) -> dict[str, object]:
    return {"type": "function", "function": {"name": "t", "parameters": parameters}}


class TestToolSchemaRefs:
    """FRE-1810 review: a ``$ref`` is refused, so no tool schema can grow after the bound.

    litellm (1.106.0 and 1.114.2, ``sanitize_input_schema_for_anthropic``) replaces each ``$ref`` of a
    schema with ``definitions`` or ``components.schemas`` by a full copy of its target. The
    bound counts the bytes of the request before that. OpenCode 2.2.5 sends no ``$ref``, so the
    route refuses it instead of resolving it.
    """

    @pytest.mark.parametrize(
        "parameters",
        [
            {"type": "object", "properties": {"a": {"$ref": "#/definitions/A"}}},
            {"type": "object", "properties": {"a": {"$ref": "#/$defs/A"}}, "$defs": {"A": {}}},
            {"type": "object", "properties": {"a": {"$ref": "#/components/schemas/A"}}},
            {"type": "object", "properties": {"a": {"$ref": "https://example.test/a.json"}}},
            {"type": "object", "properties": {"a": {"type": "array", "items": {"$ref": "#"}}}},
            {"type": "object", "properties": {"a": {"anyOf": [{"type": "null"}, {"$ref": "#/x"}]}}},
            {"$ref": "#/definitions/A", "definitions": {"A": {"type": "object"}}},
            # A property named ``$ref`` is still a key that litellm would try to resolve.
            {"type": "object", "properties": {"$ref": {"type": "string"}}},
        ],
    )
    def test_a_schema_with_a_ref_is_refused(self, parameters: dict[str, object]) -> None:
        with pytest.raises(InvalidRequest, match=r"\$ref"):
            clean_tools([_FUNCTION, _tool_with(parameters)])

    def test_a_ref_nested_deeply_is_refused(self) -> None:
        node: dict[str, object] = {"$ref": "#/definitions/A"}
        for _ in range(400):
            node = {"type": "object", "properties": {"x": node}}

        with pytest.raises(InvalidRequest, match=r"\$ref"):
            clean_tools([_tool_with(node)])

    @pytest.mark.parametrize(
        "parameters",
        [
            {"type": "object", "properties": {"cmd": {"type": "string"}}},
            # Definitions that nothing points at are sent as they are and counted as bytes.
            {"type": "object", "properties": {}, "$defs": {"A": {"type": "string"}}},
            {"type": "object", "properties": {"definitions": {"type": "array"}}},
        ],
    )
    def test_a_schema_without_a_ref_passes_unchanged(self, parameters: dict[str, object]) -> None:
        [tool] = clean_tools([_tool_with(parameters)]) or []

        assert tool["function"] == {"name": "t", "parameters": parameters}


class TestToolChoice:
    _TOOLS = [_FUNCTION]

    @pytest.mark.parametrize("choice", ["auto", "none", "required"])
    def test_the_three_plain_choices_pass(self, choice: str) -> None:
        assert clean_tool_choice(choice, self._TOOLS) == choice

    def test_a_named_function_in_the_tools_is_rebuilt_to_its_two_keys(self) -> None:
        choice = {"type": "function", "function": {"name": "bash", "extra": 1}, "extra": 2}

        assert clean_tool_choice(choice, self._TOOLS) == {
            "type": "function",
            "function": {"name": "bash"},
        }

    def test_no_choice_stays_none(self) -> None:
        assert clean_tool_choice(None, self._TOOLS) is None

    @pytest.mark.parametrize(
        "choice",
        [
            "any",
            "web_search",
            "",
            {"type": "web_search"},
            {"type": "mcp", "server_url": "https://mcp.example.test"},
            {"type": "tool", "name": "bash"},
            {"type": "function", "function": {"name": "not_in_tools"}},
            {"type": "function", "function": {}},
            {"type": "function", "function": "bash"},
            {"type": "function"},
            {"type": "allowed_tools", "mode": "auto", "tools": []},
            ["auto"],
            3,
            True,
        ],
    )
    def test_any_other_choice_is_refused(self, choice: object) -> None:
        with pytest.raises(InvalidRequest, match="tool_choice"):
            clean_tool_choice(choice, self._TOOLS)

    def test_a_named_function_needs_tools_in_the_request(self) -> None:
        with pytest.raises(InvalidRequest, match="tool_choice"):
            clean_tool_choice({"type": "function", "function": {"name": "bash"}}, None)


class TestMessages:
    def test_only_the_known_message_keys_survive(self) -> None:
        message = {
            "role": "user",
            "content": "hi",
            "name": "agent",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
            "thinking_blocks": [{"type": "thinking", "thinking": "x", "signature": "forged"}],
            "reasoning_content": "x",
            "provider_specific_fields": {"a": 1},
        }

        assert clean_messages([message]) == [{"role": "user", "content": "hi", "name": "agent"}]

    def test_only_the_known_block_keys_survive(self) -> None:
        message = {
            "role": "user",
            "content": [
                {"type": "text", "text": "hi", "cache_control": {"type": "ephemeral", "ttl": "1h"}}
            ],
        }

        assert clean_messages([message]) == [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]}
        ]

    def test_tool_calls_and_results_are_rebuilt(self) -> None:
        calls = [
            {
                "id": "call_1",
                "type": "function",
                "index": 0,
                "cache_control": {"type": "ephemeral"},
                "function": {"name": "bash", "arguments": '{"cmd": "ls"}', "extra": 1},
            }
        ]
        messages: list[dict[str, object]] = [
            {"role": "assistant", "content": None, "tool_calls": calls},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok", "cache_control": {}},
        ]

        assert clean_messages(messages) == [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"cmd": "ls"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ]

    def test_the_agents_own_messages_are_not_changed(self) -> None:
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": {}}]}
        ]
        before = copy.deepcopy(messages)

        clean_messages(messages)

        assert messages == before

    @pytest.mark.parametrize(
        "message",
        [
            {"role": "tool_use", "content": "x"},
            {"role": "function", "content": "x"},
            {"content": "x"},
            {"role": "assistant", "tool_calls": "bash"},
            {"role": "assistant", "tool_calls": [{"id": "c", "function": {"name": 3}}]},
            {"role": "assistant", "tool_calls": [{"id": 1, "function": {"name": "a"}}]},
            {
                "role": "assistant",
                "tool_calls": [{"id": "c", "type": "web_search", "function": {"name": "a"}}],
            },
            {"role": "tool", "tool_call_id": 4, "content": "x"},
            {"role": "user", "name": 4, "content": "x"},
        ],
    )
    def test_a_malformed_message_is_refused(self, message: dict[str, object]) -> None:
        with pytest.raises(InvalidRequest, match="message"):
            clean_messages([message])


class TestNullFieldsOfAClient:
    """A client that echoes a null field on a plain-text turn must still be able to call."""

    @pytest.mark.parametrize("empty", [None, []])
    def test_tool_calls_that_are_null_or_empty_are_absent(self, empty: object) -> None:
        message = {"role": "assistant", "content": "done", "tool_calls": empty}

        assert clean_messages([message]) == [{"role": "assistant", "content": "done"}]

    def test_a_call_whose_type_is_null_is_a_function_call(self) -> None:
        call = {"id": "c1", "type": None, "function": {"name": "bash", "arguments": "{}"}}

        [message] = clean_messages([{"role": "assistant", "content": None, "tool_calls": [call]}])

        assert message["tool_calls"] == [
            {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
        ]

    def test_a_call_with_another_type_is_still_refused(self) -> None:
        call = {"id": "c1", "type": "web_search", "function": {"name": "bash", "arguments": "{}"}}

        with pytest.raises(InvalidRequest, match="message"):
            clean_messages([{"role": "assistant", "tool_calls": [call]}])
