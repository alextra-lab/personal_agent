"""FRE-2001: cut, rank and choose the passages of stored messages (no database, no model)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from personal_agent.memory.passages import (
    HIGH_RANK,
    MAX_PER_TURN,
    MAX_QUERY_WORDS,
    PASSAGE_CHARS,
    Piece,
    cut_passages,
    fold,
    query_words,
    rank_passages,
    select_passages,
    tokens,
)

_T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)


def _piece(turn: str, index: int, text: str, *, day: int = 0, role: str = "assistant") -> Piece:
    return Piece(
        turn_id=turn,
        session_id="s",
        timestamp=_T0 + timedelta(days=day),
        role="user" if role == "user" else "assistant",
        index=index,
        text=text,
    )


# -- cut ----------------------------------------------------------------------------------------


def test_a_short_message_is_one_passage() -> None:
    assert cut_passages("The battery has 92 percent health. It is grey.") == [
        "The battery has 92 percent health. It is grey."
    ]


def test_an_empty_message_has_no_passage() -> None:
    assert cut_passages("") == []
    assert cut_passages("  \n ") == []


def test_a_long_message_is_cut_at_sentence_borders_near_the_size() -> None:
    sentences = [f"Sentence number {i} says something about the bike." for i in range(80)]
    passages = cut_passages(" ".join(sentences))
    assert len(passages) > 3
    assert all(len(p) <= PASSAGE_CHARS + 120 for p in passages)
    # Every passage but the last ends a sentence.
    assert all(p.endswith(".") for p in passages)


def test_a_paragraph_border_is_a_cut_place() -> None:
    first = "A" * 600
    second = "B" * 600
    passages = cut_passages(f"{first}\n{second}")
    assert len(passages) == 2
    assert passages[0] == first


def test_a_value_at_a_border_is_whole_in_one_passage() -> None:
    sentences = [f"Filler sentence {i} about nothing." for i in range(60)]
    sentences.insert(30, "The torque is 85 Nm at the pedals.")
    passages = cut_passages(" ".join(sentences))
    assert any("The torque is 85 Nm at the pedals." in p for p in passages)


def test_a_line_with_no_border_is_cut_at_a_space_and_stays_within_the_size() -> None:
    blob = " ".join(["word"] * 2_000)
    passages = cut_passages(blob)
    assert len(passages) > 5
    assert all(len(p) <= PASSAGE_CHARS + 120 for p in passages)


def test_a_line_with_no_space_is_still_cut() -> None:
    passages = cut_passages("x" * 5_000)
    assert len(passages) >= 4
    assert max(len(p) for p in passages) <= PASSAGE_CHARS + 120


def test_the_overlap_starts_at_a_word_border() -> None:
    sentences = [f"Alpha{i} beta{i} gamma{i} delta{i}." for i in range(100)]
    passages = cut_passages(" ".join(sentences))
    for passage in passages[1:]:
        assert passage.split(" ", 1)[0].startswith(("Alpha", "beta", "gamma", "delta"))


# -- words, accents --------------------------------------------------------------------------


def test_accents_and_case_are_folded() -> None:
    assert fold("Küche") == fold("kuche") == "kuche"
    assert fold("Café") == "cafe"
    assert fold("Straße") == "strasse"


def test_a_german_word_matches_with_and_without_its_accents() -> None:
    texts = ["Die Küche braucht einen neuen Herd.", "Das Wetter war gut."]
    assert rank_passages(texts, "kuche herd")[0] == 0
    assert rank_passages(texts, "Küche")[0] == 0


def test_a_french_word_matches_with_and_without_its_accents() -> None:
    texts = ["Le café est fermé le dimanche.", "Il pleut sur la ville."]
    assert rank_passages(texts, "cafe ferme")[0] == 0
    assert rank_passages(texts, "café fermé")[0] == 0


def test_a_number_with_a_separator_stays_one_word() -> None:
    assert "2,400" in tokens("The budget is 2,400 euros")


def test_stop_words_are_not_counted() -> None:
    assert tokens("What is the price of the bike") == ["price", "bike"]


# -- rank -------------------------------------------------------------------------------------


def test_the_passage_with_the_rare_words_comes_first() -> None:
    texts = [
        "The weather is fine and the bike is red.",
        "The chain guard was scratched by the workshop, so the price fell to 2,140 euros.",
        "Nothing here.",
    ]
    assert rank_passages(texts, "Why did the price fall? chain guard")[0] == 1


def test_no_passage_gives_an_empty_ranking() -> None:
    assert rank_passages([], "anything") == []


# -- choose -----------------------------------------------------------------------------------


def test_the_result_stays_within_the_character_budget() -> None:
    pieces = [_piece(f"t{i}", 0, ("bike " * 200)[:1_000]) for i in range(40)]
    chosen = select_passages(pieces, "bike", limit_chars=5_000)
    assert 0 < len(chosen) <= 5
    assert sum(len(p.text) for p in chosen) <= 5_000


def test_the_budget_counts_an_accent_as_the_tool_result_writes_it() -> None:
    """The result is JSON with ASCII escapes: a letter with an accent costs six characters."""
    pieces = [_piece(f"t{i}", 0, "ü" * 1_000) for i in range(20)]
    chosen = select_passages(pieces, "ü", limit_chars=11_000)
    assert len(chosen) == 1
    plain = [_piece(f"t{i}", 0, "u" * 1_000) for i in range(20)]
    assert len(select_passages(plain, "u", limit_chars=11_000)) == 11


def test_the_chosen_passages_stand_in_time_order_user_before_assistant() -> None:
    pieces = [
        _piece("late", 0, "bike answer late", day=9),
        _piece("early", 0, "bike answer early", day=1),
        _piece("early", 0, "bike question early", day=1, role="user"),
    ]
    chosen = select_passages(pieces, "bike")
    assert [(p.turn_id, p.role) for p in chosen] == [
        ("early", "user"),
        ("early", "assistant"),
        ("late", "assistant"),
    ]


def test_one_turn_gives_few_passages_unless_they_rank_high() -> None:
    # One long turn that matches best, and many other turns that match less.
    crowd = [_piece("long", i, f"bike torque value {i}") for i in range(10)]
    others = [_piece(f"o{i}", 0, f"something about a bike number {i}") for i in range(30)]
    chosen = select_passages([*crowd, *others], "bike torque value", limit_chars=11_000)
    from_long = [p for p in chosen if p.turn_id == "long"]
    # The best HIGH_RANK passages are all from the long turn: the cap does not cut them.
    assert len(from_long) >= min(HIGH_RANK, 10)
    # Past the best HIGH_RANK, the cap holds.
    assert len(from_long) <= max(MAX_PER_TURN, HIGH_RANK)


def test_a_reranker_order_replaces_the_word_ranking() -> None:
    pieces = [_piece("a", 0, "bike bike bike"), _piece("b", 0, "unrelated words")]
    chosen = select_passages(pieces, "bike", limit_chars=15, order=[1, 0])
    assert [p.turn_id for p in chosen] == ["b"]


# -- the query for the index ----------------------------------------------------------------


def test_an_operator_word_is_a_plain_word() -> None:
    assert query_words("Cats AND dogs NOT birds OR fish") == "cats and dogs not birds or fish"


def test_the_query_has_distinct_words_and_a_cap() -> None:
    assert query_words("bike bike BIKE") == "bike"
    many = " ".join(f"w{i}" for i in range(200))
    assert len(query_words(many).split()) == MAX_QUERY_WORDS


def test_a_query_with_no_word_is_empty() -> None:
    assert query_words("?! ...") == ""
    assert query_words("") == ""
