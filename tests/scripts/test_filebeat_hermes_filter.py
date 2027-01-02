"""FRE-1854 — the filter of the Hermes log shipper (design D3, acceptance criterion 1).

Three levels, all driven by `config/filebeat/filebeat-hermes.yml` (the config is the single source):

- L1: the patterns of the config applied in Python to seeded lines. No Docker. With a seeded negative:
  without the `replace` rules the guard must catch every seed, and without both every seed survives.
- L2: the structure of the config (order, fail-closed settings, the Filebeat fields that are dropped).
- L3: the real Filebeat 8.19.0 on fixture files. It runs in CI and does not skip there.

Every identifier below is synthetic and reserved (`123e4567-...`, `+1555...`).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from personal_agent.telemetry.redaction import redact_text
from tests.scripts import filebeat_hermes_guard_regex as guard_regex
from tests.scripts import filebeat_hermes_harness as fb

UUID = "123e4567-e89b-42d3-a456-426614174000"
UUID_PLAIN = UUID.replace("-", "")
PHONE = "+15551234567"
DIGITS = "15551234567"
MASKED = "+155****4567"
MASKED_NO_PLUS = "155****4567"
GROUP = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcd012="  # 43 base64 characters and one padding
GROUP_BODY = GROUP.rstrip("=")
GROUP_ENCODED = GROUP_BODY + "%3D"

# (label, line, the values that must be gone). A person's identifier, in a context.
CONTACT_SEEDS: list[tuple[str, str, list[str]]] = [
    ("unauthorized", f"Unauthorized user: {UUID} on signal", [UUID]),
    ("unauthorized phone", f"Unauthorized user: {PHONE} on signal", [PHONE]),
    ("dm key uuid", f"Session agent:main:signal:dm:{UUID} reset", [UUID]),
    ("dm key phone", f"Session agent:main:signal:dm:{PHONE} reset", [PHONE]),
    (
        "group key",
        f"Session agent:main:signal:group:group:{GROUP}:{UUID} reset",
        [GROUP, UUID],
    ),
    ("notify phone", f"Sent restart notification to signal:{PHONE} ok", [PHONE]),
    ("notify uuid", f"Sent restart notification to signal:{UUID} ok", [UUID]),
    ("notify digits", f"Sent restart notification to signal:{DIGITS} ok", [DIGITS]),
    ("user label", f"Mirror failed user={UUID} chat={PHONE}", [UUID, PHONE]),
    ("aci", f"sender ACI:{UUID} wrote", [UUID]),
    ("aci no hyphens", f"sender ACI:{UUID_PLAIN} wrote", [UUID_PLAIN]),
    ("pni", f"sender PNI:{UUID} wrote", [UUID]),
    ("username", "sender u:alice_smith.42 wrote", ["alice_smith.42"]),
    (
        "rpc dictionary",
        f"{{'recipientAddress': {{'uuid': '{UUID}', 'number': '{PHONE}'}}, 'type': 'X'}}",
        [UUID, PHONE],
    ),
    ("url encoded", f"GET /v1/events?account=%2B{DIGITS} HTTP/1.1", [DIGITS]),
    ("url encoded lower", f"GET /v1/events?account=%2b{DIGITS} HTTP/1.1", [DIGITS]),
    ("masked", f"number {MASKED} masked", [MASKED, "4567"]),
    ("masked without plus", f"number {MASKED_NO_PLUS} masked", ["4567"]),
    ("digits only", f"account {DIGITS} sent", [DIGITS]),
    ("group padded", f"left {GROUP} now", [GROUP_BODY]),
    ("group percent", f"GET /groups/{GROUP_ENCODED}/members", [GROUP_BODY]),
    ("group unpadded after label", f"joined group:{GROUP_BODY} ok", [GROUP_BODY]),
    # A quote after the separator, and the keys of a dictionary or of a JSON envelope (review item C).
    ("chat_id with a quote", f"Route chat_id='{UUID}' failed", [UUID]),
    ("user_id in a dict", f"Event {{'user_id': '{UUID}'}} dropped", [UUID]),
    ("chat_id in json", f'Event {{"chat_id": "{UUID}"}} dropped', [UUID]),
    ("unauthorized with a quote", f"Unauthorized user: '{UUID}' on signal", [UUID]),
    (
        "signal-cli envelope source",
        f'{{"envelope": {{"source": "{UUID}", "timestamp": 1}}}}',
        [UUID],
    ),
    ("sender in json", f'{{"sender": "{PHONE}", "chat": "{UUID}"}}', [PHONE, UUID]),
    ("requested chat", f"card sent (requested_chat={UUID}, requested_thread=None)", [UUID]),
    ("url encoded dm key", f"GET /sessions/signal%3Adm%3A{UUID}/messages HTTP/1.1", [UUID]),
    (
        "url encoded group key",
        f"GET /sessions/signal%3Agroup%3Agroup%3A{GROUP_ENCODED}%3A{UUID} HTTP/1.1",
        [GROUP_BODY, UUID],
    ),
    (
        "response chunk recipient",
        f"[Signal] Sending response chunk 1/1 (12 chars) to {UUID}",
        [UUID],
    ),
    (
        "image recipient cut at 30",
        f"Signal send_multiple_images: received 2 image(s) for {UUID[:30]} - scheduler state: ok",
        [UUID[:30]],
    ),
    # The digit run: what follows the digits does not matter (review item E).
    ("digits and a file name", f"Saved {DIGITS}_photo.jpg to disk", [DIGITS]),
    ("digits and letters", f"got {DIGITS}abc back", [DIGITS]),
]

# Secrets that a contact rule in front of the script would hide (review item B). Each value is
# assembled here so that no committed line holds a credential-shaped literal.
BOT_TOKEN = "1234567890" + ":" + "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
LONG_KEY_NAME = "AGENT_DATABASE_ADMIN_ROLE_FOR_THE_MIGRATIONS_PASSWORD"
SECRET_SEEDS: list[tuple[str, str, list[str]]] = [
    (
        "long key name that ends in PASSWORD",
        f"{LONG_KEY_NAME}=hunter2hunter2",
        ["hunter2hunter2"],
    ),
    ("bot token after token=", f"token={BOT_TOKEN}", [BOT_TOKEN, "AAHdqTcv"]),
    ("bot token in a json pair", f'{{"token": "{BOT_TOKEN}"}}', [BOT_TOKEN, "AAHdqTcv"]),
    (
        "api key that starts with digits",
        "api_key=123456789-abcdefghijklmnop",
        ["123456789", "abcdefghijklmnop"],
    ),
]

# Ids that Seshat keeps and Hermes keeps too (owner's rule). Each must pass the scrub unchanged
# and the guard must not drop it.
KEPT_LINES: list[tuple[str, str]] = [
    ("trace id", f"done trace_id={UUID} in 5 ms"),
    # FRE-2047: a column that is a primary key is not a `pk_` key (the tail is under 24 characters).
    ("primary key column", "select pk_id, pk_users from accounts"),
    ("session id", "agent run session=20261214_100000_abcd1234 finished"),
    (
        "turn id",
        "turn 20261214_100000_abcd1234:aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee:0a1b2c3d done",
    ),
    ("task id", f"task_id={UUID} started"),
    ("api id", "request api_1797242400_abcd1234 sent"),
    ("cron id", "job cron_abcd1234ef56_20261214_100000 ran"),
    ("counter", "max_tokens=4096 and 1234 tokens in 87 ms"),
    # A name that goes on a word is not a key (review item D).
    ("request uuid", f"request_uuid={UUID} accepted"),
    ("trace uuid", f"trace_uuid={UUID} accepted"),
    ("request uuid in json", f'{{"request_uuid": "{UUID}"}}'),
    # Safe values that the script keeps; the guard must keep them too (review item F).
    ("api key none", "client built with api_key=None"),
    ("token true", "auth token=true for this call"),
    ("environment lookup", 'password=os.environ.get("DB_PASSWORD") for the pool'),
    ("placeholder", "api_key=example-key-here in the sample config"),
    ("marker", "password=[REDACTED:credential_assignment] logged"),
    ("bearer without a digit", "Authorization: Bearer abcdefghijklmnopqrstu sent"),
    ("bearer placeholder", "Authorization: Bearer <your-token-goes-here-123> sent"),
]


@pytest.fixture(scope="module")
def config() -> dict[str, Any]:
    """Load the production config once."""
    return fb.load_config()


@pytest.mark.parametrize(
    ("label", "line", "gone"), CONTACT_SEEDS, ids=[s[0] for s in CONTACT_SEEDS]
)
def test_l1_a_contact_identifier_is_removed(
    config: dict[str, Any], label: str, line: str, gone: list[str]
) -> None:
    """L1: the `replace` rules remove each seeded value, and the guard finds nothing left."""
    out = fb.scrub(line, "log", config)

    for value in gone:
        assert value not in out, f"{label}: {value!r} survived in {out!r}"
    assert not fb.guard_hits(out, "log", config), f"{label}: the guard still matches {out!r}"


@pytest.mark.parametrize(
    ("label", "line", "gone"), CONTACT_SEEDS, ids=[s[0] for s in CONTACT_SEEDS]
)
def test_l1_seeded_negative_the_guard_alone_catches_every_seed(
    config: dict[str, Any], label: str, line: str, gone: list[str]
) -> None:
    """L1 negative: with the `replace` rules removed, the guard drops the raw seeded line.

    And with the rules and the guard both removed, the seeded value is still in the text. A test
    that cannot fail is not a test.
    """
    assert any(v in line for v in gone), f"{label}: the seed does not hold its value"
    assert fb.guard_hits(line, "log", config), f"{label}: the guard misses the raw line {line!r}"


@pytest.mark.parametrize(("label", "line"), KEPT_LINES, ids=[k[0] for k in KEPT_LINES])
def test_l1_ids_and_counters_are_kept(config: dict[str, Any], label: str, line: str) -> None:
    """L1: the owner's rule: session, turn, trace and task ids pass the scrub and the guard."""
    out = fb.scrub(line, "log", config)

    assert out == line, f"{label}: the scrub changed the line: {out!r}"
    assert not fb.guard_hits(out, "log", config), f"{label}: the guard drops the line"


