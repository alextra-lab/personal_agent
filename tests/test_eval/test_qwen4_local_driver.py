"""FRE-1902, FRE-1903: the local driver refuses a paid model and the production substrate."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import litellm
import pytest
from scripts.eval import qwen4_local_driver as driver

from personal_agent.config import load_model_config, model_loader
from personal_agent.config.env_loader import Environment

_LOCAL_ORIGIN = "http://slm.invalid:8080"
_LOCAL_MODEL = "openai/unsloth/qwen4-35b-a3b"
_WORKER_BLOCK = {"preserve_thinking": False, "enable_thinking": False}


def _view(**overrides: object) -> SimpleNamespace:
    """Settings that name the test stack, with ``overrides`` applied."""
    values: dict[str, object] = {
        "environment": Environment.TEST,
        "neo4j_uri": "bolt://localhost:7688",
        "elasticsearch_url": "http://localhost:9201",
        "database_url": "postgresql+asyncpg://u:p@localhost:5433/personal_agent",
        "database_admin_url": "postgresql+asyncpg://u:p@localhost:5433/personal_agent",
        "sysgraph_database_url": "postgresql+asyncpg://u:p@localhost:5433/personal_agent",
        "allow_test_writes_to_prod_substrate": False,
    }
    return SimpleNamespace(**{**values, **overrides})


# ── refusal 2: the production substrate ───────────────────────────────────────


def test_the_test_stack_is_accepted() -> None:
    driver.check_substrate(_view())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        (
            "database_url",
            "postgresql+asyncpg://u:p@localhost:5432/db",
        ),  # fre-375-allow: seeded negative
        (
            "database_admin_url",
            "postgresql+asyncpg://u:p@127.0.0.1:5432/db",
        ),  # fre-375-allow: seeded negative
        (
            "sysgraph_database_url",
            "postgresql+asyncpg://u:p@localhost:5432/db",
        ),  # fre-375-allow: seeded negative
        ("elasticsearch_url", "http://localhost:9200"),  # fre-375-allow: seeded negative
        ("neo4j_uri", "bolt://localhost:7687"),  # fre-375-allow: seeded negative
    ],
)
def test_each_production_setting_is_refused(setting: str, value: str) -> None:
    with pytest.raises(driver.DriverRefusal, match=setting):
        driver.check_substrate(_view(**{setting: value}))  # type: ignore[arg-type]


def test_a_remote_database_is_refused_even_though_it_is_not_the_local_production_port() -> None:
    remote = "postgresql+asyncpg://u:p@db.invalid:5432/personal_agent"
    with pytest.raises(driver.DriverRefusal, match="not the test stack"):
        driver.check_substrate(_view(database_url=remote))  # type: ignore[arg-type]


def test_a_non_test_environment_is_refused() -> None:
    with pytest.raises(driver.DriverRefusal, match="not TEST"):
        driver.check_substrate(_view(environment=Environment.PRODUCTION))  # type: ignore[arg-type]


def test_the_escape_hatch_is_refused() -> None:
    with pytest.raises(driver.DriverRefusal, match="ALLOW_TEST_WRITES"):
        driver.check_substrate(_view(allow_test_writes_to_prod_substrate=True))  # type: ignore[arg-type]


def test_the_refusal_never_prints_the_url() -> None:
    secret = "postgresql+asyncpg://user:hunter2@localhost:5432/db"  # fre-375-allow: seeded negative
    with pytest.raises(driver.DriverRefusal) as caught:
        driver.check_substrate(_view(database_url=secret))  # type: ignore[arg-type]
    assert "hunter2" not in str(caught.value)


def test_the_context_refuses_before_it_patches_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    from personal_agent.config import settings

    monkeypatch.setattr(
        settings, "database_url", "postgresql+asyncpg://u:p@localhost:5432/db"
    )  # fre-375-allow: seeded negative
    before = litellm.completion
    with pytest.raises(driver.DriverRefusal, match="database_url"), driver.qwen4_run(mode="worker"):
        pytest.fail("the body must not run")
    assert litellm.completion is before


# ── refusal 1: a paid model ───────────────────────────────────────────────────


def test_the_real_catalog_entry_is_a_local_worker_target() -> None:
    driver.check_local_target(load_model_config())


@pytest.mark.parametrize("paid_key", ["gpt-5.4-mini", "claude_sonnet", "gpt-6.1-sol"])
def test_a_paid_deployment_is_not_a_local_target(paid_key: str) -> None:
    with pytest.raises(driver.DriverRefusal, match="not local"):
        driver.check_local_target(load_model_config(), paid_key)


def _catalog_with(key: str, **update: object) -> object:
    """The real catalog with ``update`` applied to the deployment ``key``."""
    config = load_model_config()
    changed = config.models[key].model_copy(update=update)
    return config.model_copy(update={"models": {**config.models, key: changed}})


def test_a_qwen4_entry_that_names_a_paid_provider_is_refused() -> None:
    config = load_model_config()
    swapped = config.models[driver.DEPLOYMENT_KEY].model_copy(update={"provider": "openai"})
    broken = config.model_copy(update={"models": {**config.models, driver.DEPLOYMENT_KEY: swapped}})
    with pytest.raises(driver.DriverRefusal, match="not local"):
        driver.check_local_target(broken)


def _contract(mode: str, key: str = driver.DEPLOYMENT_KEY) -> driver.ModeContract:
    return driver.check_local_target(load_model_config(), key, mode)


@pytest.mark.parametrize(
    ("mode", "thinks", "expected"),
    [
        ("worker", False, {"enable_thinking": False, "reasoning_effort": None}),
        ("fast", True, {"enable_thinking": True, "reasoning_effort": "low"}),
        ("default", True, {"enable_thinking": True, "reasoning_effort": "high"}),
        ("deep", True, {"enable_thinking": True, "reasoning_effort": "xhigh"}),
    ],
)
def test_the_contract_is_what_the_dialect_sends_for_the_declared_mode(
    mode: str, thinks: bool, expected: dict[str, object]
) -> None:
    contract = _contract(mode)
    assert (contract.mode, contract.thinks, contract.expected) == (mode, thinks, expected)


def _tripwire(log: driver.CallLog, original: object) -> object:
    return driver._make_tripwire(
        log,
        "acompletion",
        original,  # type: ignore[arg-type]
        local_origin=_LOCAL_ORIGIN,
        local_model=_LOCAL_MODEL,
        contract=_contract("worker"),
    )


async def _fine(**_kwargs: object) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="ok"))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
        ),
    )


def _local_call(**overrides: object) -> dict[str, object]:
    return {
        "model": _LOCAL_MODEL,
        "api_base": f"{_LOCAL_ORIGIN}/v1",
        "messages": [],
        "extra_body": {"chat_template_kwargs": _WORKER_BLOCK},
        "tool_choice": {"type": "function", "function": {"name": "emit"}},
        "max_tokens": 4096,
        **overrides,
    }


@pytest.mark.parametrize(
    "paid_model", ["gpt-5.4-mini", "anthropic/claude-sonnet-5", "openai/gpt-6.1-sol"]
)
def test_a_paid_model_never_reaches_the_provider(paid_model: str) -> None:
    reached: list[object] = []

    async def provider(**kwargs: object) -> SimpleNamespace:
        reached.append(kwargs)
        return await _fine()

    log = driver.CallLog()
    guarded = _tripwire(log, provider)
    with pytest.raises(driver.DriverRefusal, match="not the local deployment"):
        asyncio.run(guarded(**_local_call(model=paid_model)))  # type: ignore[operator]
    assert reached == []
    assert len(log.refusals) == 1


def test_the_right_model_on_another_endpoint_is_refused() -> None:
    log = driver.CallLog()
    guarded = _tripwire(log, _fine)
    with pytest.raises(driver.DriverRefusal, match="not the local origin"):
        asyncio.run(guarded(**_local_call(api_base="https://api.invalid/v1")))  # type: ignore[operator]
    with pytest.raises(driver.DriverRefusal, match="not the local origin"):
        asyncio.run(guarded(**_local_call(api_base=None)))  # type: ignore[operator]


def test_a_positional_call_is_refused() -> None:
    guarded = _tripwire(driver.CallLog(), _fine)
    with pytest.raises(driver.DriverRefusal, match="positional"):
        asyncio.run(guarded(_LOCAL_MODEL))  # type: ignore[operator]


def test_a_local_call_is_recorded_with_what_went_on_the_wire() -> None:
    log = driver.CallLog()
    guarded = _tripwire(log, _fine)

    asyncio.run(guarded(**_local_call()))  # type: ignore[operator]

    (record,) = log.calls
    assert record.chat_template_kwargs == _WORKER_BLOCK
    assert record.thinking_on_request is False
    assert record.tool_choice == "forced:emit"
    assert (record.finish_reason, record.truncated, record.reasoning_tokens) == ("stop", False, 0)
    assert record.latency_s is not None
    assert log.refusals == []


def test_a_truncated_stream_is_recorded() -> None:
    async def chunks() -> Iterator[SimpleNamespace]:  # type: ignore[misc]
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(finish_reason=None, delta=SimpleNamespace(reasoning_content="hm"))
            ]
        )
        yield SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="length", delta=SimpleNamespace())]
        )

    async def provider(**_kwargs: object) -> object:
        return chunks()

    log = driver.CallLog()
    guarded = _tripwire(log, provider)

    async def consume() -> int:
        stream = await guarded(**_local_call(stream=True))  # type: ignore[operator]
        return len([c async for c in stream])

    assert asyncio.run(consume()) == 2
    (record,) = log.calls
    assert (record.finish_reason, record.truncated, record.reasoning_chars) == ("length", True, 2)


# ── the whole context ─────────────────────────────────────────────────────────


@pytest.fixture
def no_real_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any connect that reaches the socket under the driver's own guard."""

    def refuse(self: socket.socket, address: object) -> None:
        raise AssertionError(f"a real connect to {address!r} got past the driver")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.mark.usefixtures("no_real_connection")
