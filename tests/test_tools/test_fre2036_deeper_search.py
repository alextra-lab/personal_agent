"""FRE-2036: the main model can ask ``web_search`` for full results, with a limit in the program.

Provider HTTP runs on ``httpx.MockTransport`` (the fixtures of ``test_web_search``). No network and
no key is needed. Each test uses its own trace id: the limit counts full searches per turn.
"""

import asyncio
import json
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from personal_agent.config.governance_loader import load_governance_config
from personal_agent.governance.sub_agent_tools import clamp_sub_agent_tool_params
from personal_agent.telemetry.trace import TraceContext
from personal_agent.tools import web
from personal_agent.tools.contract import render_content
from personal_agent.tools.web import (
    MAX_FULL_SEARCHES_PER_TURN,
    SIZE_EXAMPLE,
    SIZE_TEXT,
    SIZE_TEXT_GLIMMER,
    web_search_executor,
    web_search_tool,
    with_glimmer_size_text,
    without_size_option,
)
from tests._helpers.permissions import use_rules
from tests.test_tools.test_web_search import _error, _Providers

_FULL_EXA = {"contents": {"highlights": {"maxCharacters": 2000}}}
_BRIEF_EXA = {"contents": {"highlights": {"maxCharacters": 800}}}


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("personal_agent.tools.web.settings.exa_api_key", SecretStr("exa-test"))
    monkeypatch.setattr("personal_agent.tools.web.settings.brave_api_key", SecretStr("brave-test"))


class _Recorder(_Providers):
    """Providers that keep the body of every Exa request, in order."""

    def __init__(self, **kwargs: httpx.Response) -> None:
        super().__init__(**kwargs)
        self.exa_bodies: list[dict] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.exa.ai":
            self.exa_bodies.append(json.loads(request.content))
        return super()._handle(request)


def _ctx() -> TraceContext:
    return TraceContext.new_trace()


async def _search(providers: _Providers, ctx: TraceContext, **kwargs: object) -> dict:
    with (
        patch("personal_agent.tools.web.create_guarded_http_client", providers.client),
        patch("personal_agent.tools.web.record_vendor_cost", AsyncMock()),
    ):
        return await web_search_executor(ctx=ctx, **{"query": "paris temperature", **kwargs})


def _sizes(providers: _Recorder) -> list[str]:
    return [
        "full" if b["contents"] == _FULL_EXA["contents"] else "brief" for b in providers.exa_bodies
    ]


# ── The option in the definition ───────────────────────────────────────────────


def test_the_definition_has_the_size_option() -> None:
    """The tool declares ``size`` (the execution layer drops an undeclared argument)."""
    size = next(p for p in web_search_tool.parameters if p.name == "size")
    assert size.json_schema is not None and size.json_schema["enum"] == ["brief", "full"]
    assert not size.required
    assert SIZE_TEXT in web_search_tool.description
    assert SIZE_EXAMPLE in web_search_tool.description


def test_the_default_text_claims_no_reading_speed() -> None:
    """A primary that is not Glimmer gets no number of Glimmer's reading speed."""
    assert not any(ch.isdigit() for ch in SIZE_TEXT.replace("two", ""))
    assert "375" not in web_search_tool.description
    assert "seconds" not in web_search_tool.description


def test_the_glimmer_text_is_the_text_that_was_tested() -> None:
    """Word for word the paragraph of the test of 2026-12-31 (0 full of 43 first searches)."""
    assert SIZE_TEXT_GLIMMER == (
        "\n\nSize: 'brief' (default) returns short excerpts. 'full' returns longer excerpts. Why "
        "brief is the default: you read new text slowly, about 375 tokens a second. A full search "
        "adds about 10,000 tokens, so each one makes the person wait about 25 seconds longer, and "
        "three make it more than a minute. In a blind test, answers from brief results were as "
        "good as answers from full results. Use 'full' in two cases only: the person asks you to "
        "look deeper, in detail or thoroughly, or a brief result showed the right page but not "
        "the detail you need. At most two full searches run for one question."
    )


