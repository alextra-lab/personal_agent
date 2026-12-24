"""The checks that ``start_dev_job`` makes before it writes a row (FRE-1687, ADR-0159 D10).

None of these reaches the database: each refusal comes first. The database path is in
``tests/personal_agent/dev_agent/test_start_dev_job_integration.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from personal_agent.config import settings
from personal_agent.dev_agent import gateway
from personal_agent.dev_agent.github_app import CONVENTION_NAME, repo_name
from personal_agent.dev_agent.jobs import JobRefused
from personal_agent.telemetry import TraceContext
from personal_agent.tools.dev_job import (
    DevJobError,
    start_dev_job_executor,
    start_dev_job_model_choice,
    start_dev_job_pre_card_check,
)
from personal_agent.tools.executor import ApprovalGrant, approval_args_hash

_ARGS: dict[str, Any] = {
    "task": "Build a counter page.",
    "mode": "build",
    "kind": "page",
    "type": "page",
    "name": "click-counter",
}


def _card_args(args: dict[str, Any], job_id: UUID | None = None) -> dict[str, Any]:
    """The arguments of an approved card: the call's, plus the fields that the gateway adds."""
    job = job_id or uuid4()
    repo = repo_name(args["type"], args["name"], job) if "type" in args else "page-" + job.hex[:8]
    return {**args, "job_id": str(job), "repo": repo}


