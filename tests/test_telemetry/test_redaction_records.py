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
    "jwt_long_header": lambda n: "eyJ" + "a" * n + ".bbbbbbbb.cccccccc",
    "jwt_many_dot_parts": lambda n: ".".join(["eyJaaaaaaaa"] + ["bbbbbbbb"] * (n // 9)),
    "jwt_dotted_heads": lambda n: "a.eyJ" * (n // 5),
    "jwt_hyphen_heads": lambda n: "-eyJaaaaaaaa" * (n // 12),
    "pem_cut_body": lambda n: "-----BEGIN PRIVATE KEY-----\n" + "A" * n,
    "pem_cut_lines": lambda n: "-----BEGIN PRIVATE KEY-----\n" + "AAAAAAAAAAAAAAAA\n" * (n // 17),
    "pem_headers_with_body": lambda n: "-----BEGIN PRIVATE KEY-----\nAAAAAAAAAAAA\n" * (n // 41),
    "pem_headers_and_ends": lambda n: (
        "-----BEGIN PRIVATE KEY-----AAAAAAAA-----END X-----" * (n // 50)
    ),
    "pair_spaces_value": lambda n: '"password": "' + "a " * (n // 2),
    "pair_escaped_value": lambda n: '{\\"token\\": \\"' + "a1" * (n // 2),
    "pair_backslashes": lambda n: '"password": "' + "\\" * n,
    "pair_quote_repeated": lambda n: '"secret": "abcdefgh' * (n // 20),
    "pair_other_quote": lambda n: "'password': 'a\"" * (n // 16),
    "basic_repeated": lambda n: "Basic " * (n // 6),
    "basic_then_run": lambda n: "Basic " + "a" * n,
    "basic_then_base64": lambda n: "Basic " + "aB1+" * (n // 4),
    "double_hyphen_words": lambda n: "--a" * (n // 3),
    "dotted_letters": lambda n: "a." * (n // 2),
    "bare_pair_repeated": lambda n: 'password = "' * (n // 12),
    "bare_pair_then_run": lambda n: 'password = "' + "a b " * (n // 4),
    "bare_pair_other_quote": lambda n: "password = '" + 'a"' * (n // 2),
    "pem_body_then_prose": lambda n: (
        "-----BEGIN PRIVATE KEY-----\n" + ("A" * 64 + "\n") * (n // 65)
    ),
    "pem_many_cut_keys": lambda n: (
        ("-----BEGIN PRIVATE KEY-----\n" + "A" * 64 + "\nprose. ") * (n // 100)
    ),
    "pem_header_lines": lambda n: "-----BEGIN RSA PRIVATE KEY-----\n" + "DEK-Info: x\n" * (n // 13),
}


@pytest.mark.parametrize("size", [50_000, 200_000])
@pytest.mark.parametrize("shape", sorted(UNLUCKY))
@pytest.mark.parametrize("keep_email", [False, True])
def test_unlucky_text_is_scanned_in_bounded_time(shape: str, size: int, keep_email: bool) -> None:
    """The filter runs in the event loop of the gateway (FRE-1419, FRE-1799).

    The limit finds a pattern that is worse than linear, not a slow runner: the slowest shape
    takes about 0.4 s, and the pattern that took 0.74 s at 50 KB would take about 12 s at 200 KB.
    """
    text = UNLUCKY[shape](size)

    started = time.monotonic()
    redact_text(text, keep_email=keep_email)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, f"{shape} at {size} bytes took {elapsed:.2f} s"


def test_a_private_key_over_16_kib_is_redacted_to_its_end_marker() -> None:
    """The old pattern had no size bound; a key body of 40 KiB (not real, but possible) goes."""
    body = "MIIEvQIBADANBgkq" * 2_500
    text = f"before\n-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\nafter"

    assert redact_text(text) == "before\n[REDACTED:private_key]\nafter"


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


# --------------------------------------------------------------------------
# Review of PR #1498: nothing weaker than the old filter, and gaps in the new forms
# --------------------------------------------------------------------------


def _b64(chars: int, seed: str) -> str:
    """Return ``chars`` base64url characters built from a seed (synthetic)."""
    return (seed * (chars // len(seed) + 1))[:chars]


def test_a_jwt_with_a_long_header_and_a_long_signature_is_redacted_whole() -> None:
    """A header with an ``x5c`` chain, and a 3 KiB signature: no part of the token is kept."""
    header = "eyJ" + _b64(3_000, "hDr1x5cChain")
    payload = _b64(600, "payLoad7")
    signature = _b64(3_000, "sIgn4ture")
    token = f"{header}.{payload}.{signature}"

    result = redact_text(f"auth token {token} done")

    assert result == "auth token [REDACTED:jwt] done"


@pytest.mark.parametrize("prefix", ["", "x-", ".", "a.b.", "-"])
def test_a_jwt_after_another_run_part_is_still_found(prefix: str) -> None:
    """The old pattern started at ``eyJ`` after any non-word character, a dot or a hyphen too."""
    token = "eyJ" + _b64(40, "hDr1") + "." + _b64(60, "payLoad7") + "." + _b64(43, "sIgn4ture")

    result = redact_text(f"see {prefix}{token} now")

    assert token[:30] not in result
    assert token[-30:] not in result


def test_a_private_key_cut_before_a_second_key_is_redacted_and_so_is_the_second() -> None:
    """``BEGIN ... BODY [cut] BEGIN ... END``: the old pattern removed both."""
    first_body = "REALKEYBODYONE0123456789"
    second_body = "REALKEYBODYTWO9876543210"
    text = (
        "-----BEGIN PRIVATE KEY-----\n"
        f"{first_body}\n[cut]\n"
        "-----BEGIN PRIVATE KEY-----\n"
        f"{second_body}\n-----END PRIVATE KEY-----\nafter"
    )

    result = redact_text(text)

    assert first_body not in result
    assert second_body not in result
    assert result.endswith("after")


@pytest.mark.parametrize(
    "tail",
    ["", "\nmore text with no key in it"],
    ids=["end_of_text", "text_follows"],
)
def test_a_private_key_without_an_end_marker_is_redacted_to_the_end_of_the_text(
    tail: str,
) -> None:
    """A key cut by a preview limit (200 characters) has no END marker."""
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
    result = redact_text(f"key: -----BEGIN PRIVATE KEY-----\n{body}{tail}")

    assert body not in result
    assert result.startswith("key: ")


def test_a_private_key_header_in_code_is_left_alone() -> None:
    """A header that no key body follows (a string literal in code) is not a key."""
    code = 'if "-----BEGIN PRIVATE KEY-----" in text:\n    return None\n'

    assert redact_text(code) == code


@pytest.mark.parametrize(
    "raw",
    [
        "X-Api-Token: Bearer " + TOKEN,
        "access_token=Bearer " + TOKEN,
        "curl --token Bearer " + TOKEN + " https://example.test",
        'headers["token"] = "Bearer ' + TOKEN + '"',
    ],
)
def test_a_bearer_token_after_a_key_word_is_redacted_with_its_token(raw: str) -> None:
    """The assignment detectors used to replace the word ``Bearer`` and keep the token."""
    assert TOKEN not in redact_text(raw)


@pytest.mark.parametrize(
    "key",
    ["X-API-Key", "accessToken", "clientSecret", "api-key", "APIKey", "db-password", "secretKey"],
)
def test_a_credential_key_in_hyphen_or_camel_case_redacts_its_value(key: str) -> None:
    """The key rule accepted snake_case only, so these passed when the arguments were a dict."""
    assert redact_mapping({key: "plainvalue"})[key] == "[REDACTED:credential_field]"
    nested = redact_mapping({"args": {key: "plainvalue"}})
    assert nested["args"] == {key: "[REDACTED:credential_field]"}


@pytest.mark.parametrize(
    "key",
    [
        "tokenCount",
        "max_tokens",
        "api_key_name",
        "maxTokens",
        "token-count",
        "keyId",
    ],
)
def test_a_normal_key_with_a_credential_word_keeps_its_value(key: str) -> None:
    """These names hold counts and labels, not credentials."""
    assert redact_mapping({key: "ordinary value"})[key] == "ordinary value"


@pytest.mark.parametrize(
    ("raw", "gone"),
    [
        ('{"password": "my pass phrase 123"}', "phrase"),
        ("{'password': 'it\\'s a pass word'}", "pass word"),
        ('{"password": "has \'single\' quotes inside"}', "quotes inside"),
        ('{"password": "back\\\\slash value"}', "slash value"),
        ("{'secret_key': 'abcdefgh12345678'}", "abcdefgh"),
        ('{\\"password\\": \\"my pass phrase 123\\"}', "phrase"),
    ],
)
def test_a_quoted_value_with_a_space_a_backslash_or_the_other_quote_is_redacted(
    raw: str, gone: str
) -> None:
    """The value runs to the same closing quote, escaped characters included."""
    result = redact_text(raw)

    assert "[REDACTED:credential_pair]" in result
    assert gone not in result


@pytest.mark.parametrize(
    "raw",
    [
        '{"token": "hello"}',
        '{"max_token": "4096"}',
        '{"password": "string"}',
        '{"password": "text"}',
        '{"secret": "short"}',
        '{"api_key": "abc123"}',
        '{"token": "abcdefghijklmnopqrstuvwxyz"}',
        '{"access_token": "type"}',
    ],
)
def test_a_normal_value_under_a_key_word_is_left_alone(raw: str) -> None:
    """A rule by key word: a token needs 16 characters and a digit, a secret 8, a password 4."""
    assert redact_text(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [
        '{"token": "abcdefgh12345678"}',
        '{"secret": "abcdefgh"}',
        "{'api_key': 'abcdefgh'}",
        "{'access_key': 'abcdefgh'}",
        '{"password": "ab12"}',
        '{"pwd": "ab12"}',
    ],
)
def test_the_smallest_value_of_each_key_word_rule_is_redacted(raw: str) -> None:
    """The lower bound of each rule is a hit."""
    assert "[REDACTED:credential_pair]" in redact_text(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==",
        '{"Authorization": "Basic dXNlcjpwYXNzd29yZDEyMw=="}',
        "curl -H 'Authorization: basic QWxhZGRpbjpvcGVuIHNlc2FtZQ=='",
    ],
)
def test_basic_authorization_is_redacted(raw: str) -> None:
    """``Authorization: Basic <base64>`` holds a user name and a password."""
    result = redact_text(raw)

    assert "dXNlcjpw" not in result
    assert "QWxhZGRp" not in result
    assert "[REDACTED:basic_auth]" in result


@pytest.mark.parametrize(
    "raw",
    [
        "The basic internationalization guidelines are short.",
        "Basic authentication sends a user name.",
        "basic characteristics of the process",
    ],
)
def test_the_word_basic_in_prose_is_left_alone(raw: str) -> None:
    """A base64 value needs a digit or ``+/=``, so a long English word is not one."""
    assert redact_text(raw) == raw


def test_a_secret_word_in_a_normal_sentence_can_be_replaced() -> None:
    """Document the known limit: ``The secret: patience`` looks like an assignment.

    This is the behaviour of the filter before FRE-1799 too. The measured count of such hits
    in the user messages and the answers of 2,270 turns is zero.
    """
    assert redact_text("The secret: patience wins") == (
        "The secret: [REDACTED:credential_assignment] wins"
    )


def test_an_email_after_the_word_basic_is_removed_whole_not_split_by_the_basic_detector() -> None:
    """`basic <local>@<domain>` is an email: the whole address goes, not only the local part."""
    out = redact_text("basic gejzfcenv+tdhdch@example.test rest")

    assert "example.test" not in out
    assert "gejzfcenv" not in out


# --------------------------------------------------------------------------
# Second review of PR #1498
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "PassWord",
        "passWord",
        "PassWd",
        "PASSWORD",
        "Pwd",
        "APIToken",
        "apiToken",
        "X-API-Key",
        "accessToken",
        "clientSecret",
        "api-key",
        "DB_PASSWORD",
    ],
)
def test_a_credential_key_in_any_case_style_loses_its_value(key: str) -> None:
    """The raw name or the snake_case form of the name decides: ``PassWord`` stays a password."""
    result = redact_mapping({key: "plainvalue1234"})

    assert result[key] == "[REDACTED:credential_field]"


@pytest.mark.parametrize("key", ["tokenCount", "max_tokens", "api_key_name", "PASSWORD_FILE"])
def test_a_key_that_only_looks_like_a_credential_keeps_its_value(key: str) -> None:
    """The key word must end the name, or only suffix words of the skip list may follow it."""
    assert redact_mapping({key: "plainvalue1234"})[key] == "plainvalue1234"


@pytest.mark.parametrize("key", ["secretSauce", "passwordHint"])
def test_a_suffix_word_outside_the_skip_list_names_a_credential(key: str) -> None:
    """FRE-1855: the accepted false positives of the suffix rule (master, 2026-12-15).

    Before FRE-1855 these names kept their value, because the key word had to end the name. A key
    whose last word is not in ``_NOT_A_SECRET_SUFFIX`` now counts as a credential, in the same way
    as in the text detectors. A precision test for a name of this kind must add the word to the
    list, in redaction.py, in hermes-redact.js (the guard is generated from it).
    """
    assert redact_mapping({key: "plainvalue1234"})[key] == "[REDACTED:credential_field]"


_PROSE = "Then the text goes on with normal words and a full stop. "


def test_a_cut_private_key_removes_only_its_body_not_the_text_after_it() -> None:
    """No END and no later BEGIN: the body goes, the text after it stays."""
    body = "\n".join(_b64(64, f"MIIEvQ{i}kqhkiG9w0BAQEFAASC") for i in range(5))
    text = f"Key:\n-----BEGIN PRIVATE KEY-----\n{body}\n\n{_PROSE * 50}"

    result = redact_text(text)

    assert body[:64] not in result
    assert body[-64:] not in result
    assert result.startswith("Key:\n[REDACTED:private_key]")
    assert result.count(_PROSE) == 50


def test_a_description_of_the_pem_format_keeps_its_text() -> None:
    """A text about a key file (no key body) is not cut: 52,076 characters became 41."""
    text = (
        "A file starts with -----BEGIN PRIVATE KEY----- followed by the Base64 body. "
        + _PROSE * 900
    )

    assert redact_text(text) == text


def test_a_cut_encrypted_key_with_header_lines_is_removed_and_the_text_after_it_stays() -> None:
    """``Proc-Type`` and ``DEK-Info`` lines stand before the body of an old encrypted key."""
    body = "\n".join(_b64(64, f"AbCdEf{i}GhIjKl0123") for i in range(3))
    headers = "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123456789ABCDEF0123456789ABCDEF\n\n"
    text = f"-----BEGIN RSA PRIVATE KEY-----\n{headers}{body}\n{_PROSE}"

    result = redact_text(text)

    assert body[:64] not in result
    assert "DEK-Info" not in result
    assert result.endswith(_PROSE)


def test_a_cut_key_in_json_text_with_escaped_newlines_loses_only_the_body() -> None:
    """The body in a JSON string has a backslash and an n as two characters."""
    lines = [_b64(64, f"zYxWvU{i}tSrQpOnMlK") for i in range(3)]
    escaped = "\\n".join(lines)
    text = f'"content": "-----BEGIN PRIVATE KEY-----\\n{escaped}\\n", "next": "{_PROSE}"'

    result = redact_text(text)

    assert lines[0] not in result
    assert lines[2] not in result
    assert result.endswith(f'", "next": "{_PROSE}"')


def test_a_cut_key_that_ends_with_a_short_padded_line_loses_that_line_too() -> None:
    """The last line of a body is short and may end with ``=``."""
    text = f"-----BEGIN PRIVATE KEY-----\n{_b64(64, 'QwErTy0123456789')}\nAbCdEf0123456789ZyXw==\nafter"

    result = redact_text(text)

    assert "ZyXw==" not in result
    assert result.endswith("\nafter")


def test_a_private_key_body_over_the_bound_is_removed_to_its_end_marker_line() -> None:
    """The bound of the END-marker form is 64 KiB; the body form takes what is left."""
    body = "\n".join(_b64(64, f"MIIEvQ{i % 10}kqhkiG9w0") for i in range(1_200))
    text = f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\nafter"

    result = redact_text(text)

    assert body[:64] not in result
    assert body[-64:] not in result
    assert result.endswith("\nafter")


@pytest.mark.parametrize("length", [1_100, 8_000, 60_000])
def test_a_long_quoted_value_under_a_key_word_is_removed_whole(length: int) -> None:
    """The closing quote used to have to be inside 1,024 characters."""
    value = ("ab1 " * (length // 4 + 1))[:length].strip()
    text = f'{{"password": "{value}", "next": "kept"}}'

    result = redact_text(text)

    assert value[:40] not in result
    assert value[-40:] not in result
    assert '"next": "kept"' in result


def test_a_long_escaped_value_under_a_key_word_is_removed_whole() -> None:
    """The escaped form (JSON inside a JSON string) has the same bound."""
    value = ("ab1 " * 2_000).strip()
    text = '{\\"password\\": \\"' + value + '\\", \\"next\\": \\"kept\\"}'

    result = redact_text(text)

    assert value[:40] not in result
    assert value[-40:] not in result
    assert "kept" in result


@pytest.mark.parametrize(
    "raw",
    [
        'password = "correct horse 42"',
        "password: 'correct horse 42'",
        'config.pwd = "pass phrase with spaces"',
        'secret = "abc def ghi jkl"',
        'api_key = "abc def ghi jkl"',
        'token = "abc def ghi 123456789"',
        'PGPASSWORD = "correct horse 42"',
    ],
)
def test_a_bare_key_with_a_quoted_value_that_holds_a_space_is_redacted(raw: str) -> None:
    """A normal line in code: no quote stands between the key word and the ``=``."""
    result = redact_text(raw)

    assert "horse" not in result
    assert "def ghi" not in result
    assert "with spaces" not in result
    assert "[REDACTED:" in result


@pytest.mark.parametrize(
    "raw",
    [
        'token = "hello world"',
        "the password = os.environ.get('X Y')",
    ],
)
def test_a_bare_key_with_a_normal_quoted_value_is_kept(raw: str) -> None:
    """The rule by key word applies to the bare form too."""
    assert redact_text(raw) == raw


def test_the_assignment_detector_keeps_its_own_matches_for_a_bare_key() -> None:
    """``password=value`` goes to ``credential_assignment`` as before, not to the pair form."""
    assert redact_text("password=Zq8rT5vX2mK9") == "password=[REDACTED:credential_assignment]"
    assert redact_text('token="Zq8rT5vX2mK9pL4w"') == 'token="[REDACTED:credential_assignment]"'


@pytest.mark.parametrize("word", ["token", "secret", "pwd", "password", "api_key"])
@pytest.mark.parametrize(
    "value",
    ["Zq8rT5vX2mK9pL4wN7", "CxT83-O4ahdXPg7epO4kE0", "`CxT83-O4ahdXPg7epO4kE0`", '"Zq8rT5vX2mK9"'],
)
def test_a_cut_key_followed_by_an_assignment_keeps_the_assignment_redacted(
    word: str, value: str
) -> None:
    """A line of the body has ``=`` only at its end, and the last line ends with it alone."""
    body = _b64(64, "MIIEvQkqhkiG9w0BAQEFAASC")
    text = f"-----BEGIN PRIVATE KEY-----\n{body}\n{word}={value}\nafter"

    result = redact_text(text)

    assert value not in result
    assert result.endswith("\nafter")
    assert body not in result
