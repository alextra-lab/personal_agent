"""Four forms that the secret filter missed (FRE-1800, master's comment of 2026-12-28).

1. ``scheme://:PASSWORD@host`` (no user name), and a password with ``/`` where that is safe.
2. A quoted value that is cut before its closing quote at the end of the text.
3. String items of a list directly under a credential key.
4. A safe value such as ``$A`` in ``?token=$A&password=...`` hides the assignment after it.

Each form has a test with a fake secret and a test with similar normal text that stays. The
cases are NOT in ``POSITIVE_CASES``, ``NEGATIVE_CASES`` or ``UNLUCKY``: the Filebeat parity test
(FRE-1854) reads those lists and compares the output with the Filebeat port, which this change
does not touch. Every secret here is invented.
"""

from __future__ import annotations

import time

import pytest

from personal_agent.telemetry.redaction import detect_secrets, redact_mapping, redact_text

SECRET = "Zq8rT5vX2mK9"
SLASH_SECRET = "Zq8rT5/vX2mK9"


# --------------------------------------------------------------------------
# Form 1: scheme://:PASSWORD@host
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        (f"redis://:{SECRET}@cache:6379/0", SECRET),
        (f"rediss://:{SECRET}@cache:6380", SECRET),
        (f"REDIS_URL=redis://:{SECRET}@cache:6379/0 and more", SECRET),
        (f"redis://:{SLASH_SECRET}@cache:6379/0", SLASH_SECRET),
        (f"redis://:{SLASH_SECRET}/tail@cache:6379/0", SLASH_SECRET + "/tail"),
        (f"amqp://:{SECRET}@queue", SECRET),
    ],
)
def test_form_1_a_password_in_an_address_without_a_user_name_is_redacted(
    raw: str, secret: str
) -> None:
    """Form 1 a password in an address without a user name is redacted."""
    result = redact_text(raw)

    assert secret not in result
    assert "Zq8rT5" not in result
    assert "[REDACTED:connection_string]@" in result
    assert result.split("@", 1)[1] == raw.split("@", 1)[1], "the host part stays"


def test_form_1_a_slash_in_the_password_after_a_user_name_is_not_read() -> None:
    """Known gap, by choice: `scheme://user:pa/ss@host` cannot be told from an address.

    `ssh://host:org/repo.git@v1` has the same shape and is not a secret, so a `/` is read only
    after an empty user name. The password up to the `/` is not redacted either, because the
    pattern needs the whole run up to the `@`.
    """
    raw = f"postgresql://app:{SLASH_SECRET}@db:5432/app"

    assert redact_text(raw) == raw


def test_form_1_the_scheme_and_the_empty_user_stay_in_the_text() -> None:
    """Form 1 the scheme and the empty user stay in the text."""
    assert (
        redact_text(f"url=redis://:{SECRET}@cache:6379/0")
        == "url=redis://:[REDACTED:connection_string]@cache:6379/0"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "http://host:8080/path@x",
        "http://localhost:3000/foo/bar@v1",
        "http://[::1]:9200",
        "http://[::1]:9200/path@x",
        "http://[fe80::1]:8080/a@b",
        "ssh://host:org/repo.git@v1",
        "git+ssh://host:path/to/repo.git@v1.0",
        "http://:8080/path@x",
        "http://:8080/",
        "redis://cache:6379/0",
        "redis://:6379",
        "https://example.org/a:b/c@d",
        "https://example.org:443/users/ann@example",
        "see redis://: and then user@x",
        "ws://:",
        "file://C:/Docs/x@y",
    ],
)
def test_form_1_an_ordinary_address_stays_as_it_is(raw: str) -> None:
    """Form 1 an ordinary address stays as it is."""
    assert redact_text(raw) == raw
    assert redact_text(raw, keep_email=True) == raw
    assert detect_secrets(raw, keep_email=True) == ()


@pytest.mark.parametrize(
    "raw",
    [
        f"redis://:{SECRET}@cache:6379/0",
        f"redis://:{SLASH_SECRET}@cache:6379/0",
        "redis://:${REDIS_PASSWORD}@cache:6379/0",
        "redis://:$REDIS_PASSWORD@cache:6379/0",
        "redis://:<password>@cache",
    ],
)
def test_form_1_a_second_pass_changes_nothing(raw: str) -> None:
    """Form 1 a second pass changes nothing."""
    once = redact_text(raw)
    assert redact_text(once) == once


