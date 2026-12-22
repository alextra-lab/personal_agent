"""What the broker lets through from the agent's request (ADR-0159 D5; FRE-1808 review).

The agent holds a job token and controls the request body. litellm forwards many things that a body
can ask for and that the broker's worst-case price does not cover: provider-hosted tools (web
search and fetch, code execution, an advisor tool with a model of the caller's choice, a remote MCP
server), a forced tool choice that names one of them, and cache markers with a long lifetime. Each
function here rebuilds a part of the request from a short list of known keys. What it does not know,
it drops or refuses, and a refusal is a 400 with a fixed message before any provider request.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from personal_agent.exceptions import InvalidRequest

_ROLES = frozenset({"system", "developer", "user", "assistant", "tool"})
_PLAIN_CHOICES = frozenset({"auto", "none", "required"})
_MAX_NAME = 128


def _name(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= _MAX_NAME:
        return value
    return None


def _has_ref(schema: object) -> bool:
    """Return whether any object in a JSON schema has a ``$ref`` key (a walk with no recursion)."""
    pending: list[object] = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, Mapping):
            if "$ref" in node:
                return True
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return False


def clean_tools(tools: object) -> list[dict[str, object]] | None:
    """Rebuild the request's tools as plain function tools.

    A tool passes only when its ``type`` is ``function``. The result holds ``function.name``,
    ``function.description``, ``function.parameters`` and ``function.strict`` and nothing else, so
    a marker, a hosted-tool field or an Anthropic-native ``input_schema`` cannot ride along.

    A schema with a ``$ref`` is refused (FRE-1810 review). litellm 1.106.0 and 1.114.2 replace each
    ``$ref`` of an Anthropic tool schema that has ``definitions`` or ``components.schemas`` by a full
    copy of its target (``sanitize_input_schema_for_anthropic``). FRE-1937 measured 35 refs to a 2 KB
    definition on 1.114.2: 3.9 KB in, 90 KB out. A root ``$defs`` is left as it is. The prompt bound counts the request
    before that, so the schema would leave larger than the bound. OpenCode 2.2.5 and 2.6.6 send no ``$ref`` (FRE-1934).

    Args:
        tools: The ``tools`` value of the request body.

    Returns:
        The rebuilt tools, or ``None`` when the request has none.

    Raises:
        InvalidRequest: ``tools`` is not a list of objects, a tool is not a plain function tool,
            or a schema has a ``$ref``.
    """
    if tools is None:
        return None
    if not isinstance(tools, list) or not all(isinstance(t, Mapping) for t in tools):
        raise InvalidRequest("tools must be a list of objects")
    rebuilt: list[dict[str, object]] = []
    for tool in tools:
        function = tool.get("function")
        if tool.get("type") != "function" or not isinstance(function, Mapping):
            raise InvalidRequest("only function tools are accepted")
        name = _name(function.get("name"))
        description = function.get("description")
        parameters = function.get("parameters")
        strict = function.get("strict")
        if (
            name is None
            or (description is not None and not isinstance(description, str))
            or (parameters is not None and not isinstance(parameters, Mapping))
            or (strict is not None and not isinstance(strict, bool))
        ):
            raise InvalidRequest("only function tools are accepted")
        if _has_ref(parameters):
            raise InvalidRequest("a tool schema may not use $ref")
        clean: dict[str, object] = {"name": name}
        if description is not None:
            clean["description"] = description
        if parameters is not None:
            clean["parameters"] = dict(parameters)
        if strict is not None:
            clean["strict"] = strict
        rebuilt.append({"type": "function", "function": clean})
    return rebuilt


def clean_tool_choice(
    choice: object, tools: Sequence[Mapping[str, object]] | None
) -> str | dict[str, object] | None:
    """Accept a tool choice only in the three plain forms and the named function.

    Args:
        choice: The ``tool_choice`` value of the request body.
        tools: The request's tools after :func:`clean_tools`.

    Returns:
        ``auto``, ``none`` or ``required``, or the named function in the canonical shape, or
        ``None`` when the request has no choice.

    Raises:
        InvalidRequest: The choice has any other form, or names a function that is not in the
            request's tools.
    """
    if choice is None:
        return None
    if isinstance(choice, str) and choice in _PLAIN_CHOICES:
        return choice
    if isinstance(choice, Mapping) and choice.get("type") == "function":
        function = choice.get("function")
        name = _name(function.get("name")) if isinstance(function, Mapping) else None
        declared = {
            t["function"]["name"]  # type: ignore[index]
            for t in tools or []
            if isinstance(t.get("function"), Mapping)
        }
        if name is not None and name in declared:
            return {"type": "function", "function": {"name": name}}
    raise InvalidRequest("tool_choice must be auto, none, required or a function of the request")


def _clean_content(content: object) -> object:
    if isinstance(content, list):
        return [{"type": "text", "text": part["text"]} for part in content]
    return content


def _clean_tool_calls(calls: object) -> list[dict[str, object]]:
    if not isinstance(calls, list):
        raise InvalidRequest("a message has malformed tool_calls")
    rebuilt: list[dict[str, object]] = []
    for call in calls:
        function = call.get("function") if isinstance(call, Mapping) else None
        if (
            not isinstance(function, Mapping)
            or call.get("type") not in (None, "function")
            or not isinstance(call.get("id"), str)
            or _name(function.get("name")) is None
            or not isinstance(function.get("arguments"), str)
        ):
            raise InvalidRequest("a message has malformed tool_calls")
        rebuilt.append(
            {
                "id": call["id"],
                "type": "function",
                "function": {"name": function["name"], "arguments": function["arguments"]},
            }
        )
    return rebuilt


def clean_messages(messages: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Copy each message with only the known message keys and the known block keys.

    The caller has checked that the content of each message is text (a string or text parts). A
    message-level ``cache_control`` (for example ``ttl: 1h``, which bills a write at twice the input
    price) and provider fields such as ``thinking_blocks`` do not survive.

    Args:
        messages: The request's messages.

    Returns:
        Rebuilt messages. The inputs are not changed.

    Raises:
        InvalidRequest: A message has an unknown role or a malformed field.
    """
    rebuilt: list[dict[str, object]] = []
    for message in messages:
        role = message.get("role")
        name = message.get("name")
        call_id = message.get("tool_call_id")
        if (
            role not in _ROLES
            or (name is not None and not isinstance(name, str))
            or (call_id is not None and not isinstance(call_id, str))
        ):
            raise InvalidRequest("a message has an unknown role or a malformed field")
        clean: dict[str, object] = {"role": role}
        if "content" in message:
            clean["content"] = _clean_content(message["content"])
        if name is not None:
            clean["name"] = name
        # A client may echo `tool_calls: null` (or []) on a plain-text turn: that is no tool call.
        if message.get("tool_calls") not in (None, []):
            clean["tool_calls"] = _clean_tool_calls(message["tool_calls"])
        if call_id is not None:
            clean["tool_call_id"] = call_id
        rebuilt.append(clean)
    return rebuilt
