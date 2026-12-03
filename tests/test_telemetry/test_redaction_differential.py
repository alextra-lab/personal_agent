"""The live filter removes everything that the filter before FRE-1799 removed (FRE-1799).

The reference is a frozen copy of the old module (``_redaction_reference_before_fre1799``).
Each case is a random text built from real token shapes, key words, separators, quotes and
cut texts. The check does not need to know which part is a secret:

    The text that survives the new filter must be a part of the text that survives the old
    filter. Then the new filter removed at least what the old one removed.

``REDACTION_DIFF_CASES`` sets the number of cases (default 4,000, so the suite stays fast).
The review of FRE-1799 ran 200,000 cases. Every value here is synthetic.
"""

from __future__ import annotations

import os
import random
import re
import string
from unittest.mock import patch

import pytest
from tests.test_telemetry import _redaction_reference_before_fre1799 as old

from personal_agent.telemetry import redaction as live

CASES = int(os.environ.get("REDACTION_DIFF_CASES", "4000"))
SEED = int(os.environ.get("REDACTION_DIFF_SEED", "1799"))

_MARKER = re.compile(r"\[REDACTED:[a-z_]+\]")
_SCHEME_WORD = re.compile(r"(?i)\b(?:bearer|basic)\b")
_B64URL = string.ascii_letters + string.digits + "-_"
_B64 = string.ascii_letters + string.digits + "+/"
_ALNUM = string.ascii_letters + string.digits
_WORDS = (
    "the run failed with status ok and then we saw user name host port path file value "
    "config result output error retry deploy build test mail note key token secret password "
    "bearer basic header curl export set get post json yaml env docker compose service"
).split()
_QUOTES = ["", "'", '"', "`"]
_KEYS = [
    "password",
    "passwd",
    "pwd",
    "secret",
    "api_key",
    "api-key",
    "apikey",
    "access_key",
    "access-key",
    "token",
    "db_password",
    "MY_API_KEY",
    "x-auth-token",
    "PGPASSWORD",
    "AWS_SECRET_ACCESS_KEY",
    "accessToken",
    "clientSecret",
    "secret_key",
    "X-API-Key",
]


def _pick(rng: random.Random, alphabet: str, low: int, high: int) -> str:
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(low, high)))


def _jwt(rng: random.Random) -> str:
    header = rng.choice([(8, 60), (8, 60), (100, 300), (1400, 2600)])
    payload = rng.choice([(8, 400), (8, 400), (2000, 9000)])
    signature = rng.choice([(8, 90), (300, 700), (2100, 3000)])
    return (
        "eyJ"
        + _pick(rng, _B64URL, *header)
        + "."
        + _pick(rng, _B64URL, *payload)
        + "."
        + _pick(rng, _B64URL, *signature)
    )


