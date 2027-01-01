r"""FRE-2038: a tool result reaches the model with accents as text, not as ``\\uXXXX`` codes.

``json.dumps`` wrote every character outside ASCII as a code, so the model read ``\\u00e9`` for
``é`` and paid tokens for it. One helper, ``render_json``, writes the text as it is. Every place
that writes or rewrites the content of a tool message uses it. Half of a broken character (a lone
surrogate) is replaced, because it cannot be encoded as UTF-8. Control characters stay escaped.

Only made-up text.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from tests._helpers.log_capture import capture_log_records
from tests.test_tools.test_web_search import _error, _Providers

import personal_agent.orchestrator.executor as ex
from personal_agent.governance.models import Mode
from personal_agent.grounding.containment import check_containment
from personal_agent.grounding.source_registry import SourceRegistry
from personal_agent.orchestrator.channels import Channel
from personal_agent.orchestrator.loop_gate import GateDecision, GateResult, ToolCallState
from personal_agent.orchestrator.session_history import (
    RetainedCall,
    load_history,
    store_turn,
)
from personal_agent.orchestrator.tool_dispatch import undispatched_failure
from personal_agent.orchestrator.types import ExecutionContext, TaskState
from personal_agent.telemetry.redaction import redact_stored_text
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools import web
from personal_agent.tools.contract import (
    dispatch_error,
    render_content,
    render_json,
    result_tokens,
)

#: Accents, curly quotes, a dash and an emoji (one character outside the basic plane).
_TEXT = "Été à Genève : « l’avenir » – c’est 😀 déjà là"
_CODE = "\\u00"


def _old(value: object) -> str:
    """The form that the code wrote before FRE-2038."""
    return json.dumps(value, default=str)


# ── The helper ─────────────────────────────────────────────────────────────────────────────


def test_the_helper_writes_characters_as_they_are() -> None:
    """Accents, quotes, a dash and an emoji stay; the value is the same as before."""
    payload = {"ok": True, "text": _TEXT, "list": ["é", {"clé": "ü"}]}

    text = render_json(payload)

    assert _CODE not in text
    assert _TEXT in text
    assert "clé" in text
    assert json.loads(text) == json.loads(_old(payload))  # criterion 1: the same value


def test_an_emoji_survives() -> None:
    """A valid pair is not touched."""
    text = render_json({"e": "😀👍🏽"})

    assert "😀👍🏽" in text
    text.encode("utf-8")


def test_a_lone_surrogate_is_replaced_and_the_text_encodes() -> None:
    """Criterion 2: no raise, and the message can be sent as UTF-8."""
    payload = {"half": "a\ud83db", "keyé\udc00": "x", "ok": "😀"}

    text = render_json(payload)

    encoded = text.encode("utf-8")  # raises on a lone surrogate
    assert "�" in text
    assert "😀" in text  # a valid pair stays
    assert json.loads(encoded)["half"] == "a�b"


def test_a_pair_written_as_two_surrogates_becomes_the_character() -> None:
    """A pair that arrives as two code points joins, as in ``fact_check/passages.py``."""
    assert render_json({"x": "😀"}) == '{"x": "😀"}'


def test_control_characters_stay_escaped() -> None:
    """Criterion 4: NUL and the other C0 controls keep their escape."""
    payload = {"s": "a\x00b\x01c\x1fd\te\nf"}

    text = render_json(payload)

    assert "\x00" not in text and "\x01" not in text and "\x1f" not in text
    assert "\\u0000" in text and "\\u0001" in text and "\\u001f" in text
    assert "\\t" in text and "\\n" in text
    assert json.loads(text) == payload


def test_default_str_is_kept_for_a_value_json_cannot_write() -> None:
    """A value that JSON cannot write goes through ``str``, as before."""
    assert json.loads(render_json({"x": {1}})) == {"x": "{1}"}


# ── The contract ───────────────────────────────────────────────────────────────────────────


def test_a_success_reaches_the_model_as_plain_text() -> None:
    """Criterion 1: a success carries its characters as they are."""
    output = {"title": _TEXT, "results": [{"snippet": _TEXT}]}

    content = render_content(output=output, error_detail=None)

    assert _CODE not in content
    assert content.count(_TEXT) == 2
    assert json.loads(content) == json.loads(_old({"ok": True, **output}))


def test_a_failure_reaches_the_model_as_plain_text() -> None:
    """Criterion 1: a failure carries its characters as they are."""
    detail = dispatch_error(
        "loop_blocked",
        f"Rien trouvé pour « é » {_TEXT}",
        retryable=False,
        next_action="Autre outil.",
    )

    content = render_content(output=None, error_detail=detail)

    assert _CODE not in content
    assert _TEXT in content
    assert json.loads(content)["error"]["message"].endswith(_TEXT)


def test_a_result_with_a_lone_surrogate_does_not_raise() -> None:
    """Criterion 2: the contract does not raise, and the content encodes."""
    content = render_content(output={"text": "x\ud800y"}, error_detail=None)

    content.encode("utf-8")
    assert json.loads(content)["text"] == "x�y"


def test_the_approval_field_stays_after_the_output() -> None:
    """The approval field keeps its place and its text."""
    content = render_content(output={"t": "é"}, error_detail=None, approval="owner approved é")

    assert list(json.loads(content)) == ["ok", "t", "approval"]
    assert _CODE not in content


def test_the_bound_holds_and_the_truncation_record_is_plain_text() -> None:
    """Criterion 3: a result over its bound is cut into valid JSON within the bound."""
    output = {"text": ("é à ü 😀 — " * 4000)}

    content = render_content(output=output, error_detail=None, max_result_tokens=500)

    record = json.loads(content)
    assert record["truncated"] is True
    assert result_tokens(content) <= 500
    assert _CODE not in content
    assert record["partial"].startswith('{"ok": true, "text": "é à ü 😀')
    content.encode("utf-8")


def test_a_result_within_the_bound_is_unchanged_in_form() -> None:
    """A result within its bound is the plain text, with no wrapper."""
    content = render_content(output={"t": "é"}, error_detail=None, max_result_tokens=500)

    assert content == '{"ok": true, "t": "é"}'


def test_a_plain_result_is_smaller_than_the_coded_one() -> None:
    """The point of the change: the same result costs fewer tokens."""
    output = {"text": "Été à Genève, déjà là. " * 200}

    plain = render_content(output=output, error_detail=None)

    assert result_tokens(plain) < result_tokens(_old({"ok": True, **output}))


# ── A failure before the execution layer ───────────────────────────────────────────────────


def test_an_undispatched_failure_is_plain_text() -> None:
    """A failure before the execution layer is plain text too."""
    detail = dispatch_error(
        "loop_blocked", f"Paramètre « é » {_TEXT}", retryable=False, next_action="Autre outil."
    )

    content = undispatched_failure("web_search", detail, trace_id="t-2038")

    assert _CODE not in content
    assert _TEXT in content


# ── The citation, the repeat hint ──────────────────────────────────────────────────────────


def _search_content() -> str:
    return render_content(
        output={
            "results": [
                {"title": "Été", "url": "https://a.example/ete", "snippet": _TEXT},
                {"title": "Hiver", "url": "https://b.example/hiver", "snippet": "déjà là"},
            ],
            "result_count": 2,
        },
        error_detail=None,
    )


def test_the_citation_marker_keeps_the_characters() -> None:
    """Criterion 1: after the call marker is added, the text is still plain."""
    content = _search_content()

    marked = ex._with_citation_marker(content, "S1@0123456789abcdef")

    assert _CODE not in marked
    assert _TEXT in marked
    expected = json.loads(content)
    expected["_citation"] = "[S1@0123456789abcdef]"
    assert json.loads(marked) == expected


def _registry_ctx() -> ExecutionContext:
    ctx = ExecutionContext(
        session_id="00000000-0000-4000-8000-000000002038",
        trace_id="trace-2038",
        user_message="Quel temps fait-il ?",
        mode=Mode.NORMAL,
        channel=Channel.CHAT,
    )
    ctx.source_registry = SourceRegistry(turn_id=ctx.trace_id)
    return ctx


def test_the_entry_markers_keep_the_characters() -> None:
    """Criterion 1: after each entry gets its marker, the text is still plain."""
    ctx = _registry_ctx()
    content = _search_content()
    arguments = {"query": "saisons"}
    identifier = ex._register_tool_source(
        ctx, tool_name="web_search", arguments=arguments, content=content, success=True
    )
    assert identifier is not None

    marked = ex._with_entry_sources(
        ctx,
        tool_name="web_search",
        arguments=arguments,
        content=content,
        call_identifier=identifier,
    )

    assert _CODE not in marked
    assert _TEXT in marked
    results = json.loads(marked)["results"]
    assert all(entry["_citation"].startswith("[S") for entry in results)
    for entry, before in zip(results, json.loads(content)["results"], strict=True):
        assert {k: v for k, v in entry.items() if k != "_citation"} == before


def _advice_dispatch(content: str, decision: GateDecision) -> Any:
    async def _fake(
        tool_call_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        args_hash: str,
        gate_result: GateResult,
        loop_policy: object,
        *args: object,
        **kwargs: object,
    ) -> dict[str, Any]:
        advice = GateResult(
            decision=decision,
            tool_name=tool_name,
            state_before=ToolCallState.ACTIVE,
            state_after=ToolCallState.ACTIVE,
            reason="test",
            consecutive_count=3,
            total_calls=3,
        )
        return {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "content": content,
            "success": True,
            "latency_ms": 1.0,
            "output_hash": "h",
            "gate_result": advice,
            "args_hash": args_hash,
            "loop_policy": loop_policy,
            "tool_layer_output": content,
            "tool_layer_error": None,
            "terminal": False,
            "terminal_reason": None,
            "terminal_next_step": None,
        }

    return _fake


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [GateDecision.ADVISE_IDENTITY, GateDecision.WARN_CONSECUTIVE])
async def test_the_repeat_hint_keeps_the_characters(
    monkeypatch: pytest.MonkeyPatch, decision: GateDecision
) -> None:
    """Criterion 1: after the repeat hint and the citation are added, the text is still plain."""
    monkeypatch.setattr(ex, "_get_tool_execution_layer", lambda: object())
    monkeypatch.setattr(ex, "_is_turn_cancelled", lambda _sid: False)
    monkeypatch.setattr(ex, "_report_turn_progress", AsyncMock(return_value=None))
    content = _search_content()
    monkeypatch.setattr(ex, "dispatch_tool_call", _advice_dispatch(content, decision))
    ctx = _registry_ctx()
    ctx.messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "tc-1", "function": {"name": "web_search", "arguments": '{"query": "q"}'}}
            ],
        }
    ]

    state = await ex.step_tool_execution(
        ctx,
        MagicMock(),
        TraceContext(trace_id="trace-2038", session_id="00000000-0000-4000-8000-000000002038"),
    )

    assert state == TaskState.LLM_CALL
    message = next(m for m in ctx.messages if m.get("role") == "tool")
    text = str(message["content"])
    assert _CODE not in text
    assert _TEXT in text
    parsed = json.loads(text)
    assert "_gate_warning" in parsed
    assert parsed["results"][0]["_citation"].startswith("[S")


# ── web_search measures the size that the contract renders ─────────────────────────────────


def _french_exa(count: int, chars: int) -> Any:
    import httpx

    return httpx.Response(
        200,
        json={
            "results": [
                {
                    "title": f"Été {day:02d}",
                    "url": f"https://actualites.example/{day:02d}",
                    "highlights": [f"événement déjà vécu {day:02d} " + "été à Genève " * chars],
                    "publishedDate": f"2026-12-{day:02d}T08:00:00.000Z",
                }
                for day in range(1, count + 1)
            ]
        },
    )


@pytest.mark.asyncio
async def test_web_search_measures_the_size_that_the_contract_renders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 3: the size in the log is the size of the rendered result."""
    from pydantic import SecretStr

    monkeypatch.setattr("personal_agent.tools.web.settings.exa_api_key", SecretStr("exa-test"))
    monkeypatch.setattr("personal_agent.tools.web.settings.brave_api_key", SecretStr("brave-test"))
    providers = _Providers(exa=_french_exa(24, 400), brave=_error(500, "https://x"))

    with (
        capture_log_records() as records,
        patch("personal_agent.tools.web.create_guarded_http_client", providers.client),
        patch("personal_agent.tools.web.record_vendor_cost", AsyncMock()),
    ):
        result = await web.web_search_executor(
            ctx=TraceContext.new_trace(), query="actualités", categories="news", size="full"
        )

    done = next(r for r in records if r.get("event") == "web_search_completed")
    content = render_content(
        output=result,
        error_detail=None,
        max_result_tokens=web.web_search_tool.max_result_tokens,
    )
    assert "truncated" not in json.loads(content)
    assert done["result_chars"] == len(content)
    assert done["result_tokens"] == result_tokens(content)
    assert _CODE not in content
    assert result_tokens(content) <= web.web_search_tool.max_result_tokens


