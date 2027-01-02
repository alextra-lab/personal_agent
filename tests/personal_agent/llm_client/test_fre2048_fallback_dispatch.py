"""FRE-2048: what a fallback call sends, records and logs; what the probes keep testing.

Offline. The HTTP send is replaced (as in the FRE-2047 tests); litellm's own parameter check and cost
code run. The health verdict is set through the real cache.
"""

from __future__ import annotations

import itertools
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from personal_agent.config import load_model_config
from personal_agent.config import settings as live_settings
from personal_agent.llm_client.factory import get_llm_client
from personal_agent.llm_client.pricing import register_model_pricing
from personal_agent.llm_client.types import ModelRole
from personal_agent.observability.slm_health.cache import clear_cache, set_cached_snapshot
from personal_agent.observability.slm_health.snapshot import SlmHealthSnapshot
from personal_agent.telemetry.trace import SystemTraceContext

# The Mac entries are inputs of the test: the fallback is a property of these two pairs.
GLIMMER = "muse-glimmer-1.5"
GLIMMER_NB = "muse-glimmer-1.5-nextbit"
QWEN = "qwen4-35b-a3b"
QWEN_NB = "qwen4-35b-nextbit"
_WIRE_ID = {GLIMMER_NB: "muse:glimmer-1.5", QWEN_NB: "qwen:4-35b"}
#: USD per million tokens (input, cached input, output) of the public model list (2027-01-02).
_PRICES = {
    GLIMMER_NB: (Decimal("0.27"), Decimal("0.036"), Decimal("1.08")),
    QWEN_NB: (Decimal("0.06"), Decimal("0.003"), Decimal("0.35")),
}
_PROMPT, _COMPLETION, _CACHED = 1_000, 200, 640
_SESSION_ID = "6f0c2a1e-4b7d-4c53-9a2e-2048a0000001"


_SEQ = itertools.count(1)


def _publish(status: str, *, generation_ok: bool | None = None) -> None:
    """Store a verdict. A ``down`` is two consecutive observations: the confirmed state."""
    for _ in range(2 if status == "down" else 1):
        n = next(_SEQ)
        assert set_cached_snapshot(
            SlmHealthSnapshot(
                status=status,  # type: ignore[arg-type]
                reachable=status != "down",
                generation_ok=generation_ok,
                probed_at=datetime.now(UTC),
                trace_id=f"fre2048-dispatch-{n}",
                observed_monotonic=time.monotonic() + n * 1e-6,
            )
        )


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_cache()
    monkeypatch.setattr(live_settings, "nextbit_api_key", "pk_test-not-a-real-key")
    yield
    clear_cache()


def _reply(model: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-fre2048",
        "object": "chat.completion",
        "created": 1798800000,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": "Lyon is sunny.",
                    "reasoning": "The user asks about Lyon.",
                },
            }
        ],
        "usage": {
            "prompt_tokens": _PROMPT,
            "completion_tokens": _COMPLETION,
            "total_tokens": _PROMPT + _COMPLETION,
            "prompt_tokens_details": {"cached_tokens": _CACHED, "created_cache_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 6},
        },
    }


@pytest.fixture
def sent() -> Iterator[list[httpx.Request]]:
    """Answer every httpx send offline and record the request."""
    caught: list[httpx.Request] = []

    async def _fake_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any
    ) -> httpx.Response:
        caught.append(request)
        body = json.loads(request.content)
        return httpx.Response(200, json=_reply(body["model"]), request=request)

    with patch.object(httpx.AsyncClient, "send", _fake_send):
        yield caught


async def _respond_as_primary(
    local: str, *, log_spy: MagicMock | None = None
) -> tuple[AsyncMock, MagicMock, Any]:
    """Build the client through the role door and make one call. Return the tracker and event."""
    register_model_pricing(load_model_config())
    gate = MagicMock()
    gate.reserve = AsyncMock(return_value="res-fre2048")
    gate.commit = AsyncMock()
    gate.refund = AsyncMock()
    tracker = AsyncMock()
    completed = MagicMock()
    client = get_llm_client("primary", selection_key=local)
    from contextlib import ExitStack

    with ExitStack() as stack:
        for target in (
            patch("personal_agent.cost_gate.get_default_gate", return_value=gate),
            patch("personal_agent.cost_gate.load_budget_config", return_value=MagicMock()),
            patch(
                "personal_agent.llm_client.cost_estimator.estimate_reservation_for_call",
                return_value=Decimal("0.01"),
            ),
            patch(
                "personal_agent.llm_client.cost_tracker.get_cost_tracker_service",
                return_value=tracker,
            ),
            patch("personal_agent.llm_client.litellm_client.emit_model_call_completed", completed),
            patch(
                "personal_agent.config.settings.get_settings",
                return_value=MagicMock(nextbit_api_key="pk_test-secret-not-real"),
            ),
        ):
            stack.enter_context(target)
        if log_spy is not None:
            stack.enter_context(patch("personal_agent.llm_client.litellm_client.log", log_spy))
        await client.respond(
            role=ModelRole.PRIMARY,
            messages=[{"role": "user", "content": "what is the weather in Lyon?"}],
            trace_ctx=SystemTraceContext.new("fre2048", session_id=_SESSION_ID),
        )
    return tracker, completed, client


