"""FRE-1990 (PR 2) — the wait measurement, run against a fake model.

The tools run the real orchestrator, the real history code and the real client (only the HTTP
transport is stubbed). The fake model is a MODEL of the server cache, built from a hypothesis.
These tests prove that the tools build the requests that they should and read the numbers right.
They are no evidence about the real server.

The text is synthetic. No test holds the content of a real conversation.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from scripts.eval.fre1990 import measure_wait, wait
from scripts.eval.fre1990.fake_model import FakeModel
from scripts.eval.fre1990.stream import RequestStats, parse_stream
from scripts.eval.fre1990.wire import build_body, load_catalog

_SENTINEL = "SYNTHETIC-SOURCE-SENTINEL-4711"


def _corpus() -> list[str]:
    return [
        f"{_SENTINEL} The unit price is 12.50 EUR. Delivery takes {n} days. " * 400 for n in (3, 5)
    ]


def _config(**overrides: Any) -> wait.WaitConfig:
    base: dict[str, Any] = {"sizes": (7_500,), "runs": 1, "include_plain": True}
    base.update(overrides)
    return wait.WaitConfig(**base)


async def _run(plan: wait.RunPlan, config: wait.WaitConfig, model: FakeModel) -> wait.RunRecord:
    return await wait.execute_run(
        plan, config, _corpus(), load_catalog(), model, asyncio.to_thread, None
    )


async def _arm(
    arm: str, *, size: int = 7_500, kind: str = "tool"
) -> tuple[wait.RunRecord, FakeModel]:
    model = FakeModel()
    record = await _run(wait.RunPlan(kind, size, arm, 1), _config(sizes=(size,)), model)
    assert record.error is None, record.error
    return record, model


class TestArms:
    """Each arm sends the requests that the design says, and the numbers come out right."""

    @pytest.mark.asyncio
    async def test_today_sends_no_tool_exchange(self) -> None:
        """The history of today holds no tool message: the next request is small."""
        record, model = await _arm("today")
        roles = [m["role"] for m in model.calls[-1][1]["messages"]]
        assert "tool" not in roles
        assert record.n is not None
        assert record.n.uncached_tokens < 800

    @pytest.mark.asyncio
    async def test_kept_without_repair_reads_the_whole_result_again(self) -> None:
        """The kept history holds the tool result, and the cache does not reach it."""
        record, model = await _arm("kept")
        roles = [m["role"] for m in model.calls[-1][1]["messages"]]
        assert "tool" in roles
        assert record.a is not None and record.n is not None
        assert record.n.uncached_tokens > 0.8 * (record.n.prompt_tokens - 14_000)
        assert record.divergence_message == 2  # the earlier user message changes its form

    @pytest.mark.asyncio
    async def test_the_prefill_arm_sends_one_silent_request_before_the_next_turn(self) -> None:
        """P has the next-turn history, ends in a placeholder user message and caps output at 1."""
        record, model = await _arm("a_prefill")
        assert len(model.calls) == 3
        _, body_p, _ = model.calls[1]
        _, body_n, _ = model.calls[2]
        assert body_p["max_tokens"] == 1
        assert body_p["messages"][-1] == {"role": "user", "content": wait._PLACEHOLDER_USER}
        assert body_p["messages"][:-1] == body_n["messages"][:-1]
        assert record.p is not None and record.n is not None
        assert record.p.uncached_tokens > 0.8 * (record.p.prompt_tokens - 14_000)
        assert record.n.uncached_tokens < 800

    @pytest.mark.asyncio
    async def test_preserve_thinking_is_true_only_where_the_arm_says(self) -> None:
        """The catalog value (false) stays for the other arms, in every request of the run."""
        for arm, expected in (
            ("today", False),
            ("kept", False),
            ("a_prefill", False),
            ("b_preserve", True),
            ("c_exact", True),
        ):
            _, model = await _arm(arm)
            values = {c[1]["chat_template_kwargs"]["preserve_thinking"] for c in model.calls}
            assert values == {expected}, arm

    @pytest.mark.asyncio
    async def test_b_stores_the_reasoning_of_each_tool_call_with_the_exchange(self) -> None:
        """The arm puts the reasoning of every tool call back, and no other message gets one."""
        _, model = await _arm("b_preserve", size=31_000)
        messages = model.calls[-1][1]["messages"]
        calls = [m for m in messages if m["role"] == "assistant" and m.get("tool_calls")]
        assert len(calls) >= 2
        assert all(m.get("reasoning_content") for m in calls)
        assert not any(
            m.get("reasoning_content")
            for m in messages
            if not (m["role"] == "assistant" and m.get("tool_calls"))
        )

    @pytest.mark.asyncio
    async def test_the_exact_repeat_is_the_ceiling(self) -> None:
        """c_exact extends the in-turn request, so the server reads only the new tail."""
        record, _ = await _arm("c_exact")
        assert record.divergence_message is None
        assert record.n is not None
        assert record.n.uncached_tokens < 800

    @pytest.mark.asyncio
    async def test_a_plain_turn_has_nothing_to_repair(self) -> None:
        """After a plain turn today and b_preserve read the same small tail."""
        today, _ = await _arm("today", kind="plain", size=0)
        preserve, _ = await _arm("b_preserve", kind="plain", size=0)
        assert today.n is not None and preserve.n is not None
        assert today.n.uncached_tokens == preserve.n.uncached_tokens


class TestRequests:
    """The bodies are the ones that the real client builds."""

    @pytest.mark.asyncio
    async def test_the_default_body_is_the_catalog_wire(self) -> None:
        """Sampler, thinking and stream flags of the body are the declared ones."""
        _, model = await _arm("today")
        body = model.calls[-1][1]
        assert body["temperature"] == 1.0
        assert body["stream"] is True
        assert body["return_progress"] is True
        assert body["chat_template_kwargs"] == {
            "enable_thinking": True,
            "preserve_thinking": False,
            "reasoning_effort": "high",
        }

    @pytest.mark.asyncio
    async def test_the_start_prompt_and_tools_are_the_real_ones(self) -> None:
        """The system prompt is the gateway's, and the tool list holds the real tools."""
        _, model = await _arm("kept")
        body = model.calls[0][1]
        assert body["messages"][0]["role"] == "system"
        assert len(body["messages"][0]["content"]) > 2_000
        names = {t["function"]["name"] for t in body["tools"]}
        assert {"fetch_url", "web_search"} <= names

    @pytest.mark.asyncio
    async def test_the_session_header_value_is_the_run_session(self) -> None:
        """All requests of a run name one session, and no two runs share one."""
        _, model_1 = await _arm("kept")
        _, model_2 = await _arm("a_prefill")
        assert len({c[0] for c in model_1.calls}) == 1
        assert {c[0] for c in model_1.calls} != {c[0] for c in model_2.calls}

    @pytest.mark.asyncio
    async def test_the_tool_text_has_the_size_that_was_asked_for(self) -> None:
        """The characters of the results are within five percent of the target."""
        for size, results in ((7_500, 1), (31_000, 3)):
            record, model = await _arm("kept", size=size)
            target = size * wait.WaitConfig().chars_per_token
            assert abs(record.result_chars - target) < 0.05 * target
            tools = [m for m in model.calls[0][1]["messages"] if m["role"] == "tool"]
            assert len(tools) == results

    @pytest.mark.asyncio
    async def test_a_body_has_a_nonce_so_no_two_runs_share_a_prompt(self) -> None:
        """Run 1 and run 2 of one cell share the start only."""
        model = FakeModel()
        plan_1 = wait.RunPlan("tool", 7_500, "kept", 1)
        plan_2 = wait.RunPlan("tool", 7_500, "kept", 2)
        await _run(plan_1, _config(), model)
        await _run(plan_2, _config(), model)
        first, second = model.calls[0][1]["messages"], model.calls[2][1]["messages"]
        assert first[0] == second[0]  # the shared start prompt
        assert wait.first_divergence(first, second) == 1
        assert plan_1.nonce != plan_2.nonce


