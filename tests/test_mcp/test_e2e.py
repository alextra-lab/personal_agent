"""End-to-end test of the MCP client adapter: a failed client start leaves the built-in tools in place."""

from unittest.mock import patch

import pytest


@pytest.mark.asyncio
async def test_graceful_degradation_no_docker() -> None:
    """Test system works when Docker unavailable."""
    from personal_agent.mcp.gateway import MCPGatewayAdapter
    from personal_agent.tools import get_default_registry

    registry = get_default_registry()  # Built-in tools
    adapter = MCPGatewayAdapter(registry)

    # Mock client that fails
    with patch("personal_agent.mcp.gateway.MCPClientWrapper") as mock_client:
        mock_client.return_value.__aenter__.side_effect = Exception("Docker not available")

        with patch.object(adapter, "enabled", True):
            # Should not raise
            await adapter.initialize()

            # Built-in tools still work
            tools = registry.list_tools()
            assert len(tools) > 0
            assert any(t.name == "search_memory" for t in tools)
