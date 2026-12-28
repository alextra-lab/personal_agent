# ruff: noqa: D101, D102, D103
"""FRE-1925: the Mac eval stack (compose override, make targets, env example).

Nothing here starts a container. The compose tests read YAML, and one renders `docker compose
config` (a read). The make tests run `make` with a fake `docker`, `uv` and `uname` first on PATH,
so a broken guard would call a recorder and not a real command.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml
from scripts.eval import eval_env_parity as parity

_ROOT = Path(__file__).resolve().parents[2]
_EVAL = _ROOT / "docker-compose.eval.yml"
_MAC = _ROOT / "docker-compose.eval.mac.yml"
_ENV_EXAMPLE = _ROOT / "config" / "eval-mac.env.example"
_GATEWAYS = ("seshat-gateway-control", "seshat-gateway-treatment")
_SUBSTRATE = ("postgres-eval", "neo4j-eval", "elasticsearch-eval", "redis-eval")
_GIB = 1024**3


def _load(path: Path) -> dict[str, dict[str, object]]:
    document = yaml.safe_load(path.read_text())
    assert isinstance(document, dict)
    return document


def _bytes(limit: object) -> int:
    match = re.fullmatch(r"(\d+)([mg])", str(limit))
    assert match, limit
    return int(match.group(1)) * (1024**2 if match.group(2) == "m" else _GIB)


class TestOverrideFile:
    def test_it_adds_no_service_that_the_eval_file_lacks(self) -> None:
        assert set(_load(_MAC)["services"]) <= set(_load(_EVAL)["services"])

    def test_it_loads_no_production_file(self) -> None:
        text = _MAC.read_text()
        assert "include:" not in text and "extends:" not in text

    def test_the_model_is_the_mac_origin_without_v1_and_not_the_engine_port(self) -> None:
        env = _load(_MAC)["services"]["seshat-gateway-control"]["environment"]  # type: ignore[index]
        assert env["AGENT_SLM_BASE_URL"] == "http://host.docker.internal:8000"
        assert ":8502" not in _MAC.read_text().replace("Port 8502", "")

    @pytest.mark.parametrize("service", _GATEWAYS)
    def test_both_gateways_carry_the_prefix_the_cap_and_the_probe_switches(
        self, service: str
    ) -> None:
        env = _load(_MAC)["services"][service]["environment"]  # type: ignore[index]
        assert env["AGENT_LLM_SESSION_ID_PREFIX"] == "seshat-eval-"
        assert env["AGENT_LOCAL_INFERENCE_CONCURRENCY_CAP"] == "1"
        for name in (
            "AGENT_RERANKER_FALLBACK_ENABLED",
            "AGENT_PREFIX_WARMUP_ENABLED",
            "AGENT_SLM_HEALTH_PROBE_ENABLED",
            "AGENT_SLM_HEALTH_GENERATION_CHECK_ENABLED",
            "AGENT_SLM_THINKING_CANARY_ENABLED",
        ):
            assert env[name] == "false", name

    @pytest.mark.parametrize("service", _GATEWAYS)
    def test_the_host_name_resolves_on_linux_too(self, service: str) -> None:
        extra = _load(_MAC)["services"][service]["extra_hosts"]  # type: ignore[index]
        assert "host.docker.internal:host-gateway" in extra

    def test_it_does_not_touch_a_parity_key_of_the_base_file(self) -> None:
        names = set(parity.parity_names(_EVAL))
        for service, definition in _load(_MAC)["services"].items():
            env = definition.get("environment", {})
            assert not names & set(env), (service, sorted(names & set(env)))

    @pytest.mark.parametrize("service", _GATEWAYS)
    def test_the_reranker_runs_on_the_voyage_key_alone_and_never_falls_back(
        self, service: str
    ) -> None:
        # The owner allowed the managed reranker for this stack (2026-12-24). The key comes from
        # the env file with an empty default (`:-`, never `:?`). Reranking stays on, and with no
        # key the primary fails at once and the order stays as it came. The fallback posts
        # `/v1/rerank` to the model server, outside the one-request limit: it must stay off.
        env = _load(_MAC)["services"][service]["environment"]  # type: ignore[index]
        assert env["AGENT_VOYAGE_API_KEY"] == "${AGENT_VOYAGE_API_KEY:-}"
        assert env["AGENT_RERANKER_FALLBACK_ENABLED"] == "false"
        assert "AGENT_RERANKER_ENABLED" not in env  # the default (on) holds; no key means no call
        assert "AGENT_RERANKER_ENDPOINT" not in env

    def test_the_voyage_key_stays_out_of_the_base_eval_file(self) -> None:
        # FRE-1372: the VPS eval gateways hold no tool credential. Only the Mac file adds this one.
        env = _load(_EVAL)["services"]["seshat-gateway-treatment"]["environment"]  # type: ignore[index]
        assert "AGENT_VOYAGE_API_KEY" not in env
        assert "AGENT_VOYAGE_API_KEY" in parity.parity_names()

    def test_the_neo4j_jvm_value_is_one_flag_with_no_line_break(self) -> None:
        # Neo4j writes each line of this value as its own setting. A second flag on a new line
        # stops it with "No declared setting with name: -XX" (seen on the Mac, 2026-12-24).
        value = _load(_MAC)["services"]["neo4j-eval"]["environment"]["NEO4J_server_jvm_additional"]  # type: ignore[index]
        assert value == "-XX:UseSVE=0"
        assert "\n" not in value and "\r" not in value and " " not in value

    def test_the_prefix_and_cap_are_literals_not_interpolations(self) -> None:
        text = _MAC.read_text()
        for line in text.splitlines():
            if line.strip().startswith(("AGENT_LLM_SESSION_ID_PREFIX", "AGENT_LOCAL_INFERENCE")):
                assert "${" not in line


class TestMemory:
    def _limits(self) -> dict[str, int]:
        services = _load(_EVAL)["services"]
        return {name: _bytes(services[name]["mem_limit"]) for name in (*_SUBSTRATE, *_GATEWAYS)}  # type: ignore[index]

    def test_all_six_containers_together_stay_below_5_gib(self) -> None:
        assert sum(self._limits().values()) < 5 * _GIB

    def test_with_one_gateway_the_stack_stays_below_4_gib(self) -> None:
        limits = self._limits()
        assert sum(v for k, v in limits.items() if k != _GATEWAYS[1]) < 4 * _GIB

    def test_no_container_is_without_a_limit(self) -> None:
        for name, definition in _load(_EVAL)["services"].items():
            assert "mem_limit" in definition, name  # type: ignore[operator]


@pytest.mark.skipif(shutil.which("docker") is None, reason="requires the docker compose CLI")
class TestRenderedProject:
    def _config(self, tmp_path: Path) -> dict[str, dict[str, object]]:
        env_file = tmp_path / "render.env"
        env_file.write_text("AGENT_OWNER_EMAIL=owner@example.test\n")
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                "render-check",
                "--env-file",
                str(env_file),
                "-f",
                str(_EVAL),
                "-f",
                str(_MAC),
                "config",
                "--format",
                "json",
            ],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        import json

        return json.loads(result.stdout)

    def test_the_project_holds_the_six_eval_services_and_no_other(self, tmp_path: Path) -> None:
        config = self._config(tmp_path)
        assert set(config["services"]) == {*_SUBSTRATE, *_GATEWAYS}

    def test_every_container_is_one_that_the_plan_guard_allows(self, tmp_path: Path) -> None:
        from scripts.eval.compose_plan_guard import eval_container_names

        allowed = eval_container_names(_EVAL)
        names = {s["container_name"] for s in self._config(tmp_path)["services"].values()}
        assert names <= allowed

    def test_the_gateways_call_the_mac_model_server_and_no_production_store(
        self, tmp_path: Path
    ) -> None:
        for service in _GATEWAYS:
            env = self._config(tmp_path)["services"][service]["environment"]
            assert env["AGENT_SLM_BASE_URL"] == "http://host.docker.internal:8000"
            assert "caddy" not in str(env)
            assert env["AGENT_NEO4J_URI"] == "bolt://neo4j-eval:7687"
            assert "postgres-eval" in env["AGENT_DATABASE_URL"]
            assert env["AGENT_ELASTICSEARCH_URL"] == "http://elasticsearch-eval:9200"


class TestModelEndpoint:
    """AC-2, offline: the catalog resolves to the Mac origin with `/v1`, and to the right model."""

    def test_the_primary_resolves_to_the_mac_endpoint_and_the_model_name(self) -> None:
        from personal_agent.config.model_loader import load_model_config, resolve_role_definition
        from personal_agent.config.settings import get_settings

        settings = get_settings().model_copy(
            update={"slm_base_url": "http://host.docker.internal:8000"}
        )
        config = load_model_config(settings=settings)
        primary = resolve_role_definition("primary", config=config)
        sub_agent = resolve_role_definition("sub_agent", config=config)
        assert primary is not None and sub_agent is not None
        # FRE-2028: the primary and the sub agent can be two models. Both are on the Mac server.
        assert primary.provider == "slm_local" and sub_agent.provider == "slm_local"
        assert primary.endpoint == "http://host.docker.internal:8000/v1"
        assert sub_agent.endpoint == "http://host.docker.internal:8000/v1"
        assert config.providers["slm_local"].base_url == "http://host.docker.internal:8000/v1"

    def test_the_egress_guard_lets_the_gateway_reach_the_mac_endpoint(self, tmp_path: Path) -> None:
        """The pre-dispatch guard of `_respond_local` runs in the default blocklist mode."""
        from personal_agent.config.model_loader import load_model_config, resolve_role_definition
        from personal_agent.config.settings import get_settings
        from personal_agent.security import DomainGuard, GuardMode, check_egress_or_raise

        settings = get_settings().model_copy(
            update={"slm_base_url": "http://host.docker.internal:8000"}
        )
        primary = resolve_role_definition("primary", config=load_model_config(settings=settings))
        assert primary is not None and primary.endpoint is not None
        guard = DomainGuard(
            cache_path=tmp_path / "blocklist.json", mode=GuardMode(settings.url_guard_mode)
        )
        assert settings.url_guard_mode == "blocklist"
        check_egress_or_raise(
            primary.endpoint, guard=guard
        )  # raises EgressBlockedError when refused


class TestEnvExample:
    def _entries(self) -> list[tuple[str, str]]:
        """Return (name, comment block above it) for each assignment."""
        entries: list[tuple[str, str]] = []
        block: list[str] = []
        for line in _ENV_EXAMPLE.read_text().splitlines():
            if line.startswith("#"):
                block.append(line)
            elif "=" in line and not line.startswith("#"):
                entries.append((line.split("=", 1)[0], "\n".join(block)))
                block = []
            elif not line.strip():
                block = []
        return entries

    def test_it_names_every_parity_variable(self) -> None:
        names = {n for n, _ in self._entries()}
        assert set(parity.parity_names()) <= names

    def test_each_name_is_marked_required_or_optional_and_dummy_or_not(self) -> None:
        for name, comment in self._entries():
            assert re.search(r"\b(REQUIRED|OPTIONAL)\b", comment), name
            assert re.search(r"DUMMY: (yes|no)", comment), name

    def test_it_holds_names_only_no_value_that_could_be_a_secret(self) -> None:
        for name, _ in self._entries():
            raw = [
                line
                for line in _ENV_EXAMPLE.read_text().splitlines()
                if line.startswith(f"{name}=")
            ]
            assert len(raw) == 1, name
            value = raw[0].split("=", 1)[1]
            assert value == "" or re.fullmatch(r"<[a-z0-9 ,/_-]+>", value), (name, "value")

    def test_the_secret_names_are_marked_as_secret(self) -> None:
        for name, comment in self._entries():
            if name in parity.SECRET_NAMES:
                assert "SECRET" in comment, name


# ---------------------------------------------------------------------------
# make targets
# ---------------------------------------------------------------------------


def _fake_bin(tmp_path: Path, *, uname: str, uv_exit: int = 1) -> tuple[Path, Path]:
    """A PATH directory with a recording `docker` and `uv`, and a `uname` that says `uname`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    scripts = {
        "docker": f'#!/bin/sh\necho "docker $*" >> "{calls}"\nexit 0\n',
        "uv": f'#!/bin/sh\necho "uv $*" >> "{calls}"\nexit {uv_exit}\n',
        "uname": f"#!/bin/sh\necho {uname}\n",
    }
    for name, body in scripts.items():
        target = bin_dir / name
        target.write_text(body)
        target.chmod(target.stat().st_mode | stat.S_IXUSR)
    return bin_dir, calls


