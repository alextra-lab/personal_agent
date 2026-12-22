"""FRE-1906: with nothing configured, the service start writes no MCP line.

The MCP client stays (ADR-0156 D6.6), so the start branch that switches it on stays too. Every
statement of the lifespan that touches the MCP adapter must sit under the one check
``settings.mcp_gateway_enabled`` (the stop branch checks the adapter that this check sets), and
that setting must be off by default. Then a start with no
``AGENT_MCP_*`` value logs no ``mcp_*`` event.

The test reads the source of ``personal_agent.service.app``. The lifespan needs the whole
substrate to run, and the test suite must not start it.
"""

from __future__ import annotations

import ast
import inspect

import pytest

import personal_agent.service.app as app_module
from personal_agent.config.settings import AppConfig


def _is_enabled_check(node: ast.If) -> bool:
    """Tell a guard of the MCP branch from any other condition.

    The start guard is ``if settings.mcp_gateway_enabled:``. The stop guard is
    ``if mcp_adapter:``, and the adapter is set only inside the start guard.
    """
    test = node.test
    if isinstance(test, ast.Name):
        return test.id == "mcp_adapter"
    return (
        isinstance(test, ast.Attribute)
        and test.attr == "mcp_gateway_enabled"
        and isinstance(test.value, ast.Name)
        and test.value.id == "settings"
    )


def _mentions_mcp(node: ast.AST) -> bool:
    """Tell whether a statement logs an ``mcp_*`` event or uses the MCP adapter."""
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            if child.value.startswith("mcp_"):
                return True
        if isinstance(child, ast.Name) and child.id in {"mcp_adapter", "MCPGatewayAdapter"}:
            return True
    return False


def _unguarded_mcp_statements(body: list[ast.stmt]) -> list[int]:
    """Return the line of each statement that mentions MCP outside the enabled check."""
    lines: list[int] = []
    for stmt in body:
        if isinstance(stmt, ast.If) and _is_enabled_check(stmt):
            continue
        if isinstance(stmt, ast.Global):
            continue  # the module-level name, not a call
        if isinstance(stmt, ast.If | ast.Try | ast.With | ast.AsyncWith | ast.For):
            # Look inside compound statements, one level at a time.
            inner: list[ast.stmt] = list(stmt.body) + list(getattr(stmt, "orelse", []))
            if isinstance(stmt, ast.Try):
                inner += list(stmt.finalbody)
                for handler in stmt.handlers:
                    inner += list(handler.body)
            lines += _unguarded_mcp_statements(inner)
            continue
        if _mentions_mcp(stmt):
            lines.append(stmt.lineno)
    return lines


def test_mcp_is_off_by_default() -> None:
    """Nothing configured means the client is off."""
    assert AppConfig.model_fields["mcp_gateway_enabled"].default is False


def test_lifespan_touches_mcp_only_under_the_enabled_check() -> None:
    """The only MCP statements of the lifespan are inside ``if settings.mcp_gateway_enabled``."""
    tree = ast.parse(inspect.getsource(app_module))
    lifespans = [
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan"
    ]
    assert len(lifespans) == 1, "expected one lifespan function in service/app.py"

    guarded = [n for n in ast.walk(lifespans[0]) if isinstance(n, ast.If) and _is_enabled_check(n)]
    assert guarded, "the start branch for the MCP client is gone: the client cannot be switched on"
    assert _unguarded_mcp_statements(lifespans[0].body) == []


@pytest.mark.parametrize("event", ["mcp_gateway_initializing", "mcp_gateway_init_failed"])
def test_the_start_events_exist_only_under_the_check(event: str) -> None:
    """Both start events of the client are written inside the enabled check."""
    source = inspect.getsource(app_module)
    assert source.count(f'"{event}"') == 1
