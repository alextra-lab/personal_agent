"""Root conftest — applies across the entire test suite.

Auto-skip logic for @pytest.mark.requires_llm_server:
  Reads models.yaml at collection time to find the primary model's endpoint.
  - Local model: skips if the endpoint is not reachable (e.g. no LM Studio on VPS).
  - Cloud model: skips if the API key env-var for that provider is not set.
"""

from __future__ import annotations

# FRE-375: Set test-stack URIs before any module import triggers get_settings().
# This ensures all module-level "settings = get_settings()" calls (e.g. service.py:46)
# resolve to the test configuration rather than prod defaults.
# setdefault is used so individual tests or CI pipelines can override by setting
# env vars before running pytest.
import os
import sys
import warnings

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("AGENT_NEO4J_URI", "bolt://localhost:7688")
os.environ.setdefault("AGENT_ELASTICSEARCH_URL", "http://localhost:9201")
# FRE-819: the ADR-0112 AC-1 owner-storage-allowlist guard fires whenever
# substrate_profile=="private" (its default), regardless of environment — so the
# test suite must declare a non-"private" profile to stay out of its scope.
os.environ.setdefault("AGENT_SUBSTRATE_PROFILE", "test")
# FRE-1614: forced, not setdefault — an exported value or a .env with capture on must
# never make the suite write prompt captures into the real telemetry/ tree. A test
# that exercises capture turns it on itself and points the root at tmp_path.
os.environ["AGENT_PROMPT_DEBUG_CAPTURE_ENABLED"] = "false"
# FRE-1815: forced, not setdefault. The prefix warm-up (default on in production) starts a background
# task when a socket attaches or a level changes. A test that exercises it turns it on itself.
os.environ["AGENT_PREFIX_WARMUP_ENABLED"] = "false"
# FRE-1625: forced, not setdefault. litellm reads its cost map once, at import: unset, it
# fetches the remote map (a failed fetch plus a background retry offline, a map that changes
# under the tests online). The bundled map of the pinned release is the deterministic one.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
# Forced, not setdefault. In its default DEV mode, litellm's import runs load_dotenv(), which
# searches upward from litellm's own file. A venv under /opt/seshat finds the live .env, so a
# later AppConfig() reads values that the settings singleton does not hold (FRE-1318 skips .env).
os.environ["LITELLM_MODE"] = "PRODUCTION"
# FRE-808: the app-under-test connects as the restricted, non-superuser
# `seshat_app` role; admin/DDL fixtures (migration tests, full-init.sql parity)
# use AGENT_DATABASE_ADMIN_URL (the `agent` superuser). Both point at the test
# stack (:5433).
os.environ.setdefault(
    "AGENT_DATABASE_URL",
    "postgresql+asyncpg://seshat_app:seshat_app_dev_password@localhost:5433/personal_agent",
)
os.environ.setdefault(
    "AGENT_DATABASE_ADMIN_URL",
    "postgresql+asyncpg://agent:agent_dev_password@localhost:5433/personal_agent",
)
os.environ.setdefault(
    "AGENT_SYSGRAPH_DATABASE_URL",
    "postgresql+asyncpg://sysgraph_role:sysgraph_dev_password@localhost:5433/personal_agent",
)
os.environ.setdefault("AGENT_ELASTICSEARCH_INDEX_PREFIX", "agent-logs-test")
os.environ.setdefault("AGENT_CAPTAINS_LOG_INDEX_PREFIX", "agent-captains-test")
# ADR-0132 D4: the SLM endpoint has no default — every deployment declares its own,
# and AppConfig refuses to construct without one. Pin an unreachable loopback port
# for the suite so tests can never address the real tunnel (the FRE-375 principle
# applied to the inference path, which FRE-375 itself did not cover).
os.environ.setdefault("AGENT_SLM_BASE_URL", "http://localhost:9099")

from collections.abc import Iterator

import httpx
import pytest


