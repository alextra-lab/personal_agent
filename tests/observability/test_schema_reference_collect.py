"""The readers of the schema reference, run against fixtures (FRE-1897, AC 1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from personal_agent.observability.schema_reference import collect, policy
from personal_agent.observability.schema_reference.reference import (
    FieldSpec,
    SchemaReference,
    dump_yaml,
    load_reference,
    personal_data_findings,
)
from tests.observability.schema_reference_fakes import (
    TEMPO_REQUESTS,
    FakeEs,
    FakeNeo4j,
    FakePg,
    fake_tempo_get,
)


async def _default_sources() -> dict[str, object]:
    return dict(await collect.build_es_sources(FakeEs(), window_days=30))


class TestElasticsearch:
    @pytest.mark.asyncio
    async def test_families_are_split_on_the_date_suffix(self) -> None:
        sources = await collect.build_es_sources(FakeEs(), window_days=30)
        assert set(sources) == {
            "elasticsearch/agent-logs",
            "elasticsearch/agent-monitors-slm-health",
            "elasticsearch/agent-captains-captures",
            "elasticsearch/agent-captains-captures-subagents",
        }

    @pytest.mark.asyncio
    async def test_the_check_own_result_family_is_not_a_source(self) -> None:
        """Reading the result docs back would make the second run report a new source."""
        mapping = dict(FakeEs().mapping_reply)
        mapping[f"{policy.SELF_FAMILY}-2026-12"] = {
            "mappings": {"properties": {"status": {"type": "keyword"}}}
        }
        sources = await collect.build_es_sources(FakeEs(mapping), window_days=30)
        assert f"elasticsearch/{policy.SELF_FAMILY}" not in sources
        assert set(sources) == set(await _default_sources())

    def test_the_excluded_family_is_the_default_index_prefix(self) -> None:
        from personal_agent.config.settings import AppConfig

        default = AppConfig.model_fields["schema_reference_check_index_prefix"].default
        assert default == policy.SELF_FAMILY

    @pytest.mark.asyncio
    async def test_a_type_clash_between_indices_is_reported_as_two_types(self) -> None:
        fields = (await collect.build_es_sources(FakeEs(), window_days=30))[
            "elasticsearch/agent-logs"
        ].fields
        assert fields["applied"].type == "boolean|long"
        assert fields["event_type"].type == "keyword"

    @pytest.mark.asyncio
    async def test_an_object_in_one_index_and_a_scalar_in_another_is_a_clash(self) -> None:
        fields = (await collect.build_es_sources(FakeEs(), window_days=30))[
            "elasticsearch/agent-logs"
        ].fields
        assert fields["details"].type == "keyword|object"
        assert fields["details.count"].type == "long"

    @pytest.mark.asyncio
    async def test_multi_fields_are_left_out(self) -> None:
        fields = (await collect.build_es_sources(FakeEs(), window_days=30))[
            "elasticsearch/agent-logs"
        ].fields
        assert "message.keyword" not in fields
        assert fields["message"].type == "text"

    @pytest.mark.asyncio
    async def test_allow_listed_values_are_listed_and_personal_values_are_dropped(self) -> None:
        fields = (await collect.build_es_sources(FakeEs(), window_days=30))[
            "elasticsearch/agent-logs"
        ].fields
        assert fields["event_type"].values == ("task_failed", "task_started")
        assert fields["event_type"].values_dropped == 2
        assert fields["level"].values == ("ERROR", "INFO")

    @pytest.mark.asyncio
    async def test_a_low_cardinality_field_off_the_allow_list_gets_no_values(self) -> None:
        """The seeded negative: ``city`` has 2 values and is not on the allow-list."""
        es = FakeEs()
        fields = (await collect.build_es_sources(es, window_days=30))[
            "elasticsearch/agent-logs"
        ].fields
        assert fields["city"].values is None
        requested = {
            agg["terms"]["field"] for _, body in es.searches for agg in body["aggs"].values()
        }
        assert "city" not in requested

    @pytest.mark.asyncio
    async def test_one_search_per_family_on_exactly_its_own_indices(self) -> None:
        es = FakeEs()
        await collect.build_es_sources(es, window_days=30)
        by_indices = {indices: body for indices, body in es.searches}
        assert ("agent-captains-captures-2026-12",) in by_indices
        assert ("agent-captains-captures-subagents-2026-12",) in by_indices
        assert ("agent-logs-2026-11", "agent-logs-2026-12") in by_indices
        assert len(es.searches) == 4

    @pytest.mark.asyncio
    async def test_the_window_applies_to_agent_logs_only(self) -> None:
        es = FakeEs()
        await collect.build_es_sources(es, window_days=30)
        bodies = {indices[0].rsplit("-", 2)[0]: body for indices, body in es.searches}
        assert bodies["agent-logs"]["query"] == {"range": {"@timestamp": {"gte": "now-30d"}}}
        assert "query" not in bodies["agent-monitors-slm-health"]

    @pytest.mark.asyncio
    async def test_a_field_with_more_values_than_the_cap_keeps_name_and_type_only(self) -> None:
        es = FakeEs()
        es.values[("agent-logs", "level")] = [f"v{n}" for n in range(policy.MAX_CLOSED_SET + 5)]
        level = (await collect.build_es_sources(es, window_days=30))[
            "elasticsearch/agent-logs"
        ].fields["level"]
        assert level == FieldSpec(type="keyword", values_omitted="over_cap")

    @pytest.mark.asyncio
    async def test_event_type_may_list_more_than_the_default_cap(self) -> None:
        es = FakeEs()
        es.values[("agent-logs", "event_type")] = [f"event_{n}" for n in range(467)]
        event_type = (await collect.build_es_sources(es, window_days=30))[
            "elasticsearch/agent-logs"
        ].fields["event_type"]
        assert event_type.values is not None
        assert len(event_type.values) == 467

    @pytest.mark.asyncio
    async def test_a_field_name_that_looks_like_personal_data_is_dropped(self) -> None:
        es = FakeEs()
        es.mapping_reply = {
            "agent-logs-2026-12": {
                "mappings": {
                    "properties": {
                        "event_type": {"type": "keyword"},
                        "someone@example.org": {"type": "keyword"},
                    }
                }
            }
        }
        source = (await collect.build_es_sources(es, window_days=30))["elasticsearch/agent-logs"]
        assert set(source.fields) == {"event_type"}
        assert source.fields_dropped == 1


class TestPostgres:
    @pytest.mark.asyncio
    async def test_columns_types_and_allow_listed_values(self) -> None:
        sources = await collect.build_postgres_sources(FakePg())
        assert sources["postgres/api_costs"].fields["provider"] == FieldSpec(
            type="character varying(50)", values=("anthropic", "openai")
        )
        assert sources["postgres/api_costs"].fields["cost_usd"].values is None

    @pytest.mark.asyncio
    async def test_personal_columns_and_unlisted_columns_get_no_values(self) -> None:
        pg = FakePg()
        sources = await collect.build_postgres_sources(pg)
        assert sources["postgres/users"].fields["email"].values is None
        assert sources["postgres/users"].fields["display_name"].values is None
        assert sources["postgres/sessions"].fields["city"].values is None
        assert not any('"email"' in q or '"display_name"' in q or '"city"' in q for q in pg.queries)

    @pytest.mark.asyncio
    async def test_an_unreadable_table_keeps_its_names(self) -> None:
        sources = await collect.build_postgres_sources(FakePg())
        assert sources["postgres/dev_jobs"].fields["state"] == FieldSpec(
            type="text", values_omitted="unreadable"
        )


class TestNeo4j:
    @pytest.mark.asyncio
    async def test_labels_relationships_properties_and_allow_listed_values(self) -> None:
        driver = FakeNeo4j()
        sources = await collect.build_neo4j_sources(driver)
        entity = sources["neo4j/node/Entity"].fields
        assert entity["entity_type"] == FieldSpec(type="String", values=("Organization", "Person"))
        assert entity["mention_count"] == FieldSpec(type="Long")
        # The label of a multi-label node gets each property of the combination.
        assert sources["neo4j/node/Person"].fields["entity_type"].type == "String"
        assert sources["neo4j/relationship/USES"].fields["weight"].type == "Double"
        assert sources["neo4j/relationship/NEXT"].fields == {}
        assert sources["neo4j/node/Agent"].fields == {}

    @pytest.mark.asyncio
    async def test_personal_properties_get_no_values_and_no_query(self) -> None:
        driver = FakeNeo4j()
        sources = await collect.build_neo4j_sources(driver)
        assert sources["neo4j/node/Location"].fields["city"].values is None
        assert not any("`city`" in q for q in driver.queries if q.startswith("MATCH"))


class TestTempo:
    @pytest.mark.asyncio
    async def test_attribute_names_are_scoped_and_types_come_from_the_values(self) -> None:
        fields = (await collect.build_tempo_sources(fake_tempo_get))["tempo/span"].fields
        assert set(fields) == {
            "name",
            "kind",
            "resource.service.name",
            "span.personal_agent.kind",
            "span.http.status_code",
            "span.url.full",
        }
        assert fields["span.http.status_code"].type == "int"
        assert fields["kind"].type == "keyword"

    @pytest.mark.asyncio
    async def test_only_allow_listed_attributes_list_values(self) -> None:
        fields = (await collect.build_tempo_sources(fake_tempo_get))["tempo/span"].fields
        assert fields["resource.service.name"].values == ("svc-a", "svc-b")
        assert fields["span.personal_agent.kind"].values == ("system:startup",)
        assert fields["name"].values is None  # span names can hold ids
        assert fields["span.url.full"].values is None
        assert fields["span.http.status_code"].values is None

    @pytest.mark.asyncio
    async def test_every_read_carries_the_window(self) -> None:
        """Without ``start`` and ``end`` Tempo reads only its most recent blocks."""
        TEMPO_REQUESTS.clear()
        await collect.build_tempo_sources(fake_tempo_get, window_days=7, now=1_000_000_000)
        assert TEMPO_REQUESTS
        window = f"start={1_000_000_000 - 7 * 86400}&end=1000000000"
        assert all(path.endswith(window) for path in TEMPO_REQUESTS)


class TestBuildReference:
    @pytest.mark.asyncio
    async def test_every_source_kind_is_read_and_the_result_is_clean(self) -> None:
        reference, unavailable = await collect.build_reference(
            es=FakeEs(), pg=FakePg(), neo4j=FakeNeo4j(), tempo=fake_tempo_get
        )
        assert unavailable == ()
        assert {s.kind for s in reference.sources.values()} == {
            "elasticsearch",
            "postgres",
            "neo4j",
            "tempo",
        }
        assert personal_data_findings(reference) == []
        assert "task_started" in reference.event_names_in_code

    @pytest.mark.asyncio
    async def test_a_missing_client_and_a_failing_store_are_named_and_do_not_stop_the_rest(
        self,
    ) -> None:
        class BrokenEs(FakeEs):
            async def mapping(self, pattern: str):  # type: ignore[no-untyped-def]
                raise ConnectionError("host.example.org refused")

        reference, unavailable = await collect.build_reference(
            es=BrokenEs(), pg=None, neo4j=FakeNeo4j(), tempo=fake_tempo_get
        )
        assert unavailable == ("elasticsearch", "postgres")
        assert {s.kind for s in reference.sources.values()} == {"neo4j", "tempo"}

    def test_event_names_come_from_the_events_module(self) -> None:
        names = collect.event_names_in_code()
        assert "task_started" in names
        assert list(names) == sorted(names)
        assert all(policy.value_rejection(n) is None for n in names)


class TestFileForm:
    @pytest.mark.asyncio
    async def test_the_file_round_trips_and_is_stable(self, tmp_path: Path) -> None:
        reference, _ = await collect.build_reference(
            es=FakeEs(), pg=FakePg(), neo4j=FakeNeo4j(), tempo=fake_tempo_get
        )
        text = dump_yaml(reference)
        path = tmp_path / "reference.yaml"
        path.write_text(text, encoding="utf-8")
        assert load_reference(path) == reference
        assert dump_yaml(load_reference(path)) == text

    @pytest.mark.asyncio
    async def test_a_field_with_only_a_type_is_written_as_a_bare_type(self) -> None:
        reference, _ = await collect.build_reference(es=FakeEs(), pg=None, neo4j=None, tempo=None)
        assert "      applied: boolean|long\n" in dump_yaml(reference)

    def test_an_empty_reference_is_a_valid_file(self, tmp_path: Path) -> None:
        path = tmp_path / "empty.yaml"
        path.write_text(dump_yaml(SchemaReference()), encoding="utf-8")
        assert load_reference(path) == SchemaReference()
