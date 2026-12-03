"""FRE-1292: one owner message when a background model role fails three times in a row.

Every test drives the real ``LiteLLMClient.respond`` on the cloud path (``litellm.acompletion``
patched) or on the local path (the HTTP transport patched). The sender ``push_to_owner`` is a mock
in every test, and no test calls a model.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import ast
import asyncio
import importlib
import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import pytest
import yaml  # type: ignore[import-untyped]

from personal_agent.llm_client import litellm_client as litellm_client_module
from personal_agent.llm_client import role_failure_alerts as alerts
from personal_agent.llm_client.concurrency import InferenceSlotTimeout
from personal_agent.llm_client.types import ModelRole
from tests._helpers.trace import make_test_ctx
from tests.personal_agent.llm_client import test_local_via_litellm as local_harness

_REPO = Path(__file__).resolve().parents[3]
_SECRET = "sk-test-SECRET-123 and the private prompt text"

Outcome = BaseException | str  # an exception to raise, or "ok"


# Every name that `_cloud_call` and `_local_call` patch, with the object that is there at import.
# A patch that does not end in the reverse order of its start restores the wrong object and leaks
# into the rest of the session, so `_no_patch_leaks` checks identity after each test.
_PATCHED_NAMES: tuple[tuple[str, str], ...] = (
    ("litellm", "acompletion"),
    ("litellm", "completion_cost"),
    ("personal_agent.cost_gate", "get_default_gate"),
    ("personal_agent.cost_gate", "load_budget_config"),
    ("personal_agent.llm_client.cost_estimator", "estimate_reservation_for_call"),
    ("personal_agent.llm_client.history_sanitiser", "sanitise_messages"),
    ("personal_agent.llm_client.cost_tracker", "get_cost_tracker_service"),
    ("personal_agent.config.settings", "get_settings"),
    ("personal_agent.llm_client.litellm_client", "get_inference_concurrency_controller"),
    ("personal_agent.llm_client.factory", "load_model_config"),
    ("personal_agent.config", "load_model_config"),
    ("personal_agent.telemetry.spans", "get_tracer"),
)


def _resolve(module: str, dotted: str) -> object:
    obj: object = importlib.import_module(module)
    for part in dotted.split("."):
        obj = getattr(obj, part)
    return obj


_ORIGINALS = {(m, n): _resolve(m, n) for m, n in _PATCHED_NAMES}


@pytest.fixture(autouse=True)
def _no_patch_leaks() -> Iterator[None]:
    """Fail a test that leaves one of this file's patches in place (the CI leak of PR 1496)."""
    yield
    leaked = [f"{m}.{n}" for (m, n), orig in _ORIGINALS.items() if _resolve(m, n) is not orig]
    assert not leaked, f"patches leaked past the test: {leaked}"


@pytest.fixture
def push() -> Iterator[AsyncMock]:
    """The owner sender, mocked. It reports a delivered message."""
    sender = AsyncMock(return_value=True)
    with patch.object(alerts, "push_to_owner", sender):
        yield sender


def _ok_response() -> MagicMock:
    usage = MagicMock()
    usage.prompt_tokens = 10
    usage.completion_tokens = 5
    usage.total_tokens = 15
    usage.cache_read_input_tokens = None
    usage.cache_creation_input_tokens = None
    usage.prompt_tokens_details = None
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = "hello"
    response.choices[0].message.tool_calls = None
    response.usage = usage
    response.id = "resp_1"
    return response


def _bad_request() -> litellm.exceptions.BadRequestError:
    return litellm.exceptions.BadRequestError(
        message=f"You have reached your specified API usage limits. {_SECRET}",
        model="claude-sonnet-4-6",
        llm_provider="anthropic",
        response=httpx.Response(400, request=httpx.Request("POST", "https://api.example.test/v1")),
    )


def _cloud_client() -> Any:
    from personal_agent.llm_client.litellm_client import LiteLLMClient

    return LiteLLMClient(
        model_id="claude-sonnet-4-6",
        provider="anthropic",
        max_tokens=256,
        budget_role="captains_log",
    )