def _llm_server_reachable() -> tuple[bool, str]:
    """Check whether the configured primary model's inference endpoint is available.

    Returns:
        (is_available, reason_if_not)
    """
    try:
        from personal_agent.config import load_model_config, settings  # noqa: PLC0415
        from personal_agent.config.model_loader import ModelConfigError  # noqa: PLC0415
    except Exception as e:
        return False, f"Could not import config: {e}"

    try:
        model_config = load_model_config()
    except ModelConfigError as e:
        return False, f"models.yaml not loadable: {e}"

    primary = model_config.models.get("primary")
    if primary is None:
        return False, "No 'primary' model in models.yaml"

    if primary.provider is not None:
        # Cloud model — check for API key
        if primary.provider == "anthropic":
            key = settings.anthropic_api_key
            if key:
                return True, ""
            return False, "AGENT_ANTHROPIC_API_KEY not set (cloud primary model)"
        if primary.provider == "openai":
            key = settings.openai_api_key
            if key:
                return True, ""
            return False, "AGENT_OPENAI_API_KEY not set (cloud primary model)"
        return False, f"Unknown cloud provider '{primary.provider}'"

    # Local model — probe the endpoint
    endpoint = primary.endpoint or settings.resolved_slm_base_url
    # Normalise: strip trailing /v1 if present, then re-add /v1/models
    base = endpoint.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    probe_url = f"{base}/v1/models"

    try:
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(probe_url)
            if resp.status_code < 500:
                return True, ""
            return False, f"LLM server at {probe_url} returned HTTP {resp.status_code}"
    except Exception as exc:
        return False, f"LLM server at {probe_url} not reachable: {exc}"


# Cache result so the probe runs exactly once per collection phase.
_LLM_SERVER_RESULT: tuple[bool, str] | None = None


def _cached_llm_server_reachable() -> tuple[bool, str]:
    global _LLM_SERVER_RESULT
    if _LLM_SERVER_RESULT is None:
        _LLM_SERVER_RESULT = _llm_server_reachable()
    return _LLM_SERVER_RESULT


def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    """Skip requires_llm_server tests when the configured endpoint is not reachable."""
    needs_check = any(item.get_closest_marker("requires_llm_server") for item in items)
    if not needs_check:
        return

    available, reason = _cached_llm_server_reachable()
    if available:
        return

    skip_mark = pytest.mark.skip(reason=f"LLM server unavailable — {reason}")
    for item in items:
        if item.get_closest_marker("requires_llm_server"):
            item.add_marker(skip_mark)


#: True once this session asked for the test stack, so the end of the run records its last use.
_STACK_USED = False


def pytest_collection_finish(session: pytest.Session) -> None:
    """Start the test databases when this run selected an integration test (FRE-1979).

    The stack runs only while tests need it. A unit run (`-m "not integration"`), a CI run,
    a collect-only run and an xdist worker start nothing. A start that fails only warns:
    the tests that need a database then skip, as they did before.
    """
    global _STACK_USED
    from scripts import infra_test_stack  # noqa: PLC0415

    needed = infra_test_stack.session_needs_stack(
        session.items,
        collect_only=bool(session.config.getoption("collectonly", False)),
        is_xdist_worker=hasattr(session.config, "workerinput"),
        environ=os.environ,
    )
    if not needed:
        return
    _STACK_USED = True
    # Every run on this host holds the pytest lock (see tests/CLAUDE.md), so the database may be rebuilt.
    up, database = infra_test_stack.ensure_stack(lock_held=True)
    if not up:
        warnings.warn("the test stack did not start; database tests will skip", stacklevel=1)
    elif database == "failed":
        warnings.warn("the test database could not be rebuilt from init.sql", stacklevel=1)