def test_the_context_sets_the_mode_and_routes_only_the_study_roles() -> None:
    from personal_agent import config as config_pkg
    from personal_agent.second_brain import entity_extraction, session_summary

    # Read through the package each time: a name bound before the context is not rebound.
    def resolve_role_model_key(role: str) -> str:
        return config_pkg.resolve_role_model_key(role)

    before = {
        "compressor": resolve_role_model_key("compressor"),
        "entailment": resolve_role_model_key("entailment"),
        # A study role that is still bound to a paid deployment, so the redirect is observable
        # after the exit. captains_log is not used for that: FRE-1911 bound it to Qwen4 itself.
        "span_extraction": resolve_role_model_key("span_extraction"),
    }
    assert "span_extraction" in driver.STUDY_ROLES
    assert before["span_extraction"] != driver.DEPLOYMENT_KEY
    original_loader = model_loader._load_model_config_at_path
    original_completion = litellm.completion

    with driver.qwen4_run(mode="worker") as log:
        definition = load_model_config().models[driver.DEPLOYMENT_KEY]
        assert definition.resolve_mode().enable_thinking is False
        # The names that the producers bound when they were imported.
        assert (
            entity_extraction.resolve_role_model_key("entity_extraction") == driver.DEPLOYMENT_KEY
        )
        assert session_summary.resolve_role_model_key("session_summary") == driver.DEPLOYMENT_KEY
        assert resolve_role_model_key("captains_log") == driver.DEPLOYMENT_KEY
        assert resolve_role_model_key("span_extraction") == driver.DEPLOYMENT_KEY
        # A role outside the study keeps its own binding.
        assert resolve_role_model_key("compressor") == before["compressor"]
        assert resolve_role_model_key("entailment") == before["entailment"]
        assert log.rebound_modules >= 2

    assert model_loader._load_model_config_at_path is original_loader
    assert litellm.completion is original_completion
    assert load_model_config().models[driver.DEPLOYMENT_KEY].default_mode == "default"
    assert resolve_role_model_key("span_extraction") == before["span_extraction"]


