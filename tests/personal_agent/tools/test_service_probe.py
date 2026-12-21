"""``probe_services``: a helper tests the four backends through the reviewed script (FRE-1803).

The tool starts one child for each service: ``probe_services.py <service>``, with a fixed
argument list and no shell. These tests use fake scripts, or the real script against a port that
refuses connections. They never touch a production service.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr
from tests._helpers.log_capture import capture_log_records

from personal_agent.config import settings
from personal_agent.config.governance_loader import load_governance_config
from personal_agent.orchestrator.skills import SKILLS_DIR
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools import service_probe
from personal_agent.tools.contract import ToolError, error_codes
from personal_agent.tools.primitives.bash import (
    SCRIPT_CHILD_GID,
    SCRIPT_CHILD_UID,
    SCRIPT_SETPRIV_ARGV,
)
from personal_agent.tools.service_probe import (
    ProbeServicesError,
    probe_services_executor,
    probe_services_tool,
)

_CTX = TraceContext.new_trace()
_SERVICES = ["postgres", "elasticsearch", "neo4j", "redis"]
# A made-up password. It must never reach a result, an error or a log event (AC-3).
_PASSWORD = "seeded-pw-Zq83kLm"
_ENV_NAMES = {
    "AGENT_DATABASE_URL",
    "AGENT_ELASTICSEARCH_URL",
    "AGENT_NEO4J_URI",
    "AGENT_EVENT_BUS_REDIS_URL",
    "AGENT_EVENT_BUS_REDIS_PASSWORD",
}
# FRE-1915: a made-up Redis password. It is a name of its own, not part of the URL.
_REDIS_PASSWORD = "seeded-redis-pw-Tq7x91"
_CHILD_ENV_EXTRA = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"}


def _fake_script(tmp_path: Path, per_service: Mapping[str, str] | None = None) -> Path:
    """Write a fake probe. ``per_service`` maps a service to Python statements for its child.

    A service with no entry prints an ``ok`` line, as the real script does.
    """
    parts = ["import os, subprocess, sys, time", "svc = sys.argv[1]"]
    for name, body in (per_service or {}).items():
        parts.append(f"if svc == {name!r}:\n{textwrap.indent(textwrap.dedent(body), '    ')}")
    parts.append("print(f'{svc}: ok {svc} answered')")
    path = tmp_path / "fake_probe.py"
    path.write_text("\n".join(parts) + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _use_script(monkeypatch: pytest.MonkeyPatch, script: Path) -> None:
    """Make the tool spawn ``script <service>`` in place of the real probe."""
    monkeypatch.setattr(settings, "deployment_profile", "local")
    real_plan = service_probe._spawn_plan

    def plan(service: str, *, trace_id: str) -> service_probe._SpawnPlan:
        real = real_plan(service, trace_id=trace_id)
        return service_probe._SpawnPlan(
            argv=(sys.executable, "-I", str(script), service),
            env=real.env,
            cwd=str(script.parent),
        )

    monkeypatch.setattr(service_probe, "_spawn_plan", plan)


def _statuses(result: Mapping[str, object]) -> dict[str, str]:
    services = result["services"]
    assert isinstance(services, list)
    return {s["name"]: s["status"] for s in services}


def _load_real_script() -> ModuleType:
    path = SKILLS_DIR / "service-health" / "scripts" / "probe_services.py"
    spec = importlib.util.spec_from_file_location("probe_services_script", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


# --- the definition and the registry -----------------------------------------------------------


def test_the_tool_is_read_only_takes_no_parameter_and_is_skill_provided() -> None:
    assert probe_services_tool.name == "probe_services"
    assert probe_services_tool.parameters == []
    assert probe_services_tool.category == "read_only"
    assert probe_services_tool.skill_provided is True
    assert probe_services_tool.requires_approval is False
    assert probe_services_tool.allowed_modes == ["NORMAL", "ALERT", "DEGRADED"]
    assert probe_services_tool.error_codes == error_codes(ProbeServicesError)
    assert error_codes(ProbeServicesError) == {"unavailable", "bad_output"}
    assert issubclass(ProbeServicesError, ToolError)


def test_the_governance_row_matches_the_definition_and_the_time_limits_fit() -> None:
    row = load_governance_config().tools["probe_services"]
    assert row.allowed_in_modes == ["NORMAL", "ALERT", "DEGRADED"]
    script = _load_real_script()
    # Worst case of the script for one service: psql runs for twice the script's limit, and the
    # others connect, then read. The four children run at the same time.
    assert service_probe._CHILD_TIMEOUT_S > 2 * script._TIMEOUT_S
    assert service_probe._CHILD_TIMEOUT_S <= 15.0
    assert service_probe._CHILD_TIMEOUT_S < probe_services_tool.timeout_seconds


def test_a_general_helper_holds_the_tool_and_a_researcher_does_not() -> None:
    from personal_agent.orchestrator.worker_types import (
        WORKER_TYPES,
        WorkerType,
        worker_types_declaring,
    )

    assert "probe_services" in WORKER_TYPES[WorkerType.GENERAL].tools
    assert "probe_services" not in WORKER_TYPES[WorkerType.RESEARCHER].tools
    assert worker_types_declaring("probe_services") == (WorkerType.GENERAL,)


def test_the_sub_agent_grant_names_a_reason() -> None:
    decision = load_governance_config().sub_agent_tools["probe_services"]
    assert decision.granted is True
    assert decision.reason.strip()
    assert "eval" in decision.reason  # what happens on eval is said, not implied
    # Who gets the tool: the main model after the skill, and among helpers only `general`.
    assert "service-health" in decision.reason
    assert "main model" in decision.reason


def test_the_tool_guide_row_names_the_main_model_and_the_general_helper() -> None:
    guide = (SKILLS_DIR.parent / "docs/reference/TOOL_INTEGRATION_GUIDE.md").read_text()
    row = next(ln for ln in guide.splitlines() if ln.startswith("| `probe_services`"))
    assert "main model" in row and "`general`" in row


# --- the spawn: who runs it, and with which environment (FRE-1732) ------------------------------

_GATEWAY_ENV = {
    "AGENT_DATABASE_URL": f"postgresql+asyncpg://agent:{_PASSWORD}@postgres:5432/db",
    "AGENT_ELASTICSEARCH_URL": "http://elasticsearch:9200",
    "AGENT_NEO4J_URI": "bolt://neo4j:7687",
    "AGENT_EVENT_BUS_REDIS_URL": "redis://redis:6379/0",
    "AGENT_EVENT_BUS_REDIS_PASSWORD": _REDIS_PASSWORD,
    "AGENT_NEO4J_PASSWORD": "other-gateway-secret-1",
    "AGENT_ANTHROPIC_API_KEY": "other-gateway-secret-2",
    "AGENT_R2_SECRET_ACCESS_KEY": "other-gateway-secret-3",
    "PYTHONPATH": "/somewhere",
    "LD_PRELOAD": "/evil.so",
    "LANG": "C.UTF-8",
}


@pytest.mark.parametrize("profile", ["cloud", "eval"])
@pytest.mark.parametrize("service", _SERVICES)
def test_on_a_deployed_gateway_the_child_runs_as_the_script_account_with_only_its_five_names(
    monkeypatch: pytest.MonkeyPatch, profile: str, service: str
) -> None:
    for name, value in _GATEWAY_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(settings, "deployment_profile", profile)
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    plan = service_probe._spawn_plan(service, trace_id="t")

    assert plan.argv[: len(SCRIPT_SETPRIV_ARGV)] == SCRIPT_SETPRIV_ARGV
    assert f"--reuid={SCRIPT_CHILD_UID}" in plan.argv
    assert f"--regid={SCRIPT_CHILD_GID}" in plan.argv
    assert plan.argv[-4:] == (
        sys.executable,
        "-I",
        "/app/skills/service-health/scripts/probe_services.py",
        service,
    )
    assert plan.cwd == "/app"
    assert set(plan.env) <= _ENV_NAMES | _CHILD_ENV_EXTRA
    # FRE-361: the gateway's Elasticsearch URL names the raw cluster, which answers 401 to a client with
    # no user. The child does not get it: the script probes `es-read:9200`, whose proxy adds the credential.
    assert _ENV_NAMES - {"AGENT_ELASTICSEARCH_URL"} <= set(plan.env)
    assert "AGENT_ELASTICSEARCH_URL" not in plan.env
    for secret in ("other-gateway-secret-1", "other-gateway-secret-2", "other-gateway-secret-3"):
        assert secret not in json.dumps(plan.env)
    assert "PYTHONPATH" not in plan.env and "LD_PRELOAD" not in plan.env
    assert plan.env["PATH"].startswith("/app/.venv/bin")  # the fixed container PATH


@pytest.mark.parametrize("profile", ["cloud", "eval"])
def test_on_a_deployed_gateway_that_is_not_root_nothing_is_spawned(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    monkeypatch.setattr(settings, "deployment_profile", profile)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with capture_log_records() as records:
        with pytest.raises(ProbeServicesError) as caught:
            service_probe._spawn_plan("postgres", trace_id="trace-abc")
    assert caught.value.code == "unavailable"
    assert caught.value.retryable is False
    event = next(r for r in records if r.get("event") == "probe_services_isolation_unavailable")
    assert event["trace_id"] == "trace-abc"


def test_on_local_the_child_has_the_same_minimal_environment_and_the_process_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in _GATEWAY_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PATH", "/opt/pg/bin:/usr/bin")
    monkeypatch.setattr(settings, "deployment_profile", "local")

    plan = service_probe._spawn_plan("redis", trace_id="t")

    assert plan.argv[:2] == (sys.executable, "-I")
    assert plan.argv[-1] == "redis"
    assert plan.argv[2] == str(
        SKILLS_DIR.parent / "skills/service-health/scripts/probe_services.py"
    )
    assert set(plan.env) <= _ENV_NAMES | _CHILD_ENV_EXTRA
    assert "other-gateway-secret-1" not in json.dumps(plan.env)
    assert plan.env["PATH"] == "/opt/pg/bin:/usr/bin"


_SETTINGS_URLS = {
    "database_url": "postgresql+asyncpg://app:settings-pw-91@settings-db:5432/app",
    "elasticsearch_url": "http://settings-es:9200",
    "neo4j_uri": "bolt://settings-neo:7687",
    "event_bus_redis_url": "redis://settings-redis:6379/0",
    "event_bus_redis_password": SecretStr(_REDIS_PASSWORD),
}


def _clear_probe_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    for attr, value in _SETTINGS_URLS.items():
        monkeypatch.setattr(settings, attr, value)


def test_on_local_the_names_that_the_process_lacks_come_from_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dev run with default settings tests the services that the app uses."""
    _clear_probe_env(monkeypatch)
    monkeypatch.setenv("AGENT_ELASTICSEARCH_URL", "http://from-env:9200")
    monkeypatch.setattr(settings, "deployment_profile", "local")

    plan = service_probe._spawn_plan("postgres", trace_id="t")

    assert plan.env["AGENT_DATABASE_URL"] == _SETTINGS_URLS["database_url"]
    assert plan.env["AGENT_NEO4J_URI"] == _SETTINGS_URLS["neo4j_uri"]
    assert plan.env["AGENT_EVENT_BUS_REDIS_URL"] == _SETTINGS_URLS["event_bus_redis_url"]
    # A SecretStr prints as asterisks. The child gets the value, not the mask.
    assert plan.env["AGENT_EVENT_BUS_REDIS_PASSWORD"] == _REDIS_PASSWORD
    assert plan.env["AGENT_ELASTICSEARCH_URL"] == "http://from-env:9200"  # the process wins
    # Nothing else of settings reaches the child.
    assert set(plan.env) <= _ENV_NAMES | _CHILD_ENV_EXTRA