@contextmanager
def _cloud_patches(
    outcome: Outcome,
    *,
    gate_error: BaseException | None = None,
    slot_error: BaseException | None = None,
    provider_call: AsyncMock | None = None,
) -> Iterator[None]:
    """Patch the cloud path once, so the provider call ends in ``outcome``.

    Enter it once per test. Calls that run at the same time must share one entry: patches that
    overlap and end out of order restore the wrong object and leak.
    """
    gate = MagicMock()
    gate.reserve = AsyncMock(return_value="res-1", side_effect=gate_error)
    gate.commit = AsyncMock()
    gate.refund = AsyncMock()
    tracker = AsyncMock()
    acompletion = provider_call or (
        AsyncMock(return_value=_ok_response())
        if outcome == "ok"
        else AsyncMock(side_effect=outcome)
    )
    controller = MagicMock()
    controller.request_slot = MagicMock(side_effect=slot_error)
    slot_patch = (
        patch(
            "personal_agent.llm_client.litellm_client.get_inference_concurrency_controller",
            return_value=controller,
        )
        if slot_error is not None
        else nullcontext()
    )
    with (
        slot_patch,
        patch("litellm.acompletion", acompletion),
        patch("litellm.completion_cost", return_value=0.001),
        patch("personal_agent.cost_gate.get_default_gate", return_value=gate),
        patch("personal_agent.cost_gate.load_budget_config", return_value=MagicMock()),
        patch(
            "personal_agent.llm_client.cost_estimator.estimate_reservation_for_call",
            return_value=Decimal("0.01"),
        ),
        patch(
            "personal_agent.llm_client.history_sanitiser.sanitise_messages",
            side_effect=lambda msgs, trace_id: (msgs, []),
        ),
        patch(
            "personal_agent.llm_client.cost_tracker.get_cost_tracker_service", return_value=tracker
        ),
        patch(
            "personal_agent.config.settings.get_settings",
            return_value=MagicMock(anthropic_api_key="test-key", openai_api_key=None),
        ),
    ):
        yield


async def _respond(role: ModelRole = ModelRole.CAPTAINS_LOG) -> Any:
    """One ``respond()`` on a new cloud client. Run it inside ``_cloud_patches``."""
    return await _cloud_client().respond(
        role=role,
        messages=[{"role": "user", "content": "hello"}],
        trace_ctx=make_test_ctx("fre1292"),
    )


async def _cloud_call(
    outcome: Outcome,
    *,
    role: ModelRole = ModelRole.CAPTAINS_LOG,
    gate_error: BaseException | None = None,
    slot_error: BaseException | None = None,
) -> Any:
    """Run one ``respond()`` on the cloud path where the provider call ends in ``outcome``."""
    with _cloud_patches(outcome, gate_error=gate_error, slot_error=slot_error):
        return await _respond(role)


async def _swallow(coro: Any) -> None:
    try:
        await coro
    except BaseException:  # noqa: BLE001 - the caller's view of a failed call
        pass


async def _local_call(role: ModelRole, *, status: int | None) -> Any:
    """Run one ``respond()`` on the local path against a patched transport.

    ``status`` ``None`` answers with a plain stream; any other status answers with that error.
    """
    from personal_agent.llm_client.factory import get_llm_client_for_key

    catalog = local_harness._local_catalog()

    async def _handle(_self: Any, request: httpx.Request) -> httpx.Response:
        if status is not None:
            return httpx.Response(status, json={"error": {"message": _SECRET}}, request=request)
        return httpx.Response(
            200,
            content=local_harness._plain_stream(),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    gate = MagicMock()
    gate.reserve = AsyncMock(side_effect=AssertionError("local placement has no cost gate"))
    tracker = AsyncMock()
    with ExitStack() as stack:
        stack.enter_context(
            patch("personal_agent.llm_client.factory.load_model_config", return_value=catalog)
        )
        stack.enter_context(patch("personal_agent.config.load_model_config", return_value=catalog))
        stack.enter_context(patch("personal_agent.cost_gate.get_default_gate", return_value=gate))
        stack.enter_context(
            patch(
                "personal_agent.llm_client.cost_tracker.get_cost_tracker_service",
                return_value=tracker,
            )
        )
        stack.enter_context(
            patch(
                "personal_agent.telemetry.spans.get_tracer",
                return_value=local_harness._real_tracer(),
            )
        )
        stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _handle))
        client = get_llm_client_for_key(local_harness.BUDGET_KEY, budget_role="captains_log")
        client._egress_guard = local_harness._permissive_guard()
        return await client.respond(
            role=role,
            messages=[{"role": "user", "content": "hello"}],
            trace_ctx=make_test_ctx("fre1292"),
        )


