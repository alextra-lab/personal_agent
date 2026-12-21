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
    "ES_FILEBEAT_HERMES_PASSWORD",
    "GRAFANA_ES_PASSWORD",
    "ES_BACKUP_PASSWORD",
    "ES_TOOLS_RO_BASIC",
    "AGENT_ELASTICSEARCH_PASSWORD",
    "AGENT_ELASTICSEARCH_USERNAME",
)
CLIENT_USERS = {
    "seshat_gateway",
    "seshat_dev_broker",
    "filebeat_caddy",
    "filebeat_hermes",
    "grafana_es",
    "seshat_backup",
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

    @pytest.mark.parametrize("name", ["grafana_es", "seshat_tools_ro", "seshat_backup"])
    def test_read_only_roles_cannot_write(self, name: str) -> None:
        role = json.loads(ROLES_FILE.read_text())["roles"][name]
        for block in role["indices"]:
            assert not {"index", "create_doc", "auto_configure"} & set(block["privileges"]), name

    @pytest.mark.parametrize("name", ["seshat_dev_broker", "filebeat_caddy", "filebeat_hermes"])
    def test_ingest_roles_cannot_read_or_overwrite(self, name: str) -> None:
        role = json.loads(ROLES_FILE.read_text())["roles"][name]
        for block in role["indices"]:
            assert set(block["privileges"]) == {"create_doc", "auto_configure"}, name

    def test_the_gateway_role_covers_the_ratings_index_and_no_caddy_index(self) -> None:
        role = json.loads(ROLES_FILE.read_text())["roles"]["seshat_gateway"]
        names = [n for block in role["indices"] for n in block["names"]]
        assert "user-turn-ratings-*" in names
        assert not any(n.startswith("caddy") or n == "*" for n in names)

    def test_the_backup_role_is_read_only_on_four_families_with_no_cluster_privilege(self) -> None:
        """FRE-1881: the nightly export reads the indices that cannot be rebuilt, and nothing else."""
        role = json.loads(ROLES_FILE.read_text())["roles"]["seshat_backup"]
        assert role["cluster"] == []
        assert [set(block["privileges"]) for block in role["indices"]] == [
            {"read", "view_index_metadata"}
        ]
        names = {n for block in role["indices"] for n in block["names"]}
        assert names == {
            "user-turn-ratings-*",
            "agent-captains-captures-*",
            "agent-captains-reflections-*",
            "agent-insights-*",
        }

    def test_the_hermes_shipper_role_writes_one_index_family_and_nothing_else(self) -> None:
        """FRE-1854: one index entry, create_doc and auto_configure only, on hermes-telemetry-*."""
        role = json.loads(ROLES_FILE.read_text())["roles"]["filebeat_hermes"]
        assert role["cluster"] == ["monitor"]
        assert [block["names"] for block in role["indices"]] == [["hermes-telemetry-*"]]
        assert set(role["indices"][0]["privileges"]) == {"create_doc", "auto_configure"}

    def test_only_the_shipper_writes_and_only_grafana_reads_the_hermes_family(self) -> None:
        roles = json.loads(ROLES_FILE.read_text())["roles"]
        touching = {
            name
            for name, role in roles.items()
            for block in role["indices"]
            for index in block["names"]
            if index == "*" or "hermes-telemetry-".startswith(index.rstrip("*"))
        }
        assert touching == {"filebeat_hermes", "grafana_es"}
        # No other client reads or writes it: not the gateway, not the model's read user.
        for name in ("seshat_gateway", "seshat_dev_broker", "filebeat_caddy", "seshat_tools_ro"):
            names = [n for block in roles[name]["indices"] for n in block["names"]]
            assert not any("hermes" in n for n in names), name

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
        assert "shorter than 12" in out and "outside [A-Za-z0-9._~+=-]" in out
        assert secret_short not in out and secret_space not in out

    @pytest.mark.parametrize(
        "secret", ["abc$defghijklm1", "abc'defghijklm1", "abc!defghijklm1", "abc#defghijklm1"]
    )
    def test_a_dollar_sign_or_other_shell_character_is_refused(
        self, tmp_path: Path, secret: str
    ) -> None:
        """Compose interpolates `$` in .env, and Grafana expands `$` in provisioning."""
        result = self._run(tmp_path, f"ELASTIC_PASSWORD={secret}\n", "", "")
        out = result.stdout + result.stderr
        assert result.returncode != 0
        assert "ELASTIC_PASSWORD holds a character outside [A-Za-z0-9._~+=-]" in out
        assert secret not in out

    def test_the_hermes_shipper_password_is_checked_by_name(self, tmp_path: Path) -> None:
        secret = "short-pw"
        result = self._run(tmp_path, "", f"ES_FILEBEAT_HERMES_PASSWORD={secret}\n", "")
        out = result.stdout + result.stderr
        assert result.returncode != 0
        assert "ES_FILEBEAT_HERMES_PASSWORD is shorter than 12" in out
        assert secret not in out
        empty = self._run(tmp_path, "", "", "")
        assert "ES_FILEBEAT_HERMES_PASSWORD is missing or empty" in empty.stdout + empty.stderr

    def test_the_backup_password_is_checked_by_name(self, tmp_path: Path) -> None:
        secret = "short-pw"
        result = self._run(tmp_path, "", f"ES_BACKUP_PASSWORD={secret}\n", "")
        out = result.stdout + result.stderr
        assert result.returncode != 0
        assert "ES_BACKUP_PASSWORD is shorter than 12" in out
        assert secret not in out
        empty = self._run(tmp_path, "", "", "")
        assert "ES_BACKUP_PASSWORD is missing or empty" in empty.stdout + empty.stderr

    def test_the_allowed_characters_pass_the_check(self, tmp_path: Path) -> None:
        good = "Ab1._~+=-Cd2xyz"
        result = self._run(tmp_path, f'ELASTIC_PASSWORD="{good}"\n', "", "")
        out = result.stdout + result.stderr
        assert "ELASTIC_PASSWORD holds" not in out
        assert "ELASTIC_PASSWORD is" not in out  # not missing, not short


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
            "ES_FILEBEAT_HERMES_PASSWORD",
            "GRAFANA_ES_PASSWORD",
            "ES_BACKUP_PASSWORD",
            "ELASTIC_PASSWORD",
        ):
            assert env[name] == "", name
        assert env["AGENT_ELASTICSEARCH_USERNAME"] == "seshat_gateway"
        assert env["AGENT_ELASTICSEARCH_PASSWORD"] == "${ES_GATEWAY_PASSWORD:-}"
        # The refusal for an empty password follows the flag, so a rebuild before the flip starts.
        assert env["AGENT_ELASTICSEARCH_SECURITY_ENABLED"] == "${ES_SECURITY_ENABLED:-false}"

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

    def test_the_hermes_shipper_gets_only_its_own_password(self) -> None:
        env = yaml.safe_load(CLOUD.read_text())["services"]["filebeat-hermes"]["environment"]
        assert env == {"ES_FILEBEAT_HERMES_PASSWORD": "${ES_FILEBEAT_HERMES_PASSWORD:-}"}

    def test_the_elasticsearch_healthcheck_sends_no_credential_and_accepts_a_401(self) -> None:
        """The gateway, Grafana and Filebeat wait on this check. A login would tie them to the
        stored `elastic` password, so a rotation of it would stop them."""
        compose = yaml.safe_load(CLOUD.read_text())
        command = compose["services"]["elasticsearch"]["healthcheck"]["test"][-1]
        assert "ELASTIC_PASSWORD" not in command
        assert "-K" not in command and "-u " not in command and "--user" not in command
        assert "HTTP401" in command
        assert "green" in command and "yellow" in command

    def test_the_caddy_healthcheck_does_not_print_the_adapted_config(self) -> None:
        """`wget -O-` printed the whole config, with the es-read token, to the Docker health log."""
        compose = yaml.safe_load(CLOUD.read_text())
        test = compose["services"]["caddy"]["healthcheck"]["test"]
        assert "-O-" not in test and "-qO-" not in test
        assert test[test.index("-O") + 1] == "/dev/null"
        assert "-S" not in test and "--server-response" not in test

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
        assert gateway["AGENT_ELASTICSEARCH_SECURITY_ENABLED"] == "false"
        assert gateway["AGENT_ELASTICSEARCH_USERNAME"] == "seshat_gateway"


