# ruff: noqa: D103
"""FRE-1991 -- the real ``dev_job_checked`` event is accepted by Elasticsearch.

The test builds an index with the mapping of the real ``agent-logs`` template, writes the older
form of the field (``opencode_run_ended`` sends ``steps`` as a count, so ``steps`` becomes ``long``),
then writes the event that ``GitHubRepoPipeline._record_check`` really logs. Before FRE-1991 the
second write answered HTTP 400 (``document_parsing_exception``, field ``steps``).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from personal_agent.config import settings
from personal_agent.dev_agent.repo_pipeline import GitHubRepoPipeline

pytestmark = pytest.mark.integration

_TEMPLATE = Path(__file__).resolve().parents[2] / "docker" / "elasticsearch" / "index-template.json"


@pytest_asyncio.fixture
async def index() -> AsyncIterator[tuple[httpx.AsyncClient, str]]:
    template = json.loads(_TEMPLATE.read_text())["template"]
    name = f"fre1991-agent-logs-{uuid4().hex[:8]}"
    client = httpx.AsyncClient(base_url=settings.elasticsearch_url.rstrip("/"), timeout=10)
    try:
        created = await client.put(
            f"/{name}",
            json={
                "settings": {
                    "number_of_shards": 1,
                    "number_of_replicas": 0,
                    "index.mapping.total_fields.limit": 1000,
                },
                "mappings": template["mappings"],
            },
        )
    except httpx.HTTPError as exc:
        await client.aclose()
        pytest.skip(f"test Elasticsearch not reachable ({exc}); run make test-infra-up")
    assert created.status_code == 200, created.text
    try:
        yield client, name
    finally:
        await client.delete(f"/{name}")
        await client.aclose()


async def _real_event() -> dict[str, Any]:
    """The kwargs that ``_record_check`` logs, as a document."""
    pipeline = GitHubRepoPipeline.__new__(GitHubRepoPipeline)
    fence = SimpleNamespace(lease=object(), run=AsyncMock())
    result = SimpleNamespace(
        passed=True,
        steps=[
            SimpleNamespace(name="build", passed=True),
            SimpleNamespace(name="vet", passed=True),
            SimpleNamespace(name="test", passed=False),
        ],
        to_json=lambda: {"passed": True, "image_digest": "sha256:abc"},
    )
    job = SimpleNamespace(id=uuid4(), kind="go", trace_id=uuid4())
    with patch("personal_agent.dev_agent.repo_pipeline.log", MagicMock()) as log:
        await pipeline._record_check(job, fence, result)  # type: ignore[arg-type]
    (call,) = [c for c in log.info.call_args_list if c.args[0] == "dev_job_checked"]
    return {
        "@timestamp": datetime.now(timezone.utc).isoformat(),
        "event": "dev_job_checked",
        **call.kwargs,
    }


@pytest.mark.asyncio
async def test_the_real_dev_job_checked_event_is_indexed_after_the_older_form(
    index: tuple[httpx.AsyncClient, str],
) -> None:
    client, name = index
    older = await client.post(
        f"/{name}/_doc",
        json={
            "@timestamp": datetime.now(timezone.utc).isoformat(),
            "event": "opencode_run_ended",
            "steps": 4,
        },
    )
    assert older.status_code == 201, older.text

    event = await _real_event()
    written = await client.post(f"/{name}/_doc?refresh=true", json=event)
    assert written.status_code == 201, written.text

    found = await client.post(
        f"/{name}/_search", json={"query": {"term": {"event": "dev_job_checked"}}}
    )
    (hit,) = found.json()["hits"]["hits"]
    assert hit["_source"]["check_steps"] == {"build": True, "vet": True, "test": False}


@pytest.mark.asyncio
async def test_the_old_form_is_what_elasticsearch_refused(
    index: tuple[httpx.AsyncClient, str],
) -> None:
    """The control: an object under ``steps`` after a count is rejected, as in production."""
    client, name = index
    await client.post(f"/{name}/_doc", json={"event": "opencode_run_ended", "steps": 4})
    refused = await client.post(
        f"/{name}/_doc", json={"event": "dev_job_checked", "steps": {"build": True}}
    )
    assert refused.status_code == 400
    assert "document_parsing_exception" in refused.text
