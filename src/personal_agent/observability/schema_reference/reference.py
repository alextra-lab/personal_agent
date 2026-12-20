"""The schema reference: its model, its YAML file and the scan that guards the file (FRE-1897).

The file holds names, types and closed-set values only. :func:`personal_data_findings` scans a
reference for anything that looks like personal data. The generator refuses to write a file that
fails the scan, and a test runs the same scan on the committed file.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, field_validator

from personal_agent.observability.schema_reference import policy

#: The committed reference. It sits in ``config/`` because the gateway image copies ``config/``.
#: A subfolder keeps it out of the ``config/*.yaml`` role-header check: a log field may be named
#: ``entity_extraction_role``.
REFERENCE_PATH: Path = (
    Path(__file__).resolve().parents[4]
    / "config"
    / "schema_reference"
    / "telemetry_schema_reference.yaml"
)

SourceKind = Literal["elasticsearch", "postgres", "neo4j", "tempo"]


class FieldSpec(BaseModel):
    """One field of one source.

    Attributes:
        type: The type. Elasticsearch: the mapping type. When indices disagree, the types joined
            with ``|`` (a type clash). Postgres: the column type. Neo4j: the property types.
            Tempo: the value type.
        values: The closed set of values in the window, sorted. ``None`` when the field is not a
            closed-set field, or when it has too many values.
        values_omitted: Set when the field is on the allow-list but lists no values: ``over_cap``
            (more distinct values than its cap) or ``unreadable`` (the reader has no privilege).
        values_dropped: How many values the personal-data screen left out.
    """

    model_config = ConfigDict(frozen=True)

    type: str
    values: tuple[str, ...] | None = None
    values_omitted: Literal["over_cap", "unreadable"] | None = None
    values_dropped: int = 0


class SourceSpec(BaseModel):
    """One source: an index family, a table, a label, a relationship type or the Tempo spans.

    Attributes:
        kind: The kind of store.
        fields: Field name to its spec.
        fields_dropped: How many field names the personal-data screen left out.
    """

    model_config = ConfigDict(frozen=True)

    kind: SourceKind
    fields: Mapping[str, FieldSpec] = Field(default_factory=dict)
    fields_dropped: int = 0

    @field_validator("fields", mode="before")
    @classmethod
    def _expand_short_form(cls, value: object) -> object:
        """Read ``name: type`` as ``name: {type: type}``: the file writes a bare type that way."""
        if isinstance(value, dict):
            return {k: {"type": v} if isinstance(v, str) else v for k, v in value.items()}
        return value


class SchemaReference(BaseModel):
    """The whole reference.

    Attributes:
        version: The format version of the file.
        window_days: The window of the closed-set values.
        max_closed_set: The default cap on the values of one field.
        event_names_in_code: The event-name constants of ``telemetry/events.py``.
        sources: Source id to its spec.
    """

    model_config = ConfigDict(frozen=True)

    version: int = 1
    window_days: int = policy.WINDOW_DAYS
    max_closed_set: int = policy.MAX_CLOSED_SET
    event_names_in_code: tuple[str, ...] = ()
    sources: Mapping[str, SourceSpec] = Field(default_factory=dict)


def _header() -> str:
    lines = [
        "Telemetry schema reference. GENERATED: do not edit by hand.",
        "Regenerate: uv run python -m scripts.monitors.generate_schema_reference",
        "A scheduled check compares this file with the live schema (FRE-1897).",
        "",
        "It holds names, types and closed-set values only. No owner content.",
        "",
        "Closed-set rule. A field lists its values only when all four hold:",
        "  1. The field is on the allow-list of its source (policy.CLOSED_SET_FIELDS).",
        "     Low cardinality alone never admits a field: personal fields have few values.",
        f"  2. The field has at most {policy.MAX_CLOSED_SET} distinct values in the window"
        f" (event_type: {policy.VALUE_CAPS['event_type']}).",
        "     Over the cap the field keeps its name and type, and says values_omitted: over_cap.",
        f"  3. The value is an identifier: at most {policy.MAX_VALUE_CHARS} characters, no spaces.",
        "  4. The value does not look like personal data (e-mail, path, coordinates, IP address,",
        "     host name, URL, UUID). Such a value is left out and counted in values_dropped.",
        "",
        f"Window of the values: the last {policy.WINDOW_DAYS} days for agent-logs and agent-topology;",
        "all documents for the other index families (ILM bounds them).",
        "Postgres and Neo4j values: all rows.",
        f"Tempo: the last {policy.TEMPO_WINDOW_DAYS} days (its retention is 14). The check reports new Tempo names",
        "and values only: the window moves, so a name that Tempo no longer returns proves nothing.",
        "A type with '|' (for example boolean|long) is a type clash: indices disagree.",
    ]
    return "".join(f"# {line}".rstrip() + "\n" for line in lines)


def to_plain(reference: SchemaReference) -> dict[str, object]:
    """Turn a reference into plain data without empty keys, for the YAML file.

    Args:
        reference: The reference.

    Returns:
        A dict of dicts, lists and scalars.
    """
    sources: dict[str, object] = {}
    for source_id in sorted(reference.sources):
        source = reference.sources[source_id]
        fields: dict[str, object] = {}
        for name in sorted(source.fields):
            spec = source.fields[name]
            if spec.values is None and not spec.values_omitted and not spec.values_dropped:
                fields[name] = spec.type  # the short form: a bare type
                continue
            entry: dict[str, object] = {"type": spec.type}
            if spec.values is not None:
                entry["values"] = list(spec.values)
            if spec.values_omitted:
                entry["values_omitted"] = spec.values_omitted
            if spec.values_dropped:
                entry["values_dropped"] = spec.values_dropped
            fields[name] = entry
        item: dict[str, object] = {"kind": source.kind, "fields": fields}
        if source.fields_dropped:
            item["fields_dropped"] = source.fields_dropped
        sources[source_id] = item
    return {
        "version": reference.version,
        "window_days": reference.window_days,
        "max_closed_set": reference.max_closed_set,
        "event_names_in_code": list(reference.event_names_in_code),
        "sources": sources,
    }


def dump_yaml(reference: SchemaReference) -> str:
    """Render a reference as the text of the committed file, header included.

    Args:
        reference: The reference.

    Returns:
        The file text. It is stable: the same reference gives the same text.
    """
    body: str = yaml.safe_dump(to_plain(reference), sort_keys=False, width=100, allow_unicode=True)
    return _header() + body


def load_reference(path: Path = REFERENCE_PATH) -> SchemaReference:
    """Read a reference file.

    Args:
        path: The file. Defaults to the committed reference.

    Returns:
        The reference.

    Raises:
        FileNotFoundError: The file does not exist.
        pydantic.ValidationError: The file does not hold a reference.
    """
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return SchemaReference.model_validate(data)


def personal_data_findings(reference: SchemaReference) -> list[str]:
    """List every name and value of a reference that looks like personal data.

    Args:
        reference: The reference to scan.

    Returns:
        One line per finding, ``<source>: <what> (<kind>)``. The line holds the kind of match and
        the source id, never the matching text. An empty list means the reference is clean.
    """
    findings: list[str] = []
    for source_id, source in reference.sources.items():
        if (source_kind := policy.name_rejection(source_id.rsplit("/", 1)[-1])) is not None:
            findings.append(f"{source_id}: source name ({source_kind})")
        for name, spec in source.fields.items():
            if (kind := policy.name_rejection(name)) is not None:
                findings.append(f"{source_id}: field name {name!r} ({kind})")
            if spec.values is None:
                continue
            if len(spec.values) > policy.value_cap(name.rsplit(".", 1)[-1]):
                findings.append(f"{source_id}: field {name!r} lists more values than its cap")
            findings.extend(
                f"{source_id}: field {name!r} lists a value that looks like personal data ({kind})"
                for value in spec.values
                if (kind := policy.value_rejection(value)) is not None
            )
    findings.extend(
        f"event_names_in_code: a name looks like personal data ({kind})"
        for value in reference.event_names_in_code
        if (kind := policy.value_rejection(value)) is not None
    )
    return findings