class TestGrafanaDatasources:
    def test_every_elasticsearch_datasource_logs_in_as_the_read_user(self) -> None:
        document = yaml.safe_load(DATASOURCES.read_text())
        es = [d for d in document["datasources"] if d["type"] == "elasticsearch"]
        assert len(es) == 9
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
    def test_the_hermes_shipper_logs_in_as_its_own_user(self) -> None:
        hermes = REPO_ROOT / "config" / "filebeat" / "filebeat-hermes.yml"
        output = yaml.safe_load(hermes.read_text())["output.elasticsearch"]
        assert output["username"] == "filebeat_hermes"
        assert output["password"] == "${ES_FILEBEAT_HERMES_PASSWORD:}"

    def test_filebeat_logs_in_with_an_env_password(self) -> None:
        document = yaml.safe_load(FILEBEAT.read_text())
        output = document["output.elasticsearch"]
        assert output["username"] == "filebeat_caddy"
        assert output["password"] == "${ES_FILEBEAT_PASSWORD:}"


_LIB = REPO_ROOT / "scripts" / "lib" / "es_elastic.sh"
_HOST_SCRIPTS = (
    "scripts/setup-elasticsearch.sh",
    "scripts/reindex-agent-logs.sh",
    "scripts/soak/fre-380-stage1-soak.sh",
)


