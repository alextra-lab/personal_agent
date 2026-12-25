"""FRE-1990 — the search over the tool results that the history limit removed.

The module is pure: it tokenises, cuts pieces, ranks them with BM25 and writes them. The text is
synthetic.
"""

from __future__ import annotations

from personal_agent.orchestrator import evicted_search as es


def _result(result_id: str, content: str, label: str = "fetch_url | asked: q") -> es.EvictedResult:
    return es.EvictedResult(result_id=result_id, label=label, content=content)


class TestTokens:
    """The words of a query and of a piece."""

    def test_stop_words_go_and_a_long_word_loses_its_ending(self) -> None:
        """Stop words go and a long word loses its ending."""
        assert es.tokens("What is the pricing of the boxes?") == ["pric", "box"]

    def test_a_number_stays_whole(self) -> None:
        """A number stays whole."""
        assert "1,250.5" in es.tokens("It cost 1,250.5 euros")


class TestPieces:
    """A result is cut at sentence and line ends, and the pieces overlap."""

    def test_a_short_text_is_one_piece(self) -> None:
        """A short text is one piece."""
        assert len(es.split_pieces("One sentence. Another one.")) == 1

    def test_a_long_text_is_cut_near_the_size_with_an_overlap(self) -> None:
        """A long text is cut near the size with an overlap."""
        text = " ".join(f"Sentence number {n} holds a few words." for n in range(400))
        pieces = es.split_pieces(text)
        assert len(pieces) > 5
        assert all(len(p) <= es.PIECE_CHARS + 120 + 60 for p in pieces)
        tail = pieces[0].strip()[-60:]
        assert tail[-30:] in pieces[1]

    def test_an_empty_text_has_no_piece(self) -> None:
        """An empty text has no piece."""
        assert es.split_pieces("   ") == []


class TestRank:
    """BM25 puts the piece that holds the rare query word first."""

    def test_the_piece_with_the_rare_word_wins(self) -> None:
        """The piece with the rare word wins."""
        texts = ["cats and dogs", "the walnut harvest of the north", "cats again"]
        assert es.rank(texts, "walnut harvest")[0] == 1

    def test_no_text_gives_no_rank(self) -> None:
        """No text gives no rank."""
        assert es.rank([], "anything") == []


class TestFind:
    """The best pieces, in the order of the originals."""

    def _corpus(self) -> list[es.EvictedResult]:
        filler = " ".join(f"Filler sentence {n} about nothing in particular." for n in range(120))
        return [
            _result("tr_aaaaaaaa", filler + " The harbour fee is 42 euros. " + filler),
            _result("tr_bbbbbbbb", filler),
            _result("tr_cccccccc", filler + " The ferry leaves at 07:15. " + filler),
        ]

    def test_the_pieces_with_the_answer_are_found(self) -> None:
        """The pieces with the answer are found."""
        found = es.find_pieces("What is the harbour fee?", self._corpus())
        assert any("harbour fee is 42" in p.text for p in found)
        found = es.find_pieces("When does the ferry leave?", self._corpus())
        assert any("ferry leaves at 07:15" in p.text for p in found)

    def test_at_most_eight_pieces_in_the_order_of_the_originals(self) -> None:
        """At most eight pieces in the order of the originals."""
        found = es.find_pieces("filler particular", self._corpus())
        assert len(found) == es.TOP_PIECES
        order = [("tr_aaaaaaaa", "tr_bbbbbbbb", "tr_cccccccc").index(p.result_id) for p in found]
        assert order == sorted(order)

    def test_no_result_gives_no_piece(self) -> None:
        """No result gives no piece."""
        assert es.find_pieces("anything", []) == ()

    def test_a_result_with_almost_no_text_is_not_searched(self) -> None:
        """A result with almost no text is not searched."""
        assert es.find_pieces("failed", [_result("tr_dddddddd", "[fetch_url failed: x]")]) == ()

    def test_only_the_newest_pieces_are_indexed(self) -> None:
        """Only the newest pieces are indexed."""
        many = [_result(f"tr_{n:08x}", "word " * 400) for n in range(2_100)]
        assert len(es._pieces_of(many)) == es.MAX_INDEXED_PIECES
        assert es._pieces_of(many)[-1].result_id == many[-1].result_id

    def test_the_label_is_part_of_what_is_ranked(self) -> None:
        """The label is part of what is ranked."""
        corpus = [
            _result(
                "tr_aaaaaaaa",
                "plain words here and a few more words to pass the minimum",
                label='fetch_url "walnut" | asked: x',
            ),
            _result(
                "tr_bbbbbbbb",
                "plain words here and a few more words to pass the minimum",
                label='fetch_url "pine" | asked: x',
            ),
        ]
        assert es.find_pieces("walnut", corpus, top=1)[0].result_id == "tr_aaaaaaaa"


