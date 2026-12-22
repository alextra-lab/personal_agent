"""FRE-1037: the reflection call routes through the factory with the resolved captains_log key.

The now-deleted local-only dispatch class (no auth headers) could not honor
captains_log's configured model when it resolved to a cloud deployment
(claude_sonnet). The call constructs its client via get_llm_client_for_key using the
already-resolved captains_log role key, and labels the call role=ModelRole.CAPTAINS_LOG
rather than the old role=ModelRole.PRIMARY mislabel. Since FRE-1938 this is the only call
path (DSPy and the manual fallback beneath it are gone).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from personal_agent.captains_log import reflection
from personal_agent.config import load_model_config
from personal_agent.llm_client.types import ModelRole
from tests._helpers.reflection_call import RATIONALE, reflection_response


@pytest.mark.asyncio
async def test_reflection_routes_via_factory_with_captains_log_role() -> None:
    """The call resolves the captains_log role key and labels the call with that role."""
    with (
        patch(
            "personal_agent.captains_log.reflection._fetch_trace_events",
            AsyncMock(return_value=[]),
        ),
        patch(
            "personal_agent.config.resolve_role_model_key",
            return_value="claude_sonnet",
        ) as mock_resolve,
        patch("personal_agent.captains_log.reflection.get_llm_client_for_key") as mock_get_client,
    ):
        mock_get_client.return_value.respond = AsyncMock(return_value=reflection_response())

        entry = await reflection.generate_reflection_entry(
            user_message="hi",
            trace_id="trace-test",
            steps_count=1,
            final_state="COMPLETED",
            reply_length=5,
        )

        mock_resolve.assert_any_call("captains_log")
        # FRE-1911: the call site also passes the binding's mode (whatever the binding declares).
        mock_get_client.assert_called_once_with(
            "claude_sonnet",
            budget_role="captains_log",
            mode=load_model_config().roles["captains_log"].mode,
        )
        _, respond_kwargs = mock_get_client.return_value.respond.call_args
        assert respond_kwargs["role"] is ModelRole.CAPTAINS_LOG
        assert entry.rationale == RATIONALE
