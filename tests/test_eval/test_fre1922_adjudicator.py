"""FRE-1922: the entity-adjudicator scorer. Every name here is invented."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, fields
from pathlib import Path

import httpx
import pytest
from scripts.eval.fre1922 import adjudicator as adj
from scripts.eval.fre1922 import data, guard, invented, run, scoring
from scripts.eval.fre1922.report import render_report

PAIR = adj.PairInput("p017", "Organization", "Alphaquill Ltd", "Alphaquill", "Makes quills.", None)


def verdict(label: adj.Label, narrower: adj.Narrower = "none", parsed: bool = True) -> adj.Verdict:
    return adj.Verdict(label, narrower, parsed)


def combined(label: adj.Label, agreed: bool = True) -> adj.Combined:
    v = verdict(label)
    return adj.Combined(label, agreed, v, v)


# ── the prompt and the request ────────────────────────────────────────────────


def test_prompt_states_the_owner_rule() -> None:
    assert "the same referent in context is an alias" in adj.SYSTEM_PROMPT
    assert "a narrower referent is SUBSUMED_BY" in adj.SYSTEM_PROMPT
    for label in adj.LABELS:
        assert label in adj.SYSTEM_PROMPT


def test_user_message_holds_type_names_and_descriptions_only() -> None:
    _, user = adj.build_messages(PAIR, reversed_order=False)
    text = user["content"]
    assert "Entity type: Organization" in text
    assert "Name: Alphaquill Ltd" in text and "Name: Alphaquill\n" in text
    assert "Makes quills." in text and adj.NO_DESCRIPTION in text
    assert PAIR.pair_id not in text
    assert not any(label in text for label in adj.LABELS)


def test_reversed_order_swaps_the_records() -> None:
    _, fwd = adj.build_messages(PAIR, reversed_order=False)
    _, rev = adj.build_messages(PAIR, reversed_order=True)
    assert fwd["content"].index("Alphaquill Ltd") < fwd["content"].index("Name: Alphaquill\n")
    assert rev["content"].index("Name: Alphaquill\n") < rev["content"].index("Alphaquill Ltd")


def test_a_long_description_is_cut() -> None:
    pair = adj.PairInput("p1", "Event", "x", "y", "word " * 400, None)
    _, user = adj.build_messages(pair, reversed_order=False)
    assert "word " * 400 not in user["content"]
    assert len(user["content"]) < adj.DESCRIPTION_CHARS + 200


def test_the_model_input_has_no_field_for_a_class_or_a_similarity() -> None:
    names = {f.name for f in fields(adj.PairInput)}
    assert names == {"pair_id", "entity_type", "name_a", "name_b", "desc_a", "desc_b"}
    assert not any(
        label in adj.SYSTEM_PROMPT.split("Examples")[0].lower() for label in ("class a",)
    )


def test_the_prompt_hash_follows_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    before = adj.prompt_sha256()
    monkeypatch.setattr(adj, "SYSTEM_PROMPT", adj.SYSTEM_PROMPT + " one more rule")
    assert adj.prompt_sha256() != before


def _catalog(tmp_path: Path, dialect: str = "llamacpp_qwen4", effort: str = "high") -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(
        f"""
models:
  qwen4-35b-a3b:
    id: "unsloth/qwen4-35b-a3b"
    dialect: {dialect}
    modes:
      default:
        enable_thinking: true
        reasoning_effort: {effort}
        temperature: 1.0
        top_p: 0.95
        top_k: 20
        min_p: 0.0
        presence_penalty: 0.0
        repeat_penalty: 1.0
      worker:
        enable_thinking: false
        temperature: 0.7
        top_p: 0.8
        top_k: 20
        min_p: 0.0
        presence_penalty: 1.5
        repeat_penalty: 1.0
