"""Tests for the expansion controller.

Tests the enforced expansion path: planner → validate → dispatch → synthesize.
Uses mocked LLM client and sub-agent runner.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.governance.models import Mode
from personal_agent.llm_client.types import LLMServerError, ModelRole
from personal_agent.orchestrator.expansion_controller import (
    ExpansionController,
    _validate_plan_json,
)
from personal_agent.orchestrator.expansion_types import ExpansionPlan, PlanTask
from personal_agent.orchestrator.sub_agent_types import SubAgentResult
from personal_agent.orchestrator.worker_types import (
    WORKER_TYPES,
    Finding,
    Gap,
    Thoroughness,
    WorkerReport,
    WorkerType,
    render_worker_report_summary,
)

# Force-import _run_dispatch's own lazy imports at module load rather than on
# first call. Several tests below assert fan-out-window arithmetic against a
# real clock; a cold first import inside _run_dispatch (the module has never
# been touched yet when this test file is run in isolation, e.g. via `-k`)
# costs tens to hundreds of ms and would skew those margins. Unused directly —
# imported for the caching side effect only.
from personal_agent.transport.agui.transport import phase_span as _  # noqa: F401


def _make_plan_json(tasks: int = 3) -> str:
    """Create valid plan JSON for testing.

    No ``constraints`` (FRE-1521): most callers assert ``spec.task`` equals the
    bare goal text — a populated constraint here would append a "Constraints:"
    line (see ``_render_worker_task``) and break every one of them. The one
    class that needs constraints (``TestPlannerCompletedTelemetryFRE1521``,
    for the per-task constraints-count log field) builds its own plan JSON.
    """
    plan = {
        "strategy": "HYBRID",
        "tasks": [
            {
                "name": f"task_{i}",
                "goal": f"Goal for task {i}",
                "type": "general",
            }
            for i in range(tasks)
        ],
    }
    return json.dumps(plan)


def _make_sub_agent_result(
    task_name: str = "task_0",
    success: bool = True,
    summary: str = "Result summary",
    cost_usd: float = 0.0,
    denied_tools: tuple[str, ...] = (),
    refused_tool_attempts: tuple[str, ...] = (),
    stated_tool_gap: str | None = None,
) -> SubAgentResult:
    return SubAgentResult(
        task_id=uuid4(),
        spec_task=task_name,
        summary=summary,
        full_output=summary,
        tools_used=[],
        token_count=50,
        duration_ms=2000,
        success=success,
        error=None if success else "Timeout",
        cost_usd=cost_usd,
        denied_tools=denied_tools,
        refused_tool_attempts=refused_tool_attempts,
        stated_tool_gap=stated_tool_gap,
    )


class TestValidatePlanJson:
    def test_valid_plan(self) -> None:
        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        assert len(plan.tasks) == 3
        assert plan.strategy == "HYBRID"

    def test_invalid_json(self) -> None:
        assert _validate_plan_json("not json") is None

    def test_missing_tasks(self) -> None:
        assert _validate_plan_json('{"strategy": "HYBRID"}') is None

    def test_empty_tasks(self) -> None:
        assert _validate_plan_json('{"strategy": "HYBRID", "tasks": []}') is None

    def test_task_missing_name(self) -> None:
        bad = '{"strategy": "HYBRID", "tasks": [{"goal": "g", "type": "general"}]}'
        assert _validate_plan_json(bad) is None

    def test_task_missing_goal(self) -> None:
        bad = '{"strategy": "HYBRID", "tasks": [{"name": "n", "type": "general"}]}'
        assert _validate_plan_json(bad) is None

    def test_caps_task_count_hybrid(self) -> None:
        """ADR-0150 D4: HYBRID holds at most 3 tasks — no reserved combine slot."""
        plan = _validate_plan_json(_make_plan_json(10))
        assert plan is not None
        assert len(plan.tasks) == 3

    def test_caps_task_count_decompose(self) -> None:
        plan = _validate_plan_json(_make_plan_json(10), "DECOMPOSE")
        assert plan is not None
        assert len(plan.tasks) == 5

    def test_expansion_budget_below_strategy_cap_binds(self) -> None:
        """FRE-1382 AC-2: budget below the strategy cap produces the smaller fan-out."""
        plan = _validate_plan_json(_make_plan_json(10), "HYBRID", max_tasks=1)
        assert plan is not None
        assert len(plan.tasks) == 1

    def test_expansion_budget_above_strategy_cap_still_caps_at_strategy(self) -> None:
        """FRE-1382 AC-2: budget above the strategy cap produces the strategy cap."""
        plan = _validate_plan_json(_make_plan_json(10), "HYBRID", max_tasks=10)
        assert plan is not None
        assert len(plan.tasks) == 3

    def test_negative_expansion_budget_does_not_widen_the_cap(self) -> None:
        """A negative budget must clamp to zero, not become a Python negative slice
        index (``tasks_raw[:-1]`` would otherwise keep 9 of 10 tasks).
        """
        assert _validate_plan_json(_make_plan_json(10), "HYBRID", max_tasks=-1) is None


class TestPlannerDiscoveryRetired:
    """FRE-884 / ADR-0150 D2 — retired plan fields are ignored, never obeyed.

    The old discovery-slice ``mode`` field is still ignored — ``SubAgentMode``
    only has PARALLEL_INFERENCE. The per-task ``tools`` list and free-text
    ``expected_output`` (FRE-1389) are ignored too: the worker type decides both.
    """

    @staticmethod
    def _legacy_plan(tools: object) -> str:
        return json.dumps(
            {
                "strategy": "HYBRID",
                "tasks": [
                    {
                        "name": "discover_flow",
                        "goal": "map the request flow",
                        "type": "general",
                        "mode": "tooled_sequential",
                        "tools": tools,
                        "expected_output": "a table",
                    }
                ],
            }
        )

    def test_mode_field_is_still_ignored(self) -> None:
        from personal_agent.orchestrator.expansion_types import SubAgentMode

        plan = _validate_plan_json(self._legacy_plan(["bash", "read"]))
        assert plan is not None
        assert plan.tasks[0].mode == SubAgentMode.PARALLEL_INFERENCE

    def test_legacy_tools_field_is_ignored(self) -> None:
        """ADR-0150 D2: a planner that still writes `tools` gets its type's tools, not these."""
        plan = _validate_plan_json(self._legacy_plan(["bash", "read"]))
        assert plan is not None
        assert plan.tasks[0].type == WorkerType.GENERAL
        assert not hasattr(plan.tasks[0], "tools")

    def test_non_list_tools_field_is_ignored(self) -> None:
        plan = _validate_plan_json(self._legacy_plan("run_python"))
        assert plan is not None

    def test_planner_prompt_never_mentions_tooled_sequential(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
        )

        assert "tooled_sequential" not in _build_planner_system_prompt(["run_python"])
        assert "tooled_sequential" not in _build_planner_system_prompt([])


class TestPlannerPromptToolSurface:
    """FRE-1389 / ADR-0150 D2: the planner prompt renders the registry with the LIVE grant."""

    def test_each_type_shows_its_description_and_granted_tools(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
        )

        prompt = _build_planner_system_prompt(["web_search", "run_python"])
        researcher = WORKER_TYPES[WorkerType.RESEARCHER].description
        general = WORKER_TYPES[WorkerType.GENERAL].description
        assert f"  - researcher: {researcher}. Tools granted now: web_search" in prompt
        assert f"  - general: {general}. Tools granted now: run_python" in prompt

    def test_the_schema_asks_for_type_and_thoroughness_not_tools(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
        )

        prompt = _build_planner_system_prompt(["web_search"])
        assert '"type": "researcher|general"' in prompt
        assert '"thoroughness": "quick|standard|thorough"' in prompt
        assert '"tools"' not in prompt
        assert '"expected_output"' not in prompt

    def test_empty_surface_keeps_every_type_with_no_tools(self) -> None:
        """A type stays pickable with no tools — a general worker can still answer."""
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
        )

        prompt = _build_planner_system_prompt([])
        assert prompt.count("Tools granted now: none") == 2
        assert "  - researcher: " in prompt
        assert "  - general: " in prompt

    def test_a_granted_tool_no_type_declares_is_never_rendered(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
        )

        assert "bash" not in _build_planner_system_prompt(["bash", "web_search"])

    def test_surface_lookup_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A governance/mode lookup error yields an empty surface, not a crash."""
        from personal_agent.config import GovernanceConfigError
        from personal_agent.orchestrator import expansion_controller as ec

        def _boom() -> None:
            raise GovernanceConfigError("boom")

        monkeypatch.setattr(ec, "get_current_mode", lambda: Mode.NORMAL)
        monkeypatch.setattr(ec, "load_governance_config", _boom)

        assert ec._current_sub_agent_tool_surface("t") == []

    def test_a_refused_decision_is_never_advertised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FRE-1463 — the one bug the decision-record shape can introduce.

        ``sub_agent_tools`` is a mapping now, so iterating it would offer every
        key to the planner, refusals included. The planner would then request a
        tool the grant evaluation then refuses, on every turn.
        """
        from personal_agent.governance.models import GovernanceConfig, SubAgentToolDecision
        from personal_agent.orchestrator import expansion_controller as ec

        config = GovernanceConfig(
            modes={},
            tools={},
            sub_agent_tools={
                "run_python": SubAgentToolDecision(granted=True, reason="granted"),
                "fetch_url": SubAgentToolDecision(granted=False, reason="refused on 2026-09-08"),
            },
        )
        monkeypatch.setattr(ec, "get_current_mode", lambda: Mode.NORMAL)
        monkeypatch.setattr(ec, "load_governance_config", lambda: config)

        assert ec._current_sub_agent_tool_surface("t") == ["run_python"]

    def test_the_live_surface_carries_the_new_grants(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FRE-1463 AC-2 (config half) — the planner may now ask for the new tools."""
        from personal_agent.orchestrator import expansion_controller as ec

        monkeypatch.setattr(ec, "get_current_mode", lambda: Mode.NORMAL)

        surface = ec._current_sub_agent_tool_surface("t")
        assert "web_search" in surface
        assert "search_memory" in surface
        # FRE-1564: the owner granted fetch_url ("2 yes"), reversing the FRE-1463 refusal.
        assert "fetch_url" in surface
        assert "search_logs" in surface
        assert "measure_model_latency" in surface
        assert "probe_services" in surface  # FRE-1803: granted, but the planner prompt omits it
        # FRE-1467 granted this one: FRE-1463 refused it only because it could
        # not work without an identity, and FRE-1467 threads the identity.
        assert "recall_personal_history" in surface

    @pytest.mark.parametrize("mode", [Mode.ALERT, Mode.DEGRADED])
    def test_the_denied_modes_advertise_nothing(
        self, mode: Mode, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FRE-1463 AC-5 — the revocation reaches the planner surface too."""
        from personal_agent.orchestrator import expansion_controller as ec

        monkeypatch.setattr(ec, "get_current_mode", lambda: mode)

        assert ec._current_sub_agent_tool_surface("t") == []


class TestExpansionControllerExecute:
    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @pytest.fixture
    def mock_llm(self) -> AsyncMock:
        client = AsyncMock()
        client.respond = AsyncMock(return_value=_make_plan_json(3))
        return client

    @pytest.mark.asyncio
    async def test_successful_expansion(
        self, controller: ExpansionController, mock_llm: AsyncMock
    ) -> None:
        """LLM produces valid plan → sub-agents execute → synthesis."""
        mock_results = [_make_sub_agent_result(f"task_{i}") for i in range(3)]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace",
                messages=[{"role": "user", "content": "Compare Redis, Memcached, and Hazelcast"}],
            )

        assert result.plan is not None
        assert len(result.sub_agent_results) == 3
        assert all(r.success for r in result.sub_agent_results)

    @pytest.mark.asyncio
    async def test_hybrid_emits_start_and_complete_telemetry(
        self,
        controller: ExpansionController,
        mock_llm: AsyncMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """HYBRID expansion emits hybrid_expansion_start and hybrid_expansion_complete (eval contract)."""
        caplog.set_level("INFO", logger="personal_agent.orchestrator.expansion_controller")
        mock_results = [_make_sub_agent_result(f"task_{i}") for i in range(3)]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace-hybrid-events",
                messages=[{"role": "user", "content": "Compare Redis, Memcached, and Hazelcast"}],
            )

        assert "hybrid_expansion_start" in caplog.text
        assert "hybrid_expansion_complete" in caplog.text

    @pytest.mark.asyncio
    async def test_fallback_on_invalid_plan(
        self, controller: ExpansionController, mock_llm: AsyncMock
    ) -> None:
        """LLM produces garbage → fallback planner engaged."""
        mock_llm.respond = AsyncMock(return_value="I'll just answer directly...")

        # Fallback planner for "Compare Redis and Memcached" (vs pattern) yields 3 tasks
        # (evaluate_redis, evaluate_memcached, synthesize_recommendation). Supply enough
        # mocks to cover any fallback plan size.
        mock_results = [
            _make_sub_agent_result("evaluate_redis"),
            _make_sub_agent_result("evaluate_memcached"),
            _make_sub_agent_result("synthesize_recommendation"),
        ]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis and Memcached",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace",
                messages=[],
            )

        assert result.plan is not None
        assert result.plan.is_fallback is True

    @pytest.mark.asyncio
    async def test_planner_timeout_triggers_fallback(
        self, controller: ExpansionController, mock_llm: AsyncMock
    ) -> None:
        """LLM planner times out → fallback planner engaged."""

        async def slow_respond(*args: Any, **kwargs: Any) -> str:
            await asyncio.sleep(100)
            return _make_plan_json()

        mock_llm.respond = slow_respond

        # Fallback planner for open-ended query yields 2 tasks (research + synthesis).
        # Supply enough mocks to cover both tasks.
        mock_results = [
            _make_sub_agent_result("research_analysis"),
            _make_sub_agent_result("synthesize_recommendation"),
        ]

        # Build a mock settings object with a very short planner timeout
        mock_settings = MagicMock()
        mock_settings.planner_timeout_seconds = 0.01

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=mock_results,
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.get_settings",
                return_value=mock_settings,
            ),
        ):
            result = await controller.execute(
                query="Research scaling approaches",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace",
                messages=[],
            )

        assert result.plan is not None
        assert result.plan.is_fallback is True

    @pytest.mark.asyncio
    async def test_partial_sub_agent_failure(
        self, controller: ExpansionController, mock_llm: AsyncMock
    ) -> None:
        """Some sub-agents fail → partial results returned."""
        mock_results = [
            _make_sub_agent_result("task_0", success=True),
            _make_sub_agent_result("task_1", success=False),
            _make_sub_agent_result("task_2", success=True),
        ]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace",
                messages=[],
            )

        assert len(result.sub_agent_results) == 3
        assert result.successful_count == 2
        assert result.failed_count == 1

    @pytest.mark.asyncio
    async def test_expansion_budget_bounds_llm_planned_dispatch(
        self, controller: ExpansionController
    ) -> None:
        """FRE-1382 AC-1/AC-2: a turn's expansion_budget must bound sub_agent_count.

        The planner LLM proposes 3 tasks (the strategy cap), but the turn's own
        load-shed budget is 1 — the invariant is that dispatch never exceeds it.
        """
        mock_llm = AsyncMock()
        # A Mapping response exercises the real planner path, not the fallback
        # (see test_planner_cost_captured_via_execute) — a bare str return
        # raises inside _run_planner's raw_response["content"] lookup, which
        # its broad except swallows into a silent fallback, defeating the
        # point of this test.
        mock_llm.respond = AsyncMock(return_value={"content": _make_plan_json(3), "cost_usd": 0.0})
        mock_results = [_make_sub_agent_result("task_0")]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace-budget",
                messages=[],
                expansion_budget=1,
            )

        assert result.plan is not None
        assert result.plan.is_fallback is False  # the LLM-planned path was taken
        assert len(result.plan.tasks) == 1
        assert len(result.sub_agent_results) == 1

    @pytest.mark.asyncio
    async def test_expansion_budget_above_strategy_cap_leaves_strategy_cap_binding(
        self, controller: ExpansionController
    ) -> None:
        """FRE-1382 AC-2: a budget above the strategy cap does not relax it."""
        mock_llm = AsyncMock()
        mock_llm.respond = AsyncMock(return_value={"content": _make_plan_json(10), "cost_usd": 0.0})
        mock_results = [_make_sub_agent_result(f"task_{i}") for i in range(3)]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace-budget-high",
                messages=[],
                expansion_budget=10,
            )

        assert result.plan is not None
        assert result.plan.is_fallback is False  # the LLM-planned path was taken
        assert len(result.plan.tasks) == 3

    @pytest.mark.asyncio
    async def test_expansion_budget_bounds_fallback_dispatch(
        self, controller: ExpansionController
    ) -> None:
        """FRE-1382 AC-2: the load-shed budget binds the fallback planner too."""
        mock_llm = AsyncMock()
        mock_llm.respond = AsyncMock(return_value="I'll just answer directly...")
        mock_results = [_make_sub_agent_result("evaluate_redis")]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis and Memcached",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace-fallback-budget",
                messages=[],
                expansion_budget=1,
            )

        assert result.plan is not None
        assert result.plan.is_fallback is True
        assert len(result.plan.tasks) == 1


