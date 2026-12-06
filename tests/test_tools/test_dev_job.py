"""The checks that ``start_dev_job`` makes before it writes a row (FRE-1687, ADR-0159 D10).

None of these reaches the database: each refusal comes first. The database path is in
``tests/personal_agent/dev_agent/test_start_dev_job_integration.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.config import settings
from personal_agent.dev_agent import gateway
from personal_agent.dev_agent.jobs import JobRefused
from personal_agent.telemetry import TraceContext
from personal_agent.tools.dev_job import (
    DevJobError,
    start_dev_job_executor,
    start_dev_job_model_choice,
    start_dev_job_pre_card_check,
)
from personal_agent.tools.executor import ApprovalGrant, approval_args_hash

_ARGS: dict[str, Any] = {"task": "Build a counter page.", "mode": "build", "kind": "page"}


def _grant(args: dict[str, Any]) -> ApprovalGrant:
    return ApprovalGrant(
        request_id="r1", tool_call_id="c1", args_hash=approval_args_hash(args), args=args
    )


def _ctx() -> TraceContext:
    return TraceContext.new_trace(user_id=uuid4(), session_id=str(uuid4()))


@pytest.fixture
def available() -> Iterator[MagicMock]:
    """The supervisor is on and running. Its job store is a fake that records any write."""
    store = MagicMock()
    store.create_approved_job = AsyncMock()
    store.refusal_before_card = AsyncMock(return_value=None)
    store.fix_source_exists = AsyncMock(return_value=True)
    with (
        patch.object(settings, "dev_agent_supervisor_enabled", True),
        patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
    ):
        yield store.create_approved_job


async def _code(**kwargs: Any) -> str:
    with pytest.raises(DevJobError) as refused:
        await start_dev_job_executor(**kwargs)
    return refused.value.code


@pytest.mark.asyncio
class TestRefusedBeforeTheDatabase:
    async def test_no_grant(self, available: MagicMock) -> None:
        assert await _code(**_ARGS, ctx=_ctx()) == "approval_required"
        available.assert_not_called()

    async def test_no_supervisor(self) -> None:
        with (
            patch.object(settings, "dev_agent_supervisor_enabled", True),
            patch("personal_agent.tools.dev_job._running_job_store", return_value=None),
        ):
            code = await _code(**_ARGS, ctx=_ctx(), approval=_grant(_ARGS))
        assert code == "not_available"

    async def test_no_session(self, available: MagicMock) -> None:
        ctx = TraceContext.new_trace(user_id=uuid4())
        assert await _code(**_ARGS, ctx=ctx, approval=_grant(_ARGS)) == "not_available"

    @pytest.mark.parametrize(
        "args",
        [
            {"task": "x", "mode": "deploy", "kind": "page"},
            {"task": "x", "mode": "fix", "kind": "page"},
            {"task": "x", "mode": "fix", "kind": "page", "artifact_id": "not-a-uuid"},
            {"task": "x", "mode": "build", "kind": "page", "artifact_id": str(uuid4())},
            {"task": "   ", "mode": "build", "kind": "page"},
            {"task": "x" * 8001, "mode": "build", "kind": "page"},
        ],
    )
    async def test_invalid_arguments(self, available: MagicMock, args: dict[str, Any]) -> None:
        assert await _code(**args, ctx=_ctx(), approval=_grant(args)) == "invalid_arguments"
        available.assert_not_called()


@pytest.mark.asyncio
class TestPreCardCheck:
    async def test_it_passes_a_call_that_can_start(self, available: MagicMock) -> None:
        await start_dev_job_pre_card_check(_ARGS, _ctx())

    @pytest.mark.parametrize("reason", ["job_active", "month_cap_reached"])
    async def test_it_refuses_what_the_store_would_refuse(self, reason: str) -> None:
        store = MagicMock()
        store.refusal_before_card = AsyncMock(return_value=reason)
        store.fix_source_exists = AsyncMock(return_value=True)
        with (
            patch.object(settings, "dev_agent_supervisor_enabled", True),
            patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
            pytest.raises(DevJobError) as refused,
        ):
            await start_dev_job_pre_card_check(_ARGS, _ctx())
        assert refused.value.code == reason

    async def test_it_refuses_invalid_arguments(self, available: MagicMock) -> None:
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check({"task": "x", "mode": "fix", "kind": "page"}, _ctx())
        assert refused.value.code == "invalid_arguments"

    async def test_a_non_uuid_identity_is_not_available(self, available: MagicMock) -> None:
        ctx = TraceContext.new_trace(user_id=uuid4(), session_id="not-a-uuid")
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check(_ARGS, ctx)
        assert refused.value.code == "not_available"

    async def test_a_fix_of_a_missing_artifact_is_refused(self, available: MagicMock) -> None:
        store = MagicMock()
        store.fix_source_exists = AsyncMock(return_value=False)
        store.refusal_before_card = AsyncMock(return_value=None)
        args = {"task": "Fix it.", "mode": "fix", "kind": "page", "artifact_id": str(uuid4())}
        with (
            patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
            pytest.raises(DevJobError) as refused,
        ):
            await start_dev_job_pre_card_check(args, _ctx())
        assert refused.value.code == "source_not_found"

    async def test_a_broker_config_that_fails_to_load_is_not_available(
        self, available: MagicMock
    ) -> None:
        with (
            patch(
                "personal_agent.tools.dev_job._broker_config",
                AsyncMock(side_effect=FileNotFoundError("broker.yaml")),
            ),
            pytest.raises(DevJobError) as refused,
        ):
            await start_dev_job_pre_card_check(_ARGS, _ctx())
        assert refused.value.code == "not_available"

    def test_the_registry_holds_it(self) -> None:
        import personal_agent.tools as tools
        from personal_agent.tools.registry import ToolRegistry

        registry = ToolRegistry()
        with patch.object(settings, "dev_agent_supervisor_enabled", True):
            tools.register_mvp_tools(registry)
        assert registry.get_pre_card_check("start_dev_job") is start_dev_job_pre_card_check


@pytest.mark.asyncio
class TestTheModelIsNotAnArgument:
    """FRE-1824 AC-3: a call whose arguments name a model is refused before the card."""

    @pytest.mark.parametrize("name", ["model", "model_id", "llm", "Model"])
    async def test_an_extra_argument_is_refused_before_the_card(
        self, available: MagicMock, name: str
    ) -> None:
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check({**_ARGS, name: "claude_sonnet"}, _ctx())
        assert refused.value.code == "invalid_arguments"
        assert "approval card" in refused.value.detail.message
        available.assert_not_called()

    async def test_the_four_real_arguments_still_pass(self, available: MagicMock) -> None:
        await start_dev_job_pre_card_check(
            {"task": "Fix it.", "mode": "fix", "kind": "page", "artifact_id": str(uuid4())},
            _ctx(),
        )


@pytest.mark.asyncio
class TestTheKindOfJob:
    """FRE-1827 (ADR-0159 A3.1): the tool takes a ``kind``; ``python`` is never a ``fix``."""

    async def test_a_python_build_passes_before_the_card(self, available: MagicMock) -> None:
        await start_dev_job_pre_card_check({**_ARGS, "kind": "python"}, _ctx())

    @pytest.mark.parametrize("kind", [None, "", "rust", "Page", 3])
    async def test_a_missing_or_unknown_kind_is_refused_before_the_card(
        self, available: MagicMock, kind: object
    ) -> None:
        args = {k: v for k, v in _ARGS.items() if k != "kind"}
        if kind is not None:
            args["kind"] = kind
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check(args, _ctx())
        assert refused.value.code == "invalid_arguments"
        assert "kind" in refused.value.detail.message

    async def test_python_with_fix_is_refused_before_the_card(self, available: MagicMock) -> None:
        args = {"task": "Fix it.", "mode": "fix", "kind": "python", "artifact_id": str(uuid4())}
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check(args, _ctx())
        assert refused.value.code == "invalid_arguments"
        assert "python" in refused.value.detail.message
        available.assert_not_called()

    async def test_python_with_fix_is_refused_by_the_executor_with_no_row(
        self, available: MagicMock
    ) -> None:
        args = {"task": "Fix it.", "mode": "fix", "kind": "python", "artifact_id": str(uuid4())}
        assert await _code(**args, ctx=_ctx(), approval=_grant(args)) == "invalid_arguments"
        available.assert_not_called()

    @pytest.mark.parametrize("kind", ["page", "python"])
    async def test_the_job_is_created_with_its_kind(self, available: MagicMock, kind: str) -> None:
        args = {**_ARGS, "kind": kind}
        available.return_value = JobRefused("approval_missing")  # stop after the call is built
        await _code(**args, ctx=_ctx(), approval=_grant(args))
        assert available.await_args.kwargs["kind"] == kind

    async def test_every_task_text_requires_tests_and_a_validation(
        self, available: MagicMock
    ) -> None:
        stored = {}
        for kind in ("page", "python"):
            args = {**_ARGS, "kind": kind}
            available.return_value = JobRefused("approval_missing")
            await _code(**args, ctx=_ctx(), approval=_grant(args))
            stored[kind] = available.await_args.kwargs["task_text"]
        for kind, text in stored.items():
            assert text.startswith(_ARGS["task"]), kind
            assert "tests" in text and "validation" in text, kind
        assert "uv" in stored["python"] and "PYTHONPATH" in stored["python"]
        assert "uv" not in stored["page"]

    def test_the_tool_descriptions_name_each_others_use(self) -> None:
        from personal_agent.tools.artifact_tools import artifact_draft_tool
        from personal_agent.tools.dev_job import start_dev_job_tool

        assert "artifact_draft" in start_dev_job_tool.description
        assert "repo" in start_dev_job_tool.description
        assert "tests" in start_dev_job_tool.description
        assert "start_dev_job" in artifact_draft_tool.description
        assert "quick" in artifact_draft_tool.description.lower()


def test_the_tool_schema_has_no_model_parameter() -> None:
    from personal_agent.tools.dev_job import start_dev_job_tool

    assert [p.name for p in start_dev_job_tool.parameters] == [
        "task",
        "mode",
        "kind",
        "artifact_id",
    ]


def test_the_registry_holds_the_model_choice_provider() -> None:
    import personal_agent.tools as tools
    from personal_agent.tools.registry import ToolRegistry

    registry = ToolRegistry()
    with patch.object(settings, "dev_agent_supervisor_enabled", True):
        tools.register_mvp_tools(registry)
    assert registry.get_model_choice("start_dev_job") is start_dev_job_model_choice


@pytest.mark.asyncio
class TestTheCardOffersTheBrokersThreeModels:
    """FRE-1824: the list comes from broker.yaml, the prices from the catalog."""

    async def test_three_models_with_glm_as_the_default(self) -> None:
        choice = await start_dev_job_model_choice()

        assert [o.id for o in choice.options] == [
            "glm-5.3-scaleway",
            "claude_sonnet",
            "gpt-6.1-sol",
        ]
        assert [o.label for o in choice.options] == ["GLM-5.3", "Sonnet 5", "GPT-6.1 Sol"]
        assert choice.default == "glm-5.3-scaleway"

    async def test_each_price_is_the_catalog_price_per_million_tokens(self) -> None:
        choice = await start_dev_job_model_choice()

        prices = {o.id: (o.input_usd_per_mtok, o.output_usd_per_mtok) for o in choice.options}
        assert prices == {
            "glm-5.3-scaleway": ("2.12", "6.49"),
            "claude_sonnet": ("2.00", "10.00"),
            "gpt-6.1-sol": ("2.00", "10.00"),
        }

    async def test_the_list_follows_the_config_not_the_code(self) -> None:
        from personal_agent.dev_broker.config import load_broker_config

        base = load_broker_config()
        trimmed = base.model_copy(update={"card_models": base.card_models[:2]})
        with patch("personal_agent.tools.dev_job._broker_config", AsyncMock(return_value=trimmed)):
            choice = await start_dev_job_model_choice()
        assert [o.id for o in choice.options] == ["glm-5.3-scaleway", "claude_sonnet"]


@pytest.mark.asyncio
class TestTheExecutorUsesTheApprovedModel:
    """FRE-1824 AC-1 and AC-2 at the executor: the model comes from the grant, never an argument."""

    async def _run(self, available: MagicMock, model: str | None) -> dict[str, Any]:
        available.return_value = JobRefused("approval_missing")  # stop after the call is built
        grant = ApprovalGrant(
            request_id="r1",
            tool_call_id="c1",
            args_hash=approval_args_hash(_ARGS),
            args=_ARGS,
            model=model,
        )
        await _code(**_ARGS, ctx=_ctx(), approval=grant)
        return dict(available.await_args.kwargs)

    @pytest.mark.parametrize("model", ["glm-5.3-scaleway", "claude_sonnet", "gpt-6.1-sol"])
    async def test_the_job_and_the_evidence_name_the_chosen_model(
        self, available: MagicMock, model: str
    ) -> None:
        kwargs = await self._run(available, model)

        assert kwargs["model_id"] == model
        assert kwargs["approval"].model_id == model

    async def test_no_choice_runs_on_glm_and_the_evidence_names_none(
        self, available: MagicMock
    ) -> None:
        kwargs = await self._run(available, None)

        assert kwargs["model_id"] == "glm-5.3-scaleway"
        assert kwargs["approval"].model_id is None

    async def test_a_model_that_the_card_does_not_offer_creates_no_job(
        self, available: MagicMock
    ) -> None:
        grant = ApprovalGrant(
            request_id="r1",
            tool_call_id="c1",
            args_hash=approval_args_hash(_ARGS),
            args=_ARGS,
            model="deepseek-v4.1-flash-scaleway",
        )
        assert await _code(**_ARGS, ctx=_ctx(), approval=grant) == "invalid_arguments"
        available.assert_not_called()


class TestSupervisorRunning:
    def test_false_before_a_start(self) -> None:
        with patch.object(gateway, "_running", None):
            assert gateway.running_job_store() is None

    @pytest.mark.asyncio
    async def test_true_while_the_task_runs_and_false_after(self) -> None:
        task = asyncio.create_task(asyncio.sleep(10))
        running = MagicMock(task=task)
        with patch.object(gateway, "_running", running):
            assert gateway.running_job_store() is not None
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert gateway.running_job_store() is None
