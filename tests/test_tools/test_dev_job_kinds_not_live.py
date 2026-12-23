# ruff: noqa: D101, D102, D103
"""The tool refuses a kind whose stage is not live (FRE-1963, ADR-0159 Amendment 2, B1 and B8).

Stage 1 puts ``rust`` and ``go`` into the code and the schema. The tool does not offer them yet:
its text and its enum stay as they are, and a call that names one gets a clear refusal before
the card. No database is reached.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.config import settings
from personal_agent.dev_agent.github_app import repo_name
from personal_agent.telemetry import TraceContext
from personal_agent.tools.dev_job import (
    DevJobError,
    start_dev_job_executor,
    start_dev_job_pre_card_check,
    start_dev_job_tool,
)
from personal_agent.tools.executor import ApprovalGrant, approval_args_hash

_ARGS: dict[str, Any] = {
    "task": "Build a small command-line program.",
    "mode": "build",
    "kind": "rust",
    "type": "script",
    "name": "word-count",
}


def _ctx() -> TraceContext:
    return TraceContext.new_trace(user_id=uuid4(), session_id=str(uuid4()))


def _grant(args: dict[str, Any]) -> ApprovalGrant:
    job = uuid4()
    shown = {**args, "job_id": str(job), "repo": repo_name(args["type"], args["name"], job)}
    return ApprovalGrant(
        request_id="r1", tool_call_id="c1", args_hash=approval_args_hash(shown), args=shown
    )


@pytest.fixture
def created() -> Iterator[MagicMock]:
    store = MagicMock()
    store.create_approved_job = AsyncMock()
    store.refusal_before_card = AsyncMock(return_value=None)
    with (
        patch.object(settings, "dev_agent_supervisor_enabled", True),
        patch("personal_agent.tools.dev_job._running_job_store", return_value=store),
    ):
        yield store.create_approved_job


@pytest.mark.asyncio
class TestAKindWhoseStageIsNotLive:
    @pytest.mark.parametrize("kind", ["rust", "go"])
    async def test_the_pre_card_check_says_that_it_is_not_available_yet(
        self, created: MagicMock, kind: str
    ) -> None:
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check({**_ARGS, "kind": kind}, _ctx())
        assert refused.value.code == "invalid_arguments"
        message = refused.value.detail.message
        assert f"kind '{kind}' is not available yet" in message
        assert (
            "page" in refused.value.detail.next_action
            and "python" in refused.value.detail.next_action
        )
        created.assert_not_called()

    @pytest.mark.parametrize("kind", ["rust", "go"])
    async def test_the_executor_refuses_it_with_no_row(self, created: MagicMock, kind: str) -> None:
        args = {**_ARGS, "kind": kind}
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_executor(**args, ctx=_ctx(), approval=_grant(args))
        assert refused.value.code == "invalid_arguments"
        assert "not available yet" in refused.value.detail.message
        created.assert_not_called()

    async def test_the_tool_text_and_the_enum_do_not_name_the_new_kinds(self) -> None:
        kind = next(p for p in start_dev_job_tool.parameters if p.name == "kind")
        assert kind.json_schema == {"type": "string", "enum": ["page", "python"]}
        assert "rust" not in start_dev_job_tool.description.lower()
        assert "'go'" not in start_dev_job_tool.description
        assert "rust" not in kind.description.lower()