class TestGracefulDegradation:
    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @pytest.fixture
    def mock_llm(self) -> AsyncMock:
        client = AsyncMock()
        client.respond = AsyncMock(return_value=_make_plan_json(3))
        return client

    @pytest.mark.asyncio
    async def test_all_subagents_fail_degraded_response(
        self, controller: ExpansionController, mock_llm: AsyncMock
    ) -> None:
        """All sub-agents fail → degraded=True."""
        mock_results = [_make_sub_agent_result(f"task_{i}", success=False) for i in range(3)]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace",
                messages=[],
            )

        assert result.degraded is True
        assert result.failed_count == 3

    @pytest.mark.asyncio
    async def test_synthesis_context_notes_failures(
        self, controller: ExpansionController, mock_llm: AsyncMock
    ) -> None:
        """Partial failure → synthesis context includes failure notes."""
        mock_results = [
            _make_sub_agent_result("task_0", success=True, summary="Redis is fast"),
            _make_sub_agent_result("task_1", success=False),
            _make_sub_agent_result("task_2", success=True, summary="Hazelcast scales"),
        ]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace",
                messages=[],
            )

        assert "FAILED" in result.synthesis_context
        assert "Redis is fast" in result.synthesis_context
        assert "Hazelcast scales" in result.synthesis_context
        # FRE-1360: the failure note is the harness's own instruction — trusted text in
        # the directives, never inside the worker reports.
        assert "The following sub-tasks failed" in result.synthesis_directives
        assert "The following sub-tasks failed" not in result.synthesis_context


class TestExpansionPhaseEvents:
    """ADR-0123 AC-8 (FRE-934): a fan-out is one EXPANSION parent + N SUB_AGENT children.

    Drives ``_run_dispatch`` with a hand-built 3-task plan (bypassing the planner /
    fallback) so the assertion is purely about phase pairing.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @staticmethod
    def _capture_phase_events(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
        import personal_agent.transport.agui.transport as transport_mod
        from personal_agent.transport.events import PhaseEndEvent, PhaseStartEvent

        captured: list[Any] = []

        async def _capture(event: Any, session_id: str) -> None:
            if isinstance(event, (PhaseStartEvent, PhaseEndEvent)):
                captured.append(event)

        monkeypatch.setattr(transport_mod, "_push_event", _capture)
        return captured

    @pytest.mark.asyncio
    async def test_three_children_one_parent_parent_ends_last(
        self,
        controller: ExpansionController,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from personal_agent.orchestrator.expansion_controller import ExpansionResult
        from personal_agent.transport.events import Phase, PhaseEndEvent, PhaseStartEvent

        events = self._capture_phase_events(monkeypatch)
        plan = _validate_plan_json(_make_plan_json(3))

        # Distinct per-task duration — phase pairing must hold regardless of how
        # long each child takes (dispatch is sequential, so completion order
        # matches dispatch order: 0, 1, 2).
        delays = {"Goal for task 0": 0.03, "Goal for task 1": 0.01, "Goal for task 2": 0.02}

        async def _delayed(**kwargs: Any) -> SubAgentResult:
            spec = kwargs["spec"]
            await asyncio.sleep(delays.get(spec.task, 0.01))
            return _make_sub_agent_result(spec.task)

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_delayed,
        ):
            await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-ac8",
                messages=[],
                result=ExpansionResult(),
                session_id=str(uuid4()),
            )

        starts = [e for e in events if isinstance(e, PhaseStartEvent)]
        ends = [e for e in events if isinstance(e, PhaseEndEvent)]

        parent_starts = [e for e in starts if e.phase is Phase.EXPANSION]
        child_starts = [e for e in starts if e.phase is Phase.SUB_AGENT]
        parent_ends = [e for e in ends if e.phase is Phase.EXPANSION]
        child_ends = [e for e in ends if e.phase is Phase.SUB_AGENT]

        # One parent, three children.
        assert len(parent_starts) == 1
        assert len(child_starts) == 3
        assert len(parent_ends) == 1
        assert len(child_ends) == 3

        parent_id = parent_starts[0].phase_id
        # Every child is parented to the one EXPANSION phase.
        assert {c.parent_id for c in child_starts} == {parent_id}
        # Children have distinct identities.
        assert len({c.phase_id for c in child_starts}) == 3
        # Each child start pairs with an end of the same phase_id.
        assert {c.phase_id for c in child_starts} == {c.phase_id for c in child_ends}

        # The parent ends only after the last child ends (AC-8).
        parent_end_pos = events.index(parent_ends[0])
        child_end_positions = [events.index(e) for e in child_ends]
        assert parent_end_pos > max(child_end_positions)

    @pytest.mark.asyncio
    async def test_no_session_emits_no_phase_events(
        self,
        controller: ExpansionController,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        events = self._capture_phase_events(monkeypatch)
        plan = _validate_plan_json(_make_plan_json(3))
        mock_results = [_make_sub_agent_result(f"task_{i}") for i in range(3)]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-no-session",
                messages=[],
                result=ExpansionResult(),
                session_id=None,
            )

        assert events == []


class TestExpansionResultCost:
    """FRE-501 — ExpansionResult exposes planner + sub-agent cost for the meter."""

    def test_cost_usd_zero_by_default(self) -> None:
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        assert ExpansionResult().cost_usd == 0.0
        assert ExpansionResult().planner_cost_usd == 0.0

    def test_cost_usd_sums_planner_and_subagents(self) -> None:
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        result = ExpansionResult(
            sub_agent_results=[
                _make_sub_agent_result("a", cost_usd=0.1),
                _make_sub_agent_result("b", cost_usd=0.2),
            ],
            planner_cost_usd=0.05,
        )
        assert result.cost_usd == pytest.approx(0.35)

    @pytest.mark.asyncio
    async def test_planner_cost_captured_via_execute(self) -> None:
        """A real planner call (dict response) populates planner_cost_usd, and the
        total rolls planner + every sub-agent cost (FRE-501).
        """
        controller = ExpansionController()
        # A Mapping planner response exercises the real planner path (not fallback)
        # AND carries the planner call cost.
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(3), "cost_usd": 0.02})
        mock_results = [_make_sub_agent_result(f"task_{i}", cost_usd=0.01) for i in range(3)]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-cost",
                messages=[{"role": "user", "content": "q"}],
            )

        assert result.plan is not None
        assert result.plan.is_fallback is False  # real planner path was taken
        assert result.planner_cost_usd == pytest.approx(0.02)
        # total = planner 0.02 + 3 sub-agents × 0.01
        assert result.cost_usd == pytest.approx(0.05)


class TestSerializedDispatch:
    """FRE-1380 — the fan-out is sequential.

    Sub-agents exist for context isolation, not latency, and the owner ruled
    15.8% wall-clock is worth deleting the FRE-1374 admission race outright
    rather than merely narrowing its window.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @staticmethod
    def _timed_run_sub_agent(delay_s: float = 0.02) -> tuple[Any, list[tuple[float, float]]]:
        """A run_sub_agent stand-in that independently records its own call window."""
        observed: list[tuple[float, float]] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            observed_start = time.monotonic()
            await asyncio.sleep(delay_s)
            observed.append((observed_start, time.monotonic()))
            return _make_sub_agent_result(kwargs["spec"].task)

        return _run, observed

    @pytest.mark.asyncio
    async def test_intervals_never_overlap(self, controller: ExpansionController) -> None:
        """AC-1 — proven by real recorded timestamps, not by reading the code."""
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        run_stub, observed = self._timed_run_sub_agent()
        expansion_result = ExpansionResult()

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=run_stub,
        ):
            results = await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-serialized",
                messages=[],
                result=expansion_result,
            )

        assert len(results) == 3
        intervals = expansion_result.dispatch_intervals
        assert len(intervals) == 3
        assert [iv.task_name for iv in intervals] == [t.name for t in plan.tasks]

        for earlier, later in zip(intervals, intervals[1:], strict=False):
            assert later.start_monotonic >= earlier.end_monotonic

        # Cross-check against the independently-observed call windows: a mis-wired
        # recording could still produce a non-overlapping timeline if it measured
        # the wrong thing, so each controller-recorded interval must bracket the
        # stub's own (start, end) for that same task.
        for interval, (observed_start, observed_end) in zip(intervals, observed, strict=True):
            assert interval.start_monotonic <= observed_start
            assert interval.end_monotonic >= observed_end

    @pytest.mark.asyncio
    async def test_interval_recorded_even_on_failure(self, controller: ExpansionController) -> None:
        """AC-1 completeness.

        A raised exception still yields an interval, and dispatch continues
        past it (the finally guarantee).
        """
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None

        async def _run(**kwargs: Any) -> SubAgentResult:
            if kwargs["spec"].task == "Goal for task 1":
                raise RuntimeError("boom")
            return _make_sub_agent_result(kwargs["spec"].task)

        expansion_result = ExpansionResult()
        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_run,
        ):
            results = await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-partial-raise",
                messages=[],
                result=expansion_result,
            )

        assert len(results) == 2  # the raising task is filtered, not a SubAgentResult
        assert len(expansion_result.dispatch_intervals) == 3
        assert [iv.task_name for iv in expansion_result.dispatch_intervals] == [
            t.name for t in plan.tasks
        ]

    @pytest.mark.asyncio
    async def test_dispatched_count_includes_workers_that_raised(
        self, controller: ExpansionController
    ) -> None:
        """ADR-0151 D1 (FRE-1507): a worker that raised was still dispatched.

        The returned list drops it, so a turn whose workers all raised would otherwise
        read as "no sub-agent ran".
        """
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        expansion_result = ExpansionResult()

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=RuntimeError("boom"),
        ):
            results = await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-all-raise",
                messages=[],
                result=expansion_result,
            )

        assert results == []
        assert expansion_result.dispatched_count == 3

    @pytest.mark.asyncio
    async def test_a_failed_span_entry_is_not_a_dispatch(
        self, controller: ExpansionController
    ) -> None:
        """A worker span that fails on entry never hands the worker to ``run_sub_agent``.

        Its interval is still recorded, which is why the count is not the interval count.
        """
        from contextlib import asynccontextmanager

        from personal_agent.orchestrator.expansion_controller import ExpansionResult
        from personal_agent.transport.events import Phase

        @asynccontextmanager
        async def _span(**kwargs: Any) -> Any:
            if kwargs.get("phase") is Phase.SUB_AGENT:
                raise RuntimeError("span entry failed")
            yield "parent"

        plan = _validate_plan_json(_make_plan_json(2))
        assert plan is not None
        expansion_result = ExpansionResult()
        run_stub = AsyncMock()

        with (
            patch("personal_agent.transport.agui.transport.phase_span", _span),
            patch("personal_agent.orchestrator.expansion_controller.run_sub_agent", run_stub),
        ):
            await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-span-entry",
                messages=[],
                result=expansion_result,
            )

        run_stub.assert_not_called()
        assert len(expansion_result.dispatch_intervals) == 2
        assert expansion_result.dispatched_count == 0

    @pytest.mark.asyncio
    async def test_max_observed_concurrency_is_one(self, controller: ExpansionController) -> None:
        """AC-1, belt-and-braces — never more than one sub-agent in flight."""
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        state = {"concurrent": 0}
        observed: list[int] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            state["concurrent"] += 1
            observed.append(state["concurrent"])
            await asyncio.sleep(0.01)
            state["concurrent"] -= 1
            return _make_sub_agent_result(kwargs["spec"].task)

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_run,
        ):
            await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-max-concurrency",
                messages=[],
                result=ExpansionResult(),
            )

        assert max(observed) == 1

    @pytest.mark.asyncio
    async def test_all_tasks_admitted_beyond_old_ceiling(
        self, controller: ExpansionController
    ) -> None:
        """AC-2 — N=8 exceeds both HYBRID's old cap (4) and DECOMPOSE's (6).

        Every task still produces a real result, none carrying the deleted "not
        admitted" outcome, and the expansion is never marked degraded for
        admission reasons.
        """
        from personal_agent.orchestrator.expansion_controller import ExpansionResult
        from personal_agent.orchestrator.expansion_types import ExpansionPlan

        plan = ExpansionPlan(
            strategy="DECOMPOSE",
            tasks=[_task(f"task_{i}", f"Goal for task {i}") for i in range(8)],
        )
        expansion_result = ExpansionResult()

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=lambda **kwargs: _make_sub_agent_result(kwargs["spec"].task),
        ):
            results = await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-beyond-ceiling",
                messages=[],
                result=expansion_result,
            )

        assert len(results) == 8
        assert all(r.success for r in results)
        assert all(r.error is None for r in results)
        assert expansion_result.degraded is False


