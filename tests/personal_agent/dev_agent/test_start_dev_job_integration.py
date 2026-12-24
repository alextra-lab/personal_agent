# ruff: noqa: D102
"""``start_dev_job`` and the durable approval decision on the test stack (ADR-0159 D10; FRE-1687).

Each call goes through the real :class:`ToolExecutionLayer`, the production permission rules and
the real :meth:`AGUITransport.record_approval_decision`. Only the card's answer is a fake. Apply
migration 0041 to the test stack first (as ``agent``)::

    docker exec -i build-postgres-test-1 psql -U agent -d personal_agent \
        < docker/postgres/migrations/0041_tool_approval_decisions.sql

Also apply migration 0043 (the owner's model on the decision row, FRE-1824) the same way.

The ticket's criteria, one class each:

- AC-1: an approved call creates exactly one row, and its approval request id matches one
  persisted ``approve`` for the same session and tool.
- AC-2: deny, timeout, a reused approval and a missing or mismatched decision create no row.
- AC-3: the call returns within 10 seconds with no supervisor progress at all.
- AC-4: an active job and a reached month cap each refuse with a reason and create no row.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from personal_agent.config import load_governance_config, settings
from personal_agent.dev_agent.jobs import (
    ApprovalEvidence,
    JobCreated,
    JobRefused,
    JobState,
    JobStore,
)
from personal_agent.dev_broker.clock import month_start
from personal_agent.dev_broker.config import load_broker_config
from personal_agent.governance.models import Mode
from personal_agent.service.database import engine
from personal_agent.telemetry import TraceContext
from personal_agent.tools.dev_job import (
    start_dev_job_executor,
    start_dev_job_model_choice,
    start_dev_job_pre_card_check,
    start_dev_job_tool,
)
from personal_agent.tools.executor import ToolExecutionLayer, approval_args_hash
from personal_agent.tools.registry import ToolRegistry
from personal_agent.transport.agui.transport import AGUITransport
from personal_agent.transport.agui.ws_endpoint import ApprovalDecision

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_TASK = "Build a page with one button that counts its clicks."
#: A build call as the model sends it (FRE-1828: with the type and the name of the repo).
_BUILD = {"task": _TASK, "mode": "build", "kind": "page", "type": "page", "name": "click-counter"}


class _Turn:
    """One session on the test stack, and the calls of its turn."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool
        self.session_id = uuid4()
        self.user_id = uuid4()

    def ctx(self) -> TraceContext:
        return TraceContext.new_trace(user_id=self.user_id, session_id=str(self.session_id))

    async def call(
        self,
        answer: str,
        args: dict[str, Any] | None = None,
        *,
        call_id: str = "call-1",
        model: str | None = None,
    ) -> tuple[Any, AsyncMock]:
        """Call ``start_dev_job`` through the execution layer, with the card answered ``answer``.

        ``model`` is the model that the owner picks on the card. ``None`` is an answer with no
        choice, as an old PWA sends it.
        """
        registry = ToolRegistry()
        registry.register(
            start_dev_job_tool,
            start_dev_job_executor,
            pre_card_check=start_dev_job_pre_card_check,
            model_choice=start_dev_job_model_choice,
        )
        mode_manager = AsyncMock()
        mode_manager.get_current_mode = lambda: Mode.NORMAL
        transport = AGUITransport()
        card = AsyncMock(return_value=ApprovalDecision(decision=answer, model=model))  # type: ignore[arg-type]
        layer = ToolExecutionLayer(
            registry=registry,
            governance_config=load_governance_config(),
            mode_manager=mode_manager,
            transport=transport,
        )
        with (
            patch.object(transport, "request_tool_approval", card),
            patch("personal_agent.tools.executor.settings.approval_ui_enabled", True),
            patch.object(settings, "dev_agent_supervisor_enabled", True),
            patch(
                "personal_agent.tools.dev_job._running_job_store",
                return_value=JobStore(self.pool),
            ),
        ):
            result = await layer.execute_tool(
                "start_dev_job",
                args if args is not None else dict(_BUILD),
                self.ctx(),
                session_id=str(self.session_id),
                tool_call_id=call_id,
            )
        return result, card

    async def jobs(self) -> list[asyncpg.Record]:
        return list(
            await self.pool.fetch("SELECT * FROM dev_jobs WHERE session_id = $1", self.session_id)
        )

    async def decisions(self) -> list[asyncpg.Record]:
        return list(
            await self.pool.fetch(
                "SELECT * FROM tool_approval_decisions WHERE session_id = $1", self.session_id
            )
        )

    async def cleanup(self) -> None:
        ids = [r["id"] for r in await self.jobs()]
        if ids:
            await self.pool.execute(
                "DELETE FROM dev_job_actions WHERE job_id = ANY($1::uuid[])", ids
            )
            await self.pool.execute("DELETE FROM dev_jobs WHERE id = ANY($1::uuid[])", ids)
        await self.pool.execute(
            "DELETE FROM tool_approval_decisions WHERE session_id = $1", self.session_id
        )


