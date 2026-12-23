# ruff: noqa: D103
"""FRE-361 — the Elasticsearch read proxy (`es-read:9200`, a Caddy listener).

The model reads Elasticsearch with `curl` through the bash tool, and it must never hold a credential.
Caddy listens on `:9200`, allows only the routes that `curl_read` lists in
config/governance/permissions.yaml, and adds the read-only user's credential. This file pins the
Caddy block, the `curl_read` route list, the compose networks and the eval isolation together.

The route regular expressions are derived here from `curl_read`, by the rule that the loader of
`curl_read` states (a literal segment matches itself; `*` is one segment that does not start with
`_`). The Caddy segment is stricter on purpose: it also excludes a leading `.`, so no `.` or `..`
segment matches, and it allows only the characters that the curl parser allows in a path.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root
from personal_agent.governance.curl_request import path_matches

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDYFILE = REPO_ROOT / "config" / "cloud-sim" / "Caddyfile"
PERMISSIONS = REPO_ROOT / "config" / "governance" / "permissions.yaml"

_SEGMENT = r"[A-Za-z0-9*,-][A-Za-z0-9._*,-]*"
_FIELDS_SEGMENT = r"[A-Za-z0-9@*,-][A-Za-z0-9@._*,-]*"  # FRE-1957: a field list may hold `@`
_ES_HOST = "es-read:9200"
_SUBNET = "10.210.0.0/24"
_BRIDGE_GATEWAY = "10.210.0.1/32"


def _regexp_for(paths: list[str]) -> str:
    """Return the anchored regular expression that `curl_read` paths translate to."""
    parts = []
    for path in paths:
        if path == "/":
            parts.append("/")
        else:
            segment = {"*": _SEGMENT, "{fields}": _FIELDS_SEGMENT}
            parts.append("".join("/" + segment.get(s, s) for s in path.split("/")[1:]))
    return "^(?:" + "|".join(parts) + ")$"


def _es_read_entries() -> list[dict[str, object]]:
    document = yaml.safe_load(PERMISSIONS.read_text())
    return [e for e in document["curl_read"] if _ES_HOST in e["hosts"]]


def _caddy_block() -> str:
    """Return the text of the `:9200 { ... }` site block."""
    text = CADDYFILE.read_text()
    start = text.index("\n:9200 {")
    depth = 0
    for i in range(start + 1, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise AssertionError("the :9200 block does not close")


def _caddy_matchers() -> dict[str, tuple[list[str], str]]:
    """Return each named route matcher of the block: its methods and its path regexp."""
    block = _caddy_block()
    found: dict[str, tuple[list[str], str]] = {}
    for match in re.finditer(
        r"@(?P<name>es_read_\w+) \{\s*method (?P<methods>[A-Z ]+)\n\s*path_regexp (?P=name) (?P<rx>\S+)\n\s*\}",
        block,
    ):
        found[match["name"]] = (match["methods"].split(), match["rx"])
    return found


class TestRouteListMirrorsCurlRead:
    def test_the_block_has_one_matcher_for_each_curl_read_entry(self) -> None:
        entries = _es_read_entries()
        matchers = _caddy_matchers()
        assert len(entries) == 2
        assert sorted(tuple(methods) for methods, _ in matchers.values()) == sorted(
            tuple(e["methods"]) for e in entries
        )

    def test_each_regexp_is_the_translation_of_its_curl_read_paths(self) -> None:
        matchers = {tuple(m): rx for m, rx in _caddy_matchers().values()}
        for entry in _es_read_entries():
            expected = _regexp_for(list(entry["paths"]))  # type: ignore[call-overload]
            assert matchers[tuple(entry["methods"])] == expected  # type: ignore[call-overload]

    def test_regexps_are_anchored(self) -> None:
        for _, rx in _caddy_matchers().values():
            assert rx.startswith("^(?:") and rx.endswith(")$")

    def test_the_only_host_in_curl_read_for_elasticsearch_is_the_proxy(self) -> None:
        document = yaml.safe_load(PERMISSIONS.read_text())
        hosts = {h for e in document["curl_read"] for h in e["hosts"]}
        assert "elasticsearch:9200" not in hosts
        # `localhost:9200` stays for `make dev` (profile local, no security).
        assert "localhost:9200" in hosts
        assert _ES_HOST in hosts

    @pytest.mark.parametrize(
        "path",
        [
            "/",
            "/_cat",
            "/_cat/indices",
            "/_cat/indices/agent-logs-*",
            "/_cluster/health",
            "/_cluster/health/agent-logs-2026-12",
            "/_mapping",
            "/agent-logs-*/_mapping",
            "/_field_caps",
            "/agent-logs-*/_field_caps",
            "/_mapping/field/error",
            "/agent-logs-*/_mapping/field/@timestamp,level,event_type",
            "/agent-logs-2026-12,agent-captains-*/_mapping/field/a.b",
            "/_search",
            "/agent-logs-*/_search",
            "/agent-logs-2026-12,agent-captains-*/_count",
            "/_count",
            "/_query",
        ],
    )
    def test_listed_paths_pass_both_gates(self, path: str) -> None:
        rules = _es_read_entries()
        assert any(
            path_matches(p, path)
            for e in rules
            for p in e["paths"]  # type: ignore[attr-defined]
        )
        assert any(re.fullmatch(rx, path) for _, rx in _caddy_matchers().values()), (
            f"Caddy refuses {path}, which curl_read lists"
        )

    @pytest.mark.parametrize(
        "path",
        [
            "/_security/_authenticate",
            "/_security/user/_password",
            "/_security/user",
            "/_security/api_key",
            "/_nodes",
            "/_cluster/state",
            "/_cluster/settings",
            "/_bulk",
            "/_msearch",
            "/_search/scroll",
            "/_all/_search/scroll",
            "/_delete_by_query",
            "/agent-logs-x/_delete_by_query",
            "/agent-logs-x/_update_by_query",
            "/agent-logs-x/_doc",
            "/agent-logs-x/_doc/1",
            "/agent-logs-x/_settings",
            "/_cat/_security",
            "/_cat/indices/_security",
            "/_cat/a/b/c",
            "/.kibana/_search",
            "/./_search",
            "/../_search",
            "/x/../_security/_authenticate",
            "//_security/_authenticate",
            "/_search/",
            "/%5Fsecurity/_authenticate",
            "/agent-logs-x%2F_search",
            "/_Search",
            "/_ilm/policy",
            "/_ingest/pipeline",
            "/_snapshot",
            "/_tasks",
            "/_reindex",
            "/_license",
            "/_mapping/field/",
            "/_mapping/field/a/b",
            "/_mapping/field/..",
            "/_mapping/field/.hidden",
            "/_mapping/field/_security",
            "/_mapping/field/a%2Fb",
            "/x/_mapping/field/a/_search",
            "/_security/_mapping/field/a",
            "/@evil/_mapping/field/a",
            "/@evil/_mapping",
            "/_cat/@x",
            "/_search/@x",
        ],
    )
    def test_everything_else_matches_no_route(self, path: str) -> None:
        for _, rx in _caddy_matchers().values():
            assert not re.fullmatch(rx, path), f"Caddy would pass {path}"

    def test_no_security_path_matches_for_any_name_in_the_wildcard_position(self) -> None:
        """`*` never matches a segment that starts with `_`, so `/_security/_search` is refused."""
        for _, rx in _caddy_matchers().values():
            for word in ("_security", "_nodes", "_cluster", "_ilm", "_cat", "_all"):
                assert not re.fullmatch(rx, f"/{word}/_search")
                assert not re.fullmatch(rx, f"/{word}/_count")
                assert not re.fullmatch(rx, f"/{word}/_mapping")

    def test_caddy_is_never_looser_than_curl_read_on_a_corpus(self) -> None:
        """Whatever the proxy passes, `curl_read` lists too (the proxy may be stricter)."""
        segments = [
            "agent-logs-*",
            "agent-logs-2026-12",
            "_security",
            "_cat",
            "x",
            "..",
            ".",
            "a,b",
        ]
        words = [
            "_search",
            "_count",
            "_mapping",
            "_field_caps",
            "_query",
            "health",
            "indices",
            "_doc",
        ]
        candidates = ["/"] + [f"/{a}" for a in segments + words]
        candidates += [f"/{a}/{b}" for a in segments for b in words + segments]
        candidates += [
            f"/{a}/{b}/{c}" for a in ["_cat", "_cluster"] for b in segments for c in words
        ]
        fields = [*segments, "@timestamp", "a@b", "@", "_id", "a,@b"]
        candidates += [f"/{a}/_mapping/field/{b}" for a in segments for b in fields]
        candidates += [f"/_mapping/field/{b}" for b in fields]
        listed = [p for e in _es_read_entries() for p in e["paths"]]  # type: ignore[attr-defined]
        for path in candidates:
            if any(re.fullmatch(rx, path) for _, rx in _caddy_matchers().values()):
                assert any(path_matches(p, path) for p in listed), f"Caddy passes {path}"

    def test_methods_match_curl_read(self) -> None:
        assert {tuple(m) for m, _ in _caddy_matchers().values()} == {
            tuple(e["methods"])
            for e in _es_read_entries()  # type: ignore[call-overload]
        }


class TestBlockGuards:
    def test_the_block_imports_hermes_refuse_first(self) -> None:
        body = _caddy_block().splitlines()
        first = next(line.strip() for line in body if line.strip() and not line.startswith(":9200"))
        assert first == "import hermes_refuse"

    def test_the_block_refuses_peers_outside_the_es_read_subnet(self) -> None:
        block = _caddy_block()
        assert f"not remote_ip {_SUBNET}" in block
        assert f"remote_ip {_BRIDGE_GATEWAY}" in block

    def test_the_subnet_is_the_compose_network_subnet(self) -> None:
        compose = yaml.safe_load((REPO_ROOT / "docker-compose.cloud.yml").read_text())
        network = compose["networks"]["es-read"]
        assert network["internal"] is True
        assert network["ipam"]["config"][0]["subnet"] == _SUBNET

    def test_a_percent_sign_in_the_path_is_refused(self) -> None:
        block = _caddy_block()
        assert "{http.request.uri}.matches('^[^?]*%')" in block

    def test_an_unclean_path_guard_follows_the_percent_guard_and_precedes_every_route(self) -> None:
        block = _caddy_block()
        percent = block.index("@es_read_encoded_path")
        unclean = block.index("@es_read_unclean_path")
        assert percent < unclean < block.index("@es_read_get")
        assert re.search(r"handle @es_read_unclean_path \{\s*respond \"Forbidden\" 403\s*\}", block)

    @pytest.mark.parametrize(
        ("raw_uri", "refused"),
        [
            ("//_search", True),
            ("/x/../_search", True),
            ("/_search/scroll/..", True),
            ("/./_search", True),
            ("/..", True),
            ("/.", True),
            ("/x/./_count", True),
            ("/x/..?a=b", True),
            ("/x//_search", True),
            ("/_search", False),
            ("/agent-logs-2026.12/_search", False),
            ("/agent-logs-*/_count?q=a//b", False),
            ("/_cat/indices?v=..", False),
            ("/_cat/indices?h=index/./x", False),
            ("/x/.hidden/_search", False),  # a dot inside a name is not a dot segment
            ("/x/..y/_search", False),
        ],
    )
    def test_the_unclean_path_guard_matches_the_raw_uri(self, raw_uri: str, refused: bool) -> None:
        """The expression is RE2 in Caddy. This pattern is the same in Python's `re`."""
        block = _caddy_block()
        found = re.search(
            r"@es_read_unclean_path expression \{http\.request\.uri\}\.matches\('(?P<rx>[^']+)'\)",
            block,
        )
        assert found, "the unclean-path matcher is missing"
        assert bool(re.search(found["rx"], raw_uri)) is refused

    def test_the_comment_does_not_claim_that_odd_paths_match_no_route(self) -> None:
        assert "matches no route" not in CADDYFILE.read_text()

    def test_everything_else_gets_403(self) -> None:
        block = _caddy_block()
        assert re.search(r'^\trespond "Forbidden" 403$', block, re.MULTILINE)

    def test_the_credential_comes_from_the_caddy_env_file_only(self) -> None:
        text = CADDYFILE.read_text()
        assert 'header_up Authorization "Basic {$ES_TOOLS_RO_BASIC}"' in text
        assert "{$ES_TOOLS_RO_BASIC:" not in text, "no default: an empty value must fail closed"
        compose_text = (REPO_ROOT / "docker-compose.cloud.yml").read_text()
        compose = yaml.safe_load(compose_text)
        gateway_env = compose["services"]["seshat-gateway"]["environment"]
        assert "ES_TOOLS_RO_BASIC" not in gateway_env
        assert "ES_TOOLS_RO_BASIC" not in str(compose["services"]["caddy"]["environment"])

    def test_the_client_cannot_choose_who_it_is(self) -> None:
        text = CADDYFILE.read_text()
        assert "header_up -Es-Security-Runas-User" in text
        assert "header_up -Es-Secondary-Authorization" in text

    def test_the_access_log_drops_credential_headers(self) -> None:
        block = _caddy_block()
        for header in ("Authorization", "Es-Security-Runas-User", "Es-Secondary-Authorization"):
            assert f"request>headers>{header} delete" in block


