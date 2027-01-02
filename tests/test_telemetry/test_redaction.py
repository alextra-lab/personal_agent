"""Tests for telemetry secret redaction (FRE-1068).

The corpus is deliberately split into positive cases (one per detector, each of
which must fire) and negative cases (which must pass through byte-identical).
A rule that never fires and a rule that works produce the same clean result on
positives alone, which is the failure mode FRE-1068's acceptance criteria calls
out; the negative corpus is what distinguishes them.

No value in this file is a live credential. Every secret-shaped string is
synthetic.
"""

from __future__ import annotations

import pytest

from personal_agent.telemetry.redaction import redact_mapping, redact_text

# --------------------------------------------------------------------------
# Positive corpus: one case per detector. Each must be redacted.
# --------------------------------------------------------------------------


def _shaped(prefix: str, body: str) -> str:
    """Assemble a secret-shaped fixture at import time.

    The halves are kept apart in the source so no committed line contains a
    contiguous credential-shaped literal. GitHub push protection blocks such a
    line even when the value is entirely fabricated — it blocked this very file
    on first push — and a test suite that cannot be pushed is not a test suite.

    Args:
        prefix: The token's recognisable prefix.
        body: The synthetic remainder.

    Returns:
        The assembled fixture value.
    """
    return prefix + body


AWS_KEY = _shaped("AKIA", "EXAMPLEEXAMPLE00")
JWT = _shaped("eyJ", "0FAKEHEADER0.eyJ0FAKEPAYLOAD0.0FAKESIGNATURE0")
GITHUB_PAT = _shaped("ghp_", "0000EXAMPLE0000EXAMPLE0000EXAMPLE000")
SLACK_TOKEN = _shaped("xoxb-", "0000000000-EXAMPLEEXAMPLE")
API_KEY = _shaped("sk-", "proj0000example0000example000")

POSITIVE_CASES: list[tuple[str, str, str]] = [
    (
        "aws_access_key",
        f"aws configure set aws_access_key_id {AWS_KEY}",
        AWS_KEY,
    ),
    (
        "jwt",
        f"Authorization: Bearer {JWT}",
        JWT,
    ),
    (
        "github_pat",
        f"git remote add origin https://{GITHUB_PAT}@github.com/x/y",
        GITHUB_PAT,
    ),
    (
        "slack_token",
        f"curl -H 'token: {SLACK_TOKEN}'",
        SLACK_TOKEN,
    ),
    (
        "api_key",
        f"client = OpenAI(api_key='{API_KEY}')",
        API_KEY,
    ),
    (
        "connection_string",
        "psql postgresql://agent:s3cr3tP4ssw0rd@postgres:5432/personal_agent",
        "s3cr3tP4ssw0rd",
    ),
    (
        "credential_assignment",
        "driver.session(password='mSX4VOSLOGUgbnimlvnFsi5c71wnhNH')",
        "mSX4VOSLOGUgbnimlvnFsi5c71wnhNH",
    ),
    (
        "credential_assignment",
        "PGPASSWORD=hunter2hunter2 psql -h postgres",
        "hunter2hunter2",
    ),
    # FRE-1855: a credential word that a suffix follows.
    (
        "credential_assignment",
        "cfg AGENT_DATABASE_ADMIN_PASSWORD_FOR_MIGRATIONS=hunter2hunter2",
        "hunter2hunter2",
    ),
    (
        "credential_assignment",
        "api_key_for_prod=hunter2hunter2",
        "hunter2hunter2",
    ),
    (
        "credential_assignment",
        "X-Api-Key-For-Prod: hunter2hunter2",
        "hunter2hunter2",
    ),
    (
        "credential_assignment",
        "SECRET_KEY_BASE=hunter2hunter2 rails s",
        "hunter2hunter2",
    ),
    (
        "credential_pair",
        '{"api_key_for_prod": "hunter2hunter2", "retries": 3}',
        "hunter2hunter2",
    ),
    (
        "credential_pair",
        "env = {'AGENT_DATABASE_ADMIN_PASSWORD_FOR_MIGRATIONS': 'hunter2hunter2'}",
        "hunter2hunter2",
    ),
    (
        "credential_flag",
        "neo4j-admin --password Sup3rS3cretValue dump",
        "Sup3rS3cretValue",
    ),
    (
        "private_key",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAxYZ\n-----END RSA PRIVATE KEY-----",
        "MIIEowIBAAKCAQEAxYZ",
    ),
    (
        "email",
        "Draft a reply to susan.example@contoso.com about the invoice",
        "susan.example@contoso.com",
    ),
]

