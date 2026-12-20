"""Result document of the scheduled schema-reference check (FRE-1897).

One document per run, written to ``<prefix>-YYYY-MM`` by :mod:`sink`. The difference sits in
``drift`` (its detail stays in ``_source``). The template maps only the fields that a panel or a
query filters on.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from personal_agent.observability.schema_reference.drift import SchemaDrift
from personal_agent.observability.schema_reference.reference import SourceKind

CheckStatus = Literal["clean", "drift", "reference_unreadable"]


class SchemaReferenceCheckDoc(BaseModel):
    """One run of the schema-reference check.

    Attributes:
        run_at: When the run finished reading the live schema.
        status: ``clean`` (no difference), ``drift`` (at least one) or ``reference_unreadable``
            (the committed file is missing or invalid).
        partial: True when a kind of store could not be read; its sources were not compared.
        unavailable: The kinds that could not be read.
        drift_count: How many differences, not counting type clashes.
        type_clash_count: How many fields have two or more types in one family.
        window_days: The window of the closed-set values.
        drift: The detail.
        trace_id: This run's own trace id.
        kind: Fixed sentinel for index routing.
    """

    model_config = ConfigDict(frozen=True)

    run_at: datetime
    status: CheckStatus
    partial: bool
    unavailable: tuple[SourceKind, ...] = ()
    drift_count: int
    type_clash_count: int
    window_days: int
    drift: SchemaDrift = Field(default_factory=SchemaDrift)
    trace_id: str
    kind: str = "system:schema_reference_check"


def from_drift(
    drift: SchemaDrift, *, run_at: datetime, window_days: int, trace_id: str
) -> SchemaReferenceCheckDoc:
    """Build the result doc of a run that read the file.

    Args:
        drift: The comparison.
        run_at: When the run finished reading.
        window_days: The window of the closed-set values.
        trace_id: The run's trace id.

    Returns:
        The doc.
    """
    return SchemaReferenceCheckDoc(
        run_at=run_at,
        status="drift" if drift.drift_count else "clean",
        partial=bool(drift.unavailable),
        unavailable=drift.unavailable,
        drift_count=drift.drift_count,
        type_clash_count=drift.type_clash_count,
        window_days=window_days,
        drift=drift,
        trace_id=trace_id,
    )


def unreadable(*, run_at: datetime, window_days: int, trace_id: str) -> SchemaReferenceCheckDoc:
    """Build the result doc of a run that could not read the committed file.

    Args:
        run_at: When the run happened.
        window_days: The window that the run would have used.
        trace_id: The run's trace id.

    Returns:
        The doc, with ``status`` ``reference_unreadable``.
    """
    return SchemaReferenceCheckDoc(
        run_at=run_at,
        status="reference_unreadable",
        partial=False,
        drift_count=0,
        type_clash_count=0,
        window_days=window_days,
        trace_id=trace_id,
    )