@pytest.mark.usefixtures("no_real_connection")
def test_a_paid_call_inside_the_context_is_refused_even_if_the_producer_swallows_it() -> None:
    with (
        pytest.raises(driver.DriverRefusal, match="refused inside the run"),
        driver.qwen4_run(mode="worker"),
    ):
        # Imported inside the body, so it is the entry point that the driver patched.
        from litellm import completion as dispatch

        with pytest.raises(driver.DriverRefusal):
            dispatch(model="gpt-5.4-mini", messages=[{"role": "user", "content": "x"}])
        # A producer's `except Exception` would end here. The run still fails on exit.


@pytest.mark.usefixtures("no_real_connection")
def test_a_connection_to_another_host_is_refused() -> None:
    documentation_address = ("192.0.2.10", 443)
    with (
        pytest.raises(driver.DriverRefusal, match="refused inside the run"),
        driver.qwen4_run(mode="worker"),
    ):
        with pytest.raises(driver.DriverRefusal, match="not loopback"):
            socket.socket().connect(documentation_address)


def test_the_context_leaves_the_socket_as_it_found_it(no_real_connection: None) -> None:
    before = socket.socket.connect
    with driver.qwen4_run(mode="worker"):
        assert socket.socket.connect is not before
    assert socket.socket.connect is before


@pytest.mark.parametrize("subcommand", ["pull", "judge", "score"])
def test_the_captains_log_steps_that_read_production_or_pay_are_not_exposed(
    subcommand: str,
) -> None:
    with pytest.raises(SystemExit):
        driver.main(["captains-log", subcommand])
    with pytest.raises(SystemExit):
        driver.main([subcommand])


@pytest.mark.usefixtures("no_real_connection")
def test_a_resolver_that_a_late_import_kept_stops_redirecting_at_exit() -> None:
    """A module first imported inside the body holds the redirecting function after the run."""
    from personal_agent import config as config_pkg

    # A study role that is still bound to a paid deployment (captains_log is Qwen4 since FRE-1911),
    # so that a function which kept redirecting would show.
    role = "span_extraction"
    assert role in driver.STUDY_ROLES
    unmoved = config_pkg.resolve_role_model_key(role)
    assert unmoved != driver.DEPLOYMENT_KEY

    with driver.qwen4_run(mode="worker"):
        kept = config_pkg.resolve_role_model_key
        assert kept(role) == driver.DEPLOYMENT_KEY

    assert kept(role) == unmoved