class TestDelayCells:
    """The pause cells: the next question comes minutes after the answer."""

    def test_the_plan_holds_kept_and_the_exact_repeat_at_each_pause(self) -> None:
        """Only the two arms, the pauses of 6 and 30 minutes, one size."""
        plans = wait.plan_delayed(_config())
        assert {(p.arm, p.delay_s, p.size) for p in plans} == {
            (arm, delay, 14_000) for arm in ("kept", "c_exact") for delay in (360, 1_800)
        }
        assert len(plans) == 2 * 2 * 2
        assert len({p.nonce for p in plans}) == len(plans)

    @pytest.mark.asyncio
    async def test_each_run_sends_a_then_pauses_then_sends_n(self) -> None:
        """The pause sits between the two requests, and the runs share the pause clock."""
        model = FakeModel()
        events: list[str] = []
        pauses: list[float] = []

        async def _sleep(seconds: float) -> None:
            pauses.append(seconds)
            events.append(f"sleep {seconds:.0f}")

        def _send(body: dict[str, Any], session: str) -> RequestStats:
            events.append("send")
            return model(body, session)

        config = _config(delays_s=(360, 1_800), delay_runs=1, delay_size=7_500)
        records = await wait.execute_delayed(
            wait.plan_delayed(config),
            config,
            _corpus(),
            load_catalog(),
            _send,
            asyncio.to_thread,
            None,
            sleep=_sleep,
        )
        assert [r.error for r in records] == [None] * 4
        assert sorted(pauses) == [360, 360, 1_800, 1_800]
        by_session: dict[str, list[str]] = {}
        for session, body, _ in model.calls:
            by_session.setdefault(session, []).append(
                "n" if body["max_tokens"] == config.n_max_tokens else "a"
            )
        assert all(order == ["a", "n"] for order in by_session.values())
        assert {r.plan.delay_s for r in records} == {360, 1_800}

    def test_the_stop_time_moves_to_the_next_day_when_it_has_passed(self) -> None:
        """The deadline is always ahead of now."""
        assert measure_wait._deadline("21:15") > datetime.now(timezone.utc)


