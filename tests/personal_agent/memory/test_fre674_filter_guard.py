"""FRE-674: every method of ``memory/service.py`` that reads a Turn, Session or Entity uses the filter.

``_build_visibility_filter`` is the single gate of the read side. This test reads the source with
``ast`` and lists each method whose text matches a Turn, Session or Entity node pattern and does
not call the filter. Every such method must be in the allow-list below, with the reason. A new
method that reads these labels and is in neither place fails the test, so a new read path cannot
skip the gate unnoticed.

A method is allowed for one of four reasons only:
* ``write``: it writes the node, it does not return its content to a caller;
* ``index``: it builds or checks an index, it reads no content;
* ``by-id``: it takes ids (or a filter) from a result that a filtered read gave to the caller;
* ``owner-edge``: it reads edges of the Person node of the user (stances), so the user is the key.

The seeded negative: an allow-list entry for a method that does not exist fails the test too.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SERVICE = Path(__file__).resolve().parents[3] / "src" / "personal_agent" / "memory" / "service.py"
_NODE = re.compile(r"\(\w*:(Turn|Session|Entity)\b")
_GATES = ("_build_visibility_filter", "_build_entity_read_filter")

ALLOWED: dict[str, str] = {
    "_build_structural_arm_query": "by-id: builds a query to which the caller adds the filter",
    "turn_exists": "by-id: a yes/no for one turn id of the writer, no content",
    "existing_turn_ids": "by-id: a yes/no for turn ids of the consolidation, no content",
    "write_facts": "write",
    "create_conversation": "write",
    "create_session": "write",
    "write_session_digest": "write",
    "mark_session_projection_clean": "write",
    "record_session_summary_failure": "write",
    "find_dirty_idle_sessions": "by-id: the sweep reads ids of its own sessions, returns no content",
    "link_session_turns": "write",
    "create_entity": "write",
    "_backfill_entity_embeddings": "write",
    "assert_stance": "owner-edge: writes on the Person node of the user",
    "query_stance_history": "owner-edge: starts at the Person node of the user",
    "query_current_stances": "owner-edge: starts at the Person node of the user",
    "ensure_vector_index": "index",
    "ensure_fulltext_index": "index",
    "ensure_message_fulltext_index": "index",
    "ensure_entity_class_index": "index",
    "ensure_turn_user_id_index": "index",
    "ensure_session_id_index": "index",
    "ensure_turn_session_id_index": "index",
    "bootstrap_owner_identity": "write",
    "_write_turn_place": "write",
    "create_relationship": "write",
    "fetch_turn_discusses_relationship_element_ids": "by-id: ids of a result already filtered",
    "_collect_discusses_relationship_element_ids_for_memory_query": (
        "by-id: ids of a result already filtered"
    ),
    "get_turn_places": "by-id: ids of a result already filtered",
    "promote_entity": "write",
    "get_promotion_candidates": "by-id: the consolidation sweep, returns names for promotion only",
}


def _unfiltered_methods() -> dict[str, list[str]]:
    source = SERVICE.read_text()
    lines = source.splitlines()
    found: dict[str, list[str]] = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = "\n".join(lines[node.lineno - 1 : node.end_lineno])
            labels = sorted(set(_NODE.findall(body)))
            if labels and not any(g in body for g in _GATES):
                found[node.name] = labels
    return found


def test_no_method_reads_turns_sessions_or_entities_without_the_filter() -> None:
    unknown = {n: lab for n, lab in _unfiltered_methods().items() if n not in ALLOWED}
    assert not unknown, (
        "These methods of memory/service.py touch Turn/Session/Entity nodes and do not call "
        "_build_visibility_filter. Use the filter, or add the method to ALLOWED with the reason "
        f"(write, index, by-id, owner-edge): {unknown}"
    )


def test_the_allow_list_has_no_entry_for_a_method_that_uses_the_filter_or_is_gone() -> None:
    found = _unfiltered_methods()
    stale = sorted(n for n in ALLOWED if n not in found)
    assert not stale, (
        f"Remove these from ALLOWED (they use the filter now, or no longer exist): {stale}"
    )


# The second guard (the review of FRE-674): a method that returns the description of an entity
# must route it through ``_entity_description_expr`` or ``_entity_view`` (the description of an
# entity belongs to a mark, and a user with a right to the name only does not read it). A method
# that calls an index (``queryNodes``) must call a gate in its own body, unless the caller passes
# the fragment in.
_RAW_DESCRIPTION = re.compile(r"\b(?:e|node)\.description\b")
_DESCRIPTION_GATES = ("_entity_description_expr", "_entity_view")
RAW_DESCRIPTION_ALLOWED: dict[str, str] = {
    "create_entity": "write",
    "_backfill_entity_embeddings": "write: re-embeds the description of the mark of the entity",
    "get_promotion_candidates": "by-id: the consolidation sweep, returns names for promotion only",
}
INDEX_ALLOWED: dict[str, str] = {
    "_dense_vector_search_ranked": "the caller passes the visibility fragment in",
}


def _methods(pattern: re.Pattern[str], gates: tuple[str, ...]) -> set[str]:
    source = SERVICE.read_text()
    lines = source.splitlines()
    hits: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = "\n".join(lines[node.lineno - 1 : node.end_lineno])
            if pattern.search(body) and not any(g in body for g in gates):
                hits.add(node.name)
    return hits


def test_no_method_returns_a_raw_entity_description() -> None:
    unknown = _methods(_RAW_DESCRIPTION, _DESCRIPTION_GATES) - set(RAW_DESCRIPTION_ALLOWED)
    assert not unknown, (
        "These methods read e.description / node.description without _entity_description_expr "
        f"or _entity_view. Use one of them, or add the method to RAW_DESCRIPTION_ALLOWED: {unknown}"
    )


def test_no_method_calls_an_index_without_a_gate() -> None:
    unknown = _methods(re.compile(r"\.queryNodes\("), _GATES) - set(INDEX_ALLOWED)
    assert not unknown, f"These methods call an index without a visibility gate: {unknown}"


def test_the_guard_sees_a_method_that_skips_the_filter() -> None:
    """Seeded negative: the scan flags a method that reads a Turn without the filter."""
    bad = 'async def leak(self):\n    await s.run("MATCH (t:Turn) RETURN t")\n'
    good = (
        "async def ok(self):\n    frag, p = _build_visibility_filter('t', None, False)\n"
        '    await s.run("MATCH (t:Turn) WHERE " + frag)\n'
    )
    for text, flagged in ((bad, True), (good, False)):
        func = ast.parse(text).body[0]
        body = text
        hit = bool(_NODE.findall(body)) and "_build_visibility_filter" not in body
        assert hit is flagged, func
