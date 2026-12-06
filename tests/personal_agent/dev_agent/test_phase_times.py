# ruff: noqa: D101, D102, D103, D107
"""The phase times of a job, and the end-of-job telemetry write (FRE-1831 AC-2, AC-3).

The unit tests drive :class:`PhaseClock` with a fake clock. The integration tests run the real
supervisor and the real Python pipeline on the test stack (migration 0048 applied), with fake
containers and a fake agent that runs real shell actions through :class:`ShellLog`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, MutableMapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
import structlog

from personal_agent.config import settings
from personal_agent.config.config_guard import repo_root
from personal_agent.delegation.protocols import DelegationOutcome, DelegationPackage
from personal_agent.dev_agent.jobs import DevJob, JobStore
from personal_agent.dev_agent.supervisor import JobSupervisor
from personal_agent.dev_agent.telemetry import PHASES, PhaseClock, ShellLog
from personal_agent.telemetry.vocabulary import validate_document

from .conftest import MakeJob
from .delivery_fakes import Delivery, FakePythonChecker, Seed, wait_end
from .supervisor_fakes import FakeAdapter, ManualClock
from .test_python_job_integration import GOOD_FILES


class Ticker:
    """A clock that the test moves."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class TestPhaseClock:
    def test_every_phase_has_one_duration_and_the_sum_is_the_wall_time(self) -> None:
        ticker = Ticker()
        clock = PhaseClock(ticker)
        clock.begin(queued_seconds=3.0)
        ticker.now += 2
        clock.enter("agent_run")
        ticker.now += 10
        clock.enter("budget_pause")
        ticker.now += 5
        clock.enter("agent_run")
        ticker.now += 1
        clock.enter("stop")
        ticker.now += 4
        clock.enter("save")
        ticker.now += 1.5
        clock.enter("cleanup")
        ticker.now += 0.5

        phases = clock.finish()
        assert phases is not None

        assert set(phases) == set(PHASES)  # jsonb does not keep the key order
        assert phases == {
            "queued": 3.0,
            "prepare": 2.0,
            "agent_run": 11.0,
            "budget_pause": 5.0,
            "stop": 4.0,
            "save": 1.5,
            "fetch": 0.0,
            "check": 0.0,
            "delivery": 0.0,
            "cleanup": 0.5,
        }
        assert sum(phases.values()) == pytest.approx(3.0 + clock.wall_seconds())

    def test_a_phase_that_did_not_happen_is_zero_not_missing(self) -> None:
        clock = PhaseClock(Ticker())
        clock.begin(queued_seconds=0.0)
        phases = clock.finish()
        assert phases is not None
        assert set(phases) == set(PHASES)
        assert all(v == 0.0 for v in phases.values())

    def test_a_clock_that_never_began_records_nothing(self) -> None:
        """A recovered job: another process ran its first phases, so no partial times."""
        ticker = Ticker()
        clock = PhaseClock(ticker)
        clock.enter("delivery")
        ticker.now += 9
        assert clock.began is False
        assert clock.finish() is None

    def test_finish_is_stable_when_the_end_is_retried(self) -> None:
        ticker = Ticker()
        clock = PhaseClock(ticker)
        clock.begin(queued_seconds=0.0)
        clock.enter("cleanup")
        ticker.now += 1
        first = clock.finish()
        ticker.now += 50
        assert clock.finish() == first

    def test_a_phase_that_comes_back_adds_up(self) -> None:
        ticker = Ticker()
        clock = PhaseClock(ticker)
        clock.begin(queued_seconds=0.0)
        for phase in ("agent_run", "budget_pause", "agent_run", "budget_pause", "agent_run"):
            clock.enter(phase)
            ticker.now += 1
        phases = clock.finish()
        assert phases is not None
        assert (phases["agent_run"], phases["budget_pause"]) == (3.0, 2.0)

    def test_an_unknown_phase_is_refused(self) -> None:
        clock = PhaseClock(Ticker())
        clock.begin(queued_seconds=0.0)
        with pytest.raises(ValueError):
            clock.enter("coffee")  # type: ignore[arg-type]