@pytest_asyncio.fixture
async def turn(admin_pool: asyncpg.Pool) -> AsyncIterator[_Turn]:
    if await admin_pool.fetchval("SELECT to_regclass('public.tool_approval_decisions')") is None:
        pytest.skip("tool_approval_decisions is missing: apply migration 0041 to the test stack")
    if not await admin_pool.fetchval(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'tool_approval_decisions' AND column_name = 'model_id'"
    ):
        pytest.skip("tool_approval_decisions.model_id is missing: apply migration 0043")
    created = _Turn(admin_pool)
    # A run of many files leaves pooled connections that belong to a closed loop. Start with none.
    await engine.dispose()

    @asynccontextmanager
    async def _no_phase(**_kw: Any) -> AsyncIterator[None]:
        yield None

    try:
        # The card's phase events need a sessions row, which this test does not create.
        with patch("personal_agent.transport.agui.transport.phase_span", _no_phase):
            yield created
    finally:
        await created.cleanup()
        # Each test runs on its own event loop. A pooled connection of the shared engine that is
        # bound to this loop must not leak into the next test.
        await engine.dispose()


def _error(result: Any) -> dict[str, Any]:
    assert result.success is False
    assert result.error_detail is not None
    return {"code": result.error_detail.code, "message": result.error_detail.message}


async def _end(store: JobStore, job_id: UUID) -> None:
    """End the job, so the one-job slot is free again."""
    taken = await store.claim_new("fre1687-test", 120.0)
    assert taken is not None and taken[0].id == job_id
    _, lease = taken
    await store.fenced(
        lease,
        "cleanup",
        lambda conn: store.finish(conn, lease, JobState.FAILED, "test"),
        lease_seconds=120.0,
    )


