"""Compare the committed reference with the live schema (FRE-1897).

The check reports, per source: a field or value in the file that the live schema no longer holds,
a field or value that the live schema holds and the file lacks, and a changed type. It also lists
every field whose type differs between the indices of one family (a type clash), and the names of
the ``search_logs`` allow-list that no live mapping holds (the check of
``scripts/monitors/search_logs_field_drift``).

A same-index clash is invisible here: Elasticsearch rejects the second event's document, so the
mapping holds one type only. Only a clash between indices (two months) shows in the mappings.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping

from pydantic import BaseModel, ConfigDict

from personal_agent.observability.schema_reference.reference import (
    SchemaReference,
    SourceKind,
    SourceSpec,
)

#: Most names or values that one list of the report carries. The counts are always complete.
MAX_LISTED = 50

#: Kinds of store whose absence proves nothing. Tempo's tag search sees a short, moving window of
#: a store with 14 days of retention, so a name or value that it no longer returns may still exist.
#: The check reports only what appeared (add-only) for these kinds.
ADD_ONLY_KINDS: frozenset[str] = frozenset({"tempo"})


def _capped(items: Collection[str]) -> tuple[str, ...]:
    return tuple(sorted(items))[:MAX_LISTED]


class TypeChange(BaseModel):
    """A field whose type differs between the file and the live schema.

    Attributes:
        field: The field name.
        was: The type in the file.
        now: The live type.
    """

    model_config = ConfigDict(frozen=True)

    field: str
    was: str
    now: str


class ValueChange(BaseModel):
    """The values of one field that the file or the live schema alone holds.

    Attributes:
        field: The field name.
        values: The values, sorted and capped. The count is complete.
        count: How many values.
    """

    model_config = ConfigDict(frozen=True)

    field: str
    values: tuple[str, ...]
    count: int


class SourceDrift(BaseModel):
    """The difference of one source.

    Attributes:
        source: The source id.
        fields_missing: Fields in the file that the live schema lacks (capped).
        fields_missing_count: How many.
        fields_new: Fields in the live schema that the file lacks (capped).
        fields_new_count: How many.
        types_changed: Fields whose type changed (capped).
        types_changed_count: How many.
        values_missing: Values in the file that the live window lacks, per field.
        values_new: Values in the live window that the file lacks, per field.
    """

    model_config = ConfigDict(frozen=True)

    source: str
    fields_missing: tuple[str, ...] = ()
    fields_missing_count: int = 0
    fields_new: tuple[str, ...] = ()
    fields_new_count: int = 0
    types_changed: tuple[TypeChange, ...] = ()
    types_changed_count: int = 0
    values_missing: tuple[ValueChange, ...] = ()
    values_new: tuple[ValueChange, ...] = ()


class TypeClash(BaseModel):
    """One field with more than one type across the indices of a family.

    Attributes:
        source: The source id.
        field: The field name.
        types: The types, sorted.
    """

    model_config = ConfigDict(frozen=True)

    source: str
    field: str
    types: tuple[str, ...]


class AllowlistMissing(BaseModel):
    """Names of a ``search_logs`` allow-list that no live mapping of the family holds.

    Attributes:
        family: The index family.
        fields: The names, sorted.
    """

    model_config = ConfigDict(frozen=True)

    family: str
    fields: tuple[str, ...]


class SchemaDrift(BaseModel):
    """The whole difference between the file and the live schema.

    Attributes:
        sources_missing: Sources in the file that the live schema lacks.
        sources_new: Sources in the live schema that the file lacks.
        sources: The per-source differences, only for sources that differ.
        type_clashes: Every live field with more than one type in a family (capped).
        type_clash_count: How many such fields.
        allowlist_missing: Names of the ``search_logs`` allow-list that the live mapping lacks.
        drift_count: How many differences, not counting clashes.
        unavailable: The kinds of store that could not be read. Their sources are not compared.
    """

    model_config = ConfigDict(frozen=True)

    sources_missing: tuple[str, ...] = ()
    sources_new: tuple[str, ...] = ()
    sources: tuple[SourceDrift, ...] = ()
    type_clashes: tuple[TypeClash, ...] = ()
    type_clash_count: int = 0
    allowlist_missing: tuple[AllowlistMissing, ...] = ()
    drift_count: int = 0
    unavailable: tuple[SourceKind, ...] = ()


def _value_changes(
    committed: SourceSpec, live: SourceSpec
) -> tuple[tuple[ValueChange, ...], tuple[ValueChange, ...]]:
    add_only = live.kind in ADD_ONLY_KINDS
    gone: list[ValueChange] = []
    new: list[ValueChange] = []
    for name, spec in sorted(live.fields.items()):
        before = committed.fields.get(name)
        if before is None or spec.values is None:
            continue
        old_values = set(before.values or ())
        if before.values is None and before.values_omitted:
            continue
        added = set(spec.values) - old_values
        removed = old_values - set(spec.values)
        if added:
            new.append(ValueChange(field=name, values=_capped(added), count=len(added)))
        if removed and not add_only:
            gone.append(ValueChange(field=name, values=_capped(removed), count=len(removed)))
    return tuple(gone), tuple(new)


def _source_drift(source_id: str, committed: SourceSpec, live: SourceSpec) -> SourceDrift | None:
    missing = set() if live.kind in ADD_ONLY_KINDS else set(committed.fields) - set(live.fields)
    new = set(live.fields) - set(committed.fields)
    # An add-only source (Tempo) reads a sliding window, so a type there can change from one read
    # to the next (``int|keyword`` to ``keyword``, or to ``unknown``). Only names and values are
    # compared.
    changed = (
        []
        if live.kind in ADD_ONLY_KINDS
        else [
            TypeChange(field=name, was=committed.fields[name].type, now=spec.type)
            for name, spec in sorted(live.fields.items())
            if name in committed.fields and committed.fields[name].type != spec.type
        ]
    )
    values_missing, values_new = _value_changes(committed, live)
    if not (missing or new or changed or values_missing or values_new):
        return None
    return SourceDrift(
        source=source_id,
        fields_missing=_capped(missing),
        fields_missing_count=len(missing),
        fields_new=_capped(new),
        fields_new_count=len(new),
        types_changed=tuple(changed[:MAX_LISTED]),
        types_changed_count=len(changed),
        values_missing=values_missing,
        values_new=values_new,
    )


def compare(
    committed: SchemaReference,
    live: SchemaReference,
    *,
    unavailable: tuple[SourceKind, ...] = (),
    allowed_fields: Mapping[str, frozenset[str]] | None = None,
) -> SchemaDrift:
    """Compare the committed reference with the live one.

    Args:
        committed: The reference in the repository.
        live: The reference built from the live schema.
        unavailable: Kinds of store that could not be read. Their sources are skipped, never
            reported as gone.
        allowed_fields: The ``search_logs`` allow-list per index family, or ``None`` to skip it.

    Returns:
        The drift.
    """
    skipped = set(unavailable)
    old = {k: v for k, v in committed.sources.items() if v.kind not in skipped}
    new = {k: v for k, v in live.sources.items() if v.kind not in skipped}
    per_source = [
        drift
        for source_id in sorted(old.keys() & new.keys())
        if (drift := _source_drift(source_id, old[source_id], new[source_id])) is not None
    ]
    clashes = tuple(
        TypeClash(source=source_id, field=name, types=tuple(spec.type.split("|")))
        for source_id, source in sorted(new.items())
        if source.kind == "elasticsearch"
        for name, spec in sorted(source.fields.items())
        if "|" in spec.type
    )
    missing_names: list[AllowlistMissing] = []
    for family, names in sorted((allowed_fields or {}).items()):
        source = live.sources.get(f"elasticsearch/{family}")
        if source is None or "elasticsearch" in skipped:
            continue
        absent = sorted(names - set(source.fields))
        if absent:
            missing_names.append(AllowlistMissing(family=family, fields=tuple(absent)))
    sources_missing = tuple(
        sorted(k for k in old.keys() - new.keys() if old[k].kind not in ADD_ONLY_KINDS)
    )
    sources_new = tuple(sorted(new.keys() - old.keys()))
    drift_count = (
        len(sources_missing)
        + len(sources_new)
        + sum(
            d.fields_missing_count
            + d.fields_new_count
            + d.types_changed_count
            + sum(v.count for v in d.values_missing)
            + sum(v.count for v in d.values_new)
            for d in per_source
        )
        + sum(len(m.fields) for m in missing_names)
    )
    return SchemaDrift(
        sources_missing=sources_missing,
        sources_new=sources_new,
        sources=tuple(per_source),
        type_clashes=clashes[:200],
        type_clash_count=len(clashes),
        allowlist_missing=tuple(missing_names),
        drift_count=drift_count,
        unavailable=unavailable,
    )