#: FRE-1855: keys with a credential word and suffix words. The LAST word decides. Each list is used
#: by the text tests, the quoted tests, the mapping tests and (through POSITIVE_CASES and
#: NEGATIVE_CASES) by the parity test of the Filebeat filter, so Python and the real Filebeat read
#: the same keys.
SUFFIX_REDACTED_KEYS: list[str] = [
    "api_key_for_prod",
    "PASSWORD_FOR_MIGRATIONS",
    "AGENT_DATABASE_ADMIN_PASSWORD_FOR_MIGRATIONS",
    "X-Api-Key-For-Prod",
    "SECRET_KEY_BASE",
    "DB_PASSWORD_FOR_THE_REPLICA_OF_THE_PROD_CLUSTER",
    "PASSWORD_ENV_PROD",
    "SECRET_KEY_ID_OLD",
    "api_key_name_for_prod",
    "token_file_backup",
    "client_secret_v2",
    "PASSWORD_" + "_".join(["w"] * 15),
]
SUFFIX_KEPT_KEYS: list[str] = [
    "token_count",
    "api_key_name",
    "PASSWORD_FILE",
    "AGENT_SECRET_PATH",
    "token_budget",
    "PASSWORD_ENV",
    "token_prefix",
    "token_hash",
    "token_source",
    "first_token_ms",
    "token_estimate",
    "TOKEN_URL",
    "token_endpoint",
    "password_policy",
    "api_key_header",
    "secret_key_id",
    "token_expires_at",
    "secret_sauce_description",
    "DB_PASSWORD_FOR_THE_REPLICA_OF_THE_PROD_CLUSTER_FILE",
]
SUFFIX_VALUE = "hunter2" + "hunter2" + "hunter2"

POSITIVE_CASES += [
    ("credential_assignment", f"cfg {key}={SUFFIX_VALUE} tail", SUFFIX_VALUE)
    for key in SUFFIX_REDACTED_KEYS
] + [
    ("credential_pair", f'{{"{key}": "{SUFFIX_VALUE}", "n": 1}}', SUFFIX_VALUE)
    for key in SUFFIX_REDACTED_KEYS
]


@pytest.mark.parametrize(("detector", "raw", "secret"), POSITIVE_CASES)
def test_positive_corpus_secret_is_removed(detector: str, raw: str, secret: str) -> None:
    """Every detector fires: the secret substring is gone and a marker is left."""
    result = redact_text(raw)

    assert secret not in result, f"{detector}: secret survived redaction"
    assert "[REDACTED:" in result, f"{detector}: no marker emitted"


# FRE-2047: a key with a `pk_` prefix and an underscore. The value is invented and assembled here.
PK_UNDERSCORE_KEY = _shaped("pk_", "0EXAMPLE0example0EXAMPLE0example0")


def test_a_pk_underscore_key_is_redacted() -> None:
    raw = f"Authorization: Bearer {PK_UNDERSCORE_KEY} sent"
    out = redact_text(raw)
    assert PK_UNDERSCORE_KEY not in out
    assert "[REDACTED:api_key]" in out


@pytest.mark.parametrize(
    "text",
    [
        "select pk_id, pk_users from accounts",
        "table pk_users_sessions",  # a name of 17 characters after `pk_`... under 24
        "the pk_id column",
    ],
)
def test_a_primary_key_name_is_not_a_pk_underscore_key(text: str) -> None:
    assert redact_text(text) == text


def test_private_key_body_is_redacted_not_just_the_header() -> None:
    """The PEM body must go, not merely the BEGIN line."""
    pem = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAAB\n"
        "AAAAMwAAAAtzc2gtZWQyNTUxOQAAACDsecretkeymaterialhere\n"
        "-----END OPENSSH PRIVATE KEY-----"
    )
    result = redact_text(pem)

    assert "b3BlbnNzaC1rZXktdjEA" not in result
    assert "secretkeymaterialhere" not in result


# --------------------------------------------------------------------------
# Negative corpus: must pass through byte-identical.
# --------------------------------------------------------------------------