# ── Stored results: the old form is sent as it was stored (criterion 5) ────────────────────


def _rows(n: int) -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": f"question {n}", "trace_id": f"t{n}"},
        {"role": "assistant", "content": f"answer {n}", "trace_id": f"t{n}"},
    ]


def _replayed(loaded: Any) -> list[str]:
    return [str(m["content"]) for m in loaded.messages if m.get("role") == "tool"]


def test_an_old_coded_result_is_sent_with_the_same_bytes() -> None:
    """Criterion 5: a stored result that holds codes is not decoded, and a plain one is not coded."""
    coded = _old({"ok": True, "text": _TEXT})
    plain = render_json({"ok": True, "text": _TEXT})
    assert _CODE in coded and _CODE not in plain
    first = store_turn([[RetainedCall("web_search", {"query": "a"}, coded)]], "t1")
    second = store_turn([[RetainedCall("web_search", {"query": "b"}, plain)]], "t2")
    assert first is not None and second is not None

    once = load_history(_rows(1) + _rows(2), [first, second], limit_tokens=50_000)
    twice = load_history(_rows(1) + _rows(2), [first, second], limit_tokens=50_000)

    sent = _replayed(once)
    assert any(coded in text for text in sent)
    assert any(plain in text for text in sent)
    assert sent == _replayed(twice)
    assert json.dumps(once.messages) == json.dumps(twice.messages)


