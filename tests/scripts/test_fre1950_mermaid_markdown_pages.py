# ruff: noqa: D103
"""FRE-1950: a Markdown artifact page draws its mermaid blocks.

The page server is in the private infrastructure repository. This repository holds the pin of
the Mermaid file that the page loads from ``/lib/``, the inventory entry that the library watch
reads, the ADR note and the text that Seshat reads about where a diagram draws. These tests tie
them together: the page file has the version of the PWA (the same drawing in both places), and the
text of the skill names the three places that draw a diagram.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from scripts import verify_share_envelope

_ROOT = Path(__file__).resolve().parents[2]
_INVENTORY = yaml.safe_load((_ROOT / "config" / "third_party_inventory.yaml").read_text("utf-8"))
_SKILL = (_ROOT / "skills" / "mermaid-diagrams" / "SKILL.md").read_text("utf-8")
_ADR = (
    _ROOT / "docs" / "architecture_decisions" / "ADR-0089-artifact-execution-security-model.md"
).read_text("utf-8")
_PWA = json.loads((_ROOT / "seshat-pwa" / "package.json").read_text("utf-8"))


def _path_version(path: str) -> str:
    match = re.search(r"@(\d+(?:\.\d+)*)/", path)
    assert match, path
    return match.group(1)


def test_page_file_has_the_version_of_the_pwa() -> None:
    """The look of a diagram is the same in the chat and on a page only when the version is."""
    assert _path_version(verify_share_envelope.MERMAID_LIB_PATH) == _PWA["dependencies"]["mermaid"]


def test_page_file_pin_is_a_sha384_of_the_prebuilt_browser_file() -> None:
    assert verify_share_envelope.MERMAID_LIB_PATH.endswith("/mermaid.min.js")
    assert re.fullmatch(r"sha384-[A-Za-z0-9+/]{64}", verify_share_envelope.MERMAID_SRI)


def test_page_file_is_not_offered_to_agent_built_pages() -> None:
    """It is in the Markdown page only. The toolkit manifest lists what an HTML page may load."""
    manifest = json.loads((_ROOT / "config" / "artifact_lib_manifest.json").read_text("utf-8"))
    assert not [a for a in manifest["assets"] if a["name"] == "mermaid"]


def test_library_watch_reads_the_page_file() -> None:
    entry = next(e for e in _INVENTORY["components"] if e["id"] == "mermaid-artifact-worker")
    assert verify_share_envelope.MERMAID_LIB_PATH in entry["reference"]
    assert verify_share_envelope.MERMAID_SRI in entry["reference"]
    assert entry["version"] == _path_version(verify_share_envelope.MERMAID_LIB_PATH)
    assert entry["status"] == "not_in_repo"
    assert entry["upstream"]["github"] == "mermaid-js/mermaid"
    assert entry["upstream"]["track"] == "mermaid@11."


def test_skill_names_the_three_places_that_draw_a_diagram() -> None:
    """Criteria 6 and 8: Seshat knows that a diagram draws in the chat, in an HTML page and in a Markdown page."""
    section = _SKILL.split("## Where a diagram draws", 1)[1].split("\n## ", 1)[0]
    for place in ("chat", "HTML page", "Markdown page"):
        assert place in section, place
    assert "```mermaid" in section
    assert "does not depend on the interface" in section


def test_skill_keeps_the_rules_that_hold_in_all_three_places() -> None:
    section = _SKILL.split("## Where a diagram draws", 1)[1].split("\n## ", 1)[0]
    assert "%%{init" in section
    assert "source text" in section


def test_adr_note_names_the_file_the_check_and_the_audit_of_the_bundle() -> None:
    note = _ADR.split("Note (2026-12-23, FRE-1950)", 1)[1].split("\n### ", 1)[0]
    assert verify_share_envelope.MERMAID_LIB_PATH in note
    assert "GHSA-mc5p-3gj7-h877" in note
    assert "securityLevel" in note
    assert "unsafe-eval" in note
