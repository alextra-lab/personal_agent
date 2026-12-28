"""A secret that main removes is not visible after the filter of FRE-1800 (master's review).

The extra passes of FRE-1800 run after the detectors of main, which are unchanged, so a text that
main redacts is already redacted when an extra pass reads it. This test keeps that true. The
reference is a frozen copy of main (``_redaction_reference_main_before_fre1800``).

Each case is a random text with planted secrets. A planted secret is a unique word. The property:
if the frozen copy of main does not show the word in its output, the live filter does not show it
either. The generator builds the shapes of the review: a kept value (``$A``, ``process.env.T``,
``token_count``) before an assignment, an address with an empty user name or a port, a cut quote,
and addresses inside addresses.

``REDACTION_PROP_CASES`` sets the number of cases (default 1,500, so the suite stays fast). The
build of FRE-1800 ran 50,000 cases once. Every value here is synthetic.
"""

from __future__ import annotations

import os
import random

import pytest
from tests.test_telemetry import _redaction_reference_main_before_fre1800 as main

from personal_agent.telemetry import redaction as live

CASES = int(os.environ.get("REDACTION_PROP_CASES", "1500"))
SEED = int(os.environ.get("REDACTION_PROP_SEED", "1800"))

_KEYS = [
    "password",
    "passwd",
    "pwd",
    "secret",
    "client_secret",
    "api_key",
    "API-KEY",
    "token",
    "access_token",
    "TOKEN_ENDPOINT",
    "token_count",
    "token_prefix",
    "PASSWORD_FILE",
    "PGPASSWORD",
    "db_password",
    "accessToken",
]
_KEPT_VALUES = [
    "$A",
    "${A}",
    "$PW",
    "<x>",
    "%(x)s",
    "process.env.T",
    "os.environ.get('K')",
    "os.environ.T",
    "getenv(K)",
    "example",
    "your-key",
    "changeme",
    "[REDACTED:x]",
    "5",
    "ab",
    "",
]
_QUOTES = ["", "", "'", '"']
_SEPARATORS = ["=", ":", " = ", ": "]
_JOINERS = ["&", "&", "?", ",", ";", " ", "/", "\n", "&x=1&", "", "'", '"', "{", "}"]
_SCHEMES = ["redis", "rediss", "postgres", "postgresql", "http", "https", "amqp", "ws", "ssh"]
_PORTS = ["8080", "6379", "443", "123456", "12", "9200"]
_FILLER = [
    "the run",
    "ok",
    "see",
    "{",
    "}",
    "[",
    "]",
    '"',
    "'",
    ",",
    "owner",
    "a@b.example.org",
    "",
]


def _word(rng: random.Random, tag: str) -> str:
    """Return a planted secret: a unique word that no detector reads as a shape of its own."""
    letters = "abcdefghjkmnpqrstuvwxyz"
    digits = "23456789"
    body = "".join(
        rng.choice(letters + letters.upper() + digits) for _ in range(rng.randint(6, 14))
    )
    return f"Zq{tag}{body}"


def _address(rng: random.Random, secret: str) -> str:
    scheme = rng.choice(_SCHEMES)
    shape = rng.choice(["empty", "empty", "port", "user", "slash", "ipv6", "ordinary"])
    host = rng.choice(["cache", "db", "host:6379", "db.example.org:5432", "[::1]:9200"])
    tail = rng.choice(["", "/0", "/db?x=1", "/a@b"])
    if shape == "empty":
        return f"{scheme}://:{secret}@{host}{tail}"
    if shape == "slash":
        return f"{scheme}://:{secret[:4]}/{secret[4:]}@{host}{tail}"
    if shape == "port":
        return f"{scheme}://:{rng.choice(_PORTS)}{rng.choice(['', '/cb', '/path@x'])}"
    if shape == "user":
        return f"{scheme}://app:{secret}@{host}{tail}"
    if shape == "ipv6":
        return f"{scheme}://[::1]:{rng.choice(_PORTS)}{rng.choice(['', '/path@x'])}"
    return f"{scheme}://host:{rng.choice(_PORTS)}{rng.choice(['', '/path@x', '/user@mail.example.org'])}"


