"""Tests for ToolExecutionLayer."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from opentelemetry.trace import StatusCode

from personal_agent.brainstem.mode_manager import ModeManager
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.models import Mode
from personal_agent.telemetry import TraceContext
from personal_agent.tools.executor import ToolExecutionLayer
from personal_agent.tools.registry import ToolRegistry
from personal_agent.tools.types import ToolDefinition, ToolParameter, ToolResult
from tests._helpers.permissions import use_rules


@pytest.fixture
def trace_ctx() -> TraceContext:
    """Fixture for trace context."""
    return TraceContext.new_trace()


@pytest.fixture
def governance_config():
    """Fixture for governance config."""
    return load_governance_config()


@pytest.fixture
def mode_manager(governance_config) -> ModeManager:
    """Fixture for mode manager."""
    return ModeManager(governance_config=governance_config)


@pytest.fixture
def registry() -> ToolRegistry:
    """Fixture for tool registry with test tool."""
    reg = ToolRegistry()

    def test_executor(path: str) -> dict:
        return {"success": True, "content": "test content"}

    tool_def = ToolDefinition(
        name="test_tool",
        description="Test tool",
        category="read_only",
        parameters=[ToolParameter(name="path", type="string", description="Path", required=True)],
        risk_level="low",
        allowed_modes=["NORMAL", "ALERT"],
    )

    reg.register(tool_def, test_executor)
    return reg


@pytest.fixture(autouse=True)
def _allow_probe_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake tools of this module run without a card (FRE-1574: no rule would ask)."""
    use_rules(
        monkeypatch,
        allow=[
            "test_tool",
            "failing_tool",
            "failing_tool_2",
            "terminal_tool",
            "restricted_file_tool",
            "fre_1358_probe_disabled",
            "mcp_fre_1358_probe_mcp",
        ],
    )


@pytest.fixture
def execution_layer(registry, governance_config, mode_manager) -> ToolExecutionLayer:
    """Fixture for tool execution layer."""
    return ToolExecutionLayer(
        registry=registry, governance_config=governance_config, mode_manager=mode_manager
    )


@pytest.mark.asyncio
async def test_execute_tool_success(execution_layer, trace_ctx) -> None:
    """Test successful tool execution."""
    result = await execution_layer.execute_tool("test_tool", {"path": "/test/path"}, trace_ctx)

    assert isinstance(result, ToolResult)
    assert result.success is True
    assert result.tool_name == "test_tool"
    assert result.output == {"success": True, "content": "test content"}
    assert result.error is None
    assert result.latency_ms >= 0


@pytest.mark.asyncio
async def test_execute_nonexistent_tool(execution_layer, trace_ctx) -> None:
    """Test executing nonexistent tool returns error result."""
    result = await execution_layer.execute_tool("nonexistent_tool", {}, trace_ctx)

    assert result.success is False
    assert result.tool_name == "nonexistent_tool"
    assert "not found" in result.error.lower()
    assert result.output == {}


@pytest.mark.asyncio
async def test_execute_tool_mode_blocked(execution_layer, mode_manager, trace_ctx) -> None:
    """Test tool execution blocked by mode."""
    # Switch to DEGRADED mode first (valid transition), then to LOCKDOWN
    # test_tool only allowed in NORMAL, ALERT
    mode_manager.transition_to(Mode.DEGRADED, "Test transition", {"cpu": 90.0})
    mode_manager.transition_to(Mode.LOCKDOWN, "Test", {})

    result = await execution_layer.execute_tool("test_tool", {"path": "/test/path"}, trace_ctx)

    assert result.success is False
    assert "permission denied" in result.error.lower()
    assert "LOCKDOWN" in result.error


@pytest.mark.asyncio
async def test_execute_tool_executor_exception(execution_layer, trace_ctx) -> None:
    """Test tool execution handles executor exceptions."""

    # Register a tool that raises an exception
    def failing_executor() -> dict:
        raise ValueError("Test error")

    failing_tool = ToolDefinition(
        name="failing_tool",
        description="Failing tool",
        category="read_only",
        parameters=[],
        risk_level="low",
        allowed_modes=["NORMAL"],
    )

    execution_layer.registry.register(failing_tool, failing_executor)

    result = await execution_layer.execute_tool("failing_tool", {}, trace_ctx)

    assert result.success is False
    assert result.error is not None
    assert "test error" in result.error.lower()
    assert result.latency_ms >= 0