@pytest.mark.parametrize(
    "raw",
    [
        "redis://:${REDIS_PASSWORD}@cache:6379/0",
        "redis://:$REDIS_PASSWORD@cache:6379/0",
        "redis://:<password>@cache",
        "redis://:${REDIS_PASSWORD}/x@cache",
    ],
)
def test_form_1_a_variable_or_a_placeholder_as_password_stays(raw: str) -> None:
    """Form 1 a variable or a placeholder as password stays."""
    assert redact_text(raw) == raw


# --------------------------------------------------------------------------
# Form 2: a quoted value cut before its closing quote at the end of the text
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ('cfg password="hunter2hunt', "hunter2hunt"),
        ("PGPASSWORD='hunter2hunt", "hunter2hunt"),
        ('export API_KEY="Zq8rT5vX2mK9', "Zq8rT5vX2mK9"),
        ("token='Zq8rT5vX2mK9pL4w", "Zq8rT5vX2mK9pL4w"),
        ('cfg password="hunter2hunt\n', "hunter2hunt"),
        ('{"password": "hunter2hunt', "hunter2hunt"),
        ("{'secret_key': 'hunter2hunt", "hunter2hunt"),
        ('{"api_key_for_prod":"hunter2hunt', "hunter2hunt"),
        ('{"token": "Zq8rT5vX2mK9pL4wN7', "Zq8rT5vX2mK9pL4wN7"),
        ('{\\"password\\": \\"hunter2hunt', "hunter2hunt"),
        ("--password 'hunter2hunt", "hunter2hunt"),
        ('--api-key="Zq8rT5vX2mK9', "Zq8rT5vX2mK9"),
        ('{"msg": "x", "password": "hunter2hunt', "hunter2hunt"),
    ],
)
def test_form_2_a_value_cut_before_its_closing_quote_is_redacted(raw: str, secret: str) -> None:
    """Form 2 a value cut before its closing quote is redacted."""
    result = redact_text(raw)

    assert secret not in result
    assert "[REDACTED:" in result
    assert result.startswith(raw[: raw.index(secret[:3]) - 1]), "the text before the value stays"


@pytest.mark.parametrize(
    "raw",
    [
        # No credential key.
        'He said "hello there and then',
        'the name = "Zq8rT5vX2mK9',
        # A key word in prose, and a value with a space: not a secret-shaped single token.
        'the "password": "is on the note',
        'the password: "the quick brown fox jumps',
        'password = "correct horse',
        # A value that is too short, a schema word, an empty value, a placeholder.
        'password="ab',
        'password="',
        'password="${DB_PASSWORD',
        'password="<your-password',
        # The quote that follows is not the end of the text.
        'password="hunter2hunt\nnext line',
        # The key rule of the quoted pair: a short word under `token` is not a token.
        '{"token": "hello',
        '{"token": "Zq8rT5vX2mK',
        # A key that does not hold a secret.
        'token_count="12345678',
        '{"api_key_name": "prod-openai-key',
    ],
)
def test_form_2_normal_text_with_an_open_quote_stays(raw: str) -> None:
    """Form 2 normal text with an open quote stays."""
    assert redact_text(raw) == raw


def test_form_2_a_second_pass_changes_nothing() -> None:
    """Form 2 a second pass changes nothing."""
    for raw in ('x password="hunter2hunt', '{"password": "hunter2hunt', "--password 'hunter2hunt"):
        once = redact_text(raw)
        assert redact_text(once) == once


def test_form_2_a_closed_quote_before_a_cut_one_keeps_both_redactions() -> None:
    """Form 2 a closed quote before a cut one keeps both redactions."""
    raw = 'password="hunter2hunt" token="Zq8rT5vX2mK9pL4wN7'

    result = redact_text(raw)

    assert "hunter2hunt" not in result
    assert "Zq8rT5vX2mK9pL4wN7" not in result


# --------------------------------------------------------------------------
# Form 3: string items of a list directly under a credential key
# --------------------------------------------------------------------------


def test_form_3_string_items_under_a_credential_key_are_redacted() -> None:
    """Form 3 string items under a credential key are redacted."""
    out = redact_mapping({"password": [SECRET, "b"], "api_key": ("x1y2z3w4",)})

    assert out == {
        "password": ["[REDACTED:credential_field]", "[REDACTED:credential_field]"],
        "api_key": ["[REDACTED:credential_field]"],
    }


def test_form_3_it_works_below_other_containers_and_with_keep_email() -> None:
    """Form 3 it works below other containers and with keep email."""
    doc = {"outer": [{"db": {"X-Api-Key": [SECRET]}}]}

    for keep_email in (False, True):
        assert redact_mapping(doc, keep_email=keep_email) == {
            "outer": [{"db": {"X-Api-Key": ["[REDACTED:credential_field]"]}}]
        }