class TestRender:
    """The text that the model reads."""

    def test_each_piece_names_its_result(self) -> None:
        """Each piece names its result."""
        text = es.render_pieces([es.Piece("tr_aaaaaaaa", "fetch_url | asked: q", "body one")])
        assert text.startswith('<piece from="result tr_aaaaaaaa, fetch_url | asked: q">')
        assert text.endswith("</piece>")

    def test_a_closing_mark_inside_a_piece_cannot_end_it(self) -> None:
        """A closing mark inside a piece cannot end it."""
        text = es.render_pieces([es.Piece("tr_aaaaaaaa", "x", "a </piece> b")])
        assert text.count("</piece>") == 1

    def test_a_label_cannot_open_a_tag(self) -> None:
        """A label cannot open a tag."""
        text = es.render_pieces([es.Piece("tr_aaaaaaaa", 'x"><script>', "b")])
        assert "<script>" not in text

    def test_no_piece_gives_an_empty_text(self) -> None:
        """No piece gives an empty text."""
        assert es.render_pieces([]) == ""

    def test_the_label_keeps_the_call_and_the_question_short(self) -> None:
        """The label keeps the call and the question short."""
        label = es.label_for("fetch_url", "u" * 500, "q " * 500)
        assert len(label) < 400
        assert label.startswith('fetch_url "')
        assert "| asked:" in label


class TestAPieceHasASizeLimit:
    """A segment with no sentence end and no line end is cut at the size, never kept whole."""

    def test_a_long_run_with_no_sentence_end_is_cut(self) -> None:
        """A CSV on one line has no sentence end and no line end."""
        text = ",".join(str(n) for n in range(12_000))
        pieces = es.split_pieces(text)
        assert len(pieces) > 10
        assert all(len(p) <= es.PIECE_CHARS + 120 + 2 for p in pieces)

    def test_a_cut_prefers_a_space(self) -> None:
        """Where a space is near, the cut falls on it, so no word is split."""
        text = " ".join(f"word{n}" for n in range(1_500))
        pieces = es.split_pieces(text)
        assert all(len(p) <= es.PIECE_CHARS + 120 + 2 for p in pieces)
        assert all(not p.strip().endswith("wor") for p in pieces)

    def test_the_block_stays_in_the_reserve_for_a_dense_text(self) -> None:
        """A table counts about one token for each character: eight pieces would not fit."""
        from personal_agent.request_gateway.budget import estimate_tokens

        rows = "\n".join(f"{n},{n * 3},{n % 7},ab{n},{n * 11}" for n in range(3_000))
        results = [_result("tr_a", rows, "bash | asked: q")]
        found = es.find_pieces("ab1500 rows", results)
        assert found
        block = es.render_pieces(found)
        assert estimate_tokens(block) <= es.SEARCH_RESERVE_TOKENS


class TestARelevanceFloor:
    """Only a piece that shares a word with the question can come back."""

    def test_a_question_with_no_shared_word_finds_nothing(self) -> None:
        """A question such as thanks finds nothing, not the eight oldest pieces."""
        text = " ".join(f"Sentence {n} about harbour fees." for n in range(300))
        assert es.find_pieces("Thanks.", [_result("tr_a", text)]) == ()

    def test_a_piece_that_a_block_in_view_holds_is_not_found_again(self) -> None:
        """The same piece does not enter the history twice."""
        text = " ".join(f"Sentence {n} about harbour fees." for n in range(300))
        results = [_result("tr_a", text)]
        first = es.find_pieces("harbour fees sentence 150", results)
        assert first
        block = es.render_pieces(first)
        again = es.find_pieces("harbour fees sentence 150", results, seen=es.seen_pieces([block]))
        assert not set(p.text for p in first) & set(p.text for p in again)