def _archive(tmp_path: Path, rids: list[str], *, side_b: bool = True) -> Path:
    archive = tmp_path / "archive"
    archive.mkdir()
    names = ["inputs.jsonl"] + (["outputs-sonnet.jsonl"] if side_b else [])
    for name in names:
        (archive / name).write_text("".join(json.dumps({"rid": r}) + "\n" for r in rids))
    return archive / "inputs.jsonl"


def test_staging_copies_c01_to_c10_and_side_b_and_nothing_else(tmp_path: Path) -> None:
    """Rows beyond c10 stay in the archive, and the copies are private."""
    inputs = _archive(tmp_path, [f"c{n:02d}" for n in range(1, 14)])
    target = tmp_path / "run"
    target.mkdir()

    staged = driver.stage_captains_log_inputs(target, inputs)

    assert staged == target / "inputs.jsonl"
    for name in ("inputs.jsonl", "outputs-sonnet.jsonl"):
        rids = [json.loads(line)["rid"] for line in (target / name).read_text().splitlines()]
        assert rids == [f"c{n:02d}" for n in range(1, 11)]
        assert (target / name).stat().st_mode & 0o777 == 0o600


def test_staging_refuses_without_side_b(tmp_path: Path) -> None:
    """A run that cannot be judged as a pair does not start."""
    inputs = _archive(tmp_path, [f"c{n:02d}" for n in range(1, 11)], side_b=False)
    with pytest.raises(driver.DriverRefusal, match="side B"):
        driver.stage_captains_log_inputs(tmp_path, inputs)


def test_staging_refuses_a_missing_turn(tmp_path: Path) -> None:
    """Nine turns are not a ten-pair run."""
    inputs = _archive(tmp_path, [f"c{n:02d}" for n in range(1, 10)])
    with pytest.raises(driver.DriverRefusal, match="c10"):
        driver.stage_captains_log_inputs(tmp_path, inputs)


@pytest.mark.usefixtures("no_real_connection")
def test_a_swallowed_refusal_still_leaves_the_call_record(tmp_path: Path) -> None:
    """The run that needs its record most must not lose it: the record is written in a finally."""
    calls = tmp_path / "calls.jsonl"
    with pytest.raises(driver.DriverRefusal, match="refused inside the run"):
        with driver.qwen4_run(mode="worker", calls_path=calls):
            from litellm import completion as dispatch

            with pytest.raises(driver.DriverRefusal):  # the producer's `except Exception`
                dispatch(model="gpt-5.4-mini", messages=[])

    lines = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(lines) == 1
    assert "gpt-5.4-mini" in lines[0]["refusal"]
    assert calls.stat().st_mode & 0o777 == 0o600