class TestTurnBudgetBound:
    """FRE-1397 — dispatch cannot outlive the turn's own remaining budget.

    ``turn_deadline_monotonic`` is an absolute ``time.monotonic()`` reading
    the caller derives once from the turn's own clocks
    (``executor._turn_deadline_remaining``/``_turn_lifetime_remaining``), not
    a new setting (AC-4). Passed through unchanged rather than re-derived
    from a duration at dispatch time — re-anchoring "seconds remaining" to
    "now" after the planner phase already ran would silently hand dispatch
    back the time the planner just spent. A task that starts after the
    deadline passes is skipped outright rather than dispatched with a doomed
    near-zero budget, and it is never turned into a fabricated failed
    ``SubAgentResult`` (AC-3) — mirrors the deleted ``_not_admitted_result``
    shape FRE-1380 removed for the same reason.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @pytest.mark.asyncio
    async def test_tasks_are_skipped_once_budget_exhausted(
        self, controller: ExpansionController
    ) -> None:
        """AC-2/AC-3 — 4 tasks at ~0.05s each against a budget covering only some."""
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(4), "DECOMPOSE")
        assert plan is not None
        expansion_result = ExpansionResult()
        call_count = {"n": 0}

        async def _run(**kwargs: Any) -> SubAgentResult:
            call_count["n"] += 1
            await asyncio.sleep(0.05)
            return _make_sub_agent_result(kwargs["spec"].task)

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_run,
        ):
            results = await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-budget",
                messages=[],
                result=expansion_result,
                turn_deadline_monotonic=time.monotonic() + 0.11,
            )

        assert call_count["n"] < 4  # the budget did not cover every task
        assert len(results) == call_count["n"]
        assert len(expansion_result.skipped_tasks) == 4 - call_count["n"]
        assert set(expansion_result.skipped_tasks) <= {t.name for t in plan.tasks}
        # AC-3: a skipped task is never returned as a fabricated failed result.
        assert all(r.spec_task not in expansion_result.skipped_tasks for r in results)

    @pytest.mark.asyncio
    async def test_dispatched_deadline_shrinks_with_remaining_budget(
        self, controller: ExpansionController
    ) -> None:
        """Each dispatched call's cap reflects what is actually left, call over call."""
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(2))
        assert plan is not None
        expansion_result = ExpansionResult()
        seen_caps: list[float] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            seen_caps.append(kwargs["max_deadline_seconds"])
            await asyncio.sleep(0.03)
            return _make_sub_agent_result(kwargs["spec"].task)

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_run,
        ):
            await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-cap",
                messages=[],
                result=expansion_result,
                turn_deadline_monotonic=time.monotonic() + 1.0,
            )

        assert len(seen_caps) == 2
        assert all(cap is not None for cap in seen_caps)
        assert seen_caps[0] <= 1.0
        assert seen_caps[0] > seen_caps[1]

    @pytest.mark.asyncio
    async def test_none_budget_preserves_todays_unbounded_behavior(
        self, controller: ExpansionController
    ) -> None:
        """AC-4 — a caller that omits the param gets exactly today's behavior."""
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        expansion_result = ExpansionResult()
        seen_caps: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            seen_caps.append(kwargs.get("max_deadline_seconds"))
            return _make_sub_agent_result(kwargs["spec"].task)

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_run,
        ):
            results = await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-nobudget",
                messages=[],
                result=expansion_result,
            )

        assert len(results) == 3
        assert expansion_result.skipped_tasks == []
        assert all(cap is None for cap in seen_caps)

    @pytest.mark.asyncio
    async def test_already_negative_budget_skips_everything(
        self, controller: ExpansionController
    ) -> None:
        """The turn is already over budget when expansion starts — nothing dispatches."""
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        expansion_result = ExpansionResult()

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
        ) as mock_run:
            results = await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-negative",
                messages=[],
                result=expansion_result,
                turn_deadline_monotonic=time.monotonic() - 5.0,
            )

        mock_run.assert_not_called()
        assert results == []
        assert set(expansion_result.skipped_tasks) == {t.name for t in plan.tasks}

    @pytest.mark.asyncio
    async def test_execute_forwards_turn_deadline_to_dispatch_unchanged(
        self, controller: ExpansionController
    ) -> None:
        """The public entry point threads the caller's absolute deadline through

        UNCHANGED — never re-anchored to "now" after the planner phase, which
        would silently hand dispatch back the time the planner just spent.
        """
        mock_llm = AsyncMock()

        async def _slow_plan(*args: Any, **kwargs: Any) -> str:
            await asyncio.sleep(0.05)
            return _make_plan_json(2)

        mock_llm.respond = _slow_plan
        mock_results = [_make_sub_agent_result(f"task_{i}") for i in range(2)]
        deadline = time.monotonic() + 42.0

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=mock_results,
            ),
            patch.object(
                controller, "_run_dispatch", wraps=controller._run_dispatch
            ) as spy_dispatch,
        ):
            await controller.execute(
                query="Compare Redis and Memcached",
                strategy="HYBRID",
                llm_client=mock_llm,
                trace_id="test-trace-thread-budget",
                messages=[],
                turn_deadline_monotonic=deadline,
            )

        _, kwargs = spy_dispatch.call_args
        assert kwargs["turn_deadline_monotonic"] == deadline

    def test_synthesis_context_notes_skipped_tasks(self, controller: ExpansionController) -> None:
        """A skipped task is surfaced to the primary distinctly from a failed one."""
        plan = _validate_plan_json(_make_plan_json(2))
        assert plan is not None
        results = [_make_sub_agent_result("task_0")]

        # FRE-1360: the note is a harness instruction, so it is in the directives (the
        # trusted user message), not in the reports (the untrusted tool result).
        directives = controller._build_synthesis_directives(
            sub_results=results, skipped_tasks=["task_1"]
        )
        reports = controller._build_synthesis_context(plan=plan, sub_results=results)

        assert "task_1" in directives
        assert "not run" in directives.lower()
        assert "not run" not in reports.lower()


class TestSynthesisContextTerminalFacts:
    """ADR-0149 D4 (FRE-1484) AC-5 — the synthesis context tells the truth.

    Each worker's header carries its terminal facts, and the closing sentence
    is replaced with counts rather than the flat "completed" claim.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    def test_header_carries_stop_reason_and_report_kind(
        self, controller: ExpansionController
    ) -> None:
        """A failed worker's header is not just FAILED: <error> as before."""
        plan = _validate_plan_json(_make_plan_json(1))
        assert plan is not None
        from dataclasses import replace

        result = replace(
            _make_sub_agent_result("task_0", success=False),
            stop_reason="cap",
            report_kind="synthesized",
            tool_iterations=5,
            tool_result_chars_absorbed=154_755,
        )

        context = controller._build_synthesis_context(plan=plan, sub_results=[result])

        assert "stop=cap" in context
        assert "report=synthesized" in context
        assert "5 round(s)" in context
        assert "154,755 chars absorbed" in context

    def test_closing_sentence_is_counted_not_flat(self, controller: ExpansionController) -> None:
        """The old flat close is gone; the new one reports real counts."""
        from dataclasses import replace

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        results = [
            _make_sub_agent_result("task_0", success=True),
            replace(
                _make_sub_agent_result("task_1", success=False),
                stop_reason="cap",
                report_kind="synthesized",
            ),
            replace(
                _make_sub_agent_result("task_2", success=False),
                stop_reason="deadline",
                report_kind="ledger",
            ),
        ]

        # FRE-1360: the closing instruction is the harness's own, in the directives.
        context = controller._build_synthesis_directives(sub_results=results)

        assert "The sub-tasks above have been completed" not in context
        assert "1 of 3 sub-tasks completed" in context
        assert "1 stopped at their budget and wrote a partial report" in context
        assert "1 stopped without a report" in context
        assert "rather than filling the gap from memory" in context
        reports = controller._build_synthesis_context(plan=plan, sub_results=results)
        assert "sub-tasks completed" not in reports

    def test_no_closing_sentence_when_no_results_dispatched(
        self, controller: ExpansionController
    ) -> None:
        """No dispatched results (only skipped tasks) yields no n-of-0 claim."""
        plan = _validate_plan_json(_make_plan_json(1))
        assert plan is not None

        context = controller._build_synthesis_directives(sub_results=[], skipped_tasks=["task_0"])

        assert "sub-tasks completed" not in context


class TestSynthesisContextRendersReports:
    """ADR-0150 D4 (FRE-1494) AC-5 — the primary receives data it can read."""

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @staticmethod
    def _schema_result(
        task_name: str, findings: list[Finding], gaps: list[Gap], notes: str = ""
    ) -> SubAgentResult:
        from dataclasses import replace

        report = WorkerReport(working_notes=notes, findings=findings, gaps=gaps, tool_gap="")
        return replace(
            _make_sub_agent_result(
                task_name, success=True, summary=render_worker_report_summary(report)
            ),
            report=report,
            report_schema="worker_report_v1",
            report_kind="synthesized",
            stop_reason="completed",
        )

    def test_renders_exactly_f_findings_and_g_gaps_once(
        self, controller: ExpansionController
    ) -> None:
        plan = _validate_plan_json(_make_plan_json(2))
        assert plan is not None
        f1 = Finding(
            claim="c1", source_url="https://a.example", date_or_period="", why_it_matters="w1"
        )
        f2 = Finding(
            claim="c2", source_url="https://b.example", date_or_period="", why_it_matters="w2"
        )
        g1 = Gap(looked_for="missing1", where="web_search")
        r1 = self._schema_result("task_0", findings=[f1], gaps=[g1])
        r2 = self._schema_result("task_1", findings=[f2], gaps=[])

        context = controller._build_synthesis_context(plan=plan, sub_results=[r1, r2])

        assert context.count("c1 —") == 1
        assert context.count("c2 —") == 1
        assert context.count("missing1") == 1
        assert context.count("### Not found") == 1
        assert "{" not in context

    def test_text_reporting_worker_renders_summary_verbatim(
        self, controller: ExpansionController
    ) -> None:
        plan = _validate_plan_json(_make_plan_json(1))
        assert plan is not None
        text_result = _make_sub_agent_result("task_0", summary="plain text summary")

        context = controller._build_synthesis_context(plan=plan, sub_results=[text_result])

        assert "plain text summary" in context

    def test_a_schema_workers_own_section_carries_no_gaps(
        self, controller: ExpansionController
    ) -> None:
        """Gaps appear once, in the combined section — never inline per worker."""
        plan = _validate_plan_json(_make_plan_json(1))
        assert plan is not None
        f = Finding(
            claim="c", source_url="https://a.example", date_or_period="", why_it_matters="w"
        )
        g = Gap(looked_for="missing_here", where="somewhere")
        r = self._schema_result("task_0", findings=[f], gaps=[g])

        context = controller._build_synthesis_context(plan=plan, sub_results=[r])

        header_idx = context.index("### task_0")
        not_found_idx = context.index("### Not found")
        assert "missing_here" not in context[header_idx:not_found_idx]
        assert "missing_here" in context[not_found_idx:]

    def test_no_not_found_section_when_no_gaps(self, controller: ExpansionController) -> None:
        plan = _validate_plan_json(_make_plan_json(1))
        assert plan is not None
        f = Finding(
            claim="c", source_url="https://a.example", date_or_period="", why_it_matters="w"
        )
        r = self._schema_result("task_0", findings=[f], gaps=[])

        context = controller._build_synthesis_context(plan=plan, sub_results=[r])

        assert "Not found" not in context


def _task(
    name: str = "task_0",
    goal: str = "Goal for task 0",
    type_: WorkerType = WorkerType.GENERAL,
    thoroughness: Thoroughness = "quick",
) -> PlanTask:
    return PlanTask(name=name, goal=goal, type=type_, thoroughness=thoroughness)


def _one_task_plan(type_: WorkerType = WorkerType.GENERAL) -> ExpansionPlan:
    return ExpansionPlan(strategy="HYBRID", tasks=[_task(type_=type_)])


def _hermetic_config(granted: tuple[str, ...]) -> Any:
    """An in-memory governance config granting exactly ``granted`` to sub-agents."""
    from personal_agent.governance.models import GovernanceConfig, SubAgentToolDecision

    return GovernanceConfig(
        modes={},
        tools={},
        sub_agent_tools={
            name: SubAgentToolDecision(granted=True, reason="granted for this test")
            for name in granted
        },
    )


def _stub_registry_knowing(*names: str) -> MagicMock:
    """A get_shared_tool_execution_layer() stub whose registry recognizes ``names``."""
    layer = MagicMock()
    layer.registry.get_tool = lambda n: object() if n in names else None
    return layer


async def _dispatch_hermetic(
    controller: ExpansionController,
    plan: ExpansionPlan,
    run: Any,
    *,
    granted: tuple[str, ...] = (),
    known: tuple[str, ...] = (),
    mode: Mode = Mode.NORMAL,
    config_error: Exception | None = None,
    result: Any = None,
    messages: list[dict[str, Any]] | None = None,
    expansion_budget: int | None = None,
) -> list[SubAgentResult]:
    """Drive ``_run_dispatch`` with hermetic governance, registry and worker."""
    from personal_agent.orchestrator.expansion_controller import ExpansionResult

    config_patch = (
        {"side_effect": config_error}
        if config_error is not None
        else {"return_value": _hermetic_config(granted)}
    )
    with (
        patch(
            "personal_agent.orchestrator.expansion_controller.get_current_mode",
            return_value=mode,
        ),
        patch(
            "personal_agent.orchestrator.expansion_controller.load_governance_config",
            **config_patch,
        ),
        patch(
            "personal_agent.orchestrator.expansion_controller.get_shared_tool_execution_layer",
            return_value=_stub_registry_knowing(*known),
        ),
        patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=run,
        ),
    ):
        return await controller._run_dispatch(
            plan=plan,
            llm_client=AsyncMock(),
            trace_id="t-hermetic",
            messages=messages if messages is not None else [],
            result=result if result is not None else ExpansionResult(),
            expansion_budget=expansion_budget,
        )


_GENERAL_TOOLS = WORKER_TYPES[WorkerType.GENERAL].tools


class TestSubAgentToolGrant:
    """FRE-1388 — a task's tools are filtered against the sub-agent grant set before dispatch.

    ADR-0150 D2: the request is the task type's closed tool list; the filter is
    unchanged. Governance is hermetic in every test here, so these assertions
    depend only on the dispatch logic under test, never on what
    ``config/governance/tools.yaml`` currently says.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @staticmethod
    def _capture(specs: list[Any]) -> Any:
        async def _run(**kwargs: Any) -> SubAgentResult:
            spec = kwargs["spec"]
            specs.append(spec)
            # Mirrors run_sub_agent's real contract: denied_tools is threaded from
            # the spec into every terminal result (tested in test_sub_agent.py).
            return _make_sub_agent_result("task_0", denied_tools=spec.denied_tools)

        return _run

    @pytest.mark.asyncio
    async def test_type_tools_outside_grant_set_are_stripped(
        self, controller: ExpansionController
    ) -> None:
        """AC-2/AC-3: of general's nine tools, only the granted one is passed."""
        specs: list[Any] = []
        results = await _dispatch_hermetic(
            controller, _one_task_plan(), self._capture(specs), granted=("run_python",)
        )

        assert specs[0].tools == ["run_python"]
        denied = (
            "search_memory",
            "recall_personal_history",
            "search_logs",
            "measure_model_latency",
            "probe_services",
            "price_check",
            "notes_search",
            "read_skill",
            "read",
            "artifact_read",
        )
        assert specs[0].denied_tools == denied
        assert results[0].denied_tools == denied

    @pytest.mark.asyncio
    async def test_denial_is_legible_in_the_synthesis_context(
        self, controller: ExpansionController
    ) -> None:
        """AC-4: the refusal reaches the primary's report, not only a log line."""
        specs: list[Any] = []
        plan = _one_task_plan(WorkerType.RESEARCHER)
        results = await _dispatch_hermetic(
            controller, plan, self._capture(specs), granted=("run_python",)
        )
        context = controller._build_synthesis_context(plan=plan, sub_results=results)

        assert specs[0].denied_tools == (
            "web_search",
            "fetch_url",
            "get_library_docs",
            "read_skill",
        )
        assert "web_search" in context
        assert "not granted" in context

    @pytest.mark.asyncio
    async def test_alert_mode_denies_the_grant_set_entirely(
        self, controller: ExpansionController
    ) -> None:
        """Owner directive: sub-agents hold no tools in ALERT — even run_python."""
        specs: list[Any] = []
        await _dispatch_hermetic(
            controller,
            _one_task_plan(),
            self._capture(specs),
            granted=_GENERAL_TOOLS,
            mode=Mode.ALERT,
        )

        assert specs[0].tools == []
        assert specs[0].denied_tools == _GENERAL_TOOLS

    @pytest.mark.asyncio
    async def test_a_fully_granted_type_leaves_spec_and_synthesis_unaffected(
        self, controller: ExpansionController
    ) -> None:
        specs: list[Any] = []
        plan = _one_task_plan()
        results = await _dispatch_hermetic(
            controller, plan, self._capture(specs), granted=_GENERAL_TOOLS
        )
        context = controller._build_synthesis_context(plan=plan, sub_results=results)

        assert specs[0].tools == list(_GENERAL_TOOLS)
        assert specs[0].denied_tools == ()
        assert "denied" not in context.lower()

    @pytest.mark.asyncio
    async def test_governance_lookup_failure_fails_safe_to_deny(
        self, controller: ExpansionController
    ) -> None:
        """A config-load error denies every requested tool rather than aborting the turn."""
        from personal_agent.config import GovernanceConfigError

        specs: list[Any] = []
        results = await _dispatch_hermetic(
            controller,
            _one_task_plan(),
            self._capture(specs),
            config_error=GovernanceConfigError("config directory missing"),
        )

        assert specs[0].tools == []
        assert specs[0].denied_tools == _GENERAL_TOOLS
        assert results[0].success is True