def _grant(args: dict[str, Any], *, card: dict[str, Any] | None = None) -> ApprovalGrant:
    """The grant of a card. ``card`` replaces the card's arguments, for a tampered card."""
    shown = card if card is not None else _card_args(args)
    return ApprovalGrant(
        request_id="r1", tool_call_id="c1", args_hash=approval_args_hash(shown), args=shown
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
    store.fix_source_repo = AsyncMock(return_value=None)
    store.fix_source_repo_deleted = AsyncMock(return_value=False)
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
            {**_ARGS, "mode": "deploy"},
            {**_ARGS, "mode": "fix"},
            {**_ARGS, "mode": "fix", "artifact_id": "not-a-uuid"},
            {**_ARGS, "artifact_id": str(uuid4())},
            {**_ARGS, "task": "   "},
            {**_ARGS, "task": "x" * 8001},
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
        store.fix_source_repo = AsyncMock(return_value=None)
        store.fix_source_repo_deleted = AsyncMock(return_value=False)
        with (
            patch.object(settings, "dev_agent_supervisor_enabled", True),
            patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
            pytest.raises(DevJobError) as refused,
        ):
            await start_dev_job_pre_card_check(_ARGS, _ctx())
        assert refused.value.code == reason

    async def test_it_refuses_invalid_arguments(self, available: MagicMock) -> None:
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check({**_ARGS, "mode": "fix"}, _ctx())
        assert refused.value.code == "invalid_arguments"

    async def test_a_non_uuid_identity_is_not_available(self, available: MagicMock) -> None:
        ctx = TraceContext.new_trace(user_id=uuid4(), session_id="not-a-uuid")
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check(_ARGS, ctx)
        assert refused.value.code == "not_available"

    async def test_a_fix_of_a_missing_artifact_is_refused(self, available: MagicMock) -> None:
        store = MagicMock()
        store.fix_source_exists = AsyncMock(return_value=False)
        store.fix_source_repo = AsyncMock(return_value=None)
        store.fix_source_repo_deleted = AsyncMock(return_value=False)
        store.refusal_before_card = AsyncMock(return_value=None)
        args = {**_ARGS, "mode": "fix", "artifact_id": str(uuid4())}
        with (
            patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
            pytest.raises(DevJobError) as refused,
        ):
            await start_dev_job_pre_card_check(args, _ctx())
        assert refused.value.code == "source_not_found"

    async def test_a_fix_of_a_page_whose_repo_the_owner_deleted_is_refused_with_a_clear_text(
        self, available: MagicMock
    ) -> None:
        """FRE-1976: the page stays published, so the source exists. The fix still refuses."""
        store = MagicMock()
        store.fix_source_exists = AsyncMock(return_value=True)
        store.fix_source_repo = AsyncMock(return_value="page-click-counter-35bf5246")
        store.fix_source_repo_deleted = AsyncMock(return_value=True)
        store.refusal_before_card = AsyncMock(return_value=None)
        args = {**_ARGS, "mode": "fix", "artifact_id": str(uuid4())}
        with (
            patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
            pytest.raises(DevJobError) as refused,
        ):
            await start_dev_job_pre_card_check(args, _ctx())
        assert refused.value.code == "source_repo_deleted"
        assert "deleted the repo" in str(refused.value)
        assert "mode 'build'" in (refused.value.next_action or "")
        store.refusal_before_card.assert_not_called()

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

    async def test_the_six_real_arguments_still_pass(self, available: MagicMock) -> None:
        await start_dev_job_pre_card_check(
            {**_ARGS, "task": "Fix it.", "mode": "fix", "artifact_id": str(uuid4())}, _ctx()
        )


@pytest.mark.asyncio
class TestTheKindOfJob:
    """FRE-1827 (ADR-0159 A3.1): the tool takes a ``kind``; ``python`` is never a ``fix``."""

    async def test_a_python_build_passes_before_the_card(self, available: MagicMock) -> None:
        await start_dev_job_pre_card_check({**_ARGS, "kind": "python"}, _ctx())

    @pytest.mark.parametrize("kind", [None, "", "Go", "Page", 3])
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

    @pytest.mark.parametrize("kind", ["python", "rust", "go"])
    async def test_a_program_with_fix_is_refused_before_the_card(
        self, available: MagicMock, kind: str
    ) -> None:
        args = {**_ARGS, "mode": "fix", "kind": kind, "artifact_id": str(uuid4())}
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check(args, _ctx())
        assert refused.value.code == "invalid_arguments"
        assert kind in refused.value.detail.message
        available.assert_not_called()

    @pytest.mark.parametrize("kind", ["python", "rust", "go"])
    async def test_a_program_with_fix_is_refused_by_the_executor_with_no_row(
        self, available: MagicMock, kind: str
    ) -> None:
        args = {**_ARGS, "mode": "fix", "kind": kind, "artifact_id": str(uuid4())}
        assert await _code(**args, ctx=_ctx(), approval=_grant(args)) == "invalid_arguments"
        available.assert_not_called()

    @pytest.mark.parametrize("kind", ["page", "python", "rust", "go"])
    async def test_the_job_is_created_with_its_kind(self, available: MagicMock, kind: str) -> None:
        args = {**_ARGS, "kind": kind}
        available.return_value = JobRefused("approval_missing")  # stop after the call is built
        await _code(**args, ctx=_ctx(), approval=_grant(args))
        assert available.await_args.kwargs["kind"] == kind

    async def test_every_task_text_requires_tests_and_a_validation(
        self, available: MagicMock
    ) -> None:
        stored = {}
        for kind in ("page", "python", "rust", "go"):
            args = {**_ARGS, "kind": kind}
            available.return_value = JobRefused("approval_missing")
            await _code(**args, ctx=_ctx(), approval=_grant(args))
            stored[kind] = available.await_args.kwargs["task_text"]
        for kind, text in stored.items():
            assert text.startswith(_ARGS["task"]), kind
            assert "tests" in text and "validation" in text, kind
        assert "uv" in stored["python"] and "PYTHONPATH" in stored["python"]
        assert "uv" not in stored["page"]
        assert "Cargo" in stored["rust"] and "clippy" in stored["rust"]
        assert "uv" not in stored["rust"]
        assert "go.sum" in stored["go"] and "go vet" in stored["go"]
        assert "uv" not in stored["go"] and "Cargo" not in stored["go"]

    def test_the_tool_descriptions_name_each_others_use(self) -> None:
        from personal_agent.tools.artifact_tools import artifact_draft_tool
        from personal_agent.tools.dev_job import start_dev_job_tool

        assert "artifact_draft" in start_dev_job_tool.description
        assert "repo" in start_dev_job_tool.description
        assert "tests" in start_dev_job_tool.description
        assert "start_dev_job" in artifact_draft_tool.description
        assert "quick" in artifact_draft_tool.description.lower()


def test_the_description_says_the_task_text_is_final_and_the_owner_can_stop_the_job() -> None:
    """FRE-1948 part A. The model learns both rules before it starts a job."""
    from personal_agent.tools.dev_job import start_dev_job_tool  # noqa: PLC0415

    description = start_dev_job_tool.description
    assert (
        "The task text is fixed at the start: "
        "finish it first, and ask the owner if it is not final." in description
    )
    assert "The owner can stop a job on its card." in description


def test_the_tool_schema_has_no_model_parameter() -> None:
    from personal_agent.tools.dev_job import start_dev_job_tool

    assert [p.name for p in start_dev_job_tool.parameters] == [
        "task",
        "mode",
        "kind",
        "artifact_id",
        "type",
        "name",
    ]


def test_the_registry_holds_the_model_choice_provider() -> None:
    import personal_agent.tools as tools
    from personal_agent.tools.registry import ToolRegistry

    registry = ToolRegistry()
    with patch.object(settings, "dev_agent_supervisor_enabled", True):
        tools.register_mvp_tools(registry)
    assert registry.get_model_choice("start_dev_job") is start_dev_job_model_choice


@pytest.mark.asyncio
class TestTheCardOffersTheBrokersFiveModels:
    """FRE-1824, FRE-1833, FRE-1864: the list comes from broker.yaml, the prices from the catalog."""

    async def test_five_models_with_qwen4_as_the_default(self) -> None:
        choice = await start_dev_job_model_choice()

        assert [o.id for o in choice.options] == [
            "qwen4-35b-a3b",
            "glm-5.3-scaleway",
            "claude_sonnet",
            "gpt-6.1-sol",
            "deepseek-v4.1-flash-scaleway",
        ]
        assert [o.label for o in choice.options] == [
            "Qwen4 35B-A3B (Mac)",
            "GLM-5.3",
            "Sonnet 5",
            "GPT-6.1 Sol",
            "DeepSeek V4.1 Flash",
        ]
        assert choice.default == "qwen4-35b-a3b"

    async def test_each_price_is_the_catalog_price_per_million_tokens(self) -> None:
        choice = await start_dev_job_model_choice()

        prices = {o.id: (o.input_usd_per_mtok, o.output_usd_per_mtok) for o in choice.options}
        assert prices == {
            # A local model costs nothing per call. It is not "unpriced".
            "qwen4-35b-a3b": ("0.00", "0.00"),
            "glm-5.3-scaleway": ("1.99", "6.08"),
            "claude_sonnet": ("2.00", "10.00"),
            "gpt-6.1-sol": ("2.00", "10.00"),
            "deepseek-v4.1-flash-scaleway": ("0.66", "1.99"),
        }

    async def test_the_list_follows_the_config_not_the_code(self) -> None:
        from personal_agent.dev_broker.config import load_broker_config

        base = load_broker_config()
        trimmed = base.model_copy(update={"card_models": base.card_models[:2]})
        with patch("personal_agent.tools.dev_job._broker_config", AsyncMock(return_value=trimmed)):
            choice = await start_dev_job_model_choice()
        assert [o.id for o in choice.options] == ["qwen4-35b-a3b", "glm-5.3-scaleway"]


@pytest.mark.asyncio
class TestTheExecutorUsesTheApprovedModel:
    """FRE-1824 AC-1 and AC-2 at the executor: the model comes from the grant, never an argument."""

    async def _run(self, available: MagicMock, model: str | None) -> dict[str, Any]:
        available.return_value = JobRefused("approval_missing")  # stop after the call is built
        grant = replace(_grant(_ARGS), model=model)
        await _code(**_ARGS, ctx=_ctx(), approval=grant)
        return dict(available.await_args.kwargs)

    @pytest.mark.parametrize(
        "model", ["qwen4-35b-a3b", "glm-5.3-scaleway", "claude_sonnet", "gpt-6.1-sol"]
    )
    async def test_the_job_and_the_evidence_name_the_chosen_model(
        self, available: MagicMock, model: str
    ) -> None:
        kwargs = await self._run(available, model)

        assert kwargs["model_id"] == model
        assert kwargs["approval"].model_id == model

    async def test_no_choice_runs_on_qwen4_and_the_evidence_names_none(
        self, available: MagicMock
    ) -> None:
        kwargs = await self._run(available, None)

        assert kwargs["model_id"] == "qwen4-35b-a3b"
        assert kwargs["approval"].model_id is None

    async def test_a_model_that_the_card_does_not_offer_creates_no_job(
        self, available: MagicMock
    ) -> None:
        grant = replace(_grant(_ARGS), model="qwen3.8-27b-ovh")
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


@pytest.mark.asyncio
class TestTheRepoNameOnTheCard:
    """FRE-1828: the gateway names the repo before the card, and the name is in the approval."""

    async def test_a_page_job_and_a_python_job_each_get_a_conforming_name(
        self, available: MagicMock
    ) -> None:
        """AC-1: the check returns the final name, which the layer puts on the card."""
        for kind, repo_type, name in (
            ("page", "page", "click-counter"),
            ("python", "script", "akamai-threat-scan"),
        ):
            fields = await start_dev_job_pre_card_check(
                {**_ARGS, "kind": kind, "type": repo_type, "name": name}, _ctx()
            )
            assert fields is not None
            assert CONVENTION_NAME.match(str(fields["repo"]))
            job_id = UUID(str(fields["job_id"]))
            assert fields["repo"] == f"{repo_type}-{name}-{job_id.hex[:8]}"

    async def test_each_call_gets_its_own_job_id(self, available: MagicMock) -> None:
        first = await start_dev_job_pre_card_check(_ARGS, _ctx())
        second = await start_dev_job_pre_card_check(_ARGS, _ctx())
        assert first is not None and second is not None
        assert first["job_id"] != second["job_id"]
        assert first["repo"] != second["repo"]

    async def test_the_type_is_not_the_kind(self, available: MagicMock) -> None:
        fields = await start_dev_job_pre_card_check(
            {**_ARGS, "kind": "python", "type": "lib"}, _ctx()
        )
        assert fields is not None and str(fields["repo"]).startswith("lib-click-counter-")

    @pytest.mark.parametrize(
        ("repo_type", "name"),
        [
            ("python", "click-counter"),  # a language, not a type
            ("", "click-counter"),
            ("page", None),  # a missing name
            ("page", ""),
            ("page", "counter"),  # one word
            ("page", "Click-Counter"),
            ("page", "click counter"),
            ("page", "click_counter!"),
            ("page", "a" * 41),
            ("page", "a-" + "b" * 40),  # too long
            ("page", "../../evil"),
            ("page", "click-counter\n"),  # a final newline
        ],
    )
    async def test_a_bad_type_or_name_is_refused_before_the_card_with_no_row(
        self, available: MagicMock, repo_type: object, name: object
    ) -> None:
        """AC-2."""
        args = {k: v for k, v in _ARGS.items() if k not in ("type", "name")}
        if repo_type is not None:
            args["type"] = repo_type
        if name is not None:
            args["name"] = name
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check(args, _ctx())
        assert refused.value.code == "invalid_arguments"
        assert "type" in refused.value.detail.message or "name" in refused.value.detail.message
        available.assert_not_called()

    @pytest.mark.parametrize("field", ["job_id", "repo"])
    async def test_a_model_cannot_send_the_gateways_fields(
        self, available: MagicMock, field: str
    ) -> None:
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check({**_ARGS, field: "page-evil-name-12345678"}, _ctx())
        assert refused.value.code == "invalid_arguments"

    async def test_a_fix_of_an_agent_built_page_shows_the_source_repo(
        self, available: MagicMock
    ) -> None:
        """AC-4: the card names the repo that the fix will use, and takes no type or name."""
        store = MagicMock()
        store.fix_source_exists = AsyncMock(return_value=True)
        store.fix_source_repo = AsyncMock(return_value="page-click-counter-35bf5246")
        store.fix_source_repo_deleted = AsyncMock(return_value=False)
        store.refusal_before_card = AsyncMock(return_value=None)
        args = {
            "task": "Fix it.",
            "mode": "fix",
            "kind": "page",
            "artifact_id": str(uuid4()),
        }
        with (
            patch.object(settings, "dev_agent_supervisor_enabled", True),
            patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
        ):
            fields = await start_dev_job_pre_card_check(args, _ctx())
        assert fields is not None
        assert fields["repo"] == "page-click-counter-35bf5246"

    @pytest.mark.parametrize(
        ("repo_type", "name"),
        [("python", "click-counter"), ("page", "Bad Name!"), ("page", "click-counter\n")],
    )
    async def test_a_fix_of_an_agent_built_page_checks_a_type_and_name_that_it_gets(
        self, available: MagicMock, repo_type: str, name: str
    ) -> None:
        """The source repo is kept, but a bad value that the model sends is not silently kept."""
        store = MagicMock()
        store.fix_source_exists = AsyncMock(return_value=True)
        store.fix_source_repo = AsyncMock(return_value="page-click-counter-35bf5246")
        store.fix_source_repo_deleted = AsyncMock(return_value=False)
        store.refusal_before_card = AsyncMock(return_value=None)
        args = {
            "task": "Fix it.",
            "mode": "fix",
            "kind": "page",
            "artifact_id": str(uuid4()),
            "type": repo_type,
            "name": name,
        }
        with (
            patch.object(settings, "dev_agent_supervisor_enabled", True),
            patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
            pytest.raises(DevJobError) as refused,
        ):
            await start_dev_job_pre_card_check(args, _ctx())
        assert refused.value.code == "invalid_arguments"

    async def test_a_fix_of_an_agent_built_page_takes_a_good_type_and_name(
        self, available: MagicMock
    ) -> None:
        store = MagicMock()
        store.fix_source_exists = AsyncMock(return_value=True)
        store.fix_source_repo = AsyncMock(return_value="page-click-counter-35bf5246")
        store.fix_source_repo_deleted = AsyncMock(return_value=False)
        store.refusal_before_card = AsyncMock(return_value=None)
        args = {
            "task": "Fix it.",
            "mode": "fix",
            "kind": "page",
            "artifact_id": str(uuid4()),
            "type": "page",
            "name": "click-counter",
        }
        with (
            patch.object(settings, "dev_agent_supervisor_enabled", True),
            patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
        ):
            fields = await start_dev_job_pre_card_check(args, _ctx())
        assert fields is not None and fields["repo"] == "page-click-counter-35bf5246"

    async def test_a_fix_of_an_uploaded_page_needs_a_type_and_a_name(
        self, available: MagicMock
    ) -> None:
        base = {"task": "Fix it.", "mode": "fix", "kind": "page", "artifact_id": str(uuid4())}
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check(base, _ctx())
        assert refused.value.code == "invalid_arguments"
        fields = await start_dev_job_pre_card_check(
            {**base, "type": "page", "name": "sales-dashboard"}, _ctx()
        )
        assert fields is not None and str(fields["repo"]).startswith("page-sales-dashboard-")


@pytest.mark.asyncio
class TestAMissingTypeTakesTheDefaultOfTheKind:
    """FRE-1991: a build with no ``type`` reaches the card at the first try, with the type shown."""

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [("page", "page"), ("python", "script"), ("rust", "script"), ("go", "script")],
    )
    async def test_the_card_shows_the_default_type(
        self, available: MagicMock, kind: str, expected: str
    ) -> None:
        """A build with no type shows the default of its kind on the card."""
        args = {"task": "Build it.", "mode": "build", "kind": kind, "name": "click-counter"}
        fields = await start_dev_job_pre_card_check(args, _ctx())
        assert fields is not None
        assert fields["type_default"] == expected
        assert str(fields["repo"]).startswith(f"{expected}-click-counter-")

    async def test_a_type_that_the_model_sends_is_not_marked_as_a_default(
        self, available: MagicMock
    ) -> None:
        """A type that the model sent is its own, and the card marks no default."""
        fields = await start_dev_job_pre_card_check(_ARGS, _ctx())
        assert fields is not None and "type_default" not in fields

    async def test_the_default_is_part_of_the_approved_hash(self) -> None:
        """The default is in the card fields, so it changes the hash of the approval."""
        job = uuid4()
        shown = {
            "task": "Build it.",
            "mode": "build",
            "kind": "go",
            "name": "click-counter",
            "job_id": str(job),
            "repo": repo_name("script", "click-counter", job),
            "type_default": "script",
        }
        assert approval_args_hash(shown) != approval_args_hash(
            {k: v for k, v in shown.items() if k != "type_default"}
        )

    def _call(self, job: UUID, **card: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build a call with no type and the card that shows its default."""
        args = {"task": "Build it.", "mode": "build", "kind": "go", "name": "click-counter"}
        shown = {
            **args,
            "job_id": str(job),
            "repo": repo_name("script", "click-counter", job),
            "type_default": "script",
            **card,
        }
        return args, {k: v for k, v in shown.items() if v is not None}

    async def test_the_job_is_created_from_the_card_that_shows_the_default(
        self, available: MagicMock
    ) -> None:
        """A card that shows the default starts the job in the repo of that default."""
        available.return_value = JobRefused("approval_missing")  # stop after the call is built
        job = uuid4()
        args, shown = self._call(job)
        await _code(**args, ctx=_ctx(), approval=_grant(args, card=shown))
        assert available.await_args.kwargs["planned_repo"] == f"script-click-counter-{job.hex[:8]}"

    @pytest.mark.parametrize(
        "tamper",
        [{"type_default": None}, {"type_default": "lib"}, {"repo": "lib-click-counter-00000000"}],
    )
    async def test_a_card_that_does_not_show_the_default_creates_no_job(
        self, available: MagicMock, tamper: dict[str, Any]
    ) -> None:
        """A card without the default, or with another one, creates no job."""
        args, shown = self._call(uuid4(), **tamper)
        assert await _code(**args, ctx=_ctx(), approval=_grant(args, card=shown)) == (
            "approval_missing"
        )
        available.assert_not_called()

    def test_the_type_is_optional_and_the_text_says_it_may_be_left_out(self) -> None:
        """The schema does not require the type, and the text tells the model so."""
        from personal_agent.tools.dev_job import start_dev_job_tool

        param = next(p for p in start_dev_job_tool.parameters if p.name == "type")
        assert param.required is False
        assert "Leave it out" in param.description
        assert "Required" not in param.description


@pytest.mark.asyncio
class TestTheExecutorUsesTheApprovedName:
    """FRE-1828: the job takes its id and its repo from the approved card, and nothing else."""

    async def test_the_job_gets_the_cards_id_and_repo(self, available: MagicMock) -> None:
        available.return_value = JobRefused("approval_missing")  # stop after the call is built
        job = uuid4()
        card = _card_args(_ARGS, job)
        await _code(**_ARGS, ctx=_ctx(), approval=_grant(_ARGS, card=card))

        kwargs = available.await_args.kwargs
        assert kwargs["job_id"] == job
        assert kwargs["planned_repo"] == card["repo"]
        assert CONVENTION_NAME.match(kwargs["planned_repo"])

    @pytest.mark.parametrize(
        "tamper",
        [
            {"repo": "page-click-counter-00000000"},  # not the repo of this id, type and name
            {"repo": "page-other-name-abababab"},
            {"job_id": "not-a-uuid"},
            {"job_id": None},
            {"repo": None},
        ],
    )
    async def test_a_card_that_does_not_match_its_own_name_creates_no_job(
        self, available: MagicMock, tamper: dict[str, Any]
    ) -> None:
        card = {**_card_args(_ARGS), **tamper}
        card = {k: v for k, v in card.items() if v is not None}
        assert await _code(**_ARGS, ctx=_ctx(), approval=_grant(_ARGS, card=card)) == (
            "approval_missing"
        )
        available.assert_not_called()

    async def test_a_grant_with_no_gateway_fields_creates_no_job(
        self, available: MagicMock
    ) -> None:
        """A card whose pre-card step did not run has no job id: fail closed."""
        grant = ApprovalGrant(
            request_id="r1",
            tool_call_id="c1",
            args_hash=approval_args_hash(_ARGS),
            args=_ARGS,
        )
        assert await _code(**_ARGS, ctx=_ctx(), approval=grant) == "approval_missing"
        available.assert_not_called()

    async def test_a_bad_name_in_the_call_creates_no_job(self, available: MagicMock) -> None:
        bad = {**_ARGS, "name": "Bad Name!"}
        card = {**_card_args(_ARGS), "name": "Bad Name!"}
        assert await _code(**bad, ctx=_ctx(), approval=_grant(bad, card=card)) == (
            "invalid_arguments"
        )
        available.assert_not_called()