@pytest.mark.parametrize("profile", ["cloud", "eval"])
def test_on_a_deployed_gateway_a_missing_name_is_not_filled_from_settings(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    _clear_probe_env(monkeypatch)
    monkeypatch.setattr(settings, "deployment_profile", profile)
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    plan = service_probe._spawn_plan("postgres", trace_id="t")

    assert not _ENV_NAMES & set(plan.env)


def test_on_local_a_password_from_settings_is_redacted_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_probe_env(monkeypatch)
    monkeypatch.setattr(settings, "deployment_profile", "local")

    cleaned = service_probe._clean("login failed for settings-pw-91")

    assert cleaned == "login failed for ***"


@pytest.mark.parametrize("profile", ["cloud", "local"])
def test_a_script_that_bash_does_not_list_is_not_started(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    from personal_agent.tools.primitives import bash as bash_module

    monkeypatch.setattr(settings, "deployment_profile", profile)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(bash_module, "_SCRIPT_CREDENTIAL_NAMES", {})
    with pytest.raises(ProbeServicesError) as caught:
        service_probe._spawn_plan("postgres", trace_id="t")
    assert caught.value.code == "unavailable"
    assert caught.value.retryable is False


@pytest.mark.asyncio
async def test_the_executor_starts_four_children_without_a_shell_each_in_its_own_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in _GATEWAY_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(settings, "deployment_profile", "cloud")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    proc = MagicMock()
    proc.returncode = 0
    lines = "".join(f"{name}: ok fine\n" for name in _SERVICES)
    proc.communicate = AsyncMock(return_value=(lines.encode(), b""))
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    result = await probe_services_executor(ctx=_CTX)

    assert spawn.await_count == 4
    assert sorted(call.args[-1] for call in spawn.call_args_list) == sorted(_SERVICES)
    for call in spawn.call_args_list:
        assert "/bin/bash" not in call.args and "-c" not in call.args
        assert call.kwargs["start_new_session"] is True
        assert call.kwargs["cwd"] == "/app"
        assert set(call.kwargs["env"]) <= _ENV_NAMES | _CHILD_ENV_EXTRA
        assert "AGENT_NEO4J_PASSWORD" not in call.kwargs["env"]
    assert result["all_ok"] is True


# --- the result ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_four_ok_gives_four_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_script(monkeypatch, _fake_script(tmp_path))

    result = await probe_services_executor(ctx=_CTX)

    assert result["all_ok"] is True
    assert result["services"] == [
        {"name": n, "status": "ok", "detail": f"{n} answered"} for n in _SERVICES
    ]


@pytest.mark.asyncio
async def test_one_failing_service_is_a_failed_entry_next_to_three_good_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: exit 1 is a normal result. The other three entries are still there."""
    body = "print('neo4j: FAIL cannot connect to http://neo4j:7474/: refused')\nsys.exit(1)\n"
    _use_script(monkeypatch, _fake_script(tmp_path, {"neo4j": body}))

    result = await probe_services_executor(ctx=_CTX)

    assert _statuses(result) == {
        "postgres": "ok",
        "elasticsearch": "ok",
        "neo4j": "failed",
        "redis": "ok",
    }
    services = result["services"]
    assert isinstance(services, list)
    assert "cannot connect" in services[2]["detail"]
    assert result["all_ok"] is False


@pytest.mark.asyncio
async def test_a_child_that_crashes_is_not_tested_and_the_other_three_stay_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "raise RuntimeError('boom in the probe')\n"
    _use_script(monkeypatch, _fake_script(tmp_path, {"postgres": body}))

    result = await probe_services_executor(ctx=_CTX)

    assert _statuses(result) == {
        "postgres": "not_tested",
        "elasticsearch": "ok",
        "neo4j": "ok",
        "redis": "ok",
    }
    services = result["services"]
    assert isinstance(services, list)
    assert "RuntimeError: boom in the probe" in services[0]["detail"]  # last line of the traceback
    assert result["all_ok"] is False


@pytest.mark.asyncio
async def test_a_child_with_another_exit_code_or_no_line_is_not_tested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    per_service = {
        "postgres": "print('usage problem', file=sys.stderr)\nsys.exit(2)\n",
        "elasticsearch": "sys.exit(0)\n",  # exit 0 and no line
        "neo4j": "print('redis: ok wrong service')\nsys.exit(0)\n",  # a line of another service
    }
    _use_script(monkeypatch, _fake_script(tmp_path, per_service))

    result = await probe_services_executor(ctx=_CTX)

    assert _statuses(result) == {
        "postgres": "not_tested",
        "elasticsearch": "not_tested",
        "neo4j": "not_tested",
        "redis": "ok",
    }


def _real_setup_failure_details() -> list[str]:
    """Run the real script into its three setup failures and return the text after ``FAIL``.

    A missing variable, a missing ``psql`` and a bad port. If the script changes a text, the
    test below fails, so the tool cannot go on mapping a text that no longer exists.
    """
    script = _load_real_script()
    lines: list[str] = []
    cases = [
        ({}, None),
        ({"AGENT_DATABASE_URL": "postgresql://u:p@h/db"}, FileNotFoundError),
        ({"AGENT_DATABASE_URL": "postgresql://u:p@h:99999999/db"}, None),
    ]
    for env, missing in cases:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            if missing is None:
                script.main(["postgres"], env)
            else:
                with patch.object(script.subprocess, "run", side_effect=missing):
                    script.main(["postgres"], env)
        line = buffer.getvalue().strip()
        assert line.startswith("postgres: FAIL "), line
        lines.append(line.removeprefix("postgres: FAIL "))
    return lines


@pytest.mark.asyncio
async def test_a_setup_failure_of_the_script_is_not_tested_and_a_real_failure_stays_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The script prints FAIL when it never contacted the service. That is not a failed service."""
    missing_variable, missing_psql, bad_port = _real_setup_failure_details()
    per_service = {
        "postgres": "print('postgres: FAIL cannot connect to postgres:5432: refused')\nsys.exit(1)\n",
        "elasticsearch": f"print('elasticsearch: FAIL ' + {missing_variable!r})\nsys.exit(1)\n",
        "neo4j": f"print('neo4j: FAIL ' + {missing_psql!r})\nsys.exit(1)\n",
        "redis": f"print('redis: FAIL ' + {bad_port!r})\nsys.exit(1)\n",
    }
    _use_script(monkeypatch, _fake_script(tmp_path, per_service))

    result = await probe_services_executor(ctx=_CTX)

    assert _statuses(result) == {
        "postgres": "failed",
        "elasticsearch": "not_tested",
        "neo4j": "not_tested",
        "redis": "not_tested",
    }
    services = result["services"]
    assert isinstance(services, list)
    # A helper has no shell, so the advice about "no pipe or &&" is not passed on.
    assert services[1]["detail"] == "AGENT_DATABASE_URL is not set in this environment"
    assert "pipe" not in json.dumps(result)


@pytest.mark.asyncio
async def test_a_child_that_hangs_is_failed_and_the_other_three_results_are_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_script(monkeypatch, _fake_script(tmp_path, {"redis": "time.sleep(60)\n"}))
    # Three Python starts must finish well inside the limit, also on a loaded machine.
    monkeypatch.setattr(service_probe, "_CHILD_TIMEOUT_S", 5.0)

    result = await probe_services_executor(ctx=_CTX)

    assert _statuses(result) == {
        "postgres": "ok",
        "elasticsearch": "ok",
        "neo4j": "ok",
        "redis": "failed",
    }
    services = result["services"]
    assert isinstance(services, list)
    assert "no answer within" in services[3]["detail"]


@pytest.mark.asyncio
async def test_all_four_children_crashing_is_a_tool_error_with_the_last_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "raise RuntimeError('every probe broke')\n"
    per_service = {name: body for name in _SERVICES}
    _use_script(monkeypatch, _fake_script(tmp_path, per_service))

    with pytest.raises(ProbeServicesError) as caught:
        await probe_services_executor(ctx=_CTX)

    assert caught.value.code == "bad_output"
    assert caught.value.retryable is False
    assert "every probe broke" in caught.value.message
    assert caught.value.next_action.strip()


@pytest.mark.asyncio
async def test_no_child_that_can_start_is_a_tool_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "deployment_profile", "local")
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("no exec"))
    )
    with pytest.raises(ProbeServicesError) as caught:
        await probe_services_executor(ctx=_CTX)
    assert caught.value.code == "unavailable"