class TestSubAgentGapRedispatch:
    """FRE-1493 AC-6 (ADR-0150 D2) — the gap redispatch, closed by type.

    A stated or refused tool gets ONE replacement, and only as the one other
    registry type that declares the tool — never a same-type worker with a
    widened list, never a second replacement.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @pytest.mark.asyncio
    async def test_general_stating_web_search_gets_one_researcher_replacement(
        self, controller: ExpansionController
    ) -> None:
        plan = ExpansionPlan(
            strategy="HYBRID",
            tasks=[
                _task("find_facts", "Goal A", WorkerType.GENERAL, "thorough"),
                _task("other_part", "Goal B", WorkerType.GENERAL, "quick"),
            ],
        )
        calls: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            spec = kwargs["spec"]
            calls.append(spec)
            if spec.task == "Goal A":
                return _make_sub_agent_result("find_facts", stated_tool_gap="web_search")
            return _make_sub_agent_result(spec.task)

        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        expansion_result = ExpansionResult()
        results = await _dispatch_hermetic(
            controller,
            plan,
            _run,
            granted=("web_search", "run_python"),
            known=("web_search",),
            result=expansion_result,
        )

        assert len(calls) == 3  # Goal A, its one replacement, Goal B
        # ADR-0151 D1 (FRE-1507): the replacement is a dispatched worker too.
        assert expansion_result.dispatched_count == 3
        original, replacement = calls[0], calls[1]
        assert replacement.worker_type == WorkerType.RESEARCHER
        assert replacement.tools == ["web_search"]
        assert replacement.task.startswith("Goal A")
        assert "retry" in replacement.task
        assert replacement.thoroughness == original.thoroughness == "thorough"
        assert replacement.sibling_tasks == original.sibling_tasks == ("other_part",)
        assert calls[2].task == "Goal B"
        assert len(results) == 3

    @pytest.mark.asyncio
    async def test_redispatch_preserves_the_original_constraints(
        self, controller: ExpansionController
    ) -> None:
        """FRE-1521 AC-3: a replacement dispatch must not silently drop constraints."""
        plan = ExpansionPlan(
            strategy="HYBRID",
            tasks=[
                PlanTask(
                    name="find_facts",
                    goal="Goal A",
                    type=WorkerType.GENERAL,
                    thoroughness="thorough",
                    constraints=["prices in euros"],
                )
            ],
        )
        calls: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            spec = kwargs["spec"]
            calls.append(spec)
            if len(calls) == 1:
                return _make_sub_agent_result("find_facts", stated_tool_gap="web_search")
            return _make_sub_agent_result(spec.task)

        await _dispatch_hermetic(
            controller,
            plan,
            _run,
            granted=("web_search", "run_python"),
            known=("web_search",),
        )

        assert len(calls) == 2
        assert "prices in euros" in calls[0].task
        assert "prices in euros" in calls[1].task

    @pytest.mark.asyncio
    async def test_refused_attempt_triggers_the_same_replacement(
        self, controller: ExpansionController
    ) -> None:
        calls: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            calls.append(kwargs["spec"])
            if len(calls) == 1:
                return _make_sub_agent_result("task_0", refused_tool_attempts=("web_search",))
            return _make_sub_agent_result("task_0")

        results = await _dispatch_hermetic(
            controller, _one_task_plan(), _run, granted=("web_search",), known=("web_search",)
        )

        assert len(calls) == 2
        assert calls[1].worker_type == WorkerType.RESEARCHER
        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_retry_is_single_shot(self, controller: ExpansionController) -> None:
        """The replacement's OWN stated gap is never acted on — no chained retries."""
        calls: list[Any] = []

        async def _always_states_a_gap(**kwargs: Any) -> SubAgentResult:
            calls.append(kwargs["spec"])
            return _make_sub_agent_result("task_0", stated_tool_gap="run_python")

        # general states web_search first; the researcher replacement then states
        # run_python, which general declares — and nothing acts on it.
        first = True

        async def _run(**kwargs: Any) -> SubAgentResult:
            nonlocal first
            if first:
                first = False
                calls.append(kwargs["spec"])
                return _make_sub_agent_result("task_0", stated_tool_gap="web_search")
            return await _always_states_a_gap(**kwargs)

        results = await _dispatch_hermetic(
            controller,
            _one_task_plan(),
            _run,
            granted=("web_search", "run_python"),
            known=("web_search", "run_python"),
        )

        assert len(calls) == 2  # original + exactly one replacement, never a third
        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_a_tool_no_type_declares_triggers_none_and_reaches_the_result(
        self, controller: ExpansionController
    ) -> None:
        calls: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            calls.append(kwargs["spec"])
            return _make_sub_agent_result("task_0", stated_tool_gap="bash")

        results = await _dispatch_hermetic(
            controller, _one_task_plan(), _run, granted=("bash",), known=("bash",)
        )

        assert len(calls) == 1
        assert results[0].stated_tool_gap == "bash"

    @pytest.mark.asyncio
    async def test_a_same_type_gap_is_never_widened(self, controller: ExpansionController) -> None:
        """A researcher naming web_search, which only its own type declares, gets nothing."""
        calls: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            calls.append(kwargs["spec"])
            return _make_sub_agent_result("task_0", stated_tool_gap="web_search")

        await _dispatch_hermetic(
            controller,
            _one_task_plan(WorkerType.RESEARCHER),
            _run,
            granted=("web_search",),
            known=("web_search",),
        )

        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_unregistered_gap_name_is_ignored(self, controller: ExpansionController) -> None:
        """A hallucinated name that isn't even a registered tool spends no retry."""
        calls: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            calls.append(kwargs["spec"])
            return _make_sub_agent_result("task_0", stated_tool_gap="web_search")

        # Declared by researcher and granted, but the registry does not know it.
        await _dispatch_hermetic(
            controller, _one_task_plan(), _run, granted=("web_search",), known=()
        )

        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_gap_still_denied_for_the_target_type_yields_no_replacement(
        self, controller: ExpansionController
    ) -> None:
        calls: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            calls.append(kwargs["spec"])
            return _make_sub_agent_result("task_0", stated_tool_gap="web_search")

        # web_search is registered but NOT in the sub-agent grant surface.
        results = await _dispatch_hermetic(
            controller, _one_task_plan(), _run, granted=("run_python",), known=("web_search",)
        )

        assert len(calls) == 1
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_redispatch_pairs_with_the_right_task_after_earlier_exception(
        self, controller: ExpansionController
    ) -> None:
        """An earlier task's raw dispatch exception must not shift the retry pairing."""
        plan = ExpansionPlan(
            strategy="HYBRID",
            tasks=[_task("task_boom", "raises"), _task("task_gap", "states a gap")],
        )
        calls: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            spec = kwargs["spec"]
            calls.append(spec)
            if "raises" in spec.task:
                raise RuntimeError("boom")
            if "retry" in spec.task:
                return _make_sub_agent_result("task_gap")
            return _make_sub_agent_result("task_gap", stated_tool_gap="web_search")

        results = await _dispatch_hermetic(
            controller, plan, _run, granted=("web_search",), known=("web_search",)
        )

        # task_boom's exception drops it entirely; task_gap gets its own retry,
        # correctly paired (not confused with task_boom's slot).
        assert len(results) == 2
        assert all(r.spec_task == "task_gap" for r in results)
        assert calls[-1].task.startswith("states a gap")

    @pytest.mark.asyncio
    async def test_replacement_cost_is_not_dropped(self, controller: ExpansionController) -> None:
        """AC-6: the original attempt's cost survives even though it was incomplete."""
        calls: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            calls.append(kwargs["spec"])
            if len(calls) == 1:
                return _make_sub_agent_result("task_0", stated_tool_gap="web_search", cost_usd=0.01)
            return _make_sub_agent_result("task_0", cost_usd=0.02)

        results = await _dispatch_hermetic(
            controller, _one_task_plan(), _run, granted=("web_search",), known=("web_search",)
        )

        assert sum(r.cost_usd for r in results) == pytest.approx(0.03)


class TestGapRedispatchBoundedByExpansionBudget:
    """FRE-1649 — plan plus gap redispatch never starts more workers than the turn's budget.

    FRE-1382 caps the plan at ``expansion_budget``. The FRE-1389 redispatch runs after the
    plan, so before this bound a gap could add a worker beyond the cap.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @staticmethod
    def _gap_on(*goals: str) -> Any:
        """A worker that states a ``web_search`` gap on the named goals only."""

        async def _run(**kwargs: Any) -> SubAgentResult:
            spec = kwargs["spec"]
            if spec.task in goals and spec.worker_type == WorkerType.GENERAL:
                return _make_sub_agent_result(spec.task, stated_tool_gap="web_search")
            return _make_sub_agent_result(spec.task)

        return _run

    @staticmethod
    def _plan(count: int) -> ExpansionPlan:
        return ExpansionPlan(
            strategy="HYBRID",
            tasks=[_task(f"task_{i}", f"Goal {i}") for i in range(count)],
        )

    async def _dispatch(
        self,
        controller: ExpansionController,
        plan: ExpansionPlan,
        *goals: str,
        budget: int | None,
    ) -> tuple[list[SubAgentResult], Any]:
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        expansion_result = ExpansionResult()
        results = await _dispatch_hermetic(
            controller,
            plan,
            self._gap_on(*goals),
            granted=("web_search", "run_python"),
            known=("web_search",),
            result=expansion_result,
            expansion_budget=budget,
        )
        return results, expansion_result

    @pytest.mark.asyncio
    async def test_budget_one_and_a_gap_skips_the_redispatch(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC-1: budget 1, one task, one gap → one worker and a logged skip."""
        caplog.set_level("WARNING", logger="personal_agent.orchestrator.expansion_controller")

        results, expansion_result = await self._dispatch(
            controller, self._plan(1), "Goal 0", budget=1
        )

        assert len(results) == 1
        assert expansion_result.dispatched_count == 1
        assert "sub_agent_redispatch_skipped_expansion_budget" in caplog.text

    @pytest.mark.asyncio
    async def test_without_the_bound_the_same_turn_starts_two_workers(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC-2: the seeded negative — no budget, same plan and gap → the replacement runs."""
        caplog.set_level("WARNING", logger="personal_agent.orchestrator.expansion_controller")

        results, expansion_result = await self._dispatch(
            controller, self._plan(1), "Goal 0", budget=None
        )

        assert len(results) == 2
        assert expansion_result.dispatched_count == 2
        assert "sub_agent_redispatch_skipped_expansion_budget" not in caplog.text

    @pytest.mark.asyncio
    async def test_headroom_below_the_budget_still_redispatches(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC-3: budget 3, two tasks, one gap → the replacement is the third worker and runs."""
        caplog.set_level("WARNING", logger="personal_agent.orchestrator.expansion_controller")

        results, expansion_result = await self._dispatch(
            controller, self._plan(2), "Goal 0", budget=3
        )

        assert len(results) == 3
        assert expansion_result.dispatched_count == 3
        assert "sub_agent_redispatch_skipped_expansion_budget" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_full_plan_leaves_no_room_for_the_redispatch(
        self, controller: ExpansionController
    ) -> None:
        """Budget 3, three tasks, one gap → a fourth worker would exceed the budget."""
        results, expansion_result = await self._dispatch(
            controller, self._plan(3), "Goal 0", budget=3
        )

        assert len(results) == 3
        assert expansion_result.dispatched_count == 3

    @pytest.mark.asyncio
    async def test_two_gaps_share_the_one_free_slot(self, controller: ExpansionController) -> None:
        """Budget 3, two tasks, both gap → the first gap takes the free slot, the second is skipped."""
        results, expansion_result = await self._dispatch(
            controller, self._plan(2), "Goal 0", "Goal 1", budget=3
        )

        assert len(results) == 3
        assert expansion_result.dispatched_count == 3

    @pytest.mark.asyncio
    async def test_parallel_gaps_cannot_both_claim_the_one_free_slot(self) -> None:
        """Cloud fan-out: two tasks gap in the same tick; budget 3 admits one replacement."""
        from personal_agent.llm_client.models import Placement
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        expansion_result = ExpansionResult()

        async def _run(**kwargs: Any) -> SubAgentResult:
            spec = kwargs["spec"]
            await asyncio.sleep(0.01)
            if spec.worker_type == WorkerType.GENERAL:
                return _make_sub_agent_result(spec.task, stated_tool_gap="web_search")
            return _make_sub_agent_result(spec.task)

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.get_current_mode",
                return_value=Mode.NORMAL,
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.load_governance_config",
                return_value=_hermetic_config(("web_search", "run_python")),
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.get_shared_tool_execution_layer",
                return_value=_stub_registry_knowing("web_search"),
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=_run,
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.get_inference_concurrency_controller",
                return_value=_concurrency_controller(10),
            ),
        ):
            results = await ExpansionController()._run_dispatch(
                plan=self._plan(2),
                llm_client=_helper_client(Placement.CLOUD),
                trace_id="t-fre1649-parallel",
                messages=[],
                result=expansion_result,
                expansion_budget=3,
            )

        assert len(results) == 3
        assert expansion_result.dispatched_count == 3


class TestSynthesisContextExcludesFullOutput:
    """FRE-1380 AC-4 (lock half) — synthesis is built from digests only.

    The primary's synthesis context is built from ``summary`` alone;
    ``full_output`` never reaches it. This is the whole justification for
    running sub-agents at all (context isolation), so a regression here must
    fail a test, not wait to be noticed in production.
    """

    def test_full_output_never_appears_in_synthesis_context(self) -> None:
        controller = ExpansionController()
        plan = _validate_plan_json(_make_plan_json(1))
        assert plan is not None

        digest = "SHORT_DIGEST_MARKER"
        full_output = "LONG_FULL_OUTPUT_MARKER" * 200
        result = SubAgentResult(
            task_id=uuid4(),
            spec_task="task_0",
            summary=digest,
            full_output=full_output,
            tools_used=[],
            token_count=10,
            duration_ms=10,
            success=True,
        )

        context = controller._build_synthesis_context(plan=plan, sub_results=[result])

        assert digest in context
        assert full_output not in context
        assert "LONG_FULL_OUTPUT_MARKER" not in context