def _llm_definition() -> list[dict]:
    from personal_agent.tools.registry import ToolRegistry

    registry = ToolRegistry()
    registry.register(web_search_tool, web_search_executor)
    return registry.get_tool_definitions_for_llm()


def test_glimmer_gets_its_paragraph_and_nothing_else_changes() -> None:
    """Only the size paragraph differs between the two texts; the original is not changed."""
    base = _llm_definition()
    glimmer = with_glimmer_size_text(base)
    assert base[0]["function"]["description"] == web_search_tool.description
    assert glimmer[0]["function"]["description"] == web_search_tool.description.replace(
        SIZE_TEXT, SIZE_TEXT_GLIMMER
    )
    assert glimmer[0]["function"]["parameters"] == base[0]["function"]["parameters"]


def test_a_helper_sees_no_size_in_property_text_or_example() -> None:
    """The helper definition has no ``size`` property, no size paragraph and no size example."""
    helper = without_size_option(_llm_definition())[0]["function"]
    assert "size" not in helper["parameters"]["properties"]
    assert "size" not in helper["description"].lower()
    assert "brief" not in helper["description"] and "'full'" not in helper["description"]
    assert helper["description"].endswith('categories="it").')


def test_a_helper_that_names_size_gets_brief() -> None:
    """The sub-agent principal pins ``size`` to brief, named or not."""
    governance = load_governance_config()
    named, _ = clamp_sub_agent_tool_params("web_search", {"query": "q", "size": "full"}, governance)
    omitted, _ = clamp_sub_agent_tool_params("web_search", {"query": "q"}, governance)
    assert named["size"] == "brief" and omitted["size"] == "brief"


# ── What a search sends ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_full_search_sends_the_full_sizes_and_has_no_size_key() -> None:
    """A full search sends the full sizes, and the result has no ``size`` key."""
    providers = _Recorder()

    result = await _search(providers, _ctx(), size="full")

    assert providers.exa_bodies[0]["numResults"] == 10
    assert providers.exa_bodies[0]["contents"] == _FULL_EXA["contents"]
    assert providers.brave_params["maximum_number_of_tokens"] == "8192"
    assert "size" not in result
    assert "note" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["brief", None, "", "huge", "BRIEF"])
async def test_any_other_value_is_brief(value: str | None) -> None:
    """Any value but full runs brief, and takes no slot."""
    providers = _Recorder()
    ctx = _ctx()

    await _search(providers, ctx, size=value)
    await _search(providers, ctx, size=value)
    await _search(providers, ctx, size="full")

    assert _sizes(providers) == ["brief", "brief", "full"]


@pytest.mark.asyncio
async def test_the_value_is_read_without_case_or_spaces() -> None:
    """The value of ``size`` is read without case and spaces."""
    providers = _Recorder()

    await _search(providers, _ctx(), size=" FULL ")

    assert _sizes(providers) == ["full"]


# ── The limit of two full searches for each turn ──────────────────────────────


@pytest.mark.asyncio
async def test_the_third_full_search_of_a_turn_runs_brief_and_says_so() -> None:
    """The third full search of a turn runs brief, and the result says so in one sentence."""
    providers = _Recorder()
    ctx = _ctx()

    results = [await _search(providers, ctx, size="full") for _ in range(3)]

    assert MAX_FULL_SEARCHES_PER_TURN == 2
    assert _sizes(providers) == ["full", "full", "brief"]
    assert "note" not in results[0] and "note" not in results[1]
    note = results[2]["note"]
    assert note.startswith("This search ran brief, not full")
    assert note.count(".") == 1, "one sentence"