def test_form_3_a_safe_value_and_a_non_string_item_stay() -> None:
    """Form 3 a safe value and a non string item stay."""
    doc = {"password": ["$A", "${B}", "changeme", 5, None, True, "<x>"]}

    assert redact_mapping(doc) == doc


def test_form_3_a_key_that_holds_no_secret_keeps_its_list() -> None:
    """Form 3 a key that holds no secret keeps its list."""
    doc = {"token_count": ["abcdefgh"], "api_key_name": ["prod"], "name": [SECRET]}

    assert redact_mapping(doc) == doc


def test_form_3_only_direct_string_items_take_the_key() -> None:
    """Form 3 only direct string items take the key."""
    doc = {"password": [["plain words"], {"note": "plain words"}, "plain words"]}

    assert redact_mapping(doc) == {
        "password": [["plain words"], {"note": "plain words"}, "[REDACTED:credential_field]"]
    }


def test_form_3_the_detectors_still_read_an_item_under_another_key() -> None:
    """Form 3 the detectors still read an item under another key."""
    doc = {"lines": [f"password={SECRET}", "plain"]}

    assert redact_mapping(doc) == {"lines": ["password=[REDACTED:credential_assignment]", "plain"]}


def test_form_3_the_input_is_not_changed() -> None:
    """Form 3 the input is not changed."""
    doc = {"password": [SECRET]}
    redact_mapping(doc)

    assert doc == {"password": [SECRET]}


# --------------------------------------------------------------------------
# Form 4: a safe value hides the assignment after it
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "kept", "secret"),
    [
        (f"?token=$A&password={SECRET}", "token=$A&", SECRET),
        (f"https://h/p?token=$A&password={SECRET}&x=1", "token=$A&", SECRET),
        (f"PGPASSWORD=$PW&api_key={SECRET}", "PGPASSWORD=$PW&", SECRET),
        (f"token=${{A}}&secret={SECRET}", "token=${A}&", SECRET),
        (f"password=<your-password>&token={SECRET}0123456789", "password=<your-password>&", SECRET),
        (f"api_key=example-key&password={SECRET}", "api_key=example-key&", SECRET),
        (f"token=$A&password=$B&secret={SECRET}", "token=$A&password=$B&", SECRET),
        (f'token="$A"&password={SECRET}', 'token="$A"&', SECRET),
    ],
)
def test_form_4_a_safe_value_does_not_hide_the_assignment_after_it(
    raw: str, kept: str, secret: str
) -> None:
    """Form 4 a safe value does not hide the assignment after it."""
    result = redact_text(raw)

    assert secret not in result
    assert kept in result
    assert "[REDACTED:credential_assignment]" in result


@pytest.mark.parametrize(
    "raw",
    [
        "?token=$A&page=2&limit=10",
        "?token=$A&password=$B",
        "?token=$A&password=${B}&x=1",
        "PGPASSWORD=${POSTGRES_PASSWORD:-postgres} psql -h postgres",
        "token=$A&password=changeme",
        "api_key=None and token=true",
    ],
)
def test_form_4_safe_values_alone_stay(raw: str) -> None:
    """Form 4 safe values alone stay."""
    assert redact_text(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [
        "password=abcd&efgh",
        "password=ab&cd=1234",
        "token=Zq8rT5vX2mK9&x=1",
        f"password=Zq8rT5vX2mK9&password={SECRET}",
    ],
)
def test_form_4_a_real_value_that_holds_an_ampersand_is_still_redacted_whole(raw: str) -> None:
    """Form 4 a real value that holds an ampersand is still redacted whole."""
    result = redact_text(raw)

    assert result.startswith("password=[REDACTED:") or result.startswith("token=[REDACTED:")
    assert "abcd" not in result
    assert "efgh" not in result
    assert "cd=1234" not in result
    assert SECRET not in result


# --------------------------------------------------------------------------
# Time: every new shape at 200,000 characters, with the limit of the existing tests
# --------------------------------------------------------------------------

