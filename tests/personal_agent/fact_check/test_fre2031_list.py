"""FRE-2031: the list of statements of a whole answer, its sections, its order and its cap. Invented text only.

No database, no network. Each test names the acceptance criterion of the ticket that it proves.
"""

# ruff: noqa: D103

from __future__ import annotations

import json

import pytest

from personal_agent.fact_check import pipeline
from personal_agent.fact_check.pipeline import (
    SECTION_CHARS,
    SHORT_CHARS,
    Statement,
    apply_same,
    guard_statements,
    list_statements,
    merge_lists,
    parse_same,
    parse_split,
    split_sections,
    statement_cap,
)
from tests.personal_agent.fact_check.fakes import FakeModel, prompt_text


def _entry(text: str, level: str, quote: str | None = None) -> dict[str, str]:
    return {"statement": text, "quote": quote or text, "relevance": level}


def _json(main: dict[str, str] | None, *facts: dict[str, str]) -> str:
    return json.dumps({"main": main, "facts": list(facts)})


# -- the cap grows with the text (criterion 1, criterion 5) --------------------------------------------------------


@pytest.mark.parametrize(
    ("chars", "ceiling", "expected"),
    [
        (0, 12, 3),
        (999, 12, 3),
        (1_000, 12, 4),
        (4_500, 12, 7),
        (9_687, 12, 12),  # the first real answer of the owner
        (30_000, 12, 12),
        (9_687, 5, 5),
        (500, 2, 2),  # a ceiling under 3 holds for a short answer too
    ],
)
def test_the_cap_is_three_and_one_more_for_each_thousand_characters(
    chars: int, ceiling: int, expected: int
) -> None:
    assert statement_cap(chars, ceiling) == expected


# -- sections ----------------------------------------------------------------------------------------------------


def test_a_short_answer_is_one_section() -> None:
    answer = "A short answer.\n\nWith two paragraphs."
    assert split_sections(answer) == [answer]


def test_a_long_answer_is_cut_at_blank_lines_into_pieces_of_the_answer() -> None:
    paragraphs = [
        f"## Part {n}\n\n" + ("Invented sentence number one. " * 40).strip() for n in range(12)
    ]
    answer = "\n\n".join(paragraphs)
    assert len(answer) > SHORT_CHARS
    sections = split_sections(answer)
    assert len(sections) > 1
    assert all(len(s) <= SECTION_CHARS for s in sections)
    assert all(s in answer for s in sections), "a quote must be found in its section"
    joined = "\n".join(sections)
    assert all(paragraph in joined or paragraph in answer for paragraph in paragraphs)
    for n in range(12):
        assert f"## Part {n}" in joined, "no paragraph is lost"


def test_a_paragraph_longer_than_a_section_is_cut_after_a_sentence() -> None:
    answer = "One sentence of the long paragraph. " * 300
    sections = split_sections(answer)
    assert len(sections) >= 3
    assert all(len(s) <= SECTION_CHARS for s in sections)
    assert all(s.rstrip().endswith(".") for s in sections)


def test_only_the_first_sixteen_thousand_characters_are_read() -> None:
    sections = split_sections(("A paragraph of invented text.\n\n") * 2_000)
    assert sum(len(s) for s in sections) <= pipeline.MAX_ANSWER_CHARS


# -- the list (criterion 1: more than 3 for a long answer, no more for a short one) ----------------------------


@pytest.mark.asyncio
async def test_a_short_answer_costs_one_call_and_keeps_the_order_main_core_act_detail() -> None:
    answer = (
        "Alpha fact here today. Beta fact here today. Gamma fact here today. Delta fact here today."
    )
    model = FakeModel(
        listing=_json(
            _entry("Alpha is true.", "core", "Alpha fact here today."),
            _entry("Delta is true.", "detail", "Delta fact here today."),
            _entry("Gamma is true.", "act", "Gamma fact here today."),
            _entry("Beta is true.", "core", "Beta fact here today."),
        )
    )
    found = await list_statements(model, "A question?", answer)
    assert [c[0] for c in model.chats] == [prompt_text("list.txt")], "one call, and no dedupe call"
    assert [(s.statement, s.main, s.relevance) for s in found] == [
        ("Alpha is true.", True, "core"),
        ("Beta is true.", False, "core"),
        ("Gamma is true.", False, "act"),
        ("Delta is true.", False, "detail"),
    ]


@pytest.mark.asyncio
async def test_a_long_answer_is_listed_by_section_then_deduplicated_with_one_more_call() -> None:
    answer = "\n\n".join(f"Paragraph {n} says that fact number {n} holds. " * 60 for n in range(6))
    sections = split_sections(answer)
    assert len(sections) >= 2

    def listing(user: str) -> str:
        part = int(user.split("<part>")[1].split(" of")[0])
        main = _entry("The main claim holds.", "core", "Paragraph 0 says") if part == 1 else None
        return _json(
            main,
            _entry(f"Fact {part} holds.", "act", f"Paragraph {part} says"),
            _entry("A repeated fact holds.", "act", "repeated quote"),
        )

    model = FakeModel(listing=listing, dedupe='{"same": []}')
    found = await list_statements(model, "A question?", answer)
    prompts = [c[0] for c in model.chats]
    assert prompts.count(prompt_text("list.txt")) == len(sections)
    assert prompts.count(prompt_text("dedupe.txt")) == 1 and prompts[-1] == prompt_text(
        "dedupe.txt"
    )
    texts = [s.statement for s in found]
    assert texts[0] == "The main claim holds." and found[0].main
    assert texts.count("A repeated fact holds.") == 1, "the same fact is listed once"
    assert len(found) > 3, "a long answer holds more than 3 statements"
    assert all("<part>" in c[1] for c in model.chats if c[0] == prompt_text("list.txt"))


