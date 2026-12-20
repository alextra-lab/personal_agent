"""The closed-set rule and the personal-data screen of the schema reference (FRE-1897, AC 2)."""

from __future__ import annotations

import pytest

from personal_agent.observability.schema_reference import policy
from personal_agent.observability.schema_reference.reference import (
    REFERENCE_PATH,
    FieldSpec,
    SchemaReference,
    SourceSpec,
    load_reference,
    personal_data_findings,
)

# Path fragments are joined at run time: the repository forbids a literal home path in a file.
_HOME = "/" + "home" + "/someone"
_MAC_HOME = "/" + "Users" + "/someone"

# Seeded negatives: each of these must never reach the reference as a value.
_PERSONAL_VALUES = {
    "email": "someone@example.org",
    "home_path_linux": f"{_HOME}/notes.txt",
    "home_path_mac": f"{_MAC_HOME}/Documents",
    "home_path_tilde": "~/notes.txt",
    "coordinates": "48.85661, 2.35222",
    "coordinates_compact": "48.85661,2.35222",
    "ipv4": "192.168.10.20",
    "ipv6": "fe80::1",
    "host_name": "gateway.example.fr",
    "url": "https://example.org/path",
    "uuid": "e32685f8-e25f-4df7-87e4-5ce6d906ed70",
    "free_text": "the owner asked about the weather",
}

_IDENTIFIER_VALUES = (
    "tool_use",
    "system:joinability_probe",
    "unsloth/qwen4-35b-a3b",
    "gemini-2.5-flash",
    "gpt-6.1-sol",
    "approve_session",
    "200",
)


@pytest.mark.parametrize("value", _PERSONAL_VALUES.values(), ids=_PERSONAL_VALUES.keys())
def test_value_that_looks_like_personal_data_is_rejected(value: str) -> None:
    assert policy.value_rejection(value) is not None
    kept, dropped = policy.screen_values([value, "tool_use"])
    assert kept == ("tool_use",)
    assert dropped == 1


@pytest.mark.parametrize("value", _IDENTIFIER_VALUES)
def test_identifier_value_is_kept(value: str) -> None:
    assert policy.value_rejection(value) is None


@pytest.mark.parametrize(
    "name", ["someone@example.org", f"{_HOME}/x", "48.85661, 2.35222", "192.168.10.20"]
)
def test_field_name_that_looks_like_personal_data_is_rejected(name: str) -> None:
    assert policy.name_rejection(name) is not None


@pytest.mark.parametrize(
    "name", ["grounding.spans.outcome", "span.personal_agent.kind", "@timestamp"]
)
def test_dotted_field_name_is_allowed(name: str) -> None:
    assert policy.name_rejection(name) is None


@pytest.mark.parametrize("kind", _PERSONAL_VALUES.keys())
def test_reference_with_a_personal_value_fails_the_scan(kind: str) -> None:
    """AC 2: a closed-set value that looks like personal data fails the scan."""
    reference = SchemaReference(
        sources={
            "elasticsearch/agent-logs": SourceSpec(
                kind="elasticsearch",
                fields={
                    "event_type": FieldSpec(type="keyword", values=("ok", _PERSONAL_VALUES[kind]))
                },
            )
        }
    )
    findings = personal_data_findings(reference)
    assert len(findings) == 1
    # The finding names the source and the field, never the value.
    assert _PERSONAL_VALUES[kind] not in findings[0]


def test_reference_with_a_personal_event_name_fails_the_scan() -> None:
    reference = SchemaReference(event_names_in_code=("fine_event", f"{_HOME}/x"))
    assert len(personal_data_findings(reference)) == 1


def test_field_name_in_a_reference_fails_the_scan() -> None:
    reference = SchemaReference(
        sources={
            "postgres/t": SourceSpec(
                kind="postgres", fields={"someone@example.org": FieldSpec(type="text")}
            )
        }
    )
    assert len(personal_data_findings(reference)) == 1


def test_values_over_the_cap_fail_the_scan() -> None:
    values = tuple(f"v{n}" for n in range(policy.MAX_CLOSED_SET + 1))
    reference = SchemaReference(
        sources={
            "postgres/t": SourceSpec(
                kind="postgres", fields={"status": FieldSpec(type="text", values=values)}
            )
        }
    )
    assert len(personal_data_findings(reference)) == 1


def test_committed_reference_holds_no_personal_data() -> None:
    """AC 2, on the real file: the committed reference passes the scan."""
    assert personal_data_findings(load_reference(REFERENCE_PATH)) == []


def test_committed_reference_file_text_holds_no_personal_pattern() -> None:
    """The scan reads the parsed model. This reads the raw text, line by line, as a second look."""
    text = REFERENCE_PATH.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        for kind in ("email", "home_path", "coordinates", "ip_address", "url"):
            pattern = next(p for k, p in policy._PERSONAL_DATA if k == kind)
            assert not pattern.search(line), f"{kind} pattern in the committed reference"


def test_committed_reference_lists_no_field_off_the_allow_list() -> None:
    """A field lists values only when it is on the allow-list of its source."""
    reference = load_reference(REFERENCE_PATH)
    for source_id, source in reference.sources.items():
        allowed = policy.CLOSED_SET_FIELDS.get(source_id, frozenset())
        for name, spec in source.fields.items():
            if spec.values is not None or spec.values_omitted:
                assert name in allowed, f"{source_id}: {name} lists values but is not allow-listed"


def test_every_allow_listed_source_exists_in_the_committed_reference() -> None:
    reference = load_reference(REFERENCE_PATH)
    assert set(policy.CLOSED_SET_FIELDS) <= set(reference.sources)


def test_the_header_states_the_rule() -> None:
    text = REFERENCE_PATH.read_text(encoding="utf-8")
    assert "Closed-set rule" in text
    assert f"at most {policy.MAX_CLOSED_SET} distinct values" in text
    assert f"last {policy.WINDOW_DAYS} days" in text