@pytest.mark.parametrize(("label", "line", "gone"), SECRET_SEEDS, ids=[s[0] for s in SECRET_SEEDS])
def test_l1_a_secret_is_redacted_before_the_contact_rules_run(
    config: dict[str, Any], label: str, line: str, gone: list[str]
) -> None:
    """L1 (item B): the script runs first. The line leaves the pipeline with a marker and no value."""
    out = fb.pipeline(line, "log", config)

    for value in gone:
        assert value not in out, f"{label}: {value!r} survived in {out!r}"
    assert "[REDACTED:" in out, f"{label}: no marker in {out!r}"
    assert not fb.guard_hits(out, "log", config), f"{label}: the guard still matches {out!r}"


@pytest.mark.parametrize(("label", "line", "gone"), SECRET_SEEDS, ids=[s[0] for s in SECRET_SEEDS])
def test_l1_seeded_negative_the_old_order_leaks_each_secret_seed(
    config: dict[str, Any], label: str, line: str, gone: list[str]
) -> None:
    """L1 negative (item B): with the contact rules first, the seed survives. The guard drops it.

    The test can fail: the order of the two stages is what keeps the secret out.
    """
    old_order = redact_text(fb.scrub(line, "log", config))

    assert any(v in old_order for v in gone), f"{label}: the old order does not leak: {old_order!r}"
    assert fb.guard_hits(line, "log", config), f"{label}: the guard misses the raw seed"