@pytest.mark.asyncio
async def test_one_child_that_cannot_start_is_not_tested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_script(monkeypatch, _fake_script(tmp_path))
    real = asyncio.create_subprocess_exec

    async def flaky(*args: str, **kwargs: object) -> asyncio.subprocess.Process:
        if args[-1] == "neo4j":
            raise OSError("fork failed")
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", flaky)

    result = await probe_services_executor(ctx=_CTX)

    assert _statuses(result)["neo4j"] == "not_tested"
    assert [s for n, s in _statuses(result).items() if n != "neo4j"] == ["ok"] * 3


# --- the end of the children: the whole process group -------------------------------------------

_GRANDCHILD = """
pidfile = os.environ.get("GRANDCHILD_PIDFILE", "")
sub = subprocess.Popen(
    [sys.executable, "-c",
     "import os, time\\nopen(" + repr(pidfile) + ", 'w').write(str(os.getpid()))\\ntime.sleep(60)"]
)
time.sleep(60)
"""


async def _wait_for_file(path: Path) -> int:
    for _ in range(200):
        if path.exists() and path.read_text():
            return int(path.read_text())
        await asyncio.sleep(0.05)
    raise AssertionError(f"{path} was not written")


@pytest.mark.asyncio
async def test_a_timeout_kills_the_grandchild_of_the_child_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pidfile = tmp_path / "grandchild.pid"
    monkeypatch.setenv("GRANDCHILD_PIDFILE", str(pidfile))
    _use_script(monkeypatch, _fake_script(tmp_path, {"postgres": _GRANDCHILD}))
    monkeypatch.setattr(service_probe, "_CHILD_TIMEOUT_S", 5.0)
    # The fake script reads the pidfile name from the environment of the child.
    real_plan = service_probe._spawn_plan

    def plan(service: str, *, trace_id: str) -> service_probe._SpawnPlan:
        found = real_plan(service, trace_id=trace_id)
        return service_probe._SpawnPlan(
            argv=found.argv, env={**found.env, "GRANDCHILD_PIDFILE": str(pidfile)}, cwd=found.cwd
        )

    monkeypatch.setattr(service_probe, "_spawn_plan", plan)

    result = await probe_services_executor(ctx=_CTX)

    assert _statuses(result)["postgres"] == "failed"
    pid = await _wait_for_file(pidfile)
    await asyncio.sleep(0.2)
    assert _gone(pid)


