# ruff: noqa: D103
"""FRE-1850, FRE-361 — the one Caddy block that proxies to Elasticsearch.

FRE-1850 removed the listener that sent `_bulk` to Elasticsearch, because the cluster had no
security and a `_bulk` body names its own target index. FRE-361 turns security on and adds one
listener on purpose: the read proxy `:9200`, which the model reaches as `es-read:9200`. It allows
a fixed list of read routes, and Caddy adds the read-only credential (tests/scripts/test_caddyfile_es_read.py).

This test reads the committed Caddyfile and fails if any `reverse_proxy` or `to` line, at any
depth, names an Elasticsearch host or port 9200 (an IP address or a bare `:9200` also counts),
except the one line in the `(es_read_proxy)` snippet. Any other site block that proxies to
Elasticsearch is a new open path, and it fails here.

Out of reach: an upstream given only as a `{$VAR}` placeholder, such as `reverse_proxy {$UPSTREAM}`.
The text holds neither a host name nor a port, so this test cannot tell where it points. A reviewer
must look at such a line, and at the variable it reads.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDYFILE_PATH = REPO_ROOT / "config" / "cloud-sim" / "Caddyfile"

_ES_UPSTREAM = re.compile(r"\belasticsearch(?:-\w+)?\b|:9200\b", re.IGNORECASE)
_REVERSE_PROXY = re.compile(r"^\s*reverse_proxy\b")


def _code_lines(text: str) -> list[str]:
    """Return the Caddyfile lines that are not comments."""
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def _elasticsearch_proxy_lines(text: str) -> list[str]:
    """Return each `reverse_proxy` line, and each `to` line, that names an Elasticsearch host or port 9200."""
    return [
        line.strip()
        for line in _code_lines(text)
        if _ES_UPSTREAM.search(line) and (_REVERSE_PROXY.match(line) or re.match(r"^\s*to\b", line))
    ]


def test_caddyfile_has_blocks_that_proxy() -> None:
    # Guards the reader: a reader that finds no `reverse_proxy` would make the check below pass for nothing.
    lines = _code_lines(CADDYFILE_PATH.read_text())
    assert any(_REVERSE_PROXY.match(line) for line in lines)


def _top_level_blocks(text: str) -> dict[str, str]:
    """Return each top-level block of the Caddyfile: its header line mapped to its body."""
    blocks: dict[str, str] = {}
    header: str | None = None
    body: list[str] = []
    depth = 0
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if depth == 0:
            if line.rstrip().endswith("{") and line.strip():
                header = line.rstrip()[:-1].strip()
                body = []
                depth = 1
            continue
        depth += line.count("{") - line.count("}")
        if depth == 0:
            assert header is not None
            blocks[header] = "\n".join(body)
            header = None
        else:
            body.append(line)
    return blocks


def test_only_the_es_read_snippet_proxies_to_elasticsearch() -> None:
    blocks = _top_level_blocks(CADDYFILE_PATH.read_text())
    assert "(es_read_proxy)" in blocks
    offenders = {
        header: _elasticsearch_proxy_lines(body)
        for header, body in blocks.items()
        if header != "(es_read_proxy)" and _elasticsearch_proxy_lines(body)
    }
    assert offenders == {}, f"Caddy proxies to Elasticsearch outside the read proxy: {offenders}"
    assert _elasticsearch_proxy_lines(blocks["(es_read_proxy)"]) == [
        "reverse_proxy elasticsearch:9200 {"
    ]


def test_the_es_read_snippet_is_imported_by_the_9200_listener_only() -> None:
    blocks = _top_level_blocks(CADDYFILE_PATH.read_text())
    importers = [h for h, body in blocks.items() if "import es_read_proxy" in body]
    assert importers == [":9200"]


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


def test_seeded_negative_an_ip_upstream_on_port_9200_is_reported() -> None:
    fixture = "api.example.com:80 {\n\treverse_proxy 172.25.0.8:9200\n}\n"
    assert _elasticsearch_proxy_lines(fixture) == ["reverse_proxy 172.25.0.8:9200"]


def test_seeded_negative_a_bare_port_upstream_is_reported() -> None:
    fixture = "api.example.com:80 {\n\treverse_proxy {\n\t\tto :9200\n\t}\n}\n"
    assert _elasticsearch_proxy_lines(fixture) == ["to :9200"]


def test_a_comment_that_names_elasticsearch_is_not_reported() -> None:
    fixture = "# reverse_proxy elasticsearch:9200 was removed\nlocalhost {\n\treverse_proxy seshat-pwa:3000\n}\n"
    assert _elasticsearch_proxy_lines(fixture) == []