class TestSummary:
    """The table reads the runs right."""

    def _record(
        self, run: int, ttft: float, *, waited: float = 0.0, error: str | None = None
    ) -> wait.RunRecord:
        stats = RequestStats(100, 40, 1, ttft, None, ttft, ttft * 1000, "", "", "length", waited)
        return wait.RunRecord(
            plan=wait.RunPlan("tool", 7_500, "kept", run),
            a=stats,
            n=stats,
            disturbed=waited > 1,
            error=error,
        )

    def test_median_and_range_leave_out_a_disturbed_run_and_a_fault(self) -> None:
        """Three good runs count. A run that waited for Seshat, and a fault, do not."""
        records = [
            self._record(1, 5.0),
            self._record(2, 9.0),
            self._record(3, 7.0),
            self._record(4, 90.0, waited=30.0),
            self._record(5, 1.0, error="boom"),
        ]
        (cell,) = wait.summarise(records)
        assert (cell.runs, cell.skipped) == (3, 2)
        assert cell.stats["n_ttft_s"] == {"median": 7.0, "min": 5.0, "max": 9.0}
        assert cell.stats["n_cached_tokens"] == {"median": 40, "min": 40, "max": 40}

    def test_the_plan_runs_each_cell_the_same_number_of_times(self) -> None:
        """Run 1 of every cell comes before run 2 of any cell."""
        plans = wait.plan_runs(_config(sizes=(7_500, 14_000), runs=3))
        assert len(plans) == 3 * (2 * len(wait.ARMS) + len(wait.PLAIN_ARMS))
        assert [p.run for p in plans] == sorted(p.run for p in plans)

    def test_the_sse_parser_reads_timings_and_cache(self) -> None:
        """The first generated token sets the first-token time. Progress chunks do not."""
        lines = [
            'data: {"choices": [], "prompt_progress": {"total": 10, "processed": 5}}',
            'data: {"choices": [{"delta": {"reasoning_content": "hm"}}]}',
            'data: {"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}], '
            '"timings": {"prompt_ms": 12.5, "cache_n": 7}}',
            'data: {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2, '
            '"prompt_tokens_details": {"cached_tokens": 7}}}',
            "data: [DONE]",
        ]
        stats = parse_stream(lines, 0.0)
        assert (stats.prompt_tokens, stats.cached_tokens, stats.completion_tokens) == (10, 7, 2)
        assert stats.prefill_ms == 12.5
        assert stats.content == "Hi"
        assert stats.reasoning == "hm"
        assert stats.finish_reason == "stop"