@pytest.mark.asyncio
async def test_execute_tool_marks_span_error_status_on_executor_exception(
    execution_layer, trace_ctx
) -> None:
    """ADR-0129 D3 / FRE-1067: a failed tool call's span records the exception
    and gets ERROR status — the dispatcher catches the exception and returns
    a ToolResult rather than re-raising, so the span's failure marking must
    happen explicitly inside the except block, not rely on start_as_current_span's
    own automatic exception handling (which only fires when an exception
    actually propagates out of the `with` block).
    """

    def failing_executor() -> dict:
        raise ValueError("boom")

    failing_tool = ToolDefinition(
        name="failing_tool_2",
        description="Failing tool",
        category="read_only",
        parameters=[],
        risk_level="low",
        allowed_modes=["NORMAL"],
    )
    execution_layer.registry.register(failing_tool, failing_executor)

    mock_span = MagicMock()
    mock_span.get_span_context.return_value.span_id = 0xABCDEF
    mock_cm = MagicMock()
    mock_cm.__enter__ = MagicMock(return_value=mock_span)
    mock_cm.__exit__ = MagicMock(return_value=False)

    with patch("personal_agent.tools.executor.tool_call_span", return_value=mock_cm):
        result = await execution_layer.execute_tool("failing_tool_2", {}, trace_ctx)

    assert result.success is False
    mock_span.record_exception.assert_called_once()
    (recorded_exc,) = mock_span.record_exception.call_args.args
    assert isinstance(recorded_exc, ValueError)
    mock_span.set_status.assert_called_once()
    (status_arg,) = mock_span.set_status.call_args.args
    assert status_arg.status_code == StatusCode.ERROR


# FRE-552: assert error-path session_id threading by patching the module
# logger. capture_logs() is unreliable under the shared suite because
# structlog caches the (pre-materialized) executor logger.
def _capturing_log() -> tuple[MagicMock, list[tuple[str, dict]]]:
    """Return a mock module logger and the list its warning/error calls land in."""
    calls: list[tuple[str, dict]] = []

    def _capture(event: str, **kw: object) -> None:
        calls.append((event, kw))

    mock_log = MagicMock()
    mock_log.warning = MagicMock(side_effect=_capture)
    mock_log.error = MagicMock(side_effect=_capture)
    return mock_log, calls


@pytest.mark.asyncio
async def test_execute_tool_failure_logs_session_id(execution_layer, trace_ctx) -> None:
    """FRE-552: tool_call_failed carries the session_id passed to execute_tool."""

    def failing_executor() -> dict:
        raise ValueError("boom")

    failing_tool = ToolDefinition(
        name="failing_tool",
        description="Failing tool",
        category="read_only",
        parameters=[],
        risk_level="low",
        allowed_modes=["NORMAL"],
    )
    execution_layer.registry.register(failing_tool, failing_executor)

    mock_log, calls = _capturing_log()
    with patch("personal_agent.tools.executor.log", mock_log):
        await execution_layer.execute_tool("failing_tool", {}, trace_ctx, session_id="sess-552")

    failed = [kw for event, kw in calls if event == "tool_call_failed"]
    assert failed, "expected a tool_call_failed event"
    assert failed[0]["session_id"] == "sess-552"


@pytest.mark.asyncio
async def test_execute_nonexistent_tool_logs_session_id(execution_layer, trace_ctx) -> None:
    """FRE-552: tool_call_failed (not-found) carries the session_id."""
    mock_log, calls = _capturing_log()
    with patch("personal_agent.tools.executor.log", mock_log):
        await execution_layer.execute_tool("nonexistent_tool", {}, trace_ctx, session_id="sess-552")

    failed = [kw for event, kw in calls if event == "tool_call_failed"]
    assert failed, "expected a tool_call_failed event"
    assert failed[0]["session_id"] == "sess-552"


