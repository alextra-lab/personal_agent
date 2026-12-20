"""The comparison of the committed reference with the live schema (FRE-1897, AC 3 and 4)."""

from __future__ import annotations

import pytest

from personal_agent.observability.schema_reference.drift import MAX_LISTED, compare
from personal_agent.observability.schema_reference.reference import (
    FieldSpec,
    SchemaReference,
    SourceSpec,
)


def _es(**fields: FieldSpec | str) -> SourceSpec:
    return SourceSpec(
        kind="elasticsearch",
        fields={k: FieldSpec(type=v) if isinstance(v, str) else v for k, v in fields.items()},
    )


def _ref(**sources: SourceSpec) -> SchemaReference:
    return SchemaReference(sources={f"elasticsearch/{k}": v for k, v in sources.items()})


def test_identical_references_have_no_drift() -> None:
    ref = _ref(**{"agent-logs": _es(level="keyword")})
    drift = compare(ref, ref)
    assert drift.drift_count == 0
    assert drift.sources == ()


def test_a_field_that_no_longer_exists_and_a_new_field_are_reported() -> None:
    committed = _ref(**{"agent-logs": _es(old="keyword", kept="long")})
    live = _ref(**{"agent-logs": _es(new="keyword", kept="long")})
    (source,) = compare(committed, live).sources
    assert source.fields_missing == ("old",)
    assert source.fields_new == ("new",)
    assert compare(committed, live).drift_count == 2


def test_a_changed_type_is_reported() -> None:
    committed = _ref(**{"agent-logs": _es(since="date")})
    live = _ref(**{"agent-logs": _es(since="keyword")})
    (source,) = compare(committed, live).sources
    assert [(c.field, c.was, c.now) for c in source.types_changed] == [("since", "date", "keyword")]


def test_a_value_that_no_longer_exists_and_a_new_value_are_reported() -> None:
    committed = _ref(
        **{"agent-logs": _es(level=FieldSpec(type="keyword", values=("INFO", "TRACE")))}
    )
    live = _ref(**{"agent-logs": _es(level=FieldSpec(type="keyword", values=("INFO", "FATAL")))})
    (source,) = compare(committed, live).sources
    assert [(v.field, v.values) for v in source.values_missing] == [("level", ("TRACE",))]
    assert [(v.field, v.values) for v in source.values_new] == [("level", ("FATAL",))]


def test_a_field_that_went_over_the_cap_is_not_reported_as_losing_its_values() -> None:
    committed = _ref(**{"agent-logs": _es(level=FieldSpec(type="keyword", values=("INFO",)))})
    live = _ref(**{"agent-logs": _es(level=FieldSpec(type="keyword", values_omitted="over_cap"))})
    assert compare(committed, live).drift_count == 0


def test_a_field_that_the_file_could_not_read_has_no_baseline() -> None:
    committed = _ref(
        **{"agent-logs": _es(level=FieldSpec(type="keyword", values_omitted="unreadable"))}
    )
    live = _ref(**{"agent-logs": _es(level=FieldSpec(type="keyword", values=("INFO",)))})
    assert compare(committed, live).drift_count == 0


def test_a_source_that_appears_or_disappears_is_reported() -> None:
    committed = _ref(gone=_es(a="long"))
    live = _ref(fresh=_es(a="long"))
    drift = compare(committed, live)
    assert drift.sources_missing == ("elasticsearch/gone",)
    assert drift.sources_new == ("elasticsearch/fresh",)


def test_type_clashes_are_listed_every_run() -> None:
    """AC 4: every field with two types in a family is in the report, drift or not."""
    ref = _ref(
        **{
            "agent-logs": _es(
                applied="boolean|long", findings="keyword|long", details="keyword|object", ok="long"
            )
        }
    )
    drift = compare(ref, ref)
    assert drift.drift_count == 0
    assert {(c.field, c.types) for c in drift.type_clashes} == {
        ("applied", ("boolean", "long")),
        ("findings", ("keyword", "long")),
        ("details", ("keyword", "object")),
    }
    assert drift.type_clash_count == 3


