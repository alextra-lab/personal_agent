"""``probe_services``: a helper tests the four backends through the reviewed script (FRE-1803).

The tool runs ``skills/service-health/scripts/probe_services.py all`` as a child with a fixed
argument list and no shell. These tests use fake scripts, or the real script against a port that
refuses connections. They never touch a production service.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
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
}


def _fake_script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake_probe.py"
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _use_script(monkeypatch: pytest.MonkeyPatch, script: Path) -> None:
    """Make the tool spawn ``script`` in place of the real probe, with the real environment."""
    real = service_probe._spawn_plan()
    plan = service_probe._SpawnPlan(
        argv=(sys.executable, "-I", str(script), "all"), env=real.env, cwd=str(script.parent)
    )
    monkeypatch.setattr(service_probe, "_spawn_plan", lambda: plan)


def _load_real_script() -> ModuleType:
    path = SKILLS_DIR / "service-health" / "scripts" / "probe_services.py"
    spec = importlib.util.spec_from_file_location("probe_services_script", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- the definition and the registry -----------------------------------------------------------


def test_the_tool_is_read_only_takes_no_parameter_and_is_skill_provided() -> None:
    assert probe_services_tool.name == "probe_services"
    assert probe_services_tool.parameters == []
    assert probe_services_tool.category == "read_only"
    assert probe_services_tool.skill_provided is True
    assert probe_services_tool.requires_approval is False
    assert probe_services_tool.allowed_modes == ["NORMAL", "ALERT", "DEGRADED"]
    assert probe_services_tool.error_codes == error_codes(ProbeServicesError)
    assert issubclass(ProbeServicesError, ToolError)


def test_the_governance_row_matches_the_definition_and_the_time_limits_fit() -> None:
    row = load_governance_config().tools["probe_services"]
    assert row.allowed_in_modes == ["NORMAL", "ALERT", "DEGRADED"]
    script = _load_real_script()
    # Worst case of the script: two socket waits of the script's limit for each of the four
    # services (psql runs for twice the limit; the others connect, then read).
    assert service_probe._TOTAL_TIMEOUT_S > 8 * script._TIMEOUT_S
    assert service_probe._TOTAL_TIMEOUT_S < probe_services_tool.timeout_seconds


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


# --- the spawn: who runs it, and with which environment (FRE-1732) ------------------------------

_GATEWAY_ENV = {
    "AGENT_DATABASE_URL": f"postgresql+asyncpg://agent:{_PASSWORD}@postgres:5432/db",
    "AGENT_ELASTICSEARCH_URL": "http://elasticsearch:9200",
    "AGENT_NEO4J_URI": "bolt://neo4j:7687",
    "AGENT_EVENT_BUS_REDIS_URL": "redis://redis:6379/0",
    "AGENT_NEO4J_PASSWORD": "other-gateway-secret-1",
    "AGENT_ANTHROPIC_API_KEY": "other-gateway-secret-2",
    "AGENT_R2_SECRET_ACCESS_KEY": "other-gateway-secret-3",
    "PYTHONPATH": "/somewhere",
    "LD_PRELOAD": "/evil.so",
    "LANG": "C.UTF-8",
}


@pytest.mark.parametrize("profile", ["cloud", "eval"])
def test_on_a_deployed_gateway_the_child_runs_as_the_script_account_with_only_the_four_names(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    for name, value in _GATEWAY_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(settings, "deployment_profile", profile)
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    plan = service_probe._spawn_plan()

    assert plan.argv[: len(SCRIPT_SETPRIV_ARGV)] == SCRIPT_SETPRIV_ARGV
    assert f"--reuid={SCRIPT_CHILD_UID}" in plan.argv
    assert f"--regid={SCRIPT_CHILD_GID}" in plan.argv
    assert plan.argv[-4:] == (
        sys.executable,
        "-I",
        "/app/skills/service-health/scripts/probe_services.py",
        "all",
    )
    assert plan.cwd == "/app"
    assert set(plan.env) <= _ENV_NAMES | {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"}
    assert _ENV_NAMES <= set(plan.env)
    for secret in ("other-gateway-secret-1", "other-gateway-secret-2", "other-gateway-secret-3"):
        assert secret not in json.dumps(plan.env)
    assert "PYTHONPATH" not in plan.env and "LD_PRELOAD" not in plan.env


@pytest.mark.parametrize("profile", ["cloud", "eval"])
def test_on_a_deployed_gateway_that_is_not_root_nothing_is_spawned(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    monkeypatch.setattr(settings, "deployment_profile", profile)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(ProbeServicesError) as caught:
        service_probe._spawn_plan()
    assert caught.value.code == "unavailable"
    assert caught.value.retryable is False


def test_on_local_the_child_has_the_same_minimal_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in _GATEWAY_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(settings, "deployment_profile", "local")

    plan = service_probe._spawn_plan()

    assert plan.argv[:2] == (sys.executable, "-I")
    assert plan.argv[-1] == "all"
    assert plan.argv[2] == str(
        SKILLS_DIR.parent / "skills/service-health/scripts/probe_services.py"
    )
    assert set(plan.env) <= _ENV_NAMES | {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"}
    assert "other-gateway-secret-1" not in json.dumps(plan.env)


@pytest.mark.asyncio
async def test_the_executor_spawns_without_a_shell_and_with_the_planned_environment(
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

    await probe_services_executor(ctx=_CTX)

    args, kwargs = spawn.call_args
    assert "/bin/bash" not in args and "-c" not in args
    assert kwargs["cwd"] == "/app"
    assert set(kwargs["env"]) <= _ENV_NAMES | {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"}
    assert "AGENT_NEO4J_PASSWORD" not in kwargs["env"]


@pytest.mark.parametrize("profile", ["cloud", "local"])
def test_a_script_that_bash_does_not_list_is_not_started(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    from personal_agent.tools.primitives import bash as bash_module

    monkeypatch.setattr(settings, "deployment_profile", profile)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(bash_module, "_SCRIPT_CREDENTIAL_NAMES", {})
    with pytest.raises(ProbeServicesError) as caught:
        service_probe._spawn_plan()
    assert caught.value.code == "unavailable"
    assert caught.value.retryable is False


# --- the result ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_four_ok_gives_four_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = (
        "import sys\n"
        + "".join(f"print('{n}: ok {n} answered')\n" for n in _SERVICES)
        + "sys.exit(0)\n"
    )
    _use_script(monkeypatch, _fake_script(tmp_path, body))

    result = await probe_services_executor(ctx=_CTX)

    assert result["all_ok"] is True
    assert result["services"] == [
        {"name": n, "ok": True, "detail": f"{n} answered"} for n in _SERVICES
    ]


@pytest.mark.asyncio
async def test_one_failing_service_is_a_failed_entry_next_to_three_good_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: exit 1 is a normal result. The other three entries are still there."""
    body = (
        "import sys\n"
        "print('postgres: ok connected, SELECT 1 returned 1')\n"
        "print('elasticsearch: ok cluster status yellow')\n"
        "print('neo4j: FAIL cannot connect to http://neo4j:7474/: refused')\n"
        "print('redis: ok redis:6379 answered PONG')\n"
        "sys.exit(1)\n"
    )
    _use_script(monkeypatch, _fake_script(tmp_path, body))

    result = await probe_services_executor(ctx=_CTX)

    services = {s["name"]: s for s in result["services"]}  # type: ignore[attr-defined]
    assert list(services) == _SERVICES
    assert [services[n]["ok"] for n in _SERVICES] == [True, True, False, True]
    assert "cannot connect" in str(services["neo4j"]["detail"])
    assert result["all_ok"] is False