@pytest.mark.asyncio
async def test_execute_tool_terminal_failure_sets_metadata(execution_layer, trace_ctx) -> None:
    """TerminalToolError is preserved as ToolResult.metadata for short-circuit (FRE-402)."""
    from typing import Literal

    from personal_agent.tools.contract import TerminalToolError, error_codes

    class _TerminalError(TerminalToolError[Literal["generation_timeout"]]):
        """A typed terminal failure, as a tool declares one (ADR-0156 D6.1)."""

    def terminal_executor() -> dict:
        raise _TerminalError(
            "generation_timeout",
            "sub-agent timed out",
            reason="The artifact generator timed out.",
            next_step="Try a simpler artifact, or switch to Cloud.",
        )

    terminal_tool = ToolDefinition(
        name="terminal_tool",
        description="Terminal-failing tool",
        category="read_only",
        parameters=[],
        risk_level="low",
        allowed_modes=["NORMAL"],
        error_codes=error_codes(_TerminalError),
    )
    execution_layer.registry.register(terminal_tool, terminal_executor)

    result = await execution_layer.execute_tool("terminal_tool", {}, trace_ctx)

    assert result.success is False
    assert result.error_detail is not None
    assert result.error_detail.code == "generation_timeout"
    assert result.error_detail.retryable is False
    assert result.metadata.get("terminal") is True
    assert result.metadata.get("terminal_reason") == "The artifact generator timed out."
    assert (
        result.metadata.get("terminal_next_step") == "Try a simpler artifact, or switch to Cloud."
    )


@pytest.mark.asyncio
async def test_execute_tool_with_path_validation(
    execution_layer, governance_config, trace_ctx
) -> None:
    """Test path validation for file tools."""

    # Create a test file tool with path restrictions
    def file_executor(path: str) -> dict:
        return {"success": True, "content": "file content"}

    file_tool = ToolDefinition(
        name="restricted_file_tool",
        description="File tool with restrictions",
        category="read_only",
        parameters=[ToolParameter(name="path", type="string", description="Path", required=True)],
        risk_level="low",
        allowed_modes=["NORMAL"],
    )

    execution_layer.registry.register(file_tool, file_executor)

    # Add tool policy with path restrictions
    from personal_agent.governance.models import ToolPolicy

    tool_policy = ToolPolicy(
        allowed_in_modes=["NORMAL"],
        forbidden_paths=["/System/**", "/Library/**"],
        allowed_paths=["$HOME/**"],
    )
    governance_config.tools["restricted_file_tool"] = tool_policy

    # Test forbidden path
    result = await execution_layer.execute_tool(
        "restricted_file_tool", {"path": "/System/Library"}, trace_ctx
    )
    assert result.success is False
    assert "forbidden" in result.error.lower()

    # Test allowed path (using home directory)
    home_path = str(Path.home() / "test_file.txt")
    result = await execution_layer.execute_tool(
        "restricted_file_tool", {"path": home_path}, trace_ctx
    )
    assert result.success is True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(Mode))
async def test_check_permissions_empty_allowed_in_modes_denies_every_mode(
    mode, governance_config, trace_ctx
) -> None:
    """FRE-1358 AC-1: a policy with allowed_in_modes=[] permits no mode.

    Before the fix, the mode check read tool_def.allowed_modes and ignored
    the policy's allowed_in_modes entirely, so this passed in NORMAL and
    DEGRADED (tool_def.allowed_modes below) despite the policy naming no
    mode at all.
    """
    from personal_agent.governance.models import ToolPolicy
    from personal_agent.tools.executor import _check_permissions
    from personal_agent.tools.types import ToolDefinition, ToolParameter

    tool_def = ToolDefinition(
        name="fre_1358_probe_disabled",
        description="Probe tool disabled in every mode",
        category="read_only",
        parameters=[],
        risk_level="low",
        allowed_modes=["NORMAL", "DEGRADED"],
    )
    governance_config.tools["fre_1358_probe_disabled"] = ToolPolicy(
        allowed_in_modes=[],
    )

    result = await _check_permissions(
        tool_name="fre_1358_probe_disabled",
        tool_def=tool_def,
        arguments={},
        current_mode=mode,
        governance_config=governance_config,
        transport=None,
        trace_ctx=trace_ctx,
    )

    assert result.allowed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(Mode))
