"""FRE-1854 — parity of the Filebeat filter with `src/personal_agent/telemetry/redaction.py`.

The owner's rule: Hermes data gets the same treatment as Seshat data. Filebeat cannot import Python,
so `config/filebeat/hermes-redact.js` is a port of the detectors. Two tests keep it honest:

- P1 (no Docker): the detector names of `redaction._DETECTORS` and of the table in the script are
  the same, in the same order. **It fails when `redaction.py` gains a detector that the Filebeat
  list lacks.** A second test needs a seeded sample for every detector name and requires the
  guard of the config to catch it when the script has not run.
- P2 (real Filebeat 8.19.0): a corpus goes through `redact_text` and through the pipeline of the
  config in the real Filebeat (script, contact rules, guard, in the order of the config). The output
  must be `redact_text` followed by the contact rules. The corpus is the cases of the Seshat
  redaction tests (one source, imported from their files), the shapes of unlucky text of FRE-1419 and
  FRE-1799, the secrets that a contact rule in front of the script would hide, and long runs of PEM
  header words (a time limit: the script has a timeout of 200 ms).

Every secret-shaped value is synthetic. The halves are assembled at import time so that no committed
line holds a contiguous credential-shaped literal (see `tests/test_telemetry/test_redaction.py`).
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from personal_agent.config.config_guard import repo_root
from personal_agent.telemetry.redaction import (
    _DETECTORS,
    _NOT_A_SECRET_SUFFIX,
    _SUFFIX_RUN,
    redact_text,
)
from tests.scripts import filebeat_hermes_harness as fb


def _shaped(prefix: str, body: str) -> str:
    return prefix + body


AWS_KEY = _shaped("AKIA", "EXAMPLEEXAMPLE00")
JWT = _shaped("eyJ", "0FAKEHEADER0.eyJ0FAKEPAYLOAD0.0FAKESIGNATURE0")
GITHUB_PAT = _shaped("ghp_", "0000EXAMPLE0000EXAMPLE0000EXAMPLE000")
SLACK_TOKEN = _shaped("xoxb-", "0000000000-EXAMPLEEXAMPLE")
API_KEY = _shaped("sk-", "proj0000example0000example000")

# One sample for each detector of redaction.py. The key is the detector name.
DETECTOR_SAMPLES: dict[str, str] = {
    "private_key": (
        "key -----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAxYZMIIEowIBAAKCAQEAxYZ\n"
        "-----END RSA PRIVATE KEY----- end"
    ),
    "aws_access_key": f"aws configure set aws_access_key_id {AWS_KEY}",
    "jwt": f"saw {JWT} in the header",
    "github_pat": f"token {GITHUB_PAT} used",
    "slack_token": f"curl -H 'token: {SLACK_TOKEN}'",
    "api_key": f"client = OpenAI(api_key='{API_KEY}')",
    "connection_string": "psql postgresql://agent:s3cr3tP4ssw0rd@postgres:5432/personal_agent",
    "credential_flag": "neo4j-admin --password Sup3rS3cretValue dump",
    "credential_assignment": "PGPASSWORD=hunter2hunter2 psql -h postgres",
    "bearer_token": "Authorization: Bearer Zq8rT5vX2mK9pL4wN7",
    "basic_auth": "Authorization: Basic dXNlcjpwYXNzd29yZDEyMzQ1Njc4",
    "credential_pair": '{"password": "Zq8rT5vX2mK9pL4wN7"}',
    "email": "Draft a reply to susan.example@contoso.com about it",
}

# FRE-1855: a key with suffix words. The guard must catch each sample without the script, as it
# does for the samples above. The key of a sample is the detector it belongs to.
SUFFIXED_SAMPLES: dict[str, str] = {
    "credential_assignment": "DB_PASSWORD_FOR_THE_REPLICA_OF_PROD=hunter2hunter2",
    "credential_pair": '{"api_key_for_prod": "Zq8rT5vX2mK9pL4wN7"}',
    "credential_pair (token)": '{"token_for_prod": "Zq8rT5vX2mK9pL4wN7"}',
    # FRE-2047: a key with `pk_` and an underscore. Invented value, assembled here.
    "api_key (pk_)": "client key " + _shaped("pk_", "0EXAMPLE0example0EXAMPLE0example0"),
}


def _js_detector_names() -> list[str]:
    text = (repo_root() / fb.REDACT_SCRIPT).read_text(encoding="utf-8")
    block = re.search(r"var DETECTORS = \[(.*?)\n\];", text, flags=re.DOTALL)
    assert block is not None, "hermes-redact.js has no DETECTORS table"
    return re.findall(r'^\s*\["([a-z_]+)",', block.group(1), flags=re.MULTILINE)


def test_p1_the_detector_names_equal_the_names_of_redaction_py() -> None:
    """P1: same names, same order. A new detector in redaction.py fails this test."""
    python_names = [name for name, _pattern, _replacer in _DETECTORS]

    assert _js_detector_names() == python_names


def _js_source() -> str:
    return (repo_root() / fb.REDACT_SCRIPT).read_text(encoding="utf-8")


def test_p1_the_skip_words_of_a_credential_key_equal_those_of_redaction_py() -> None:
    """P1 (FRE-1855): the list of last words that keep a credential key is one list in two files.

    The guard of `filebeat-hermes.yml` is generated from the list of the script, so a third copy
    cannot drift either (`test_l1_the_guard_patterns_are_the_output_of_the_generator`).
    """
    block = re.search(r"var NOT_A_SECRET_SUFFIX = \[(.*?)\];", _js_source(), flags=re.DOTALL)
    assert block is not None, "hermes-redact.js has no NOT_A_SECRET_SUFFIX"
    js_words = re.findall(r'"([^"]+)"', block.group(1))

    assert len(js_words) == len(set(js_words)), "a word stands twice in the list of the script"
    assert set(js_words) == set(_NOT_A_SECRET_SUFFIX)


def test_p1_the_suffix_run_is_built_the_same_way_in_both_files() -> None:
    """P1 (FRE-1855): separator, word characters and limit of the suffix run are the same text.

    Python reads the words possessively (`++`) and JS cannot (`+`): the two texts are equal when
    that marker is removed. The check of the last word has the same input in both files: the run,
    split at `_` and `-`, in lower case. The shared samples of `POSITIVE_CASES` and
    `NEGATIVE_CASES` run through both engines in the P2 test, positives and negatives.
    """
    source = _js_source()
    match = re.search(r'var SUFFIX_RUN = "(.*?)";', source)
    assert match is not None, "hermes-redact.js has no SUFFIX_RUN"

    assert match.group(1) == _SUFFIX_RUN.replace("++", "+")
    assert "{0,16}" in match.group(1)
    assert "suffix.split(/[_-]/)" in source and ".toLowerCase()" in source, (
        "the last-word check of the script changed: read the Python side"
    )


def test_p1_every_detector_has_a_sample_and_a_guard_pattern() -> None:
    """P1: a new detector needs a sample here. The guard must catch the sample without the script."""
    python_names = [name for name, _pattern, _replacer in _DETECTORS]
    assert sorted(DETECTOR_SAMPLES) == sorted(python_names), "add a sample for the new detector"
    config = fb.load_config()

    for name, sample in {**DETECTOR_SAMPLES, **SUFFIXED_SAMPLES}.items():
        assert redact_text(sample) != sample, f"{name}: the sample is not a hit of redaction.py"
        scrubbed = fb.scrub(sample, "log", config)
        assert fb.guard_hits(scrubbed, "log", config), f"{name}: the guard misses the sample"


def test_p1_the_guard_alone_drops_every_detector_sample_in_the_real_filebeat() -> None:
    """P1 in the real Filebeat: with no script, every sample is dropped by the guard (seeded negative)."""
    config = fb.load_config()
    guard_only = [p for p in config["processors"] if "drop_event" in p][:2]
    lines = []
    for name, sample in {**DETECTOR_SAMPLES, **SUFFIXED_SAMPLES}.items():
        # One event for each sample: the sample may hold newlines, and the multiline parser joins them.
        lines.append(f"2026-12-14 10:00:00,100 INFO t.x: {name} {sample}")
    lines.append("2026-12-14 10:00:09,000 INFO t.x: SENTINEL-LOG-DONE")
    variant = fb.console_variant(config, [config["filebeat.inputs"][0]], guard_only)

    events = fb.run_filebeat(
        variant, {"agent.log": "\n".join(lines) + "\n"}, markers=["SENTINEL-LOG-DONE"]
    )

    leaked = [str(e["message"])[:80] for e in events if "SENTINEL" not in str(e["message"])]
    assert leaked == [], f"the guard let these through: {leaked}"


def _load(name: str) -> ModuleType:
    path = Path(repo_root()) / "tests" / "test_telemetry" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_fre1854_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


EXTRA_CASES = [
    "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAAB\n"
    "AAAAMwAAAAtzc2gtZWQyNTUxOQAAACDsecretkeymaterialhere\n-----END OPENSSH PRIVATE KEY-----",
    "password=hunter2xyz tail",
    'PASSWORD: "correct-horse" tail',
    'password=os.environ.get("X") tail',
    "db_password=abc12345 and token=abcdef1234567890abcd end",
    "run --password hunter2xyz --api-key=abcd1234efgh now",
    "Authorization: Basic dXNlcjpwYXNzd29yZDEyMzQ1Njc4@example.com tail",
    '{"password": "super-secret-1", "token": "abcdef1234567890xyz", "max_token": 4096}',
    "secret = \"correct horse 42\" and password='p4ss w0rd'",
    "token_count=12345 and api_key_name=foo and max_tokens=4096",
    "nothing secret here, 1234 tokens in 87 ms",
]

# Cases that the guard drops although the script keeps them. The script reads left to right and a
# safe value swallows what stands in it: in `PGPASSWORD=${X_PASSWORD:-postgres}` the value
# `${X_PASSWORD:-postgres` is safe (it starts with `$`), and the second keyword is part of it. A
# `regexp` condition has no such position, so it sees `PASSWORD:-postgres` and drops the event. The
# guard fails closed here. The first 30 characters of each case:
KNOWN_GUARD_DROPS = ["PGPASSWORD=${POSTGRES_PASSWORD"]

# Secrets that a contact rule would hide from the script if it ran first (review item B). The
# pipeline must give `redact_text` of each line, with no change by a contact rule.
BOT_TOKEN = "1234567890" + ":" + "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
# The seed of the review, as written there: `PASSWORD` is followed by `_FOR_MIGRATIONS`. Before
# FRE-1855 no detector read it, and the pipeline kept the value. Now the detector reads the suffix,
# and the test below requires that the pipeline removes the value. The corpus keeps the case so that
# a change of the detector shows here.
REVIEW_SEED_SUFFIX = "AGENT_DATABASE_ADMIN_PASSWORD_FOR_MIGRATIONS=hunter2hunter2"
ORDER_CASES = [
    "AGENT_DATABASE_ADMIN_ROLE_FOR_THE_MIGRATIONS_PASSWORD=hunter2hunter2",
    f"token={BOT_TOKEN}",
    f'{{"token": "{BOT_TOKEN}"}}',
    "api_key=123456789-abcdefghijklmnop",
    "api_key=None and token=true",
]

# Long runs of PEM header words (review item A). A regular expression with a loop in a loop takes
# exponential time on them (CodeQL js/redos). The script reads them in linear time.
BEGIN = "-----BEGIN RSA PRIVATE KEY-----"
DEK_RUN_CASES = [
    BEGIN + "DEK-Info:" * 5_000,
    BEGIN + "\n" + "DEK-Info: AES-128-CBC,0123456789ABCDEF\n" * 800,
    BEGIN + "\n" + "Proc-Type:4,ENCRYPTED\n" * 600 + "DEK-Info:" * 100,
    BEGIN + "DEK-Info:" * 4_000 + "A" * 40,
    BEGIN + "DEK-Info:A" * 4_000,
    BEGIN + "Proc-Type:DEK-Info:" * 2_500 + "=",
]


def _corpus() -> list[str]:
    seshat = _load("test_redaction")
    records = _load("test_redaction_records")
    cases: list[str] = []
    cases += [raw for _detector, raw, _secret in seshat.POSITIVE_CASES]
    cases += [raw for _label, raw in seshat.NEGATIVE_CASES]
    cases += [raw for _kind, raw in records.HITS]
    cases += [raw for _label, raw in records.NEIGHBOURS]
    cases += EXTRA_CASES
    cases += ORDER_CASES
    cases.append(REVIEW_SEED_SUFFIX)
    cases += DEK_RUN_CASES
    cases += list(DETECTOR_SAMPLES.values())
    # The unlucky shapes of FRE-1419 and FRE-1799, at a size that the shipper meets in a long traceback.
    cases += [make(20_000) for _shape, make in sorted(records.UNLUCKY.items())]
    # FRE-1800: the forms of the second review round (an address with no user name, a cut quote, a
    # safe value before a key) and their unlucky shapes. The script must give the same text.
    forms = _load("test_fre1800_redaction_forms")
    cases += forms.PARITY_CASES
    cases += [make(20_000) for _shape, make in sorted(forms.PARITY_SHAPES.items())]
    return cases


def _pipeline_processors(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The processors that stand before the parse: script, contact rules and guards, in order."""
    chain: list[dict[str, Any]] = []
    for processor in config["processors"]:
        if "dissect" in processor:
            break
        chain.append(processor)
    assert [next(iter(p)) for p in chain] == [
        "script",
        "replace",
        "replace",
        "drop_event",
        "drop_event",
    ]
    return chain