@pytest.fixture(autouse=True)
def _fresh_concurrency() -> Iterator[None]:
    from personal_agent.llm_client.concurrency import set_inference_concurrency_controller

    set_inference_concurrency_controller(None)
    yield
    set_inference_concurrency_controller(None)


@pytest.fixture(autouse=True)
def _clear_guarded_client_caches() -> Iterator[None]:
    yield
    litellm_client_module._guarded_httpx_clients.clear()
    litellm_client_module._guarded_async_http_handlers.clear()


def _text(push: AsyncMock) -> str:
    assert push.await_args is not None
    return str(push.await_args.args[0])


async def _settle() -> None:
    await alerts.wait_for_pending_alerts()


# ── AC-1: three failures in a row, one message, on each path ──────────────


class TestThreeInARow:
    @pytest.mark.asyncio
    async def test_cloud_path_sends_one_message_at_the_third_failure(self, push: AsyncMock) -> None:
        for _ in range(2):
            await _swallow(_cloud_call(_bad_request()))
        await _settle()
        push.assert_not_called()
        await _swallow(_cloud_call(_bad_request()))
        await _settle()
        push.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_local_path_sends_one_message_at_the_third_failure(self, push: AsyncMock) -> None:
        for _ in range(2):
            await _swallow(_local_call(ModelRole.ENTITY_EXTRACTION, status=500))
        await _settle()
        push.assert_not_called()
        await _swallow(_local_call(ModelRole.ENTITY_EXTRACTION, status=500))
        await _settle()
        push.assert_awaited_once()
        assert "entity_extraction" in _text(push)

    @pytest.mark.asyncio
    async def test_local_failure_is_one_count_not_two(self, push: AsyncMock) -> None:
        """``respond`` hands the local path to ``_respond_local``: a failure counts once."""
        await _swallow(_local_call(ModelRole.ENTITY_EXTRACTION, status=500))
        await _swallow(_local_call(ModelRole.ENTITY_EXTRACTION, status=500))
        await _settle()
        push.assert_not_called()
        assert alerts._states["entity_extraction"].failures == 2


# ── AC-2: the incident shape ──────────────────────────────────────────────


class TestIncidentShape:
    @pytest.mark.asyncio
    async def test_186_failures_send_one_message_and_it_comes_at_the_third(
        self, push: AsyncMock
    ) -> None:
        sent_after: list[int] = []
        for n in range(1, 187):
            await _swallow(_cloud_call(_bad_request()))
            await _settle()
            if push.await_count and not sent_after:
                sent_after.append(n)
        assert sent_after == [3]
        push.assert_awaited_once()


# ── AC-3: no message ──────────────────────────────────────────────────────