NEGATIVE_CASES: list[tuple[str, str]] = [
    # The env-lookup forms measured in live telemetry (FRE-1068 audit).
    ("env_get", "password=os.environ.get('AGENT_NEO4J_PASSWORD')"),
    ("env_get_spaced", 'password = os.environ.get("AGENT_NEO4J_PASSWORD")'),
    ("env_getenv", "password=os.getenv('POSTGRES_PASSWORD')"),
    ("env_subscript", "password=environ['POSTGRES_PASSWORD']"),
    ("shell_var_braced", "PGPASSWORD=${POSTGRES_PASSWORD} psql -h postgres"),
    ("shell_var_plain", "PGPASSWORD=$POSTGRES_PASSWORD psql -h postgres"),
    ("shell_var_default", "PGPASSWORD=${POSTGRES_PASSWORD:-postgres} psql -h postgres"),
    ("process_env", "token: process.env.GITHUB_TOKEN"),
    # Placeholders and documentation values.
    ("placeholder_angle", "password=<your-password-here>"),
    ("placeholder_changeme", "password=changeme"),
    ("placeholder_example", "api_key=example-key-value"),
    ("placeholder_redacted", "token=REDACTED"),
    # Ordinary prose and structured content that must not be mangled.
    ("prose", "The user asked how to reset a forgotten password on the router."),
    ("url_no_creds", "curl -s 'https://api.github.com/repos/alextra-lab/personal_agent'"),
    ("event_name", "tool_call_completed"),
    ("json_fragment", '{"event_type": "bash_started", "duration_ms": 12.5}'),
    ("path", "/opt/seshat/telemetry/captains_log/captures/2026-08-04/abc.json"),
    # FRE-1855: a suffix after the credential word does not make every key a credential. Each
    # value is long enough to be redacted if the key matched.
    ("counter_token_count", "token_count=123456 prompt_tokens=7890"),
    ("name_api_key_name", "api_key_name=prod-openai-key"),
    ("file_password_file", "PASSWORD_FILE=/run/secrets/x"),
    ("file_secret_path", "AGENT_SECRET_PATH=/run/secrets/db_secret"),
    ("budget_token_budget", "token_budget=120000 token_limit=500000"),
    ("env_password_env", "PASSWORD_ENV=DB_PASSWORD_VARIABLE"),
    ("env_lookup_with_suffix", "DB_PASSWORD_FOR_MIGRATIONS=${MIGRATION_PASSWORD}"),
    ("placeholder_with_suffix", "api_key_for_prod=changeme"),
    # The quoted (`credential_pair`) form of the same keys.
    ("pair_token_count", '{"token_count": "hunter2hunter2", "token_budget": "hunter2hunter2"}'),
    ("pair_api_key_name", '{"api_key_name": "prod-openai-key"}'),
    ("pair_password_file", '{"PASSWORD_FILE": "/run/secrets/x"}'),
    # FRE-1855 review: a key that holds no secret, with a value that looks like one or like data.
    ("token_prefix", "token_prefix=sk-abcdef"),
    ("token_hash", "token_hash=0123abcd4567ef89"),
    ("token_source", "token_source=request_header"),
    ("first_token_ms", "first_token_ms=1234.5"),
    ("token_estimate", "token_estimate=12345"),
    ("token_url", "TOKEN_URL=https://auth.example.org/oauth/token"),
    ("token_endpoint", "token_endpoint=https://auth.example.org/oauth/token"),
    ("password_policy", "password_policy=strict"),
    ("api_key_header", "api_key_header=X-API-Key"),
]

NEGATIVE_CASES += [
    (f"kept_{key}", f"cfg {key}={SUFFIX_VALUE} tail") for key in SUFFIX_KEPT_KEYS
] + [(f"kept_pair_{key}", f'{{"{key}": "{SUFFIX_VALUE}", "n": 1}}') for key in SUFFIX_KEPT_KEYS]


@pytest.mark.parametrize(("label", "raw"), NEGATIVE_CASES)
def test_negative_corpus_passes_through_unchanged(label: str, raw: str) -> None:
    """Non-secret content is never touched — proves the rule is not firing blindly."""
    assert redact_text(raw) == raw, f"{label}: false positive"


# --------------------------------------------------------------------------
# Structural behaviour
# --------------------------------------------------------------------------


def test_redact_mapping_recurses_dicts_and_lists() -> None:
    """Nested structures are redacted at any depth, including inside lists."""
    doc = {
        "event_type": "bash_started",
        "command": "psql postgresql://agent:n3st3dS3cret@postgres:5432/db",
        "arguments": {"command": f"export TOKEN={GITHUB_PAT}"},
        "messages_preview": [
            {"content_preview": "reach me at nested.person@contoso.com"},
            {"content_preview": "nothing sensitive here"},
        ],
        "duration_ms": 12.5,
        "success": True,
        "missing": None,
    }

    result = redact_mapping(doc)

    assert "n3st3dS3cret" not in result["command"]
    assert GITHUB_PAT not in result["arguments"]["command"]
    assert "nested.person@contoso.com" not in result["messages_preview"][0]["content_preview"]
    assert result["messages_preview"][1]["content_preview"] == "nothing sensitive here"
    # Non-string scalars pass through untouched, with their types intact.
    assert result["duration_ms"] == 12.5
    assert result["success"] is True
    assert result["missing"] is None
    assert result["event_type"] == "bash_started"


