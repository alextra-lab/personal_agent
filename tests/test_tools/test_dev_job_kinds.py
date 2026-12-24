# ruff: noqa: D101, D102, D103
"""The tool offers ``rust`` and ``go`` (FRE-1963, FRE-1966, FRE-1968, ADR-0159 Amendment 2, B1 and B8).

Stage 1 put ``rust`` and ``go`` into the code and the schema. Stage 4 made ``rust`` live and stage 6
made ``go`` live: the tool text and the enum offer both, and a call that names one passes the checks
before the card. No database is reached.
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
class TestGoIsOffered:
    async def test_a_go_build_passes_before_the_card(self, created: MagicMock) -> None:
        await start_dev_job_pre_card_check({**_ARGS, "kind": "go"}, _ctx())

    async def test_a_go_fix_is_refused_before_the_card(self, created: MagicMock) -> None:
        args = {**_ARGS, "kind": "go", "mode": "fix", "artifact_id": str(uuid4())}
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check(args, _ctx())
        assert refused.value.code == "invalid_arguments"
        assert "kind 'go' takes mode 'build' only" in refused.value.detail.message
        created.assert_not_called()

    async def test_the_executor_creates_the_row_with_the_kind_and_the_go_requirements(
        self, created: MagicMock
    ) -> None:
        args = {**_ARGS, "kind": "go"}
        created.return_value = MagicMock()
        try:
            await start_dev_job_executor(**args, ctx=_ctx(), approval=_grant(args))
        except Exception:  # noqa: BLE001 — what the fake store returns after the call is not under test
            pass
        assert created.await_args.kwargs["kind"] == "go"
        text = created.await_args.kwargs["task_text"]
        assert text.startswith(_ARGS["task"])
        assert "Go module" in text and "go.sum" in text and "go vet" in text
        assert "arm64" in text and "cgo" in text
        assert "cargo" not in text.lower() and "uv" not in text

    async def test_the_enum_and_the_texts_offer_go(self) -> None:
        kind = next(p for p in start_dev_job_tool.parameters if p.name == "kind")
        assert "'go'" in kind.description
        assert "'go'" in start_dev_job_tool.description
        assert "go" in kind.json_schema["enum"]

    async def test_the_tool_text_says_that_go_is_built_only_with_this_tool(self) -> None:
        text = start_dev_job_tool.description
        assert "Rust and Go are built only with this tool" in text
        assert "no other tool has cargo or go" in text

    async def test_no_refusal_says_that_go_is_not_available(self, created: MagicMock) -> None:
        args = {**_ARGS, "kind": "other"}
        with pytest.raises(DevJobError) as refused:
            await start_dev_job_pre_card_check(args, _ctx())
        text = refused.value.detail.message + refused.value.detail.next_action
        assert "not available yet" not in text
        assert "'go'" in text and "'rust'" in text


@pytest.mark.asyncio
class TestRustIsOffered:
    async def test_a_rust_build_passes_before_the_card(self, created: MagicMock) -> None:
        await start_dev_job_pre_card_check(dict(_ARGS), _ctx())

    async def test_no_refusal_says_that_rust_is_not_available(self, created: MagicMock) -> None:
        for mode, kind in (("fix", "rust"), ("build", "other")):
            args = {**_ARGS, "mode": mode, "kind": kind, "artifact_id": str(uuid4())}
            with pytest.raises(DevJobError) as refused:
                await start_dev_job_pre_card_check(args, _ctx())
            text = refused.value.detail.message + refused.value.detail.next_action
            assert "rust is not available" not in text.lower()
            assert "kind 'rust' is not available" not in text

    async def test_the_enum_and_the_texts_offer_rust_and_go(self) -> None:
        kind = next(p for p in start_dev_job_tool.parameters if p.name == "kind")
        assert kind.json_schema == {"type": "string", "enum": ["page", "python", "rust", "go"]}
        assert "'rust'" in kind.description and "'go'" in kind.description
        assert "cargo" in start_dev_job_tool.description

    async def test_kind_is_a_required_parameter_so_a_strict_call_always_sets_it(self) -> None:
        kind = next(p for p in start_dev_job_tool.parameters if p.name == "kind")
        assert kind.required is True