NEW_SHAPES = {
    "scheme_colon_repeated": lambda n: "a://:" * (n // 5),
    "scheme_user_colon_repeated": lambda n: "a://u:" * (n // 6),
    "scheme_empty_user_then_slashes": lambda n: "x://:" + "a/" * (n // 2),
    "scheme_user_then_slashes": lambda n: "x://u:a" + "/a" * (n // 2),
    "scheme_empty_user_then_run": lambda n: "x://:" + "a" * n,
    "scheme_user_then_run": lambda n: "x://u:" + "a" * n,
    "scheme_slash_run_repeated": lambda n: "x://:aa/" * (n // 8),
    "cut_quote_repeated": lambda n: 'password="' * (n // 10),
    "cut_quote_then_run": lambda n: 'password="' + "a" * n,
    "cut_quote_then_words": lambda n: 'password="' + "a " * (n // 2),
    "cut_pair_repeated": lambda n: '"password": "' * (n // 13),
    "cut_pair_then_run": lambda n: '"password": "' + "a" * n,
    "cut_escaped_then_run": lambda n: '\\"password\\": \\"' + "a" * n,
    "cut_escaped_repeated": lambda n: '\\"password\\": \\"' * (n // 16),
    "cut_flag_repeated": lambda n: "--password '" * (n // 12),
    "cut_flag_then_run": lambda n: "--password '" + "a" * n,
    "cut_other_quote": lambda n: "password='" + '"' * n,
    "safe_value_chain": lambda n: "token=$a&" * (n // 9),
    "safe_value_long": lambda n: "token=$" + "a&" * (n // 2),
    "safe_value_then_run": lambda n: "token=$a&" + "b" * n,
    "safe_example_chain": lambda n: "token=example&" * (n // 14),
}


#: Texts of forms 1, 2 and 4 for the Filebeat parity test (FRE-1854), which imports this list: the
#: port in `config/filebeat/hermes-redact.js` must give the same text. Form 3 works on mappings,
#: and the script reads text. The cases that stay unchanged are in it too. A text that the guard of
#: `filebeat-hermes.yml` drops (it keeps a shape that the script left, such as `password = "correct
#: horse` or `--password '` many times) cannot be in it: the parity test counts those drops.
PARITY_CASES: list[str] = [
    f"redis://:{SECRET}@cache:6379/0",
    f"REDIS_URL=redis://:{SLASH_SECRET}@cache:6379/0 and more",
    f"redis://:{SLASH_SECRET}/tail@cache:6379/0",
    f"postgresql://app:{SLASH_SECRET}@db:5432/app",
    "redis://:${REDIS_PASSWORD}/x@cache",
    "redis://:$REDIS_PASSWORD@cache:6379/0",
    "http://host:8080/path@x",
    "http://[::1]:9200/path@x",
    "http://[fe80::1]:8080/a@b",
    "http://:8080/path@x",
    "ssh://host:org/repo.git@v1",
    "see redis://: and then user@x",
    'cfg password="hunter2hunt',
    "PGPASSWORD='hunter2hunt",
    'cfg password="hunter2hunt\n',
    '{"password": "hunter2hunt',
    "{'secret_key': 'hunter2hunt",
    '{"token": "Zq8rT5vX2mK9pL4wN7',
    '{\\"password\\": \\"hunter2hunt',
    "--password 'hunter2hunt",
    '--api-key="Zq8rT5vX2mK9',
    'password="hunter2hunt" token="Zq8rT5vX2mK9pL4wN7',
    'the "password": "is on the note',
    'the password: "the quick brown fox jumps',
    '{"token": "hello',
    "?token=$A&password=Zq8rT5vX2mK9",
    "PGPASSWORD=$PW&api_key=Zq8rT5vX2mK9",
    "token=${A}&secret=Zq8rT5vX2mK9",
    "api_key=example-key&password=Zq8rT5vX2mK9",
    'token="$A"&password=Zq8rT5vX2mK9',
    "token=$A&password=$B&secret=Zq8rT5vX2mK9",
    "?token=$A&page=2&limit=10",
    "password=abcd&efgh",
    "token=Zq8rT5vX2mK9&x=1",
]


#: The shapes of the parity test: all but the one that the guard of the Filebeat config drops.
PARITY_SHAPES = {name: make for name, make in NEW_SHAPES.items() if name != "cut_flag_repeated"}


@pytest.mark.parametrize("size", [50_000, 200_000])
@pytest.mark.parametrize("shape", sorted(NEW_SHAPES))
def test_the_new_shapes_are_scanned_in_bounded_time(shape: str, size: int) -> None:
    """The new shapes are scanned in bounded time."""
    text = NEW_SHAPES[shape](size)

    started = time.monotonic()
    result = redact_text(text, keep_email=True)
    elapsed = time.monotonic() - started

    assert isinstance(result, str) and "[REDACTED:error]" not in result
    assert elapsed < 2.0, f"{shape} at {size} characters took {elapsed:.2f} s"
