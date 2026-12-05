# ruff: noqa: D101, D102, D103
"""The permission layer carries the owner's model choice on a card (ADR-0159 Amendment 1, Q2).

FRE-1824. A tool that registers a model-choice provider shows the models on its card, takes the
owner's answer, records the model in the durable decision and passes it on in the grant. A tool
with no provider is unchanged: no field on its card, no model in its record.
"""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.config import load_governance_config
from personal_agent.governance.models import Mode, ToolPolicy
from personal_agent.governance.session_rules import clear_session_rules
from personal_agent.orchestrator.tool_dispatch import dispatch_tool_call
from personal_agent.telemetry import TraceContext
from personal_agent.tools.executor import ApprovalGrant, ToolExecutionLayer
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition, ToolParameter
from personal_agent.transport.agui.ws_endpoint import ApprovalDecision
from personal_agent.transport.events import ApprovalModelChoice, ApprovalModelOption
from tests._helpers.permissions import use_rules

SESSION = "sess-1824"
_ALL_MODES = ["NORMAL", "ALERT", "DEGRADED"]

_CHOICE = ApprovalModelChoice(
    options=(
        ApprovalModelOption("glm", "GLM", "2.12", "6.49"),
        ApprovalModelOption("sonnet", "Sonnet", "2.00", "10.00"),
        ApprovalModelOption("sol", "Sol", "2.00", "10.00"),
    ),
    default="glm",
)


@pytest.fixture(autouse=True)
def _quiet() -> Iterator[None]:
    @asynccontextmanager
    async def _noop(**_kw: Any) -> AsyncIterator[None]:
        yield None

    clear_session_rules()
    settings_mock = MagicMock()
    settings_mock.approval_ui_enabled = True
    settings_mock.approval_timeout_seconds = 60.0
    with (
        patch("personal_agent.transport.agui.transport.phase_span", _noop),
        patch("personal_agent.tools.executor.settings", settings_mock),
    ):
        yield
    clear_session_rules()


class _Probe:
    def __init__(self) -> None:
        self.grants: list[ApprovalGrant | None] = []

    async def run(self, x: str = "", approval: ApprovalGrant | None = None) -> dict[str, Any]:
        self.grants.append(approval)
        return {"ran": True}


def _transport(answer: ApprovalDecision) -> MagicMock:
    transport = MagicMock()
    transport.request_tool_approval = AsyncMock(return_value=answer)
    transport.record_approval_decision = AsyncMock(return_value=None)
    return transport


def _layer(
    executor: Any, transport: MagicMock, provider: Any | None, name: str = "probe"
) -> ToolExecutionLayer:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name=name,
            description="probe",
            category="system_dangerous",
            parameters=[ToolParameter(name="x", type="string", description="x", required=False)],
            risk_level="high",
            allowed_modes=_ALL_MODES,
        ),
        executor,
        model_choice=provider,
    )
    config = copy.deepcopy(load_governance_config())
    config.tools[name] = ToolPolicy(allowed_in_modes=_ALL_MODES)
    mode_manager = MagicMock()
    mode_manager.get_current_mode.return_value = Mode.NORMAL
    return ToolExecutionLayer(
        registry=registry,
        governance_config=config,
        mode_manager=mode_manager,
        transport=transport,  # type: ignore[arg-type]
    )


async def _dispatch(layer: ToolExecutionLayer) -> dict[str, Any]:
    return await dispatch_tool_call(
        tool_call_id="call-9",
        tool_name="probe",
        arguments={"x": "1"},
        tool_layer=layer,
        trace_ctx=TraceContext.new_trace(),
        trace_id="t",
        session_id=SESSION,
        loaded_skills=set(),
        principal="primary",
    )


def _answer(decision: str, model: str | None = None) -> ApprovalDecision:
    return ApprovalDecision(decision=decision, model=model)  # type: ignore[arg-type]