@pytest.mark.asyncio
async def test_a_cancel_kills_all_four_groups_and_stays_a_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pidfiles = {name: tmp_path / f"{name}.pid" for name in _SERVICES}
    per_service = {
        name: (
            f"open({str(pidfiles[name])!r}, 'w').write(str(os.getpid()))\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "time.sleep(60)\n"
        )
        for name in _SERVICES
    }
    _use_script(monkeypatch, _fake_script(tmp_path, per_service))

    task = asyncio.create_task(probe_services_executor(ctx=_CTX))
    pids = [await _wait_for_file(path) for path in pidfiles.values()]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.sleep(0.3)
    assert all(_gone(pid) for pid in pids)


@pytest.mark.asyncio
async def test_killing_a_group_that_is_already_gone_does_not_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = MagicMock()
    proc.pid = 2**22 + 12345  # no such process group
    monkeypatch.setattr(os, "killpg", MagicMock(side_effect=ProcessLookupError))
    service_probe._kill_group(proc)  # must not raise


# --- AC-3: no password and no URL with user information -----------------------------------------


@pytest.mark.asyncio
async def test_a_made_up_password_never_reaches_a_result_an_error_or_a_log_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real script, with every service refusing the connection."""
    monkeypatch.setattr(settings, "deployment_profile", "local")
    monkeypatch.setenv(
        "AGENT_DATABASE_URL", f"postgresql+asyncpg://agent:{_PASSWORD}@127.0.0.1:1/db"
    )
    monkeypatch.setenv("AGENT_ELASTICSEARCH_URL", f"http://agent:{_PASSWORD}@127.0.0.1:1")
    monkeypatch.setenv("AGENT_NEO4J_URI", f"bolt://neo4j:{_PASSWORD}@neo4j-absent.invalid:1")
    monkeypatch.setenv("AGENT_EVENT_BUS_REDIS_URL", f"redis://:{_PASSWORD}@127.0.0.1:1/0")

    with capture_log_records() as records:
        result = await probe_services_executor(ctx=_CTX)

    services = result["services"]
    assert isinstance(services, list)
    assert [s["name"] for s in services] == _SERVICES
    assert all(s["status"] != "ok" for s in services)
    assert _PASSWORD not in json.dumps(result)
    assert _PASSWORD not in repr(records)


@pytest.mark.asyncio
async def test_a_script_line_with_user_information_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A defence in depth: the tool cleans the lines, whatever the script prints."""
    monkeypatch.setenv("AGENT_DATABASE_URL", f"postgresql://agent:{_PASSWORD}@postgres/db")
    per_service = {
        "postgres": (
            f"print('postgres: FAIL cannot connect to postgresql://agent:{_PASSWORD}@postgres/db')\n"
            "sys.exit(1)\n"
        ),
        "elasticsearch": f"print('elasticsearch: FAIL the word {_PASSWORD} alone')\nsys.exit(1)\n",
    }
    _use_script(monkeypatch, _fake_script(tmp_path, per_service))

    result = await probe_services_executor(ctx=_CTX)

    assert _PASSWORD not in json.dumps(result)
    assert "postgresql://***@postgres/db" in json.dumps(result)