def test_p2_the_real_filebeat_gives_the_output_of_redact_text_on_the_seshat_corpus() -> None:
    """P2: for every case, the message after the pipeline is `redact_text(case)` and the contact rules.

    The production processors run as they are, in the order of the config: the script (its `timeout`
    of 200 ms included), the contact `replace` rules, and the two guards. A case that the script
    cannot finish in time, or that leaves a shape for the guard, is dropped, and the test fails.
    The expected text is built in Python in the same order (`fb.pipeline`).
    """
    config = fb.load_config()
    chain = _pipeline_processors(config)
    cases = _corpus()
    lines = [json.dumps({"message": case, "n": i}) for i, case in enumerate(cases)]
    lines.append(json.dumps({"message": "SENTINEL-CORPUS-DONE", "n": -1}))
    inputs = [
        {
            "type": "filestream",
            "id": "corpus",
            "paths": ["/var/log/hermes/corpus.ndjson"],
            "fields": {"kind": "log"},
            "parsers": [
                {"ndjson": {"target": "", "message_key": "message", "overwrite_keys": True}}
            ],
        }
    ]
    drop = {
        "drop_fields": {"fields": ["agent", "ecs", "host", "input", "log"], "ignore_missing": True}
    }
    variant = fb.console_variant(config, inputs, [*chain, drop])

    events = fb.run_filebeat(
        variant,
        {"corpus.ndjson": "\n".join(lines) + "\n"},
        markers=["SENTINEL-CORPUS-DONE"],
        timeout=170,
    )

    by_n = {int(str(e["n"])): e for e in events if "n" in e}
    wrong: list[str] = []
    guard_drops: list[str] = []
    for i, case in enumerate(cases):
        event = by_n.get(i)
        expected = fb.pipeline(case, "log", config)
        if fb.guard_hits(expected, "log", config):
            # A shape of the guard stands in the text that the script kept (see KNOWN_GUARD_DROPS).
            guard_drops.append(case)
            if event is not None:
                wrong.append(f"case {i}: the guard should drop {case[:50]!r}")
        elif event is None or "error" in event:
            wrong.append(
                f"case {i}: no clean event for {case[:50]!r} ({event and event.get('error')})"
            )
        elif event["message"] != expected:
            wrong.append(f"case {i}: {case[:50]!r} differs from the pipeline in Python")
    assert wrong == [], "\n".join(wrong[:10])
    assert [c[:30] for c in guard_drops] == KNOWN_GUARD_DROPS, "a new case is dropped by the guard"
    assert len(cases) > 100, "the corpus must be the Seshat cases and the unlucky shapes"

    # The secret is gone and the marker of the script stands in its place (item B). A contact rule
    # may still change the key name (the 43-character rule cuts a long one): that is not a leak.
    secrets = ["hunter2hunter2", BOT_TOKEN, "AAHdqTcv", "abcdefghijklmnop", "123456789"]
    for case in ORDER_CASES[:4]:
        result = str(by_n[cases.index(case)]["message"])
        assert "[REDACTED:" in result, f"{case!r}: {result!r}"
        assert not [v for v in secrets if v in result], f"{case!r}: {result!r}"
    # FRE-1855: the suffix case of the review is redacted in the real Filebeat, not only in Python.
    seed = str(by_n[cases.index(REVIEW_SEED_SUFFIX)]["message"])
    assert "hunter2hunter2" not in seed and "[REDACTED:credential_assignment]" in seed, seed
    safe_case = ORDER_CASES[4]
    assert by_n[cases.index(safe_case)]["message"] == redact_text(safe_case) == safe_case