class _Seeded:
    """A real supervisor with a fake agent that runs shell actions, on a seeded python job."""

    def __init__(self, delivery: Delivery, shell_log: ShellLog | None, actions: bool) -> None:
        self.delivery = delivery
        self.shell_log = shell_log
        self.actions = actions

    def supervisor(self, checker: FakePythonChecker) -> JobSupervisor:
        shell_log = self.shell_log

        async def agent(job: DevJob) -> DelegationOutcome:
            await asyncio.sleep(0.3)  # real time: the agent_run phase
            if shell_log is not None and self.actions:
                await shell_log.record(job.id, job.trace_id, "uv run pytest -q", 1)
                await shell_log.record(job.id, job.trace_id, "ls -la", 0)
                await shell_log.record(job.id, job.trace_id, "uv run pytest -q", 0)
                # A pipe after the test program: the exit code is the one of `tail`.
                await shell_log.record(job.id, job.trace_id, "uv run pytest -q | tail -5", 0)
            return DelegationOutcome(str(job.id), True, 1, "done", "")

        @asynccontextmanager
        async def factory(job: DevJob, password: str) -> AsyncIterator[FakeAdapter]:
            assert password

            async def behaviour(package: DelegationPackage, timeout: float) -> DelegationOutcome:
                del package, timeout
                return await agent(job)

            yield FakeAdapter(behaviour, [])

        sup = JobSupervisor(
            store=JobStore(self.delivery.pool),
            launcher=self.delivery.launcher,
            adapter_factory=factory,
            pipeline=self.delivery.pipeline(checker),  # type: ignore[arg-type]
            clock=ManualClock(),
            owner="sup-telemetry",
            shell_log=shell_log,
        )
        self.delivery.supervisors.append(sup)
        return sup


class SlowChecker(FakePythonChecker):
    """A checker whose fetch takes 0.25 s and each other step 0.1 s of real time."""

    async def run_python_fetch(self, job_id, setup, timeout):  # type: ignore[no-untyped-def]
        await asyncio.sleep(0.25)
        return await super().run_python_fetch(job_id, setup, timeout)

    async def run_python_step(self, job_id, setup, step, timeout):  # type: ignore[no-untyped-def]
        await asyncio.sleep(0.1)
        return await super().run_python_step(job_id, setup, step, timeout)


async def _run(
    delivery: Delivery, make_job: MakeJob, shell_log: ShellLog | None, *, actions: bool = True
) -> tuple[DevJob, asyncpg.Record, list[MutableMapping[str, Any]]]:
    job = await delivery.job(make_job, Seed(None, files=GOOD_FILES), kind="python")
    sup = _Seeded(delivery, shell_log, actions).supervisor(SlowChecker())
    with structlog.testing.capture_logs() as captured:
        await sup.scan_once()
        await wait_end(sup)
    row = await delivery.pool.fetchrow(
        "SELECT state, created_at, ended_at, phase_seconds, agent_test_runs, agent_test_failures, "
        "agent_test_unknown "
        "FROM dev_jobs WHERE id = $1",
        job.id,
    )
    return job, row, captured