@pytest.mark.usefixtures("no_real_connection")
def test_a_harness_error_still_leaves_the_calls_that_were_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that completed before the harness failed is in the record."""
    monkeypatch.setattr(litellm, "acompletion", _fine)
    calls = tmp_path / "calls.jsonl"

    with (
        pytest.raises(RuntimeError, match="harness failed"),
        driver.qwen4_run(mode="worker", calls_path=calls),
    ):
        definition = load_model_config().models[driver.DEPLOYMENT_KEY]
        from litellm import acompletion as dispatch

        asyncio.run(
            dispatch(
                **_local_call(model=f"openai/{definition.id}", api_base=f"{definition.endpoint}")
            )
        )
        raise RuntimeError("harness failed")

    (record,) = [json.loads(line) for line in calls.read_text().splitlines()]
    assert record["finish_reason"] == "stop"
    assert record["thinking_on_request"] is False


@pytest.mark.parametrize("harness", ["span", "entity", "session", "captains-log"])
def test_a_second_run_with_the_same_id_is_refused_and_leaves_the_first_alone(
    tmp_path: Path, harness: str
) -> None:
    """No run overwrites another: the check comes before any file of the new run."""
    first = driver.new_run_dir(tmp_path, harness, "worker", "r1")
    (first / "calls.jsonl").write_text("first")

    with pytest.raises(driver.DriverRefusal, match="never overwrites"):
        driver.new_run_dir(tmp_path, harness, "worker", "r1")

    assert (first / "calls.jsonl").read_text() == "first"
    assert first.stat().st_mode & 0o777 == 0o700
    driver.new_run_dir(tmp_path, harness, "worker", "r2")  # another id is fine


@pytest.mark.parametrize("run_id", ["../x", "a/b", "", ".hidden", "a b"])
def test_a_run_id_that_is_not_a_plain_name_is_refused(tmp_path: Path, run_id: str) -> None:
    """The id names a directory, so it cannot climb out of the output root."""
    with pytest.raises(driver.DriverRefusal, match="plain name"):
        driver.new_run_dir(tmp_path, "session", "worker", run_id)


@pytest.mark.parametrize("subcommand", ["session", "captains-log"])
def test_session_and_captains_log_require_a_run_id(subcommand: str) -> None:
    """Both took fixed file names before, so a second run overwrote the first."""
    extra = ["--inputs", "x"] if subcommand == "captains-log" else []
    with pytest.raises(SystemExit):
        driver.main([subcommand, "--mode", "worker", *extra])


def test_an_existing_run_id_stops_run_session_before_the_context_is_entered(
    tmp_path: Path,
) -> None:
    """An existing run id stops ``run_session`` before the context is entered."""
    driver.new_run_dir(tmp_path, "session", "worker", "r1")
    with pytest.raises(driver.DriverRefusal, match="never overwrites"):
        driver.run_session(tmp_path, run_id="r1", mode="worker", only="ac12", limit=1)


# ── the two modes ─────────────────────────────────────────────────────────────

_FAST_BLOCK = {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "low"}


def _fast_call(**overrides: object) -> dict[str, object]:
    return _local_call(extra_body={"chat_template_kwargs": _FAST_BLOCK}, **overrides)


def _contract_tripwire(
    log: driver.CallLog, original: object, contract: driver.ModeContract
) -> object:
    return driver._make_tripwire(
        log,
        "acompletion",
        original,  # type: ignore[arg-type]
        local_origin=_LOCAL_ORIGIN,
        local_model=_LOCAL_MODEL,
        contract=contract,
        token_cap=16384,
    )


def _fast_tripwire(log: driver.CallLog, original: object, mode: str = "fast") -> object:
    return _contract_tripwire(log, original, _contract(mode))


def _capturing(seen: list[dict[str, object]]) -> object:
    async def provider(**kwargs: object) -> SimpleNamespace:
        seen.append(dict(kwargs))
        return await _fine()

    return provider


@pytest.mark.parametrize("subcommand", ["span", "entity", "session", "captains-log"])
def test_the_mode_flag_is_required_on_every_command(subcommand: str) -> None:
    """No default: a run states its arm."""
    extra = ["--inputs", "x"] if subcommand == "captains-log" else []
    with pytest.raises(SystemExit):
        driver.main([subcommand, "--run-id", "r", *extra])


@pytest.mark.parametrize("mode", ["planner", "Default", "", "../x"])
def test_an_undeclared_mode_is_refused_with_the_declared_modes_named(
    mode: str, tmp_path: Path
) -> None:
    """The deployment's catalog entry decides the modes, and the error lists them."""
    with pytest.raises(driver.DriverRefusal, match="declares no mode"):
        driver.check_local_target(load_model_config(), mode=mode)
    with pytest.raises(driver.DriverRefusal, match=r"deep.*default.*fast.*worker"):
        driver.preflight(driver.DEPLOYMENT_KEY, mode)
    with pytest.raises(driver.DriverRefusal, match="declares no mode"):
        driver.run_span(tmp_path, run_id="r", mode=mode, samples=1, limit=1)
    with pytest.raises(driver.DriverRefusal, match="declares no mode"):
        with driver.qwen4_run(mode=mode):
            pytest.fail("the body must not run")
    with pytest.raises(SystemExit):
        driver.main(["--out-dir", str(tmp_path / "out"), "span", "--run-id", "r", "--mode", mode])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", ["", "../x", "a/b", ".hidden"])
def test_a_mode_that_is_not_a_plain_name_cannot_make_a_directory(mode: str, tmp_path: Path) -> None:
    with pytest.raises(driver.DriverRefusal, match="not a plain name"):
        driver.new_run_dir(tmp_path, "span", mode, "r1")


def test_main_names_the_undeclared_mode_in_its_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        driver.main(["span", "--run-id", "r", "--mode", "planner"])
    assert "declares no mode 'planner'" in capsys.readouterr().err


def test_an_undeclared_deployment_is_refused() -> None:
    with pytest.raises(driver.DriverRefusal, match="not in the catalog"):
        driver.preflight("nemochonk-not-yet-in-the-catalog", "default")
    with pytest.raises(SystemExit) as caught:
        driver.main(["span", "--run-id", "r", "--mode", "default", "--deployment", "nope"])
    assert caught.value.code == 2  # the parser's own error, not an unknown option