class TestApprovedCallCreatesOneJob:
    """AC-1."""

    async def test_one_row_bound_to_one_persisted_approve(self, turn: _Turn) -> None:
        result, card = await turn.call("approve")

        assert result.success is True, result.error
        assert result.output["state"] == "queued"
        jobs, decisions = await turn.jobs(), await turn.decisions()
        assert len(jobs) == 1 and len(decisions) == 1
        job, decision = jobs[0], decisions[0]
        assert str(job["id"]) == result.output["job_id"]
        # The card's request id, the persisted decision and the job row are one id.
        assert job["approval_request_id"] == card.await_args.kwargs["request_id"]
        assert decision["request_id"] == job["approval_request_id"]
        assert decision["decision"] == "approve"
        assert decision["tool"] == "start_dev_job"
        assert decision["tool_call_id"] == "call-1"
        # FRE-1828: the hash covers the card's arguments, which hold the final repo name.
        shown = dict(card.await_args.kwargs["args"])
        assert decision["args_hash"] == approval_args_hash(shown)
        assert shown == {**_BUILD, "job_id": str(job["id"]), "repo": job["planned_repo"]}
        assert job["planned_repo"] == f"page-click-counter-{job['id'].hex[:8]}"
        assert job["repo"] is None, "prepare stores the repo, as before"
        assert job["session_id"] == turn.session_id == decision["session_id"]
        assert job["user_id"] == turn.user_id
        assert (job["mode"], job["kind"], job["state"]) == ("build", "page", "queued")
        # The tool adds the tests-and-validation requirement after the owner-approved task text.
        assert job["task_text"].startswith(_TASK)
        assert "tests and a validation" in job["task_text"]
        # The job runs under its own trace (D5.9), not the turn's.
        assert job["trace_id"].hex != decision["trace_id"]

    async def test_the_ac1_audit_join_finds_the_row(self, turn: _Turn) -> None:
        await turn.call("approve")
        unmatched = await turn.pool.fetchval(
            """
            SELECT count(*) FROM dev_jobs j
             WHERE j.session_id = $1
               AND NOT EXISTS (SELECT 1 FROM tool_approval_decisions d
                                WHERE d.request_id = j.approval_request_id
                                  AND d.session_id = j.session_id
                                  AND d.tool = 'start_dev_job' AND d.decision = 'approve')
            """,
            turn.session_id,
        )
        assert unmatched == 0

    async def test_a_fix_job_stores_its_source_artifact(self, turn: _Turn, store: JobStore) -> None:
        """The source is a page that an earlier job of the same user built (D8.6)."""
        artifact = uuid4()
        built, _ = await turn.call("approve", call_id="call-build")
        (earlier,) = await turn.jobs()
        await _end(store, earlier["id"])
        await turn.pool.execute(
            "UPDATE dev_jobs SET state = 'succeeded', repo = 'r', result_commit = 'c', "
            "result_artifact_id = $2 WHERE id = $1",
            earlier["id"],
            artifact,
        )

        result, card = await turn.call(
            "approve",
            {"task": "Fix the chart.", "mode": "fix", "kind": "page", "artifact_id": str(artifact)},
        )

        assert result.success is True, result.error
        fix = [j for j in await turn.jobs() if j["mode"] == "fix"]
        assert [str(j["source_artifact_id"]) for j in fix] == [str(artifact)]
        # FRE-1828 AC-4: the card names the repo of the page's source, and the job plans it.
        assert card.await_args.kwargs["args"]["repo"] == "r"
        assert [j["planned_repo"] for j in fix] == ["r"]

    @pytest.mark.parametrize("owner", ["nobody", "another_user"])
    async def test_a_fix_without_the_users_source_gets_no_card(
        self, turn: _Turn, store: JobStore, owner: str
    ) -> None:
        artifact = uuid4()
        if owner == "another_user":
            other = _Turn(turn.pool)
            try:
                await other.call("approve")
                (job,) = await other.jobs()
                await _end(store, job["id"])
                await turn.pool.execute(
                    "UPDATE dev_jobs SET state = 'succeeded', repo = 'r', result_commit = 'c', "
                    "result_artifact_id = $2 WHERE id = $1",
                    job["id"],
                    artifact,
                )
                result, card = await turn.call(
                    "approve",
                    {
                        "task": "Fix it.",
                        "mode": "fix",
                        "kind": "page",
                        "artifact_id": str(artifact),
                    },
                )
            finally:
                await other.cleanup()
        else:
            result, card = await turn.call(
                "approve",
                {"task": "Fix it.", "mode": "fix", "kind": "page", "artifact_id": str(artifact)},
            )

        assert _error(result)["code"] == "source_not_found"
        card.assert_not_awaited()
        assert await turn.jobs() == []


