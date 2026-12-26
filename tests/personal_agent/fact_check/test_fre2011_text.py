"""FRE-2011: the prompts, the quote position, the archive filter and the choice of passages."""

from __future__ import annotations

import hashlib
from datetime import date
from importlib import resources

import pytest

from personal_agent.fact_check import passages
from personal_agent.fact_check.quote import locate, spans, utf16_offset
from personal_agent.fact_check.slm import CRITERIA, INSTRUCTIONS

#: The hashes of the frozen prompt files of the study of FRE-2009 (``FROZEN.txt``).
FROZEN = {
    "split.txt": "372562de15b2e629e4560df32dc6e9141e43058e43cce81aad834d98b68a7b5e",
    "query.txt": "4ae0f463314c25ff98f1f4b830e947c9f707c603306e44d2a4f296b8c6ff55ae",
    "judge_chat_system.txt": "f25a41d3bc174627f2cd9cefbf6efaed23c74644ec19e5988ac9a675326a4079",
    "judge_chat_user.txt": "6c6a8faee93a3d2dc7b2d78cab101ad9a65ba60356fc2713516b50aa44998b2a",
}


@pytest.mark.parametrize("name", sorted(FROZEN))
def test_the_prompt_files_are_the_frozen_bytes(name: str) -> None:
    """A prompt is not changed by one character: its sha256 is the one of the study."""
    data = resources.files("personal_agent.fact_check").joinpath("prompts", name).read_bytes()
    assert hashlib.sha256(data).hexdigest() == FROZEN[name]


def test_the_decision_request_is_the_one_of_the_780_run() -> None:
    """Instructions and criteria, byte for byte."""
    assert INSTRUCTIONS == "Does the passage support the statement? Use only the passage."
    assert CRITERIA == {
        "supported": "The passage states or directly implies that the statement is true.",
        "contradicted": "The passage states something that shows that the statement is false.",
        "not_settled": "The passage does not give enough information to decide.",
    }


# -- the quote ----------------------------------------------------------------------------------------------


def test_a_quote_found_once_gets_a_position_on_the_stored_text() -> None:
    answer = "Paris is the capital of France. It lies on the Seine."
    start, end = locate(answer, "It lies on the Seine.") or (0, 0)
    assert answer[start:end] == "It lies on the Seine."


def test_the_span_covers_the_markdown_marks_of_the_stored_text() -> None:
    """The model drops ``**``; the span is read on the stored text, marks included."""
    answer = "He was born in **1644** in Aarhus, Denmark."
    start, end = locate(answer, "born in 1644 in Aarhus") or (0, 0)
    assert answer[start:end] == "born in **1644** in Aarhus"


def test_the_position_counts_utf16_units_after_an_emoji() -> None:
    """One emoji is two UTF-16 units but one code point: the app slices a JavaScript string."""
    answer = "\U0001f600 So **bold** words here and then the claim of the answer."
    start, end = locate(answer, "bold words here") or (0, 0)
    js = answer.encode("utf-16-le")
    assert js[start * 2 : end * 2].decode("utf-16-le") == "bold** words here"
    assert start == answer.index("bold") + 1  # one code point more in UTF-16
    assert utf16_offset("\U0001f600a", 2) == 3


def test_a_quote_found_twice_or_not_at_all_has_no_position() -> None:
    answer = "It is red. It is red. It is blue."
    assert locate(answer, "It is red.") is None
    assert locate(answer, "It is green.") is None
    assert locate(answer, "") is None
    assert len(spans(answer, "It is red.")) == 2


def test_the_form_of_quotes_dashes_and_spaces_does_not_count() -> None:
    answer = "L’eau  bout\nà 100 °C – au niveau de la mer."
    assert locate(answer, "L'eau bout à 100 °C - au niveau") is not None


# -- the passages -------------------------------------------------------------------------------------------------


def _hit(
    url: str, content: str, title: str = "T", published: str | None = None
) -> dict[str, str | None]:
    return {"title": title, "url": url, "content": content, "published_date": published}


STATEMENT = "The Sunwell Tower was finished in 1887."
QUERY = "Sunwell Tower completion year"
TEXT = "The Sunwell Tower was finished in 1887 after two years of work. " * 3


def test_archive_hosts_and_non_web_links_are_removed() -> None:
    results = [
        _hit("https://web.archive.org/web/2024/https://a.example.org/x", TEXT),
        _hit("https://webarchive.nationalarchives.gov.uk/a", TEXT),
        _hit("https://archive.ph/abc", TEXT),
        _hit("javascript:alert(1)", TEXT),
        _hit("ftp://files.example.org/a", TEXT),
        _hit("data:text/html,x", TEXT),
        _hit("https://en.wikipedia.example/wiki/Sunwell", TEXT),
    ]
    chosen = passages.pick(results, STATEMENT, QUERY)
    assert [p.url for p in chosen] == ["https://en.wikipedia.example/wiki/Sunwell"]


def test_one_passage_for_each_site_best_match_first() -> None:
    results = [
        _hit("https://www.asite.org/1", "Unrelated text about cooking rice for four people. " * 5),
        _hit("https://asite.org/2", TEXT),
        _hit("https://news.bsite.com/3", TEXT + " The completion year is given."),
        _hit("https://bsite.com/4", TEXT),
    ]
    chosen = passages.pick(results, STATEMENT, QUERY)
    assert [p.site for p in chosen] == ["bsite.com", "asite.org"]
    assert chosen[0].url == "https://news.bsite.com/3"


def test_among_equal_matches_a_new_page_comes_before_an_undated_and_an_old_one() -> None:
    today = date(2026, 12, 26)
    results = [
        _hit("https://oldsite.org/a", TEXT, published="2019-05-01T00:00:00.000Z"),
        _hit("https://nonesite.org/a", TEXT, published=None),
        _hit("https://newsite.org/a", TEXT, published="2026-03-01T00:00:00.000Z"),
    ]
    chosen = passages.pick(results, STATEMENT, QUERY, today=today)
    assert [p.site for p in chosen] == ["newsite.org", "nonesite.org", "oldsite.org"]


def test_a_better_match_beats_a_newer_date() -> None:
    today = date(2026, 12, 26)
    results = [
        _hit(
            "https://newsite.org/a",
            "A page about the weather in spring. " * 8,
            published="2026-11-01",
        ),
        _hit("https://oldsite.org/a", TEXT, published="2015-01-01"),
    ]
    assert passages.pick(results, STATEMENT, QUERY, today=today)[0].site == "oldsite.org"


def test_lone_surrogates_are_replaced_and_titles_are_cut() -> None:
    results = [
        _hit("https://a.example.org/1", "Sunwell Tower 1887 \ud83d broken " * 5, title="x" * 900)
    ]
    (chosen,) = passages.pick(results, STATEMENT, QUERY)
    chosen.text.encode("utf-8")  # must not raise
    assert len(chosen.title) == passages.TITLE_CHARS


def test_the_window_has_at_most_250_words() -> None:
    long_text = " ".join(f"word{i}" for i in range(2000)) + " Sunwell Tower 1887"
    (chosen,) = passages.pick([_hit("https://a.example.org/1", long_text)], STATEMENT, QUERY)
    assert len(chosen.text.split()) <= passages.WINDOW_WORDS + 5


def test_six_passages_at_most() -> None:
    results = [_hit(f"https://site{n}.example/1", TEXT) for n in range(10)]
    assert len(passages.pick(results, STATEMENT, QUERY)) == 6
