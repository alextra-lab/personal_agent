"""The scheduled schema-reference check: runner, result doc and sink (FRE-1897, AC 3)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from personal_agent.observability.schema_reference import collect
from personal_agent.observability.schema_reference.reference import dump_yaml
from personal_agent.observability.schema_reference.result import (
    SchemaReferenceCheckDoc,
    from_drift,
)
from personal_agent.observability.schema_reference.scheduler_runner import (
    run_scheduled_schema_reference_check,
)
from personal_agent.observability.schema_reference.sink import index_name_for, write_result
from tests.observability.schema_reference_fakes import (
    FakeEs,
    FakeNeo4j,
    FakePg,
    fake_tempo_get,
)

_RUNNER = "personal_agent.observability.schema_reference.scheduler_runner"


async def _live() -> tuple[object, tuple[str, ...]]:
    return await collect.build_reference(
        es=FakeEs(), pg=FakePg(), neo4j=FakeNeo4j(), tempo=fake_tempo_get
    )


@pytest.fixture
def committed_file(tmp_path: Path) -> Path:
    """A reference file that matches the fixture schema exactly."""

    async def build() -> str:
        reference, _ = await collect.build_reference(
            es=FakeEs(), pg=FakePg(), neo4j=FakeNeo4j(), tempo=fake_tempo_get
        )
        return dump_yaml(reference)

    import asyncio

    path = tmp_path / "reference.yaml"
    path.write_text(asyncio.run(build()), encoding="utf-8")
    return path


def _patched_clients() -> list[object]:
    return [
        patch(f"{_RUNNER}._open_pg_conn", new=AsyncMock(return_value=FakePg())),
        patch(f"{_RUNNER}._open_neo4j_driver", return_value=FakeNeo4j()),
        patch(f"{_RUNNER}._close", new=AsyncMock()),
        patch(f"{_RUNNER}.AsyncElasticsearchReader", new=lambda client: FakeEs()),
        patch(f"{_RUNNER}._tempo_get", new=lambda client: fake_tempo_get),
    ]


async def _run(
    path: Path,
    es: AsyncMock,
    allowed: dict[str, frozenset[str]] | None = None,
) -> SchemaReferenceCheckDoc | None:
    patches = [
        *_patched_clients(),
        patch(f"{_RUNNER}.ALLOWED_FIELDS", new=allowed or {"agent-logs": frozenset({"level"})}),
    ]
    for p in patches:
        p.start()  # type: ignore[attr-defined]
    try:
        return await run_scheduled_schema_reference_check(es_client=es, reference_path=path)
    finally:
        for p in patches:
            p.stop()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_matching_reference_gives_a_clean_doc_that_is_written(committed_file: Path) -> None:
    es = AsyncMock()
    doc = await _run(committed_file, es)
    assert doc is not None
    assert doc.status == "clean"
    assert doc.drift_count == 0
    assert doc.partial is False
    es.index.assert_awaited_once()
    assert es.index.await_args.kwargs["index"].startswith("agent-monitors-schema-reference-")
    # The clash of the fixture (applied: boolean|long) is in the report although nothing drifted.
    assert {c.field for c in doc.drift.type_clashes} >= {"applied", "details"}


@pytest.mark.asyncio
async def test_a_search_logs_allow_list_name_that_the_mapping_lacks_is_reported(
    committed_file: Path,
) -> None:
    doc = await _run(
        committed_file, AsyncMock(), allowed={"agent-logs": frozenset({"level", "ghost"})}
    )
    assert doc is not None
    assert doc.status == "drift"
    (missing,) = doc.drift.allowlist_missing
    assert missing.fields == ("ghost",)


@pytest.mark.asyncio
async def test_a_changed_schema_gives_a_drift_doc(committed_file: Path, tmp_path: Path) -> None:
    text = committed_file.read_text(encoding="utf-8").replace(
        "      applied: boolean|long\n", "", 1
    )
    stale = tmp_path / "stale.yaml"
    stale.write_text(text, encoding="utf-8")
    doc = await _run(stale, AsyncMock())
    assert doc is not None
    assert doc.status == "drift"
    assert doc.drift_count == 1
    (source,) = doc.drift.sources
    assert source.fields_new == ("applied",)


@pytest.mark.asyncio
async def test_a_missing_file_gives_an_unreadable_doc(tmp_path: Path) -> None:
    es = AsyncMock()
    doc = await _run(tmp_path / "absent.yaml", es)
    assert doc is not None
    assert doc.status == "reference_unreadable"
    es.index.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_es_client_means_no_run() -> None:
    assert await run_scheduled_schema_reference_check(es_client=None) is None


@pytest.mark.asyncio
async def test_a_disabled_check_does_not_run() -> None:
    cfg = MagicMock()
    cfg.schema_reference_check_enabled = False
    with patch(f"{_RUNNER}.get_settings", return_value=cfg):
        assert await run_scheduled_schema_reference_check(es_client=AsyncMock()) is None


@pytest.mark.asyncio
async def test_an_es_write_error_is_swallowed(committed_file: Path) -> None:
    es = AsyncMock()
    es.index.side_effect = RuntimeError("write refused")
    doc = await _run(committed_file, es)
    assert doc is not None


def test_the_index_name_is_monthly() -> None:
    doc = from_drift(
        __import__(
            "personal_agent.observability.schema_reference.drift", fromlist=["SchemaDrift"]
        ).SchemaDrift(),
        run_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        window_days=30,
        trace_id="t",
    )
    assert index_name_for(doc, prefix="agent-monitors-schema-reference") == (
        "agent-monitors-schema-reference-2026-12"
    )


@pytest.mark.asyncio
async def test_write_result_indexes_the_json_form() -> None:
    from personal_agent.observability.schema_reference.drift import SchemaDrift

    doc = from_drift(
        SchemaDrift(),
        run_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        window_days=30,
        trace_id="t",
    )
    es = AsyncMock()
    await write_result(es, doc, prefix="p")
    document = es.index.await_args.kwargs["document"]
    assert document["status"] == "clean"
    assert document["kind"] == "system:schema_reference_check"