# Values that `isSafeValue` of the script keeps, and values that it redacts (item F). Each one has
# 4 characters or more, the shortest value that the detectors read.
SAFE_VALUES = [
    "None", "none", "NONE", "null", "true", "False", "changeme", "Redacted", "password", "SECRET",
    "token", "bearer", "basic", "your_password", "your-password", "$HOME_KEY_1", "{secret_value}",
    "<the-token-1>", "[REDACTED:credential_assignment", "%(password)s", "os.environ", "os.getenv(",
    "environ[PASSWORD", "getenv(PASSWORD", "process.env.TOKEN", "example-key-12", "yourtokenhere1",
    "placeholder1", "dummy-value-1", "sample-12345", "xxxxxxxx",
]  # fmt: skip
UNSAFE_VALUES = [
    "hunter2hunter2", "nonexistent", "truest-value", "tokens1234", "passwords", "exampl123",
    "s3cr3t-value", "abcd1234efgh", "redacte1234", "bearerx12", "basic1234", "fals-value",
    "chang-me-1", "Zq8rT5vX2mK9pL4wN7", "nul1-value", "secre-value", "yo-ur-value1",
]  # fmt: skip


def _short(value: str, minimum: int) -> bool:
    return len(value) >= minimum


@pytest.mark.parametrize("value", SAFE_VALUES + UNSAFE_VALUES)
def test_l1_the_guard_drops_an_assignment_only_when_the_script_redacts_it(
    config: dict[str, Any], value: str
) -> None:
    """L1 (item F): `key=value`, `--key value` and a quoted pair. The guard never drops more.

    `redact_text` is the oracle of the script. For the assignment and the flag form the two agree
    both ways. For the quoted pair the guard reads 8 characters or more (16 and a digit for
    `token`), so it may only drop less. Four keywords for each form.
    """
    forms = [
        *((f"x {key}={value} y", True) for key in ("password", "token", "secret", "api_key")),
        *((f"x --{key} {value} y", True) for key in ("password", "token", "api-key")),
        *(
            (f'x {{"{key}": "{value}"}} y', False)
            for key in ("password", "token", "secret", "api_key")
        ),
    ]
    for line, same in forms:
        if len(value) < (4 if same else 8):
            continue
        redacted = redact_text(line) != line
        dropped = fb.guard_hits(line, "log", config)
        if same:
            assert dropped == redacted, f"{line!r}: guard={dropped} script={redacted}"
        else:
            assert not dropped or redacted, f"{line!r}: the guard drops what the script keeps"