def test_a_kind_that_could_not_be_read_is_not_reported_as_gone() -> None:
    committed = SchemaReference(
        sources={
            "elasticsearch/agent-logs": _es(a="long"),
            "postgres/t": SourceSpec(kind="postgres", fields={"c": FieldSpec(type="text")}),
        }
    )
    live = SchemaReference(sources={"postgres/t": committed.sources["postgres/t"]})
    drift = compare(committed, live, unavailable=("elasticsearch",))
    assert drift.sources_missing == ()
    assert drift.drift_count == 0
    assert drift.unavailable == ("elasticsearch",)


def test_allow_list_names_that_no_live_mapping_holds_are_reported() -> None:
    live = _ref(**{"agent-logs": _es(level="keyword", path="keyword")})
    drift = compare(live, live, allowed_fields={"agent-logs": frozenset({"level", "path", "gone"})})
    (missing,) = drift.allowlist_missing
    assert missing.family == "agent-logs"
    assert missing.fields == ("gone",)
    assert drift.drift_count == 1


def test_long_lists_are_capped_and_the_counts_stay_complete() -> None:
    committed = _ref(**{"agent-logs": _es(**{f"f{n:03d}": "long" for n in range(MAX_LISTED + 20)})})
    live = _ref(**{"agent-logs": _es()})
    (source,) = compare(committed, live).sources
    assert len(source.fields_missing) == MAX_LISTED
    assert source.fields_missing_count == MAX_LISTED + 20


def _tempo(**fields: FieldSpec) -> SourceSpec:
    return SourceSpec(kind="tempo", fields=fields)


def test_tempo_is_add_only_because_its_window_moves() -> None:
    """A name or value that Tempo stops returning proves nothing: the check reports no loss."""
    committed = SchemaReference(
        sources={
            "tempo/span": _tempo(
                gone=FieldSpec(type="string"),
                kind=FieldSpec(type="string", values=("a", "b")),
            )
        }
    )
    live = SchemaReference(
        sources={"tempo/span": _tempo(kind=FieldSpec(type="string", values=("a", "c")))}
    )
    drift = compare(committed, live)
    (source,) = drift.sources
    assert source.fields_missing == ()
    assert source.values_missing == ()
    assert [(v.field, v.values) for v in source.values_new] == [("kind", ("c",))]
    assert compare(committed, SchemaReference()).sources_missing == ()


def test_tempo_reports_what_appeared() -> None:
    committed = SchemaReference(sources={"tempo/span": _tempo(a=FieldSpec(type="string"))})
    live = SchemaReference(
        sources={"tempo/span": _tempo(a=FieldSpec(type="string"), b=FieldSpec(type="int"))}
    )
    (source,) = compare(committed, live).sources
    assert source.fields_new == ("b",)


@pytest.mark.parametrize("now", ["keyword", "unknown"])
def test_tempo_type_changes_are_not_drift(now: str) -> None:
    """The window moves, so a type can change between reads: Tempo has no type drift."""
    committed = SchemaReference(sources={"tempo/span": _tempo(a=FieldSpec(type="int|keyword"))})
    live = SchemaReference(sources={"tempo/span": _tempo(a=FieldSpec(type=now))})
    drift = compare(committed, live)
    assert drift.sources == ()
    assert drift.drift_count == 0


def test_an_elasticsearch_type_change_is_still_drift() -> None:
    committed = SchemaReference(sources={"elasticsearch/x": _es(a="long")})
    live = SchemaReference(sources={"elasticsearch/x": _es(a="keyword")})
    (source,) = compare(committed, live).sources
    assert [(c.field, c.was, c.now) for c in source.types_changed] == [("a", "long", "keyword")]
