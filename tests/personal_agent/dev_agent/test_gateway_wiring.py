# ruff: noqa: D101, D102
"""The gateway wiring of the job supervisor (FRE-1684, FRE-1685)."""

from __future__ import annotations

import asyncio
import base64
from uuid import uuid4

import pytest

from personal_agent.config.settings import AppConfig
from personal_agent.delegation.adapters.opencode import OpenCodeAdapter
from personal_agent.dev_agent import gateway
from personal_agent.dev_agent.jobs import DevJob, JobState

pytestmark = pytest.mark.asyncio


def _job() -> DevJob:
    return DevJob(
        id=uuid4(),
        user_id=uuid4(),
        session_id=uuid4(),
        trace_id=uuid4(),
        approval_request_id="a",
        mode="build",
        task_text="t",
        source_artifact_id=None,
        model_id="deepseek-v4.1-flash-scaleway",
        state=JobState.QUEUED,
        lease_epoch=1,
        started_at=None,
        result_commit=None,
        result_artifact_id=None,
    )


class TestWiring:
    async def test_the_supervisor_is_off_by_default(self) -> None:
        assert AppConfig.model_fields["dev_agent_supervisor_enabled"].default is False

    async def test_no_control_secret_starts_no_supervisor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(gateway.settings, "dev_broker_control_secret", None)
        assert await gateway.start_supervisor() is None

    async def test_no_github_app_starts_no_supervisor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(gateway.settings, "dev_broker_control_secret", "s3cret")
        monkeypatch.setattr(gateway.settings, "dev_agent_github_app_private_key_b64", None)
        assert await gateway.start_supervisor() is None

    async def test_github_config_decodes_the_base64_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pem = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"
        monkeypatch.setattr(gateway.settings, "dev_agent_github_app_id", 5)
        monkeypatch.setattr(gateway.settings, "dev_agent_github_installation_id", 6)
        monkeypatch.setattr(gateway.settings, "dev_agent_github_org", "example-org")
        monkeypatch.setattr(
            gateway.settings,
            "dev_agent_github_app_private_key_b64",
            base64.b64encode(pem.encode()).decode(),
        )
        config = gateway.github_config()
        assert config is not None
        assert (config.app_id, config.installation_id, config.org) == (5, 6, "example-org")
        assert config.private_key_pem == pem

    async def test_a_key_that_is_not_pem_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gateway.settings, "dev_agent_github_app_id", 5)
        monkeypatch.setattr(gateway.settings, "dev_agent_github_installation_id", 6)
        monkeypatch.setattr(gateway.settings, "dev_agent_github_org", "example-org")
        monkeypatch.setattr(
            gateway.settings,
            "dev_agent_github_app_private_key_b64",
            base64.b64encode(b"x").decode(),
        )
        with pytest.raises(ValueError):
            gateway.github_config()

    async def test_the_relay_factory_yields_an_adapter_and_closes_its_client(self) -> None:
        factory = gateway.relay_adapter_factory("http://dev-broker:8701", "s3cret")
        async with factory(_job(), "pw") as adapter:
            assert isinstance(adapter, OpenCodeAdapter)
            assert adapter.available()
            client = adapter._client
        assert client.is_closed


class _RecordingEvents:
    def __init__(self) -> None:
        self.calls: list[tuple[object, str, str | None]] = []

    async def notify(self, job_id: object, event: str, step: str | None = None) -> None:
        self.calls.append((job_id, event, step))


