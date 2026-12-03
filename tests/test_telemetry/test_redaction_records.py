"""The wider patterns, the email option and the time bounds of the shared filter (FRE-1799).

Every secret-shaped value below is synthetic.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from personal_agent.telemetry.es_logger import ElasticsearchLogger
from personal_agent.telemetry.redaction import detect_secrets, redact_mapping, redact_text

TOKEN = "Zq8rT5vX2mK9pL4wN7"  # noqa: S105 - synthetic
EMAIL = "susan.example@contoso.com"

# --------------------------------------------------------------------------
# Wider patterns: a true hit and a harmless neighbour for each
# --------------------------------------------------------------------------

HITS: list[tuple[str, str]] = [
    ("credential_pair", '{"password": "' + TOKEN + '"}'),
    ("credential_pair", "{'api_key': '" + TOKEN + "'}"),
    ("credential_pair", 'os.environ["API_KEY"] = "' + TOKEN + '"'),
    ("credential_pair", "os.environ['DB_PASSWORD']='" + TOKEN + "'"),
    ("credential_pair", 'inside json text: {\\"token\\": \\"' + TOKEN + '\\"}'),
    ("bearer_token", 'curl -H "Authorization: Bearer ' + TOKEN + '"'),
    ("bearer_token", '{"Authorization": "Bearer ' + TOKEN + '"}'),
    ("bearer_token", "Authorization: Bearer " + TOKEN),
]

NEIGHBOURS: list[tuple[str, str]] = [
    ("number under a key", '{"max_token": 4096, "retries": 3}'),
    ("variable under a key", "config['password'] = password_var"),
    ("env lookup", 'os.environ["API_KEY"] = os.environ.get("OTHER_KEY")'),
    ("env read only", 'key = os.environ["API_KEY"]'),
    ("placeholder in angle brackets", '{"token": "<your-token>"}'),
    ("shell variable", '{"password": "${PGPASSWORD}"}'),
    ("conventional placeholder", '{"secret": "changeme"}'),
    ("example value", '{"api_key": "example-key-value"}'),
    ("short value", '{"token": "abc"}'),
    ("key name only", '{"api_key_name": "prod", "token_count": "12"}'),
    ("prose", "The bearer authentication scheme sends the credential in a header."),
    ("placeholder after bearer", 'curl -H "Authorization: Bearer <token>"'),
    ("variable after bearer", 'curl -H "Authorization: Bearer ${TOKEN}"'),
    ("word after bearer without digit", "Authorization: Bearer abcdefghijklmnopqrstuvwxyz"),
]


@pytest.mark.parametrize(("kind", "raw"), HITS)
def test_a_wider_pattern_redacts_the_value_and_keeps_the_key(kind: str, raw: str) -> None:
    """A wider pattern redacts the value and keeps the key."""
    result = redact_text(raw)

    assert TOKEN not in result
    assert f"[REDACTED:{kind}]" in result
    assert kind in detect_secrets(raw), "detect_secrets must agree with redact_text"
    # The key and the structure around the value stay, so a reader sees what was there.
    assert result.split("[REDACTED")[0] in raw


@pytest.mark.parametrize(("label", "raw"), NEIGHBOURS)
def test_a_harmless_neighbour_of_a_wider_pattern_is_left_alone(label: str, raw: str) -> None:
    """A harmless neighbour of a wider pattern is left alone."""
    assert redact_text(raw) == raw, label
    assert detect_secrets(raw) == (), label


def test_the_wider_patterns_are_idempotent() -> None:
    """The wider patterns are idempotent."""
    for _kind, raw in HITS:
        once = redact_text(raw)
        assert redact_text(once) == once


# --------------------------------------------------------------------------
# The email option
# --------------------------------------------------------------------------


def test_keep_email_leaves_the_address_and_still_redacts_a_secret() -> None:
    """Keep email leaves the address and still redacts a secret."""
    raw = f"mail {EMAIL} with PGPASSWORD=hunter2hunter2 psql"

    kept = redact_text(raw, keep_email=True)
    default = redact_text(raw)

    assert EMAIL in kept
    assert "hunter2hunter2" not in kept
    assert EMAIL not in default
    assert "[REDACTED:email]" in default


def test_keep_email_reaches_nested_values_and_detect_secrets() -> None:
    """Keep email reaches nested values and detect secrets."""
    doc = {"a": [{"b": f"write to {EMAIL} now"}], "password": "hunter2hunter2"}

    kept = redact_mapping(doc, keep_email=True)

    assert kept["a"] == [{"b": f"write to {EMAIL} now"}]
    assert kept["password"] == "[REDACTED:credential_field]"
    assert detect_secrets(f"write to {EMAIL} now") == ("email",)
    assert detect_secrets(f"write to {EMAIL} now", keep_email=True) == ()


@pytest.mark.asyncio
async def test_a_log_event_still_redacts_the_email_address() -> None:
    """The option is for the records only: ``agent-logs-*`` keeps its email pattern."""
    from unittest.mock import AsyncMock

    logger = ElasticsearchLogger()
    client = AsyncMock()
    client.index = AsyncMock(return_value={"_id": "doc-1"})
    logger.client = client

    await logger.log_event("note", {"message": f"reach me at {EMAIL}"}, trace_id="t1")

    doc = client.index.call_args.kwargs["document"]
    assert EMAIL not in doc["message"]
    assert "[REDACTED:email]" in doc["message"]


# --------------------------------------------------------------------------
# Time bounds: 50 KB and 200 KB of unlucky text
# --------------------------------------------------------------------------

UNLUCKY: dict[str, Callable[[int], str]] = {
    "jwt_head_repeated": lambda n: "eyJ-" * (n // 4),
    "jwt_head_with_dots": lambda n: "eyJaaaaaaaa." * (n // 12),
    "jwt_dot_then_long_payload": lambda n: "eyJaaaaaaaa." + "b" * n,
    "jwt_dot_payload_repeated": lambda n: ("eyJaaaaaaaa." + "b" * 9000) * (n // 9012),
    "jwt_head_then_long_run": lambda n: "eyJ" + "a" * n,
    "begin_markers": lambda n: "-----BEGIN PRIVATE KEY-----" * (n // 27),
    "begin_rsa_markers": lambda n: "-----BEGIN RSA PRIVATE KEY-----\n" * (n // 32),
    "begin_then_filler": lambda n: "-----BEGIN PRIVATE KEY-----" + "A" * n,
    "begin_filler_repeated": lambda n: ("-----BEGIN PRIVATE KEY-----" + "A" * 500) * (n // 527),
    "begin_prefix_run": lambda n: "-----BEGIN " + "A " * (n // 2),
    "letters": lambda n: "a" * n,
    "double_quotes": lambda n: '"' * n,
    "single_quotes": lambda n: "'" * n,
    "open_brackets": lambda n: "[" * n,
    "close_brackets": lambda n: "]" * n,
    "spaces": lambda n: " " * n,
    "key_words_spaced": lambda n: "password " * (n // 9),
    "key_quote_repeated": lambda n: 'password"' * (n // 9),
    "pair_prefix_repeated": lambda n: '"password": "' * (n // 14),
    "pair_prefix_then_run": lambda n: '"password": "' + "a" * n,
    "pair_escaped_repeated": lambda n: 'token\\": \\"' * (n // 11),
    "key_then_spaces": lambda n: "password" + " " * n,
    "bearer_repeated": lambda n: "Bearer " * (n // 7),
    "bearer_then_run": lambda n: "Bearer " + "a" * n,
    "bearer_short_words": lambda n: "bearer abcdefgh " * (n // 16),
    "bearer_then_spaces": lambda n: "bearer" + " " * n,
}


@pytest.mark.parametrize("size", [50_000, 200_000])
@pytest.mark.parametrize("shape", sorted(UNLUCKY))
@pytest.mark.parametrize("keep_email", [False, True])
def test_unlucky_text_is_scanned_in_bounded_time(shape: str, size: int, keep_email: bool) -> None:
    """The filter runs in the event loop of the gateway (FRE-1419, FRE-1799)."""
    text = UNLUCKY[shape](size)

    started = time.monotonic()
    redact_text(text, keep_email=keep_email)
    elapsed = time.monotonic() - started

    assert elapsed < 0.5, f"{shape} at {size} bytes took {elapsed:.2f} s"


def test_a_real_private_key_still_goes_after_the_bound() -> None:
    """A real private key still goes after the bound."""
    body = "MIIEowIBAAKCAQEA" * 200  # about 3.2 KiB, as a 4096-bit key
    pem = f"-----BEGIN RSA PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----"

    result = redact_text(f"key follows:\n{pem}\nend")

    assert body not in result
    assert "[REDACTED:private_key]" in result


def test_a_private_key_after_an_unfinished_marker_is_still_redacted() -> None:
    """A private key after an unfinished marker is still redacted."""
    pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkq\n-----END PRIVATE KEY-----"

    result = redact_text("-----BEGIN PRIVATE KEY----- cut here\n" + pem)

    assert "MIIEvQIBADANBgkq" not in result


def test_a_real_jwt_still_goes_after_the_bound() -> None:
    """A token with an 8 KiB payload (many group claims) is still redacted."""
    for payload_chars in (520, 8_000):
        jwt = (
            "eyJ" + "0FAKEHEADER0" + "." + "eyJ" + "a1" * (payload_chars // 2) + "." + "S1gn" * 100
        )

        result = redact_text(f"token {jwt} end")

        assert jwt[:20] not in result
        assert "[REDACTED:jwt]" in result