@pytest.mark.asyncio
async def test_four_calls_at_the_same_time_run_two_full_and_two_brief() -> None:
    """Glimmer sends up to four calls at once: the check cannot wait for a result."""
    providers = _Recorder()
    ctx = _ctx()

    results = await asyncio.gather(*(_search(providers, ctx, size="full") for _ in range(4)))

    assert sorted(_sizes(providers)) == ["brief", "brief", "full", "full"]
    assert sum("note" in r for r in results) == 2


@pytest.mark.asyncio
async def test_another_turn_has_its_own_two_slots() -> None:
    """The limit is per turn: another trace id has its own two slots."""
    providers = _Recorder()
    first, second = _ctx(), _ctx()

    for ctx in (first, first, first, second):
        await _search(providers, ctx, size="full")

    assert _sizes(providers) == ["full", "full", "brief", "full"]


@pytest.mark.asyncio
async def test_a_call_with_no_query_takes_no_slot() -> None:
    """A call that fails before it is sent is not counted."""
    providers = _Recorder()
    ctx = _ctx()

    with pytest.raises(web.WebSearchError):
        await _search(providers, ctx, query="  ", size="full")
    for _ in range(3):
        await _search(providers, ctx, size="full")

    assert _sizes(providers) == ["full", "full", "brief"]


@pytest.mark.asyncio
async def test_a_refused_call_takes_no_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """The permission rules of the execution layer refuse a call before the executor runs."""
    from personal_agent.brainstem.mode_manager import ModeManager
    from personal_agent.tools.executor import ToolExecutionLayer
    from personal_agent.tools.registry import ToolRegistry

    registry = ToolRegistry()
    registry.register(web_search_tool, web_search_executor)
    governance = load_governance_config()
    layer = ToolExecutionLayer(
        registry=registry,
        governance_config=governance,
        mode_manager=ModeManager(governance_config=governance),
    )
    providers = _Recorder()
    ctx = _ctx()
    use_rules(monkeypatch, deny=["web_search"])
    with (
        patch("personal_agent.tools.web.create_guarded_http_client", providers.client),
        patch("personal_agent.tools.web.record_vendor_cost", AsyncMock()),
    ):
        refused = await layer.execute_tool("web_search", {"query": "q", "size": "full"}, ctx)
    assert not refused.success and providers.exa_bodies == []

    for _ in range(3):
        await _search(providers, ctx, size="full")

    assert _sizes(providers) == ["full", "full", "brief"]


@pytest.mark.asyncio
async def test_a_search_that_no_provider_served_gives_its_slot_back() -> None:
    """The retry of a failed search may run full: the model got nothing from the first."""
    down = httpx.Response(500, json={"error": "x"}, request=httpx.Request("POST", "https://x"))
    providers = _Recorder(exa=down, brave=down)
    ctx = _ctx()

    with pytest.raises(web.WebSearchError):
        await _search(providers, ctx, size="full")
    ok = _Recorder()
    for _ in range(3):
        await _search(ok, ctx, size="full")

    assert _sizes(ok) == ["full", "full", "brief"]


@pytest.mark.asyncio
async def test_a_search_that_one_provider_served_keeps_its_slot() -> None:
    """A search that one provider served counts: the model has its results."""
    providers = _Recorder(brave=_error(500, "https://api.search.brave.com"))
    ctx = _ctx()

    for _ in range(3):
        await _search(providers, ctx, size="full")

    assert _sizes(providers) == ["full", "full", "brief"]


@pytest.mark.asyncio
async def test_the_facts_check_takes_no_slot() -> None:
    """The facts check takes no slot of the model's turn."""
    providers = _Recorder()
    ctx = _ctx()
    with (
        patch("personal_agent.tools.web.create_guarded_http_client", providers.client),
        patch("personal_agent.tools.web.record_vendor_cost", AsyncMock()),
    ):
        await web.search_for_fact_check("q", ctx=ctx)
        await web.search_for_fact_check("q", ctx=ctx)
        await web.search_for_fact_check("q", ctx=ctx)
    for _ in range(2):
        await _search(providers, ctx, size="full")

    assert _sizes(providers) == ["full"] * 5


