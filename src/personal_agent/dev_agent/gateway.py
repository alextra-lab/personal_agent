"""The production wiring of the dev-agent job supervisor in the gateway (ADR-0159 D9.4; FRE-1684).

The gateway lifespan calls :func:`start_supervisor` when ``dev_agent_supervisor_enabled`` is set,
and :func:`stop_supervisor` at shutdown. The supervisor needs the broker's control secret and the
GitHub App (FRE-1685). Without either, it does not start. A stopped supervisor leaves its job as it is: the next
gateway's recovery cleans it up after the lease expires (D9.6).
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import asyncpg  # type: ignore[import-untyped]
import httpx
import structlog
import yaml  # type: ignore[import-untyped]

from personal_agent.config import settings
from personal_agent.delegation.adapters.opencode import OpenCodeAdapter, opencode_client
from personal_agent.dev_agent.broker_power import (
    BrokerPower,
    PgBrokerPowerStore,
    healthz_probe,
)
from personal_agent.dev_agent.budget import Pause
from personal_agent.dev_agent.container_spec import load_profiles
from personal_agent.dev_agent.github_app import GitHubAppConfig, GitHubAppHost
from personal_agent.dev_agent.job_card import JobEventSink, PoolJobEventSink
from personal_agent.dev_agent.jobs import DevJob, JobStore
from personal_agent.dev_agent.launcher import DockerLauncher
from personal_agent.dev_agent.repo_pipeline import GitHubRepoPipeline
from personal_agent.dev_agent.supervisor import (
    AdapterFactory,
    BudgetAdapter,
    JobSupervisor,
    SupervisorPolicy,
)
from personal_agent.dev_agent.telemetry import ShellLog
from personal_agent.dev_agent.toolkit import load_toolkit_assets
from personal_agent.dev_agent.volume_watch import volume_watcher_factory
from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn
from personal_agent.security import create_guarded_http_client
from personal_agent.storage.artifact_store import get_artifact_store
from personal_agent.transport.agui.transport import emit_dev_job, notify_owner_of_budget_question

log = structlog.get_logger(__name__)

#: The supervisor that this process started, or ``None``. ``start_dev_job`` reads it, so the tool
#: creates no job that nothing would run (FRE-1687).
_running: RunningSupervisor | None = None


def running_job_store() -> JobStore | None:
    """Return a job store on the running supervisor's pool, or ``None`` when none runs.

    Returns:
        The store, or ``None`` when :func:`start_supervisor` started none or its task ended.
    """
    if _running is None or _running.task.done():
        return None
    return JobStore(_running.pool)


def running_pool() -> asyncpg.Pool | None:
    """Return the running supervisor's pool, or ``None`` when none runs.

    The owner's answer to a budget question (A1.6) uses it: the answer is one transaction on the
    gateway's own database.

    Returns:
        The pool, or ``None``.
    """
    if _running is None or _running.task.done():
        return None
    return _running.pool


def running_repo_host() -> GitHubAppHost | None:
    """Return a GitHub host on the running supervisor's HTTP client, or ``None``.

    The owner's delete of a job's repo (FRE-1976) uses it. It is the same App as the
    supervisor's, with the same guarded client.

    Returns:
        The host, or ``None`` when no supervisor runs or the GitHub App settings are not all set.
    """
    if _running is None or _running.task.done():
        return None
    config = github_config()
    return None if config is None else GitHubAppHost(config, _running.http)


class OwnerPushBudgetNotifier:
    """Starts the delayed owner push for a budget question (A5, FRE-1821's helper)."""

    def __init__(self, window_seconds: float) -> None:
        """Create the notifier.

        Args:
            window_seconds: How long the question waits for the owner.
        """
        self._window_seconds = window_seconds

    def question_asked(
        self, job: DevJob, pause: Pause, is_unanswered: Callable[[], Awaitable[bool]]
    ) -> None:
        """Start the push task. It sends one push if the question is still open after the delay.

        Args:
            job: The job.
            pause: The question.
            is_unanswered: Reads whether the question has no answer row.
        """
        amount = pause.job_amount_usd if pause.job_amount_usd > 0 else pause.month_amount_usd
        notify_owner_of_budget_question(
            session_id=str(job.session_id),
            step=pause.step,
            extend_usd=f"{amount:.2f}",
            window_seconds=self._window_seconds,
            trace_id=job.trace_id.hex,
            still_pending=is_unanswered,
        )


def budget_policy(time_limit_seconds: float) -> SupervisorPolicy:
    """Return the supervisor policy with the caps of ``broker.yaml`` (A1.1).

    Args:
        time_limit_seconds: The job time limit from the agent profile.

    Returns:
        The policy. A missing broker config leaves the defaults of USD 5 and USD 5.
    """
    try:
        from personal_agent.dev_broker.config import load_broker_config  # noqa: PLC0415

        config = load_broker_config()
    except (OSError, ValueError, yaml.YAMLError) as exc:
        log.warning("dev_job_budget_config_unread", error_type=type(exc).__name__, trace_id=None)
        return SupervisorPolicy(time_limit_seconds=time_limit_seconds)
    return SupervisorPolicy(
        time_limit_seconds=time_limit_seconds,
        start_cap_usd=config.job_cap_usd,
        budget_step_usd=config.budget_step_usd,
    )


@dataclass(frozen=True)
class RunningSupervisor:
    """The supervisor task and what it owns.

    Attributes:
        supervisor: The supervisor.
        task: Its ``run_forever`` task.
        pool: Its database pool.
        http: Its GitHub API client.
    """

    supervisor: JobSupervisor
    task: asyncio.Task[None]
    pool: asyncpg.Pool
    http: httpx.AsyncClient


def relay_adapter_factory(
    control_url: str,
    control_secret: str,
    events: JobEventSink | None = None,
    shell_log: ShellLog | None = None,
) -> AdapterFactory:
    """Return the factory that opens a job's :class:`OpenCodeAdapter` through the relay.

    Args:
        control_url: The broker's control API.
        control_secret: The relay's secret.
        events: Receives each step of the OpenCode event stream for the job card (D10.6).
        shell_log: Receives each ended shell action of the agent, for the job's telemetry
            (FRE-1831). It labels the command and never keeps it.

    Returns:
        A function of the job and its server password that yields the adapter and closes its
        client after the run.
    """

    @asynccontextmanager
    async def factory(job: DevJob, password: str) -> AsyncIterator[BudgetAdapter]:
        client = opencode_client(
            control_url=control_url,
            job_id=job.id,
            control_secret=control_secret,
            server_password=password,
        )

        async def progress(step: str) -> None:
            log.info("dev_job_progress", job_id=str(job.id), step=step, trace_id=job.trace_id.hex)
            if events is not None:
                await events.notify(job.id, "step", step)

        async def on_shell(command: str, exit_code: int | None) -> None:
            if shell_log is not None:
                await shell_log.record(job.id, job.trace_id, command, exit_code)

        try:
            yield OpenCodeAdapter(
                client, model_id=job.model_id, on_progress=progress, on_shell=on_shell
            )
        finally:
            await client.aclose()

    return factory


def broker_power(pool: asyncpg.Pool) -> BrokerPower:
    """Build the switch that starts and stops the broker container (FRE-1984).

    Args:
        pool: The supervisor's database pool.

    Returns:
        The switch. ``dev_broker_on_demand`` off leaves the broker on: the switch never stops it.
    """
    return BrokerPower(
        container=settings.dev_broker_container,
        store=PgBrokerPowerStore(pool),
        probe=healthz_probe(settings.dev_broker_control_url),
        idle_seconds=settings.dev_broker_idle_stop_seconds,
        start_timeout_seconds=settings.dev_broker_start_timeout_seconds,
        on_demand=settings.dev_broker_on_demand,
    )


def github_config() -> GitHubAppConfig | None:
    """Return the GitHub App config from settings, or ``None`` when a value is missing.

    Returns:
        The config, or ``None``.

    Raises:
        ValueError: If the private key value does not decode to a PEM key.
    """
    app_id = settings.dev_agent_github_app_id
    installation_id = settings.dev_agent_github_installation_id
    org = settings.dev_agent_github_org
    key = settings.dev_agent_github_app_private_key_b64
    if app_id is None or installation_id is None or not org or not key:
        return None
    return GitHubAppConfig.from_base64_key(
        app_id=app_id,
        installation_id=installation_id,
        org=org,
        private_key_b64=key,
        api_url=settings.dev_agent_github_api_url,
    )


async def start_supervisor() -> RunningSupervisor | None:
    """Build the supervisor from settings and start it.

    Returns:
        The running supervisor, or ``None`` when the control secret or the GitHub App is not set.
    """
    secret = settings.dev_broker_control_secret
    if not secret:
        log.error(
            "dev_job_supervisor_not_started",
            reason="AGENT_DEV_BROKER_CONTROL_SECRET is not set",
            trace_id=None,
        )
        return None
    github = github_config()
    if github is None:
        log.error(
            "dev_job_supervisor_not_started",
            reason="the AGENT_DEV_AGENT_GITHUB_* settings are not all set",
            trace_id=None,
        )
        return None
    profiles = load_profiles()
    pool = await asyncpg.create_pool(
        _normalize_asyncpg_dsn(settings.database_url), min_size=1, max_size=4, command_timeout=30
    )
    # ADR-0132 D2: DomainGuard checks every GitHub URL before a connection is formed.
    http = create_guarded_http_client()
    launcher = DockerLauncher(
        profiles.agent,
        network_name=settings.dev_agent_network,
        toolkit_volume=settings.dev_agent_toolkit_volume,
        toolkit_assets=load_toolkit_assets(),
        scope=settings.dev_agent_label_scope,
        handoff_profile=profiles.handoff,
        check_profile=profiles.check,
        python_check_profile=profiles.python_check,
        fetch_profile=profiles.fetch,
        fetch_network_name=settings.dev_agent_fetch_network,
        rust_check_profile=profiles.rust_check,
        rust_fetch_profile=profiles.rust_fetch,
        rust_agent_profile=profiles.rust_agent,
        go_agent_profile=profiles.go_agent,
        go_check_profile=profiles.go_check,
        go_fetch_profile=profiles.go_fetch,
    )
    events = PoolJobEventSink(pool, emit_dev_job)
    policy = budget_policy(float(profiles.agent.wall_clock_seconds))
    shell_log = ShellLog()
    supervisor = JobSupervisor(
        store=JobStore(pool),
        launcher=launcher,
        adapter_factory=relay_adapter_factory(
            settings.dev_broker_control_url, secret, events, shell_log
        ),
        pipeline=GitHubRepoPipeline(
            pool=pool,
            launcher=launcher,
            host=GitHubAppHost(github, http),
            pages=get_artifact_store(),
            checker=launcher,
            programs=get_artifact_store(),
        ),
        policy=policy,
        events=events,
        budget_notifier=OwnerPushBudgetNotifier(policy.budget_wait_seconds),
        shell_log=shell_log,
        volume_watch=volume_watcher_factory(profiles),
        broker=broker_power(pool),
    )
    # A fresh context: the task outlives the startup span (ADR-0129 D3, FRE-1069).
    task = asyncio.create_task(supervisor.run_forever(), context=contextvars.Context())
    global _running
    _running = RunningSupervisor(supervisor=supervisor, task=task, pool=pool, http=http)
    return _running


async def stop_supervisor(running: RunningSupervisor) -> None:
    """Stop the supervisor task and close its pool.

    Args:
        running: What :func:`start_supervisor` returned.
    """
    global _running
    if _running is running:
        _running = None
    running.task.cancel()
    try:
        await running.task
    except asyncio.CancelledError:
        pass
    await running.pool.close()
    await running.http.aclose()
    log.info("dev_job_supervisor_stopped", owner=running.supervisor.owner, trace_id=None)
