"""The generator script of the schema reference, run against fixtures (FRE-1897, AC 1)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from scripts.monitors import generate_schema_reference as script

from personal_agent.observability.schema_reference.reference import load_reference
from tests.observability.schema_reference_fakes import (
    FakeEs,
    FakeNeo4j,
    FakePg,
    fake_tempo_get,
)


@pytest.mark.asyncio
async def test_writes_the_reference_for_every_source(tmp_path: Path) -> None:
    out = tmp_path / "reference.yaml"
    code = await script.generate(
        es=FakeEs(), pg=FakePg(), neo4j=FakeNeo4j(), tempo=fake_tempo_get, out=out
    )
    assert code == 0
    reference = load_reference(out)
    kinds = {s.kind for s in reference.sources.values()}
    assert kinds == {"elasticsearch", "postgres", "neo4j", "tempo"}
    assert "elasticsearch/agent-logs" in reference.sources
    assert "postgres/api_costs" in reference.sources
    assert "neo4j/node/Entity" in reference.sources
    assert "tempo/span" in reference.sources


@pytest.mark.asyncio
async def test_does_not_write_when_a_store_cannot_be_read(tmp_path: Path) -> None:
    """A partial file would delete that store's sources from the reference."""
    out = tmp_path / "reference.yaml"
    code = await script.generate(
        es=FakeEs(), pg=None, neo4j=FakeNeo4j(), tempo=fake_tempo_get, out=out
    )
    assert code == 70
    assert not out.exists()


@pytest.mark.asyncio
async def test_does_not_write_when_the_personal_data_scan_finds_something(tmp_path: Path) -> None:
    out = tmp_path / "reference.yaml"
    with patch.object(script, "personal_data_findings", return_value=["x: a value (email)"]):
        code = await script.generate(
            es=FakeEs(), pg=FakePg(), neo4j=FakeNeo4j(), tempo=fake_tempo_get, out=out
        )
    assert code == 1
    assert not out.exists()


@pytest.mark.asyncio
async def test_the_written_file_holds_no_fixture_personal_value(tmp_path: Path) -> None:
    out = tmp_path / "reference.yaml"
    await script.generate(
        es=FakeEs(), pg=FakePg(), neo4j=FakeNeo4j(), tempo=fake_tempo_get, out=out
    )
    text = out.read_text(encoding="utf-8")
    for leaked in ("someone", "a@b.org", "Paris", "Lyon", "example.org"):
        assert leaked not in text