@pytest.mark.asyncio
async def test_a_service_with_no_line_is_a_failed_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "import sys\nprint('postgres: ok fine')\nsys.exit(1)\n"
    _use_script(monkeypatch, _fake_script(tmp_path, body))

    result = await probe_services_executor(ctx=_CTX)

    services = result["services"]
    assert isinstance(services, list) and len(services) == 4
    assert [s["ok"] for s in services] == [True, False, False, False]


@pytest.mark.asyncio
async def test_an_exit_code_of_2_or_a_crash_is_a_tool_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "import sys\nprint('usage problem', file=sys.stderr)\nsys.exit(2)\n"
    _use_script(monkeypatch, _fake_script(tmp_path, body))

    with pytest.raises(ProbeServicesError) as caught:
        await probe_services_executor(ctx=_CTX)

    assert caught.value.code == "bad_output"
    assert caught.value.next_action.strip()


@pytest.mark.asyncio
async def test_a_script_that_hangs_is_killed_and_is_a_clear_tool_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "pid"
    body = f"import os, time\nopen({str(marker)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n"
    _use_script(monkeypatch, _fake_script(tmp_path, body))
    monkeypatch.setattr(service_probe, "_TOTAL_TIMEOUT_S", 1.0)

    with pytest.raises(ProbeServicesError) as caught:
        await probe_services_executor(ctx=_CTX)

    assert caught.value.code == "timeout"
    assert caught.value.retryable is True
    assert "did not finish" in caught.value.message
    assert caught.value.next_action.strip()
    pid = int(marker.read_text())
    await asyncio.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_a_cancelled_call_kills_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "pid"
    body = f"import os, time\nopen({str(marker)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n"
    _use_script(monkeypatch, _fake_script(tmp_path, body))

    task = asyncio.create_task(probe_services_executor(ctx=_CTX))
    for _ in range(100):
        if marker.exists() and marker.read_text():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    pid = int(marker.read_text())
    await asyncio.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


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
    assert not any(s["ok"] for s in services)
    assert _PASSWORD not in json.dumps(result)
    assert _PASSWORD not in repr(records)


