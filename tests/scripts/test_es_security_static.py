# ruff: noqa: D103
"""FRE-361 — static checks for Elasticsearch security: roles, bootstrap, compose, Grafana, Filebeat.

Elasticsearch security is off by default (`ES_SECURITY_ENABLED` unset). These tests pin what must
hold before and after the flip: no password name reaches the model's shell, no compose variable is
required, every client has a user and a role, and the bootstrap script refuses a bad secret file
without printing a value.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from personal_agent.tools.primitives.bash import _SCRIPT_CREDENTIAL_NAMES, CHILD_ENV_NAMES

REPO_ROOT = Path(__file__).resolve().parents[2]
ROLES_FILE = REPO_ROOT / "docker" / "elasticsearch" / "security-roles.json"
BOOTSTRAP = REPO_ROOT / "scripts" / "es-security-bootstrap.sh"
CLOUD = REPO_ROOT / "docker-compose.cloud.yml"
DATASOURCES = REPO_ROOT / "config" / "grafana" / "provisioning" / "datasources" / "datasources.yaml"
FILEBEAT = REPO_ROOT / "config" / "filebeat" / "filebeat.yml"

PASSWORD_NAMES = (
    "ELASTIC_PASSWORD",
    "ES_GATEWAY_PASSWORD",
    "ES_DEV_BROKER_PASSWORD",
    "ES_FILEBEAT_PASSWORD",
    "GRAFANA_ES_PASSWORD",
    "ES_TOOLS_RO_BASIC",
    "AGENT_ELASTICSEARCH_PASSWORD",
    "AGENT_ELASTICSEARCH_USERNAME",
)
CLIENT_USERS = {
    "seshat_gateway",
    "seshat_dev_broker",
    "filebeat_caddy",
    "grafana_es",
    "seshat_tools_ro",
}
# Privileges that would let a client change or remove data it does not own.
_WRITE_PRIVILEGES = {
    "all",
    "delete",
    "delete_index",
    "manage",
    "write",
    "maintenance",
    "create_index",
}


class TestModelShellHoldsNoElasticsearchCredential:
    def test_child_env_names_hold_no_password_name(self) -> None:
        for name in PASSWORD_NAMES:
            assert name not in CHILD_ENV_NAMES

    def test_no_script_may_read_a_password_name(self) -> None:
        for script, names in _SCRIPT_CREDENTIAL_NAMES.items():
            for name in PASSWORD_NAMES:
                assert name not in names, script

    def test_no_script_reads_the_raw_cluster_url(self) -> None:
        """The raw cluster answers 401 to a client with no user; scripts use `es-read:9200`."""
        for script, names in _SCRIPT_CREDENTIAL_NAMES.items():
            assert "AGENT_ELASTICSEARCH_URL" not in names, script


class TestRoles:
    def test_there_is_one_role_for_each_client_user(self) -> None:
        roles = json.loads(ROLES_FILE.read_text())["roles"]
        assert set(roles) == CLIENT_USERS

    def test_no_client_role_can_delete_or_manage(self) -> None:
        roles = json.loads(ROLES_FILE.read_text())["roles"]
        for name, role in roles.items():
            assert set(role["cluster"]) <= {"monitor"}, name
            for block in role["indices"]:
                assert not set(block["privileges"]) & _WRITE_PRIVILEGES, name

    @pytest.mark.parametrize("name", ["grafana_es", "seshat_tools_ro"])
    def test_read_only_roles_cannot_write(self, name: str) -> None:
        role = json.loads(ROLES_FILE.read_text())["roles"][name]
        for block in role["indices"]:
            assert not {"index", "create_doc", "auto_configure"} & set(block["privileges"]), name

    @pytest.mark.parametrize("name", ["seshat_dev_broker", "filebeat_caddy"])
    def test_ingest_roles_cannot_read_or_overwrite(self, name: str) -> None:
        role = json.loads(ROLES_FILE.read_text())["roles"][name]
        for block in role["indices"]:
            assert set(block["privileges"]) == {"create_doc", "auto_configure"}, name

    def test_the_gateway_role_covers_the_ratings_index_and_no_caddy_index(self) -> None:
        role = json.loads(ROLES_FILE.read_text())["roles"]["seshat_gateway"]
        names = [n for block in role["indices"] for n in block["names"]]
        assert "user-turn-ratings-*" in names
        assert not any(n.startswith("caddy") or n == "*" for n in names)

    def test_every_role_is_created_by_the_bootstrap_script(self) -> None:
        text = BOOTSTRAP.read_text()
        for user in CLIENT_USERS:
            assert user in text, user


@pytest.mark.skipif(shutil.which("jq") is None, reason="the bootstrap script needs jq")
class TestBootstrapRefusal:
    def _run(
        self, tmp_path: Path, elastic: str, main: str, caddy: str
    ) -> subprocess.CompletedProcess[str]:
        files = {}
        for name, body in (("elastic", elastic), ("main", main), ("caddy", caddy)):
            path = tmp_path / name
            path.write_text(body)
            files[name] = str(path)
        env = {
            "PATH": os.environ["PATH"],
            "ES_URL": "http://127.0.0.1:1",  # nothing listens: any request would fail loudly
            "ES_BOOTSTRAP_ELASTIC_ENV_FILE": files["elastic"],
            "ES_BOOTSTRAP_ENV_FILE": files["main"],
            "ES_BOOTSTRAP_CADDY_ENV_FILE": files["caddy"],
        }
        return subprocess.run(
            ["bash", str(BOOTSTRAP)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=60,
        )

    def test_empty_files_are_refused_by_name(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, "", "", "")
        assert result.returncode != 0
        for name in ("ELASTIC_PASSWORD", "ES_GATEWAY_PASSWORD", "ES_TOOLS_RO_BASIC"):
            assert name in result.stdout + result.stderr

    def test_short_and_unsafe_values_are_refused_and_never_printed(self, tmp_path: Path) -> None:
        secret_short = "tiny-pw"
        secret_space = "has space in it xx"
        result = self._run(
            tmp_path,
            f"ELASTIC_PASSWORD={secret_short}\n",
            f"ES_GATEWAY_PASSWORD={secret_space}\n",
            "",
        )
        out = result.stdout + result.stderr
        assert result.returncode != 0
        assert "shorter than 12" in out and "quote, a backslash or a space" in out
        assert secret_short not in out and secret_space not in out


class TestCompose:
    def test_security_is_off_unless_the_env_var_says_on(self) -> None:
        compose = yaml.safe_load(CLOUD.read_text())
        env = compose["services"]["elasticsearch"]["environment"]
        assert "xpack.security.enabled=${ES_SECURITY_ENABLED:-false}" in env

    def test_the_bootstrap_password_comes_from_its_own_optional_env_file(self) -> None:
        compose = yaml.safe_load(CLOUD.read_text())
        entry = compose["services"]["elasticsearch"]["env_file"][0]
        assert entry["path"].endswith(".env.elasticsearch")
        assert entry["required"] is False

    def test_the_gateway_blanks_the_other_clients_passwords(self) -> None:
        env = yaml.safe_load(CLOUD.read_text())["services"]["seshat-gateway"]["environment"]
        for name in (
            "ES_GATEWAY_PASSWORD",
            "ES_DEV_BROKER_PASSWORD",
            "ES_FILEBEAT_PASSWORD",
            "GRAFANA_ES_PASSWORD",
            "ELASTIC_PASSWORD",
        ):
            assert env[name] == "", name
        assert env["AGENT_ELASTICSEARCH_USERNAME"] == "seshat_gateway"
        assert env["AGENT_ELASTICSEARCH_PASSWORD"] == "${ES_GATEWAY_PASSWORD:-}"

    def test_the_dev_broker_has_its_own_user(self) -> None:
        compose = yaml.safe_load(CLOUD.read_text())
        broker = next(
            s for n, s in compose["services"].items() if "dev-broker" in n or "dev_broker" in n
        )
        env = broker["environment"]
        assert env["AGENT_ELASTICSEARCH_USERNAME"] == "seshat_dev_broker"
        assert env["AGENT_ELASTICSEARCH_PASSWORD"] == "${ES_DEV_BROKER_PASSWORD:-}"

    def test_filebeat_gets_only_its_own_password(self) -> None:
        env = yaml.safe_load(CLOUD.read_text())["services"]["filebeat"]["environment"]
        assert env == {"ES_FILEBEAT_PASSWORD": "${ES_FILEBEAT_PASSWORD:-}"}

    def test_the_healthcheck_never_puts_the_password_in_an_argument_list(self) -> None:
        compose = yaml.safe_load(CLOUD.read_text())
        test = compose["services"]["elasticsearch"]["healthcheck"]["test"]
        command = test[-1]
        assert "-K -" in command
        assert "-u " not in command and "--user" not in command
        assert "$$ELASTIC_PASSWORD" in command

    def test_the_gateway_wait_loop_accepts_a_401(self) -> None:
        text = CLOUD.read_text()
        assert "curl -sf http://elasticsearch:9200/_cluster/health" not in text
        assert '!= "000"' in text

    def test_no_compose_command_needs_an_elasticsearch_variable(self) -> None:
        text = CLOUD.read_text()
        for name in PASSWORD_NAMES + ("ES_SECURITY_ENABLED",):
            assert f"${{{name}:?" not in text, name

    @pytest.mark.skipif(shutil.which("docker") is None, reason="requires the docker compose CLI")
    def test_it_renders_with_no_elasticsearch_variable_set(self) -> None:
        keep = {
            "PATH": os.environ["PATH"],
            "HOME": os.environ.get("HOME", "/tmp"),
            "POSTGRES_PASSWORD": "test",
            "SESHAT_APP_PASSWORD": "test",
            "NEO4J_PASSWORD": "test",
            "AGENT_OWNER_EMAIL": "test@example.com",
            "GRAFANA_ADMIN_PASSWORD": "test",
            "GRAFANA_RO_PASSWORD": "test",
            "CF_ACCESS_TEAM_DOMAIN": "team.example.test",
            "GRAFANA_CF_ACCESS_AUD": "0" * 64,
        }
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                "docker-compose.cloud.yml",
                "-f",
                "tests/scripts/fixtures/gateway_render_override.yml",
                "config",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            env=keep,
            check=True,
        )
        rendered = yaml.safe_load(result.stdout)
        es_env = rendered["services"]["elasticsearch"]["environment"]
        assert es_env["xpack.security.enabled"] == "false"
        gateway = rendered["services"]["seshat-gateway"]["environment"]
        assert gateway["AGENT_ELASTICSEARCH_PASSWORD"] == ""
        assert gateway["AGENT_ELASTICSEARCH_USERNAME"] == "seshat_gateway"


class TestGrafanaDatasources:
    def test_every_elasticsearch_datasource_logs_in_as_the_read_user(self) -> None:
        document = yaml.safe_load(DATASOURCES.read_text())
        es = [d for d in document["datasources"] if d["type"] == "elasticsearch"]
        assert len(es) == 8
        for source in es:
            assert source["basicAuth"] is True, source["name"]
            assert source["basicAuthUser"] == "grafana_es", source["name"]
            assert source["secureJsonData"]["basicAuthPassword"] == "$GRAFANA_ES_PASSWORD"

    def test_no_datasource_file_holds_a_literal_password(self) -> None:
        text = DATASOURCES.read_text()
        for line in text.splitlines():
            if "basicAuthPassword" in line:
                assert "$GRAFANA_ES_PASSWORD" in line


class TestFilebeat:
    def test_filebeat_logs_in_with_an_env_password(self) -> None:
        document = yaml.safe_load(FILEBEAT.read_text())
        output = document["output.elasticsearch"]
        assert output["username"] == "filebeat_caddy"
        assert output["password"] == "${ES_FILEBEAT_PASSWORD:}"