def _assignment(rng: random.Random, secret: str) -> str:
    key = rng.choice(_KEYS)
    quote = rng.choice(_QUOTES)
    sep = rng.choice(_SEPARATORS)
    if rng.random() < 0.25:
        return f'{{"{key}"{sep.strip()} "{secret}{rng.choice(["", chr(34)])}'
    return f"{key}{sep}{quote}{secret}{rng.choice([quote, ''])}"


def make_case(rng: random.Random) -> tuple[str, list[str]]:
    """Build a text with planted secrets and return it with them."""
    pieces: list[str] = []
    secrets: list[str] = []
    for index in range(rng.randint(1, 4)):
        secret = _word(rng, str(index))
        secrets.append(secret)
        roll = rng.random()
        if roll < 0.35:
            key = rng.choice(_KEYS)
            kept = rng.choice(_KEPT_VALUES)
            quote = rng.choice(_QUOTES)
            sep = rng.choice(_SEPARATORS)
            pieces.append(
                f"{key}{sep}{quote}{kept}{rng.choice(_JOINERS)}{_assignment(rng, secret)}"
            )
        elif roll < 0.6:
            inner = _address(rng, secret)
            outer = rng.choice(["http://:8080/cb?db=", "redis://:$PW/0?x=", "", "url=", '{"u":"'])
            pieces.append(outer + inner)
        elif roll < 0.8:
            pieces.append(_assignment(rng, secret))
        else:
            pieces.append(_address(rng, secret) + rng.choice(_JOINERS) + _assignment(rng, secret))
        pieces.append(rng.choice(_FILLER))
    text = rng.choice(["", " ", "\n", "  "]).join(pieces)
    if rng.random() < 0.3:
        text = text[: rng.randint(0, len(text))]  # a cut at the end of the text
    return text, secrets


NAMED = [
    ('TOKEN_ENDPOINT="https://auth.example/t?client_secret=Zq8rT5vX2mK9', "Zq8rT5vX2mK9"),
    ('password="$PW&token=Zq8rT5vX2mK9', "Zq8rT5vX2mK9"),
    ("http://:8080/cb?db=postgres://app:Zq8rT5vX2mK9@db", "Zq8rT5vX2mK9"),
    ("redis://:$PW/0?x=postgres://app:Zq8rT5vX2mK9@db", "Zq8rT5vX2mK9"),
]


@pytest.mark.parametrize(("raw", "secret"), NAMED)
@pytest.mark.parametrize("keep_email", [False, True])
def test_the_inputs_of_the_review_lose_the_secret_as_on_main(
    raw: str, secret: str, keep_email: bool
) -> None:
    """Master confirmed each input against main: main removes the secret, and so must the filter."""
    assert secret not in main.redact_text(raw, keep_email=keep_email)
    assert secret not in live.redact_text(raw, keep_email=keep_email)


@pytest.mark.parametrize("keep_email", [False, True])
def test_no_secret_that_main_removes_is_visible_after_the_new_filter(keep_email: bool) -> None:
    """The property, over random texts with planted secrets."""
    rng = random.Random(SEED)
    for number in range(CASES):
        text, secrets = make_case(rng)
        old = main.redact_text(text, keep_email=keep_email)
        new = live.redact_text(text, keep_email=keep_email)
        for secret in secrets:
            assert not (secret not in old and secret in new), (
                f"case {number} (seed {SEED}): main removes {secret!r} and the filter keeps it\n"
                f"text: {text!r}\nmain: {old!r}\nnew:  {new!r}"
            )


def test_the_new_filter_removes_more_than_main_in_the_forms_of_the_ticket() -> None:
    """The property is not empty: on the planted forms the new filter removes some that main keeps."""
    rng = random.Random(SEED)
    extra = 0
    for _ in range(min(CASES, 600)):
        text, secrets = make_case(rng)
        old = main.redact_text(text)
        new = live.redact_text(text)
        extra += sum(1 for secret in secrets if secret in old and secret not in new)
    assert extra > 0
