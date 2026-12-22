# ruff: noqa: D101, D102, D103
"""OpenCode 2.6.6 in the real agent image, through the real relay and adapter (FRE-1934).

Each test starts a container from the agent image on its own internal network. The container runs
``opencode serve`` with the repository's ``opencode.json`` (only the provider's ``baseURL`` points to
a fake model server on loopback, ``opencode_fake_provider.py``). No paid model and no broker run:
the model is a script. The relay is the production app (``build_control_app``), served on loopback,
and it forwards to the container. The adapter is the production class.

Image: ``SESHAT_DEV_AGENT_TEST_IMAGE``, else ``seshat-dev-agent:fre1805-test``, else
``seshat-dev-agent:0.1``. The test skips when no image or no docker is present.

Recording: with ``SESHAT_RECORD_OPENCODE_FIXTURES=<directory>`` the test ``test_record_fixtures``
writes the raw ``GET /api/event`` streams that the adapter tests replay
(``tests/personal_agent/delegation/fixtures/opencode_<version>_*.sse``). Without it the test skips.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn

from personal_agent.delegation.adapters.opencode import (
    END_EVENTS,
    OpenCodeAdapter,
    opencode_client,
)
from personal_agent.delegation.protocols import DelegationContext, DelegationPackage
from personal_agent.dev_broker.clock import SystemClock
from personal_agent.dev_broker.relay import build_control_app
from personal_agent.telemetry.trace import TraceContext

from .test_opencode_permissions_live import _docker, _image

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_REPO = Path(__file__).resolve().parents[3]
_CONFIG = _REPO / "docker" / "dev-agent" / "opencode.json"
_FAKE = Path(__file__).with_name("opencode_fake_provider.py")
_PASSWORD = "fre1934-live-password"
_SECRET = "fre1934-live-secret"
_MODEL = "deepseek-v4.1-flash-scaleway"
_PORT = 4096


@dataclass(frozen=True)
class Network:
    name: str
    subnet: IPv4Network


@dataclass(frozen=True)
class Agent:
    """One running agent container with its fake model server."""

    name: str
    ip: IPv4Address

    @property
    def url(self) -> str:
        return f"http://{self.ip}:{_PORT}"

    def model_requests(self, prompt: str | None = None) -> list[dict[str, object]]:
        """Return the requests that the fake model server saw, optionally for one prompt text."""
        logs = _docker("logs", self.name, check=False)
        found: list[dict[str, object]] = []
        for line in (logs.stdout + logs.stderr).splitlines():
            if not line.startswith("{"):
                continue
            entry = json.loads(line)
            if entry.get("method") == "POST" and (
                prompt is None or str(entry.get("prompt", "")).startswith(prompt)
            ):
                found.append(entry)
        return found


def _start_agent(network: Network, directory: Path, overrides: dict[str, object]) -> Agent:
    config = json.loads(_CONFIG.read_text(encoding="utf-8"))
    config["provider"]["seshat"]["options"]["baseURL"] = "http://127.0.0.1:8700/v1"
    config.update(overrides)
    directory.mkdir(parents=True, exist_ok=True)
    config_path = directory / "opencode.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    config_path.chmod(0o644)
    name = f"fre1934-live-{uuid4().hex[:8]}"
    image = _image()
    assert image is not None
    _docker(
        "run", "-d", "--name", name, "--network", network.name, "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--tmpfs", "/tmp:rw,mode=1777",
        "--tmpfs", "/devagent-home:rw,exec,mode=0700,uid=10001,gid=10001",
        "--tmpfs", "/workspace:rw,uid=10001,gid=10001",
        "-v", f"{config_path}:/etc/opencode/opencode.json:ro",
        "-v", f"{_FAKE}:/opt/fake.py:ro",
        "-e", "HOME=/devagent-home", "-e", "OPENCODE_CONFIG=/etc/opencode/opencode.json",
        "-e", "SESHAT_JOB_TOKEN=unused", "-e", f"OPENCODE_SERVER_PASSWORD={_PASSWORD}",
        image, "sh", "-c",
        f"python3 /opt/fake.py 8700 & exec opencode serve --hostname 0.0.0.0 --port {_PORT}",
    )  # fmt: skip
    try:
        for _ in range(80):
            if "server listening" in _docker("logs", name, check=False).stdout:
                break
            time.sleep(0.25)
        else:
            raise AssertionError("opencode serve did not start")
        address = _docker(
            "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name
        ).stdout.strip()
    except BaseException:
        _docker("rm", "-f", name, check=False)
        raise
    return Agent(name=name, ip=IPv4Address(address))


@pytest.fixture(scope="module")
def network() -> Iterator[Network]:
    if shutil.which("docker") is None:
        pytest.skip("no docker")
    if _image() is None:
        pytest.skip("no dev-agent image: run make dev-agent-build")
    name = f"fre1934-live-{uuid4().hex[:8]}"
    _docker("network", "create", "--internal", name)
    try:
        subnet = _docker(
            "network", "inspect", "-f", "{{(index .IPAM.Config 0).Subnet}}", name
        ).stdout.strip()
        yield Network(name=name, subnet=IPv4Network(subnet))
    finally:
        _docker("network", "rm", name, check=False)


@pytest.fixture
def start(network: Network, tmp_path: Path) -> Iterator[object]:
    """Return a function that starts an agent container. The fixture removes every container."""
    started: list[Agent] = []

    def make(overrides: dict[str, object] | None = None) -> Agent:
        agent = _start_agent(network, tmp_path / f"agent{len(started)}", overrides or {})
        started.append(agent)
        return agent

    yield make
    for agent in started:
        _docker("rm", "-f", agent.name, check=False)


@dataclass(frozen=True)
class Job:
    """An agent container and the relay that reaches it, as the gateway sees one job."""

    agent: Agent
    job_id: UUID
    control_url: str


class _OpenLedger:
    async def relay_open(self, job_id: UUID, *, now: datetime) -> UUID | None:
        return uuid4()


@pytest.fixture
def job(network: Network, start: object) -> Iterator[Job]:
    agent = start()  # type: ignore[operator]
    job_id = uuid4()

    async def resolve(_host: str) -> list[IPv4Address]:
        return [agent.ip]

    app = build_control_app(
        secret=_SECRET,
        ledger=_OpenLedger(),
        resolver=resolve,
        subnet=network.subnet,
        opencode_port=_PORT,
        clock=SystemClock(),
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("the relay did not start")
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield Job(agent=agent, job_id=job_id, control_url=f"http://127.0.0.1:{port}")
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _package(text: str) -> DelegationPackage:
    return DelegationPackage(
        task_id=str(uuid4()),
        target_agent="opencode",
        task_description=text,
        context=DelegationContext(service_path="/workspace"),
        created_at=datetime(2026, 12, 22, tzinfo=timezone.utc),
    )


def _trace() -> TraceContext:
    return TraceContext.new_trace()


def _client(job: Job) -> httpx.AsyncClient:
    return opencode_client(
        control_url=job.control_url,
        job_id=job.job_id,
        control_secret=_SECRET,
        server_password=_PASSWORD,
    )


def _adapter(
    job: Job, progress: list[str] | None = None, shells: list[tuple[str, int | None]] | None = None
) -> OpenCodeAdapter:
    async def on_progress(step: str) -> None:
        if progress is not None:
            progress.append(step)

    async def on_shell(command: str, exit_code: int | None) -> None:
        if shells is not None:
            shells.append((command, exit_code))

    return OpenCodeAdapter(
        _client(job),
        model_id=_MODEL,
        on_progress=on_progress,
        on_shell=on_shell,
        poll_seconds=0.2,
    )


def _direct(agent: Agent) -> httpx.AsyncClient:
    """A client that reaches the container itself, with no relay (for what the relay hides)."""
    return httpx.AsyncClient(
        base_url=agent.url, auth=("opencode", _PASSWORD), timeout=httpx.Timeout(30.0, read=None)
    )


async def _events(client: httpx.AsyncClient) -> AsyncIterator[dict[str, object]]:
    async with client.stream("GET", "/api/event") as stream:
        async for line in stream.aiter_lines():
            if line.startswith("data:"):
                yield json.loads(line[5:])


async def _wait_for_requests(agent: Agent, prompt: str, count: int, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while len(agent.model_requests(prompt)) < count:
        assert time.monotonic() < deadline, f"the model server never saw {prompt!r}"
        await asyncio.sleep(0.2)


class TestOneJobThroughTheRelay:
    """AC-4: create, prompt, events, end, interrupt and resume, through the relay."""

    async def test_a_job_runs_from_create_to_its_end(self, job: Job) -> None:
        progress: list[str] = []
        shells: list[tuple[str, int | None]] = []
        outcome = await _adapter(job, progress, shells).delegate(
            _package("SCENARIO:session create"), 60, _trace()
        )
        assert outcome.success, outcome.what_was_missing
        assert outcome.what_worked == "All done."
        assert outcome.rounds_needed == 2
        assert progress == ["step 1", "tool shell", "step 2"]
        assert shells == [("echo hi > /workspace/made.txt", 0)]

    async def test_an_interrupted_job_resumes_in_the_same_session(self, job: Job) -> None:
        adapter = _adapter(job)
        running = asyncio.create_task(adapter.delegate(_package("SCENARIO:slow a"), 60, _trace()))
        await _wait_for_requests(job.agent, "SCENARIO:slow a", 1, 30)
        await adapter.interrupt(_trace())
        interrupted = await asyncio.wait_for(running, 30)
        assert not interrupted.success
        assert interrupted.what_was_missing == "interrupted"
        resumed = await adapter.resume("SCENARIO:say:resumed fine", 60, _trace())
        assert resumed.success, resumed.what_was_missing
        assert resumed.what_worked == "resumed fine"

    async def test_the_event_stream_reaches_the_gateway_one_event_at_a_time(self, job: Job) -> None:
        """AC-4: the relay does not buffer, and OpenCode does compress when a client asks.

        The fake model streams one ``.`` a second for six seconds. Events that the relay buffered
        would all arrive together at the end.
        """
        async with _direct(job.agent) as direct:
            async with direct.stream(
                "GET", "/api/event", headers={"Accept-Encoding": "gzip"}
            ) as probe:
                assert probe.headers.get("content-encoding") == "gzip"
        async with _client(job) as client:
            created = await client.post(
                "/api/session",
                json={"title": "stream", "model": {"id": _MODEL, "providerID": "seshat"}},
            )
            session_id = created.json()["data"]["id"]
            arrivals: list[float] = []

            async def collect() -> None:
                async for event in _events(client):
                    data = event.get("data")
                    if not isinstance(data, dict) or data.get("sessionID") != session_id:
                        continue
                    if event["type"] == "session.text.delta":
                        arrivals.append(time.monotonic())
                    if event["type"] in END_EVENTS:
                        return

            task = asyncio.create_task(collect())
            await asyncio.sleep(0.5)
            await client.post(f"/api/session/{session_id}/prompt", json={"text": "SCENARIO:slow s"})
            await asyncio.wait_for(task, 30)
        assert len(arrivals) >= 5, arrivals
        assert arrivals[-1] - arrivals[0] >= 3.0, "the events arrived together, not one by one"
        gaps = [later - earlier for earlier, later in zip(arrivals, arrivals[1:], strict=False)]
        assert max(gaps) < 2.5, gaps


class TestRefusals:
    """AC-5: a 403 ends the run. A 429 and a 5xx are retried."""

    async def test_a_403_ends_the_run_at_once(self, job: Job) -> None:
        started = time.monotonic()
        outcome = await _adapter(job).delegate(_package("SCENARIO:403 a"), 60, _trace())
        assert not outcome.success
        assert outcome.what_was_missing == "failed"
        assert time.monotonic() - started < 20
        assert len(job.agent.model_requests("SCENARIO:403 a")) == 1

    async def test_a_429_is_retried_and_never_ends_the_run(self, job: Job) -> None:
        outcome = await _adapter(job).delegate(_package("SCENARIO:429 a"), 15, _trace())
        assert not outcome.success
        assert outcome.what_was_missing == "timed_out"
        assert len(job.agent.model_requests("SCENARIO:429 a")) >= 2

    async def test_a_503_is_retried_and_the_run_goes_on(self, job: Job) -> None:
        outcome = await _adapter(job).delegate(_package("SCENARIO:503-once a"), 60, _trace())
        assert outcome.success, outcome.what_was_missing
        assert len(job.agent.model_requests("SCENARIO:503-once a")) == 3


class TestAShellCommandThatOpenCodeCannotAnalyse:
    """AC-6: nobody answers a permission question in a job, so none may be asked."""

    @pytest.mark.parametrize(
        "command",
        [
            'eval "$(echo ls)"',
            "X=ls; $X",
            "echo ls | sh",
            "bash -c 'ls /workspace'",
            "source /dev/stdin <<< 'ls'",
            "ls $(echo /workspace)",
            "cd /etc && ls",
        ],
    )
    async def test_the_run_ends_at_once(self, job: Job, command: str) -> None:
        started = time.monotonic()
        outcome = await _adapter(job).delegate(_package(f"SCENARIO:shell:{command}"), 40, _trace())
        assert outcome.success, outcome.what_was_missing
        assert time.monotonic() - started < 20

    @pytest.mark.parametrize("path", ["/workspace/.env", "/workspace/.env.local"])
    async def test_a_read_of_an_env_file_asks_nobody(self, job: Job, path: str) -> None:
        """OpenCode's built-in rules ask for ``read *.env``. The file's ``read *`` comes later.

        The permission endpoint answers ``ask`` for these paths on 2.6.6, but the ``read`` tool
        itself passes at once. The run is the ground truth: it must end, not wait for an answer.
        """
        adapter = _adapter(job)
        made = f"SCENARIO:shell:echo SECRET=1 > {path}"
        assert (await adapter.delegate(_package(made), 30, _trace())).success
        started = time.monotonic()
        outcome = await adapter.resume(f'SCENARIO:tool:read:{{"path": "{path}"}}', 30, _trace())
        assert outcome.success, outcome.what_was_missing
        assert time.monotonic() - started < 20

    async def test_the_control_a_question_would_hang_the_run(self, start: object) -> None:
        """The instrument: with one ``ask`` rule added, the same kind of run does not end."""
        rules = [*json.loads(_CONFIG.read_text(encoding="utf-8"))["permissions"]]
        rules.append({"action": "shell", "resource": "*", "effect": "ask"})
        agent = start({"permissions": rules})  # type: ignore[operator]
        async with _direct(agent) as client:
            adapter = OpenCodeAdapter(client, model_id=_MODEL, poll_seconds=0.2)
            outcome = await adapter.delegate(_package("SCENARIO:shell:ls"), 8, _trace())
        assert (outcome.success, outcome.what_was_missing) == (False, "timed_out")


class TestABackgroundJobThatEndsAfterTheEndEvent:
    """AC-7: a shell command that outlives its timeout runs on and wakes the session later.

    The live run passes on the old adapter too: OpenCode delivers a prompt that arrives during the
    wake-up run into that run, so one end event follows both. The narrow race (the wake-up run ends
    between the new stream and the delivery of the prompt) is tested in
    ``tests/personal_agent/delegation/test_opencode_adapter.py`` on recorded events.
    """

    async def test_the_adapter_reports_one_end_and_the_next_run_ends_on_its_own_end(
        self, job: Job
    ) -> None:
        adapter = _adapter(job)
        first = await adapter.delegate(
            _package("SCENARIO:shell-timeout:1000:sleep 4; echo bg-done"), 60, _trace()
        )
        assert first.success, first.what_was_missing
        # The job ends 4 s after it started. The wake-up run starts then, and the fake model holds
        # it for 3 s. The resumed prompt goes in while that run is open.
        await _wait_for_wake_up(job.agent)
        resumed = await adapter.resume("SCENARIO:say:the resumed answer", 60, _trace())
        assert resumed.success, resumed.what_was_missing
        assert resumed.what_worked == "the resumed answer"


async def _wait_for_wake_up(agent: Agent) -> None:
    deadline = time.monotonic() + 30
    while not any("<background-result" in str(r.get("prompt")) for r in agent.model_requests()):
        assert time.monotonic() < deadline, "the background job never woke the session"
        await asyncio.sleep(0.1)


class TestAutomations:
    """AC-8: ``"automations": false`` in the agent's config turns them off."""

    _PROMPT_AUTOMATION = {
        "name": "ping",
        "trigger": {"type": "at", "at": "in 2 seconds"},
    }

    async def _create(self, agent: Agent) -> httpx.Response:
        async with _direct(agent) as client:
            session = (await client.post("/api/session", json={})).json()["data"]["id"]
            body = {
                **self._PROMPT_AUTOMATION,
                "sessionID": session,
                "action": {
                    "type": "prompt",
                    "prompt": "SCENARIO:say:tick",
                    "to": {"session": session},
                },
            }
            return await client.post("/api/experimental/automation", json=body)

    async def test_the_agent_config_refuses_an_automation(self, job: Job) -> None:
        answer = await self._create(job.agent)
        assert answer.status_code == 403
        assert "Automations are disabled" in answer.text
        await asyncio.sleep(4)
        assert job.agent.model_requests("SCENARIO:say:tick") == []

    async def test_the_same_request_works_when_automations_are_on(self, start: object) -> None:
        """The control: the instrument sees an automation when the config allows it."""
        agent = start({"automations": True})  # type: ignore[operator]
        answer = await self._create(agent)
        assert answer.status_code == 200, answer.text
        await _wait_for_requests(agent, "SCENARIO:say:tick", 1, 20)


