"""FRE-1854 — parity of the Filebeat filter with `src/personal_agent/telemetry/redaction.py`.

The owner's rule: Hermes data gets the same treatment as Seshat data. Filebeat cannot import Python,
so `config/filebeat/hermes-redact.js` is a port of the detectors. Two tests keep it honest:

- P1 (no Docker): the detector names of `redaction._DETECTORS` and of the table in the script are
  the same, in the same order. **It fails when `redaction.py` gains a detector that the Filebeat
  list lacks.** A second test needs a seeded sample for every detector name and requires the
  guard of the config to catch it when the script has not run.
- P2 (real Filebeat 8.19.0): a corpus goes through `redact_text` and through the script in the real
  Filebeat. The two outputs must be equal. The corpus is the cases of the Seshat redaction tests
  (one source, imported from their files) and the shapes of unlucky text of FRE-1419 and FRE-1799.

Every secret-shaped value is synthetic. The halves are assembled at import time so that no committed
line holds a contiguous credential-shaped literal (see `tests/test_telemetry/test_redaction.py`).
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType

import pytest

from personal_agent.config.config_guard import repo_root
from personal_agent.telemetry.redaction import _DETECTORS, redact_text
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


def _js_detector_names() -> list[str]:
    text = (repo_root() / fb.REDACT_SCRIPT).read_text(encoding="utf-8")
    block = re.search(r"var DETECTORS = \[(.*?)\n\];", text, flags=re.DOTALL)
    assert block is not None, "hermes-redact.js has no DETECTORS table"
    return re.findall(r'^\s*\["([a-z_]+)",', block.group(1), flags=re.MULTILINE)


def test_p1_the_detector_names_equal_the_names_of_redaction_py() -> None:
    """P1: same names, same order. A new detector in redaction.py fails this test."""
    python_names = [name for name, _pattern, _replacer in _DETECTORS]

    assert _js_detector_names() == python_names


def test_p1_every_detector_has_a_sample_and_a_guard_pattern() -> None:
    """P1: a new detector needs a sample here. The guard must catch the sample without the script."""
    python_names = [name for name, _pattern, _replacer in _DETECTORS]
    assert sorted(DETECTOR_SAMPLES) == sorted(python_names), "add a sample for the new detector"
    config = fb.load_config()

    for name, sample in DETECTOR_SAMPLES.items():
        assert redact_text(sample) != sample, f"{name}: the sample is not a hit of redaction.py"
        scrubbed = fb.scrub(sample, "log", config)
        assert fb.guard_hits(scrubbed, "log", config), f"{name}: the guard misses the sample"


def test_p1_the_guard_alone_drops_every_detector_sample_in_the_real_filebeat() -> None:
    """P1 in the real Filebeat: with no script, every sample is dropped by the guard (seeded negative)."""
    config = fb.load_config()
    guard_only = [p for p in config["processors"] if "drop_event" in p][:2]  # type: ignore[index]
    lines = []
    for name, sample in DETECTOR_SAMPLES.items():
        # One event for each sample: the sample may hold newlines, and the multiline parser joins them.
        lines.append(f"2026-12-14 10:00:00,100 INFO t.x: {name} {sample}")
    lines.append("2026-12-14 10:00:09,000 INFO t.x: SENTINEL-LOG-DONE")
    variant = fb.console_variant(config, [config["filebeat.inputs"][0]], guard_only)  # type: ignore[index]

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


def _corpus() -> list[str]:
    seshat = _load("test_redaction")
    records = _load("test_redaction_records")
    cases: list[str] = []
    cases += [raw for _detector, raw, _secret in seshat.POSITIVE_CASES]
    cases += [raw for _label, raw in seshat.NEGATIVE_CASES]
    cases += [raw for _kind, raw in records.HITS]
    cases += [raw for _label, raw in records.NEIGHBOURS]
    cases += EXTRA_CASES
    cases += list(DETECTOR_SAMPLES.values())
    # The unlucky shapes of FRE-1419 and FRE-1799, at a size that the shipper meets in a long traceback.
    cases += [make(20_000) for _shape, make in sorted(records.UNLUCKY.items())]
    return cases


def test_p2_the_real_filebeat_gives_the_output_of_redact_text_on_the_seshat_corpus() -> None:
    """P2: for every case, the message after the script equals `redact_text(case)`.

    The production script processor runs as it is (its `timeout` of 200 ms included): a case that
    the script cannot finish in time would be dropped by the guard, and the test would miss it.
    """
    config = fb.load_config()
    script = next(p for p in config["processors"] if "script" in p)  # type: ignore[index,attr-defined]
    cases = _corpus()
    lines = [json.dumps({"message": case, "n": i}) for i, case in enumerate(cases)]
    lines.append(json.dumps({"message": "SENTINEL-CORPUS-DONE", "n": -1}))
    inputs = [
        {
            "type": "filestream",
            "id": "corpus",
            "paths": ["/var/log/hermes/corpus.ndjson"],
            "parsers": [
                {"ndjson": {"target": "", "message_key": "message", "overwrite_keys": True}}
            ],
        }
    ]
    drop = {
        "drop_fields": {"fields": ["agent", "ecs", "host", "input", "log"], "ignore_missing": True}
    }
    variant = fb.console_variant(config, inputs, [script, drop])

    events = fb.run_filebeat(
        variant,
        {"corpus.ndjson": "\n".join(lines) + "\n"},
        markers=["SENTINEL-CORPUS-DONE"],
        timeout=170,
    )

    by_n = {int(e["n"]): e for e in events if "n" in e}  # type: ignore[call-overload]
    wrong: list[str] = []
    for i, case in enumerate(cases):
        event = by_n.get(i)
        if event is None or "error" in event:
            wrong.append(
                f"case {i}: no clean event for {case[:50]!r} ({event and event.get('error')})"
            )
        elif event["message"] != redact_text(case):
            wrong.append(f"case {i}: {case[:50]!r} differs from redact_text")
    assert wrong == [], "\n".join(wrong[:10])
    assert len(cases) > 100, "the corpus must be the Seshat cases and the unlucky shapes"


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
    script = next(p for p in config["processors"] if "script" in p)  # type: ignore[index,attr-defined]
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

    by_n = {int(e["n"]): str(e["message"]) for e in events if "n" in e}  # type: ignore[call-overload]
    assert "123e4567" not in by_n[0] and "<account>" in by_n[0]
    assert by_n[1] == other, "outside the templates the UUID stays"