@pytest.mark.parametrize(
    "value",
    [
        "abcdefghij",
        "abcdefghijklmnopqrstu",
        "abcdefghijklmnop1",
        "1abcdefghijklmnop",
        "abcdefghijklmn1",
        "<abcdefghijklmnop1>",
        "$abcdefghijklmnop1",
        "Zq8rT5vX2mK9pL4wN7",
    ],
)
def test_l1_the_token_pair_guard_needs_16_characters_and_a_digit_as_the_script(
    config: dict[str, Any], value: str
) -> None:
    """L1 (item F): `{"token": "..."}` is read only with 16 characters and a digit.

    Open: a `token` pair or a bearer value of 16 characters and a digit that starts with a placeholder
    word (`example`, `your`, `placeholder`, `dummy`, `sample`, `xxx`) is kept by the script and
    dropped by the guard (the safe-prefix tree and the digit rule are not combined). Rare, and the
    guard fails closed.
    """
    line = f'x {{"token": "{value}"}} y'

    assert fb.guard_hits(line, "log", config) == (redact_text(line) != line), value


@pytest.mark.parametrize(
    "value",
    [
        "abcdefghijklmnopqrstu",
        "abcdefghijklmnop1",
        "1abcdefghijklmnop",
        "abcdefgh1ijklmnop",
        "abcdefghijklmnopqr1",
        "abcdefghijklmno",
        "abcdefghijklmn1",
        "<abcdefghijklmnop1>",
        "$abcdefghijklmnop1",
        "{abcdefghijklmnop1",
    ],
)
def test_l1_the_bearer_guard_needs_16_characters_and_a_digit_as_the_script(
    config: dict[str, Any], value: str
) -> None:
    """L1 (item G): the guard drops a bearer value only when the script redacts it."""
    line = f"Authorization: Bearer {value} end"

    assert fb.guard_hits(line, "log", config) == (redact_text(line) != line), value


def test_l1_seeded_negative_the_guard_still_drops_a_real_secret_shape(
    config: dict[str, Any],
) -> None:
    """L1 negative (item F): the skip of safe values does not blind the guard to a real value."""
    for line in (
        "api_key=hunter2hunter2",
        "--password hunter2hunter2",
        '{"password": "hunter2hunter2"}',
        "Authorization: Bearer abcdefghijklmnop1",
    ):
        assert fb.guard_hits(line, "log", config), line


def test_l1_the_guard_patterns_are_the_output_of_the_generator(config: dict[str, Any]) -> None:
    """L1 (item F): the long patterns of the config come from `filebeat_hermes_guard_regex`.

    A change of a safe list in `hermes-redact.js` needs a new run of the generator.
    """
    wanted = {
        guard_regex.assignment_pattern(),
        guard_regex.flag_pattern(),
        guard_regex.pair_pattern(),
        guard_regex.token_pair_pattern(),
        guard_regex.bearer_pattern(),
    }
    shown = {
        entry["regexp"]["message"]
        for processor in fb._processor_list(config)  # noqa: SLF001
        if "drop_event" in processor
        for entry in processor["drop_event"]["when"].get("or", [])
        if "regexp" in entry
    }

    assert wanted <= shown, "run: uv run python -m tests.scripts.filebeat_hermes_guard_regex"