async def test_check_permissions_mcp_tool_uses_policy_not_hardcoded_default(
    mode, governance_config, trace_ctx
) -> None:
    """FRE-1358 AC-2: an MCP tool's enforced modes equal its policy's allowed_in_modes,
    not the hardcoded ["NORMAL", "DEGRADED"] set at MCP conversion time.
    """
    from personal_agent.governance.models import ToolPolicy
    from personal_agent.mcp.types import mcp_tool_to_definition
    from personal_agent.tools.executor import _check_permissions

    tool_def = mcp_tool_to_definition({"name": "fre_1358_probe_mcp", "description": "Probe"})
    assert tool_def.allowed_modes == ["NORMAL", "DEGRADED"]  # the hardcoded default

    governance_config.tools["mcp_fre_1358_probe_mcp"] = ToolPolicy(
        allowed_in_modes=["ALERT"],
    )

    result = await _check_permissions(
        tool_name="mcp_fre_1358_probe_mcp",
        tool_def=tool_def,
        arguments={},
        current_mode=mode,
        governance_config=governance_config,
        transport=None,
        trace_ctx=trace_ctx,
    )

    assert result.allowed is (mode == Mode.ALERT)


@pytest.mark.asyncio
async def test_approval_ui_disabled_denies_an_ask(governance_config, monkeypatch) -> None:
    """ADR-0063 Amendment B row A3 (FRE-1574): with the UI off, an ask is denied, not run."""
    from unittest.mock import MagicMock, patch

    from personal_agent.governance.models import Mode
    from personal_agent.tools.executor import _check_permissions
    from personal_agent.tools.types import ToolDefinition, ToolParameter
    from tests._helpers.trace import make_test_ctx

    use_rules(monkeypatch)  # no rule: the call asks
    tool_def = ToolDefinition(
        name="bash",
        description="Bash execution",
        category="shell_execution",
        parameters=[
            ToolParameter(name="command", type="string", description="Command", required=True)
        ],
        risk_level="high",
        allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    )

    mock_settings = MagicMock()
    mock_settings.approval_ui_enabled = False

    with patch("personal_agent.tools.executor.settings", mock_settings):
        with patch("personal_agent.tools.executor.log") as mock_log:
            result = await _check_permissions(
                tool_name="bash",
                tool_def=tool_def,
                arguments={"command": "ls"},
                current_mode=Mode.NORMAL,
                governance_config=governance_config,
                transport=None,
                trace_ctx=make_test_ctx("approval_ui_disabled"),
            )

    assert result.allowed is False
    assert result.reason == "approval_ui_disabled"
    mock_log.warning.assert_called_once()
    call_args = mock_log.warning.call_args
    assert call_args.args[0] == "approval_ui_disabled_denied"
    assert call_args.kwargs["tool_name"] == "bash"
    assert call_args.kwargs["refused_subject"] == "ls"
    assert "refused" not in call_args.kwargs
    assert "trace_id" in call_args.kwargs
    assert result.error is not None
    assert result.error.code == "approval_unavailable"
    assert "`ls`" in result.error.message
    assert "connection_lost" not in result.error.message


def test_get_default_registry() -> None:
    """Test get_default_registry returns registry with always-present tools.

    Legacy curated tools were deleted in FRE-265 (ADR-0063 PIVOT-6).
    """
    from personal_agent.tools import get_default_registry

    registry = get_default_registry()

    # Always-present tools
    assert "search_memory" in registry.list_tool_names()
    assert "web_search" in registry.list_tool_names()
    # Legacy tools deleted (FRE-265)
    assert "read_file" not in registry.list_tool_names()
    assert "system_metrics_snapshot" not in registry.list_tool_names()


def test_register_mvp_tools() -> None:
    """Test register_mvp_tools registers always-present tools.

    Legacy curated tools deleted in FRE-265 (ADR-0063 PIVOT-6).
    """
    from personal_agent.tools import register_mvp_tools
    from personal_agent.tools.registry import ToolRegistry

    registry = ToolRegistry()
    register_mvp_tools(registry)

    # Always-present tools
    assert "search_memory" in registry.list_tool_names()
    assert "web_search" in registry.list_tool_names()
    # Legacy tools absent by default (FRE-263)
    assert "read_file" not in registry.list_tool_names()
    assert "system_metrics_snapshot" not in registry.list_tool_names()