class TestRefusedCardsCreateNothing:
    """AC-2. No row, so the supervisor has nothing to start a container for."""

    @pytest.mark.parametrize("answer", ["deny", "timeout", "connection_lost"])
    async def test_a_card_that_is_not_approved_creates_no_row(
        self, turn: _Turn, answer: str
    ) -> None:
        result, _ = await turn.call(answer)

        assert result.success is False
        assert await turn.jobs() == []
        (decision,) = await turn.decisions()
        assert decision["decision"] == answer

    async def test_a_reused_approval_creates_no_second_row(
        self, turn: _Turn, store: JobStore
    ) -> None:
        result, _ = await turn.call("approve")
        (job,) = await turn.jobs()
        await _end(store, job["id"])
        (decision,) = await turn.decisions()
        evidence = ApprovalEvidence(
            request_id=decision["request_id"],
            tool_call_id=decision["tool_call_id"],
            tool="start_dev_job",
            args_hash=decision["args_hash"],
            model_id=decision["model_id"],
        )

        again = await _create(store, turn, evidence, model_id=decision["model_id"])

        assert again == JobRefused("approval_used")
        assert len(await turn.jobs()) == 1

    @pytest.mark.parametrize(
        "field", ["request_id", "tool_call_id", "tool", "args_hash", "session", "decision"]
    )
    async def test_a_missing_or_mismatched_decision_creates_no_row(
        self, turn: _Turn, store: JobStore, field: str
    ) -> None:
        request_id = f"fre1687-test-{uuid4()}"
        await turn.pool.execute(
            """
            INSERT INTO tool_approval_decisions
                (request_id, session_id, tool_call_id, tool, args_hash, decision, trace_id)
            VALUES ($1, $2, 'call-1', 'start_dev_job', 'h', $3, 't')
            """,
            request_id,
            turn.session_id,
            "deny" if field == "decision" else "approve",
        )
        evidence = {
            "request_id": request_id,
            "tool_call_id": "call-1",
            "tool": "start_dev_job",
            "args_hash": "h",
        }
        if field in evidence:
            evidence[field] = "other"
        session = uuid4() if field == "session" else turn.session_id

        refused = await _create(store, turn, ApprovalEvidence(**evidence), session_id=session)

        assert refused == JobRefused("approval_missing")
        assert await turn.jobs() == []
        assert (
            await turn.pool.fetchval("SELECT count(*) FROM dev_jobs WHERE session_id = $1", session)
            == 0
        )

    async def test_a_call_with_no_card_is_refused(self, turn: _Turn) -> None:
        """An allow rule, or any path that skips the card, gets no grant and no job."""
        with (
            patch.object(settings, "dev_agent_supervisor_enabled", True),
            patch(
                "personal_agent.tools.dev_job._running_job_store",
                return_value=JobStore(turn.pool),
            ),
        ):
            with pytest.raises(Exception) as refused:
                await start_dev_job_executor(task=_TASK, mode="build", ctx=turn.ctx())
        assert getattr(refused.value, "code", None) == "approval_required"
        assert await turn.jobs() == []

    async def test_a_model_supplied_approval_is_dropped(self, turn: _Turn) -> None:
        forged = {"request_id": "forged", "tool_call_id": None, "args_hash": "x", "args": {}}
        result, _ = await turn.call("deny", {"task": _TASK, **_BUILD, "approval": forged})
        assert result.success is False
        assert await turn.jobs() == []


# The card and its default come from the broker config, as in production. FRE-1864 made the local
# Qwen4 the default and put it first; FRE-1833 added a fourth and fifth model. A test that names them
# goes stale at each change of the card.
_BROKER = load_broker_config()
_CARD_MODELS = [card.model for card in _BROKER.card_models]
_DEFAULT_MODEL = _BROKER.default_model
_NOT_ON_THE_CARD = "a-model-the-card-did-not-offer"