def test_the_count_is_bounded() -> None:
    """The map of counts keeps at most the bound, the oldest turn first."""
    for _ in range(web._FULL_SEARCHES_MAX_TURNS + 50):
        web._take_full_slot(str(uuid4()))
    assert len(web._full_searches) == web._FULL_SEARCHES_MAX_TURNS


# ── A full search for recent things keeps its newest results and its note ──────


def _long_exa(count: int, chars: int) -> httpx.Response:
    """Exa results, one for each day of December, each with a long excerpt."""
    return httpx.Response(
        200,
        json={
            "results": [
                {
                    "title": f"Day {day:02d}",
                    "url": f"https://news.example/{day:02d}",
                    "highlights": [f"event of day {day:02d} " + "text " * (chars // 5)],
                    "publishedDate": f"2026-12-{day:02d}T08:00:00.000Z",
                }
                for day in range(1, count + 1)
            ]
        },
    )


@pytest.mark.asyncio
async def test_a_full_news_result_over_the_bound_keeps_the_newest_results_and_the_note() -> None:
    """The contract cuts from the end; the oldest results go first, so the newest and the note stay."""
    providers = _Recorder(exa=_long_exa(24, 5_000), brave=_error(500, "https://x"))

    result = await _search(providers, _ctx(), categories="news", size="full")
    content = render_content(
        output=result,
        error_detail=None,
        max_result_tokens=web_search_tool.max_result_tokens,
        truncation_next_action=web_search_tool.truncation_next_action or "",
    )

    parsed = json.loads(content)
    assert "truncated" not in parsed, "the contract must not cut this result"
    titles = [r["title"] for r in parsed["results"]]
    assert titles[-1] == "Day 24", "the newest result stays"
    assert titles == sorted(titles) and len(titles) < 24
    assert parsed["result_count"] == len(titles)
    assert "newest last" in parsed["note"]
    assert "older results were left out" in parsed["note"]


@pytest.mark.asyncio
async def test_a_news_result_within_the_bound_is_unchanged() -> None:
    """A news result that fits the bound keeps every result and says nothing about omitted ones."""
    providers = _Recorder(exa=_long_exa(5, 300), brave=_error(500, "https://x"))

    result = await _search(providers, _ctx(), categories="news")

    assert result["result_count"] == 5
    assert "left out" not in result["note"]


@pytest.mark.asyncio
async def test_a_downgraded_news_search_has_both_notes() -> None:
    """A full news search that ran brief says both: the date note and the downgrade."""
    providers = _Recorder()
    ctx = _ctx()
    for _ in range(2):
        await _search(providers, ctx, categories="news", size="full")

    result = await _search(providers, ctx, categories="news", size="full")

    assert "newest last" in result["note"] and "ran brief, not full" in result["note"]


def test_the_tool_list_of_a_worker_has_no_size() -> None:
    """The worker loop builds its definitions with ``_build_tool_defs``."""
    from personal_agent.orchestrator.sub_agent import _build_tool_defs

    defs = _build_tool_defs(["web_search"])

    assert defs is not None
    function = defs[0]["function"]
    assert "size" not in function["parameters"]["properties"]
    assert SIZE_TEXT not in function["description"] and SIZE_EXAMPLE not in function["description"]
    assert "size" not in json.dumps(defs).lower().replace("result_size", "")


@pytest.mark.asyncio
async def test_a_cancelled_call_gives_its_slot_back() -> None:
    """A timeout of the tool layer cancels the call: the model got nothing, so the slot returns."""

    async def _hang(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError("not reached")

    hanging = _Recorder()
    hanging.client = lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(_hang))  # type: ignore[method-assign]
    ctx = _ctx()

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_search(hanging, ctx, size="full"), timeout=0.2)
    ok = _Recorder()
    for _ in range(3):
        await _search(ok, ctx, size="full")

    assert _sizes(ok) == ["full", "full", "brief"]