def test_the_arguments_of_a_call_keep_their_form() -> None:
    """The arguments feed the cache of the model server: they keep the escape of the store."""
    exchange = store_turn(
        [[RetainedCall("web_search", {"query": "été", "size": "full"}, "r")]], "t1"
    )
    assert exchange is not None

    loaded = load_history(_rows(1), [exchange], limit_tokens=50_000)

    call = next(c for m in loaded.messages for c in (m.get("tool_calls") or []))
    assert call["function"]["arguments"] == json.dumps({"query": "été"})


# ── Consumers of the text ──────────────────────────────────────────────────────────────────


def test_the_store_redacts_a_secret_in_a_plain_result_and_keeps_the_accents() -> None:
    """The secret filter of the store runs on real characters."""
    secret = "sk-" + "a1B2c3D4e5F6g7H8i9J0" * 2
    text = render_json({"ok": True, "text": f"Clé trouvée à Genève : {secret} — fin"})

    stored = redact_stored_text(text)

    assert secret not in stored
    assert "Genève" in stored and "—" in stored


def test_containment_reads_a_plain_source_but_not_a_coded_one() -> None:
    """A claim with accents is found in a plain result. In the coded form the words were broken."""
    claim = "L'été à Genève est déjà là"
    plain = render_json({"ok": True, "snippet": "Il dit : l'été à Genève est déjà là."})
    coded = _old({"ok": True, "snippet": "Il dit : l'été à Genève est déjà là."})

    assert check_containment(claim, plain).contained
    assert not check_containment(claim, coded).contained


def test_a_tool_result_is_still_a_registered_source_with_plain_text() -> None:
    """The source registry holds the plain text that the model reads."""
    ctx = _registry_ctx()
    assert ctx.source_registry is not None

    identifier = ex._register_tool_source(
        ctx,
        tool_name="web_search",
        arguments={"query": "saisons"},
        content=_search_content(),
        success=True,
    )

    assert identifier is not None
    source = ctx.source_registry.resolve(identifier.strip("[]"))
    assert source is not None
    assert _TEXT in source.content and _CODE not in source.content