_RENDER_ENV = {
    **os.environ,
    "POSTGRES_PASSWORD": "test",
    "SESHAT_APP_PASSWORD": "test",
    "NEO4J_PASSWORD": "test",
    "AGENT_OWNER_EMAIL": "test@example.com",
    "GRAFANA_ADMIN_PASSWORD": "test",
    "GRAFANA_RO_PASSWORD": "test",
    "CF_ACCESS_TEAM_DOMAIN": "team.example.test",
    "GRAFANA_CF_ACCESS_AUD": "0" * 64,
}
_RENDER_OVERRIDE = "tests/scripts/fixtures/gateway_render_override.yml"


def _render(*files: str) -> dict[str, dict[str, object]]:
    args = ["docker", "compose"]
    for f in files:
        args += ["-f", f]
    result = subprocess.run(
        [*args, "-f", _RENDER_OVERRIDE, "config"],
        cwd=repo_root(),
        capture_output=True,
        text=True,
        env=_RENDER_ENV,
        check=True,
    )
    doc = yaml.safe_load(result.stdout)
    assert isinstance(doc, dict)
    return doc


needs_docker = pytest.mark.skipif(
    shutil.which("docker") is None, reason="requires the docker compose CLI"
)


def _aliases(service: dict[str, object], network: str) -> list[str]:
    networks = service.get("networks") or {}
    assert isinstance(networks, dict)
    entry = networks.get(network)
    return list((entry or {}).get("aliases", [])) if isinstance(entry, dict) else []