class TestPlannerRoleBinding:
    """FRE-1390 — the planner call must reason about a turn that has not happened

    yet, so it runs on a thinking-capable deployment. ``ModelRole.SUB_AGENT``
    resolves to its own ``worker`` mode with thinking hard-disabled
    (ADR-0145 D1, config/model_roles.yaml); ``ModelRole.PRIMARY`` is the
    thinking-capable deployment. AC-1's live-container verification is
    evidence for the PR, not a unit test — this asserts the one thing a unit
    test can: which role the call site actually requests.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @pytest.mark.asyncio
    async def test_planner_call_requests_primary_role(
        self, controller: ExpansionController
    ) -> None:
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(3), "cost_usd": 0.0})
        mock_results = [_make_sub_agent_result(f"task_{i}") for i in range(3)]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-role",
                messages=[],
            )

        assert result.plan is not None
        assert result.plan.is_fallback is False  # real planner path, not fallback
        client.respond.assert_awaited_once()
        call_kwargs = client.respond.call_args.kwargs
        assert call_kwargs["role"] is ModelRole.PRIMARY
        assert call_kwargs["role"] is not ModelRole.SUB_AGENT

    @pytest.mark.asyncio
    async def test_planner_call_does_not_override_max_tokens(
        self, controller: ExpansionController
    ) -> None:
        """FRE-1413: the planner call must NOT pass a hardcoded max_tokens.

        The prior ``max_tokens=1024`` was sized for the retired thinking-disabled
        SUB_AGENT-bound call; PRIMARY is thinking-capable and the local llama.cpp
        completion budget includes thinking (ADR-0141 D5), so any hardcoded
        override here reproduces the truncation this ticket fixes. Omitting the
        kwarg entirely defers to the resolved client's own catalog ceiling — the
        same pattern the main orchestrator turn call already uses
        (executor.py's llm_client.respond() call has no max_tokens override).
        """
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(3), "cost_usd": 0.0})
        mock_results = [_make_sub_agent_result(f"task_{i}") for i in range(3)]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-no-cap",
                messages=[],
            )

        call_kwargs = client.respond.call_args.kwargs
        assert "max_tokens" not in call_kwargs


class TestPlannerTruncationDistinguishedFromParseFailure:
    """FRE-1413 AC-3 — truncation must be distinguishable from a parse failure.

    A planner response cut off at the token ceiling must be distinguishable in
    telemetry from one that merely fails to parse. Before this fix both
    surfaced as an undifferentiated ``schema_validation_failed``, which is
    exactly what let the FRE-1390 cap-sizing defect run unnoticed.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @pytest.mark.asyncio
    async def test_truncated_response_logs_output_truncated(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC-3's own seeded check: a tiny cap truncates mid-JSON.

        finish_reason reports "length", and the failure must name truncation
        specifically.
        """
        caplog.set_level("WARNING", logger="personal_agent.orchestrator.expansion_controller")
        client = AsyncMock()
        client.respond = AsyncMock(
            return_value={
                "content": '{"strategy": "HYBRID", "tasks": [{"name": "a", "go',
                "finish_reason": "length",
                "cost_usd": 0.0,
            }
        )

        mock_results = [_make_sub_agent_result("evaluate_redis")]
        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis and Memcached",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-truncated",
                messages=[],
            )

        assert result.plan is not None
        assert result.plan.is_fallback is True
        assert "output_truncated" in caplog.text
        assert "schema_validation_failed" not in caplog.text

    @pytest.mark.asyncio
    async def test_non_truncated_invalid_json_still_logs_schema_validation_failed(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Regression: a genuinely malformed response (finish_reason="stop") must keep its reason.

        The new distinction must not collapse both directions into
        "output_truncated".
        """
        caplog.set_level("WARNING", logger="personal_agent.orchestrator.expansion_controller")
        client = AsyncMock()
        client.respond = AsyncMock(
            return_value={
                "content": "I'll just answer directly...",
                "finish_reason": "stop",
                "cost_usd": 0.0,
            }
        )

        mock_results = [_make_sub_agent_result("evaluate_redis")]
        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis and Memcached",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-malformed",
                messages=[],
            )

        assert result.plan is not None
        assert result.plan.is_fallback is True
        assert "schema_validation_failed" in caplog.text
        assert "output_truncated" not in caplog.text

    @pytest.mark.asyncio
    async def test_length_finish_reason_with_valid_json_is_still_accepted(
        self, controller: ExpansionController
    ) -> None:
        """A schema-valid plan is used as-is even if finish_reason=="length".

        The prompt requires bare JSON with nothing after it, so a successful
        parse is strong evidence the content is complete. finish_reason is
        consulted only once validation has already failed (deliberate — see
        the plan doc).
        """
        client = AsyncMock()
        client.respond = AsyncMock(
            return_value={
                "content": _make_plan_json(3),
                "finish_reason": "length",
                "cost_usd": 0.0,
            }
        )
        mock_results = [_make_sub_agent_result(f"task_{i}") for i in range(3)]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-valid-length",
                messages=[],
            )

        assert result.plan is not None
        assert result.plan.is_fallback is False


class TestPlannerServerErrorFallback:
    """FRE-1390 AC-4 — a 503 from the busier, larger-context deployment the

    planner now shares must still hand off to the deterministic fallback
    planner. Exercised with the real exception class the client raises for a
    5xx after exhausting retries (``LLMServerError``,
    llm_client/types.py:202), not assumed from the generic ``except
    Exception`` in ``_run_planner``.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @pytest.mark.asyncio
    async def test_planner_503_falls_back_to_deterministic_planner(
        self, controller: ExpansionController
    ) -> None:
        client = AsyncMock()
        client.respond = AsyncMock(side_effect=LLMServerError("Server error 503: shared GPU busy"))

        # Comma-list query so the fallback planner's entity path fires
        # (evaluate_redis, evaluate_memcached, evaluate_hazelcast, synthesize).
        mock_results = [
            _make_sub_agent_result("evaluate_redis"),
            _make_sub_agent_result("evaluate_memcached"),
            _make_sub_agent_result("evaluate_hazelcast"),
            _make_sub_agent_result("synthesize_recommendation"),
        ]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            result = await controller.execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-503",
                messages=[],
            )

        assert result.plan is not None
        assert result.plan.is_fallback is True
        assert result.degraded is False
        # One task per entity; no combine task since ADR-0150 D4.
        assert result.successful_count == 3


# ==========================================================================
# ADR-0149 — the planner is told the worker's budget, and the date travels
# ==========================================================================


class TestPlannerKnowsTheWorkerBudget:
    """ADR-0149 D2 / ADR-0150 D3 — the planner is told what each level buys.

    The planner wrote "research events in Mallorca for that week" with no
    knowledge that the worker had five rounds to answer it in. The budget per
    thoroughness level is rendered live from the settings.
    """

    def test_prompt_names_each_level_budget_from_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.config import get_settings
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
        )

        monkeypatch.setattr(get_settings(), "sub_agent_max_tool_iterations", 4)

        prompt = _build_planner_system_prompt(["web_search"])

        # FRE-1541: briefing is the only path, so a uniform budget renders collapsed.
        assert "quick, standard, thorough (4 tool round(s) each)" in prompt
        assert "Scope every task so a worker can answer it inside its budget." in prompt

    def test_the_numbers_track_the_setting_rather_than_being_written_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Seeded negative for the live render: change the setting, change the prompt."""
        from personal_agent.config import get_settings
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
        )

        monkeypatch.setattr(get_settings(), "sub_agent_max_tool_iterations", 9)
        monkeypatch.setattr(get_settings(), "sub_agent_rounds_by_thoroughness", {"quick": 2})

        prompt = _build_planner_system_prompt(["web_search"])
        assert "quick (2 tool round(s)), standard (9 tool round(s))" in prompt


class TestTurnTimestampReachesEverySpec:
    """ADR-0149 D3 move 2 — the date travels one stated path, end to end."""

    @pytest.mark.asyncio
    async def test_every_dispatched_spec_carries_the_turn_timestamp(self) -> None:
        from datetime import datetime, timezone

        from personal_agent.orchestrator.expansion_controller import ExpansionController

        turn_started_at = datetime(2026, 9, 10, 12, 17, tzinfo=timezone.utc)
        specs: list[Any] = []

        async def _capture(**kwargs: Any) -> Any:
            specs.append(kwargs["spec"])
            return _make_sub_agent_result(kwargs["spec"].task)

        client = AsyncMock()
        client.respond = AsyncMock(return_value="not-json")

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_capture,
        ):
            await ExpansionController().execute(
                query="what is on this week",
                strategy="HYBRID",
                llm_client=client,
                trace_id="t",
                messages=[],
                turn_started_at=turn_started_at,
            )

        assert specs
        assert all(spec.turn_started_at == turn_started_at for spec in specs)

    @pytest.mark.asyncio
    async def test_every_dispatched_spec_carries_the_turn_place(self) -> None:
        """FRE-1883: the place travels beside the timestamp to every sub-agent."""
        from personal_agent.geo.turn_place import TurnPlace
        from personal_agent.orchestrator.expansion_controller import ExpansionController

        place = TurnPlace(timezone="Asia/Tokyo", timezone_source="request", town="Springfield")
        specs: list[Any] = []

        async def _capture(**kwargs: Any) -> Any:
            specs.append(kwargs["spec"])
            return _make_sub_agent_result(kwargs["spec"].task)

        client = AsyncMock()
        client.respond = AsyncMock(return_value="not-json")

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_capture,
        ):
            await ExpansionController().execute(
                query="what is on this week",
                strategy="HYBRID",
                llm_client=client,
                trace_id="t",
                messages=[],
                turn_place=place,
            )

        assert specs
        assert all(spec.turn_place is place for spec in specs)

    @pytest.mark.asyncio
    async def test_a_caller_that_passes_none_leaves_the_specs_dateless(self) -> None:
        """Seeded negative, and the honest default for a caller not yet updated."""
        from personal_agent.orchestrator.expansion_controller import ExpansionController

        specs: list[Any] = []

        async def _capture(**kwargs: Any) -> Any:
            specs.append(kwargs["spec"])
            return _make_sub_agent_result(kwargs["spec"].task)

        client = AsyncMock()
        client.respond = AsyncMock(return_value="not-json")

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_capture,
        ):
            await ExpansionController().execute(
                query="what is on this week",
                strategy="HYBRID",
                llm_client=client,
                trace_id="t",
                messages=[],
            )

        assert specs
        assert all(spec.turn_started_at is None for spec in specs)


# ==========================================================================
# ADR-0150 T2 (FRE-1493) — typed plans, no combine task, siblings
# ==========================================================================


def _typed_plan_json(*tasks: dict[str, Any], strategy: str = "HYBRID") -> str:
    return json.dumps({"strategy": strategy, "tasks": list(tasks)})


class TestPlanTypes:
    """FRE-1493 AC-3 (ADR-0150 AC-7, fixture half) — the planner picks registry types."""

    def test_unknown_type_is_rejected(self) -> None:
        raw = _typed_plan_json({"name": "a", "goal": "g", "type": "analyst"})
        assert _validate_plan_json(raw) is None

    def test_missing_type_is_rejected(self) -> None:
        assert _validate_plan_json(_typed_plan_json({"name": "a", "goal": "g"})) is None

    def test_one_unknown_type_rejects_the_whole_plan(self) -> None:
        raw = _typed_plan_json(
            {"name": "a", "goal": "g", "type": "researcher"},
            {"name": "b", "goal": "g", "type": "analyst"},
        )
        assert _validate_plan_json(raw) is None

    def test_unknown_thoroughness_is_rejected(self) -> None:
        raw = _typed_plan_json(
            {"name": "a", "goal": "g", "type": "researcher", "thoroughness": "exhaustive"}
        )
        assert _validate_plan_json(raw) is None

    def test_missing_thoroughness_takes_the_type_default(self) -> None:
        plan = _validate_plan_json(
            _typed_plan_json(
                {"name": "a", "goal": "g", "type": "researcher"},
                {"name": "b", "goal": "g", "type": "general"},
            )
        )
        assert plan is not None
        assert [t.thoroughness for t in plan.tasks] == ["standard", "quick"]

    @pytest.mark.asyncio
    async def test_mixed_plan_dispatches_both_with_their_tools(self) -> None:
        plan = _validate_plan_json(
            _typed_plan_json(
                {
                    "name": "find_events",
                    "goal": "g1",
                    "type": "researcher",
                    "thoroughness": "quick",
                },
                {"name": "sum_costs", "goal": "g2", "type": "general", "thoroughness": "thorough"},
            )
        )
        assert plan is not None
        specs: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            specs.append(kwargs["spec"])
            return _make_sub_agent_result(kwargs["spec"].task)

        await _dispatch_hermetic(
            ExpansionController(),
            plan,
            _run,
            granted=("web_search", *_GENERAL_TOOLS),
        )

        assert [(s.worker_type, s.thoroughness) for s in specs] == [
            (WorkerType.RESEARCHER, "quick"),
            (WorkerType.GENERAL, "thorough"),
        ]
        assert specs[0].tools == ["web_search", "read_skill"]
        assert specs[1].tools == list(_GENERAL_TOOLS)
        assert "read" in specs[1].tools

    @pytest.mark.asyncio
    async def test_an_unknown_type_never_reaches_dispatch(self) -> None:
        """Seeded end to end: the invalid plan falls back, and every dispatched spec is typed."""
        specs: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            specs.append(kwargs["spec"])
            return _make_sub_agent_result(kwargs["spec"].task)

        client = AsyncMock()
        client.respond = AsyncMock(
            return_value={
                "content": _typed_plan_json({"name": "a", "goal": "g", "type": "analyst"}),
                "cost_usd": 0.0,
            }
        )
        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent", side_effect=_run
        ):
            result = await ExpansionController().execute(
                query="what is on in Palma this week",
                strategy="HYBRID",
                llm_client=client,
                trace_id="t",
                messages=[],
            )

        assert result.plan is not None
        assert result.plan.is_fallback is True
        assert specs
        assert all(isinstance(s.worker_type, WorkerType) for s in specs)


# The real 2026-09-11 evidence plan (session bbc0ddaa, read from
# agent-captains-captures-subagents-2026-09): two research tasks and one combine
# task. Goals shortened; names are illustrative — captures record goals only.
_RECORDED_EVENTS_GOAL = (
    "Identify all events, festivals, concerts, markets, and cultural happenings taking "
    "place in Mallorca between September 19 and September 26, 2026."
)
_RECORDED_PLACES_GOAL = (
    "Compile a curated list of the best towns, beaches, and archaeological sites to "
    "visit in Mallorca, within about one hour's drive of Playa de Palma."
)
_RECORDED_COMBINE_GOAL = (
    "Combine the events research and the towns/beaches/archaeology research into a "
    "single cohesive 7-day trip guide."
)


class TestNoCombineTask:
    """FRE-1493 AC-4 (ADR-0150 AC-8, structural) — no reserved slot, no combine rule."""

    def test_max_tasks_holds_no_reserved_slot(self) -> None:
        from personal_agent.orchestrator.expansion_controller import _MAX_TASKS

        assert _MAX_TASKS == {"HYBRID": 3, "DECOMPOSE": 5}

    def test_the_planner_prompt_holds_no_combine_instruction(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
        )

        prompt = _build_planner_system_prompt(["web_search"])
        assert "synthesis task" not in prompt
        assert "recommendation task" not in prompt
        assert "+ 1" not in prompt
        assert "- HYBRID: 1-3 tasks\n" in prompt
        assert "- DECOMPOSE: 2-5 tasks\n" in prompt
        assert "do not add a task that combines or synthesises other tasks' results" in prompt

    def test_three_research_tasks_plus_a_combine_task_yield_three(self) -> None:
        """The ticket's seeded form: the combine task, last, is cut by the cap."""
        raw = _typed_plan_json(
            {"name": "find_events", "goal": _RECORDED_EVENTS_GOAL, "type": "researcher"},
            {"name": "find_places", "goal": _RECORDED_PLACES_GOAL, "type": "researcher"},
            {"name": "find_food", "goal": "Find restaurants near Palma.", "type": "researcher"},
            {"name": "combine_guide", "goal": _RECORDED_COMBINE_GOAL, "type": "general"},
        )
        plan = _validate_plan_json(raw, "HYBRID")
        assert plan is not None
        assert [t.name for t in plan.tasks] == ["find_events", "find_places", "find_food"]

    def test_the_recorded_plan_shows_the_cap_cannot_see_a_combine_task(self) -> None:
        """The real plan was 2+1, which fits the cap: validation keeps the combine task.

        Recorded so the gate sees it: removal of a combine task inside the cap rests
        on the planner prompt's rule alone, because the validator reads shape, not
        meaning.
        """
        raw = _typed_plan_json(
            {"name": "find_events", "goal": _RECORDED_EVENTS_GOAL, "type": "researcher"},
            {"name": "find_places", "goal": _RECORDED_PLACES_GOAL, "type": "researcher"},
            {"name": "combine_guide", "goal": _RECORDED_COMBINE_GOAL, "type": "general"},
        )
        plan = _validate_plan_json(raw, "HYBRID")
        assert plan is not None
        assert len(plan.tasks) == 3


