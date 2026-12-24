# ruff: noqa: D103
"""FRE-1052 -- the transport event retention is seven days, in every place that names it."""

from __future__ import annotations

from personal_agent.config.config_guard import repo_root
from personal_agent.config.setting_classes import NEXT_TURN_SETTINGS
from personal_agent.config.settings import AppConfig
from personal_agent.service.settings_menu_groups import _BY_GROUP

_NAME = "ws_event_ttl_hours"


def test_the_default_is_seven_days() -> None:
    assert AppConfig.model_fields[_NAME].default == 168


def test_the_description_names_both_uses_and_the_value() -> None:
    description = AppConfig.model_fields[_NAME].description or ""
    assert "168" in description
    assert "replay" in description and "diagnosis" in description


def test_the_setting_is_in_every_registry() -> None:
    assert _NAME in NEXT_TURN_SETTINGS or _NAME in _all_restart_settings()
    assert any(_NAME in names for names in _BY_GROUP.values())


def test_the_config_inventory_row_shows_the_new_default() -> None:
    inventory = (repo_root() / "docs" / "reference" / "CONFIG_INVENTORY.md").read_text()
    row = next(line for line in inventory.splitlines() if f"`{_NAME}`" in line and "AGENT_" in line)
    assert "| `168` |" in row


def _all_restart_settings() -> frozenset[str]:
    from personal_agent.config.setting_classes import NEXT_RESTART_SETTINGS

    return NEXT_RESTART_SETTINGS