"""
    )
    return path


def test_the_sampler_is_the_catalog_mode(tmp_path: Path) -> None:
    sampler = adj.load_sampler(_catalog(tmp_path))
    assert sampler["model"] == "unsloth/qwen4-35b-a3b" and sampler["mode"] == "default"
    assert sampler["temperature"] == 1.0 and sampler["top_p"] == 0.95
    worker = adj.load_sampler(_catalog(tmp_path), mode="worker")
    assert worker["temperature"] == 0.7 and worker["presence_penalty"] == 1.5


def test_a_bad_dialect_or_effort_or_mode_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="dialect"):
        adj.load_sampler(_catalog(tmp_path, dialect="llamacpp_qwen"))
    with pytest.raises(ValueError, match="effort"):
        adj.load_sampler(_catalog(tmp_path, effort="medium"))  # the template answers HTTP 500
    with pytest.raises(ValueError, match="no mode"):
        adj.load_sampler(_catalog(tmp_path), mode="planner")


def test_the_request_sends_the_exact_control_set_of_the_mode(tmp_path: Path) -> None:
    thinking = adj.request_body(
        PAIR, reversed_order=False, sampler=adj.load_sampler(_catalog(tmp_path))
    )
    assert thinking["chat_template_kwargs"] == {
        "preserve_thinking": False,
        "enable_thinking": True,
        "reasoning_effort": "high",
    }
    off = adj.request_body(
        PAIR, reversed_order=False, sampler=adj.load_sampler(_catalog(tmp_path), mode="worker")
    )
    assert off["chat_template_kwargs"] == {"preserve_thinking": False, "enable_thinking": False}
    assert "reasoning_effort" not in off
    assert thinking["stream"] is False and thinking["max_tokens"] == adj.MAX_TOKENS
    schema = thinking["response_format"]["json_schema"]["schema"]  # type: ignore[index]
    assert schema["properties"]["label"]["enum"] == list(adj.LABELS)


# ── the reply ─────────────────────────────────────────────────────────────────


def test_a_good_reply_is_read() -> None:
    reply = json.dumps({"reason": "same firm", "label": "ALIAS_OF", "narrower": "none"})
    assert adj.parse_reply(reply) == adj.Verdict("ALIAS_OF", "none", True, "same firm")


@pytest.mark.parametrize(
    ("text", "finish"),
    [
        ("not json", "stop"),
        ("[]", "stop"),
        ('{"reason": "x", "label": "MERGE", "narrower": "none"}', "stop"),
        ('{"reason": "x", "label": "ALIAS_OF", "narrower": "left"}', "stop"),
        ('{"reason": "x", "label": "ALIAS_OF"', "length"),
        ('{"reason": "x", "label": "ALIAS_OF", "narrower": "none"}', "length"),
    ],
)
def test_an_unreadable_or_cut_reply_is_uncertain_and_counted(text: str, finish: str) -> None:
    got = adj.parse_reply(text, finish)
    assert got.label == "uncertain" and got.parsed is False


# ── the order rule ────────────────────────────────────────────────────────────


def test_the_same_label_in_both_orders_stands() -> None:
    got = adj.combine(verdict("ALIAS_OF"), verdict("ALIAS_OF"))
    assert got.label == "ALIAS_OF" and got.agreed


def test_a_disagreement_is_uncertain_so_it_never_merges() -> None:
    got = adj.combine(verdict("ALIAS_OF"), verdict("RELATED"))
    assert got.label == "uncertain" and not got.agreed


def test_subsumed_by_must_name_the_same_narrower_record_after_the_swap() -> None:
    # Stored order shows (a, b): "first" is a. Reversed order shows (b, a): "second" is a.
    same = adj.combine(verdict("SUBSUMED_BY", "first"), verdict("SUBSUMED_BY", "second"))
    assert same.label == "SUBSUMED_BY" and same.agreed
    flipped = adj.combine(verdict("SUBSUMED_BY", "first"), verdict("SUBSUMED_BY", "first"))
    assert flipped.label == "uncertain"
    unnamed = adj.combine(verdict("SUBSUMED_BY", "none"), verdict("SUBSUMED_BY", "none"))
    assert unnamed.label == "uncertain"


def test_an_unparsed_call_pulls_the_pair_to_uncertain() -> None:
    got = adj.combine(verdict("ALIAS_OF"), adj.parse_reply("garbage"))
    assert got.label == "uncertain"


# ── the numbers ───────────────────────────────────────────────────────────────


def _gold_and_labels(
    labels_by_class: dict[str, list[adj.Label]],
) -> tuple[dict[str, str], dict[str, adj.Combined]]:
    gold: dict[str, str] = {}
    result: dict[str, adj.Combined] = {}
    for cls, labels in labels_by_class.items():
        for i, label in enumerate(labels):
            gold[f"{cls}{i}"] = cls
            result[f"{cls}{i}"] = combined(label)
    return gold, result


def test_precision_recall_and_the_b_report() -> None:
    gold, got = _gold_and_labels(
        {
            "A": ["ALIAS_OF"] * 8 + ["RELATED", "uncertain"],
            "B": ["SUBSUMED_BY", "SUBSUMED_BY", "ALIAS_OF"],
            "C": ["ALIAS_OF"] + ["DISTINCT"] * 5 + ["RELATED"] * 4,
            "D": ["ALIAS_OF"],
        }
    )
    s = scoring.score_run(gold, got)
    assert (s.recall.k, s.recall.n) == (8, 10)
    assert (s.precision.k, s.precision.n) == (8, 9)  # the one C merge; B and D are not in the bar
    assert (s.strict_precision.k, s.strict_precision.n) == (8, 11)  # B and D merges count too
    assert s.b_labels == {"SUBSUMED_BY": 2, "ALIAS_OF": 1}
    assert s.d_label == "ALIAS_OF"
    assert s.wrong_merges == ("B2", "C0", "D0")
    assert not s.meets_bar()


def test_the_bar_is_inclusive_at_both_numbers() -> None:
    gold, got = _gold_and_labels({"A": ["ALIAS_OF"] * 18 + ["RELATED"] * 2, "C": ["DISTINCT"] * 30})
    assert scoring.score_run(gold, got).meets_bar()  # recall 0.90, precision 1.0
    gold, got = _gold_and_labels(
        {"A": ["ALIAS_OF"] * 19 + ["RELATED"], "C": ["ALIAS_OF"] + ["DISTINCT"] * 29}
    )
    assert scoring.score_run(gold, got).meets_bar()  # precision 19/20 = 0.95, recall 0.95
    gold, got = _gold_and_labels(
        {"A": ["ALIAS_OF"] * 19 + ["RELATED"], "C": ["ALIAS_OF"] * 2 + ["DISTINCT"] * 28}
    )
    assert not scoring.score_run(gold, got).meets_bar()  # precision 19/21
    gold, got = _gold_and_labels({"A": ["ALIAS_OF"] * 17 + ["RELATED"] * 3, "C": ["DISTINCT"] * 30})
    assert not scoring.score_run(gold, got).meets_bar()  # recall 0.85


def test_class_c_accepts_uncertain_because_it_counts_as_distinct() -> None:
    assert scoring.is_correct("C", "uncertain") is True
    assert scoring.is_correct("A", "uncertain") is False
    assert scoring.is_correct("D", "ALIAS_OF") is None


def test_order_sensitivity_and_noise() -> None:
    swapped = adj.Combined("uncertain", False, verdict("ALIAS_OF"), verdict("RELATED"))
    steady = combined("ALIAS_OF")
    first = {"x": swapped, "y": steady}
    second = {"x": steady, "y": steady}
    assert scoring.order_sensitivity(first) == {
        "pairs": 2,
        "label_differs": 1,
        "not_agreed": 1,
        "merge_lost": 1,
    }
    assert scoring.noise(first, second) == {
        "calls": 4,
        "call_flips": 1,
        "pairs": 2,
        "pair_flips": 1,
        "merge_flips": 1,
    }


def test_a_perfect_result_still_has_a_wide_interval() -> None:
    best = scoring.best_case(36, 33)
    assert 0.89 < best["recall, all found"][0] < 0.91
    assert best["precision, no wrong merge"][0] < scoring.PRECISION_BAR


# ── AC-2: the check of the scorer ─────────────────────────────────────────────

WRITTEN = {p.pair_id: label for p, label in invented.SEEDED_PAIRS}


def test_the_seeded_pairs_carry_their_label_and_all_five_labels_appear() -> None:
    assert sorted(WRITTEN.values()) == sorted(adj.LABELS)
    for pair, label in invented.SEEDED_PAIRS:
        assert f"Expected label of this pair: {label}." in (pair.desc_b or "")


def test_ac2_right_labels_are_correct_and_wrong_labels_are_wrong() -> None:
    echoed = {p: combined(label) for p, label in WRITTEN.items()}  # type: ignore[arg-type]
    result = scoring.seeded_check(WRITTEN, echoed)
    assert result.scorer_ok
    assert result.correct_right == 5 and result.correct_wrong == 0
    assert result.score_wrong.wrong_merges == ("s1",)  # the merge is wrong against a wrong gold
    assert result.score_wrong.precision.value == 0.0 and result.score_wrong.recall.value == 0.0


def test_ac2_fails_when_a_pair_comes_back_with_the_wrong_label() -> None:
    got = {p: combined(label) for p, label in WRITTEN.items()}  # type: ignore[arg-type]
    got["s3"] = combined("DISTINCT")
    assert not scoring.seeded_check(WRITTEN, got).scorer_ok


def test_ac2_fails_when_the_scorer_is_broken(monkeypatch: pytest.MonkeyPatch) -> None:
    echoed = {p: combined(label) for p, label in WRITTEN.items()}  # type: ignore[arg-type]
    monkeypatch.setattr(scoring, "is_correct", lambda cls, label: True)  # counts everything right
    assert not scoring.seeded_check(WRITTEN, echoed).scorer_ok


# ── the guard ─────────────────────────────────────────────────────────────────

ANSI_START = (
    "\x1b[2m2026-12-22T10:00:00Z\x1b[0m [\x1b[1minfo\x1b[0m] \x1b[1mtask_started\x1b[0m "
    "\x1b[36mchannel\x1b[0m=\x1b[35mCHAT\x1b[0m "
)
PROBE = ANSI_START + "\x1b[36mprobe_turn\x1b[0m=\x1b[35mTrue\x1b[0m"
OWNER = ANSI_START + "\x1b[36msession_id\x1b[0m=\x1b[35mabc\x1b[0m"


def test_an_owner_turn_is_a_task_started_line_without_probe_turn() -> None:
    assert guard.owner_turn_lines(PROBE) == []
    assert guard.owner_turn_lines("task_completed probe_turn=True\nother line") == []
    assert len(guard.owner_turn_lines(PROBE + "\n" + OWNER)) == 1


def test_the_run_waits_while_an_owner_turn_is_in_the_log() -> None:
    logs = iter([OWNER, OWNER, PROBE])
    slept: list[float] = []
    waited = guard.wait_until_quiet(lambda: next(logs), sleep=slept.append, poll_s=30)
    assert waited == 60 and slept == [30, 30]


def test_the_run_gives_up_when_the_owner_stays_busy() -> None:
    with pytest.raises(guard.OwnerBusy):
        guard.wait_until_quiet(lambda: OWNER, sleep=lambda s: None, poll_s=30, max_wait_s=90)


def _reply(label: adj.Label = "DISTINCT", secs: float = 1.0) -> guard.Reply:
    text = json.dumps({"reason": "r", "label": label, "narrower": "none"})
    return guard.Reply(text, "stop", "b1-fp", secs, 100, 20)


class FakeTransport:
    def __init__(self, reply: Callable[[dict[str, object]], guard.Reply] = lambda b: _reply()):
        self.reply = reply
        self.bodies: list[dict[str, object]] = []

    def send(self, body: dict[str, object]) -> guard.Reply:
        self.bodies.append(dict(body))
        return self.reply(body)


SAMPLER: dict[str, object] = {
    "model": "m",
    "mode": "default",
    "chat_template_kwargs": {"preserve_thinking": False, "enable_thinking": False},
    "temperature": 0.7,
    "top_p": 0.8,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 1.5,
    "repeat_penalty": 1.0,
}
PAIRS = [adj.PairInput(f"p{i}", "Event", f"n{i}a", f"n{i}b") for i in range(5)]


def test_a_run_sends_every_pair_in_both_orders_one_call_at_a_time(tmp_path: Path) -> None:
    transport = FakeTransport()
    rows = tmp_path / "calls_r1.jsonl"
    sent = run.run_calls(
        PAIRS,
        sampler=SAMPLER,
        transport=transport,
        rows_path=rows,
        run_id="r1",
        read_log=lambda: PROBE,
        batch=3,
    )
    assert sent == 10 and len(transport.bodies) == 10
    got = data.load_calls(rows)
    assert {(r.pair_id, r.reversed) for r in got} == {
        (p.pair_id, v) for p in PAIRS for v in (False, True)
    }
    assert all(r.fingerprint == "b1-fp" for r in got)
    combined_labels, _ = run.load_combined(rows, [p.pair_id for p in PAIRS])
    assert {c.label for c in combined_labels.values()} == {"DISTINCT"}


def test_a_stopped_run_resumes_without_repeating_a_call(tmp_path: Path) -> None:
    rows = tmp_path / "calls_r1.jsonl"
    calls = {"n": 0}

    def reply(body: dict[str, object]) -> guard.Reply:
        calls["n"] += 1
        if calls["n"] == 4:
            raise guard.CallTooSlow("slow")
        return _reply()

    with pytest.raises(guard.CallTooSlow):
        run.run_calls(
            PAIRS,
            sampler=SAMPLER,
            transport=FakeTransport(reply),
            rows_path=rows,
            run_id="r1",
            read_log=lambda: PROBE,
            batch=2,
        )
    assert len(data.load_calls(rows)) == 3
    assert (tmp_path / "stopped_r1.jsonl").exists()
    again = FakeTransport()
    run.run_calls(
        PAIRS,
        sampler=SAMPLER,
        transport=again,
        rows_path=rows,
        run_id="r1",
        read_log=lambda: PROBE,
        batch=2,
    )
    assert len(again.bodies) == 7 and len(data.load_calls(rows)) == 10


def test_the_gate_is_read_before_every_batch(tmp_path: Path) -> None:
    reads: list[int] = []

    def read_log() -> str:
        reads.append(1)
        return PROBE

    run.run_calls(
        PAIRS,
        sampler=SAMPLER,
        transport=FakeTransport(),
        rows_path=tmp_path / "c.jsonl",
        run_id="r1",
        read_log=read_log,
        batch=4,
    )
    assert len(reads) == 3  # 10 calls in batches of 4


def test_the_call_order_depends_on_the_run_id(tmp_path: Path) -> None:
    order: dict[str, list[str]] = {}
    for rid in ("r1", "r2"):
        t = FakeTransport()
        run.run_calls(
            PAIRS,
            sampler=SAMPLER,
            transport=t,
            rows_path=tmp_path / f"{rid}.jsonl",
            run_id=rid,
            read_log=lambda: PROBE,
        )
        order[rid] = [str(b["messages"][1]["content"]) for b in t.bodies]  # type: ignore[index]
    assert order["r1"] != order["r2"]


def test_a_call_over_the_limit_stops_the_run() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    t = guard.HttpTransport("http://x/v1/chat/completions")
    t._client = httpx.Client(transport=httpx.MockTransport(slow))
    with pytest.raises(guard.CallTooSlow):
        t.send({"model": "m"})


def test_the_transport_reads_the_fingerprint_and_the_tokens() -> None:
    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "system_fingerprint": "b99-abc",
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3},
            },
        )

    t = guard.HttpTransport("http://x/v1/chat/completions")
    t._client = httpx.Client(transport=httpx.MockTransport(ok))
    got = t.send({"model": "m"})
    assert (got.fingerprint, got.prompt_tokens, got.completion_tokens) == ("b99-abc", 7, 3)


# ── the pair files, the read-only fetch and the leak statistics ──────────────

RAW = "\n".join(
    f"{cls}\t0.9{i}\tName{cls}{i}p\tName{cls}{i}e\tEvent"
    for i, cls in enumerate(["A"] * 6 + ["B"] * 4 + ["C"] * 20)
)


def test_prepare_shuffles_hides_the_class_and_is_repeatable(tmp_path: Path) -> None:
    raw = tmp_path / "raw.tsv"
    raw.write_text(RAW)
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir(), two.mkdir()
    assert data.prepare(raw, one, 1126) == 30
    data.prepare(raw, two, 1126)
    assert (one / "pairs.jsonl").read_text() == (two / "pairs.jsonl").read_text()
    pairs_text = (one / "pairs.jsonl").read_text()
    assert '"cls"' not in pairs_text and '"sim"' not in pairs_text
    gold = data.load_gold(one)
    classes_in_file_order = [gold[p.id] for p in data.load_pairs(one)]
    assert classes_in_file_order != sorted(classes_in_file_order)
    first_is_proposed = [p.a.endswith("p") for p in data.load_pairs(one)]
    assert 0 < sum(first_is_proposed) < len(first_is_proposed)
    assert (one / "pairs.jsonl").stat().st_mode & 0o777 == 0o600


def test_the_query_quotes_names_with_quotes_and_backslashes() -> None:
    query = data.description_query(['Mara\'s "Barn"', "back\\slash"])
    assert '"Mara\'s \\"Barn\\""' in query and '"back\\\\slash"' in query
    assert query.startswith("UNWIND [") and "CREATE" not in query.upper() and "SET " not in query


def test_the_query_output_is_parsed_with_quotes_newlines_and_nulls() -> None:
    text = (
        "q, name, d\n"
        '"Mara\'s Barn", "Mara\'s Barn", "A \\"quoted\\" word,\nand a second line"\n'
        '"Lost", NULL, NULL\n'
    )
    rows = data.parse_cypher_rows(text)
    assert rows == [
        ["Mara's Barn", "Mara's Barn", 'A "quoted" word,\nand a second line'],
        ["Lost", None, None],
    ]


def test_a_description_is_matched_exact_variant_ambiguous_or_none() -> None:
    rows = [
        ["Alpha", "Alpha", "d1"],
        ["Beta", "beta ", "d2"],
        ["Gamma", "gamma", "d3"],
        ["Gamma", "GAMMA", "d4"],
        ["Delta", None, None],
        ["Eps", "Eps", None],
    ]
    got = data.resolve(rows)
    assert got == {
        "Alpha": ("d1", "exact"),
        "Beta": ("d2", "variant"),
        "Gamma": (None, "ambiguous"),
        "Delta": (None, "none"),
        "Eps": (None, "exact"),
    }


def test_fetch_counts_both_one_and_no_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data.write_jsonl(
        tmp_path / "pairs.jsonl",
        [
            {"id": "p1", "a": "Ax", "b": "Bx", "type": "Event"},
            {"id": "p2", "a": "Cx", "b": "Dx", "type": "Event"},
            {"id": "p3", "a": "Ex", "b": "Fx", "type": "Event"},
        ],
    )
    out = 'q, name, d\n"Ax", "Ax", "da"\n"Bx", "Bx", "db"\n"Cx", "Cx", "dc"\n"Dx", NULL, NULL\n"Ex", NULL, NULL\n"Fx", NULL, NULL\n'
    seen: list[str] = []
    monkeypatch.setattr(data, "run_diag", lambda q, diag=data.DIAG: seen.append(q) or out)
    counts = data.fetch(tmp_path)
    assert (counts["both"], counts["one"], counts["none"]) == (1, 1, 1)
    assert counts["name_exact"] == 3 and counts["name_none"] == 3
    assert len(seen) == 1  # one query for every name
    assert data.load_pairs(tmp_path)[0].desc_a == "da"


def test_leak_statistics_are_counted_per_class() -> None:
    pairs = [
        data.StoredPair("p1", "Zed Corp", "Zed", "Event", "Zed makes things.", "Maker of things."),
        data.StoredPair("p2", "Moon", "Sun", "Event", None, None),
        data.StoredPair("p3", "Sol", "Star", "Event", "Same text.", "Same text."),
    ]
    stats = data.leak_stats(pairs, {"p1": "A", "p2": "C", "p3": "C"})
    assert stats["A"]["name_in_other_description"] == 0.0 or stats["A"]["both_described"] == 1.0
    assert stats["C"]["none_described"] == 0.5 and stats["C"]["same_description"] == 0.5
    assert stats["A"]["longer_name_first"] == 1.0
    aka = [data.StoredPair("q1", "Ax", "Bx", "Event", "Also known as Bx.", "x")]
    assert data.leak_stats(aka, {"q1": "A"})["A"]["relation_phrase_in_description"] == 1.0
    assert stats["C"]["relation_phrase_in_description"] == 0.0


# ── the freeze ────────────────────────────────────────────────────────────────


def _frozen(tmp_path: Path, sha: str) -> None:
    (tmp_path / "frozen.json").write_text(
        json.dumps(asdict(data.Frozen("t", sha, "c", "d", "default", {}, 3000, "m")))
    )


def test_a_changed_prompt_is_refused_after_the_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "_git", lambda *a: "")
    _frozen(tmp_path, adj.prompt_sha256())
    assert run.require_frozen(tmp_path).mode == "default"
    _frozen(tmp_path, "0" * 64)
    with pytest.raises(run.NotFrozen, match="prompt changed"):
        run.require_frozen(tmp_path)


def test_uncommitted_scripts_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _frozen(tmp_path, adj.prompt_sha256())
    monkeypatch.setattr(run, "_git", lambda *a: " M scripts/eval/fre1922/adjudicator.py")
    with pytest.raises(run.NotFrozen, match="not committed"):
        run.require_frozen(tmp_path)


def test_no_pair_is_scored_before_the_seeded_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "_git", lambda *a: "")
    _frozen(tmp_path, adj.prompt_sha256())
    args = run.argparse.Namespace(dir=tmp_path, run_id="r1", url="http://x")
    with pytest.raises(run.NotFrozen, match="seeded"):
        run.cmd_score(args)
    (tmp_path / "seeded.json").write_text(json.dumps({"scorer_ok": False}))
    with pytest.raises(run.NotFrozen, match="not trusted"):
        run.cmd_score(args)


# ── the report ────────────────────────────────────────────────────────────────


def test_the_report_names_the_verdict_the_wrong_merges_and_the_limits() -> None:
    gold = {"p1": "A", "p2": "A", "p3": "B", "p4": "C", "p5": "C"}
    labels: dict[str, adj.Label] = {
        "p1": "ALIAS_OF",
        "p2": "ALIAS_OF",
        "p3": "ALIAS_OF",
        "p4": "DISTINCT",
        "p5": "RELATED",
    }
    got = {pid: combined(label) for pid, label in labels.items()}
    calls = [
        data.CallRow(
            "r1", pid, rev, "DISTINCT", "none", True, "", "stop", "fp", 1.0, 10, 5, 0.0, "t"
        )
        for pid in gold
        for rev in (False, True)
    ]
    pairs = [data.StoredPair(pid, f"A{pid}", f"B{pid}", "Event", "d", None) for pid in gold]
    text = render_report(
        pairs=pairs,
        gold=gold,
        sim={pid: 0.95 for pid in gold},
        runs={"r1": (got, calls), "r2": (got, calls)},
        frozen=data.Frozen("t", "h" * 64, "c", "d", "default", {}, 3000, "m"),
        seeded={
            "scorer_ok": True,
            "exact_labels": "5/5",
            "correct_vs_wrong_classes": 0,
            "wrong_classes_precision": "0/1",
            "wrong_classes_recall": "0/3",
            "per_pair": {},
        },
        leak={},
        coverage={"both": 1},
    )
    assert "bar is MET" in text
    assert "Wrong merges" in text and "p3 class B" in text
    assert "cannot decide" in text
    assert "Wrong merges in every run: 1 (p3)" in text
    assert "Class A pairs that were not merged" in text
    assert text.count("| p1 |") == 1