class TestTheOwnerChoosesTheModel:
    """FRE-1824, AC-16 of ADR-0159 (AC-1 to AC-4 of the ticket).

    The route half of AC-1 is in ``tests/personal_agent/dev_broker/test_route_integration.py``.
    """

    @pytest.mark.parametrize("model", _CARD_MODELS)
    async def test_ac1_the_job_row_and_the_decision_row_name_the_chosen_model(
        self, turn: _Turn, model: str
    ) -> None:
        result, card = await turn.call("approve", model=model)

        assert result.success is True, result.error
        (job,), (decision,) = await turn.jobs(), await turn.decisions()
        assert job["model_id"] == model
        assert decision["model_id"] == model
        # The card offered every model of the config, and named the default.
        offered = card.await_args.kwargs["model_choice"]
        assert [o.id for o in offered.options] == _CARD_MODELS
        assert offered.default == _DEFAULT_MODEL

    async def test_ac2_an_approval_with_no_choice_runs_on_the_default(self, turn: _Turn) -> None:
        result, _ = await turn.call("approve", model=None)

        assert result.success is True, result.error
        (job,), (decision,) = await turn.jobs(), await turn.decisions()
        assert job["model_id"] == _DEFAULT_MODEL
        # The row names the model that the job uses, so the audit join needs no default.
        assert decision["model_id"] == _DEFAULT_MODEL

    @pytest.mark.parametrize("name", ["model", "model_id"])
    async def test_ac3_a_call_with_a_model_argument_gets_no_card_and_no_row(
        self, turn: _Turn, name: str
    ) -> None:
        result, card = await turn.call("approve", {**_BUILD, name: "claude_sonnet"})

        assert _error(result)["code"] == "invalid_arguments"
        card.assert_not_awaited()
        assert await turn.jobs() == []
        assert await turn.decisions() == []

    async def test_ac3_a_model_that_the_card_did_not_offer_creates_no_job(
        self, turn: _Turn
    ) -> None:
        result, _ = await turn.call("approve", model=_NOT_ON_THE_CARD)

        assert result.success is False
        assert await turn.jobs() == []
        (decision,) = await turn.decisions()
        assert (decision["decision"], decision["model_id"]) == ("deny", None)

    @pytest.mark.parametrize(
        ("row_model", "request_model"),
        [
            ("claude_sonnet", "gpt-6.1-sol"),
            ("claude_sonnet", None),
            (None, "claude_sonnet"),
            ("glm-5.3-scaleway", "claude_sonnet"),
        ],
    )
    async def test_ac4_a_forged_decision_whose_model_differs_creates_no_job(
        self, turn: _Turn, store: JobStore, row_model: str | None, request_model: str | None
    ) -> None:
        request_id = f"fre1824-test-{uuid4()}"
        await turn.pool.execute(
            """
            INSERT INTO tool_approval_decisions
                (request_id, session_id, tool_call_id, tool, args_hash, decision, trace_id,
                 model_id)
            VALUES ($1, $2, 'call-1', 'start_dev_job', 'h', 'approve', 't', $3)
            """,
            request_id,
            turn.session_id,
            row_model,
        )
        evidence = ApprovalEvidence(
            request_id=request_id,
            tool_call_id="call-1",
            tool="start_dev_job",
            args_hash="h",
            model_id=request_model,
        )

        refused = await _create(store, turn, evidence, model_id=request_model or "glm-5.3-scaleway")

        assert refused == JobRefused("approval_missing")
        assert await turn.jobs() == []

    async def test_ac4_a_job_model_that_differs_from_the_approved_model_creates_no_job(
        self, turn: _Turn, store: JobStore
    ) -> None:
        """Row and evidence both name Sonnet, but the job asks for Sol. The store refuses."""
        request_id = f"fre1824-test-{uuid4()}"
        await turn.pool.execute(
            """
            INSERT INTO tool_approval_decisions
                (request_id, session_id, tool_call_id, tool, args_hash, decision, trace_id,
                 model_id)
            VALUES ($1, $2, 'call-1', 'start_dev_job', 'h', 'approve', 't', 'claude_sonnet')
            """,
            request_id,
            turn.session_id,
        )
        evidence = ApprovalEvidence(
            request_id=request_id,
            tool_call_id="call-1",
            tool="start_dev_job",
            args_hash="h",
            model_id="claude_sonnet",
        )

        refused = await _create(store, turn, evidence, model_id="gpt-6.1-sol")

        assert refused == JobRefused("approval_missing")
        assert await turn.jobs() == []

    async def test_ac4_the_same_model_in_the_row_and_the_request_creates_the_job(
        self, turn: _Turn, store: JobStore
    ) -> None:
        request_id = f"fre1824-test-{uuid4()}"
        await turn.pool.execute(
            """
            INSERT INTO tool_approval_decisions
                (request_id, session_id, tool_call_id, tool, args_hash, decision, trace_id,
                 model_id)
            VALUES ($1, $2, 'call-1', 'start_dev_job', 'h', 'approve', 't', 'gpt-6.1-sol')
            """,
            request_id,
            turn.session_id,
        )
        evidence = ApprovalEvidence(
            request_id=request_id,
            tool_call_id="call-1",
            tool="start_dev_job",
            args_hash="h",
            model_id="gpt-6.1-sol",
        )

        created = await _create(store, turn, evidence, model_id="gpt-6.1-sol")

        assert isinstance(created, JobCreated)
        assert created.job.model_id == "gpt-6.1-sol"