#: Node ids of unmarked tests that skipped because a test database was not reachable (FRE-1979).
_UNMARKED_DATABASE_SKIPS: list[str] = []


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Remember a skip of an unmarked test whose reason names an unreachable test database.

    Such a test needs the stack, so it belongs under the `integration` mark. Without the mark a run
    that never starts the stack skips it, and nothing says so. `report.keywords` crosses xdist.
    """
    if not report.skipped or "integration" in report.keywords:
        return
    if not isinstance(report.longrepr, tuple) or report.nodeid in _UNMARKED_DATABASE_SKIPS:
        return
    from scripts import infra_test_stack  # noqa: PLC0415

    if infra_test_stack.is_database_skip(str(report.longrepr[2])):
        _UNMARKED_DATABASE_SKIPS.append(report.nodeid)


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Name the tests that skipped for an unreachable database and lack the integration mark."""
    if not _UNMARKED_DATABASE_SKIPS:
        return
    terminalreporter.write_sep(
        "=",
        f"{len(_UNMARKED_DATABASE_SKIPS)} test(s) skipped: test database not reachable (FRE-1979)",
    )
    terminalreporter.write_line(
        "These tests need the test stack but carry no `integration` mark, so this run did not start it."
    )
    terminalreporter.write_line("Mark them `integration`, or run `make test-infra-up` first:")
    for nodeid in _UNMARKED_DATABASE_SKIPS[:30]:
        terminalreporter.write_line(f"  {nodeid}")
    if len(_UNMARKED_DATABASE_SKIPS) > 30:
        terminalreporter.write_line(f"  ... and {len(_UNMARKED_DATABASE_SKIPS) - 30} more")


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Record the end of a run that used the test stack, so the idle clock starts at the end."""
    if _STACK_USED:
        from scripts import infra_test_stack  # noqa: PLC0415

        infra_test_stack.touch_stamp(infra_test_stack.DEFAULT_STAMP)


# The eval scripts default to the production llama.cpp forward on this host
# (`scripts/eval/fre1537/llama.py` DEFAULT_URL), which AGENT_SLM_BASE_URL above does not
# cover. A test that misses one monkeypatch then reaches production: on 2026-10-11 and
# 2026-10-12 one did, and each burst of its malformed requests made the slm_server
# watchdog restart the engine (FRE-1594 dry draw 2).
PRODUCTION_INFERENCE_PORTS = frozenset({8600})


def _refuse_production_inference(request: httpx.Request) -> None:
    if request.url.port in PRODUCTION_INFERENCE_PORTS:
        pytest.fail(
            f"a unit test sent a real request to {request.url}, the production inference "
            "port. Use httpx.MockTransport or monkeypatch the call."
        )


@pytest.fixture(autouse=True)
def _no_production_inference(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail a unit test that opens a real connection to the production inference port."""
    if request.node.get_closest_marker("integration") or request.node.get_closest_marker(
        "requires_llm_server"
    ):
        return
    sync_send = httpx.HTTPTransport.handle_request
    async_send = httpx.AsyncHTTPTransport.handle_async_request

    def guarded_sync(self: httpx.HTTPTransport, req: httpx.Request) -> httpx.Response:
        _refuse_production_inference(req)
        return sync_send(self, req)

    async def guarded_async(self: httpx.AsyncHTTPTransport, req: httpx.Request) -> httpx.Response:
        _refuse_production_inference(req)
        return await async_send(self, req)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded_sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guarded_async)


@pytest.fixture(autouse=True)
def _no_role_failure_alerts() -> Iterator[None]:
    """Reset the role-failure counters and never push to the owner (FRE-1292).

    A test that fails a background role three times would otherwise reach `push_to_owner`,
    which sends to the real ntfy topic wherever `AGENT_OWNER_NTFY_URL` is set.
    """
    from unittest.mock import AsyncMock, patch  # noqa: PLC0415

    from personal_agent.llm_client import role_failure_alerts  # noqa: PLC0415

    role_failure_alerts.reset_alert_state()
    with patch.object(role_failure_alerts, "push_to_owner", AsyncMock(return_value=False)):
        yield
    role_failure_alerts.reset_alert_state()


