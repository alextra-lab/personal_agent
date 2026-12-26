"""FRE-2011: the ``found`` text and the correction are short plain text, on the way out and on the way in."""

from __future__ import annotations

import pytest

from personal_agent.fact_check.pipeline import Counts, check_answer, split_answer
from personal_agent.fact_check.plain import MAX_PLAIN_CHARS, clean_plain
from personal_agent.fact_check.rule import Limits
from tests.personal_agent.fact_check.fakes import FakeBudget, FakeSearch
from tests.personal_agent.fact_check.fixtures_data import FIXTURES
from tests.personal_agent.fact_check.test_fre2011_pipeline import _model_for


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("The tower is **330 m** tall.", "The tower is 330 m tall."),
        ("See [the page](https://a.example/x?y=1) for it.", "See the page for it."),
        ("It is 330 m. https://a.example/x www.b.example/y", "It is 330 m."),
        ("![chart](https://a.example/c.png) 330 m", "chart 330 m"),
        ("# Height\n> quoted\n- 330 m\n1. or 331 m", "Height quoted 330 m or 331 m"),
        ("It is `330` m and _quite_ ~~old~~.", "It is 330 m and quite old."),
        ("snake_case and 2*3 stay readable", "snake_case and 23 stay readable"),
        ("bell\x07 zero\u200bwidth\x00 tab\there\r\nnew", "bell zerowidth tab here new"),
        ("<b>330</b> m <script>x</script>", "330 m x"),
        ("lone \ud83d surrogate", "lone surrogate"),
        ("   \n\t  ", ""),
        (None, ""),
    ],
)
def test_clean_plain_removes_markdown_links_and_control_characters(
    raw: str | None, clean: str
) -> None:
    assert clean_plain(raw) == clean


def test_a_long_text_is_cut_at_a_word_end_with_an_ellipsis_in_200_characters() -> None:
    out = clean_plain("word " * 200)
    assert len(out) <= MAX_PLAIN_CHARS == 200
    assert out.endswith("\u2026") and not out.endswith(" \u2026")
    assert clean_plain("x" * 500).endswith("\u2026") and len(clean_plain("x" * 500)) == 200


def test_clean_plain_is_idempotent() -> None:
    once = clean_plain("A **bold** [link](https://a.example) claim. " * 20)
    assert clean_plain(once) == once


@pytest.mark.asyncio
async def test_the_found_text_of_an_item_is_plain_short_and_has_no_link() -> None:
    """The deciding sentence is copied from a page: Markdown, a link and a long tail come out clean."""
    fx = next(f for f in FIXTURES if f["id"] == "w02.1")
    statement = str(fx["statement"])
    tail = " and more words" * 40
    quote = (
        f"The **value** is [stated](https://evil.example/x) here https://evil.example/y\x07{tail}"
    )
    extra = quote
    model = _model_for(fx, chat_quote=quote)
    statements = await split_answer(model, "q", statement)
    (item,) = await check_answer(
        model,
        FakeSearch(str(fx["id"]), statement, extra=extra),
        FakeBudget(),
        statements,
        statement,
        Counts(),
        Limits(),
    )
    assert item.verdict == "wrong" and item.found
    assert len(item.found) <= 200
    assert item.found.startswith("The value is stated here")
    assert "http" not in item.found and "*" not in item.found and "\x07" not in item.found