class TestTheKindOfJob:
    """FRE-1827 AC-3 (ADR-0159 A3.1): ``python`` with ``fix`` is refused with no row."""

    async def test_a_python_build_creates_one_python_job_and_its_card_shows_the_kind(
        self, turn: _Turn
    ) -> None:
        args = {**_BUILD, "kind": "python", "type": "script", "name": "akamai-threat-scan"}
        result, card = await turn.call("approve", args)

        assert result.success is True, result.error
        (job,), (decision,) = await turn.jobs(), await turn.decisions()
        assert job["kind"] == "python"
        assert "uv project" in job["task_text"]
        # The card shows the arguments, so it shows the kind, and the hash binds it.
        shown = dict(card.await_args.kwargs["args"])
        assert shown["kind"] == "python"
        # FRE-1828 AC-1: the python job's repo is named by its type, not by its kind.
        assert shown["repo"] == f"script-akamai-threat-scan-{job['id'].hex[:8]}"
        assert job["planned_repo"] == shown["repo"]
        assert decision["args_hash"] == approval_args_hash(shown)

    async def test_ac3_python_with_fix_gets_no_card_and_no_row(self, turn: _Turn) -> None:
        args = {"task": "Fix it.", "mode": "fix", "kind": "python", "artifact_id": str(uuid4())}
        result, card = await turn.call("approve", args)

        assert _error(result)["code"] == "invalid_arguments"
        card.assert_not_awaited()
        assert await turn.jobs() == []
        assert await turn.decisions() == []

    async def test_a_call_with_no_kind_gets_no_card_and_no_row(self, turn: _Turn) -> None:
        result, card = await turn.call("approve", {"task": _TASK, "mode": "build"})

        assert _error(result)["code"] == "invalid_arguments"
        card.assert_not_awaited()
        assert await turn.jobs() == []

    async def test_the_table_refuses_a_python_fix_that_bypasses_the_tool(self, turn: _Turn) -> None:
        with pytest.raises(asyncpg.CheckViolationError) as refused:
            await turn.pool.execute(
                """
                INSERT INTO dev_jobs (id, user_id, session_id, trace_id, approval_request_id, mode,
                                      kind, task_text, source_artifact_id, model_id, state,
                                      created_at)
                VALUES ($1, $2, $3, $4, $5, 'fix', 'python', 't', $6, 'm', 'failed',
                        clock_timestamp())
                """,
                uuid4(),
                turn.user_id,
                turn.session_id,
                uuid4(),
                f"fre1684-test-{uuid4()}",
                uuid4(),
            )
        assert refused.value.constraint_name == "dev_jobs_python_is_build"

    async def test_the_table_refuses_an_unknown_kind(self, turn: _Turn) -> None:
        with pytest.raises(asyncpg.CheckViolationError):
            await turn.pool.execute(
                """
                INSERT INTO dev_jobs (id, user_id, session_id, trace_id, approval_request_id, mode,
                                      kind, task_text, model_id, state, created_at)
                VALUES ($1, $2, $3, $4, $5, 'build', 'java', 't', 'm', 'failed', clock_timestamp())
                """,
                uuid4(),
                turn.user_id,
                turn.session_id,
                uuid4(),
                f"fre1684-test-{uuid4()}",
            )