def test_redact_mapping_does_not_mutate_the_input() -> None:
    """Redaction returns a new structure; the caller's dict is left alone."""
    doc = {"command": "PGPASSWORD=hunter2hunter2 psql"}
    original = doc["command"]

    redact_mapping(doc)

    assert doc["command"] == original


def test_redaction_is_idempotent() -> None:
    """Redacting an already-redacted value is a no-op, so double application is safe."""
    once = redact_text("PGPASSWORD=hunter2hunter2 psql -h postgres")
    twice = redact_text(once)

    assert once == twice


def test_field_names_are_preserved() -> None:
    """Keys are never redacted — a field named 'password' must stay queryable."""
    result = redact_mapping({"password": "hunter2hunter2", "api_key_name": "prod"})

    assert set(result) == {"password", "api_key_name"}


def test_credential_field_name_redacts_a_value_no_detector_would_catch() -> None:
    """A bare value under a credential key is redacted on the key alone.

    ``{"password": "hunter2"}`` carries no secret *shape* — without a key-aware
    rule the value would survive every pattern detector.
    """
    result = redact_mapping({"password": "hunter2hunter2", "db_password": "plainvalue"})

    assert result["password"] == "[REDACTED:credential_field]"
    assert result["db_password"] == "[REDACTED:credential_field]"


@pytest.mark.parametrize("key", SUFFIX_KEPT_KEYS)
def test_credential_key_rule_does_not_overreach(key: str) -> None:
    """A key that ends in a skip word is not treated as a secret (FRE-1855).

    The word before the suffix is a credential word, but the last word (``count``, ``name``,
    ``prefix``, ``ms``, ``url``, ...) says that the value is a count, a name, a time, a place or a
    derived value. The same keys are in the text tests and in the Filebeat parity corpus.
    """
    assert redact_mapping({key: SUFFIX_VALUE})[key] == SUFFIX_VALUE


@pytest.mark.parametrize("key", [*SUFFIX_REDACTED_KEYS, "apiKeyForProd"])
def test_credential_key_rule_reads_the_suffix_words(key: str) -> None:
    """FRE-1855: a credential word followed by suffix words still names a credential.

    Only the last word decides, so a skip word in the middle (``api_key_name_for_prod``) does not
    keep the value, and a run of 15 suffix words is read.
    """
    assert redact_mapping({key: SUFFIX_VALUE})[key] == "[REDACTED:credential_field]"


@pytest.mark.parametrize("key", ["tokenPrefix", "apiKeyHeader", "passwordPolicy", "tokenCount"])
def test_credential_key_rule_reads_the_last_word_of_a_camel_case_key(key: str) -> None:
    """FRE-1855: the check of the last word works on the snake_case form too."""
    assert redact_mapping({key: SUFFIX_VALUE})[key] == SUFFIX_VALUE


def test_credential_field_preserves_indirection_values() -> None:
    """An env-lookup under a credential key stays readable — it is not a secret."""
    result = redact_mapping({"password": "${POSTGRES_PASSWORD}"})

    assert result["password"] == "${POSTGRES_PASSWORD}"


def test_detect_secrets_reports_only_what_would_actually_be_redacted() -> None:
    """A pattern match is not a finding — the safe-value guard must apply.

    Without this, an audit counts every ``password=os.environ.get(...)`` in the
    corpus as a secret and reports an inflated figure.
    """
    from personal_agent.telemetry.redaction import detect_secrets

    assert detect_secrets("password=os.environ.get('PGPASSWORD')") == ()
    assert "credential_assignment" in detect_secrets("PGPASSWORD=hunter2hunter2 psql")


def test_detect_secrets_agrees_with_redact_text() -> None:
    """The reporting API and the enforcing API cannot disagree."""
    from personal_agent.telemetry.redaction import detect_secrets

    for _label, raw in NEGATIVE_CASES:
        assert detect_secrets(raw) == (), f"{raw!r} reported as a secret but is not redacted"
    for _detector, raw, _secret in POSITIVE_CASES:
        assert detect_secrets(raw), f"{raw!r} is redacted but not reported"


def test_marker_names_the_detector_that_fired() -> None:
    """The marker is attributable, so a fired rule is visible rather than silent."""
    result = redact_text(f"aws_access_key_id {AWS_KEY}")

    assert "[REDACTED:aws_access_key]" in result