@pytest.mark.asyncio
async def test_the_main_claim_is_taken_from_the_first_section_only() -> None:
    answer = "\n\n".join("A paragraph of invented text that goes on. " * 40 for _ in range(6))

    def listing(user: str) -> str:
        return _json(_entry("A claim that says it is the main one.", "core", f"part {user[-40:]}"))

    found = await list_statements(FakeModel(listing=listing), "Q?", answer)
    assert sum(s.main for s in found) == 1


# -- no duplicate (criterion 2) ------------------------------------------------------------------------------


def test_the_same_quote_or_the_same_words_and_numbers_is_one_statement() -> None:
    a = Statement("The bridge fell on 9 March 1911.", "the bridge fell", False, "act")
    same_words = Statement(
        "On 9 March 1911 the bridge fell.", "other quote entirely here", False, "core"
    )
    same_quote = Statement("A different text.", "the bridge fell", False, "detail")
    other_number = Statement(
        "The bridge fell on 10 March 1911.", "third quote of the answer", False, "act"
    )
    merged = merge_lists([[a], [same_words, same_quote, other_number]], "")
    assert {s.statement for s in merged} == {
        "The bridge fell on 9 March 1911.",
        "The bridge fell on 10 March 1911.",
    }
    first = next(s for s in merged if "9 March" in s.statement)
    assert first.relevance == "core", "the twin keeps the higher relevance"


def test_two_claims_that_differ_in_one_word_are_two_statements() -> None:
    one = Statement("The first claim stands here.", "first claim", False, "act")
    two = Statement("The second claim stands here.", "second claim", False, "act")
    assert len(merge_lists([[one, two]], "")) == 2


def test_the_dedupe_groups_are_read_and_applied_but_a_wild_group_is_not_believed() -> None:
    s = [Statement(f"Fact {n}.", f"q{n}", n == 1, "act") for n in range(1, 7)]
    assert parse_same('{"same": [[2, 4], [9, 1], [3]]}', 6) == [[2, 4]]
    assert parse_same("not json", 6) == []
    kept = apply_same(s, [[2, 4]])
    assert [x.statement for x in kept] == ["Fact 1.", "Fact 2.", "Fact 3.", "Fact 5.", "Fact 6."]
    assert apply_same(s, [[1, 2, 3, 4]]) == s, (
        "a group of more than half of the list changes nothing"
    )


def test_the_list_prompt_names_what_is_left_out() -> None:
    text = prompt_text("list.txt")
    for word in (
        "opinions",
        "definitions",
        "common knowledge",
        "the same fact a second time",
        "many voices",
    ):
        assert word in text


# -- the reading of the answer of the model ------------------------------------------------------------------


def test_a_missing_or_unknown_relevance_reads_act_and_the_split_has_none() -> None:
    raw = _json(
        {"statement": "Main one.", "quote": "main quote", "relevance": "CORE"},
        {"statement": "Odd one.", "quote": "odd quote", "relevance": "huge"},
        {"statement": "No level.", "quote": "none quote"},
    )
    assert [s.relevance for s in parse_split(raw, limit=9, relevance=True)] == [
        "core",
        "act",
        "act",
    ]
    assert [s.relevance for s in parse_split(raw)] == [None, None, None]
    later = parse_split(raw, limit=9, relevance=True, main=False)
    assert not any(s.main for s in later)


# -- the privacy guard stays for each statement, before any query (criterion 2) -------------------------------


@pytest.mark.asyncio
async def test_the_guard_asks_about_each_statement_in_order_until_the_cap_passed() -> None:
    model = FakeModel(private_words=("my sister",))
    listed = [
        Statement("My sister is ill.", "q1", False, "core"),
        Statement("Paris is in France.", "q2", False, "core"),
        Statement("Rome is in Italy.", "q3", False, "act"),
        Statement("Oslo is in Norway.", "q4", False, "act"),
    ]
    guarded = await guard_statements(model, listed, 0.3, 2)
    assert [s.statement for s in guarded.private] == ["My sister is ill."]
    assert [s.statement for s in guarded.kept] == ["Paris is in France.", "Rome is in Italy."]
    assert [s.statement for s in guarded.rest] == ["Oslo is in Norway."]
    assert model.privates == ["My sister is ill.", "Paris is in France.", "Rome is in Italy."]


@pytest.mark.asyncio
async def test_the_guard_fails_closed() -> None:
    model = FakeModel(private_error=RuntimeError("no answer"))
    with pytest.raises(RuntimeError):
        await guard_statements(model, [Statement("A claim.", "q", False, "act")], 0.3, 3)
