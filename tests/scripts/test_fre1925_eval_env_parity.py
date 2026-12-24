# ruff: noqa: D101, D102, D103
"""FRE-1925 AC-3: the env parity check compares names and values and prints no secret."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts.eval import eval_env_parity as parity

from tests.personal_agent.config.test_docker_compose_eval_yaml import _BEHAVIOUR_KEYS

_SECRET_VALUE = "sk-secret-value-7f3a91"
_OWNER_VALUE = "owner-private-value-55c2"


def _write_env(path: Path, overrides: dict[str, str] | None = None) -> Path:
    values = {name: "1" for name in parity.parity_names()}
    values.update(
        {
            "AGENT_ANTHROPIC_API_KEY": _SECRET_VALUE,
            "AGENT_OPENAI_API_KEY": _SECRET_VALUE + "-o",
            "AGENT_MANAGED_EMBEDDING_TOKEN": _SECRET_VALUE + "-m",
            "AGENT_OWNER_EMAIL": _OWNER_VALUE + "@example.test",
            "AGENT_OWNER_NAME": _OWNER_VALUE,
            "AGENT_RECALL_SIMILARITY_FLOOR": "0.35",
        }
    )
    values.update(overrides or {})
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return path


class TestNames:
    def test_the_list_covers_every_fre1372_behaviour_key(self) -> None:
        assert set(_BEHAVIOUR_KEYS) <= set(parity.parity_names())

    def test_the_list_covers_the_two_cloud_credentials(self) -> None:
        names = set(parity.parity_names())
        assert {"AGENT_OPENAI_API_KEY", "AGENT_ANTHROPIC_API_KEY"} <= names

    def test_the_list_covers_the_voyage_key_that_only_the_mac_file_passes(self) -> None:
        # FRE-1925: the reranker key is in docker-compose.eval.mac.yml, not in the base file.
        assert "AGENT_VOYAGE_API_KEY" in set(parity.parity_names())
        assert "AGENT_VOYAGE_API_KEY" in parity.SECRET_NAMES

    def test_stack_local_credentials_are_not_compared_with_production(self) -> None:
        assert not [n for n in parity.parity_names() if "EVAL" in n.split("_")]

    def test_every_name_that_looks_like_a_credential_is_a_secret(self) -> None:
        for name in parity.parity_names():
            if any(w in name for w in ("KEY", "TOKEN", "PASSWORD", "SECRET", "EMAIL")):
                assert name in parity.SECRET_NAMES, name


class TestCompare:
    def test_equal_files_pass(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        mac = _write_env(tmp_path / "mac.env")
        assert parity.main(["check", "--env-file", str(mac), "--against-env-file", str(prod)]) == 0

    def test_a_different_non_secret_value_fails_and_is_shown(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        prod = _write_env(tmp_path / "prod.env")
        mac = _write_env(tmp_path / "mac.env", {"AGENT_RECALL_SIMILARITY_FLOOR": "0.5"})
        code = parity.main(["check", "--env-file", str(mac), "--against-env-file", str(prod)])
        out = capsys.readouterr().out
        assert code == 1
        assert "DIFF" in out and "AGENT_RECALL_SIMILARITY_FLOOR" in out
        assert "0.35" in out and "0.5" in out

    def test_a_missing_name_fails(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        mac = _write_env(tmp_path / "mac.env", {"AGENT_LOCATION_ENABLED": ""})
        assert parity.main(["check", "--env-file", str(mac), "--against-env-file", str(prod)]) == 1

    def test_a_different_secret_fails(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        mac = _write_env(tmp_path / "mac.env", {"AGENT_OPENAI_API_KEY": "dummy"})
        assert parity.main(["check", "--env-file", str(mac), "--against-env-file", str(prod)]) == 1

    def test_a_dummy_secret_passes_only_when_named(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        mac = _write_env(tmp_path / "mac.env", {"AGENT_OPENAI_API_KEY": "dummy"})
        args = ["check", "--env-file", str(mac), "--against-env-file", str(prod)]
        assert parity.main([*args, "--allow-dummy", "AGENT_OPENAI_API_KEY"]) == 0
        assert parity.main([*args, "--allow-dummy", "AGENT_ANTHROPIC_API_KEY"]) == 1

    def test_allow_dummy_refuses_a_non_secret_name(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        mac = _write_env(tmp_path / "mac.env")
        code = parity.main(
            [
                "check",
                "--env-file",
                str(mac),
                "--against-env-file",
                str(prod),
                "--allow-dummy",
                "AGENT_ENABLE_MEMORY_GRAPH",
            ]
        )
        assert code == 2

    def test_a_secret_empty_here_and_set_in_production_is_missing(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        mac = _write_env(tmp_path / "mac.env", {"AGENT_MANAGED_EMBEDDING_TOKEN": ""})
        manifest = parity.build_manifest(parity.read_values(prod, parity.parity_names()))
        findings = parity.compare(manifest, parity.read_values(mac, parity.parity_names()))
        by_name = {f.name: f for f in findings}
        assert by_name["AGENT_MANAGED_EMBEDDING_TOKEN"].status == "MISSING"


class TestNoSecretIsPrinted:
    """Seeded negative: a secret on every path of the output (match, diff, dummy, manifest)."""

    def test_the_manifest_holds_no_secret_value(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        manifest = json.dumps(
            parity.build_manifest(parity.read_values(prod, parity.parity_names()))
        )
        assert _SECRET_VALUE not in manifest
        assert _OWNER_VALUE not in manifest
        assert "example.test" not in manifest

    def test_the_manifest_is_salted(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        values = parity.read_values(prod, parity.parity_names())
        first = parity.build_manifest(values)
        second = parity.build_manifest(values)
        assert first["entries"]["AGENT_OPENAI_API_KEY"] != second["entries"]["AGENT_OPENAI_API_KEY"]  # type: ignore[index]

    @pytest.mark.parametrize("variant", ["equal", "differs", "dummy"])
    def test_no_output_carries_a_secret(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], variant: str
    ) -> None:
        prod = _write_env(tmp_path / "prod.env")
        overrides = {
            "equal": {},
            "differs": {
                "AGENT_ANTHROPIC_API_KEY": "other-" + _SECRET_VALUE,
                "AGENT_OWNER_NAME": "other-" + _OWNER_VALUE,
            },
            "dummy": {"AGENT_OPENAI_API_KEY": "other-" + _SECRET_VALUE},
        }[variant]
        mac = _write_env(tmp_path / "mac.env", overrides)
        parity.main(
            [
                "check",
                "--env-file",
                str(mac),
                "--against-env-file",
                str(prod),
                "--allow-dummy",
                "AGENT_OPENAI_API_KEY",
            ]
        )
        captured = capsys.readouterr()
        text = captured.out + captured.err
        assert _SECRET_VALUE not in text
        assert _OWNER_VALUE not in text
        assert "example.test" not in text

    def test_the_manifest_command_prints_json_only(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        prod = _write_env(tmp_path / "prod.env")
        assert parity.main(["manifest", "--env-file", str(prod)]) == 0
        out = capsys.readouterr().out
        assert json.loads(out)["version"] == 1
        assert _SECRET_VALUE not in out

    def test_a_check_against_a_manifest_file_works(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        mac = _write_env(tmp_path / "mac.env")
        manifest_path = tmp_path / "m.json"
        manifest_path.write_text(
            json.dumps(parity.build_manifest(parity.read_values(prod, parity.parity_names())))
        )
        assert parity.main(["check", "--env-file", str(mac), "--against", str(manifest_path)]) == 0

    def test_a_missing_env_file_is_a_usage_error(self, tmp_path: Path) -> None:
        prod = _write_env(tmp_path / "prod.env")
        code = parity.main(
            ["check", "--env-file", str(tmp_path / "absent.env"), "--against-env-file", str(prod)]
        )
        assert code == 2