def test_redaction_fails_closed_on_internal_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A redactor that raises yields a redacted marker, never the raw value.

    FRE-1068: 'secrets are always redacted' and 'degrade to the original record'
    are contradictory. Content fails closed.
    """
    import personal_agent.telemetry.redaction as redaction

    def boom(*_args: object) -> str:
        raise RuntimeError("detector exploded")

    monkeypatch.setattr(redaction, "_apply_detectors", boom)

    result = redaction.redact_mapping({"command": "PGPASSWORD=hunter2hunter2 psql"})

    assert result["command"] == "[REDACTED:error]"


def test_non_string_keys_and_empty_values_are_safe() -> None:
    """Degenerate shapes do not raise."""
    assert redact_mapping({}) == {}
    assert redact_mapping({"a": ""}) == {"a": ""}
    assert redact_mapping({"a": []}) == {"a": []}
    assert redact_text("") == ""


@pytest.mark.parametrize(
    "run",
    [
        "x" * 50_000,
        "a." * 25_000,
        "ab-" * 17_000,
        "--a" * 17_000,
        "-" * 50_000,
        "a@" * 25_000,
        "a%" * 25_000,
        "." * 50_000,
        "_" * 50_000,
    ],
)
def test_a_long_run_without_spaces_is_scanned_in_linear_time(run: str) -> None:
    """FRE-1419: a 50 KiB `run_python` output must not hold the event loop for seconds.

    Four detectors started a scan at every position of a long run of name characters,
    and rescanned the run to its end each time: 8,000 letters took 3.8 s, 50,000 dotted
    characters 7 s, 25,000 dashes 26 s. Each scan is now bounded or starts at the head of a run.
    """
    import time

    started = time.monotonic()
    redact_text(run)
    assert time.monotonic() - started < 1.0


def test_the_head_of_a_run_still_matches_after_the_linear_time_change() -> None:
    """The lookbehinds keep each detector's reach: a secret that follows a run is found."""
    mail = "write to " + "a" * 5_000 + " or susan.example@contoso.com now"
    assert "susan.example@contoso.com" not in redact_text(mail)
    assert "hunter2hunter2" not in redact_text("x" * 5_000 + " db_password=hunter2hunter2")
    assert "hunter2hunter2" not in redact_text("see ...postgres://u:hunter2hunter2@db/x")


@pytest.mark.parametrize("separator", ["%2C", ",", "+", "-", " ", ";", "/"])
def test_adjacent_addresses_are_both_redacted(separator: str) -> None:
    """FRE-1419: a lookbehind on the local part left the second address of a pair."""
    result = redact_text(f"to=ann@contoso.com{separator}bob@contoso.com")

    assert "ann@" not in result
    assert "bob@" not in result
    assert "@contoso.com" not in result


def test_a_local_part_over_64_characters_is_still_cut_at_the_at_sign() -> None:
    """The bound is a partial match at worst: the domain and the tail of the name go."""
    result = redact_text("mail " + "a" * 100 + "@contoso.com now")

    assert "@contoso.com" not in result
    assert "[REDACTED:email]" in result


@pytest.mark.parametrize(
    ("raw", "kept", "gone"),
    [
        ("db_password=hunter2hunter2 x", "db_password=", "hunter2hunter2"),
        ("MY_API_KEY: abcd1234efgh", "MY_API_KEY: ", "abcd1234efgh"),
        (
            "export AWS_SECRET_ACCESS_SECRET='s3cr3tvalue99'",
            "AWS_SECRET_ACCESS_SECRET=",
            "s3cr3tvalue99",
        ),
        ("x-auth-token = qwertyuiop12", "x-auth-token = ", "qwertyuiop12"),
        ("password_token=abcdefgh1234", "password_token=", "abcdefgh1234"),
        ("token_password=abcdefgh1234", "token_password=", "abcdefgh1234"),
    ],
)
def test_a_prefixed_credential_name_keeps_its_prefix_and_loses_its_value(
    raw: str, kept: str, gone: str
) -> None:
    """FRE-1419: the match starts at the key word, and the prefix is not part of it."""
    result = redact_text(raw)

    assert kept in result
    assert gone not in result
    assert "[REDACTED:credential_assignment]" in result


def test_200_kib_of_letters_is_scanned_fast() -> None:
    """The scan from every position of a run is constant once the name prefix is gone."""
    import time

    started = time.monotonic()
    redact_text("x" * 200_000)
    assert time.monotonic() - started < 0.5