class TestSiblingLine:
    """FRE-1493 AC-5 (ADR-0150 AC-9) — each worker is told what its siblings own."""

    @staticmethod
    async def _specs(plan: ExpansionPlan) -> list[Any]:
        specs: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            specs.append(kwargs["spec"])
            return _make_sub_agent_result(kwargs["spec"].task)

        await _dispatch_hermetic(ExpansionController(), plan, _run, granted=("web_search",))
        return specs

    @pytest.mark.asyncio
    async def test_two_task_fanout_each_names_the_other(self) -> None:
        from personal_agent.orchestrator.sub_agent import _build_task_message

        plan = ExpansionPlan(
            strategy="HYBRID",
            tasks=[
                _task("find_events", "g1", WorkerType.RESEARCHER),
                _task("find_places", "g2", WorkerType.RESEARCHER),
            ],
        )
        specs = await self._specs(plan)

        assert [s.sibling_tasks for s in specs] == [("find_places",), ("find_events",)]
        first = _build_task_message(specs[0], "t", None)
        second = _build_task_message(specs[1], "t", None)
        assert "Other workers in this turn own: find_places. Stay inside your task." in first
        assert "Other workers in this turn own: find_events. Stay inside your task." in second

    @pytest.mark.asyncio
    async def test_a_one_task_fanout_reads_none(self) -> None:
        from personal_agent.orchestrator.sub_agent import _build_task_message

        specs = await self._specs(_one_task_plan(WorkerType.RESEARCHER))

        assert specs[0].sibling_tasks == ()
        assert "Other workers in this turn own: none." in _build_task_message(specs[0], "t", None)


class TestOriginErrorStopsDispatch:
    """FRE-1501 AC-2 — no sibling is sent into a model server that just failed.

    On 2026-09-12 one worker's 500 was followed within 20 seconds by 503 for every
    caller. The fan-out is serialized, so the next sibling started at once, into the 503.
    """

    @staticmethod
    async def _dispatch(
        stop_reasons: list[str], turn_deadline_monotonic: float | None = None
    ) -> tuple[list[str], list[SubAgentResult], Any, ExpansionPlan]:
        from dataclasses import replace

        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(len(stop_reasons)))
        assert plan is not None
        expansion_result = ExpansionResult()
        dispatched: list[str] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            index = len(dispatched)
            dispatched.append(kwargs["spec"].task)
            stop_reason = stop_reasons[index]
            return replace(
                _make_sub_agent_result(kwargs["spec"].task, success=stop_reason == "completed"),
                stop_reason=stop_reason,
            )

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_run,
        ):
            results = await ExpansionController()._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-origin",
                messages=[],
                result=expansion_result,
                turn_deadline_monotonic=turn_deadline_monotonic,
            )
        return dispatched, results, expansion_result, plan

    @pytest.mark.asyncio
    async def test_an_origin_error_skips_every_queued_sibling(self) -> None:
        dispatched, results, expansion_result, plan = await self._dispatch(
            ["origin_error", "completed", "completed"]
        )

        assert dispatched == ["Goal for task 0"]
        assert [r.stop_reason for r in results] == ["origin_error"]
        assert expansion_result.skipped_tasks == ["task_1", "task_2"]
        assert expansion_result.skip_reason == "origin_error"

        # FRE-1360: the skip note is a harness instruction, carried in the directives.
        context = ExpansionController()._build_synthesis_directives(
            sub_results=results,
            skipped_tasks=expansion_result.skipped_tasks,
            skip_reason=expansion_result.skip_reason,
        )
        assert "model server failed" in context
        assert "time budget" not in context

    @pytest.mark.asyncio
    async def test_an_origin_error_gets_no_gap_replacement(self) -> None:
        """A stated tool gap on a felled worker must not send a replacement into the origin."""
        from dataclasses import replace

        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(1))
        assert plan is not None
        controller = ExpansionController()

        async def _run(**kwargs: Any) -> SubAgentResult:
            return replace(
                _make_sub_agent_result(
                    kwargs["spec"].task, success=False, stated_tool_gap="web_fetch"
                ),
                stop_reason="origin_error",
            )

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=_run,
            ),
            patch.object(controller, "_maybe_redispatch_on_gap", AsyncMock()) as redispatch,
        ):
            await controller._run_dispatch(
                plan=plan,
                llm_client=AsyncMock(),
                trace_id="test-trace-origin-gap",
                messages=[],
                result=ExpansionResult(),
            )

        redispatch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_worker_error_that_is_not_the_origin_still_dispatches_the_rest(
        self,
    ) -> None:
        dispatched, _results, expansion_result, _plan = await self._dispatch(
            ["error", "completed", "completed"]
        )

        assert len(dispatched) == 3
        assert expansion_result.skipped_tasks == []
        assert expansion_result.skip_reason is None

    @pytest.mark.asyncio
    async def test_a_turn_budget_skip_names_its_own_reason(self) -> None:
        dispatched, _results, expansion_result, _plan = await self._dispatch(
            ["completed", "completed"], turn_deadline_monotonic=time.monotonic() - 5.0
        )

        assert dispatched == []
        assert expansion_result.skip_reason == "turn_budget"


class TestRenderPlannerHistory:
    """FRE-1521 — ``_render_planner_history`` unit-level budget contract.

    A codex-review catch: charging every kept line ``len(line) + 1`` (for a
    joining newline) overcounts by one — ``"\\n".join`` needs only
    ``len(kept) - 1`` separators — which could drop a line that actually fit.
    """

    def test_two_lines_exactly_at_budget_are_both_kept(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _render_planner_history,
        )

        messages = [
            {"role": "user", "content": "x"},
            {"role": "user", "content": "y"},
        ]
        # "user: x\nuser: y" is exactly 15 chars — the old off-by-one charged
        # 16 (8 + 8) and would have dropped the oldest line.
        result = _render_planner_history(messages, 15)
        assert result == "user: x\nuser: y"

    def test_budget_too_small_for_even_the_newest_line_returns_empty(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _render_planner_history,
        )

        result = _render_planner_history([{"role": "user", "content": "a long message"}], 1)
        assert result == ""

    def test_zero_budget_with_messages_returns_empty(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _render_planner_history,
        )

        result = _render_planner_history([{"role": "user", "content": "hi"}], 0)
        assert result == ""


class TestPlannerBriefingMode:
    """FRE-1521 AC-2 / FRE-1541 AC-2 — the planner user message carries the
    conversation, before the Strategy/Query text, trimmed from the oldest end
    to planner_history_max_chars. Briefing is the only path (ADR-0154 D1).
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @pytest.mark.asyncio
    async def test_briefing_user_message_carries_history_before_query(
        self, controller: ExpansionController
    ) -> None:
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})
        mock_results = [_make_sub_agent_result("task_0")]

        history = [
            {"role": "user", "content": "Standing rule: prices in euros."},
            {"role": "assistant", "content": "Understood, euros it is."},
        ]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            await controller.execute(
                query="Plan today's lunch",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-briefing",
                messages=history,
            )

        user_content = client.respond.call_args.kwargs["messages"][1]["content"]
        assert "prices in euros" in user_content
        rule_pos = user_content.index("prices in euros")
        query_pos = user_content.index("Query: Plan today's lunch")
        assert rule_pos < query_pos

    @pytest.mark.asyncio
    async def test_briefing_trims_oldest_first_and_always_keeps_query(
        self, controller: ExpansionController, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.config import get_settings

        monkeypatch.setattr(get_settings(), "planner_history_max_chars", 40)

        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})
        mock_results = [_make_sub_agent_result("task_0")]

        history = [
            {"role": "user", "content": "OLDEST_MARKER a very old standing rule"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "NEWEST_MARKER the latest turn"},
        ]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            await controller.execute(
                query="Plan today's lunch",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-briefing-trim",
                messages=history,
            )

        user_content = client.respond.call_args.kwargs["messages"][1]["content"]
        assert "OLDEST_MARKER" not in user_content
        assert "NEWEST_MARKER" in user_content
        assert "Query: Plan today's lunch" in user_content

    @pytest.mark.asyncio
    async def test_briefing_with_no_history_omits_the_conversation_block(
        self, controller: ExpansionController
    ) -> None:
        """No messages: the user text stays exactly Strategy/Query, no empty block."""
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})
        mock_results = [_make_sub_agent_result("task_0")]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            await controller.execute(
                query="Plan lunch",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-briefing-empty",
                messages=[],
            )

        user_content = client.respond.call_args.kwargs["messages"][1]["content"]
        assert user_content == "Strategy: HYBRID\nQuery: Plan lunch\n\nProduce the JSON plan."

    @pytest.mark.asyncio
    async def test_briefing_drops_the_current_turn_duplicated_in_messages(
        self, controller: ExpansionController
    ) -> None:
        """A codex-review catch: the production caller passes `messages` as the
        turn's full window, which already ends with the current query
        (executor.py derives `query` from `ctx.messages[-1]`). Left in, that
        last entry would render into the history block AND the "Query:" line —
        wasting budget on a duplicate and evicting an older standing rule for
        no reason. None of the other briefing tests exercise this shape (their
        `messages` fixtures never repeat the query), so this is dedicated.
        """
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})
        mock_results = [_make_sub_agent_result("task_0")]

        messages = [
            {"role": "user", "content": "Standing rule: prices in euros."},
            {"role": "assistant", "content": "Understood."},
            {"role": "user", "content": "Plan today's lunch"},
        ]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            await controller.execute(
                query="Plan today's lunch",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-briefing-dedup",
                messages=messages,
            )

        user_content = client.respond.call_args.kwargs["messages"][1]["content"]
        assert user_content.count("Plan today's lunch") == 1
        assert "prices in euros" in user_content

    @pytest.mark.asyncio
    async def test_briefing_history_never_exceeds_the_char_budget(
        self, controller: ExpansionController, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A codex-review catch: an off-by-one in the join-separator count let
        the rendered history exceed max_chars by one character at an exact
        boundary. Uses a budget too small even for the newest line alone, so
        the strict contract (never exceed, not even by one message) is
        unambiguous either way.
        """
        from personal_agent.config import get_settings

        monkeypatch.setattr(get_settings(), "planner_history_max_chars", 5)

        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})
        mock_results = [_make_sub_agent_result("task_0")]

        history = [{"role": "user", "content": "a much longer standing rule than the budget"}]

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=mock_results,
        ):
            await controller.execute(
                query="Plan lunch",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-briefing-strict-budget",
                messages=history,
            )

        user_content = client.respond.call_args.kwargs["messages"][1]["content"]
        assert user_content == "Strategy: HYBRID\nQuery: Plan lunch\n\nProduce the JSON plan."


class TestPlannerBriefingSystemPromptRules:
    """FRE-1521 AC-2 (master's ticket comment, 2026-09-15 07:24 UTC, Phase B
    wording) / FRE-1541: rules 1-4 are part of every planner system prompt.
    """

    def test_briefing_rules_are_in_the_planner_prompt(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _PLANNER_BRIEFING_RULES,
            _build_planner_system_prompt,
        )

        prompt = _build_planner_system_prompt(["run_python"])

        assert len(_PLANNER_BRIEFING_RULES) == 4
        for rule in _PLANNER_BRIEFING_RULES:
            assert rule in prompt

    def test_planner_prompt_collapses_uniform_round_annotation(self) -> None:
        """Rule 5: drop the per-level round annotation when every level is equal.

        Test settings default sub_agent_rounds_by_thoroughness to empty, so
        every level reads the shared cap.
        """
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
        )

        assert "tool round(s) each" in _build_planner_system_prompt([])


class TestWorkerReceivesConstraints:
    """FRE-1521 AC-3 — a plan task's constraints must reach the worker's task
    text. Before this fix, SubAgentSpec.background carried the constraints,
    but no prompt builder in sub_agent.py reads that field.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    @pytest.mark.asyncio
    async def test_constraint_reaches_worker_task_text(
        self, controller: ExpansionController
    ) -> None:
        plan_json = json.dumps(
            {
                "strategy": "HYBRID",
                "tasks": [
                    {
                        "name": "lunch_task",
                        "goal": "Find lunch options",
                        "constraints": ["prices in euros"],
                        "type": "general",
                    }
                ],
            }
        )
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": plan_json, "cost_usd": 0.0})

        captured_specs: list[Any] = []

        async def _fake_run_sub_agent(spec: Any, **kwargs: Any) -> SubAgentResult:
            captured_specs.append(spec)
            return _make_sub_agent_result("lunch_task")

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_fake_run_sub_agent,
        ):
            await controller.execute(
                query="Plan lunch",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-constraints",
                messages=[],
            )

        assert len(captured_specs) == 1
        assert "prices in euros" in captured_specs[0].task

    @pytest.mark.asyncio
    async def test_no_constraints_leaves_task_text_as_the_bare_goal(
        self, controller: ExpansionController
    ) -> None:
        plan_json = json.dumps(
            {
                "strategy": "HYBRID",
                "tasks": [{"name": "task_0", "goal": "Find lunch options", "type": "general"}],
            }
        )
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": plan_json, "cost_usd": 0.0})

        captured_specs: list[Any] = []

        async def _fake_run_sub_agent(spec: Any, **kwargs: Any) -> SubAgentResult:
            captured_specs.append(spec)
            return _make_sub_agent_result("task_0")

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=_fake_run_sub_agent,
        ):
            await controller.execute(
                query="Plan lunch",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-no-constraints",
                messages=[],
            )

        assert captured_specs[0].task == "Find lunch options"


class TestPlannerCompletedTelemetryFRE1521:
    """FRE-1521 AC-4 / FRE-1541 scope 4 — planner_completed records history_chars,
    the plan's per-task constraints count, the mode that ran, the reasoning the
    response carried and the characters of each input.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    async def _completed_event(
        self,
        controller: ExpansionController,
        caplog: pytest.LogCaptureFixture,
        client: Any,
        messages: list[dict[str, str]],
    ) -> dict[str, Any]:
        caplog.set_level("INFO", logger="personal_agent.orchestrator.expansion_controller")
        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=[_make_sub_agent_result("task_0")],
        ):
            await controller.execute(
                query="Plan lunch",
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-telemetry",
                messages=messages,
            )
        events = [
            r.msg
            for r in caplog.records
            if isinstance(r.msg, dict) and r.msg.get("event") == "planner_completed"
        ]
        assert len(events) == 1
        return events[0]

    @pytest.mark.asyncio
    async def test_planner_completed_logs_history_chars_and_constraints(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        plan_json = json.dumps(
            {
                "strategy": "HYBRID",
                "tasks": [
                    {
                        "name": "task_0",
                        "goal": "Goal for task 0",
                        "constraints": ["prices in euros"],
                        "type": "general",
                    }
                ],
            }
        )
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": plan_json, "cost_usd": 0.0})

        event = await self._completed_event(
            controller, caplog, client, [{"role": "user", "content": "Standing rule: euros"}]
        )

        assert "brief_mode" not in event
        assert event["history_chars"] > 0
        assert event["task_constraints_count"] == [1]

    @pytest.mark.asyncio
    async def test_planner_completed_logs_zero_history_chars_with_no_messages(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})

        event = await self._completed_event(controller, caplog, client, [])

        assert event["history_chars"] == 0

    @pytest.mark.asyncio
    async def test_planner_completed_logs_per_input_character_counts(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})

        event = await self._completed_event(
            controller, caplog, client, [{"role": "user", "content": "Standing rule: euros"}]
        )

        chars = event["planner_input_chars"]
        user_content = client.respond.call_args.kwargs["messages"][1]["content"]
        system_content = client.respond.call_args.kwargs["messages"][0]["content"]
        assert chars["system"] == len(system_content)
        assert chars["history"] == len("user: Standing rule: euros")
        assert chars["digest"] == 0
        assert chars["message"] == len(
            "Strategy: HYBRID\nQuery: Plan lunch\n\nProduce the JSON plan."
        )
        assert set(chars) == {"system", "history", "digest", "message"}
        assert event["planner_input_total_chars"] == len(user_content)

    @pytest.mark.asyncio
    async def test_planner_completed_counts_the_reasoning_the_response_carried(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = AsyncMock()
        client.respond = AsyncMock(
            return_value={
                "content": _make_plan_json(1),
                "reasoning_trace": "r" * 120,
                "cost_usd": 0.0,
            }
        )

        event = await self._completed_event(controller, caplog, client, [])

        assert event["planner_reasoning_chars"] == 120

    @pytest.mark.asyncio
    async def test_planner_completed_logs_zero_reasoning_when_thinking_is_off(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = AsyncMock()
        client.respond = AsyncMock(
            return_value={"content": _make_plan_json(1), "reasoning_trace": None, "cost_usd": 0.0}
        )

        event = await self._completed_event(controller, caplog, client, [])

        assert event["planner_reasoning_chars"] == 0

    @pytest.mark.asyncio
    async def test_planner_completed_logs_the_mode_the_client_dispatches_in(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})
        client.model_def = SimpleNamespace(default_mode="planner")

        event = await self._completed_event(controller, caplog, client, [])

        assert event["planner_mode"] == "planner"

    @pytest.mark.asyncio
    async def test_planner_completed_logs_no_mode_for_a_client_without_a_definition(
        self, controller: ExpansionController, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})

        event = await self._completed_event(controller, caplog, client, [])

        assert event["planner_mode"] is None