class TestCommandLine:
    """The real run needs a slot, a polite wrapper and the quiet hours of the owner."""

    def _args(self, *extra: str) -> Any:
        return measure_wait.parse_args(["--source", "x.json", "--out", "/tmp/out.json", *extra])

    def test_a_real_run_without_a_slot_is_refused(self) -> None:
        """No --slot-granted, no run."""
        reason = measure_wait.check_real_run_allowed(self._args("--polite", "p.py"))
        assert reason is not None and "slot" in reason

    def test_a_real_run_without_the_polite_wrapper_is_refused(self) -> None:
        """Every request must wait while Seshat works."""
        reason = measure_wait.check_real_run_allowed(self._args("--slot-granted"))
        assert reason is not None and "polite" in reason

    def test_no_run_in_the_quiet_hours_without_the_word_of_the_owner(self) -> None:
        """From 21:30 UTC the model is the owner's, until the owner says that it is back."""
        late = datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc)
        args = self._args("--slot-granted", "--polite", "p.py")
        assert measure_wait.check_real_run_allowed(args, late) is not None
        args_back = self._args("--slot-granted", "--polite", "p.py", "--qwen-is-back")
        assert measure_wait.check_real_run_allowed(args_back, late) is None
        noon = datetime(2026, 12, 24, 17, 45, tzinfo=timezone.utc)
        assert measure_wait.check_real_run_allowed(args, noon) is None

    def test_the_fake_run_needs_none_of_them(self) -> None:
        """The model of the cache sends nothing."""
        assert measure_wait.check_real_run_allowed(self._args("--fake")) is None

    def test_the_output_path_must_lie_outside_the_repository(self) -> None:
        """Results hold numbers, but a result file does not belong in the tree."""
        with pytest.raises(SystemExit):
            measure_wait._check_out_path(Path(measure_wait._REPO_ROOT) / "telemetry" / "x.json")

    def test_a_fake_run_writes_numbers_and_no_source_text(self, tmp_path: Path) -> None:
        """The whole tool runs end to end, and the result file holds no text of the source."""
        source = tmp_path / "conv.json"
        source.write_text(
            json.dumps({"messages": [{"role": "tool", "content": c} for c in _corpus()]}),
            encoding="utf-8",
        )
        out = tmp_path / "result.json"
        code = measure_wait.main(
            [
                "--fake",
                "--source",
                str(source),
                "--out",
                str(out),
                "--sizes",
                "7500",
                "--runs",
                "1",
                "--arms",
                "kept",
                "a_prefill",
                "--no-plain",
                "--delays-min",
            ]
        )
        assert code == 0
        text = out.read_text(encoding="utf-8")
        document = json.loads(text)
        assert _SENTINEL not in text
        assert "unit price" not in text
        assert [c["arm"] for c in document["summary"]] == ["kept", "a_prefill"]
        assert document["warm_start"]["prompt_tokens"] > 0


class TestWire:
    """The wire body is the one of the real client."""

    @pytest.mark.asyncio
    async def test_preserve_thinking_is_set_in_the_template_arguments_only(self) -> None:
        """Nothing else of the body changes with the flag."""
        catalog = load_catalog()
        messages = [{"role": "user", "content": "hello"}]
        off = await build_body(catalog, messages, system_prompt="s", tools=None, max_tokens=4)
        on = await build_body(
            catalog, messages, system_prompt="s", tools=None, max_tokens=4, preserve_thinking=True
        )
        assert off["chat_template_kwargs"]["preserve_thinking"] is False
        assert on["chat_template_kwargs"]["preserve_thinking"] is True
        assert {k: v for k, v in on.items() if k != "chat_template_kwargs"} == {
            k: v for k, v in off.items() if k != "chat_template_kwargs"
        }
        assert off["max_tokens"] == 4