def test_p2_the_corpus_has_a_hit_for_every_detector() -> None:
    """P2 control: every detector fires at least once on the corpus (a corpus with no hit proves nothing)."""
    fired: set[str] = set()
    for case in _corpus():
        for marker in re.findall(r"\[REDACTED:([a-z_]+)\]", redact_text(case)):
            fired.add(marker)

    assert {name for name, _p, _r in _DETECTORS} <= fired


@pytest.mark.parametrize(
    "line",
    [
        "Signal RPC error (send): Unregistered user 123e4567-e89b-42d3-a456-426614174000 x",
        "Signal RPC send failed: no such contact 123e4567e89b42d3a456426614174000",
    ],
)
def test_the_two_rpc_error_templates_lose_their_uuids_in_the_real_filebeat(line: str) -> None:
    """Design O8: a bare UUID inside the two signal-cli RPC error templates is removed, nowhere else."""
    config = fb.load_config()
    script = next(p for p in config["processors"] if "script" in p)
    other = "Loaded profile 123e4567-e89b-42d3-a456-426614174000 from cache"
    lines = [json.dumps({"message": m, "n": i}) for i, m in enumerate([line, other])]
    lines.append(json.dumps({"message": "SENTINEL-RPC-DONE", "n": -1}))
    inputs = [
        {
            "type": "filestream",
            "id": "rpc",
            "paths": ["/var/log/hermes/rpc.ndjson"],
            "parsers": [
                {"ndjson": {"target": "", "message_key": "message", "overwrite_keys": True}}
            ],
        }
    ]
    variant = fb.console_variant(config, inputs, [script])

    events = fb.run_filebeat(
        variant, {"rpc.ndjson": "\n".join(lines) + "\n"}, markers=["SENTINEL-RPC-DONE"]
    )

    by_n = {int(str(e["n"])): str(e["message"]) for e in events if "n" in e}
    assert "123e4567" not in by_n[0] and "<account>" in by_n[0]
    assert by_n[1] == other, "outside the templates the UUID stays"