def test_l1_the_digit_run_rule_does_not_touch_a_usage_row(config: dict[str, Any]) -> None:
    """L1: a usage row holds `ts_ms` (13 digits). The digit rule is for log lines only."""
    row = '{"ts_ms":1797242400123,"session":"20261214_100000_abcd1234","model":"m"}'

    assert fb.scrub(row, "usage", config) == row
    assert not fb.guard_hits(row, "usage", config)
    assert "<digits>" in fb.scrub("sent 1797242400123 bytes", "log", config)


def test_l1_a_bare_uuid_in_a_signal_cli_error_is_caught_by_the_guard(
    config: dict[str, Any],
) -> None:
    """L1: only inside the two RPC error templates a bare UUID is account text (design O8).

    The script removes it (L3 proves that). The guard drops the line if the script did not run.
    """
    for line in (
        f"Signal RPC error (send): Unregistered user {UUID}",
        f"Signal RPC send failed: no such contact {UUID_PLAIN}",
    ):
        assert fb.guard_hits(fb.scrub(line, "log", config), "log", config), line
    # Outside the templates a bare UUID stays (no blanket removal).
    other = f"Failed to load profile {UUID} from cache"
    assert fb.scrub(other, "log", config) == other
    assert not fb.guard_hits(other, "log", config)


def test_l2_the_processors_run_in_the_designed_order(config: dict[str, Any]) -> None:
    """L2: secrets (the script) first, contact identifiers, guard, parse, level filter, drop fields.

    The script runs first because a contact rule in front of it could rewrite the key or the value of
    an assignment and hide the secret (review item B).
    """
    processors = [next(iter(p)) for p in fb._processor_list(config)]  # noqa: SLF001

    assert processors[:3] == ["script", "replace", "replace"]
    assert processors[3:5] == ["drop_event", "drop_event"], "two guards after the contact rules"
    first_dissect = processors.index("dissect")
    assert first_dissect > 4
    assert processors.index("script") == 0
    assert processors[-1] == "drop_fields"
    assert processors.count("replace") == 2
    assert processors.count("script") == 1


def test_l2_nothing_fails_open(config: dict[str, Any]) -> None:
    """L2: `fail_on_error` on every `replace`, a timeout on the script, the error guard first."""
    plist = fb._processor_list(config)  # noqa: SLF001
    for processor in plist:
        if "replace" in processor:
            assert processor["replace"]["fail_on_error"] is True
            assert processor["replace"]["ignore_missing"] is False
        if "script" in processor:
            assert processor["script"]["timeout"]
            assert processor["script"]["file"].endswith("hermes-redact.js")
    guard = plist[3]["drop_event"]["when"]
    assert guard == {"has_fields": ["error.message"]}, "the first guard drops a processor failure"
    last_drop = [p for p in plist if "drop_fields" in p][-1]["drop_fields"]["fields"]
    for field in ("agent", "ecs", "host", "input", "log", "fields", "error", "message"):
        assert field in last_drop, f"{field} must be dropped before the output"


def test_l2_the_output_is_the_hermes_index_with_its_own_user(config: dict[str, Any]) -> None:
    """L2: one output, the Hermes index, the `filebeat_hermes` user, a password from the environment."""
    out = config["output.elasticsearch"]
    assert isinstance(out, dict)
    assert out["username"] == "filebeat_hermes"
    assert out["index"] == "hermes-telemetry-%{+yyyy-MM}"
    assert out["password"] == "${ES_FILEBEAT_HERMES_PASSWORD:}"
    assert config["setup.template.enabled"] is False
    assert config["setup.ilm.enabled"] is False