class TestTheCardCarriesTheChoice:
    @pytest.mark.asyncio
    async def test_the_card_gets_the_models_from_the_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_rules(monkeypatch, ask=["probe"])
        transport = _transport(_answer("approve", "sonnet"))
        await _dispatch(_layer(_Probe().run, transport, AsyncMock(return_value=_CHOICE)))

        assert transport.request_tool_approval.await_args.kwargs["model_choice"] == _CHOICE

    @pytest.mark.asyncio
    async def test_a_tool_with_no_provider_gets_a_card_with_no_choice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_rules(monkeypatch, ask=["probe"])
        transport = _transport(_answer("approve"))
        probe = _Probe()
        await _dispatch(_layer(probe.run, transport, None))

        assert transport.request_tool_approval.await_args.kwargs["model_choice"] is None
        assert transport.record_approval_decision.await_args.kwargs["model_id"] is None
        assert probe.grants[0] is not None and probe.grants[0].model is None

    @pytest.mark.asyncio
    async def test_a_provider_that_fails_refuses_with_no_card(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_rules(monkeypatch, ask=["probe"])
        transport = _transport(_answer("approve"))
        probe = _Probe()
        result = await _dispatch(
            _layer(probe.run, transport, AsyncMock(side_effect=FileNotFoundError("broker.yaml")))
        )

        assert result["success"] is False
        transport.request_tool_approval.assert_not_awaited()
        transport.record_approval_decision.assert_not_awaited()
        assert probe.grants == []


class TestTheChoiceIsRecordedAndPassedOn:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", ["glm", "sonnet", "sol"])
    async def test_the_chosen_model_is_in_the_record_and_the_grant(
        self, monkeypatch: pytest.MonkeyPatch, model: str
    ) -> None:
        use_rules(monkeypatch, ask=["probe"])
        transport, probe = _transport(_answer("approve", model)), _Probe()
        result = await _dispatch(_layer(probe.run, transport, AsyncMock(return_value=_CHOICE)))

        assert result["success"] is True
        assert transport.record_approval_decision.await_args.kwargs["model_id"] == model
        assert probe.grants[0] is not None and probe.grants[0].model == model

    @pytest.mark.asyncio
    async def test_an_approval_with_no_choice_takes_the_default_and_records_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An old PWA sends no model. The row still names the model that the job will use."""
        use_rules(monkeypatch, ask=["probe"])
        transport, probe = _transport(_answer("approve")), _Probe()
        await _dispatch(_layer(probe.run, transport, AsyncMock(return_value=_CHOICE)))

        assert transport.record_approval_decision.await_args.kwargs["model_id"] == "glm"
        assert probe.grants[0] is not None and probe.grants[0].model == "glm"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", ["deny", "timeout", "connection_lost"])
    async def test_a_card_that_is_not_approved_records_no_model(
        self, monkeypatch: pytest.MonkeyPatch, answer: str
    ) -> None:
        use_rules(monkeypatch, ask=["probe"])
        transport, probe = _transport(_answer(answer, "sonnet")), _Probe()
        await _dispatch(_layer(probe.run, transport, AsyncMock(return_value=_CHOICE)))

        assert transport.record_approval_decision.await_args.kwargs["model_id"] is None
        assert probe.grants == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("forged", ["deepseek-v4.1-flash-scaleway", "", "GLM", "5"])
    async def test_a_model_that_the_card_did_not_offer_is_a_denial(
        self, monkeypatch: pytest.MonkeyPatch, forged: str
    ) -> None:
        use_rules(monkeypatch, ask=["probe"])
        transport, probe = _transport(_answer("approve", forged)), _Probe()
        result = await _dispatch(_layer(probe.run, transport, AsyncMock(return_value=_CHOICE)))

        assert result["success"] is False
        record = transport.record_approval_decision.await_args.kwargs
        assert record["decision"] == "deny"
        assert record["model_id"] is None
        assert probe.grants == []
