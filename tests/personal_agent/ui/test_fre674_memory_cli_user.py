"""FRE-674: the memory commands that return content need ``--user`` and read as that user."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from personal_agent.memory.models import MemoryQueryResult
from personal_agent.ui import memory_cli

runner = CliRunner()


@pytest.mark.parametrize(
    "args",
    [["search", "anything"], ["entities"], ["sessions"]],
)
def test_the_command_without_user_is_refused(args: list[str]) -> None:
    """No ``--user``: the command exits with a usage error and reads nothing."""
    with patch.object(memory_cli, "_get_memory_service", new=AsyncMock()) as get_service:
        result = runner.invoke(memory_cli.memory_app, args)
    assert result.exit_code == 2
    get_service.assert_not_called()


def test_the_commands_pass_the_user_to_every_read() -> None:
    """Each command reads with the user id and ``authenticated=True``, so the filter applies."""
    user = uuid4()
    svc = MagicMock()
    svc.query_memory = AsyncMock(
        return_value=MemoryQueryResult(conversations=[], entities=[], relevance_scores={})
    )
    svc.query_memory_broad = AsyncMock(return_value={"entities": [], "sessions": []})
    svc.disconnect = AsyncMock()
    seen: list[dict[str, Any]] = []
    for args in (["search", "anything"], ["entities"], ["sessions"]):
        with patch.object(memory_cli, "_get_memory_service", new=AsyncMock(return_value=svc)):
            result = runner.invoke(memory_cli.memory_app, [*args, "--user", str(user), "--json"])
        assert result.exit_code == 0, result.output
    seen.append(svc.query_memory.await_args.kwargs)
    seen.extend(call.kwargs for call in svc.query_memory_broad.await_args_list)
    assert len(seen) == 3
    assert all(k["user_id"] == user and k["authenticated"] is True for k in seen)