class TestPlannerInputTooLargeFRE1541:
    """FRE-1541 AC-1 — when the query and the digest alone exceed the bound, the
    planner is not called and the attempt takes today's failure path.
    """

    @pytest.mark.asyncio
    async def test_oversized_query_does_not_call_the_model_and_takes_the_failure_path(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.config import get_settings

        monkeypatch.setattr(get_settings(), "planner_input_max_chars", 500)
        caplog.set_level("INFO", logger="personal_agent.orchestrator.expansion_controller")

        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})

        with patch(
            "personal_agent.orchestrator.expansion_controller.run_sub_agent",
            side_effect=[_make_sub_agent_result("task_0")],
        ):
            result = await ExpansionController().execute(
                query="q" * 600,
                strategy="HYBRID",
                llm_client=client,
                trace_id="test-trace-too-large",
                messages=[{"role": "user", "content": "an older turn"}],
            )

        client.respond.assert_not_called()
        client.respond.assert_not_awaited()
        events = {r.msg["event"]: r.msg for r in caplog.records if isinstance(r.msg, dict)}
        assert events["planner_failed"]["reason"] == "input_too_large"
        assert events["planner_failed"]["planner_input_chars"]["message"] > 600
        assert "fallback_planner_used" in events
        assert "planner_completed" not in events
        assert result.plan is not None

    @pytest.mark.asyncio
    async def test_a_caller_that_omits_the_bound_gets_the_settings_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.config import get_settings
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        monkeypatch.setattr(get_settings(), "planner_input_max_chars", 300)
        client = AsyncMock()
        client.respond = AsyncMock(return_value={"content": _make_plan_json(1), "cost_usd": 0.0})

        await ExpansionController()._run_planner(
            query="q" * 400,
            strategy="HYBRID",
            llm_client=client,
            trace_id="test-trace-default-bound",
            timeout_s=5.0,
            result=ExpansionResult(),
        )

        client.respond.assert_not_awaited()


