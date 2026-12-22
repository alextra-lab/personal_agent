"""The calendar settings (FRE-1747): secret types, load-time checks, and no echo of a bad value.

A settings validation error in this repository once printed a tail of the value (FRE-1628). The
key is a credential, so every test here builds an invalid value around a unique marker and
checks that the marker is in no part of the error text.
"""

from __future__ import annotations

import base64
import json

import pytest
from pydantic import BaseModel, SecretStr, ValidationError, field_validator

from personal_agent.config import _google_calendar_key as key_module
from personal_agent.config.settings import AppConfig
from tests._helpers.fake_google_calendar import SA_EMAIL, make_key

_MARKER = "CANARY-7f3c91-DO-NOT-ECHO"


def _b64(payload: object) -> str:
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _bad_key_values() -> list[str]:
    """Invalid key values that each carry the marker in a place that an echo would show."""
    pem = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"
    return [
        f"{_MARKER}-not-base64!!",
        base64.b64encode(f"{_MARKER} is not json".encode()).decode(),
        _b64([_MARKER]),
        _b64(
            {"type": "authorized_user", "client_email": f"{_MARKER}@x.invalid", "private_key": pem}
        ),
        _b64({"type": "service_account", "client_email": _MARKER, "private_key": pem}),
        _b64({"type": "service_account", "client_email": SA_EMAIL, "private_key": _MARKER}),
        _b64({"type": "service_account", "client_email": SA_EMAIL}),
    ]


@pytest.mark.parametrize("value", _bad_key_values())
def test_an_invalid_key_stops_the_settings_load_without_echoing_any_part_of_it(value: str) -> None:
    """The error names the field and the rule. The value, whole or in part, is not in it."""
    with pytest.raises(ValidationError) as caught:
        AppConfig.model_validate({"google_calendar_sa_key_b64": value})
    text = f"{caught.value!s}|{caught.value!r}"
    assert "google_calendar_sa_key_b64" in text
    assert _MARKER not in text
    assert "input_value" not in text
    assert value[:12] not in text and value[-12:] not in text


@pytest.mark.parametrize("value", ["a/b", "../x", "a b", f"{_MARKER}/x", "x?y", "x" * 300])
def test_an_invalid_calendar_id_stops_the_settings_load_without_echoing_it(value: str) -> None:
    """A calendar id that is not one plain path segment is refused, and not repeated."""
    with pytest.raises(ValidationError) as caught:
        AppConfig.model_validate({"google_calendar_id": value})
    text = f"{caught.value!s}|{caught.value!r}"
    assert "google_calendar_id" in text
    assert _MARKER not in text
    assert "input_value" not in text


def test_the_check_would_catch_an_echo_if_the_input_were_not_hidden() -> None:
    """Seeded negative: the same failure on a model that shows its input does print the marker."""

    class Leaky(BaseModel):
        key: str

        @field_validator("key")
        @classmethod
        def _check(cls, value: str) -> str:
            raise ValueError("bad key")

    with pytest.raises(ValidationError) as caught:
        Leaky(key=f"{_MARKER}-abcdef")
    assert _MARKER in str(caught.value)


def test_a_valid_key_and_id_load_as_secret_values() -> None:
    """The key loads, and both values are SecretStr that hide themselves in repr."""
    key_b64, private_pem, _ = make_key()
    config = AppConfig.model_validate(
        {"google_calendar_sa_key_b64": key_b64, "google_calendar_id": "cal-1@group.example.invalid"}
    )
    assert isinstance(config.google_calendar_sa_key_b64, SecretStr)
    assert isinstance(config.google_calendar_id, SecretStr)
    shown = repr(config.google_calendar_sa_key_b64) + repr(config.google_calendar_id)
    assert key_b64 not in shown and "cal-1" not in shown
    dumped = config.model_dump_json()
    assert key_b64 not in dumped and private_pem not in dumped and "cal-1" not in dumped


def test_the_key_may_use_the_url_safe_alphabet_and_have_no_padding() -> None:
    """A value from `base64 -w0` works, and so does a URL-safe or unpadded one."""
    key_b64, _, _ = make_key()
    parsed = key_module.parse_service_account_key(key_b64)
    urlsafe = key_b64.replace("+", "-").replace("/", "_").rstrip("=")
    assert key_module.parse_service_account_key(urlsafe) == parsed


@pytest.mark.parametrize("blank", [None, "", "   "])
def test_blank_settings_mean_unset_and_startup_does_not_fail(blank: str | None) -> None:
    """With both values empty the settings load, and both are None."""
    config = AppConfig.model_validate(
        {"google_calendar_sa_key_b64": blank, "google_calendar_id": blank}
    )
    assert config.google_calendar_sa_key_b64 is None
    assert config.google_calendar_id is None


def test_the_environment_names_are_the_ones_that_the_report_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AGENT_GOOGLE_CALENDAR_SA_KEY_B64 and AGENT_GOOGLE_CALENDAR_ID bind to the two fields."""
    key_b64, _, _ = make_key()
    monkeypatch.setenv("AGENT_GOOGLE_CALENDAR_SA_KEY_B64", key_b64)
    monkeypatch.setenv("AGENT_GOOGLE_CALENDAR_ID", "cal-1@group.example.invalid")
    config = AppConfig()
    assert config.google_calendar_sa_key_b64 is not None
    assert config.google_calendar_sa_key_b64.get_secret_value() == key_b64
    assert config.google_calendar_id is not None
    monkeypatch.setenv("AGENT_GOOGLE_CALENDAR_SA_KEY_B64", f"{_MARKER}-bad")
    with pytest.raises(ValidationError) as caught:
        AppConfig()
    assert _MARKER not in str(caught.value)


def test_the_calendar_id_check_accepts_the_shapes_google_uses() -> None:
    """Group, primary-style and holiday-style ids are plain segments."""
    for good in (
        "abc123@group.calendar.google.com",
        "someone@example.invalid",
        "en.usa#holiday@group.v.calendar.google.com",
    ):
        assert key_module.valid_calendar_id(good), good
    for bad in ("", "a/b", "a\\b", "..", "a..b", "a b", "a%2Fb", "a?b"):
        assert not key_module.valid_calendar_id(bad), bad
