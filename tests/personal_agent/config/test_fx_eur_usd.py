# ruff: noqa: D101, D102, D103
"""One EUR to USD rate for all of Seshat (FRE-1927).

AC-1: one rate exists, and a test fails when a second one appears in ``config/`` or ``src/``.
AC-2: the broker limit, the model prices and the ledger rows all read that rate.
"""

from __future__ import annotations

import ast
import re
from decimal import Decimal
from pathlib import Path

import pytest
import structlog
import yaml
from pydantic import ValidationError

from personal_agent.config import fx
from personal_agent.config.fx import EurUsdRate, eur_usd_rate, load_eur_usd
from personal_agent.config.model_loader import load_model_config
from personal_agent.config.settings import AppConfig
from personal_agent.dev_broker.config import load_broker_config

_REPO = Path(__file__).resolve().parents[3]
_FILE = _REPO / "config" / "fx" / "eur_usd.yaml"
_RATE = Decimal("1.10635")


class TestTheFile:
    def test_the_committed_value_is_the_ecb_monthly_average_of_november_2026(self) -> None:
        record = load_eur_usd()
        assert record.rate == _RATE
        assert record.month == "2026-11"
        assert record.series == "EXR.M.USD.EUR.SP00.A"
        assert eur_usd_rate() == _RATE

    def test_the_rate_is_a_string_in_the_file_so_that_it_stays_exact(self) -> None:
        assert yaml.safe_load(_FILE.read_text(encoding="utf-8"))["rate"] == "1.10635"

    @pytest.mark.parametrize(
        "bad",
        [
            {"rate": "0", "month": "2026-11", "series": "S"},
            {"rate": "-1.1", "month": "2026-11", "series": "S"},
            {"rate": "NaN", "month": "2026-11", "series": "S"},
            {"rate": "1.1", "month": "2026-13", "series": "S"},
            {"rate": "1.1", "month": "Nov 2026", "series": "S"},
            {"rate": "1.1", "month": "2026-11"},
            {"rate": "1.1", "month": "2026-11", "series": "S", "second_rate": "1.2"},
        ],
    )
    def test_a_wrong_file_is_refused(self, bad: dict[str, str]) -> None:
        with pytest.raises(ValidationError):
            EurUsdRate.model_validate(bad)

    def test_a_missing_file_is_an_error_not_a_default(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_eur_usd(tmp_path / "absent.yaml")


class TestTheReaders:
    def test_the_broker_month_limit_uses_the_file(self) -> None:
        """The month limit of EUR 30 for coding jobs is USD 33.1905, not USD 35.40."""
        config = load_broker_config()
        assert config.month_cap_eur == Decimal("30.00")
        assert config.month_cap_usd == Decimal("30.00") * _RATE == Decimal("33.1905")

    def test_the_broker_file_holds_no_rate(self) -> None:
        raw = yaml.safe_load((_REPO / "config" / "dev_agent" / "broker.yaml").read_text())
        assert "eur_to_usd" not in raw

    @pytest.mark.parametrize(
        ("key", "eur_input", "eur_output"),
        [
            ("glm-5.3-scaleway", Decimal("1.80"), Decimal("5.50")),
            ("deepseek-v4.1-flash-scaleway", Decimal("0.60"), Decimal("1.80")),
            ("qwen3.8-27b-ovh", Decimal("0.40"), Decimal("2.70")),
        ],
    )
    def test_a_price_that_the_provider_bills_in_eur_is_converted_at_load(
        self, key: str, eur_input: Decimal, eur_output: Decimal
    ) -> None:
        definition = load_model_config().models[key]
        assert definition.input_cost_per_token == pytest.approx(
            float(eur_input * _RATE / 1_000_000), rel=1e-12
        )
        assert definition.output_cost_per_token == pytest.approx(
            float(eur_output * _RATE / 1_000_000), rel=1e-12
        )

    def test_the_catalog_file_holds_those_prices_in_eur_only(self) -> None:
        raw = yaml.safe_load((_REPO / "config" / "models.yaml").read_text())["models"]
        for key in ("glm-5.3-scaleway", "deepseek-v4.1-flash-scaleway", "qwen3.8-27b-ovh"):
            assert "input_cost_per_token" not in raw[key], key
            assert "output_cost_per_token" not in raw[key], key
            assert raw[key]["input_cost_per_token_eur"] > 0
            assert raw[key]["output_cost_per_token_eur"] > 0

    def test_the_embedder_keeps_a_eur_price_and_gets_no_usd_price(self) -> None:
        """An embedder is never registered into litellm's price map (FRE-974)."""
        embedder = load_model_config().models["embedding"]
        assert embedder.input_cost_per_token_eur == pytest.approx(1e-7)
        assert embedder.input_cost_per_token is None

    def test_a_hand_written_usd_price_that_disagrees_with_the_eur_price_is_refused(self) -> None:
        entry = load_model_config().models["glm-5.3-scaleway"].model_dump(mode="json")
        entry["input_cost_per_token"] = entry["input_cost_per_token"] * 1.04
        with pytest.raises(ValidationError, match="input_cost_per_token"):
            type(load_model_config().models["glm-5.3-scaleway"]).model_validate(entry)

    def test_the_old_setting_is_gone(self) -> None:
        assert "eur_usd_rate" not in AppConfig.model_fields


class TestAStoredOverrideOfTheRemovedSetting:
    def test_a_saved_row_of_eur_usd_rate_never_reaches_the_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A start does not fail on a row of a removed field: the row is not usable (FRE-1927)."""
        from personal_agent.config import setting_overrides

        monkeypatch.setattr(setting_overrides, "setting_rows", lambda: {"eur_usd_rate": 1.5})
        assert setting_overrides.usable_setting_rows() == {}


class TestAnOldEnvironmentVariable:
    def test_it_is_ignored_with_one_warning_that_never_prints_its_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from personal_agent.config import env_loader

        monkeypatch.setenv("AGENT_EUR_USD_RATE", "9.99-secret-marker")
        monkeypatch.setattr(env_loader, "_legacy_eur_usd_warned", False)
        with structlog.testing.capture_logs() as logs:
            assert load_eur_usd().rate == _RATE
            assert load_eur_usd().rate == _RATE
        warnings = [e for e in logs if e["event"] == "legacy_eur_usd_rate_env_ignored"]
        assert len(warnings) == 1
        assert warnings[0]["variable"] == "AGENT_EUR_USD_RATE"
        assert "9.99-secret-marker" not in repr(logs)

    def test_a_clean_environment_logs_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from personal_agent.config import env_loader

        monkeypatch.delenv("AGENT_EUR_USD_RATE", raising=False)
        monkeypatch.setattr(env_loader, "_legacy_eur_usd_warned", False)
        with structlog.testing.capture_logs() as logs:
            load_eur_usd()
        assert not [e for e in logs if e["event"] == "legacy_eur_usd_rate_env_ignored"]


class TestTheFileReachesEveryImage:
    def test_the_gateway_image_copies_all_of_config(self) -> None:
        """The dev broker and the eval gateways run this image (Dockerfile.gateway)."""
        dockerfile = (_REPO / "Dockerfile.gateway").read_text()
        assert re.search(r"^COPY config/ config/$", dockerfile, re.MULTILINE)

    def test_the_build_context_does_not_drop_the_file(self) -> None:
        patterns = [
            line.strip()
            for line in (_REPO / ".dockerignore").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        for pattern in patterns:
            assert not pattern.rstrip("/").startswith(("config", "/config")), pattern
            assert "fx" not in pattern.split("/"), pattern

    @pytest.mark.parametrize(
        "compose", sorted(p.name for p in _REPO.glob("docker-compose*.yml")), ids=str
    )
    def test_no_compose_file_binds_a_path_over_the_file(self, compose: str) -> None:
        text = (_REPO / compose).read_text()
        assert "config/fx" not in text
        assert not re.search(r":\s*/app/config\b", text)

    def test_the_eval_and_cloud_stacks_build_the_gateway_image(self) -> None:
        for name in ("docker-compose.eval.yml", "docker-compose.cloud.yml"):
            text = (_REPO / name).read_text()
            assert "dockerfile: Dockerfile.gateway" in text, name


# ── AC-1: no second rate ─────────────────────────────────────────────────────────────────────────

_RATE_NAME = re.compile(r"(?i)(eur\w*_(to_)?usd|usd_(per_)?eur|eur_usd|euro_dollar)")
_ALLOWED = {Path("config/fx/eur_usd.yaml"), Path("src/personal_agent/config/fx.py")}
#: Text files outside config/ and src/ that can carry a rate as an environment value.
_TEXT_GLOBS = ("docker-compose*.yml", ".env.example")


def _yaml_keys(node: object) -> list[str]:
    keys: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            keys.append(str(key))
            keys.extend(_yaml_keys(value))
    elif isinstance(node, list):
        for item in node:
            keys.extend(_yaml_keys(item))
    return keys


def _holds_a_number(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant):
            if isinstance(sub.value, (int, float)) and not isinstance(sub.value, bool):
                return True
            if isinstance(sub.value, str):
                try:
                    float(sub.value)
                except ValueError:
                    continue
                return True
    return False


def _target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Attribute):
        return [target.attr]
    return []


def find_second_rates(root: Path) -> list[str]:
    """Return every place under ``root`` that defines a EUR to USD rate besides the one file."""
    found: list[str] = []
    for path in sorted((root / "config").rglob("*.yaml")):
        rel = path.relative_to(root)
        if rel in _ALLOWED:
            continue
        for key in _yaml_keys(yaml.safe_load(path.read_text(encoding="utf-8"))):
            if _RATE_NAME.search(key):
                found.append(f"{rel}: key {key}")
    for path in sorted((root / "src").rglob("*.py")):
        rel = path.relative_to(root)
        if rel in _ALLOWED:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            value: ast.AST | None = None
            if isinstance(node, ast.Assign):
                names = [n for t in node.targets for n in _target_names(t)]
                value = node.value
            elif isinstance(node, ast.AnnAssign):
                names = _target_names(node.target)
                value = node.value
            elif isinstance(node, ast.keyword) and node.arg:
                names, value = [node.arg], node.value
            elif isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values, strict=True):
                    if isinstance(k, ast.Constant) and isinstance(k.value, str):
                        if _RATE_NAME.search(k.value) and _holds_a_number(v):
                            found.append(f"{rel}:{k.lineno}: dict key {k.value}")
            if value is not None and _holds_a_number(value):
                found.extend(
                    f"{rel}:{node.lineno}: {name}" for name in names if _RATE_NAME.search(name)
                )
    for pattern in _TEXT_GLOBS:
        for path in sorted(root.glob(pattern)):
            if re.search(r"(?i)EUR_USD|EUR_TO_USD", path.read_text(encoding="utf-8")):
                found.append(f"{path.relative_to(root)}: text")
    return found


class TestNoSecondRate:
    def test_the_repository_holds_one_rate(self) -> None:
        assert find_second_rates(_REPO) == []

    @pytest.mark.parametrize(
        ("relpath", "content"),
        [
            ("config/dev_agent/broker.yaml", 'eur_to_usd: "1.18"\n'),
            ("config/other.yaml", "nested:\n  - usd_per_eur: 0.9\n"),
            ("src/personal_agent/a.py", "EUR_USD_RATE = 1.14\n"),
            ("src/personal_agent/b.py", "class C:\n    eur_usd_rate: float = 1.14\n"),
            ("src/personal_agent/c.py", "x = dict(eur_to_usd='1.18')\n"),
            ("src/personal_agent/d.py", "x = {'eur_usd': 1.2}\n"),
            (
                "docker-compose.cloud.yml",
                "services:\n  a:\n    environment:\n      AGENT_EUR_USD_RATE: 1.1\n",
            ),
        ],
    )
    def test_a_second_rate_fails_the_scan(self, tmp_path: Path, relpath: str, content: str) -> None:
        """The scan is seeded: it finds a rate in each shape that the repository could take."""
        for sub in ("config", "src/personal_agent"):
            (tmp_path / sub).mkdir(parents=True, exist_ok=True)
        target = tmp_path / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        assert find_second_rates(tmp_path) != []

    def test_a_read_of_the_one_rate_is_not_a_second_rate(self, tmp_path: Path) -> None:
        (tmp_path / "config").mkdir()
        source = tmp_path / "src" / "personal_agent"
        source.mkdir(parents=True)
        (source / "reader.py").write_text(
            "from personal_agent.config.fx import eur_usd_rate\ncost = 5 * eur_usd_rate()\n"
        )
        assert find_second_rates(tmp_path) == []


def test_the_module_has_the_path_of_the_committed_file() -> None:
    assert fx.DEFAULT_EUR_USD_PATH == _FILE