class TestTheTurnDoesNotWait:
    """AC-3: no supervisor runs here, so a call that waited for the job would never return."""

    async def test_the_call_returns_within_ten_seconds(self, turn: _Turn) -> None:
        started = time.monotonic()
        result, _ = await turn.call("approve")
        elapsed = time.monotonic() - started

        assert result.success is True, result.error
        assert elapsed < 10.0
        (job,) = await turn.jobs()
        assert job["state"] == "queued" and job["started_at"] is None


class TestRefusalsWithAReason:
    """AC-4."""

    async def test_an_active_job_refuses_the_next_request(
        self, turn: _Turn, admin_pool: asyncpg.Pool
    ) -> None:
        first, _ = await turn.call("approve", call_id="call-1")
        assert first.success is True, first.error

        second, card = await turn.call("approve", call_id="call-2")

        error = _error(second)
        assert error["code"] == "job_active"
        # Refused before the card: the user is not asked to approve a job that cannot start.
        card.assert_not_awaited()
        assert "one job" in error["message"].lower()
        assert len(await turn.jobs()) == 1

    async def test_a_reached_month_cap_refuses(self, turn: _Turn) -> None:
        """A cap of zero is reached by any spend, also by none."""
        with patch(
            "personal_agent.tools.dev_job._broker_config",
            AsyncMock(return_value=_broker_with_zero_cap()),
        ):
            result, card = await turn.call("approve")

        error = _error(result)
        assert error["code"] == "month_cap_reached"
        card.assert_not_awaited()
        assert "cap" in error["message"]
        assert await turn.jobs() == []


class TestRefusalsAfterTheCard:
    """The executor checks again after the card: the slot can fill while the card is open."""

    async def test_a_job_that_starts_while_the_card_is_open_refuses(
        self, turn: _Turn, store: JobStore
    ) -> None:
        other = _Turn(turn.pool)
        try:
            first, _ = await other.call("approve")
            assert first.success is True, first.error
            (decision,) = await other.decisions()
            await turn.pool.execute(
                "INSERT INTO tool_approval_decisions "
                "(request_id, session_id, tool_call_id, tool, args_hash, decision, trace_id) "
                "VALUES ($1, $2, 'call-1', 'start_dev_job', 'h', 'approve', 't')",
                f"fre1687-test-{uuid4()}",
                turn.session_id,
            )
            (mine,) = await turn.decisions()
            refused = await _create(
                store,
                turn,
                ApprovalEvidence(
                    request_id=mine["request_id"],
                    tool_call_id="call-1",
                    tool="start_dev_job",
                    args_hash="h",
                ),
            )
            assert refused == JobRefused("job_active")
            assert await turn.jobs() == []
            assert decision["decision"] == "approve"
        finally:
            await other.cleanup()


class TestTheRefusalTextReachesTheModel:
    async def test_the_model_reads_the_code_and_the_next_action(self, turn: _Turn) -> None:
        result, _ = await turn.call("deny")
        body = json.loads(json.dumps(result.error_detail.model_dump()))  # type: ignore[union-attr]
        assert body["code"] == "denied_by_user"
        assert body["next_action"]


async def _create(
    store: JobStore,
    turn: _Turn,
    evidence: ApprovalEvidence,
    *,
    session_id: UUID | None = None,
    model_id: str = "deepseek-v4.1-flash-scaleway",
) -> JobCreated | JobRefused:
    return await store.create_approved_job(
        job_id=uuid4(),
        user_id=turn.user_id,
        session_id=session_id or turn.session_id,
        trace_id=uuid4(),
        approval=evidence,
        mode="build",
        task_text=_TASK,
        model_id=model_id,
        month=month_start(datetime.now(UTC)),
        month_cap_usd=Decimal("1000000"),
    )


def _broker_with_zero_cap() -> Any:
    from personal_agent.dev_broker.config import load_broker_config

    # model_copy does not validate, so the cap can be zero here (the file refuses zero).
    return load_broker_config().model_copy(update={"month_cap_eur": Decimal("0")})