class TestNoMessage:
    @pytest.mark.asyncio
    async def test_two_failures_a_success_two_failures(self, push: AsyncMock) -> None:
        await _swallow(_cloud_call(_bad_request()))
        await _swallow(_cloud_call(_bad_request()))
        await _cloud_call("ok")
        await _swallow(_cloud_call(_bad_request()))
        await _swallow(_cloud_call(_bad_request()))
        await _settle()
        push.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_canceled_call_is_not_a_failure(self, push: AsyncMock) -> None:
        for _ in range(5):
            with pytest.raises(asyncio.CancelledError):
                await _cloud_call(asyncio.CancelledError())
        await _settle()
        push.assert_not_called()
        assert "captains_log" not in alerts._states

    @pytest.mark.asyncio
    async def test_a_cost_gate_refusal_is_not_a_failure(self, push: AsyncMock) -> None:
        from personal_agent.cost_gate import BudgetDenied

        denied = BudgetDenied(
            role="captains_log",
            time_window="daily",
            current_spend=Decimal("1"),
            cap=Decimal("1"),
            window_resets_at=datetime.now(UTC),
            denial_reason="cap",
        )
        for _ in range(5):
            with pytest.raises(BudgetDenied):
                await _cloud_call("ok", gate_error=denied)
        await _settle()
        push.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_inference_slot_timeout_is_not_a_failure(self, push: AsyncMock) -> None:
        for _ in range(5):
            await _swallow(_cloud_call("ok", slot_error=InferenceSlotTimeout("busy")))
        await _settle()
        push.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", [ModelRole.PRIMARY, ModelRole.SUB_AGENT, ModelRole.VISION])
    async def test_a_role_outside_the_list_never_counts(
        self, push: AsyncMock, role: ModelRole
    ) -> None:
        for _ in range(5):
            await _swallow(_cloud_call(_bad_request(), role=role))
        await _settle()
        push.assert_not_called()
        assert role.value not in alerts._states

    @pytest.mark.asyncio
    async def test_a_quiet_role_sends_nothing(self, push: AsyncMock) -> None:
        await _settle()
        push.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_own_timeout_is_a_failure(self, push: AsyncMock) -> None:
        timeout = litellm.exceptions.Timeout(
            message="timed out", model="m", llm_provider="anthropic"
        )
        for _ in range(3):
            await _swallow(_cloud_call(timeout))
        await _settle()
        push.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_roles_count_apart(self, push: AsyncMock) -> None:
        for role in (ModelRole.CAPTAINS_LOG, ModelRole.INSIGHTS, ModelRole.SESSION_SUMMARY):
            await _swallow(_cloud_call(_bad_request(), role=role))
            await _swallow(_cloud_call(_bad_request(), role=role))
        await _settle()
        push.assert_not_called()


# ── AC-4: the message ─────────────────────────────────────────────────────


class TestMessage:
    @pytest.mark.asyncio
    async def test_names_role_model_class_and_status_and_holds_no_vendor_text(
        self, push: AsyncMock
    ) -> None:
        for _ in range(3):
            await _swallow(_cloud_call(_bad_request()))
        await _settle()
        text = _text(push)
        assert "captains_log" in text
        assert "anthropic/claude-sonnet-4-6" in text
        assert "BadRequestError" in text
        assert "HTTP 400" in text
        assert "sk-test" not in text
        assert "private prompt" not in text
        assert "usage limits" not in text

    @pytest.mark.asyncio
    async def test_local_message_holds_no_vendor_text(self, push: AsyncMock) -> None:
        for _ in range(3):
            await _swallow(_local_call(ModelRole.SESSION_SUMMARY, status=500))
        await _settle()
        text = _text(push)
        assert "session_summary" in text
        assert "HTTP 500" in text
        assert "sk-test" not in text
        assert "private prompt" not in text


# ── AC-5: re-arm ──────────────────────────────────────────────────────────