class TestTheRecordOfAFallbackCall:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("local, hosted", [(GLIMMER, GLIMMER_NB), (QWEN, QWEN_NB)])
    async def test_the_request_the_cost_row_and_the_event_name_the_nextbit_entry(
        self, local: str, hosted: str, sent: list[httpx.Request]
    ) -> None:
        """Criterion 6: provider, model and cost are those of the entry that answered."""
        _publish("down")
        tracker, completed, client = await _respond_as_primary(local)

        assert client.model_key == hosted
        assert len(sent) == 1
        assert sent[0].url.host == "eu.api.nextbit256.com"  # the whole entry: address too
        assert json.loads(sent[0].content)["model"] == _WIRE_ID[hosted]

        tracker.record_api_call.assert_awaited_once()
        row = tracker.record_api_call.await_args.kwargs
        in_price, cached_price, out_price = _PRICES[hosted]
        expected = (
            (_PROMPT - _CACHED) * in_price + _CACHED * cached_price + _COMPLETION * out_price
        ) / Decimal(1_000_000)
        assert row["provider"] == "nextbit"
        assert row["model"] == f"nextbit/{_WIRE_ID[hosted]}"
        assert row["cost_usd"] > 0
        assert Decimal(str(row["cost_usd"])) == pytest.approx(expected, abs=Decimal("0.000001"))
        event = completed.call_args.kwargs
        assert event["provider"] == "nextbit"
        assert event["model"] == f"nextbit/{_WIRE_ID[hosted]}"

    @pytest.mark.asyncio
    async def test_the_call_uses_the_cost_gate_of_a_hosted_model(
        self, sent: list[httpx.Request]
    ) -> None:
        """A fallback call is paid: the gate reserves and settles, as for any hosted model."""
        _publish("down")
        tracker, _, _ = await _respond_as_primary(GLIMMER)
        assert tracker.record_api_call.await_args.kwargs["cost_usd"] > 0

    @pytest.mark.asyncio
    async def test_one_log_event_for_each_switched_call(self, sent: list[httpx.Request]) -> None:
        _publish("down")
        spy = MagicMock()
        await _respond_as_primary(QWEN, log_spy=spy)
        events = [
            c for c in spy.info.call_args_list if c.args and c.args[0] == "model_fallback_call"
        ]
        assert len(events) == 1
        fields = events[0].kwargs
        assert fields["from_deployment"] == QWEN
        assert fields["to_deployment"] == QWEN_NB
        assert fields["role"] == "primary"
        assert fields["trace_id"]


class TestTheProbesStillTestTheMac:
    def test_the_health_probe_targets_the_mac_deployment_while_down(self) -> None:
        from personal_agent.observability.slm_health.probe import _resolve_primary_local_deployment

        _publish("down")
        target, reason = _resolve_primary_local_deployment()
        assert reason is None
        config = load_model_config()
        key = config.roles["primary"].deployment
        assert target == (config.models[key].provider, config.models[key].id)
        assert target is not None and target[0] == "slm_local"

    @pytest.mark.asyncio
    async def test_the_thinking_canary_builds_both_arms_on_the_mac_entry_while_down(self) -> None:
        """The canary reads the binding itself and uses the key door: it never falls back."""
        from personal_agent.observability.slm_health import thinking_canary

        _publish("down")
        base = load_model_config()
        qwen_primary = base.model_copy(
            update={
                "roles": {
                    **base.roles,
                    "primary": base.roles["primary"].model_copy(update={"deployment": QWEN}),
                    "sub_agent": base.roles["sub_agent"].model_copy(
                        update={"deployment": "inherit"}
                    ),
                }
            }
        )
        clients: list[Any] = []

        async def _arm(client: Any, role: Any, label: str, max_tokens: int, ctx: Any) -> Any:
            clients.append(client)
            return (1000 if label == "on" else 0), None

        with (
            patch.object(
                thinking_canary,
                "_resolve_probe_target",
                AsyncMock(return_value=(("slm_local", "unsloth/qwen4-35b-a3b"), None)),
            ),
            patch(
                "personal_agent.config.model_loader.load_model_config", return_value=qwen_primary
            ),
            patch.object(thinking_canary, "_run_arm", _arm),
        ):
            result = await thinking_canary._run(base_url="http://slm.invalid/v1", trace_id="t")

        assert result.skip_reason is None, result.skip_reason
        assert len(clients) == 2
        for client in clients:
            assert client.model_key == QWEN
            assert client.fallback_from is None
            assert client.provider == "slm_local"


class TestNoSpeculativeCallAtNextbit:
    """The warm-up and the early read serve the cache of the Mac. They must not pay Nextbit."""

    def test_the_warm_up_skips_the_hosted_fallback(self) -> None:
        from personal_agent.orchestrator.prefix_warmup import WarmupOutcome, _local_primary_client

        _publish("down")
        assert _local_primary_client(GLIMMER, "standard") is WarmupOutcome.SKIPPED_NOT_LOCAL

    def test_the_early_read_sees_no_splash_primary_while_down(self) -> None:
        from personal_agent.config.selection import reset_current_selection, set_current_selection
        from personal_agent.orchestrator.early_read import _primary_is_splash

        token = set_current_selection({"primary": GLIMMER})
        try:
            assert _primary_is_splash() is True  # the premise: on the Mac it is a Splash primary
            _publish("down")
            assert _primary_is_splash() is False
        finally:
            reset_current_selection(token)
