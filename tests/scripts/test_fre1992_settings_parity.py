# ruff: noqa: D101, D102, D103
"""FRE-1992: the parity check compares every effective setting, and names a difference.

The copy cannot be reached from this host. These tests seed a difference between two settings
objects and check the logic of the comparison, the list of allowed differences and the output.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import SecretStr
from scripts.eval import eval_env_parity as parity

from personal_agent.config import settings
from personal_agent.config import settings_digest as digest
from personal_agent.config.settings import AppConfig

_SALT = "test-salt-1992"
_SEEDED = "sk-seeded-secret-value-31c9"


def _manifest(config: AppConfig = settings, salt: str = _SALT) -> dict[str, object]:
    return digest.build_manifest(config, salt)


def _write(path: Path, manifest: dict[str, object], noise: bool = False) -> Path:
    # A real run prints log lines before the manifest line. They must not matter.
    prefix = (
        "app_config_loaded debug=False\nconversation_max_history_messages=20\n" if noise else ""
    )
    path.write_text(prefix + digest.LINE_PREFIX + json.dumps(manifest) + "\n")
    return path


def _run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    production: AppConfig,
    copy: AppConfig,
    *extra: str,
) -> tuple[int, str]:
    prod_file = _write(tmp_path / "prod.txt", _manifest(production), noise=True)
    copy_file = _write(tmp_path / "copy.txt", _manifest(copy), noise=True)
    code = parity.main(
        ["settings-check", "--production", str(prod_file), "--copy", str(copy_file), *extra]
    )
    return code, capsys.readouterr().out


def _flip(name: str, **more: object) -> AppConfig:
    return settings.model_copy(update={name: not getattr(settings, name), **more})


class TestTheCheckFailsOnADifferenceThatIsNotAllowed:
    def test_the_present_copy_equal_to_production_passes(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out = _run(tmp_path, capsys, settings, settings.model_copy())
        assert code == 0
        assert out.strip().endswith("PARITY OK")

    def test_a_setting_changed_only_in_production_fails_with_its_name(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The case of the ticket: freshness_enabled is set in production only.
        production = _flip("freshness_enabled")
        code, out = _run(tmp_path, capsys, production, settings)
        assert code == 1
        assert re.search(r"^DIFF\s+freshness_enabled\b", out, re.MULTILINE)
        assert "PARITY FAILED: 1 of" in out

    def test_every_failing_name_is_listed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        production = settings.model_copy(
            update={
                "freshness_enabled": not settings.freshness_enabled,
                "graph_quality_governance_enabled": not settings.graph_quality_governance_enabled,
            }
        )
        code, out = _run(tmp_path, capsys, production, settings)
        assert code == 1
        assert "freshness_enabled" in out and "graph_quality_governance_enabled" in out

    def test_a_setting_that_only_one_image_has_fails(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        prod_manifest = _manifest()
        copy_manifest = _manifest()
        del copy_manifest["digests"]["freshness_enabled"]  # type: ignore[attr-defined]
        copy_manifest["digests"]["brand_new_setting"] = "0" * 64  # type: ignore[index]
        prod_file = _write(tmp_path / "p.txt", prod_manifest)
        copy_file = _write(tmp_path / "c.txt", copy_manifest)
        code = parity.main(
            ["settings-check", "--production", str(prod_file), "--copy", str(copy_file)]
        )
        out = capsys.readouterr().out
        assert code == 1
        assert re.search(r"^ONLY_IN_PRODUCTION\s+freshness_enabled", out, re.MULTILINE)
        assert re.search(r"^ONLY_IN_COPY\s+brand_new_setting", out, re.MULTILINE)

    def test_a_different_salt_is_an_error_not_a_pass(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        prod_file = _write(tmp_path / "p.txt", _manifest(salt="one"))
        copy_file = _write(tmp_path / "c.txt", _manifest(salt="two"))
        code = parity.main(
            ["settings-check", "--production", str(prod_file), "--copy", str(copy_file)]
        )
        assert code == 2
        assert "different salts" in capsys.readouterr().err

    def test_an_empty_copy_is_an_error_not_a_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The copy could not start: the pipe of the Makefile gives no line at all.
        prod_file = _write(tmp_path / "p.txt", _manifest())
        monkeypatch.setattr(sys, "stdin", open(os.devnull))  # noqa: SIM115
        code = parity.main(["settings-check", "--production", str(prod_file), "--copy", "-"])
        assert code == 2
        assert "no settings manifest" in capsys.readouterr().err


class TestAllowedDifferences:
    def test_an_allowed_difference_passes_and_shows_its_reason(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        copy = settings.model_copy(update={"neo4j_uri": "bolt://somewhere-else:7687"})
        code, out = _run(tmp_path, capsys, settings, copy)
        assert code == 0
        assert re.search(r"^ALLOWED\s+neo4j_uri\s+.+", out, re.MULTILINE)

    def test_a_difference_next_to_an_allowed_one_still_fails(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        copy = _flip("freshness_enabled", neo4j_uri="bolt://somewhere-else:7687")
        code, out = _run(tmp_path, capsys, settings, copy)
        assert code == 1
        assert re.search(r"^DIFF\s+freshness_enabled\b", out, re.MULTILINE)
        assert re.search(r"^ALLOWED\s+neo4j_uri\b", out, re.MULTILINE)

    def test_a_dummy_secret_passes_only_when_named(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        production = settings.model_copy(update={"openai_api_key": _SEEDED})
        copy = settings.model_copy(update={"openai_api_key": "dummy"})
        assert _run(tmp_path, capsys, production, copy)[0] == 1
        code, out = _run(
            tmp_path, capsys, production, copy, "--allow-dummy", "AGENT_OPENAI_API_KEY"
        )
        assert code == 0
        assert re.search(r"^DUMMY\s+openai_api_key\b", out, re.MULTILINE)

    def test_allow_dummy_refuses_a_name_that_is_not_a_secret(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _ = _run(
            tmp_path, capsys, settings, settings, "--allow-dummy", "AGENT_ENABLE_MEMORY_GRAPH"
        )
        assert code == 2

    def test_the_committed_list_is_well_formed(self) -> None:
        allowed = parity.load_allowed()
        assert allowed
        for name, entry in allowed.items():
            assert name in AppConfig.model_fields, f"{name} is not an AppConfig field"
            assert entry.category in {"address", "credential", "off_on_purpose", "build"}
            assert len(entry.reason) > 20, name

    def test_the_list_holds_no_address_no_host_and_no_value(self) -> None:
        text = (parity.repo_root() / "config/eval_parity_allowed_differences.yaml").read_text()
        assert not re.search(r"https?://|://|@|\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text)

    def test_the_two_settings_of_the_ticket_are_not_allowed(self) -> None:
        # They change how the memory ranks. A copy that differs here is a real fault.
        allowed = parity.load_allowed()
        assert "freshness_enabled" not in allowed
        assert "graph_quality_governance_enabled" not in allowed

    def test_a_malformed_entry_is_refused(self, tmp_path: Path) -> None:
        for body in (
            "allowed:\n  - {name: x, category: address, reason: ''}\n",
            "allowed:\n  - {name: x, category: nonsense, reason: because}\n",
            "allowed:\n  - {name: x, category: build, reason: a}\n  - {name: x, category: build, reason: b}\n",
        ):
            path = tmp_path / "bad.yaml"
            path.write_text(body)
            with pytest.raises(ValueError):
                parity.load_allowed(path)


class TestNoValueLeaves:
    def test_neither_the_manifest_nor_the_output_holds_a_value(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        production = settings.model_copy(
            update={"exa_api_key": SecretStr(_SEEDED), "owner_name": "Seeded Owner Name"}
        )
        copy = settings.model_copy(update={"exa_api_key": SecretStr("other-seeded-value")})
        manifest_text = json.dumps(_manifest(production))
        code, out = _run(tmp_path, capsys, production, copy)
        assert code == 1
        for value in (_SEEDED, "Seeded Owner Name", "other-seeded-value"):
            assert value not in manifest_text
            assert value not in out
        assert re.search(r"^DIFF\s+exa_api_key\b", out, re.MULTILINE)

    def test_two_different_secrets_give_two_digests(self) -> None:
        # model_dump(mode="json") masks a SecretStr, so every secret would match.
        one = _manifest(settings.model_copy(update={"exa_api_key": SecretStr("a")}))
        two = _manifest(settings.model_copy(update={"exa_api_key": SecretStr("b")}))
        assert one["digests"]["exa_api_key"] != two["digests"]["exa_api_key"]  # type: ignore[index]

    def test_the_digest_depends_on_the_salt(self) -> None:
        assert _manifest(salt="a")["digests"]["debug"] != _manifest(salt="b")["digests"]["debug"]  # type: ignore[index]


class TestDigest:
    def test_every_field_has_a_digest_and_every_type_has_a_stable_form(self) -> None:
        digests = digest.digest_settings(settings, _SALT)
        assert set(digests) == set(AppConfig.model_fields)

    def test_a_set_has_one_form_whatever_its_order(self) -> None:
        assert digest.canonical({"b", "a", "c"}) == ["a", "b", "c"]
        assert digest.canonical(frozenset({3, 1, 2})) == [1, 2, 3]

    def test_a_type_without_a_stable_form_is_refused(self) -> None:
        with pytest.raises(TypeError):
            digest.canonical(object())

    def test_the_kind_and_version_agree_in_both_modules(self) -> None:
        assert parity._SETTINGS_KIND == digest.MANIFEST_KIND
        assert parity._SETTINGS_VERSION == digest.MANIFEST_VERSION
        assert parity._SETTINGS_LINE_PREFIX == digest.LINE_PREFIX

    def test_two_processes_with_other_hash_seeds_agree_and_the_line_is_alone(self) -> None:
        # The real entry point, as the gateway image runs it. Log lines of the settings load go
        # to stdout too, and only the prefixed line is the manifest.
        outputs = []
        for seed in ("1", "2"):
            env = {**os.environ, "PYTHONHASHSEED": seed}
            done = subprocess.run(  # noqa: S603
                [sys.executable, "-m", "personal_agent.config.settings_digest", "--salt", _SALT],
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
                check=True,
            )
            lines = [ln for ln in done.stdout.splitlines() if ln.startswith(digest.LINE_PREFIX)]
            assert len(lines) == 1
            outputs.append(parity.parse_settings_manifest(done.stdout))
        assert outputs[0]["digests"] == outputs[1]["digests"]
        assert set(outputs[0]["digests"]) == set(AppConfig.model_fields)  # type: ignore[call-overload]


class TestSaltCommand:
    def test_it_prints_the_salt_of_a_manifest(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        prod_file = _write(tmp_path / "p.txt", _manifest(), noise=True)
        assert parity.main(["settings-salt", "--production", str(prod_file)]) == 0
        assert capsys.readouterr().out.strip() == _SALT
