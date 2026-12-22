"""FRE-1938: a reflection is one call through ``LiteLLMClient`` in marked text sections; DSPy is gone.

Criteria covered here:

* AC-1 (guard): no ``dspy`` import, dependency or lock entry returns.
* AC-3: the stored record has the same fields and types on the model path and the basic path.
* AC-4: on a cloud deployment the call runs on the guarded client and through the cost gate.
* AC-5: a failed call or an invalid answer gives the basic reflection and the same health event.
* AC-6: litellm's retry path still works (it imports ``tenacity``, which only DSPy used to bring in).

No test here calls a model. The transports are replaced.
"""

from __future__ import annotations

import json
import re
import sys
import tomllib
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import structlog
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

from personal_agent.captains_log import reflection
from personal_agent.captains_log.models import (
    CaptainLogEntry,
    ChangeCategory,
    ChangeScope,
    ProposalSource,
)
from personal_agent.captains_log.promotion import _format_linear_description
from personal_agent.captains_log.reflection_output import (
    MIN_RATIONALE_CHARS,
    REFLECTION_SYSTEM_PROMPT,
    ReflectionInputs,
    ReflectionOutput,
    ReflectionRejected,
    check_substance,
    is_placeholder,
    parse_reflection_text,
    render_reflection_prompt,
)
from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client.concurrency import InferencePriority
from personal_agent.llm_client.types import LLMClientError, ModelRole
from personal_agent.security import DomainGuard, _guard_request_hook
from tests._helpers.reflection_call import (
    HOW,
    RATIONALE,
    WHY,
    reflection_response,
    reflection_text,
    stub_reflection,
    text_response,
)

_ROOT = Path(__file__).resolve().parents[2]

_FULL = {
    "rationale": (
        "Two searches repeated the same query within one turn, and the second one added "
        "latency without new information."
    ),
    "proposed_change_what": "Cache search_memory results inside one turn",
    "proposed_change_why": "The same query ran twice and the second run returned the same hits",
    "proposed_change_how": "Key the cache on the query text and clear it at the end of the turn",
    "proposed_change_category": "performance",
    "proposed_change_scope": "tools",
    "impact_assessment": "One search fewer per repeated turn",
    "failure_path_fix_what": "Add a retry note to fetch_url",
    "failure_path_fix_location": "src/personal_agent/tools/fetch_url.py::DESCRIPTION",
    "missing_skill_names": "Citation-Validator, citation-validator, bad name!",
}
_FAILED_EVENTS = [
    {"event": "tool_call_failed", "tool_name": "fetch_url", "error": "timeout", "trace_id": "t"},
    {"event": "tool_call_completed", "tool_name": "fetch_url", "success": False},
]


async def _run(**kwargs: Any) -> CaptainLogEntry:
    base: dict[str, Any] = {
        "user_message": "what do you know about paris?",
        "trace_id": "6f1d6c1e-0000-4000-8000-000000001938",
        "steps_count": 3,
        "final_state": "COMPLETED",
        "reply_length": 120,
        "session_id": "sess-1",
        "eval_mode": True,
    }
    return await reflection.generate_reflection_entry(**{**base, **kwargs})


# ── The call ──────────────────────────────────────────────────────────────────


