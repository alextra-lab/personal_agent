"""Adapters for different LLM API formats.

This module provides adapters to normalize different backend API formats
(e.g., responses vs chat_completions) into a unified LLMResponse structure.

Per LOCAL_LLM_CLIENT_SPEC_v0.1.md Section 3.2, we prefer the responses API
when available, with chat_completions as a fallback.
"""

import re
from typing import Any

from personal_agent.llm_client.tool_call_parser import parse_text_tool_calls
from personal_agent.llm_client.types import LLMInvalidResponse, LLMResponse, ToolCall


def _aggregate_streaming_chunks(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """Reassemble OpenAI-style streaming chunks into a single response dict.

    The streaming protocol (OpenAI / vLLM / llama-server) emits a sequence of
    ``chat.completion.chunk`` objects, each with a ``choices[0].delta`` carrying
    incremental updates: a chunk of ``content``, or one or more ``tool_calls``
    delta entries identified by ``index``. ``arguments`` arrive as JSON
    fragments and must be concatenated. The final chunk (when
    ``stream_options.include_usage=True`` is set on the request) carries the
    ``usage`` block.

    The aggregated dict matches the non-streaming shape consumed by
    :func:`adapt_chat_completions_response` so the rest of the agent's
    response-handling pipeline is unchanged.

    Args:
        chunks: Parsed JSON dicts from each ``data:`` line of the SSE stream
            (excluding ``[DONE]`` sentinel and comment-only lines).

    Returns:
        Aggregated response in non-streaming chat/completions shape.

    Raises:
        LLMInvalidResponse: If chunks are unparseable or no choices ever appear.
    """
    if not chunks:
        raise LLMInvalidResponse("Empty streaming response")

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    role: str = "assistant"
    finish_reason: str | None = None
    # tool_calls indexed by their server-supplied `index` so out-of-order
    # deltas merge correctly.
    tool_call_acc: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    last_chunk_id: str | None = None
    # FRE-1588: llama.cpp reports its build here on every chunk. Carried so the
    # model_call_completed emit can name the engine that answered.
    system_fingerprint: str | None = None

    for chunk in chunks:
        if chunk.get("error") is not None:
            raise LLMInvalidResponse(f"Streaming chunk reported error: {chunk['error']}")
        last_chunk_id = chunk.get("id") or last_chunk_id
        chunk_fingerprint = chunk.get("system_fingerprint")
        if isinstance(chunk_fingerprint, str) and chunk_fingerprint:
            system_fingerprint = chunk_fingerprint
        # Some servers emit a usage-only final chunk with no choices.
        chunk_usage = chunk.get("usage")
        if chunk_usage:
            usage = chunk_usage
        choices = chunk.get("choices") or []
        if not choices:
            continue
        choice = choices[0]
        delta = choice.get("delta") or {}
        if not delta and choice.get("message"):
            # Some non-streaming-shaped chunks slip through; treat message as final.
            delta = choice["message"]
        delta_role = delta.get("role")
        if delta_role:
            role = delta_role
        delta_content = delta.get("content")
        if isinstance(delta_content, str) and delta_content:
            content_parts.append(delta_content)
        delta_reasoning = delta.get("reasoning_content")
        if isinstance(delta_reasoning, str) and delta_reasoning:
            reasoning_parts.append(delta_reasoning)
        delta_tool_calls = delta.get("tool_calls") or []
        for tc_delta in delta_tool_calls:
            if not isinstance(tc_delta, dict):
                continue
            tc_index = tc_delta.get("index")
            if not isinstance(tc_index, int):
                # Some servers omit index when there's only one tool call.
                tc_index = 0
            slot = tool_call_acc.setdefault(
                tc_index,
                {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                },
            )
            tc_id = tc_delta.get("id")
            if tc_id:
                slot["id"] = tc_id
            tc_type = tc_delta.get("type")
            if tc_type:
                slot["type"] = tc_type
            fn = tc_delta.get("function") or {}
            fn_name = fn.get("name")
            if fn_name:
                slot["function"]["name"] = fn_name
            fn_args = fn.get("arguments")
            if isinstance(fn_args, str) and fn_args:
                slot["function"]["arguments"] += fn_args
        chunk_finish = choice.get("finish_reason")
        if chunk_finish:
            finish_reason = chunk_finish

    tool_calls = [tool_call_acc[i] for i in sorted(tool_call_acc.keys())] if tool_call_acc else None

    message: dict[str, Any] = {
        "role": role,
        "content": "".join(content_parts),
    }
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = tool_calls

    aggregated: dict[str, Any] = {
        "id": last_chunk_id,
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage
        or {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
    }
    # Left out, not nulled, when no chunk reported one: the non-streaming shape
    # omits it too, and existing exact-shape consumers stay unchanged.
    if system_fingerprint is not None:
        aggregated["system_fingerprint"] = system_fingerprint
    return aggregated


_THINK_TAG_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)
# LM Studio MLX backend sometimes leaks model control tokens into content
_CONTROL_TOKEN_RE = re.compile(r"<\|[^|>]+\|>")


def _strip_think_tags(content: str) -> tuple[str, str | None]:
    """Extract and remove <think>...</think> blocks from model output.

    Qwen3.5 (and similar thinking models) emit reasoning wrapped in <think> tags
    before the actual response. This function separates the reasoning trace from
    the user-visible content so that thinking text does not pollute the response
    and tool-call parsing operates on clean output.

    Handles edge cases:
    - No think blocks: returns original content and None
    - Multiple think blocks: joins all block texts with newlines
    - Unclosed tag: treats remainder of string as thinking content
    - Empty block: included in reasoning_trace as empty string (filtered out)

    Args:
        content: Raw model output potentially containing <think>...</think> blocks.

    Returns:
        Tuple of (cleaned_content, reasoning_trace).
        cleaned_content: Content with all think blocks removed, leading/trailing
            whitespace stripped.
        reasoning_trace: Joined text from all think blocks, or None if no blocks.
    """
    think_parts: list[str] = []

    def _collect_think(m: re.Match[str]) -> str:
        think_parts.append(m.group(1))
        return ""

    cleaned = _THINK_TAG_RE.sub(_collect_think, content)

    # Handle unclosed <think> tag — treat the remainder as thinking content
    unclosed_idx = cleaned.find("<think>")
    if unclosed_idx != -1:
        think_parts.append(cleaned[unclosed_idx + len("<think>") :])
        cleaned = cleaned[:unclosed_idx]

    reasoning_trace: str | None = "\n".join(think_parts).strip() or None
    # Strip model control tokens (e.g. <|im_end|>, <|im_start|>) that LM Studio may leak
    cleaned = _CONTROL_TOKEN_RE.sub("", cleaned).strip()
    return cleaned, reasoning_trace


def adapt_chat_completions_response(response_data: dict[str, Any]) -> LLMResponse:
    """Adapt OpenAI-style chat_completions response to LLMResponse.

    This adapter handles the /v1/chat/completions endpoint format used by
    LM Studio and other OpenAI-compatible servers.

    Args:
        response_data: Raw response from chat_completions API.

    Returns:
        Normalized LLMResponse structure.

    Raises:
        LLMInvalidResponse: If response format is invalid or unexpected.
    """
    try:
        # Extract the first choice (most common case)
        choices = response_data.get("choices", [])
        if not choices:
            raise LLMInvalidResponse("Response has no choices")

        choice = choices[0]
        message = choice.get("message", {})

        # Extract content, stripping any <think>...</think> blocks emitted by
        # thinking models (e.g. Qwen3.5). The reasoning text is captured in
        # reasoning_trace so it is not lost; the cleaned content is used for
        # tool-call parsing and the user-visible response.
        raw_content = message.get("content", "") or ""
        content, reasoning_trace = _strip_think_tags(raw_content)

        # Also check for a dedicated reasoning_content field some backends expose
        # (e.g. vLLM with --reasoning-parser). Prefer it over tag-extracted trace.
        backend_reasoning = message.get("reasoning_content")
        if backend_reasoning and not reasoning_trace:
            reasoning_trace = backend_reasoning

        # Extract tool calls if present (native or text-based)
        tool_calls: list[ToolCall] = []
        raw_tool_calls = message.get("tool_calls", [])
        if raw_tool_calls:
            # Native function calls (structured format)
            for tc in raw_tool_calls:
                if isinstance(tc, dict):
                    tool_calls.append(
                        ToolCall(
                            id=tc.get("id", ""),
                            name=tc.get("function", {}).get("name", ""),
                            arguments=tc.get("function", {}).get("arguments", "{}"),
                        )
                    )
        elif content:
            # If no structured tool calls, check for text-based tool calls
            # (reasoning models without native function calling support generate tool calls as text)
            # Use the think-stripped content so the parser only sees the actual response
            text_tool_calls = parse_text_tool_calls(content, trace_id=None)
            tool_calls.extend(text_tool_calls)

        # Extract usage information
        usage = response_data.get("usage", {})
        if not usage:
            usage = {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            }

        # No response_id in chat_completions format (stateless)
        response_id = None

        return LLMResponse(
            role=message.get("role", "assistant"),
            content=content,
            tool_calls=tool_calls,
            reasoning_trace=reasoning_trace,
            usage=usage,
            response_id=response_id,
            # FRE-1413: this is the local-call path (LM Studio / llama-server /
            # vLLM via `_respond_local`) — it aggregates the same streamed
            # `finish_reason` the cloud path already surfaces (FRE-996), but
            # previously dropped it here, so every local call looked identical
            # to "we did not look" and a truncated reply was indistinguishable
            # from a complete one.
            finish_reason=choice.get("finish_reason"),
            # ADR-0150 D1: surfaced when the backend's message carries one.
            # llama.cpp compiles a grammar rather than declining, so this is
            # reachable mainly on an OpenAI-compatible cloud gateway behind this
            # same adapter, not on the local llama-server path.
            refusal=message.get("refusal"),
            raw=response_data,
        )
    except (KeyError, TypeError, ValueError) as e:
        raise LLMInvalidResponse(f"Invalid response format: {e}") from e


def normalise_tool_call_indices(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of ``messages`` with an ``index`` on every historical tool call.

    Some OpenAI-compatible backends (mlx-openai-server) reject an assistant
    message whose ``tool_calls`` entries carry no ``index``; others
    (llama-cpp-python) do not care. Back-filling it keeps one request shape
    valid across every backend the local deployments run on.

    Extracted from :func:`build_chat_completions_request` (ADR-0141 T2) so the
    unified litellm dispatch path applies the same normalisation the raw-httpx
    path always did. An existing ``index`` is preserved, never renumbered.

    Args:
        messages: Chat messages (not modified).

    Returns:
        A shallow-copied message list whose assistant tool-call entries all
        carry an ``index``.
    """
    normalized_messages: list[dict[str, Any]] = []
    for msg in messages:
        msg_copy = msg.copy()
        if msg_copy.get("role", "") == "assistant" and "tool_calls" in msg_copy:
            tool_calls = msg_copy["tool_calls"]
            if isinstance(tool_calls, list):
                normalized_tool_calls = []
                for idx, tc in enumerate(tool_calls):
                    tc_copy = tc.copy() if isinstance(tc, dict) else {}
                    if "index" not in tc_copy:
                        tc_copy["index"] = idx
                    normalized_tool_calls.append(tc_copy)
                msg_copy["tool_calls"] = normalized_tool_calls
        normalized_messages.append(msg_copy)
    return normalized_messages


def build_chat_completions_request(
    messages: list[dict[str, Any]],
    model: str,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    response_format: dict[str, Any] | None = None,
    previous_response_id: str | None = None,  # Ignored for chat/completions (stateless)
    reasoning_effort: str | None = None,  # Ignored for chat/completions (responses-only)
    top_p: float | None = None,
    top_k: int | None = None,
    presence_penalty: float | None = None,
    min_p: float | None = None,
    repetition_penalty: float | None = None,
    disable_thinking: bool = False,
    thinking_budget_tokens: int | None = None,
    parallel_tool_calls: bool = True,
) -> dict[str, Any]:
    """Build a chat_completions API request payload.

    This is a fallback adapter for when only chat_completions is available.

    Args:
        messages: List of message dicts with role and content.
        model: Model identifier.
        tools: Optional list of tool definitions for function calling.
        tool_choice: Tool choice parameter ("auto", "none", or specific tool).
        max_tokens: Maximum tokens to generate.
        temperature: Sampling temperature.
        response_format: Optional structured output constraints (OpenAI-compatible).
        previous_response_id: Ignored (chat/completions is stateless, included for signature consistency).
        reasoning_effort: Ignored (chat/completions doesn't support reasoning effort, included for signature consistency).
        top_p: Top-p nucleus sampling probability (standard OpenAI field).
        top_k: Top-k sampling; passed via extra_body (non-standard, vLLM/LM Studio extension).
        presence_penalty: Presence penalty to reduce repetition (standard OpenAI field).
        min_p: Min-p sampling threshold; passed via extra_body (llama.cpp / vLLM extension).
        repetition_penalty: Repetition penalty; passed via extra_body (llama.cpp / vLLM extension).
        disable_thinking: If True, inject chat_template_kwargs enable_thinking=False via extra_body.
            Hard-disables thinking for Qwen3.5+ models at the chat-template level.
            Mutually exclusive with thinking_budget_tokens.
        thinking_budget_tokens: Cap on thinking tokens; passed as thinking_budget in extra_body.
            Mutually exclusive with disable_thinking.
        parallel_tool_calls: If True, include parallel_tool_calls=True in the payload so the
            model may emit multiple tool calls per turn. Only meaningful when tools are provided.

    Returns:
        Request payload dictionary.
    """
    normalized_messages = normalise_tool_call_indices(messages)

    payload: dict[str, Any] = {
        "model": model,
        "messages": normalized_messages,
    }

    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
        else:
            payload["tool_choice"] = "auto"
        if parallel_tool_calls:
            payload["parallel_tool_calls"] = True

    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    if temperature is not None:
        payload["temperature"] = temperature

    if top_p is not None:
        payload["top_p"] = top_p

    if presence_penalty is not None:
        payload["presence_penalty"] = presence_penalty

    if response_format is not None:
        payload["response_format"] = response_format

    # Build extra_body for non-standard extensions (top_k, thinking control).
    # Kept nested under extra_body — llama-server processes these via its own
    # JSON parsing path; moving them top-level changes template dispatch behaviour.
    extra_body: dict[str, Any] = {}

    if top_k is not None:
        extra_body["top_k"] = top_k

    if min_p is not None:
        extra_body["min_p"] = min_p

    if repetition_penalty is not None:
        extra_body["repetition_penalty"] = repetition_penalty

    if disable_thinking:
        extra_body["chat_template_kwargs"] = {"enable_thinking": False}
    elif thinking_budget_tokens is not None:
        extra_body["thinking_budget"] = thinking_budget_tokens

    if extra_body:
        payload["extra_body"] = extra_body

    # Enable KV-cache prefix reuse across requests. Current llama.cpp defaults this
    # to true, but older builds defaulted false; set it explicitly so behavior is
    # backend-version-independent. Confirmed safe via direct curl tests — tool calls
    # parse correctly with this set. NB (FRE-433): this enables *within-turn* reuse;
    # cross-turn reuse is governed by SLM-server slot config (--parallel,
    # --slot-prompt-similarity, --cache-reuse), not by this flag.
    payload["cache_prompt"] = True

    return payload