@pytest.mark.asyncio
async def test_a_script_line_with_user_information_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A defence in depth: the tool cleans the lines, whatever the script prints."""
    monkeypatch.setenv("AGENT_DATABASE_URL", f"postgresql://agent:{_PASSWORD}@postgres/db")
    body = (
        "import sys\n"
        f"print('postgres: FAIL cannot connect to postgresql://agent:{_PASSWORD}@postgres/db')\n"
        f"print('elasticsearch: FAIL the word {_PASSWORD} alone')\n"
        "print('neo4j: ok fine')\n"
        "print('redis: ok fine')\n"
        "sys.exit(1)\n"
    )
    _use_script(monkeypatch, _fake_script(tmp_path, body))

    result = await probe_services_executor(ctx=_CTX)

    assert _PASSWORD not in json.dumps(result)
    assert "postgresql://***@postgres/db" in json.dumps(result)


@pytest.mark.asyncio
async def test_a_percent_encoded_password_is_redacted_in_both_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The URL holds ``p%40ss%2Fw0rd``. A line can echo it raw or decoded."""
    monkeypatch.setenv("AGENT_DATABASE_URL", "postgresql://agent:p%40ss%2Fw0rd@postgres/db")
    body = (
        "import sys\n"
        "print('postgres: FAIL bad login p%40ss%2Fw0rd')\n"
        "print('elasticsearch: FAIL bad login p@ss/w0rd')\n"
        "print('neo4j: ok fine')\n"
        "print('redis: ok fine')\n"
        "sys.exit(1)\n"
    )
    _use_script(monkeypatch, _fake_script(tmp_path, body))

    result = await probe_services_executor(ctx=_CTX)

    text = json.dumps(result)
    assert "p%40ss%2Fw0rd" not in text and "p@ss/w0rd" not in text


@pytest.mark.asyncio
async def test_an_error_from_a_failed_script_holds_no_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_DATABASE_URL", f"postgresql://agent:{_PASSWORD}@postgres/db")
    body = (
        "import sys\n"
        f"print('boom postgresql://agent:{_PASSWORD}@postgres/db', file=sys.stderr)\n"
        "sys.exit(3)\n"
    )
    _use_script(monkeypatch, _fake_script(tmp_path, body))

    with pytest.raises(ProbeServicesError) as caught:
        await probe_services_executor(ctx=_CTX)

    assert _PASSWORD not in caught.value.message
    assert _PASSWORD not in caught.value.next_action


def test_a_script_that_cannot_start_is_a_typed_error() -> None:
    with patch.object(asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("no exec"))):
        with pytest.raises(ProbeServicesError) as caught:
            asyncio.run(probe_services_executor(ctx=_CTX))
    assert caught.value.code == "unavailable"