@needs_docker
class TestNetworks:
    def test_only_caddy_and_the_gateway_join_es_read(self) -> None:
        compose = _render("docker-compose.cloud.yml")
        members = {
            name
            for name, service in compose["services"].items()
            if "es-read" in (service.get("networks") or {})  # type: ignore[attr-defined]
        }
        assert members == {"caddy", "seshat-gateway"}

    def test_es_read_is_internal(self) -> None:
        compose = _render("docker-compose.cloud.yml")
        assert compose["networks"]["es-read"]["internal"] is True

    def test_caddy_answers_es_read_on_that_network(self) -> None:
        compose = _render("docker-compose.cloud.yml")
        assert _aliases(compose["services"]["caddy"], "es-read") == ["es-read"]  # type: ignore[arg-type]

    def test_no_service_has_the_es_read_alias_on_cloud_sim_in_any_compose_file(self) -> None:
        """The gateway is on cloud-sim and es-read. An `es-read` name on cloud-sim would let
        Docker DNS hand it either address, and an eval gateway could reach production (FRE-375).
        """
        for files in (
            ("docker-compose.cloud.yml",),
            ("docker-compose.cloud.yml", "docker-compose.eval.yml"),
        ):
            compose = _render(*files)
            for name, service in compose["services"].items():
                assert "es-read" not in _aliases(service, "cloud-sim"), name  # type: ignore[arg-type]

    def test_the_eval_elasticsearch_answers_es_read_on_the_eval_only_network(self) -> None:
        compose = _render("docker-compose.cloud.yml", "docker-compose.eval.yml")
        services = compose["services"]
        assert _aliases(services["elasticsearch-eval"], "es-read-eval") == ["es-read"]  # type: ignore[arg-type]
        assert compose["networks"]["es-read-eval"]["internal"] is True

    def test_only_the_eval_elasticsearch_and_the_eval_gateways_join_the_eval_network(self) -> None:
        compose = _render("docker-compose.cloud.yml", "docker-compose.eval.yml")
        members = {
            name
            for name, service in compose["services"].items()
            if "es-read-eval" in (service.get("networks") or {})  # type: ignore[attr-defined]
        }
        assert members == {
            "elasticsearch-eval",
            "seshat-gateway-control",
            "seshat-gateway-treatment",
        }

    def test_no_eval_gateway_joins_the_production_es_read_network(self) -> None:
        compose = _render("docker-compose.cloud.yml", "docker-compose.eval.yml")
        for name in ("seshat-gateway-control", "seshat-gateway-treatment"):
            assert "es-read" not in compose["services"][name]["networks"]  # type: ignore[index]


class TestNoRequiredVariable:
    @pytest.mark.parametrize("path", ["docker-compose.cloud.yml", "docker-compose.eval.yml"])
    def test_no_new_elasticsearch_variable_is_required(self, path: str) -> None:
        """`${VAR:?}` breaks every compose command until the variable exists (FRE-361)."""
        text = (REPO_ROOT / path).read_text()
        for name in (
            "ES_SECURITY_ENABLED",
            "ES_GATEWAY_PASSWORD",
            "ES_DEV_BROKER_PASSWORD",
            "ES_FILEBEAT_PASSWORD",
            "GRAFANA_ES_PASSWORD",
            "ELASTIC_PASSWORD",
            "ES_TOOLS_RO_BASIC",
        ):
            assert f"${{{name}:?" not in text, name