# ── Layer refusals, by code (FRE-1575, ADR-0156 AC-1) ─────────────────────────


@pytest.mark.parametrize(
    ("arguments", "code", "retryable"),
    [
        ({"path": 42}, "invalid_arguments", True),
        ({"path": "/tmp/System/x"}, "path_refused", False),
        ({"path": "/etc/passwd"}, "path_refused", False),
        ({"path": "/tmp/f.txt", "max_size_mb": 50}, "invalid_arguments", True),
    ],
    ids=["non_string_path", "forbidden_path", "outside_allowed_paths", "max_size_over_limit"],
)
def test_validate_tool_arguments_refusals_carry_their_code(
    arguments, code, retryable, governance_config, monkeypatch
) -> None:
    """Each argument refusal returns a failure with its own dispatch code."""
    from personal_agent.governance.models import ToolPolicy
    from personal_agent.tools.executor import _validate_tool_arguments

    monkeypatch.setitem(
        governance_config.tools,
        "fre_1575_probe_file",
        ToolPolicy(
            allowed_in_modes=["NORMAL"],
            forbidden_paths=["/tmp/System/**"],
            allowed_paths=["/tmp/**"],
            max_file_size_mb=10,
        ),
    )

    result = _validate_tool_arguments("fre_1575_probe_file", arguments, governance_config)

    assert result.allowed is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


@pytest.mark.asyncio
async def test_check_permissions_forbidden_in_modes_is_mode_refused(
    governance_config, trace_ctx, monkeypatch
) -> None:
    """A mode named in the policy's forbidden_in_modes refuses with ``mode_refused``."""
    from personal_agent.governance.models import ToolPolicy
    from personal_agent.tools.executor import _check_permissions

    tool_def = ToolDefinition(
        name="fre_1575_probe_forbidden",
        description="Probe tool forbidden in NORMAL",
        category="read_only",
        parameters=[],
        risk_level="low",
        allowed_modes=["NORMAL"],
    )
    monkeypatch.setitem(
        governance_config.tools,
        "fre_1575_probe_forbidden",
        ToolPolicy(
            allowed_in_modes=["NORMAL"],
            forbidden_in_modes=["NORMAL"],
        ),
    )

    result = await _check_permissions(
        tool_name="fre_1575_probe_forbidden",
        tool_def=tool_def,
        arguments={},
        current_mode=Mode.NORMAL,
        governance_config=governance_config,
        transport=None,
        trace_ctx=trace_ctx,
    )

    assert result.allowed is False
    assert result.error is not None
    assert result.error.code == "mode_refused"
    assert "forbidden in NORMAL" in result.error.message


@pytest.mark.asyncio
async def test_schema_failure_event_names_its_messages_schema_errors(
    execution_layer, trace_ctx
) -> None:
    """FRE-1896: ``errors`` is an integer in the log index, so the messages go in ``schema_errors``."""
    mock_log, calls = _capturing_log()
    with patch("personal_agent.tools.executor.log", mock_log):
        await execution_layer.execute_tool("test_tool", {"path": 42}, trace_ctx)

    events = [kw for event, kw in calls if event == "tool_schema_validation_failed"]
    assert len(events) == 1
    assert isinstance(events[0]["schema_errors"], list)
    assert events[0]["schema_errors"]
    assert "errors" not in events[0]


@pytest.mark.asyncio
async def test_execute_tool_schema_violation_is_invalid_arguments(
    execution_layer, trace_ctx
) -> None:
    """Arguments that fail the tool's schema return ``invalid_arguments`` and never run."""
    result = await execution_layer.execute_tool("test_tool", {"path": 42}, trace_ctx)

    assert result.success is False
    assert result.error_detail is not None
    assert result.error_detail.code == "invalid_arguments"
    assert result.error_detail.retryable is True
    assert "Invalid arguments for test_tool" in result.error_detail.message