@pytest.fixture(autouse=True)
def _no_offered_model_reads() -> Iterator[None]:
    """Start and end each test with no recorded served or listed models (FRE-1816).

    The pickers read a process-global cache. A read that one test records must not decide
    what the next test offers.
    """
    from personal_agent.llm_client import offered_models  # noqa: PLC0415

    offered_models.clear_offered_models()
    yield
    offered_models.clear_offered_models()


#: Process-wide caches of the tool registry, as (module, attribute). A test that leaves a mock in
#: one of them breaks every later test in the same process, so failures follow the test order
#: (FRE-1931).
_TOOL_REGISTRY_CACHES = (
    ("personal_agent.orchestrator.executor", "_tool_registry"),
    ("personal_agent.orchestrator.executor", "_tool_execution_layer"),
    ("personal_agent.orchestrator.tool_dispatch", "_tool_execution_layer"),
    ("personal_agent.tools", "_default_registry"),
)


@pytest.fixture(autouse=True)
def _tool_registry_caches_are_restored() -> Iterator[None]:
    """Give the next test the tool registry caches as this test found them (FRE-1931).

    A module that the test itself imports first starts with an empty cache, so its caches go
    back to ``None``. The fixture imports nothing.
    """
    before = {
        (name, attribute): getattr(sys.modules[name], attribute)
        for name, attribute in _TOOL_REGISTRY_CACHES
        if name in sys.modules
    }
    yield
    for name, attribute in _TOOL_REGISTRY_CACHES:
        if name in sys.modules:
            setattr(sys.modules[name], attribute, before.get((name, attribute)))


@pytest.fixture(scope="session", autouse=True)
def _substrate_test_env_guard() -> None:
    """Log which substrate URIs the test session will use.

    Substrate-touching tests skip individually when they can't connect.
    This fixture logs the configured test URIs at session start for diagnostics.
    """
    import structlog  # noqa: PLC0415

    log = structlog.get_logger(__name__)
    database_url = os.environ.get("AGENT_DATABASE_URL", "")
    log.info(
        "test_session_substrate_config",
        app_env=os.environ.get("APP_ENV"),
        neo4j_uri=os.environ.get("AGENT_NEO4J_URI"),
        elasticsearch_url=os.environ.get("AGENT_ELASTICSEARCH_URL"),
        database_url=database_url[:50] + "..." if len(database_url) > 50 else database_url,
    )


# Common field names used by telemetry aggregations (FRE-1108)
_DEFAULT_TELEMETRY_FIELDS = {
    "trace_id": {"keyword": {"searchable": True}},
    "outcome": {"keyword": {"searchable": True}},
    "tools_used": {"keyword": {"searchable": True}},
    "event": {"keyword": {"searchable": True}},
    "task_id": {"keyword": {"searchable": True}},
    "component": {"keyword": {"searchable": True}},
    "error_type": {"keyword": {"searchable": True}},
    "level": {"keyword": {"searchable": True}},
    "error.keyword": {"keyword": {"searchable": True, "aggregatable": True}},
}


def _auto_mock_field_caps(mock_client: object) -> None:
    """Auto-mock field_caps on an AsyncMock Elasticsearch client.

    FRE-1108: Lazy field validation queries field_caps on first aggregation use.
    Tests that create bare AsyncMock clients (without field_caps mocking) will
    have validation fail. This helper sets up a reasonable default response that
    allows tests to pass without modification.
    """
    from unittest.mock import AsyncMock

    if not hasattr(mock_client, "field_caps"):
        return
    if isinstance(mock_client.field_caps, AsyncMock):
        # Already mocked — replace with a better response
        mock_client.field_caps = AsyncMock(return_value={"fields": _DEFAULT_TELEMETRY_FIELDS})


@pytest.fixture
def mock_es_client_with_field_caps() -> object:
    """Create an AsyncMock Elasticsearch client with field_caps auto-mocked.

    Intended for use in tests that don't need to customize field_caps behavior.
    """
    from unittest.mock import AsyncMock

    client = AsyncMock()
    client.field_caps = AsyncMock(return_value={"fields": _DEFAULT_TELEMETRY_FIELDS})
    return client