@pytest.mark.parametrize("paid_key", ["gpt-5.4-mini", "claude_sonnet", "gpt-6.1-sol"])
def test_a_paid_deployment_is_refused_by_every_entry(paid_key: str, tmp_path: Path) -> None:
    """``--deployment`` cannot name a model that costs money: placement must be LOCAL."""
    mode = next(iter(load_model_config().models[paid_key].modes))
    with pytest.raises(driver.DriverRefusal, match="not local"):
        driver.preflight(paid_key, mode)
    with pytest.raises(driver.DriverRefusal, match="not local"):
        driver.run_span(tmp_path, run_id="r", mode=mode, samples=1, limit=1, deployment=paid_key)
    with pytest.raises(driver.DriverRefusal, match="not local"):
        with driver.qwen4_run(mode=mode, deployment=paid_key):
            pytest.fail("the body must not run")
    with pytest.raises(SystemExit):
        driver.main(
            [
                "--out-dir",
                str(tmp_path / "out"),
                "span",
                "--run-id",
                "r",
                "--mode",
                mode,
                "--deployment",
                paid_key,
            ]
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", ["worker", "fast", "default", "deep"])
def test_the_real_catalog_entry_can_run_each_mode(mode: str) -> None:
    """Every declared mode sends a form that the Qwen4 template accepts."""
    driver.check_local_target(load_model_config(), mode=mode)


@pytest.mark.usefixtures("no_real_connection")
def test_the_fast_context_sets_thinking_on_with_the_fast_samplers() -> None:
    """The catalog copy that every producer reads holds ``fast``, and the reflection client sees it too."""
    from personal_agent.llm_client.factory import get_llm_client_for_key

    with driver.qwen4_run(mode="fast"):
        spec = load_model_config().models[driver.DEPLOYMENT_KEY].resolve_mode()
        assert (spec.enable_thinking, spec.reasoning_effort) == (True, "low")
        assert (spec.temperature, spec.top_p) == (1.0, 0.95)
        client = get_llm_client_for_key(
            driver.DEPLOYMENT_KEY, budget_role="captains_log", mode="fast"
        )
        assert client.model_def.resolve_mode() == spec
    assert load_model_config().models[driver.DEPLOYMENT_KEY].default_mode == "default"


def test_a_fast_call_is_recorded_with_thinking_on_and_its_mode() -> None:
    """The record states the mode, what thinking was on the wire, and that they match."""
    log = driver.CallLog()
    asyncio.run(_fast_tripwire(log, _fine)(**_fast_call()))  # type: ignore[operator]

    (record,) = log.calls
    assert (record.mode, record.thinking_on_request, record.thinking_matches_mode) == (
        "fast",
        True,
        True,
    )
    assert record.chat_template_kwargs == _FAST_BLOCK
    assert (record.finish_reason, record.reasoning_tokens) == ("stop", 0)


_DEFAULT_BLOCK = {"preserve_thinking": False, "enable_thinking": True, "reasoning_effort": "high"}


def _default_call(**overrides: object) -> dict[str, object]:
    return _local_call(extra_body={"chat_template_kwargs": _DEFAULT_BLOCK}, **overrides)


@pytest.mark.parametrize(
    ("mode", "call"),
    [
        ("fast", _local_call()),  # thinking off on the wire in the thinking arm
        ("worker", _fast_call()),  # thinking on on the wire in the non-thinking arm
        ("fast", _local_call(extra_body={})),  # no thinking control at all
        ("worker", _local_call(extra_body={})),
        ("default", _fast_call()),  # the right switch, the wrong effort
        ("fast", _default_call()),
        ("deep", _default_call()),
        ("default", _local_call()),
    ],
)
def test_a_call_whose_thinking_does_not_match_the_mode_is_refused(
    mode: str, call: dict[str, object]
) -> None:
    """A call in the wrong state would silently turn one arm into the other."""
    seen: list[dict[str, object]] = []
    log = driver.CallLog()
    with pytest.raises(driver.DriverRefusal, match="thinking controls on the wire"):
        asyncio.run(_fast_tripwire(log, _capturing(seen), mode)(**call))  # type: ignore[operator]
    assert seen == []


@pytest.mark.parametrize("cap_key", ["max_tokens", "max_completion_tokens"])
def test_a_low_cap_is_raised_in_fast_mode_and_both_values_are_recorded(cap_key: str) -> None:
    """Thinking counts toward ``max_tokens``: a cap sized for a non-thinking call truncates it."""
    seen: list[dict[str, object]] = []
    log = driver.CallLog()
    call = _fast_call()
    call.pop("max_tokens")
    call[cap_key] = 4096

    asyncio.run(_fast_tripwire(log, _capturing(seen))(**call))  # type: ignore[operator]

    assert seen[0][cap_key] == 16384
    (record,) = log.calls
    assert (record.max_tokens_original, record.max_tokens) == (4096, 16384)


def test_a_cap_at_or_above_the_maximum_and_a_missing_cap_are_left_alone_in_fast_mode() -> None:
    """Only a cap below the deployment's maximum is raised: never lowered, never invented."""
    seen: list[dict[str, object]] = []
    log = driver.CallLog()
    guarded = _fast_tripwire(log, _capturing(seen))
    asyncio.run(guarded(**_fast_call(max_tokens=20000)))  # type: ignore[operator]
    no_cap = _fast_call()
    no_cap.pop("max_tokens")
    asyncio.run(guarded(**no_cap))  # type: ignore[operator]

    assert seen[0]["max_tokens"] == 20000
    assert "max_tokens" not in seen[1]
    assert [(c.max_tokens_original, c.max_tokens) for c in log.calls] == [
        (20000, 20000),
        (None, None),
    ]


def test_the_worker_arm_keeps_its_cap() -> None:
    """The raise is fast-only: the worker arm is not changed."""
    seen: list[dict[str, object]] = []
    log = driver.CallLog()

    asyncio.run(_fast_tripwire(log, _capturing(seen), "worker")(**_local_call(max_tokens=4096)))  # type: ignore[operator]

    assert seen[0]["max_tokens"] == 4096
    (record,) = log.calls
    assert (record.max_tokens_original, record.max_tokens) == (4096, 4096)


def test_worker_and_fast_runs_with_the_same_run_id_do_not_collide(tmp_path: Path) -> None:
    """The mode is a directory level, so the two arms of one study can share an id."""
    worker = driver.new_run_dir(tmp_path, "span", "worker", "r1")
    fast = driver.new_run_dir(tmp_path, "span", "fast", "r1")

    assert worker != fast
    assert worker.parent.name == "worker"
    assert fast.parent.name == "fast"
    with pytest.raises(driver.DriverRefusal, match="never overwrites"):
        driver.new_run_dir(tmp_path, "span", "fast", "r1")


# ── FRE-1902 reopened: ``default`` mode and ``--deployment`` ─────────────────


def test_a_default_call_is_recorded_with_thinking_on_and_effort_high() -> None:
    log = driver.CallLog()
    asyncio.run(_fast_tripwire(log, _fine, "default")(**_default_call()))  # type: ignore[operator]

    (record,) = log.calls
    assert (record.mode, record.thinking_on_request, record.thinking_matches_mode) == (
        "default",
        True,
        True,
    )
    assert record.chat_template_kwargs == _DEFAULT_BLOCK
    assert record.controls_sent == {"chat_template_kwargs": _DEFAULT_BLOCK}


@pytest.mark.parametrize("mode", ["default", "fast", "deep"])
def test_a_low_cap_is_raised_in_every_thinking_mode(mode: str) -> None:
    """High-effort thinking must not truncate: the raise covers each mode with thinking on."""
    block = {
        "default": _DEFAULT_BLOCK,
        "fast": _FAST_BLOCK,
        "deep": {**_DEFAULT_BLOCK, "reasoning_effort": "xhigh"},
    }[mode]
    seen: list[dict[str, object]] = []
    log = driver.CallLog()
    call = _local_call(extra_body={"chat_template_kwargs": block}, max_tokens=4096)

    asyncio.run(_fast_tripwire(log, _capturing(seen), mode)(**call))  # type: ignore[operator]

    assert seen[0]["max_tokens"] == 16384
    (record,) = log.calls
    assert (record.max_tokens_original, record.max_tokens) == (4096, 16384)


def test_a_cap_above_the_maximum_is_left_alone_in_default_mode() -> None:
    seen: list[dict[str, object]] = []
    log = driver.CallLog()
    asyncio.run(_fast_tripwire(log, _capturing(seen), "default")(**_default_call(max_tokens=20000)))  # type: ignore[operator]

    assert seen[0]["max_tokens"] == 20000
    assert (log.calls[0].max_tokens_original, log.calls[0].max_tokens) == (20000, 20000)


def _other_local_catalog(**update: object) -> tuple[object, str]:
    """The real catalog plus a second local deployment, copied from Qwen4 under a new key."""
    config = load_model_config()
    key = "other-local"
    copy = config.models[driver.DEPLOYMENT_KEY].model_copy(update={"id": "x/other", **update})
    return config.model_copy(update={"models": {**config.models, key: copy}}), key


def test_a_second_local_deployment_with_the_same_dialect_is_accepted() -> None:
    config, key = _other_local_catalog()
    contract = driver.check_local_target(config, key, "default")
    assert (contract.thinks, contract.expected) == (
        True,
        {"enable_thinking": True, "reasoning_effort": "high"},
    )


def test_an_unknown_dialect_is_recorded_and_not_refused() -> None:
    """TODO FRE-1903: the dialect of the second deployment. Until then: record, never refuse."""
    from personal_agent.llm_client.models import Dialect, ModeSpec

    spec = ModeSpec(reasoning_effort="high")
    config, key = _other_local_catalog(
        dialect=Dialect.OPENAI_GPT5, modes={"default": spec}, default_mode="default"
    )
    contract = driver.check_local_target(config, key, "default")
    assert contract == driver.ModeContract("default", True, None)

    log = driver.CallLog()
    guarded = _contract_tripwire(log, _fine, contract)
    call = _local_call(extra_body={}, reasoning_effort="max", max_tokens=4096)
    asyncio.run(guarded(**call))  # type: ignore[operator]

    (record,) = log.calls
    assert record.thinking_matches_mode is None
    assert record.controls_sent == {"reasoning_effort": "max"}
    assert (record.max_tokens_original, record.max_tokens) == (4096, 16384)
    assert log.refusals == []


def test_an_unknown_dialect_still_refuses_a_paid_model_and_a_remote_endpoint() -> None:
    """Not checking the thinking controls does not open the door to a paid call."""
    log = driver.CallLog()
    guarded = _contract_tripwire(log, _fine, driver.ModeContract("default", True, None))
    with pytest.raises(driver.DriverRefusal, match="not the local deployment"):
        asyncio.run(guarded(**_local_call(model="gpt-5.4-mini")))  # type: ignore[operator]
    with pytest.raises(driver.DriverRefusal, match="not the local origin"):
        asyncio.run(guarded(**_local_call(api_base="https://api.invalid/v1")))  # type: ignore[operator]


def test_a_deployment_with_a_remote_provider_placement_is_refused() -> None:
    config, key = _other_local_catalog(provider="openai")
    with pytest.raises(driver.DriverRefusal, match="not local"):
        driver.check_local_target(config, key, "default")


@pytest.mark.usefixtures("no_real_connection")
def test_the_default_context_sets_default_thinking_high_and_the_route_follows() -> None:
    with driver.qwen4_run(mode="default") as log:
        spec = load_model_config().models[driver.DEPLOYMENT_KEY].resolve_mode()
        assert (spec.enable_thinking, spec.reasoning_effort) == (True, "high")
        from personal_agent import config as config_pkg

        assert config_pkg.resolve_role_model_key("captains_log") == driver.DEPLOYMENT_KEY
    assert log.refusals == []


@pytest.mark.usefixtures("no_real_connection")
def test_the_context_refuses_a_paid_call_in_default_mode_too() -> None:
    with (
        pytest.raises(driver.DriverRefusal, match="refused inside the run"),
        driver.qwen4_run(mode="default"),
    ):
        from litellm import completion as dispatch

        with pytest.raises(driver.DriverRefusal):
            dispatch(model="gpt-5.4-mini", messages=[])


def test_the_default_deployment_keeps_the_layout_of_the_first_study(tmp_path: Path) -> None:
    run = driver.new_run_dir(tmp_path, "span", "default", "r1")
    assert run == tmp_path / "span" / "default" / "r1"
    assert run.stat().st_mode & 0o777 == 0o700


def test_another_deployment_gets_its_own_directory_level(tmp_path: Path) -> None:
    other = driver.new_run_dir(tmp_path, "span", "default", "r1", "nemochonk")
    first = driver.new_run_dir(tmp_path, "span", "default", "r1")

    assert other == tmp_path / "span" / "nemochonk" / "default" / "r1"
    assert first != other
    for level in (other, other.parent, other.parent.parent):
        assert level.stat().st_mode & 0o777 == 0o700
    with pytest.raises(driver.DriverRefusal, match="never overwrites"):
        driver.new_run_dir(tmp_path, "span", "default", "r1", "nemochonk")


@pytest.mark.parametrize("deployment", ["../x", "a/b", "", ".hidden"])
def test_a_deployment_name_cannot_climb_out_of_the_output_root(
    tmp_path: Path, deployment: str
) -> None:
    with pytest.raises(driver.DriverRefusal, match="not a plain name"):
        driver.new_run_dir(tmp_path, "span", "default", "r1", deployment)


def test_a_run_of_another_deployment_that_exists_stops_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The existing-directory refusal holds on the new layout, before any context is entered."""
    config, key = _other_local_catalog()
    monkeypatch.setattr(model_loader, "load_model_config", lambda: config)
    first = driver.new_run_dir(tmp_path, "session", "default", "r1", key)
    (first / "calls.jsonl").write_text("first")

    with pytest.raises(driver.DriverRefusal, match="never overwrites"):
        driver.run_session(
            tmp_path, run_id="r1", mode="default", only=None, limit=1, deployment=key
        )
    assert (first / "calls.jsonl").read_text() == "first"