def test_l2_the_inputs_read_only_the_four_files_with_a_small_fingerprint(
    config: dict[str, Any],
) -> None:
    """L2: `agent.log`, `usage.jsonl` (with their backups), the Hindsight log (FRE-1856) and the harness heartbeat (FRE-1857); fingerprint 64 (M21)."""
    inputs = config["filebeat.inputs"]
    assert isinstance(inputs, list) and len(inputs) == 4
    paths = sorted(p for i in inputs for p in i["paths"])
    assert paths == [
        "/var/log/harness-heartbeat/heartbeat.log",
        "/var/log/harness-heartbeat/heartbeat.log.[0-9]",
        "/var/log/hermes/agent.log",
        "/var/log/hermes/agent.log.[0-9]",
        "/var/log/hermes/hindsight/hindsight.log",
        "/var/log/hermes/hindsight/hindsight.log.[0-9]",
        "/var/log/hermes/usage/usage.jsonl",
        "/var/log/hermes/usage/usage.jsonl.[0-9]",
    ]
    for i in inputs:
        assert i["prospector.scanner.fingerprint"]["length"] == 64
        assert i["prospector.scanner.fingerprint"]["offset"] == 0
        assert "file_identity.fingerprint" in i


# ---------------------------------------------------------------------------
# L3: the real Filebeat
# ---------------------------------------------------------------------------

# Every seed of L1 goes through the real pipeline too, one log line each (items B to F).
SEED_LOG_LINES = [
    f"2026-12-14 10:00:06,800 INFO seed.{kind}.{n}: {line}"
    for kind, seeds in (
        ("contact", [(c[0], c[1]) for c in CONTACT_SEEDS]),
        ("secret", [(c[0], c[1]) for c in SECRET_SEEDS]),
        ("kept", KEPT_LINES),
    )
    for n, (_label, line) in enumerate(seeds)
]

LOG_FIXTURE = "\n".join(
    [
        f"2026-12-14 10:00:00,100 INFO [20261214_100000_abcd1234] gateway.run: Unauthorized user: {UUID} on signal",
        f"2026-12-14 10:00:01,200 WARNING gateway.notify: Sent restart notification to signal:{PHONE} ok",
        "2026-12-14 10:00:02,300 ERROR [20261214_100000_abcd1234] agent.loop: boom",
        "Traceback (most recent call last):",
        '  File "x.py", line 1, in <module>',
        "RuntimeError: boom",
        f"2026-12-14 10:00:03,400 DEBUG [20261214_100000_abcd1234] agent.loop: debug line user={UUID}",
        "2026-12-14 10:00:04,500 INFO agent.loop: db_password=hunter2hunter2 and mail susan.example@contoso.com",
        f"2026-12-14 10:00:05,600 INFO plugins.signal: Signal RPC error (send): Unregistered user {UUID}",
        f"2026-12-14 10:00:06,700 INFO agent.loop: trace_id={UUID} session=20261214_100000_abcd1234 max_tokens=4096",
        *SEED_LOG_LINES,
        "2026-12-14 10:00:07,800 INFO agent.loop: SENTINEL-LOG-DONE",
        "",
    ]
)

USAGE_TS_MS = 1797242400123
USAGE_ROW = {
    "ts_ms": USAGE_TS_MS,
    "session": "20261214_100000_abcd1234",
    "turn": "20261214_100000_abcd1234:aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee:0a1b2c3d",
    "platform": "signal",
    "model": "local-model",
    "provider": "custom",
    "api_duration": 1.5,
    "finish_reason": "stop",
    "input_tokens": 120,
    "output_tokens": 30,
    "cache_read_tokens": 0,
    "cache_write_tokens": 0,
    "reasoning_tokens": 0,
    "api_call_count": 1,
}
USAGE_FIXTURE = (
    json.dumps(USAGE_ROW, separators=(",", ":"))
    + "\n"
    + json.dumps({**USAGE_ROW, "model": "SENTINEL-USAGE-DONE"}, separators=(",", ":"))
    + "\n"
)
MARKERS = ["SENTINEL-LOG-DONE", "SENTINEL-USAGE-DONE"]


def _hermes(event: dict[str, object]) -> dict[str, object]:
    value = event.get("hermes")
    assert isinstance(value, dict), f"no hermes object in {event}"
    return value


@pytest.fixture(scope="module")
def l3_events(config: dict[str, Any]) -> list[dict[str, object]]:
    """Run the real Filebeat with the production processors on the two fixtures."""
    variant = fb.console_variant(config, config["filebeat.inputs"], config["processors"])
    return fb.run_filebeat(
        variant,
        {"agent.log": LOG_FIXTURE, "usage/usage.jsonl": USAGE_FIXTURE},
        markers=MARKERS,
    )


