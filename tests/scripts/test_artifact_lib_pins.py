# ruff: noqa: D103
"""FRE-1939 part B: the /lib/ pins of markdown-it and highlight.js stay past their advisories.

The artifact Worker loads ``markdown-it`` from ``/lib/``. Generated pages load ``highlight.js`` from
``/lib/``. Both moved off versions with open denial-of-service advisories. These tests pin the new
versions and the byte hashes, keep the old highlight.js files known to the export (a stored page
loads them), and tie the inventory note to the pin of ``scripts/verify_share_envelope.py``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from scripts import verify_share_envelope

from personal_agent.tools import artifact_tools

_ROOT = Path(__file__).resolve().parents[2]
_MANIFEST = json.loads((_ROOT / "config" / "artifact_lib_manifest.json").read_text("utf-8"))
_MAP = json.loads((_ROOT / "config" / "artifact_lib_substitution_map.json").read_text("utf-8"))
_INVENTORY = yaml.safe_load((_ROOT / "config" / "third_party_inventory.yaml").read_text("utf-8"))

# SHA-384 of the files of the npm packages, as published (see the ticket FRE-1939).
_HLJS_NEW = "11.13.0"
_HLJS_OLD = "11.9.0"
_HLJS_JS_SRI = "sha384-UMsiOjbmGv1ol2vjUtOTDPN71jmOgxg9XMx1COgalJlvYvOoWBCdSHphcif+1FuY"
_HLJS_CSS_SRI = "sha384-wH75j6z1lH97ZOpMOInqhgKzFkAInZPPSPlZpYKYTOqsaizPvhQZmAtLcPKXpLyH"
_HLJS_OLD_JS_SRI = "sha384-F/bZzf7p3Joyp5psL90p/p89AZJsndkSoGwRpXcZhleCWhd8SnRuoYo4d0yirjJp"


def _version(path: str) -> tuple[int, ...]:
    match = re.search(r"@(\d+(?:\.\d+)*)/", path)
    assert match, path
    return tuple(int(part) for part in match.group(1).split("."))


def _map_entry(lib_path: str) -> dict[str, object]:
    found = [e for e in _MAP["entries"] if e["lib_path"] == lib_path]
    assert len(found) == 1, lib_path
    return found[0]  # type: ignore[no-any-return]


def test_markdown_parser_pin_is_past_the_output_amplification_advisory() -> None:
    """GHSA-jhpg-x5vq-g93g: 15.0.x renders crafted Markdown into a thrown error. 15.1.0 fixes it."""
    path = verify_share_envelope.MARKDOWN_IT_LIB_PATH
    assert path.startswith("lib/markdown-it@")
    assert (15, 1, 0) <= _version(path) < (16,)
    assert re.fullmatch(r"sha384-[A-Za-z0-9+/]{64}", verify_share_envelope.MARKDOWN_IT_SRI)


def test_inventory_note_of_the_markdown_parser_names_the_pinned_path_and_hash() -> None:
    entry = next(e for e in _INVENTORY["components"] if e["id"] == "markdown-it-artifact-worker")
    assert verify_share_envelope.MARKDOWN_IT_LIB_PATH in entry["reference"]
    assert verify_share_envelope.MARKDOWN_IT_SRI in entry["reference"]
    version = ".".join(str(p) for p in _version(verify_share_envelope.MARKDOWN_IT_LIB_PATH))
    assert entry["version"] == version


def test_manifest_serves_the_patched_highlightjs() -> None:
    paths = [a["path"] for a in _MANIFEST["assets"] if a["name"] == "highlightjs"]
    assert sorted(paths) == [
        f"highlightjs@{_HLJS_NEW}/github-dark.min.css",
        f"highlightjs@{_HLJS_NEW}/highlight.min.js",
    ]


def test_map_pins_the_patched_highlightjs_bytes_with_a_cdn_twin_of_the_same_version() -> None:
    js = _map_entry(f"lib/highlightjs@{_HLJS_NEW}/highlight.min.js")
    css = _map_entry(f"lib/highlightjs@{_HLJS_NEW}/github-dark.min.css")
    assert js["sri"] == _HLJS_JS_SRI
    assert css["sri"] == _HLJS_CSS_SRI
    assert js["public_cdn_url"] == (
        f"https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@{_HLJS_NEW}/highlight.min.js"
    )
    assert css["public_cdn_url"] == (
        f"https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@{_HLJS_NEW}/styles/github-dark.min.css"
    )


def test_map_keeps_the_old_highlightjs_for_stored_artifacts() -> None:
    """Published pages load 11.9.0. Without these entries a share or an export fails closed."""
    js = _map_entry(f"lib/highlightjs@{_HLJS_OLD}/highlight.min.js")
    _map_entry(f"lib/highlightjs@{_HLJS_OLD}/github-dark.min.css")
    assert js["sri"] == _HLJS_OLD_JS_SRI
    assert all(
        not a["path"].startswith(f"highlightjs@{_HLJS_OLD}/") for a in _MANIFEST["assets"]
    ), "the manifest holds only the current version"


def test_generation_prompt_loads_the_patched_highlightjs_only() -> None:
    prompt = artifact_tools._html_generation_system_prompt()
    assert f"/lib/highlightjs@{_HLJS_NEW}/highlight.min.js" in prompt
    assert f"/lib/highlightjs@{_HLJS_NEW}/github-dark.min.css" in prompt
    assert f"highlightjs@{_HLJS_OLD}" not in prompt