def _pem(rng: random.Random) -> str:
    kind = rng.choice(["", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "])
    body = "\n".join(_pick(rng, _B64, 40, 64) for _ in range(rng.randint(1, 12)))
    head = f"-----BEGIN {kind}PRIVATE KEY-----"
    end = f"-----END {kind}PRIVATE KEY-----"
    shape = rng.choice(["full", "full", "cut", "cut_then_second", "two", "escaped"])
    if shape == "full":
        return f"{head}\n{body}\n{end}"
    if shape == "cut":
        # Text after a cut key must start with a character that is not base64 (`!`): the body
        # takes the last line, and any word of 16 characters or more after white space (a line
        # of the body for the filter), so a key word or a scheme glued to such a word is part
        # of the body. This is a documented limit, and the generator does not test it.
        return f"{head}\n{body[: rng.randint(10, len(body))]}\n! "
    if shape == "cut_then_second":
        return f"{head}\n{body[:80]}\n[cut]\n{head}\n{body}\n{end}"
    if shape == "two":
        return f"{head}\n{body}\n{end} and {head}\n{body}\n{end}"
    if shape == "escaped":
        return f"{head}\\n{body.replace(chr(10), chr(92) + 'n')}\\n{end}"
    raise AssertionError(shape)


def _assignment(rng: random.Random) -> str:
    key = rng.choice(_KEYS)
    quote = rng.choice(_QUOTES)
    value = _pick(rng, _ALNUM + "-_.!#%", 4, 24)
    sep = rng.choice([":", "=", " = ", ": ", " :", "="])
    shape = rng.choice(["plain", "plain", "json", "py", "subscript", "flag", "escaped"])
    if shape == "plain":
        return f"{key}{sep}{quote}{value}{quote}"
    if shape == "json":
        return f'"{key}": "{value}"'
    if shape == "py":
        return f"{{'{key}': '{value}'}}"
    if shape == "subscript":
        return f"os.environ[\"{key}\"] = '{value}'"
    if shape == "flag":
        return f"--{key} {value}" if rng.random() < 0.5 else f"--{key}={value}"
    return f'{{\\"{key}\\": \\"{value}\\"}}'


def _secret(rng: random.Random) -> str:
    kind = rng.choice(
        [
            "jwt",
            "pem",
            "aws",
            "ghp",
            "slack",
            "sk",
            "conn",
            "assign",
            "assign",
            "assign",
            "bearer",
            "basic",
            "email",
            "authz",
        ]
    )
    if kind == "jwt":
        return rng.choice(["", "Bearer ", "token ", "x-", '"', "\u00e9", "_", "a.", "a.b."]) + _jwt(
            rng
        )
    if kind == "pem":
        return _pem(rng)
    if kind == "aws":
        return "AKIA" + _pick(rng, string.ascii_uppercase + string.digits, 16, 16)
    if kind == "ghp":
        return "ghp_" + _pick(rng, _ALNUM, 20, 40)
    if kind == "slack":
        return "xoxb-" + _pick(rng, _ALNUM + "-", 10, 40)
    if kind == "sk":
        return rng.choice(["sk", "pk", "rk"]) + "-" + _pick(rng, _ALNUM + "_-", 16, 48)
    if kind == "conn":
        scheme = rng.choice(["postgresql", "redis", "https", "amqp+tls"])
        return f"{scheme}://agent:{_pick(rng, _ALNUM + '_.-', 6, 20)}@db:5432/x"
    if kind == "assign":
        return _assignment(rng)
    if kind == "bearer":
        return f"{rng.choice(['Authorization: ', '', 'X-Api-Token: ', 'access_token='])}Bearer {_pick(rng, _ALNUM + '._~+/=-', 16, 60)}"
    if kind == "basic":
        return f"Authorization: Basic {_pick(rng, _B64, 16, 60)}=="
    if kind == "email":
        return f"{_pick(rng, string.ascii_lowercase + '._%+-', 3, 20)}@{_pick(rng, string.ascii_lowercase, 3, 10)}.com"
    return f'{{"Authorization": "Bearer {_pick(rng, _ALNUM, 20, 40)}"}}'


def _filler(rng: random.Random) -> str:
    parts = []
    for _ in range(rng.randint(0, 8)):
        parts.append(
            rng.choice(
                [
                    rng.choice(_WORDS),
                    rng.choice(
                        ["'", '"', "[", "]", "(", ")", "{", "}", ",", ";", ":", "=", "-", "."]
                    ),
                    " " * rng.randint(1, 5),
                    "\n",
                    _pick(rng, _ALNUM, 1, 30),
                ]
            )
        )
    return " ".join(parts)


def make_case(rng: random.Random) -> str:
    """Build one random text with zero to four secret shapes in filler."""
    pieces = [_filler(rng)]
    for _ in range(rng.choice([0, 1, 1, 1, 2, 3, 4])):
        pieces.append(_secret(rng))
        pieces.append(_filler(rng))
    text = rng.choice(["", " ", "\n", "  "]).join(pieces)
    roll = rng.random()
    if roll < 0.15:
        text = text[rng.randint(0, len(text)) :]  # a cut at the start
    elif roll < 0.30:
        text = text[: rng.randint(0, len(text))]  # a cut at the end
    return text


def weaker_than_old(text: str, keep_email: bool) -> list[str]:
    """Return the parts of ``text`` that the old filter removed and the live filter kept."""
    if keep_email:
        email_name: str = "email"
        without_email = tuple(d for d in old._DETECTORS if d[0] != email_name)
        with patch.object(old, "_DETECTORS", without_email):
            old_out = old.redact_text(text)
    else:
        old_out = old.redact_text(text)
    new_out = live.redact_text(text, keep_email=keep_email)
    kept: list[str] = []
    for fragment in _MARKER.split(new_out):
        # The words `Bearer` and `Basic` are not secrets. The old filter replaced them after a
        # key word and kept the token; the live filter keeps the word and removes the token.
        # A value that follows a marker and runs up to its closing bracket (`[REDACTED:x`) leaves
        # that `]` behind. It is not a secret.
        fragment = fragment.removeprefix("]")
        kept.extend(piece for piece in _SCHEME_WORD.split(fragment) if piece)
    return [piece for piece in kept if piece not in old_out]


def run_differential(cases: int, seed: int) -> tuple[int, int, list[str]]:
    """Run the comparison and return (cases the old filter changed, cases total, failures)."""
    rng = random.Random(seed)
    changed = 0
    failures: list[str] = []
    for index in range(cases):
        text = make_case(rng)
        keep_email = index % 2 == 0
        if old.redact_text(text) != text:
            changed += 1
        if weaker_than_old(text, keep_email):
            failures.append(f"case {index} (seed {seed}, keep_email={keep_email})")
    return changed, cases, failures


def test_the_live_filter_removes_everything_that_the_old_filter_removed() -> None:
    """No text that the old filter removed survives the live filter."""
    changed, total, failures = run_differential(CASES, SEED)

    assert changed > total // 4, "the generator must make the old filter fire on many cases"
    assert not failures, (
        f"{len(failures)} cases kept text that the old filter removed: {failures[:5]}"
    )


def test_the_differential_check_sees_a_weaker_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    """A guard needs a seeded negative: a live filter without the jwt detector must fail it."""
    monkeypatch.setattr(
        live,
        "_DETECTORS",
        tuple(d for d in live._DETECTORS if d[0] != "jwt"),
    )

    _changed, _total, failures = run_differential(600, SEED)

    assert failures


# --------------------------------------------------------------------------
# The same check for the field names that `redact_mapping` replaces by name
# --------------------------------------------------------------------------

_KEY_WORDS = [
    "password",
    "passwd",
    "pwd",
    "secret",
    "api_key",
    "apikey",
    "token",
    "access_key",
    "private_key",
    "credential",
    "credentials",
]


def _random_key(rng: random.Random) -> str:
    """Build a field name from a key word, with a qualifier and a random case in each letter."""
    word = rng.choice(_KEY_WORDS)
    if rng.random() < 0.4:
        word = rng.choice(["db", "my", "x1", "client", "API", "Aws_Secret"]) + "_" + word
    name = "".join(rng.choice([c.lower(), c.upper()]) for c in word)
    roll = rng.random()
    if roll < 0.15:
        name = name.replace("_", "-")
    elif roll < 0.30:
        name = name.replace("_", "")
    elif roll < 0.35:
        name = rng.choice(["max_", "n", "", "x"]) + name + rng.choice(["_name", "_count", "s", ""])
    return name


def weaker_mapping(rng: random.Random) -> list[str]:
    """Return the field names that the old filter replaced and the live filter did not."""
    data: dict[str, object] = {}
    for _ in range(rng.randint(1, 5)):
        key = _random_key(rng)
        value: object = "plain" + _pick(rng, _ALNUM, 6, 20)
        if rng.random() < 0.3:
            value = {_random_key(rng): value}
        elif rng.random() < 0.2:
            value = [value, value]
        data[key] = value
    before = old.redact_mapping(data)
    after = live.redact_mapping(data)
    return [key for key in data if before[key] != data[key] and after[key] != before[key]]


def run_mapping_differential(cases: int, seed: int) -> tuple[int, list[int]]:
    """Return (cases run, the cases that got weaker)."""
    rng = random.Random(seed)
    failures = [index for index in range(cases) if weaker_mapping(rng)]
    return cases, failures


def test_the_live_filter_replaces_every_field_name_that_the_old_filter_replaced() -> None:
    """A name in any letter case, with a hyphen or a qualifier, is replaced as before."""
    cases, failures = run_mapping_differential(CASES, SEED)

    assert cases == CASES
    assert not failures, f"{len(failures)} cases kept a value under a credential name"


def test_the_mapping_check_sees_a_weaker_name_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rule of the first review round (the snake_case form only) must fail the check."""

    def only_snake_case(key: str) -> bool:
        snake = live._CAMEL_BREAK.sub("_", key.replace("-", "_"))
        return live._CREDENTIAL_KEY.match(snake) is not None

    monkeypatch.setattr(live, "_is_credential_key", only_snake_case)

    _changed, failures = run_mapping_differential(600, SEED)

    assert failures