@pytest.mark.asyncio
async def test_a_percent_encoded_password_is_redacted_in_both_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The URL holds ``p%40ss%2Fw0rd``. A line can echo it raw or decoded."""
    monkeypatch.setenv("AGENT_DATABASE_URL", "postgresql://agent:p%40ss%2Fw0rd@postgres/db")
    per_service = {
        "postgres": "print('postgres: FAIL bad login p%40ss%2Fw0rd')\nsys.exit(1)\n",
        "elasticsearch": "print('elasticsearch: FAIL bad login p@ss/w0rd')\nsys.exit(1)\n",
    }
    _use_script(monkeypatch, _fake_script(tmp_path, per_service))

    result = await probe_services_executor(ctx=_CTX)

    text = json.dumps(result)
    assert "p%40ss%2Fw0rd" not in text and "p@ss/w0rd" not in text


@pytest.mark.parametrize("configured", [True, False])
def test_a_password_with_a_raw_at_sign_leaves_no_part_behind(
    monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    """``p@ss`` in ``user:p@ss@host``: the user information ends at the last ``@``.

    With the URL configured, the secret goes first. With no URL known, the pattern alone must
    match up to the last ``@`` before the host.
    """
    if configured:
        monkeypatch.setenv("AGENT_DATABASE_URL", "postgresql://agent:p@ss@postgres/db")
    else:
        monkeypatch.delenv("AGENT_DATABASE_URL", raising=False)

    cleaned = service_probe._clean("cannot connect to postgresql://agent:p@ss@postgres/db")

    assert cleaned == "cannot connect to postgresql://***@postgres/db"
    assert "ss" not in cleaned.replace("postgres", "")


@pytest.mark.asyncio
async def test_an_error_line_of_a_crashed_child_holds_no_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_DATABASE_URL", f"postgresql://agent:{_PASSWORD}@postgres/db")
    body = (
        f"print('boom postgresql://agent:{_PASSWORD}@postgres/db', file=sys.stderr)\nsys.exit(3)\n"
    )
    _use_script(monkeypatch, _fake_script(tmp_path, {"postgres": body}))

    result = await probe_services_executor(ctx=_CTX)

    assert _statuses(result)["postgres"] == "not_tested"
    assert _PASSWORD not in json.dumps(result)


@pytest.mark.asyncio
async def test_an_error_when_all_crash_holds_no_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_DATABASE_URL", f"postgresql://agent:{_PASSWORD}@postgres/db")
    body = (
        f"print('boom postgresql://agent:{_PASSWORD}@postgres/db', file=sys.stderr)\nsys.exit(3)\n"
    )
    _use_script(monkeypatch, _fake_script(tmp_path, {name: body for name in _SERVICES}))

    with pytest.raises(ProbeServicesError) as caught:
        await probe_services_executor(ctx=_CTX)

    assert _PASSWORD not in caught.value.message
    assert _PASSWORD not in caught.value.next_action


# --- the skill: what a helper can and cannot do --------------------------------------------------

_SKILL_DIR = SKILLS_DIR / "service-health"


def test_the_tempo_limit_is_in_the_body_and_not_only_in_the_bash_file() -> None:
    body = (_SKILL_DIR / "SKILL.md").read_text()
    reference = (_SKILL_DIR / "references" / "bash-probes.md").read_text()
    sentence = "say that Tempo was not probed"
    assert sentence in body
    assert sentence not in reference


def test_the_skill_names_no_fixed_number_of_seconds_for_a_hanging_service() -> None:
    """The script ends psql after 10 s and the tool ends a child after 15 s: the text says neither."""
    body = (_SKILL_DIR / "SKILL.md").read_text()
    assert "15 seconds" not in body and "10 seconds" not in body
    assert "no answer within" in body


# --- FRE-1915: the Redis password has its own name, and no line shows it -------------------------


def test_the_redis_password_of_the_environment_is_redacted_in_a_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a gateway the password comes from the environment, in no URL. A line that echoes it is cut."""
    monkeypatch.setattr(settings, "deployment_profile", "cloud")
    monkeypatch.setenv("AGENT_EVENT_BUS_REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("AGENT_EVENT_BUS_REDIS_PASSWORD", _REDIS_PASSWORD)

    assert (
        service_probe._clean(f"redis: refused {_REDIS_PASSWORD} here") == "redis: refused *** here"
    )


@pytest.mark.asyncio
async def test_the_real_script_never_prints_the_redis_password_even_when_the_server_echoes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that echoes its input is the worst case. The script and the tool both cut it."""
    import socket
    import threading

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(4096).decode(errors="replace")
                conn.sendall(f"-ERR bad login {data}\r\n-NOAUTH x\r\n".encode())

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(settings, "deployment_profile", "local")
    monkeypatch.setenv(
        "AGENT_EVENT_BUS_REDIS_URL", f"redis://127.0.0.1:{server.getsockname()[1]}/0"
    )
    monkeypatch.setenv("AGENT_EVENT_BUS_REDIS_PASSWORD", _REDIS_PASSWORD)
    try:
        with capture_log_records() as records:
            result = await probe_services_executor(ctx=_CTX)
    finally:
        server.close()

    redis_entry = next(s for s in result["services"] if s["name"] == "redis")  # type: ignore[attr-defined]
    assert redis_entry["status"] == "failed"
    assert _REDIS_PASSWORD not in json.dumps(result)
    assert _REDIS_PASSWORD not in repr(records)