class TestWorkerConversationContext:
    """FRE-1564 (owner decision A, 2026-10-10) — a worker that can send text out holds no history.

    Every worker used to carry the last four conversation messages. A `researcher` holds
    `web_search` and `fetch_url`, and a fetched page can instruct it to put that text in a
    query or an address. So a type that holds an outbound tool is briefed by its task text
    alone. A type with no outbound tool (`general`) still carries its four messages.
    """

    @pytest.fixture
    def controller(self) -> ExpansionController:
        return ExpansionController()

    _HISTORY: ClassVar[list[dict[str, Any]]] = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"private turn {i}"}
        for i in range(6)
    ]

    @staticmethod
    def _plan() -> ExpansionPlan:
        return ExpansionPlan(
            strategy="HYBRID",
            tasks=[
                _task(name="r", type_=WorkerType.RESEARCHER),
                _task(name="g", type_=WorkerType.GENERAL),
            ],
        )

    @staticmethod
    def _capture(specs: list[Any]) -> Any:
        async def _run(**kwargs: Any) -> SubAgentResult:
            specs.append(kwargs["spec"])
            return _make_sub_agent_result(f"task_{len(specs) - 1}")

        return _run

    @pytest.mark.asyncio
    async def test_the_researcher_is_briefed_without_history_and_general_keeps_its_four(
        self, controller: ExpansionController
    ) -> None:
        specs: list[Any] = []
        await _dispatch_hermetic(
            controller,
            self._plan(),
            self._capture(specs),
            granted=("web_search", "run_python"),
            messages=self._HISTORY,
        )

        by_type = {s.worker_type: s for s in specs}
        assert by_type[WorkerType.RESEARCHER].context == []
        assert by_type[WorkerType.GENERAL].context == self._HISTORY[-4:]
        assert len(by_type[WorkerType.GENERAL].context) == 4

    @pytest.mark.asyncio
    async def test_the_researchers_task_text_is_still_its_brief(
        self, controller: ExpansionController
    ) -> None:
        specs: list[Any] = []
        await _dispatch_hermetic(
            controller,
            ExpansionPlan(strategy="HYBRID", tasks=[_task(type_=WorkerType.RESEARCHER)]),
            self._capture(specs),
            granted=("web_search",),
            messages=self._HISTORY,
        )
        assert "Goal for task 0" in specs[0].task

    @pytest.mark.asyncio
    async def test_seeded_negative_with_the_rule_off_the_researcher_gets_its_history(
        self, controller: ExpansionController, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """*Fails if* the test above cannot tell the rule from its absence."""
        from personal_agent.orchestrator import expansion_controller as ec

        monkeypatch.setattr(ec, "carries_conversation_context", lambda _spec: True)
        specs: list[Any] = []
        await _dispatch_hermetic(
            controller,
            self._plan(),
            self._capture(specs),
            granted=("web_search", "run_python"),
            messages=self._HISTORY,
        )

        by_type = {s.worker_type: s for s in specs}
        assert by_type[WorkerType.RESEARCHER].context == self._HISTORY[-4:]

    @pytest.mark.asyncio
    async def test_the_messages_a_worker_model_receives_hold_no_history_for_the_researcher(
        self, controller: ExpansionController
    ) -> None:
        """The assembled request, not only the brief: what ``run_sub_agent`` sends the model."""
        from personal_agent.orchestrator import sub_agent as sa

        specs: list[Any] = []
        await _dispatch_hermetic(
            controller,
            self._plan(),
            self._capture(specs),
            granted=(),
            messages=self._HISTORY,
        )

        sent: dict[WorkerType, list[dict[str, Any]]] = {}
        for spec in specs:
            client = AsyncMock()

            async def _respond(_spec: Any = spec, _client: Any = client, **kwargs: Any) -> Any:
                sent.setdefault(_spec.worker_type, list(kwargs["messages"]))
                return {
                    "role": "assistant",
                    "content": "DONE",
                    "tool_calls": [],
                    "usage": {},
                    "response_id": None,
                }

            client.respond = _respond
            with patch.object(sa, "get_shared_tool_execution_layer", return_value=MagicMock()):
                await sa.run_sub_agent(spec=spec, llm_client=client, trace_id="t-ctx")

        def history_in(worker_type: WorkerType) -> list[str]:
            return [
                m["content"]
                for m in sent[worker_type]
                if isinstance(m.get("content"), str) and m["content"].startswith("private turn")
            ]

        assert history_in(WorkerType.RESEARCHER) == []
        assert history_in(WorkerType.GENERAL) == [m["content"] for m in self._HISTORY[-4:]]


class TestReadPathsReachTheGeneralWorker:
    """FRE-1580 (ADR-0156 D9.4): only the structured ``read_paths`` field grants a file.

    The planner may set it on a ``general`` task. The validator keeps absolute path strings
    only, and only for a type that holds ``read``. Dispatch hands it to the worker spec. A
    redispatch to the researcher drops it, and the conversation context with it.
    """

    @staticmethod
    def _plan_json(task_type: str, read_paths: object) -> str:
        return json.dumps(
            {
                "strategy": "HYBRID",
                "tasks": [
                    {"name": "t", "goal": "review", "type": task_type, "read_paths": read_paths}
                ],
            }
        )

    def test_the_validator_keeps_absolute_paths_for_general(self) -> None:
        plan = _validate_plan_json(
            self._plan_json(
                "general",
                ["/app/agent_workspace/a.md", "relative.md", 7, "/app/agent_workspace/a.md"],
            )
        )
        assert plan is not None
        assert plan.tasks[0].read_paths == ("/app/agent_workspace/a.md",)

    def test_the_researcher_never_gets_a_file(self) -> None:
        plan = _validate_plan_json(self._plan_json("researcher", ["/app/agent_workspace/a.md"]))
        assert plan is not None
        assert plan.tasks[0].read_paths == ()

    @pytest.mark.parametrize("bad", ["/app/a.md", {"path": "/app/a.md"}, None])
    def test_a_malformed_value_grants_nothing_and_keeps_the_plan(self, bad: object) -> None:
        plan = _validate_plan_json(self._plan_json("general", bad))
        assert plan is not None
        assert plan.tasks[0].read_paths == ()

    def test_the_planner_is_told_about_read_paths(self) -> None:
        from personal_agent.orchestrator.expansion_controller import (
            _build_planner_system_prompt,
            planner_plan_schema,
        )

        prompt = _build_planner_system_prompt(["read"])
        assert '"read_paths": ["string"]' in prompt
        assert "- read_paths: for a general task that must read a file" in prompt
        task_schema = planner_plan_schema()["properties"]["tasks"]["items"]
        assert task_schema["properties"]["read_paths"] == {
            "type": "array",
            "items": {"type": "string"},
        }
        assert "read_paths" not in task_schema["required"]

    @pytest.mark.asyncio
    async def test_dispatch_hands_read_paths_to_the_worker_spec(self) -> None:
        plan = ExpansionPlan(
            strategy="HYBRID",
            tasks=[
                PlanTask(
                    name="review",
                    goal="review the file",
                    type=WorkerType.GENERAL,
                    thoroughness="quick",
                    read_paths=("/app/agent_workspace/a.md",),
                )
            ],
        )
        specs: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            specs.append(kwargs["spec"])
            return _make_sub_agent_result("review")

        await _dispatch_hermetic(ExpansionController(), plan, _run, granted=_GENERAL_TOOLS)
        assert specs[0].read_paths == ("/app/agent_workspace/a.md",)
        assert "read" in specs[0].tools

    @pytest.mark.asyncio
    async def test_a_redispatch_to_the_researcher_drops_the_files_and_the_history(self) -> None:
        plan = ExpansionPlan(
            strategy="HYBRID",
            tasks=[
                PlanTask(
                    name="review",
                    goal="review the file",
                    type=WorkerType.GENERAL,
                    thoroughness="quick",
                    read_paths=("/app/agent_workspace/a.md",),
                )
            ],
        )
        history = [{"role": "user", "content": "private turn"}]
        specs: list[Any] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            specs.append(kwargs["spec"])
            if len(specs) == 1:
                return _make_sub_agent_result("review", stated_tool_gap="web_search")
            return _make_sub_agent_result("review")

        await _dispatch_hermetic(
            ExpansionController(),
            plan,
            _run,
            granted=(*_GENERAL_TOOLS, "web_search"),
            known=("web_search",),
            messages=history,
        )
        original, replacement = specs
        assert original.context == history
        assert original.read_paths == ("/app/agent_workspace/a.md",)
        assert replacement.worker_type == WorkerType.RESEARCHER
        assert replacement.read_paths == ()
        assert replacement.context == []


_FAKE_CLOUD_DEPLOYMENT = "fake-cloud"


def _helper_client(placement: Any, model_key: str = _FAKE_CLOUD_DEPLOYMENT) -> SimpleNamespace:
    """A dispatch client stand-in that carries the two facts the fan-out reads."""
    return SimpleNamespace(placement=placement, model_key=model_key)


def _concurrency_controller(ceiling: int) -> Any:
    """A real inference controller with the fake cloud deployment registered at ``ceiling``."""
    from personal_agent.llm_client.concurrency import InferenceConcurrencyController

    controller = InferenceConcurrencyController()
    controller.register_provider("fake", max_concurrency=50)
    controller.register_model(_FAKE_CLOUD_DEPLOYMENT, max_concurrency=ceiling, provider="fake")
    return controller


def _goal_index(spec: Any) -> int:
    """The plan index of a ``_make_plan_json`` task, read from its goal text."""
    return int(spec.task.removeprefix("Goal for task "))


class TestCloudParallelDispatch:
    """FRE-1635 — helpers on a cloud deployment run side by side; the local model stays serial.

    FRE-1380's reason (slm_server gains ~19% aggregate throughput from concurrency 1 to 3
    while per-request throughput falls 2.57x) holds for the local model only. A cloud API
    has no such limit, so the fan-out on a cloud deployment saves about two helper
    durations per three-helper turn.
    """

    @staticmethod
    async def _dispatch(
        placement: Any,
        durations: list[float],
        *,
        ceiling: int = 10,
        deadline_in: float | None = None,
        expansion_budget: int | None = None,
        session_id: str | None = None,
    ) -> tuple[list[SubAgentResult], Any, list[tuple[int, float, float]], list[float | None]]:
        """Dispatch ``len(durations)`` tasks; a worker stops at its deadline cap, as the real one does.

        ``deadline_in`` is read just before the dispatch call, so setup time in this
        helper never eats the turn's budget.
        """
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(len(durations)), "DECOMPOSE")
        assert plan is not None
        expansion_result = ExpansionResult()
        observed: list[tuple[int, float, float]] = []
        caps: list[float | None] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            index = _goal_index(kwargs["spec"])
            cap = kwargs["max_deadline_seconds"]
            caps.append(cap)
            start = time.monotonic()
            await asyncio.sleep(durations[index] if cap is None else min(durations[index], cap))
            observed.append((index, start, time.monotonic()))
            return _make_sub_agent_result(kwargs["spec"].task)

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=_run,
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.get_inference_concurrency_controller",
                return_value=_concurrency_controller(ceiling),
            ),
        ):
            results = await ExpansionController()._run_dispatch(
                plan=plan,
                llm_client=_helper_client(placement),
                trace_id="test-trace-fre1635",
                messages=[],
                result=expansion_result,
                session_id=session_id,
                turn_deadline_monotonic=(
                    None if deadline_in is None else time.monotonic() + deadline_in
                ),
                expansion_budget=expansion_budget,
            )
        return results, expansion_result, observed, caps

    @pytest.mark.asyncio
    async def test_cloud_helpers_overlap(self) -> None:
        """AC-1 — three 0.2 s helpers take about one helper's time, measured from the intervals."""
        from personal_agent.llm_client.models import Placement

        results, expansion_result, observed, _caps = await self._dispatch(
            Placement.CLOUD, [0.2, 0.2, 0.2]
        )

        assert len(results) == 3
        intervals = expansion_result.dispatch_intervals
        assert len(intervals) == 3
        # Every helper started before any helper ended: all three were in flight at once.
        assert max(iv.start_monotonic for iv in intervals) < min(
            iv.end_monotonic for iv in intervals
        )
        # The stub's own call windows agree with the controller's recording.
        assert max(start for _i, start, _e in observed) < min(end for _i, _s, end in observed)
        # From the intervals, not around the call: the governance lookup before the first task
        # took about 0.85 s on a slow CI runner.
        span = max(iv.end_monotonic for iv in intervals) - min(
            iv.start_monotonic for iv in intervals
        )
        assert span < 0.4

    @pytest.mark.asyncio
    async def test_local_helpers_run_one_after_another(self) -> None:
        """AC-2 — the same plan on the local model runs one helper at a time, as today."""
        from personal_agent.llm_client.models import Placement

        started = time.monotonic()
        results, expansion_result, _observed, _caps = await self._dispatch(
            Placement.LOCAL, [0.2, 0.2, 0.2]
        )
        elapsed = time.monotonic() - started

        assert len(results) == 3
        intervals = expansion_result.dispatch_intervals
        for earlier, later in zip(intervals, intervals[1:], strict=False):
            assert later.start_monotonic >= earlier.end_monotonic
        assert elapsed >= 0.6

    @pytest.mark.parametrize(
        ("placement_name", "expected_skipped"),
        [("LOCAL", ["task_1", "task_2", "task_3"]), ("CLOUD", ["task_2", "task_3"])],
    )
    @pytest.mark.asyncio
    async def test_deadline_skips_without_a_fabricated_result(
        self, placement_name: str, expected_skipped: list[str]
    ) -> None:
        """AC-3 — a task that cannot start before the turn deadline is skipped and recorded.

        Four 1 s tasks against a 0.4 s deadline (the margin covers the governance lookup
        before the first task, about 0.1 s). The cloud deployment admits two at a time, so
        tasks 2 and 3 wait for a slot that frees after the deadline. The local model runs
        task 0 alone, and every later task finds the deadline passed.
        """
        from personal_agent.llm_client.models import Placement

        started = time.monotonic()
        results, expansion_result, observed, caps = await self._dispatch(
            Placement[placement_name], [1.0, 1.0, 1.0, 1.0], ceiling=2, deadline_in=0.4
        )
        elapsed = time.monotonic() - started

        assert expansion_result.skipped_tasks == expected_skipped
        assert expansion_result.skip_reason == "turn_budget"
        dispatched = {f"task_{index}" for index, _s, _e in observed}
        assert dispatched.isdisjoint(expected_skipped)
        # No fabricated result: one result per dispatched task, none for a skipped one.
        assert len(results) == len(dispatched) == 4 - len(expected_skipped)
        assert {r.spec_task for r in results} == {
            f"Goal for task {name.removeprefix('task_')}" for name in dispatched
        }
        assert all(cap is not None and cap <= 0.4 for cap in caps)
        # The dispatch ends at the deadline, not after four (or two) full tasks.
        assert elapsed < 0.5

    @pytest.mark.asyncio
    async def test_cloud_deadline_already_passed_dispatches_nothing(self) -> None:
        """AC-3 — a turn already over its deadline skips every task on the parallel path too."""
        from personal_agent.llm_client.models import Placement

        results, expansion_result, observed, _caps = await self._dispatch(
            Placement.CLOUD, [0.01, 0.01, 0.01], deadline_in=-5.0
        )

        assert observed == []
        assert results == []
        assert expansion_result.skipped_tasks == ["task_0", "task_1", "task_2"]

    @pytest.mark.asyncio
    async def test_digests_reach_synthesis_in_plan_order(self) -> None:
        """AC-4 — the helpers finish in reverse order; synthesis still reads them in plan order."""
        from personal_agent.llm_client.models import Placement

        durations = [0.15, 0.10, 0.05]
        finished: list[int] = []
        planner = AsyncMock()
        planner.respond = AsyncMock(return_value={"content": _make_plan_json(3)})

        async def _run(**kwargs: Any) -> SubAgentResult:
            index = _goal_index(kwargs["spec"])
            await asyncio.sleep(durations[index])
            finished.append(index)
            return _make_sub_agent_result(kwargs["spec"].task, summary=f"digest {index}")

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=_run,
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.get_inference_concurrency_controller",
                return_value=_concurrency_controller(10),
            ),
        ):
            result = await ExpansionController().execute(
                query="Compare Redis, Memcached, and Hazelcast",
                strategy="HYBRID",
                llm_client=_helper_client(Placement.CLOUD),
                planner_llm_client=planner,
                trace_id="test-trace-fre1635-order",
                messages=[],
            )

        assert finished == [2, 1, 0]
        assert [r.spec_task for r in result.sub_agent_results] == [
            "Goal for task 0",
            "Goal for task 1",
            "Goal for task 2",
        ]
        assert [iv.task_name for iv in result.dispatch_intervals] == ["task_0", "task_1", "task_2"]
        positions = [result.synthesis_context.index(f"digest {i}") for i in range(3)]
        assert positions == sorted(positions)

    @pytest.mark.asyncio
    async def test_cloud_child_phases_overlap_and_pair(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each helper keeps its own SUB_AGENT phase; on the cloud path the phases overlap."""
        import personal_agent.transport.agui.transport as transport_mod
        from personal_agent.llm_client.models import Placement
        from personal_agent.transport.events import Phase, PhaseEndEvent, PhaseStartEvent

        events: list[Any] = []

        async def _capture(event: Any, session_id: str) -> None:
            if isinstance(event, (PhaseStartEvent, PhaseEndEvent)):
                events.append(event)

        monkeypatch.setattr(transport_mod, "_push_event", _capture)

        await self._dispatch(Placement.CLOUD, [0.05, 0.05, 0.05], session_id=str(uuid4()))

        children = [e for e in events if e.phase is Phase.SUB_AGENT]
        starts = [e for e in children if isinstance(e, PhaseStartEvent)]
        ends = [e for e in children if isinstance(e, PhaseEndEvent)]
        assert len(starts) == 3
        assert len(ends) == 3
        assert {e.phase_id for e in starts} == {e.phase_id for e in ends}
        # All three children started before the first one ended.
        assert children.index(ends[0]) > max(children.index(s) for s in starts)
        parent_start = next(
            e for e in events if e.phase is Phase.EXPANSION and isinstance(e, PhaseStartEvent)
        )
        assert all(e.parent_id == parent_start.phase_id for e in children)
        assert events[-1].phase is Phase.EXPANSION
        assert isinstance(events[-1], PhaseEndEvent)

    @pytest.mark.asyncio
    async def test_origin_error_skips_a_queued_cloud_sibling(self) -> None:
        """FRE-1501 on the parallel path: a sibling in flight finishes, a queued one skips."""
        from dataclasses import replace

        from personal_agent.llm_client.models import Placement
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        expansion_result = ExpansionResult()
        dispatched: list[int] = []

        async def _run(**kwargs: Any) -> SubAgentResult:
            index = _goal_index(kwargs["spec"])
            dispatched.append(index)
            if index == 0:
                await asyncio.sleep(0.01)  # task 1 is in flight by now; task 2 waits
                return replace(
                    _make_sub_agent_result(kwargs["spec"].task, success=False),
                    stop_reason="origin_error",
                )
            await asyncio.sleep(0.1)
            return _make_sub_agent_result(kwargs["spec"].task)

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=_run,
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.get_inference_concurrency_controller",
                return_value=_concurrency_controller(2),
            ),
        ):
            results = await ExpansionController()._run_dispatch(
                plan=plan,
                llm_client=_helper_client(Placement.CLOUD),
                trace_id="test-trace-fre1635-origin",
                messages=[],
                result=expansion_result,
            )

        assert sorted(dispatched) == [0, 1]
        assert [r.stop_reason for r in results] == ["origin_error", "completed"]
        assert expansion_result.skipped_tasks == ["task_2"]
        assert expansion_result.skip_reason == "origin_error"

    @pytest.mark.asyncio
    async def test_a_raise_outside_the_worker_call_keeps_its_type(self) -> None:
        """A bug outside ``run_sub_agent`` surfaces as itself, not wrapped in an ExceptionGroup."""
        from personal_agent.llm_client.models import Placement
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        controller = ExpansionController()

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=lambda **kwargs: _make_sub_agent_result(kwargs["spec"].task),
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.get_inference_concurrency_controller",
                return_value=_concurrency_controller(10),
            ),
            patch.object(
                controller, "_maybe_redispatch_on_gap", AsyncMock(side_effect=RuntimeError("bug"))
            ),
            pytest.raises(RuntimeError, match="bug"),
        ):
            await controller._run_dispatch(
                plan=plan,
                llm_client=_helper_client(Placement.CLOUD),
                trace_id="test-trace-fre1635-raise",
                messages=[],
                result=ExpansionResult(),
            )

    @pytest.mark.asyncio
    async def test_concurrent_raises_surface_the_lowest_plan_index(self) -> None:
        """Two tasks raise outside the worker call; the serial path would surface task 0's."""
        from personal_agent.llm_client.models import Placement
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        controller = ExpansionController()

        async def _bug(**kwargs: Any) -> SubAgentResult | None:
            name = kwargs["task"].name
            if name == "task_0":
                await asyncio.sleep(0.05)  # task 0 raises last
            raise RuntimeError(f"bug in {name}")

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=lambda **kwargs: _make_sub_agent_result(kwargs["spec"].task),
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.get_inference_concurrency_controller",
                return_value=_concurrency_controller(10),
            ),
            patch.object(controller, "_maybe_redispatch_on_gap", side_effect=_bug),
            pytest.raises(RuntimeError, match="bug in task_0"),
        ):
            await controller._run_dispatch(
                plan=plan,
                llm_client=_helper_client(Placement.CLOUD),
                trace_id="test-trace-fre1635-raises",
                messages=[],
                result=ExpansionResult(),
            )

    @pytest.mark.asyncio
    async def test_a_gap_replacement_runs_inside_its_task_slot(self) -> None:
        """The replacement holds its task's slot: the limit binds, and it follows its original."""
        from personal_agent.llm_client.models import Placement
        from personal_agent.orchestrator.expansion_controller import ExpansionResult

        plan = _validate_plan_json(_make_plan_json(3))
        assert plan is not None
        controller = ExpansionController()
        state = {"in_flight": 0, "max": 0}

        async def _occupy(seconds: float) -> None:
            state["in_flight"] += 1
            state["max"] = max(state["max"], state["in_flight"])
            await asyncio.sleep(seconds)
            state["in_flight"] -= 1

        async def _run(**kwargs: Any) -> SubAgentResult:
            await _occupy(0.03)
            return _make_sub_agent_result(kwargs["spec"].task)

        async def _replace(**kwargs: Any) -> SubAgentResult | None:
            if kwargs["task"].name != "task_0":
                return None
            await _occupy(0.06)
            return _make_sub_agent_result("replacement for task 0")

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=_run,
            ),
            patch(
                "personal_agent.orchestrator.expansion_controller.get_inference_concurrency_controller",
                return_value=_concurrency_controller(2),
            ),
            patch.object(controller, "_maybe_redispatch_on_gap", side_effect=_replace),
        ):
            results = await controller._run_dispatch(
                plan=plan,
                llm_client=_helper_client(Placement.CLOUD),
                trace_id="test-trace-fre1635-gap",
                messages=[],
                result=ExpansionResult(),
            )

        assert state["max"] == 2
        assert [r.spec_task for r in results] == [
            "Goal for task 0",
            "replacement for task 0",
            "Goal for task 1",
            "Goal for task 2",
        ]

    @pytest.mark.asyncio
    async def test_execute_forwards_the_expansion_budget_to_dispatch(self) -> None:
        planner = AsyncMock()
        planner.respond = AsyncMock(return_value={"content": _make_plan_json(2)})
        controller = ExpansionController()

        with (
            patch(
                "personal_agent.orchestrator.expansion_controller.run_sub_agent",
                side_effect=lambda **kwargs: _make_sub_agent_result(kwargs["spec"].task),
            ),
            patch.object(
                controller, "_run_dispatch", wraps=controller._run_dispatch
            ) as spy_dispatch,
        ):
            await controller.execute(
                query="Compare Redis and Memcached",
                strategy="HYBRID",
                llm_client=AsyncMock(),
                planner_llm_client=planner,
                trace_id="test-trace-fre1635-budget",
                messages=[],
                expansion_budget=2,
            )

        assert spy_dispatch.call_args.kwargs["expansion_budget"] == 2


class TestFanOutLimit:
    """FRE-1635 — the number of helpers in flight at once."""

    @staticmethod
    def _limit(client: Any, task_count: int, expansion_budget: int | None, ceiling: int) -> int:
        from personal_agent.orchestrator.expansion_controller import _fan_out_limit

        with patch(
            "personal_agent.orchestrator.expansion_controller.get_inference_concurrency_controller",
            return_value=_concurrency_controller(ceiling),
        ):
            return _fan_out_limit(client, task_count, expansion_budget)

    def test_cloud_is_bounded_by_the_task_count(self) -> None:
        from personal_agent.llm_client.models import Placement

        assert self._limit(_helper_client(Placement.CLOUD), 3, None, ceiling=10) == 3

    def test_cloud_is_bounded_by_the_deployment_ceiling(self) -> None:
        from personal_agent.llm_client.models import Placement

        assert self._limit(_helper_client(Placement.CLOUD), 3, None, ceiling=2) == 2

    @pytest.mark.parametrize(("budget", "expected"), [(1, 1), (0, 1), (2, 2)])
    def test_cloud_is_bounded_by_the_expansion_budget(self, budget: int, expected: int) -> None:
        from personal_agent.llm_client.models import Placement

        assert self._limit(_helper_client(Placement.CLOUD), 3, budget, ceiling=10) == expected

    def test_cloud_is_bounded_by_a_tighter_provider_ceiling(self) -> None:
        from personal_agent.llm_client.concurrency import InferenceConcurrencyController
        from personal_agent.llm_client.models import Placement
        from personal_agent.orchestrator.expansion_controller import _fan_out_limit

        controller = InferenceConcurrencyController()
        controller.register_provider("fake", max_concurrency=2)
        controller.register_model(_FAKE_CLOUD_DEPLOYMENT, max_concurrency=10, provider="fake")
        with patch(
            "personal_agent.orchestrator.expansion_controller.get_inference_concurrency_controller",
            return_value=controller,
        ):
            assert _fan_out_limit(_helper_client(Placement.CLOUD), 3, None) == 2

    def test_local_is_serial(self) -> None:
        from personal_agent.llm_client.models import Placement

        assert self._limit(_helper_client(Placement.LOCAL), 3, None, ceiling=10) == 1

    def test_a_client_without_placement_is_serial(self) -> None:
        assert self._limit(AsyncMock(), 3, None, ceiling=10) == 1

    def test_an_unregistered_cloud_deployment_is_serial(self) -> None:
        from personal_agent.llm_client.models import Placement

        client = _helper_client(Placement.CLOUD, model_key="not-in-the-catalog")
        assert self._limit(client, 3, None, ceiling=10) == 1