class TestJobCardWiring:
    """FRE-1688 (ADR-0159 D10.6): the production supervisor sends the card events."""

    async def test_an_adapter_step_reaches_the_event_sink(self) -> None:
        events = _RecordingEvents()
        factory = gateway.relay_adapter_factory("http://dev-broker:8701", "s3cret", events)  # type: ignore[arg-type]
        job = _job()
        async with factory(job, "pw") as adapter:
            await adapter._on_progress("tool shell")  # type: ignore[attr-defined,misc]
        assert events.calls == [(job.id, "step", "tool shell")]

    async def test_start_supervisor_gives_the_supervisor_and_the_factory_the_same_sink(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from personal_agent.dev_agent.job_card import PoolJobEventSink
        from personal_agent.transport.agui.transport import emit_dev_job

        seen: dict[str, object] = {}

        class CapturingSupervisor:
            owner = "test"

            def __init__(self, **kwargs: object) -> None:
                seen.update(kwargs)

            async def run_forever(self) -> None:
                await asyncio.Event().wait()

        def capture_factory(
            url: str, secret: str, events: object = None, shell_log: object = None
        ) -> object:
            seen["factory_events"] = events
            seen["factory_shell_log"] = shell_log
            return object()

        monkeypatch.setattr(gateway.settings, "dev_broker_control_secret", "s3cret")
        monkeypatch.setattr(gateway, "github_config", lambda: MagicMock())
        monkeypatch.setattr(gateway, "load_profiles", lambda: MagicMock())
        monkeypatch.setattr(gateway.asyncpg, "create_pool", AsyncMock(return_value=MagicMock()))
        monkeypatch.setattr(gateway, "create_guarded_http_client", lambda: MagicMock())
        monkeypatch.setattr(gateway, "DockerLauncher", MagicMock())
        monkeypatch.setattr(gateway, "load_toolkit_assets", lambda: MagicMock())
        monkeypatch.setattr(gateway, "GitHubAppHost", MagicMock())
        monkeypatch.setattr(gateway, "GitHubRepoPipeline", MagicMock())
        monkeypatch.setattr(gateway, "get_artifact_store", lambda: MagicMock())
        monkeypatch.setattr(gateway, "JobSupervisor", CapturingSupervisor)
        monkeypatch.setattr(gateway, "relay_adapter_factory", capture_factory)

        running = await gateway.start_supervisor()
        assert running is not None
        running.task.cancel()

        sink = seen["events"]
        assert isinstance(sink, PoolJobEventSink)
        assert seen["factory_events"] is sink
        assert sink._emit is emit_dev_job
        # FRE-1831: the adapter reports shell actions to the log that the supervisor reads.
        assert seen["factory_shell_log"] is seen["shell_log"] is not None


class TestBudgetWiring:
    """FRE-1826 (ADR-0159 A1, A5): the caps of ``broker.yaml``, the push, and the answer pool."""

    async def test_the_policy_takes_the_start_cap_and_the_step_from_the_broker_config(self) -> None:
        from decimal import Decimal

        from personal_agent.dev_broker.config import load_broker_config

        policy = gateway.budget_policy(3600.0)
        config = load_broker_config()
        assert policy.start_cap_usd == config.job_cap_usd == Decimal("5.00")
        assert policy.budget_step_usd == config.budget_step_usd == Decimal("5.00")
        assert policy.time_limit_seconds == 3600.0

    async def test_a_missing_broker_config_leaves_the_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from decimal import Decimal

        def unreadable() -> object:
            raise FileNotFoundError("broker.yaml")

        monkeypatch.setattr("personal_agent.dev_broker.config.load_broker_config", unreadable)
        policy = gateway.budget_policy(60.0)
        assert (policy.start_cap_usd, policy.budget_step_usd) == (Decimal("5"), Decimal("5"))

    async def test_the_supervisor_gets_the_push_notifier_and_the_policy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock, MagicMock

        seen: dict[str, object] = {}

        class CapturingSupervisor:
            owner = "test"

            def __init__(self, **kwargs: object) -> None:
                seen.update(kwargs)

            async def run_forever(self) -> None:
                await asyncio.Event().wait()

        monkeypatch.setattr(gateway.settings, "dev_broker_control_secret", "s3cret")
        monkeypatch.setattr(gateway, "github_config", lambda: MagicMock())
        monkeypatch.setattr(gateway, "load_profiles", lambda: MagicMock())
        monkeypatch.setattr(gateway.asyncpg, "create_pool", AsyncMock(return_value=MagicMock()))
        monkeypatch.setattr(gateway, "create_guarded_http_client", lambda: MagicMock())
        monkeypatch.setattr(gateway, "DockerLauncher", MagicMock())
        monkeypatch.setattr(gateway, "load_toolkit_assets", lambda: MagicMock())
        monkeypatch.setattr(gateway, "GitHubAppHost", MagicMock())
        monkeypatch.setattr(gateway, "GitHubRepoPipeline", MagicMock())
        monkeypatch.setattr(gateway, "get_artifact_store", lambda: MagicMock())
        monkeypatch.setattr(gateway, "JobSupervisor", CapturingSupervisor)

        running = await gateway.start_supervisor()
        assert running is not None
        running.task.cancel()
        try:
            assert isinstance(seen["budget_notifier"], gateway.OwnerPushBudgetNotifier)
            assert seen["policy"].start_cap_usd == 5  # type: ignore[attr-defined]
            assert gateway.running_pool() is running.pool
        finally:
            await asyncio.sleep(0)
            gateway._running = None

    async def test_no_running_supervisor_means_no_pool(self) -> None:
        gateway._running = None
        assert gateway.running_pool() is None

    async def test_no_running_supervisor_means_no_repo_host(self) -> None:
        gateway._running = None
        assert gateway.running_repo_host() is None

    async def test_the_repo_host_uses_the_supervisors_http_client_and_the_app_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FRE-1976: the owner's delete uses the same App and the same guarded client."""
        from types import SimpleNamespace  # noqa: PLC0415
        from unittest.mock import MagicMock  # noqa: PLC0415

        http, config = MagicMock(), MagicMock()
        task = asyncio.get_running_loop().create_future()  # a task that is not done
        gateway._running = SimpleNamespace(task=task, http=http, pool=MagicMock())  # type: ignore[assignment]
        try:
            monkeypatch.setattr(gateway, "github_config", lambda: config)
            seen: dict[str, object] = {}
            monkeypatch.setattr(
                gateway, "GitHubAppHost", lambda c, h: seen.update(config=c, http=h) or "host"
            )
            assert gateway.running_repo_host() == "host"
            assert seen == {"config": config, "http": http}
            monkeypatch.setattr(gateway, "github_config", lambda: None)
            assert gateway.running_repo_host() is None
        finally:
            gateway._running = None

    async def test_the_notifier_starts_the_delayed_push_with_the_step_amount(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import datetime, timezone
        from decimal import Decimal

        from personal_agent.dev_agent.budget import Pause

        calls: list[dict[str, object]] = []
        monkeypatch.setattr(
            gateway, "notify_owner_of_budget_question", lambda **kwargs: calls.append(kwargs)
        )
        job = _job()
        pause = Pause(
            job_id=job.id,
            step=2,
            binding_cap="job",
            needed_usd=Decimal("0.43"),
            job_amount_usd=Decimal("5"),
            month_amount_usd=Decimal("0"),
            month_start=datetime.now(timezone.utc).date(),
            started_at=datetime.now(timezone.utc),
        )

        async def unanswered() -> bool:
            return True

        gateway.OwnerPushBudgetNotifier(900.0).question_asked(job, pause, unanswered)

        assert calls == [
            {
                "session_id": str(job.session_id),
                "step": 2,
                "extend_usd": "5.00",
                "window_seconds": 900.0,
                "trace_id": job.trace_id.hex,
                "still_pending": unanswered,
            }
        ]
