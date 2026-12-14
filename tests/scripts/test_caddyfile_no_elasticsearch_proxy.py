# ruff: noqa: D103
"""FRE-1850 — no Caddy site block proxies to Elasticsearch.

Elasticsearch runs with security off (FRE-361). A `_bulk` body names its own target index and can
hold `delete` actions, so a path allowlist in front of `reverse_proxy elasticsearch:9200` does not
limit a request to one index. The listener that did this had no user, and FRE-1850 removed it.
This test reads the committed Caddyfile and fails if any block, at any depth, names the
Elasticsearch upstream again.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDYFILE_PATH = REPO_ROOT / "config" / "cloud-sim" / "Caddyfile"

_ES_UPSTREAM = re.compile(r"\belasticsearch(?:-\w+)?\b(?::\d+)?", re.IGNORECASE)
_REVERSE_PROXY = re.compile(r"^\s*reverse_proxy\b")


def _code_lines(text: str) -> list[str]:
    """Return the Caddyfile lines that are not comments."""
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def _elasticsearch_proxy_lines(text: str) -> list[str]:
    """Return each `reverse_proxy` line, and each `to` line, that names an Elasticsearch host."""
    return [
        line.strip()
        for line in _code_lines(text)
        if _ES_UPSTREAM.search(line) and (_REVERSE_PROXY.match(line) or re.match(r"^\s*to\b", line))
    ]


def test_caddyfile_has_blocks_that_proxy() -> None:
    # Guards the reader: a reader that finds no `reverse_proxy` would make the check below pass for nothing.
    lines = _code_lines(CADDYFILE_PATH.read_text())
    assert any(_REVERSE_PROXY.match(line) for line in lines)


def test_no_caddy_block_proxies_to_elasticsearch() -> None:
    found = _elasticsearch_proxy_lines(CADDYFILE_PATH.read_text())
    assert found == [], f"Caddy proxies to Elasticsearch, which has no authentication: {found}"


def test_seeded_negative_a_proxy_inside_a_handle_is_reported() -> None:
    fixture = (
        "http://{$ES_HOST:es.example.com}:80 {\n"
        "\timport tunnel_only\n"
        "\thandle @allowed {\n"
        "\t\treverse_proxy elasticsearch:9200\n"
        "\t}\n"
        "}\n"
    )
    assert _elasticsearch_proxy_lines(fixture) == ["reverse_proxy elasticsearch:9200"]


def test_seeded_negative_a_proxy_with_an_upstream_block_is_reported() -> None:
    fixture = "api.example.com:80 {\n\treverse_proxy {\n\t\tto elasticsearch:9200\n\t}\n}\n"
    assert _elasticsearch_proxy_lines(fixture) == ["to elasticsearch:9200"]


def test_a_comment_that_names_elasticsearch_is_not_reported() -> None:
    fixture = "# reverse_proxy elasticsearch:9200 was removed\nlocalhost {\n\treverse_proxy seshat-pwa:3000\n}\n"
    assert _elasticsearch_proxy_lines(fixture) == []
