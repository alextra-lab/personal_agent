"""A marker that resolves to a real web source becomes a link (FRE-442).

Owner decision, 2026-10-23: a marker becomes a link when it resolves in this turn's
registry to a source with a web URL. The link shows where a claim came from. It does not
certify the claim. Every other marker is stripped exactly as before.
"""

from __future__ import annotations

import json
import re

from personal_agent.grounding.citations import CITATION_MARKER_PATTERN, link_citation_markers
from personal_agent.grounding.source_registry import (
    RegisteredSource,
    RetrievedToolResult,
    SourceKind,
    SourceRegistry,
)

TURN = "trace-links-0001"
PAGE = "https://www.example.com/paris"


def _registry_with(url: str) -> tuple[SourceRegistry, str]:
    """A registry holding one fetched page whose referent is ``url``."""
    registry = SourceRegistry(turn_id=TURN)
    registration = registry.register_tool_result(
        tool_name="fetch_url",
        arguments={"url": url},
        content="Paris counts 2,100,000 residents.",
    )
    assert registration.source is not None
    return registry, registration.source.identifier


def test_a_resolved_web_source_becomes_a_link_named_by_its_host() -> None:
    """The positive control: the reader gets a clickable link to the page."""
    registry, ident = _registry_with(PAGE)

    linked = link_citation_markers(f"Paris has 2.1 million residents [{ident}].", registry)

    assert linked == f"Paris has 2.1 million residents ([example.com](<{PAGE}>))."


def test_an_unresolved_marker_is_stripped_with_no_link() -> None:
    """The seeded negative: a well-formed identifier this turn never minted."""
    registry, _ = _registry_with(PAGE)
    stale = "S9@0123456789abcdef"

    linked = link_citation_markers(f"Paris has 2.1 million residents [{stale}].", registry)

    assert linked == "Paris has 2.1 million residents."


def test_a_source_with_no_referent_is_stripped_with_no_link() -> None:
    """A primary ``web_search`` source is a result set: it has no single URL to link."""
    registry = SourceRegistry(turn_id=TURN)
    registration = registry.register_tool_result(
        tool_name="web_search",
        arguments={"query": "paris population"},
        content=json.dumps({"results": [{"url": PAGE, "snippet": "2.1 million"}]}),
    )
    assert registration.source is not None and registration.source.referent is None

    linked = link_citation_markers(
        f"About 2.1 million [{registration.source.identifier}].", registry
    )

    assert linked == "About 2.1 million."


def test_a_worker_finding_source_links_to_its_own_url() -> None:
    """A sub-agent finding carries its ``source_url`` as the referent."""
    registry = SourceRegistry(turn_id=TURN)
    registration = registry.register_worker_finding(
        source_url=PAGE,
        retrieved=(
            RetrievedToolResult(
                tool_name="web_search",
                arguments={"query": "paris population"},
                content=json.dumps({"results": [{"url": PAGE, "snippet": "2.1 million"}]}),
            ),
        ),
    )
    assert registration.source is not None

    linked = link_citation_markers(
        f"About 2.1 million [{registration.source.identifier}].", registry
    )

    assert linked == f"About 2.1 million ([example.com](<{PAGE}>))."


def test_no_raw_marker_survives_linking() -> None:
    """Linked or stripped, the output carries no marker at all."""
    registry, ident = _registry_with(PAGE)
    text = f"A [{ident}]. B [S2@fedcba9876543210]. C [{ident}]."

    linked = link_citation_markers(text, registry)

    assert CITATION_MARKER_PATTERN.search(linked) is None
    assert linked.count(f"(<{PAGE}>)") == 2


def test_a_non_web_scheme_is_never_linked() -> None:
    """Only http and https become links: ``javascript:`` and ``file:`` are stripped."""
    for url in ("javascript:alert(1)", "file:///etc/passwd", "ftp://example.com/x"):
        registry, ident = _registry_with(url)

        linked = link_citation_markers(f"Claim [{ident}].", registry)

        assert linked == "Claim.", url


def test_a_url_that_could_break_the_markdown_is_not_linked() -> None:
    """Unsafe destinations, credentials and non-DNS hosts are stripped, never linked."""
    for url in (
        "https://example.com/a b",
        "https://example.com/<x>",
        "https://exa mple.com/",
        "https://user:secret@example.com/x",
        "https://[::1]/x",
    ):
        registry, ident = _registry_with(url)

        linked = link_citation_markers(f"Claim [{ident}].", registry)

        assert linked == "Claim.", url


def test_a_pipe_in_the_url_is_encoded_so_a_table_cell_survives() -> None:
    """GFM splits a table cell on ``|`` even inside a link destination."""
    url = "https://example.com/search?q=a|b"
    registry, ident = _registry_with(url)

    linked = link_citation_markers(f"| fare | [{ident}] |", registry)

    assert "|b" not in linked
    assert "https://example.com/search?q=a%7Cb" in linked
    assert linked.count("|") == 3


def test_code_indentation_is_untouched() -> None:
    """The repair stays local to each marker, as ``strip_citation_markers`` requires."""
    registry, ident = _registry_with(PAGE)
    code = "def f():\n    if x:\n        return 1"

    linked = link_citation_markers(f"{code}\n\nPopulation [{ident}].", registry)

    assert linked.startswith(code)