class TestTheCall:
    """One ``respond`` on the ``captains_log`` role, asking for marked text sections."""

    @pytest.mark.asyncio
    async def test_one_plain_call_on_the_captains_log_role(self) -> None:
        with stub_reflection(
            events=_FAILED_EVENTS, response=reflection_response(**_FULL)
        ) as client:
            await _run(metrics_summary={"duration_seconds": 5.4, "samples_collected": 3})

        client.respond.assert_awaited_once()
        call = client.respond.await_args.kwargs
        assert call["role"] is ModelRole.CAPTAINS_LOG
        assert call["system_prompt"] == REFLECTION_SYSTEM_PROMPT
        assert "tools" not in call and "tool_choice" not in call, "no forced form (FRE-1938)"
        assert call["priority"] is InferencePriority.BACKGROUND
        assert call["max_tokens"] >= 8192, "thinking counts toward the ceiling"
        assert "temperature" not in call and "reasoning_effort" not in call

    @pytest.mark.asyncio
    async def test_the_client_comes_from_the_factory_with_the_bindings_mode(self) -> None:
        with (
            stub_reflection(role_key="qwen4-35b-a3b", mode="default"),
            patch.object(reflection, "get_llm_client_for_key") as factory,
        ):
            factory.return_value.respond = AsyncMock(return_value=reflection_response())
            await _run()

        factory.assert_called_once_with("qwen4-35b-a3b", budget_role="captains_log", mode="default")

    @pytest.mark.asyncio
    async def test_the_prompt_carries_every_input_the_signature_had(self) -> None:
        with stub_reflection(events=_FAILED_EVENTS) as client:
            await _run(
                hit_iteration_limit=True,
                task_type="analysis",
                iteration_count=9,
                max_iterations=9,
                metrics_summary={"duration_seconds": 5.4, "samples_collected": 3},
            )

        prompt = client.respond.await_args.kwargs["messages"][0]["content"]
        for name in ReflectionInputs.model_fields:
            assert f"[[ ## {name} ## ]]\n" in prompt, name
        assert "what do you know about paris?" in prompt
        assert "fetch_url" in prompt, "the failure excerpt reaches the model"
        assert "[ITERATION LIMIT HIT] task_type=analysis used 9/9" in prompt
        assert "duration" in prompt, "the pre-formatted metrics reach the model"

    def test_the_prompt_asks_for_the_sections_in_the_order_of_the_old_signature(self) -> None:
        prompt = render_reflection_prompt(
            ReflectionInputs(
                user_message="u",
                steps_count=1,
                final_state="COMPLETED",
                reply_length=1,
                telemetry_summary="t",
                metrics_summary="m",
                failure_excerpt="",
                had_errors=False,
                prompt_manifest="p",
            )
        )

        asked = re.findall(r"`\[\[ ## (\w+) ## \]\]`", prompt.split("Respond with")[1])
        assert asked == ["reasoning", *ReflectionOutput.model_fields, "completed"]
        assert asked[1] == "rationale", "the analysis comes first"

    def test_the_system_prompt_carries_the_field_texts_of_the_old_signature(self) -> None:
        text = REFLECTION_SYSTEM_PROMPT

        assert "2. `rationale` (str): Analysis of what happened and key observations" in text
        assert "Skills you needed but didn't have." in text
        assert "One of: performance, reliability" in text
        assert "≤ 80 chars" in text
        assert "8. `had_errors` (bool): True when the trace contained" in text
        assert "In adhering to this structure, your objective is:" in text
        assert "Focus areas:" in text


# ── The answer ────────────────────────────────────────────────────────────────


class TestTheAnswer:
    """The model's answer becomes the stored entry, with the code's own parts beside it."""

    @pytest.mark.asyncio
    async def test_a_full_answer_builds_the_entry(self) -> None:
        with stub_reflection(events=_FAILED_EVENTS, response=reflection_response(**_FULL)):
            entry = await _run(metrics_summary={"duration_seconds": 5.4, "samples_collected": 3})

        assert entry.rationale == _FULL["rationale"]
        pc = entry.proposed_change
        assert pc is not None
        assert (pc.category, pc.scope) == (ChangeCategory.PERFORMANCE, ChangeScope.TOOLS)
        assert pc.source is ProposalSource.REFLECTION
        assert pc.fingerprint
        assert entry.impact_assessment == _FULL["impact_assessment"]
        assert entry.potential_implementation == [
            "Add a retry note to fetch_url",
            "Location: src/personal_agent/tools/fetch_url.py::DESCRIPTION",
        ]
        assert entry.missing_skill_names == ["citation-validator"]
        assert entry.had_errors is True
        assert entry.telemetry_available is True
        assert entry.eval_mode is True
        assert entry.telemetry_refs[0].trace_id == "6f1d6c1e-0000-4000-8000-000000001938"
        assert entry.title == "Task: what do you know about paris?"
        assert any(m.startswith("duration") for m in entry.supporting_metrics), (
            "the metrics come from the code, not the model"
        )

    @pytest.mark.asyncio
    async def test_the_failure_path_fix_needs_a_failure(self) -> None:
        with stub_reflection(events=[], response=reflection_response(**_FULL)):
            entry = await _run()

        assert entry.potential_implementation is None

    @pytest.mark.asyncio
    async def test_a_clean_turn_proposes_nothing(self) -> None:
        with stub_reflection():
            entry = await _run()

        assert entry.proposed_change is None
        assert entry.impact_assessment is None
        assert entry.missing_skill_names == []

    @pytest.mark.asyncio
    async def test_a_category_outside_the_vocabulary_keeps_the_proposal_without_it(self) -> None:
        answer = reflection_response(
            proposed_change_what="Do X",
            proposed_change_category="vibes",
            proposed_change_scope="tools",
        )
        with stub_reflection(response=answer):
            entry = await _run()

        pc = entry.proposed_change
        assert pc is not None
        assert pc.category is None and pc.fingerprint is None

    @pytest.mark.asyncio
    async def test_stand_ins_are_read_as_empty(self) -> None:
        answer = reflection_response(impact_assessment="N/A", missing_skill_names="slack-sender")
        with stub_reflection(response=answer):
            entry = await _run()

        assert entry.impact_assessment is None, "a stand-in for 'nothing' is nothing"
        assert entry.missing_skill_names == ["slack-sender"]

    @pytest.mark.asyncio
    async def test_a_stand_in_for_no_proposal_is_no_proposal(self) -> None:
        answer = reflection_response(
            proposed_change_what="None", proposed_change_why="N/A", proposed_change_how="none"
        )
        with stub_reflection(response=answer):
            entry = await _run()

        assert entry.proposed_change is None

    @pytest.mark.asyncio
    async def test_the_missing_skill_event_reaches_the_log(self) -> None:
        with (
            stub_reflection(response=reflection_response(missing_skill_names="slack-sender")),
            structlog.testing.capture_logs() as logs,
        ):
            await _run()

        events = [e for e in logs if e["event"] == "missing_skill_requested"]
        assert [(e["requested_name"], e["session_id"]) for e in events] == [
            ("slack-sender", "sess-1")
        ]