def _make(
    tmp_path: Path, args: list[str], *, uname: str, uv_exit: int = 1
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir, calls = _fake_bin(tmp_path, uname=uname, uv_exit=uv_exit)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    result = subprocess.run(
        ["make", *args], cwd=_ROOT, capture_output=True, text=True, env=env, timeout=60
    )
    recorded = calls.read_text().splitlines() if calls.exists() else []
    return result, recorded


@pytest.fixture
def mac_env_file(tmp_path: Path) -> Path:
    path = tmp_path / "mac.env"
    path.write_text("AGENT_OWNER_EMAIL=owner@example.test\n")
    return path


@pytest.mark.skipif(shutil.which("make") is None, reason="requires make")
class TestMakeTargets:
    @pytest.mark.parametrize(
        "target",
        [
            "eval-mac-up",
            "eval-mac-down",
            "eval-mac-status",
            "eval-mac-remove",
            "eval-mac-isolation",
        ],
    )
    def test_a_mac_target_refuses_on_a_host_that_is_not_a_mac(
        self, tmp_path: Path, mac_env_file: Path, target: str
    ) -> None:
        result, calls = _make(
            tmp_path, [target, f"EVAL_ENV_FILE={mac_env_file}", "CONFIRM=yes"], uname="Linux"
        )
        assert result.returncode != 0
        assert "REFUSED" in result.stderr and "Mac" in result.stderr
        assert calls == []

    def test_it_refuses_the_production_env_path(self, tmp_path: Path) -> None:
        result, calls = _make(tmp_path, ["eval-mac-up"], uname="Darwin")
        assert result.returncode != 0
        assert "EVAL_ENV_FILE" in result.stderr
        assert calls == []

    def test_it_refuses_an_env_file_that_does_not_exist(self, tmp_path: Path) -> None:
        result, calls = _make(
            tmp_path, ["eval-mac-up", f"EVAL_ENV_FILE={tmp_path}/absent.env"], uname="Darwin"
        )
        assert result.returncode != 0 and calls == []

    @pytest.mark.parametrize("gateway", ["both", "", "all"])
    def test_it_refuses_a_gateway_choice_that_runs_two_at_once(
        self, tmp_path: Path, mac_env_file: Path, gateway: str
    ) -> None:
        result, calls = _make(
            tmp_path,
            ["eval-mac-up", f"EVAL_ENV_FILE={mac_env_file}", f"GATEWAY={gateway}"],
            uname="Darwin",
        )
        assert result.returncode != 0
        assert "GATEWAY" in result.stderr
        assert calls == []

    def test_remove_needs_a_confirmation(self, tmp_path: Path, mac_env_file: Path) -> None:
        result, calls = _make(
            tmp_path, ["eval-mac-remove", f"EVAL_ENV_FILE={mac_env_file}"], uname="Darwin"
        )
        assert result.returncode != 0 and "CONFIRM=yes" in result.stderr
        assert calls == []

    def test_a_refused_plan_stops_before_any_real_command(
        self, tmp_path: Path, mac_env_file: Path
    ) -> None:
        # The fake `uv` (the plan guard) exits 1: nothing but the dry-run may have run.
        result, calls = _make(
            tmp_path, ["eval-mac-up", f"EVAL_ENV_FILE={mac_env_file}"], uname="Darwin", uv_exit=1
        )
        assert result.returncode != 0
        assert len(calls) == 2
        assert calls[0].startswith("docker compose") and "--dry-run" in calls[0]
        assert calls[1].startswith("uv run python -m scripts.eval.compose_plan_guard")

    @pytest.mark.parametrize("target", ["eval-mac-up", "eval-mac-down"])
    def test_the_mac_project_never_loads_the_cloud_file(
        self, tmp_path: Path, mac_env_file: Path, target: str
    ) -> None:
        result, calls = _make(tmp_path, [target, f"EVAL_ENV_FILE={mac_env_file}"], uname="Darwin")
        assert calls, result.stderr
        assert all("docker-compose.cloud.yml" not in c for c in calls)
        assert "docker-compose.eval.mac.yml" in calls[0]

    def test_the_plan_names_the_chosen_gateway_only(
        self, tmp_path: Path, mac_env_file: Path
    ) -> None:
        _, calls = _make(
            tmp_path,
            ["eval-mac-up", f"EVAL_ENV_FILE={mac_env_file}", "GATEWAY=treatment"],
            uname="Darwin",
        )
        assert "seshat-gateway-treatment" in calls[0]
        assert "seshat-gateway-control" not in calls[0]
        assert "--no-deps" in calls[0]


@pytest.mark.skipif(shutil.which("make") is None, reason="requires make")
class TestMakeDryRun:
    """`make -n` prints the recipe without running it: the commands, in order."""

    def _dry(self, *args: str) -> str:
        result = subprocess.run(
            ["make", "-n", *args], cwd=_ROOT, capture_output=True, text=True, check=True, timeout=60
        )
        return result.stdout

    def test_the_vps_target_keeps_the_production_env_file_by_default(self) -> None:
        assert "--env-file /opt/seshat/.env up" in self._dry("eval-infra-up")

    def test_the_env_file_of_the_vps_target_can_be_set(self) -> None:
        out = self._dry("eval-infra-up", "EVAL_ENV_FILE=/some/other.env")
        assert "--env-file /some/other.env up" in out
        assert "/opt/seshat/.env" not in out

    def test_the_vps_target_still_loads_the_cloud_file(self) -> None:
        assert "-f docker-compose.cloud.yml -f docker-compose.eval.yml" in self._dry(
            "eval-infra-up"
        )

    def test_mac_up_keeps_the_plan_guard_no_deps_and_the_rebuild(self) -> None:
        out = self._dry("eval-mac-up", "EVAL_ENV_FILE=/m.env")
        assert out.index("--dry-run") < out.index("compose_plan_guard")
        assert out.index("compose_plan_guard") < out.index("--wait")
        assert "--no-deps --build --wait seshat-gateway-control" in out
        assert "--print-fingerprint" in out
        assert "docker-compose.cloud.yml" not in out

    def test_mac_up_stops_the_other_gateway_before_it_starts_one(self) -> None:
        out = self._dry("eval-mac-up", "EVAL_ENV_FILE=/m.env", "GATEWAY=treatment")
        assert out.index("stop seshat-gateway-control") < out.index("--build --wait")

    def test_mac_down_is_plan_guarded(self) -> None:
        out = self._dry("eval-mac-down", "EVAL_ENV_FILE=/m.env")
        assert "compose_plan_guard --allow-empty-plan" in out
        assert "docker-compose.cloud.yml" not in out