def _bash(
    snippet: str, env_file: Path | None, extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], **(extra or {})}
    if env_file is not None:
        env["ES_SETUP_ENV_FILE"] = str(env_file)
    return subprocess.run(
        ["bash", "-c", f'source "{_LIB}"; {snippet}'],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=30,
    )


class TestHostScriptCredentialHelper:
    """The three host scripts and the bootstrap read a password the same way (FRE-361 review)."""

    def test_every_host_script_uses_the_shared_helper(self) -> None:
        for script in _HOST_SCRIPTS:
            text = (REPO_ROOT / script).read_text()
            assert "lib/es_elastic.sh" in text, script
            assert "es_load_elastic_password" in text, script
            assert "sed -n 's/^ELASTIC_PASSWORD=" not in text, script  # no private reader
        assert "lib/es_elastic.sh" in BOOTSTRAP.read_text()

    def test_surrounding_quotes_are_stripped(self, tmp_path: Path) -> None:
        for line in ('ELASTIC_PASSWORD="Abcdefghij1234"', "ELASTIC_PASSWORD='Abcdefghij1234'"):
            f = tmp_path / "env"
            f.write_text(line + "\n")
            result = _bash('es_load_elastic_password; printf "%s" "$_ES_PASSWORD"', f)
            assert result.returncode == 0
            assert result.stdout == "Abcdefghij1234"

    def test_an_unsafe_password_is_refused_without_printing_it(self, tmp_path: Path) -> None:
        f = tmp_path / "env"
        f.write_text("ELASTIC_PASSWORD=Abcdef$ghij1234\n")
        result = _bash("es_load_elastic_password; echo reached", f)
        assert result.returncode != 0
        assert "reached" not in result.stdout
        assert "Abcdef$ghij1234" not in result.stdout + result.stderr
        assert "outside [A-Za-z0-9._~+=-]" in result.stderr

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
    def test_an_unreadable_file_gives_a_clear_message_and_no_value(self, tmp_path: Path) -> None:
        f = tmp_path / "env"
        f.write_text("ELASTIC_PASSWORD=Abcdefghij1234\n")
        f.chmod(0o000)
        try:
            result = _bash('es_load_elastic_password; printf "[%s]" "$_ES_PASSWORD"', f)
        finally:
            f.chmod(0o600)
        assert result.returncode == 0  # right with security off: no credential, no stop
        assert result.stdout == "[]"
        assert "cannot read it" in result.stderr
        assert "Abcdefghij1234" not in result.stdout + result.stderr

    def test_a_missing_file_is_silent(self, tmp_path: Path) -> None:
        result = _bash('es_load_elastic_password; printf "[%s]" "$_ES_PASSWORD"', tmp_path / "none")
        assert result.stdout == "[]"
        assert result.stderr == ""

    def test_the_environment_wins_over_the_file(self, tmp_path: Path) -> None:
        f = tmp_path / "env"
        f.write_text("ELASTIC_PASSWORD=Fromfile12345\n")
        result = _bash(
            'es_load_elastic_password; printf "%s" "$_ES_PASSWORD"',
            f,
            {"ELASTIC_PASSWORD": "Fromenv123456"},
        )
        assert result.stdout == "Fromenv123456"

    def test_the_credential_is_not_in_the_curl_argument_list(self, tmp_path: Path) -> None:
        """A stub `curl` prints its arguments. The password must not be among them."""
        stub = tmp_path / "bin"
        stub.mkdir()
        curl = stub / "curl"
        curl.write_text('#!/bin/bash\nfor a in "$@"; do echo "ARG:$a"; done\n')
        curl.chmod(0o755)
        result = _bash(
            "es_load_elastic_password; es_curl -s http://x/",
            None,
            {"ELASTIC_PASSWORD": "Fromenv123456", "PATH": f"{stub}:{os.environ['PATH']}"},
        )
        assert "ARG:-K" in result.stdout and "ARG:http://x/" in result.stdout
        assert "Fromenv123456" not in result.stdout + result.stderr