def _logs(events: list[dict[str, object]]) -> list[dict[str, object]]:
    return [_hermes(e) for e in events if _hermes(e)["kind"] == "log"]


def test_l3_the_real_filebeat_removes_contact_identifiers_and_secrets_and_keeps_ids(
    l3_events: list[dict[str, object]],
) -> None:
    """L3 (criterion 1): the output holds no seeded value and keeps the session and trace ids."""
    text = json.dumps(l3_events)

    for value in (UUID_PLAIN, PHONE, DIGITS, "hunter2hunter2", "susan.example@contoso.com"):
        assert value not in text, f"{value!r} reached the output"
    # The id of the trace line is kept; the UUID of the other lines (Unauthorized, RPC, DEBUG) is gone.
    logs = {h["message"]: h for h in _logs(l3_events)}
    assert any(f"trace_id={UUID}" in str(m) and "max_tokens=4096" in str(m) for m in logs)
    # The UUID stays on the trace line and on the kept lines of the seeds, and nowhere else.
    kept_messages = [m for m in logs if "seed.kept" in str(logs[m]["logger"])]
    with_uuid = [m for m in logs if UUID in str(m) and "seed.kept" not in str(logs[m]["logger"])]
    assert len(with_uuid) == 1 and "trace_id=" in str(with_uuid[0]), with_uuid
    assert len(kept_messages) == len(KEPT_LINES), "every kept line reaches the output"
    assert any("Unauthorized user: <account>" in str(m) for m in logs)
    assert any("signal:<phone>" in str(m) for m in logs)
    assert any("[REDACTED:credential_assignment]" in str(m) for m in logs)
    assert any("[REDACTED:email]" in str(m) for m in logs)
    assert any("Signal RPC error (send): Unregistered user <account>" in str(m) for m in logs)


def test_l3_every_seed_goes_through_the_real_pipeline(
    l3_events: list[dict[str, object]],
) -> None:
    """L3 (items B to G): each contact and secret seed loses its value, each kept line is unchanged."""
    by_seed: dict[str, str] = {}
    for event in l3_events:
        hermes = _hermes(event)
        if hermes["kind"] == "log" and str(hermes["logger"]).startswith("seed."):
            by_seed[str(hermes["logger"])] = str(hermes["message"])

    wrong: list[str] = []
    for kind, seeds in (("contact", CONTACT_SEEDS), ("secret", SECRET_SEEDS)):
        for n, (label, _line, gone) in enumerate(seeds):
            out = by_seed.get(f"seed.{kind}.{n}")
            if out is None:
                wrong.append(f"{label}: dropped by the guard")
            elif any(value in out for value in gone):
                wrong.append(f"{label}: {out!r}")
            elif kind == "secret" and "[REDACTED:" not in out:
                wrong.append(f"{label}: no marker in {out!r}")
    for n, (label, line) in enumerate(KEPT_LINES):
        if by_seed.get(f"seed.kept.{n}") != line:
            wrong.append(f"{label}: {by_seed.get(f'seed.kept.{n}')!r}")
    assert wrong == [], "\n".join(wrong)


def test_l3_only_info_and_above_leave_and_a_traceback_is_one_event(
    l3_events: list[dict[str, object]],
) -> None:
    """L3: the DEBUG line is dropped; the traceback joins its ERROR event; the time is the line time."""
    logs = _logs(l3_events)
    levels = [h["level"] for h in logs]

    assert "DEBUG" not in levels
    assert levels[:3] == ["INFO", "WARNING", "ERROR"]
    assert set(levels[3:]) == {"INFO"}, "every other line is INFO"
    error = next(h for h in logs if h["level"] == "ERROR")
    assert "Traceback (most recent call last):" in str(error["message"])
    assert "RuntimeError: boom" in str(error["message"])
    first = next(e for e in l3_events if _hermes(e).get("level") == "INFO")
    assert str(first["@timestamp"]).startswith("2026-12-14T10:00:00.100")
    assert _hermes(first)["session"] == "20261214_100000_abcd1234"