# ── A failed call or an invalid answer (AC-5) ─────────────────────────────────

_INVALID: list[tuple[str, dict[str, Any]]] = [
    ("empty reply", text_response("")),
    ("prose", text_response("I think it went well.")),
    ("no rationale section", text_response(reflection_text().replace("rationale", "other"))),
    ("a placeholder rationale", reflection_response(rationale="placeholder")),
    ("an x rationale", reflection_response(rationale="x")),
    ("a short rationale", reflection_response(rationale="It went fine.")),
    (
        "a proposal with no why",
        reflection_response(proposed_change_what="Do X", proposed_change_why="n/a"),
    ),
    ("cut off at the ceiling", reflection_response(finish_reason="length")),
]


class TestAFailureGivesTheBasicReflection:
    """A refused answer gets one more call, then the basic reflection; both are counted."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("label", "answer"), _INVALID, ids=[i[0] for i in _INVALID])
    async def test_an_invalid_answer_twice(self, label: str, answer: dict[str, Any]) -> None:
        with (
            stub_reflection(events=_FAILED_EVENTS, response=[answer, answer]) as client,
            structlog.testing.capture_logs() as logs,
        ):
            entry = await _run()

        self._assert_basic(entry, logs)
        assert client.respond.await_count == 2, "one retry, no more"
        rejected = [e for e in logs if e["event"] == "reflection_answer_rejected"]
        assert [e["attempt"] for e in rejected] == [1, 2]
        assert all(e["reason"] for e in rejected)

    @pytest.mark.asyncio
    async def test_a_placeholder_then_a_good_answer_is_a_retry_that_worked(self) -> None:
        bad, good = reflection_response(rationale="placeholder"), reflection_response(**_FULL)
        with (
            stub_reflection(events=_FAILED_EVENTS, response=[bad, good]) as client,
            structlog.testing.capture_logs() as logs,
        ):
            entry = await _run()

        assert client.respond.await_count == 2
        assert entry.rationale == _FULL["rationale"]
        assert [e["attempt"] for e in logs if e["event"] == "reflection_answer_rejected"] == [1]
        done = [e for e in logs if e["event"] == "reflection_succeeded"]
        assert [e["attempts"] for e in done] == [2]
        assert not [e for e in logs if e["event"] == "all_reflection_methods_failed_fallback_basic"]

    @pytest.mark.asyncio
    async def test_a_rejection_never_logs_the_rejected_text(self) -> None:
        with (
            stub_reflection(response=reflection_response(rationale="SECRET-TEXT")),
            structlog.testing.capture_logs() as logs,
        ):
            await _run()

        assert "SECRET-TEXT" not in json.dumps(logs, default=str)

    @pytest.mark.asyncio
    async def test_a_failed_call(self) -> None:
        with (
            stub_reflection(events=_FAILED_EVENTS, raises=LLMClientError("model down")) as client,
            structlog.testing.capture_logs() as logs,
        ):
            entry = await _run()

        self._assert_basic(entry, logs)
        assert client.respond.await_count == 1, "a call that raises is not repeated"

    @staticmethod
    def _assert_basic(entry: CaptainLogEntry, logs: list[dict[str, Any]]) -> None:
        assert (
            entry.rationale
            == "Completed task with 3 steps. Trace ID: 6f1d6c1e-0000-4000-8000-000000001938"
        )
        assert entry.proposed_change is None
        assert entry.supporting_metrics == [
            "steps_count: 3",
            "reply_length: 120",
            "final_state: COMPLETED",
        ]
        # FRE-1612: the health telemetry still reads both flags on the basic path.
        assert entry.had_errors is True
        assert entry.telemetry_available is True
        events = [e for e in logs if e["event"] == "all_reflection_methods_failed_fallback_basic"]
        assert len(events) == 1
        assert events[0]["log_level"] == "warning"
        assert events[0]["trace_id"] == "6f1d6c1e-0000-4000-8000-000000001938"
        assert events[0]["error_type"]


# ── The text parser and the placeholder check ─────────────────────────────────


class TestTheSectionsAndThePlaceholderCheck:
    """``parse_reflection_text`` and ``check_substance`` are the production gate."""

    def test_the_sections_fill_the_model_and_the_reasoning_is_dropped(self) -> None:
        out = parse_reflection_text(reflection_text(**_FULL))

        assert out.rationale == _FULL["rationale"]
        assert out.proposed_change_scope == "tools"
        assert not hasattr(out, "reasoning")

    def test_text_around_the_sections_and_a_repeated_section_are_ignored(self) -> None:
        text = (
            "Sure, here it is.\n"
            + reflection_text(rationale=RATIONALE)
            + f"\n\n[[ ## rationale ## ]]\nA second one that must lose, "
            f"{'padding ' * 12}"
        )

        assert parse_reflection_text(text).rationale == RATIONALE

    def test_a_multiline_value_keeps_its_lines(self) -> None:
        body = RATIONALE + "\n- a point\n- another point"

        assert parse_reflection_text(reflection_text(rationale=body)).rationale == body

    def test_a_missing_rationale_section_is_refused(self) -> None:
        with pytest.raises(ReflectionRejected):
            parse_reflection_text("[[ ## reasoning ## ]]\nthinking\n")

    @pytest.mark.parametrize(
        "text",
        ["x", "X", "placeholder", "PLACEHOLDER", "n/a", "N/A.", "None", "TBD", "", "  ", "-"],
    )
    def test_known_stand_ins_are_placeholders(self, text: str) -> None:
        assert is_placeholder(text)

    @pytest.mark.parametrize("text", ["Cache the query", "Skip recall", "The turn was slow"])
    def test_real_text_is_not_a_placeholder(self, text: str) -> None:
        assert not is_placeholder(text)

    def test_a_clean_turn_with_a_real_rationale_passes(self) -> None:
        check_substance(parse_reflection_text(reflection_text()))

    @pytest.mark.parametrize(
        ("fields", "named"),
        [
            ({"rationale": "x"}, ["rationale"]),
            ({"rationale": "No rationale"}, ["rationale"]),
            ({"rationale": "Short."}, ["rationale"]),
            (
                {"proposed_change_what": "Do X", "proposed_change_why": "ok"},
                ["proposed_change_why"],
            ),
            (
                {
                    "proposed_change_what": "Do X",
                    "proposed_change_why": "placeholder",
                    "proposed_change_how": "x",
                },
                ["proposed_change_why", "proposed_change_how"],
            ),
        ],
    )
    def test_a_placeholder_or_a_short_required_text_is_refused(
        self, fields: dict[str, str], named: list[str]
    ) -> None:
        out = parse_reflection_text(reflection_text(**fields))
        # reflection_text fills a missing why and how: put the test's own back.
        out = ReflectionOutput.model_validate({**out.model_dump(), **fields})

        with pytest.raises(ReflectionRejected) as raised:
            check_substance(out)

        assert all(name in str(raised.value) for name in named)

    def test_the_minimum_sits_below_every_recorded_old_rationale(self) -> None:
        """The recorded signature-path answers held 960 characters or more."""
        assert MIN_RATIONALE_CHARS < 200

    def test_the_default_helper_texts_pass(self) -> None:
        assert len(RATIONALE) >= MIN_RATIONALE_CHARS and WHY and HOW


# ── The stored record (AC-3) ──────────────────────────────────────────────────


def _json_types(entry: CaptainLogEntry) -> dict[str, str]:
    return {k: type(v).__name__ for k, v in entry.model_dump(mode="json").items()}


class TestTheStoredRecord:
    """Both paths write the same fields, and the readers take either record."""

    @pytest.mark.asyncio
    async def test_both_paths_write_every_field_of_the_model(self) -> None:
        with stub_reflection(events=_FAILED_EVENTS, response=reflection_response(**_FULL)):
            from_model = await _run()
        with stub_reflection(events=_FAILED_EVENTS, raises=LLMClientError("down")):
            basic = await _run()

        fields = set(CaptainLogEntry.model_fields)
        assert set(from_model.model_dump()) == fields == set(basic.model_dump())
        # Same JSON type for every field that both records fill.
        a, b = _json_types(from_model), _json_types(basic)
        assert {k: (a[k], b[k]) for k in a if "NoneType" not in (a[k], b[k]) and a[k] != b[k]} == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["model", "basic"])
    async def test_a_record_survives_the_store_and_the_promotion_reader(self, path: str) -> None:
        if path == "model":
            with stub_reflection(events=_FAILED_EVENTS, response=reflection_response(**_FULL)):
                entry = await _run()
        else:
            with stub_reflection(events=_FAILED_EVENTS, raises=LLMClientError("down")):
                entry = await _run()
        entry = entry.model_copy(
            update={"entry_id": "CL-1", "timestamp": datetime.now(timezone.utc)}
        )

        stored = CaptainLogEntry.model_validate_json(entry.model_dump_json())

        assert stored == entry
        assert stored.rationale
        if stored.proposed_change is not None:
            description = _format_linear_description(stored)
            assert "Cache search_memory results" in description

    def test_the_stored_model_is_not_touched_by_this_change(self) -> None:
        """The field names and types are the ones of ``models.py``; DSPy never defined them."""
        source = (_ROOT / "src/personal_agent/captains_log/reflection_output.py").read_text()
        assert "CaptainLogEntry" not in source


# ── A cloud deployment (AC-4) ─────────────────────────────────────────────────

_CLOUD_KEY = "gpt-6-luna"
#: The cost gate reads the session as a UUID, as every real session id is.
_SESSION = "0d6c1e5a-0000-4000-8000-000000001938"
_CLOUD_RATIONALE = RATIONALE + " (cloud)"


def _chat_body(**fields: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-fre1938",
        "object": "chat.completion",
        "created": 1760900000,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": reflection_text(**{"rationale": _CLOUD_RATIONALE, **fields}),
                },
            }
        ],
        "usage": {"prompt_tokens": 1405, "completion_tokens": 172, "total_tokens": 1577},
    }


def _gate() -> MagicMock:
    gate = MagicMock()
    gate.reserve = AsyncMock(return_value="res-fre1938")
    gate.commit = AsyncMock()
    gate.refund = AsyncMock()
    return gate


def _cloud_patches(gate: MagicMock) -> list[Any]:
    return [
        patch("litellm.completion_cost", return_value=0.0002265),
        patch("personal_agent.cost_gate.get_default_gate", return_value=gate),
        patch("personal_agent.cost_gate.load_budget_config", return_value=MagicMock()),
        patch(
            "personal_agent.llm_client.cost_estimator.estimate_reservation_for_call",
            return_value=Decimal("0.01"),
        ),
        patch(
            "personal_agent.llm_client.cost_tracker.get_cost_tracker_service",
            return_value=AsyncMock(),
        ),
        patch(
            "personal_agent.config.settings.get_settings",
            return_value=MagicMock(anthropic_api_key="k", openai_api_key="k", scaleway_api_key="k"),
        ),
        patch("personal_agent.config.resolve_role_model_key", return_value=_CLOUD_KEY),
        patch.object(reflection, "_binding_mode", return_value=None),
        patch.object(reflection, "_fetch_trace_events", AsyncMock(return_value=[])),
    ]


class TestACloudDeployment:
    """The reflection no longer leaves on a client of its own: guard and cost gate apply."""

    @pytest.mark.asyncio
    async def test_the_request_rides_the_guarded_client_and_the_cost_gate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent: list[tuple[httpx.Request, bool]] = []

        async def _fake_send(
            self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
        ) -> httpx.Response:
            hooks = self.event_hooks.get("request", [])
            guarded = any(getattr(hook, "func", hook) is _guard_request_hook for hook in hooks)
            sent.append((request, guarded))
            return httpx.Response(
                200,
                json=_chat_body(proposed_change_what="Cache the repeated query"),
                request=request,
            )

        gate = _gate()
        monkeypatch.setattr(httpx.AsyncClient, "send", _fake_send)
        litellm_client_module._guarded_httpx_clients.clear()
        litellm_client_module._guarded_async_http_handlers.clear()
        from contextlib import ExitStack

        with ExitStack() as stack:
            for p in _cloud_patches(gate):
                stack.enter_context(p)
            entry = await _run(session_id=_SESSION)

        assert [r.url.path for r, _ in sent] == ["/v1/chat/completions"]
        assert all(guarded for _, guarded in sent), "the layer-2 hook must be on the client"
        body = json.loads(sent[0][0].content)
        assert "tools" not in body and "tool_choice" not in body
        assert body["messages"][0]["content"] == REFLECTION_SYSTEM_PROMPT
        gate.reserve.assert_awaited_once()
        assert gate.reserve.await_args.kwargs["role"] == "captains_log"
        gate.commit.assert_awaited_once()
        assert entry.rationale == _CLOUD_RATIONALE
        assert entry.proposed_change is not None

    @pytest.mark.asyncio
    async def test_a_blocked_vendor_host_stops_the_reflection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host = str(httpx.URL(litellm_client_module._KNOWN_DEFAULT_HOSTS["openai"]).host)
        guard = DomainGuard(cache_path=Path("telemetry/security/_unused_test_blocklist.json"))
        guard._blocklist = frozenset({host})
        guard._last_loaded = datetime.now(timezone.utc)
        reached: list[str] = []

        def _sentinel(request: httpx.Request) -> httpx.Response:
            reached.append(str(request.url))
            raise AssertionError(f"a transport was reached: {request.url}")

        async def _sentinel_async(self: Any, request: httpx.Request) -> httpx.Response:
            return _sentinel(request)

        checked: list[str] = []
        real_check = guard.check_url

        def _spy(url: str, *args: Any, **kwargs: Any) -> Any:
            checked.append(url)
            return real_check(url, *args, **kwargs)

        monkeypatch.setattr(guard, "check_url", _spy)
        gate = _gate()
        monkeypatch.setattr(litellm_client_module, "check_egress_or_raise", lambda *a, **kw: None)
        monkeypatch.setattr(litellm_client_module, "get_domain_guard", lambda: guard)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _sentinel_async)
        monkeypatch.setattr(
            AsyncHTTPHandler,
            "create_async_transport",
            staticmethod(lambda *a, **kw: httpx.MockTransport(_sentinel)),
        )
        litellm_client_module._guarded_httpx_clients.clear()
        litellm_client_module._guarded_async_http_handlers.clear()
        from contextlib import ExitStack

        with ExitStack() as stack:
            for p in _cloud_patches(gate):
                stack.enter_context(p)
            logs_cm = structlog.testing.capture_logs()
            logs = stack.enter_context(logs_cm)
            entry = await _run(session_id=_SESSION)

        assert reached == []
        gate.reserve.assert_awaited_once()  # the cost gate saw the call before the guard refused
        gate.commit.assert_not_awaited()  # nothing was billed
        assert entry.rationale.startswith("Completed task with 3 steps"), "the basic reflection"
        failed = [e for e in logs if e["event"] == "all_reflection_methods_failed_fallback_basic"]
        assert len(failed) == 1
        # The layer-2 hook checked this call's own request URL, and the guard refused it.
        assert any(
            httpx.URL(url).host == host and url.endswith("/chat/completions") for url in checked
        )


# ── The retry path (AC-6) ─────────────────────────────────────────────────────


class TestTheRetryPathStillWorks:
    """litellm imports ``tenacity`` when a call with ``num_retries`` fails. Only DSPy brought it in.

    The OpenAI SDK retries a 5xx on its own first. litellm's own retry loop
    (``acompletion_with_retries``, which needs ``tenacity``) runs after the SDK gave up, so a
    transport that fails every time shows it: the second loop adds requests.
    """

    def test_pyproject_declares_tenacity_directly(self) -> None:
        deps = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
        assert any(re.match(r"tenacity\b", d) for d in deps)

    @staticmethod
    async def _failing_call(monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
        """Dispatch one call against a transport that always answers 500.

        Returns:
            ``(requests that reached the transport, calls of litellm's retry loop)``.
        """
        import litellm

        attempts: list[int] = []
        loop_calls: list[int] = []

        async def _always_500(
            self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
        ) -> httpx.Response:
            attempts.append(1)
            return httpx.Response(500, json={"error": {"message": "boom"}}, request=request)

        real_loop = litellm.acompletion_with_retries

        async def _spy(*args: Any, **kwargs: Any) -> Any:
            loop_calls.append(1)
            return await real_loop(*args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "send", _always_500)
        monkeypatch.setattr(litellm, "acompletion_with_retries", _spy)
        litellm_client_module._guarded_httpx_clients.clear()
        litellm_client_module._guarded_async_http_handlers.clear()
        from contextlib import ExitStack

        from personal_agent.llm_client.factory import get_llm_client_for_key
        from tests._helpers.trace import make_test_ctx

        client = get_llm_client_for_key(_CLOUD_KEY, budget_role="captains_log")
        with ExitStack() as stack:
            for p in _cloud_patches(_gate()):
                stack.enter_context(p)
            with pytest.raises(Exception):  # noqa: B017, PT011 - the client's own wrapper type
                await client.respond(
                    role=ModelRole.CAPTAINS_LOG,
                    messages=[{"role": "user", "content": "hi"}],
                    trace_ctx=make_test_ctx("fre1938"),
                    max_retries=2,
                )
        return len(attempts), len(loop_calls)

    @pytest.mark.asyncio
    async def test_a_failing_call_runs_litellms_retry_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        attempts, loop_calls = await self._failing_call(monkeypatch)

        assert loop_calls == 1, "litellm's retry loop did not run"
        assert attempts > 3, "the loop sent no request beyond the SDK's own retries"

    @pytest.mark.asyncio
    async def test_the_loop_needs_tenacity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The seeded negative: without ``tenacity`` the loop cannot retry, so fewer requests leave."""
        with_tenacity, _ = await self._failing_call(monkeypatch)
        monkeypatch.setitem(sys.modules, "tenacity", None)  # `import tenacity` raises ImportError
        without_tenacity, loop_calls = await self._failing_call(monkeypatch)

        assert loop_calls == 1
        assert without_tenacity < with_tenacity


# ── DSPy does not return (AC-1) ───────────────────────────────────────────────

_SCANNED = ("src", "scripts", "tests", "experiments")
_SELF = Path(__file__).resolve()


class TestDspyDoesNotReturn:
    def test_no_python_file_imports_dspy(self) -> None:
        pattern = re.compile(r"^\s*(import|from)\s+dspy\b", re.MULTILINE)
        offenders = [
            str(path.relative_to(_ROOT))
            for top in _SCANNED
            for path in (_ROOT / top).rglob("*.py")
            if path.resolve() != _SELF and pattern.search(path.read_text(encoding="utf-8"))
        ]
        assert offenders == []

    def test_pyproject_and_the_lock_hold_no_dspy(self) -> None:
        pyproject = tomllib.loads((_ROOT / "pyproject.toml").read_text())
        declared = [
            *pyproject["project"]["dependencies"],
            *(d for group in pyproject.get("dependency-groups", {}).values() for d in group),
            *(
                d
                for extra in pyproject["project"].get("optional-dependencies", {}).values()
                for d in extra
            ),
        ]
        assert [d for d in declared if isinstance(d, str) and re.match(r"dspy\b", d, re.I)] == []
        lock = tomllib.loads((_ROOT / "uv.lock").read_text())
        names = {package["name"] for package in lock["package"]}
        assert "dspy" not in names
        assert "dspy" not in {
            dep["name"] for package in lock["package"] for dep in package.get("dependencies", [])
        }

    def test_the_removed_modules_are_gone(self) -> None:
        for gone in (
            "src/personal_agent/captains_log/reflection_dspy.py",
            "src/personal_agent/llm_client/dspy_adapter.py",
            "src/personal_agent/llm_client/dspy_gate.py",
        ):
            assert not (_ROOT / gone).exists(), gone
