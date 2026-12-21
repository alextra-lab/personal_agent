"""Citation markers never survive past verification (ADR-0138 D3(a), FRE-1282).

Markers are protocol, not content. They must not reach the reader, and — because the
delivered reply is what ``capture.py`` persists and what entity extraction later reads —
they must not reach storage either, where a turn-scoped identifier would resolve to
nothing on a later turn and manufacture a refusal.
"""

from __future__ import annotations

from personal_agent.grounding.citations import (
    CITATION_MARKER_PATTERN,
    count_near_miss_markers,
    find_malformed_markers,
    parse_citations,
    strip_citation_markers,
)
from personal_agent.grounding.source_registry import SourceRegistry

TURN = "trace-strip-0001"


def _identifier() -> str:
    """One real identifier, minted the way the turn path mints them."""
    registry = SourceRegistry(turn_id=TURN)
    registry.register_tool_result(
        tool_name="fetch_url",
        arguments={"url": "https://example.com/paris"},
        content="Paris counts 2,100,000 residents.",
    )
    return registry.sources()[0].identifier


def test_marker_is_removed_and_spacing_repaired() -> None:
    """The reader sees prose, not a hex identifier."""
    ident = _identifier()
    text = f"Paris has 2.1 million residents [{ident}]."

    assert strip_citation_markers(text) == "Paris has 2.1 million residents."


def test_every_marker_goes_including_adjacent_ones() -> None:
    """Two markers, including the multiply-bound shape, leave nothing behind."""
    ident = _identifier()
    text = f"Ortiz [{ident}] is better than Nardin [{ident}][{ident}]"

    stripped = strip_citation_markers(text)

    assert stripped == "Ortiz is better than Nardin"
    assert CITATION_MARKER_PATTERN.search(stripped) is None


def test_ordinary_bracketed_prose_survives() -> None:
    """``[see below]`` is writing, not a broken marker — stripping it would corrupt text."""
    text = "The guidance [see below] was revised."

    assert strip_citation_markers(text) == text


def test_stripping_a_marker_free_reply_changes_nothing_material() -> None:
    """The strip is a no-op on the overwhelmingly common shape."""
    text = "Here is a plan.\n\n- step one\n- step two"

    assert strip_citation_markers(text) == text


def test_stripped_text_carries_no_resolvable_citation() -> None:
    """The property that matters downstream: nothing left for a later turn to resolve.

    This is the outcome AC-6's storage hazard turns on, asserted directly rather than via
    the absence of a substring.
    """
    ident = _identifier()
    stripped = strip_citation_markers(f"Paris has 2.1 million residents [{ident}].")

    assert parse_citations(stripped).spans == ()


def test_indentation_and_hard_breaks_survive_the_strip() -> None:
    """Security-review finding: the repair must be local to each marker.

    A first version tidied globally — collapse space runs, rstrip each line — which
    flattened every indented code block, nested list and two-space hard break in every
    reply, in every mode, since the strip runs unconditionally. Whitespace is content in
    Markdown.
    """
    ident = _identifier()
    reply = (
        f"Here is the function [{ident}]:\n\n"
        "```python\n"
        "def f():\n"
        "    if x:\n"
        "        return 1\n"
        "```\n\n"
        "- outer\n"
        "  - nested\n"
        "line one  \n"
        "line two"
    )

    stripped = strip_citation_markers(reply)

    assert "    if x:" in stripped
    assert "        return 1" in stripped
    assert "  - nested" in stripped
    assert "line one  \n" in stripped
    assert stripped.startswith("Here is the function:")


# ── Broken markers: wrong hex length (FRE-1873) ─────────────────────────────────────

# The marker the owner saw: 11 hex characters where the registry mints 16.
BROKEN = "[S31@11319d1ee56]"


def test_a_wrong_length_marker_is_removed_with_its_leading_space() -> None:
    """FRE-1873 AC-1: no raw marker reaches the owner, and no double space is left."""
    text = f"Morning flight (Ryanair 07:40 or the TAP pattern {BROKEN})."

    stripped = strip_citation_markers(text)

    assert stripped == "Morning flight (Ryanair 07:40 or the TAP pattern)."
    assert "@" not in stripped

    mid = strip_citation_markers(f"Flights {BROKEN} are early.")
    assert mid == "Flights are early."
    assert "  " not in mid


def test_a_wrong_length_marker_is_found_with_index_and_length() -> None:
    """The finder reports what the log line needs, and nothing for an exact marker."""
    ident = _identifier()

    found = find_malformed_markers(f"A {BROKEN}. B [{ident}]. C [S2@abcd].")

    assert [(m.index, m.hex_length) for m in found] == [("31", 11), ("2", 4)]


def test_prose_brackets_stay_unchanged() -> None:
    """FRE-1873 AC-2: ``[see below]``, ``[1]`` and ``[S1]`` are prose, not broken markers."""
    for text in (
        "The guidance [see below] was revised.",
        "As shown in [1] and [S1] earlier.",
        "A handle [S1@ab] and a long run [S1@" + "a" * 33 + "] stay.",
        "Upper case [S1@ABCDEF12] stays.",
    ):
        assert strip_citation_markers(text) == text
        assert find_malformed_markers(text) == ()


# ── A bracket that holds several markers (FRE-1932) ─────────────────────────────────

GROUP_A = "[S13@984419258404c46f, S17@d0a1da2c33d54ec2]"
GROUP_B = "[S15@856d5c220d58ca77, S17@d0a1da2c33d54ec2]"


def test_a_grouped_bracket_is_removed_whole_on_the_strip_path() -> None:
    """FRE-1932 AC-3: with no registry, no identifier, bracket, comma or doubled space stays."""
    stripped = strip_citation_markers(f"Claim one {GROUP_A}. Claim two {GROUP_B}; three {GROUP_A}")

    assert stripped == "Claim one. Claim two; three"
    assert "@" not in stripped
    assert strip_citation_markers("a [S1@0123456789abcdef;S2@0123456789abcdef] b") == "a b"
    assert strip_citation_markers("a [S1@0123456789abcdef,S2@0123] b") == "a b"


def test_a_bracket_that_is_not_all_markers_stays_prose() -> None:
    """A comma list with a non-marker in it is ordinary text, as one such bracket was before."""
    text = "See [S1@0123456789abcdef, see below] and [S1@0123456789abcdef and S2@abcd]."

    assert strip_citation_markers(text) == text


def test_every_wrong_length_marker_in_a_group_is_found() -> None:
    """FRE-1873 logging still sees a broken marker that sits in a group."""
    found = find_malformed_markers(
        f"A [S31@11319d1ee56, S17@d0a1da2c33d54ec2, S2@abcd] b {GROUP_A}"
    )

    assert [(m.index, m.hex_length) for m in found] == [("31", 11), ("2", 4)]


def test_a_grouped_bracket_is_parsed_as_citations_not_near_misses() -> None:
    """FRE-1932 AC-4: each marker of the group cites the same span; none is a near-miss."""
    text = f"Claim one {GROUP_A}. Claim two {GROUP_B}."

    parsed = parse_citations(text)

    assert [(s.text, s.identifier) for s in parsed.spans] == [
        ("Claim one", "S13@984419258404c46f"),
        ("Claim one", "S17@d0a1da2c33d54ec2"),
        (". Claim two", "S15@856d5c220d58ca77"),
        (". Claim two", "S17@d0a1da2c33d54ec2"),
    ]
    assert parsed.violations == ()
    assert count_near_miss_markers(text) == 0
    assert count_near_miss_markers("A [S1@0123456789abcdef, S2@bad] b.") == 1