def test_a_cited_primary_search_entry_renders_a_link_and_an_unminted_marker_is_stripped() -> None:
    """FRE-1662 AC-4: a primary ``web_search`` entry is a source with its own url.

    The positive control links the entry the reply cites. The seeded negative is a
    well-formed marker this turn never minted, which stays stripped.
    """
    registry = SourceRegistry(turn_id=TURN)
    registration = registry.register_result_entry(
        tool_name="web_search",
        arguments={"query": "paris population"},
        entry={"title": "Paris", "url": PAGE, "snippet": "2.1 million residents."},
    )
    assert registration.source is not None
    ident = registration.source.identifier
    stale = "S9@0123456789abcdef"

    linked = link_citation_markers(
        f"Paris has 2.1 million residents [{ident}]. It is the capital [{stale}].", registry
    )

    assert linked == (
        f"Paris has 2.1 million residents ([example.com](<{PAGE}>)). It is the capital."
    )


# ── Broken markers: wrong hex length (FRE-1873) ─────────────────────────────────────


def test_a_wrong_length_marker_with_a_matching_prefix_links_to_its_source() -> None:
    """The index names a source of this turn and the hex is a prefix of its digest."""
    registry, ident = _registry_with(PAGE)
    index, digest = ident.removeprefix("S").split("@")

    shorter = link_citation_markers(f"Claim [S{index}@{digest[:11]}].", registry)
    longer = link_citation_markers(f"Claim [S{index}@{digest}{digest[:4]}].", registry)

    expected = f"Claim ([example.com](<{PAGE}>))."
    assert shorter == expected
    assert longer == expected


def test_a_wrong_length_marker_that_does_not_match_a_source_is_removed() -> None:
    """The index alone never links: a wrong digest, a wrong index, or no source at all."""
    registry, ident = _registry_with(PAGE)
    index, digest = ident.removeprefix("S").split("@")
    wrong_digest = "0" * 11 if not digest.startswith("0" * 11) else "f" * 11

    for broken in (
        f"[S{index}@{wrong_digest}]",
        f"[S9@{digest[:11]}]",
        f"[S0{index}@{digest[:11]}]",
        "[S31@11319d1ee56]",
    ):
        assert link_citation_markers(f"Claim {broken}.", registry) == "Claim.", broken


def test_exact_markers_keep_their_behavior() -> None:
    """An exact marker still links, and an unminted exact marker is still removed."""
    registry, ident = _registry_with(PAGE)

    linked = link_citation_markers(f"A [{ident}]. B [S9@0123456789abcdef].", registry)

    assert linked == f"A ([example.com](<{PAGE}>)). B."


# ── A bracket that holds several markers (FRE-1932) ─────────────────────────────────

# The two strings the owner saw in one answer (trace 5b820499).
GROUP_A = "[S13@984419258404c46f, S17@d0a1da2c33d54ec2]"
GROUP_B = "[S15@856d5c220d58ca77, S17@d0a1da2c33d54ec2]"
PAGE_ONE = "https://www.cdc.gov/a"
PAGE_TWO = "https://www.who.int/b"
PAGE_THREE = "https://www.cdc.gov/c"


def _registry_for_group_strings() -> SourceRegistry:
    """A registry that resolves the identifiers of the owner's grouped brackets.

    The registry mints its own digests, so the sources are seeded under the observed
    identifiers directly.
    """
    registry = SourceRegistry(turn_id=TURN)
    for identifier, url in (
        ("S13@984419258404c46f", PAGE_ONE),
        ("S15@856d5c220d58ca77", PAGE_TWO),
        ("S17@d0a1da2c33d54ec2", PAGE_THREE),
    ):
        source = RegisteredSource(
            identifier=identifier,
            kind=SourceKind.TOOL,
            label=url,
            content=f"Page {url}",
            origin="fetch_url",
            referent=url,
        )
        registry._sources.append(source)
        registry._by_identifier[identifier] = source
    return registry


def test_the_owners_grouped_brackets_become_links_and_no_identifier_remains() -> None:
    """FRE-1932 AC-1: each resolving marker in a bracket becomes its own link."""
    registry = _registry_for_group_strings()

    linked = link_citation_markers(f"Claim one {GROUP_A}. Claim two {GROUP_B}.", registry)

    assert linked == (
        "Claim one ([cdc.gov](<https://www.cdc.gov/a>)) ([cdc.gov](<https://www.cdc.gov/c>)). "
        "Claim two ([who.int](<https://www.who.int/b>)) ([cdc.gov](<https://www.cdc.gov/c>))."
    )
    assert re.search(r"S\d+@", linked) is None


def test_a_group_with_one_unresolved_marker_links_the_other_and_leaves_no_residue() -> None:
    """FRE-1932 AC-2: the unresolved marker is removed, with no bracket, comma or doubled space."""
    registry, ident = _registry_with(PAGE)
    stale = "S9@0123456789abcdef"

    for text in (f"Claim [{ident}, {stale}].", f"Claim [{stale}; {ident}]."):
        assert link_citation_markers(text, registry) == f"Claim ([example.com](<{PAGE}>))."

    assert link_citation_markers(f"A [{stale}, {stale}] b, c.", registry) == "A b, c."
    assert link_citation_markers(f"A [{stale},{ident}] b.", registry) == (
        f"A ([example.com](<{PAGE}>)) b."
    )


def test_a_wrong_length_marker_inside_a_group_follows_the_single_marker_rules() -> None:
    """FRE-1932: a broken marker in a group links on a proven prefix, else is removed."""
    registry, ident = _registry_with(PAGE)
    index, digest = ident.removeprefix("S").split("@")

    linked = link_citation_markers(f"Claim [S{index}@{digest[:11]}, S31@11319d1ee56].", registry)

    assert linked == f"Claim ([example.com](<{PAGE}>))."