class TestAnIdleJob:
    """AC-9: an idle job sends no cache-warming call to the broker."""

    async def _run_and_wait(self, agent: Agent, seconds: float) -> int:
        async with _direct(agent) as client:
            adapter = OpenCodeAdapter(client, model_id=_MODEL, poll_seconds=0.2)
            outcome = await adapter.delegate(_package("SCENARIO:session idle"), 60, _trace())
            assert outcome.success, outcome.what_was_missing
            after_run = len(agent.model_requests())
            await asyncio.sleep(seconds)
        return len(agent.model_requests()) - after_run

    async def test_no_call_comes_after_the_end(self, job: Job) -> None:
        assert await self._run_and_wait(job.agent, 25) == 0

    async def test_the_control_warms_when_the_config_asks_for_it(self, start: object) -> None:
        agent = start({"warming": {"interval": "5 seconds", "duration": "1 minute"}})  # type: ignore[operator]
        assert await self._run_and_wait(agent, 25) >= 1


@pytest.mark.skipif(
    not os.environ.get("SESHAT_RECORD_OPENCODE_FIXTURES"),
    reason="set SESHAT_RECORD_OPENCODE_FIXTURES=<directory> to record the fixtures",
)
async def test_record_fixtures(start: object) -> None:
    """Record the raw event streams that the adapter tests replay, from the real server."""
    target = Path(os.environ["SESHAT_RECORD_OPENCODE_FIXTURES"])
    version = _docker(
        "run", "--rm", "--entrypoint", "opencode", str(_image()), "--version"
    ).stdout.split()[-1].lstrip("v")  # fmt: skip
    prefix = f"opencode_{version.replace('.', '_')}"
    agent = start()  # type: ignore[operator]
    recordings = {
        "session": ("SCENARIO:session write a file", 1, 0.0),
        "refused_403": ("SCENARIO:403 a", 1, 0.0),
        "refused_429": ("SCENARIO:429 a", 99, 12.0),
        "background_wake": ("SCENARIO:shell-timeout:1000:sleep 4; echo bg-done", 2, 0.0),
    }
    for name, (prompt, ends, limit) in recordings.items():
        text = await _record(agent, prompt, ends=ends, limit=limit)
        (target / f"{prefix}_{name}.sse").write_text(text, encoding="utf-8")


async def _record(agent: Agent, prompt: str, *, ends: int, limit: float) -> str:
    """Return the raw stream from before the session starts to the ``ends``-th end event."""
    lines: list[str] = []
    seen = 0
    async with _direct(agent) as client:

        async def follow() -> None:
            nonlocal seen
            async with client.stream("GET", "/api/event") as stream:
                async for line in stream.aiter_lines():
                    lines.append(line)
                    if line.startswith("data:") and '"type":"session.execution.' in line:
                        if '"session.execution.started"' not in line:
                            seen += 1
                            if seen >= ends:
                                return

        task = asyncio.create_task(follow())
        await asyncio.sleep(1)
        created = await client.post(
            "/api/session", json={"title": "job", "model": {"id": _MODEL, "providerID": "seshat"}}
        )
        session_id = created.json()["data"]["id"]
        await client.post(f"/api/session/{session_id}/prompt", json={"text": prompt})
        try:
            await asyncio.wait_for(task, limit or 40)
        except TimeoutError:
            if not limit:
                raise
        await client.post(f"/api/session/{session_id}/interrupt")
    return "\n".join(lines) + "\n"