def test_l3_no_filebeat_field_reaches_the_output(l3_events: list[dict[str, object]]) -> None:
    """L3: only `@timestamp`, `@metadata` and `hermes.*` are left (no agent, host, log, input, error)."""
    for event in l3_events:
        extra = set(event) - {"@timestamp", "@metadata", "hermes"}
        assert not extra, f"unexpected fields {sorted(extra)}"
        assert set(_hermes(event)) <= {
            "kind", "level", "session", "logger", "message", "ts_ms", "turn", "platform", "model",
            "provider", "api_duration", "finish_reason", "input_tokens", "output_tokens",
            "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "api_call_count",
            "aux_task",
        }  # fmt: skip


def test_l3_a_usage_row_of_100_bytes_is_read_and_keeps_its_ids(
    l3_events: list[dict[str, object]],
) -> None:
    """L3 (design M21): the row is read with the 64-byte fingerprint, the ids are kept, time is exact."""
    rows = [_hermes(e) for e in l3_events if _hermes(e)["kind"] == "usage"]
    row = next(r for r in rows if r["model"] == "local-model")
    event = next(e for e in l3_events if _hermes(e).get("model") == "local-model")

    assert row["turn"] == USAGE_ROW["turn"], "the turn id is kept"
    assert row["session"] == USAGE_ROW["session"]
    assert row["input_tokens"] == 120
    assert row["ts_ms"] == USAGE_TS_MS
    expected = datetime.fromtimestamp(USAGE_TS_MS / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
    assert str(event["@timestamp"]).startswith(expected[:23])


def test_l3_control_the_raw_config_without_the_filter_lets_every_seed_through(
    config: dict[str, Any],
) -> None:
    """L3 control: the same fixture with no processors holds the seeded values (the instrument can fail)."""
    variant = fb.console_variant(config, config["filebeat.inputs"], [])
    events = fb.run_filebeat(
        variant, {"agent.log": LOG_FIXTURE, "usage/usage.jsonl": USAGE_FIXTURE}, markers=MARKERS
    )
    text = json.dumps(events)

    for value in (UUID, PHONE, "hunter2hunter2", "susan.example@contoso.com"):
        assert value in text


def test_l3_seeded_negative_the_guard_alone_drops_every_contact_seed(
    config: dict[str, Any],
) -> None:
    """L3 negative: with only the guard (no `replace`, no script), no seeded line reaches the output."""
    guard_only = [p for p in config["processors"] if "drop_event" in p][:2]
    lines = [
        f"2026-12-14 10:00:00,100 INFO t.x: {line}" for _, line, _ in CONTACT_SEEDS + SECRET_SEEDS
    ]
    lines.append("2026-12-14 10:00:09,000 INFO t.x: SENTINEL-LOG-DONE")
    variant = fb.console_variant(config, [config["filebeat.inputs"][0]], guard_only)
    events = fb.run_filebeat(
        variant, {"agent.log": "\n".join(lines) + "\n"}, markers=["SENTINEL-LOG-DONE"]
    )

    kept = [str(e["message"]) for e in events if "SENTINEL" not in str(e["message"])]
    assert kept == [], f"the guard let these through: {kept}"


THROWING_SCRIPT = """
function process(event) {
  var m = event.Get("message");
  if (m.indexOf("THROWME") >= 0) { throw new Error("boom"); }
  if (m.indexOf("SPINME") >= 0) { while (true) {} }
}
"""


def test_l3_a_script_that_throws_or_times_out_does_not_leak_the_line(
    config: dict[str, Any],
) -> None:
    """L3 (design M20): a processor failure passes the original line in Filebeat; the guard drops it."""
    lines = [
        f"2026-12-14 10:00:00,100 INFO t.x: THROWME user={UUID}",
        f"2026-12-14 10:00:01,100 INFO t.x: SPINME plain text {PHONE}",
        "2026-12-14 10:00:02,100 INFO t.x: ordinary line",
        "2026-12-14 10:00:03,100 INFO t.x: SENTINEL-LOG-DONE",
    ]
    # Keep only the script and the two guards: the `replace` rules would hide the failure.
    chain = [p for p in config["processors"] if "script" in p or "drop_event" in p][:3]
    variant = fb.console_variant(config, [config["filebeat.inputs"][0]], chain)
    events = fb.run_filebeat(
        variant,
        {"agent.log": "\n".join(lines) + "\n"},
        markers=["SENTINEL-LOG-DONE"],
        redact_script=THROWING_SCRIPT,
    )

    text = json.dumps(events)
    assert "THROWME" not in text and "SPINME" not in text
    assert "ordinary line" in text