@pytest.mark.integration
@pytest.mark.asyncio
class TestASeededJob:
    async def test_it_has_one_duration_per_phase_and_their_sum_matches_the_wall_time(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        job, row, captured = await _run(delivery, make_job, ShellLog())

        assert row["state"] == "succeeded"
        phases = json.loads(row["phase_seconds"])
        assert set(phases) == set(PHASES)  # jsonb does not keep the key order
        assert phases["agent_run"] >= 0.3
        assert phases["fetch"] >= 0.0 and phases["check"] >= 0.0
        wall = (row["ended_at"] - row["created_at"]).total_seconds()
        assert abs(sum(phases.values()) - wall) < 5.0, (phases, wall)
        # The same numbers go to Elasticsearch as one event of the job.
        [event] = [e for e in captured if e["event"] == "dev_job_phase_times"]
        assert event["job_id"] == str(job.id)
        assert event["trace_id"] == job.trace_id.hex
        assert event["phase_times"] == phases
        assert event["wall_seconds"] == pytest.approx(wall, abs=5.0)
        validate_document(
            {
                "@timestamp": "2026-12-06T12:00:00Z",
                "event_type": event["event"],
                **{k: v for k, v in event.items() if k not in ("event", "log_level")},
            }
        )

    async def test_its_phase_event_is_accepted_by_the_real_index_template(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        """N2: ``*_seconds`` maps to float in the template, so an object field of that name fails."""
        _job, _row, captured = await _run(delivery, make_job, ShellLog())
        events = [
            e for e in captured if e["event"] in ("dev_job_phase_times", "dev_job_shell_action")
        ]
        assert {e["event"] for e in events} == {"dev_job_phase_times", "dev_job_shell_action"}
        documents = [
            {
                "@timestamp": datetime.now(timezone.utc).isoformat(),
                "event_type": e["event"],
                **{k: v for k, v in e.items() if k not in ("event", "log_level")},
            }
            for e in events
        ]
        template = json.loads(
            (repo_root() / "docker/elasticsearch/index-template.json").read_text(encoding="utf-8")
        )
        suffix = uuid4().hex[:12]
        name, pattern = f"fre1831-probe-{suffix}", f"fre1831-probe-{suffix}-*"
        # The repo's mappings and settings, on a pattern of their own, so that the test never
        # touches the template that holds the real log indices.
        template["index_patterns"] = [pattern]
        template["priority"] = 500
        template["template"]["settings"].pop("index.lifecycle.name", None)
        index = f"fre1831-probe-{suffix}-000001"
        async with httpx.AsyncClient(base_url=str(settings.elasticsearch_url), timeout=10) as es:
            try:
                put = await es.put(f"/_index_template/{name}", json=template)
                assert put.status_code == 200, put.text
                for document in documents:
                    indexed = await es.post(
                        f"/{index}/_doc", params={"refresh": "true"}, json=document
                    )
                    assert indexed.status_code in (200, 201), indexed.text
                found = await es.get(
                    f"/{index}/_search", params={"q": f"job_id:{events[0]['job_id']}"}
                )
                assert found.json()["hits"]["total"]["value"] == len(documents)
            finally:
                await es.delete(f"/{index}")
                await es.delete(f"/_index_template/{name}")

    async def test_the_python_pipeline_marks_its_fetch_and_check_phases(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        _job, row, _captured = await _run(delivery, make_job, ShellLog())

        phases = json.loads(row["phase_seconds"])
        assert 0.25 <= phases["fetch"] < 0.5  # the fetch step only
        assert (
            0.3 <= phases["check"] < 0.9
        )  # the three steps (0.1 s each) and the rest of the check

    async def test_its_test_runs_and_failed_test_runs_are_on_the_job_and_in_an_event(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        job, row, captured = await _run(delivery, make_job, ShellLog())

        assert (row["agent_test_runs"], row["agent_test_failures"]) == (3, 1)
        assert row["agent_test_unknown"] == 1  # the piped run: not passed, not failed
        [event] = [e for e in captured if e["event"] == "dev_job_phase_times"]
        assert (event["agent_shell_actions"], event["agent_test_runs"]) == (4, 3)
        assert (event["agent_test_failures"], event["agent_test_unknown"]) == (1, 1)
        labels = [
            (e["command_label"], e["exit_code"], e["test_run"])
            for e in captured
            if e["event"] == "dev_job_shell_action"
        ]
        assert labels == [
            ("uv run", 1, True),
            ("ls", 0, False),
            ("uv run", 0, True),
            ("uv run; tail", 0, True),
        ]
        assert job.id

    async def test_a_job_whose_agent_ran_no_shell_action_has_zero_runs_not_null(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        _job, row, _captured = await _run(delivery, make_job, ShellLog(), actions=False)
        assert (row["agent_test_runs"], row["agent_test_failures"]) == (0, 0)
        assert row["agent_test_unknown"] == 0

    async def test_a_failing_read_of_the_queued_time_uses_zero_and_the_job_still_ends(
        self, delivery: Delivery, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """N4: the read of ``queued`` sits before the first state change of the run."""

        async def broken(self: JobStore, job_id: UUID) -> float:
            raise RuntimeError("the database is down: secret-looking text")

        monkeypatch.setattr(JobStore, "seconds_since_created", broken)

        _job, row, captured = await _run(delivery, make_job, ShellLog())

        assert row["state"] == "succeeded"
        assert json.loads(row["phase_seconds"])["queued"] == 0.0
        [warning] = [e for e in captured if e["event"] == "dev_job_queued_time_unavailable"]
        assert warning["error_type"] == "RuntimeError"
        assert "secret-looking" not in json.dumps(captured, default=str)

    async def test_a_telemetry_write_that_fails_never_fails_the_end_state(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        """The column refuses a negative count (the deploy-order case behaves the same way)."""
        shell_log = ShellLog()
        original = shell_log.totals

        def broken(job_id):  # type: ignore[no-untyped-def]
            totals = original(job_id)
            return None if totals is None else type(totals)(totals.actions, -1, -1)

        shell_log.totals = broken  # type: ignore[method-assign]
        # A CHECK on the counts makes the write fail inside the fenced transaction.
        admin = await asyncpg.connect(_admin_dsn())
        await admin.execute(
            "ALTER TABLE dev_jobs ADD CONSTRAINT fre1831_test_nonneg "
            "CHECK (agent_test_runs IS NULL OR agent_test_runs >= 0)"
        )
        try:
            job, row, captured = await _run(delivery, make_job, shell_log)
        finally:
            await admin.execute("ALTER TABLE dev_jobs DROP CONSTRAINT fre1831_test_nonneg")
            await admin.close()

        assert row["state"] == "succeeded"
        assert row["ended_at"] is not None
        assert (
            row["phase_seconds"] is None
        )  # the whole telemetry write rolled back to its savepoint
        assert [e for e in captured if e["event"] == "dev_job_telemetry_not_stored"]
        assert job.id


def _admin_dsn() -> str:
    from personal_agent.config import settings
    from personal_agent.llm_client.cost_tracker import _normalize_asyncpg_dsn

    return _normalize_asyncpg_dsn(settings.database_admin_url)