class TestRearm:
    @pytest.mark.asyncio
    async def test_a_success_then_three_failures_send_a_second_message(
        self, push: AsyncMock
    ) -> None:
        for _ in range(3):
            await _swallow(_cloud_call(_bad_request()))
        await _settle()
        await _cloud_call("ok")
        for _ in range(3):
            await _swallow(_cloud_call(_bad_request()))
        await _settle()
        assert push.await_count == 2

    @pytest.mark.asyncio
    async def test_a_message_ntfy_did_not_accept_is_tried_again(self, push: AsyncMock) -> None:
        push.return_value = False
        for _ in range(3):
            await _swallow(_cloud_call(_bad_request()))
        await _settle()
        assert push.await_count == 1
        await _swallow(_cloud_call(_bad_request()))
        await _settle()
        assert push.await_count == 2
        push.return_value = True
        await _swallow(_cloud_call(_bad_request()))
        await _settle()
        assert push.await_count == 3
        await _swallow(_cloud_call(_bad_request()))
        await _settle()
        assert push.await_count == 3

    @pytest.mark.asyncio
    async def test_two_calls_that_fail_at_once_send_one_message(self, push: AsyncMock) -> None:
        in_flight = 0
        peak = 0

        async def slow_failure(*args: Any, **kwargs: Any) -> Any:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            raise _bad_request()

        with _cloud_patches("ok", provider_call=AsyncMock(side_effect=slow_failure)):
            results = await asyncio.gather(*(_respond() for _ in range(6)), return_exceptions=True)
        assert peak > 1, "the calls did not overlap"
        assert all(isinstance(r, Exception) for r in results)
        await _settle()
        push.assert_awaited_once()


# ── AC-6: the alert code never reaches the caller ─────────────────────────


class TestAlertFailureIsolated:
    @pytest.mark.asyncio
    async def test_a_sender_that_raises_does_not_reach_the_caller(self, push: AsyncMock) -> None:
        push.side_effect = RuntimeError("ntfy down")
        for _ in range(3):
            with pytest.raises(Exception) as caught:  # the original model error, not RuntimeError
                await _cloud_call(_bad_request())
            assert "ntfy down" not in str(caught.value)
        await _settle()
        push.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_broken_counter_does_not_change_the_result_or_the_error(
        self, push: AsyncMock
    ) -> None:
        with patch.object(alerts, "note_success", side_effect=RuntimeError("boom")):
            response = await _cloud_call("ok")
        assert response["content"] == "hello"
        with patch.object(alerts, "note_failure", side_effect=RuntimeError("boom")):
            with pytest.raises(Exception) as caught:
                await _cloud_call(_bad_request())
        assert "boom" not in str(caught.value)


# ── The listed names are the names the client receives ────────────────────


class TestListedNames:
    def test_every_listed_name_is_a_binding_and_a_model_role(self) -> None:
        bindings = yaml.safe_load((_REPO / "config" / "model_roles.yaml").read_text())["bindings"]
        for name in alerts.WATCHED_ROLES:
            assert name in bindings, f"{name} is not a binding in config/model_roles.yaml"
            assert ModelRole(name).value == name

    def test_the_owner_visible_roles_are_not_listed(self) -> None:
        assert not alerts.WATCHED_ROLES & {"primary", "sub_agent", "artifact_builder", "vision"}

    def test_every_listed_role_is_passed_to_respond_by_production_code(self) -> None:
        """A name that no caller passes would never match and would stay silent forever."""
        used: set[str] = set()
        for path in (_REPO / "src" / "personal_agent").rglob("*.py"):
            if path.name == "types.py" and path.parent.name == "llm_client":
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "ModelRole"
                ):
                    used.add(node.attr.lower())
        assert {n for n in alerts.WATCHED_ROLES if n not in used} == set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", sorted(alerts.WATCHED_ROLES))
    async def test_the_real_client_alerts_under_each_listed_name(
        self, push: AsyncMock, name: str
    ) -> None:
        for _ in range(3):
            await _swallow(_cloud_call(_bad_request(), role=ModelRole(name)))
        await _settle()
        push.assert_awaited_once()
        assert f"role {name} failed" in _text(push)


def test_describe_failure_reads_class_names_and_status_only() -> None:
    try:
        try:
            raise ValueError(_SECRET)
        except ValueError as inner:
            err = RuntimeError("outer " + _SECRET)
            err.status_code = 503  # type: ignore[attr-defined]
            raise err from inner
    except RuntimeError as exc:
        classes, status = alerts.describe_failure(exc)
    assert classes == "RuntimeError > ValueError"
    assert status == 503
    assert json.dumps(classes).find("SECRET") == -1
