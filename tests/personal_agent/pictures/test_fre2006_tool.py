"""FRE-2006: the tool ``show_pictures`` with a fake vendor and a fake picture server. Invented data only.

The vendor and the picture sites are one ``httpx.MockTransport``. The store is a fake in memory (the
real table is tested in ``test_fre2006_db.py``). Acceptance: one call, several subjects, in order;
a failed picture keeps its place; at most 2 for each subject and 8 for each answer; the deadline.
"""

# ruff: noqa: D103, D101, D102, D107

from __future__ import annotations

import asyncio
import io
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr

from personal_agent.config import settings
from personal_agent.pictures import download, store
from personal_agent.telemetry import TraceContext
from personal_agent.tools import pictures as tool

pytestmark = pytest.mark.asyncio

USER = UUID("00000000-0000-4000-8000-0000000000a1")
SESSION = UUID("00000000-0000-4000-8000-0000000000b1")
TRACE = "0123456789abcdef0123456789abcdef"


def _jpeg(color: tuple[int, int, int]) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (120, 90), color).save(out, format="JPEG")
    return out.getvalue()


@dataclass
class FakeWorld:
    """The vendor and the sites. ``sites`` maps a path to a response maker; the vendor maps a query."""

    results: dict[str, list[str]] = field(default_factory=dict)  # subject -> picture paths
    sites: dict[str, Callable[[], httpx.Response]] = field(default_factory=dict)
    searches: list[httpx.Request] = field(default_factory=list)
    fetched: list[str] = field(default_factory=list)
    vendor_status: int = 200

    def handler(self, request: httpx.Request) -> httpx.Response | Any:
        if request.url.host == "api.search.brave.com":
            self.searches.append(request)
            if self.vendor_status != 200:
                return httpx.Response(self.vendor_status, content=b"{}")
            subject = request.url.params["q"]
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": f"{subject} {i}",
                            "url": f"https://pages.example.test/{subject.replace(' ', '-')}-{i}",
                            "source": "pages.example.test",
                            "properties": {"url": f"https://img.example.test{path}"},
                        }
                        for i, path in enumerate(self.results.get(subject, []), start=1)
                    ]
                },
            )
        self.fetched.append(request.url.path)
        return self.sites[request.url.path]()


@dataclass
class FakeStore:
    rows: list[store.PictureMeta] = field(default_factory=list)
    new: list[store.NewPicture] = field(default_factory=list)
    preset: int = 0

    async def used_places(self, user_id: UUID, session_id: UUID, trace_id: str) -> int:
        return self.preset + len(self.rows)

    async def add_pictures(
        self, user_id: UUID, session_id: UUID, trace_id: str, items: list[store.NewPicture]
    ) -> list[store.PictureMeta]:
        out = []
        for item in items[: store.MAX_PER_ANSWER - self.preset - len(self.rows)]:
            self.new.append(item)
            meta = store.PictureMeta(
                id=uuid4(),
                position=self.preset + len(self.rows) + 1,
                subject=item.subject,
                title=item.title,
                site=item.site,
                page_url=item.page_url,
                status="ok" if item.webp is not None else "failed",
                width=item.width,
                height=item.height,
            )
            self.rows.append(meta)
            out.append(meta)
        return out


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> FakeWorld:
    w = FakeWorld()
    monkeypatch.setattr(settings, "brave_api_key", SecretStr("test-key-not-real"))
    monkeypatch.setattr(settings, "pictures_deadline_seconds", 10)
    real = download.make_picture_client

    def make(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(w.handler), **kwargs)

    monkeypatch.setattr(tool, "make_picture_client", make)

    async def public(hostname: str) -> bool:
        return False

    monkeypatch.setattr("personal_agent.tools.fetch._resolves_to_private_or_internal", public)
    return w


@pytest.fixture
def fake_store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    monkeypatch.setattr(store, "used_places", fake.used_places)
    monkeypatch.setattr(store, "add_pictures", fake.add_pictures)
    return fake


@pytest.fixture
def costs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def record(**kwargs: Any) -> None:
        rows.append(kwargs)

    monkeypatch.setattr(tool, "record_vendor_cost", record)
    monkeypatch.setattr(tool.web_search_alerts, "note_search_served", lambda **kw: None)
    return rows


def _ctx() -> TraceContext:
    return TraceContext(trace_id=TRACE, user_id=USER, session_id=str(SESSION))


def _site_ok(color: tuple[int, int, int] = (200, 10, 10)) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(200, content=_jpeg(color))


# -- AC 1: several subjects in one call, in order ---------------------------------------------------


async def test_three_subjects_give_a_labeled_row_in_the_order_named_in_one_call(
    world: FakeWorld, fake_store: FakeStore, costs: list[dict[str, Any]]
) -> None:
    for name in ("a", "b", "c"):
        world.sites[f"/{name}1.jpg"] = _site_ok()
        world.sites[f"/{name}2.jpg"] = _site_ok()
    world.results = {
        "Eiffel Tower": ["/a1.jpg", "/a2.jpg"],
        "Notre-Dame": ["/b1.jpg", "/b2.jpg"],
        "Louvre": ["/c1.jpg", "/c2.jpg"],
    }
    started = time.monotonic()
    out = await tool.show_pictures_executor(["Eiffel Tower", "Notre-Dame", "Louvre"], ctx=_ctx())
    assert time.monotonic() - started < 5
    assert [s["subject"] for s in out["subjects"]] == ["Eiffel Tower", "Notre-Dame", "Louvre"]  # type: ignore[index]
    assert [m.subject for m in fake_store.rows] == ["Eiffel Tower"] * 2 + ["Notre-Dame"] * 2 + [
        "Louvre"
    ] * 2
    assert [m.position for m in fake_store.rows] == [1, 2, 3, 4, 5, 6]
    assert all(
        m.title and m.site == "pages.example.test" and m.page_url.startswith("https://")
        for m in fake_store.rows
    )
    assert all(i.webp and i.width and i.height for i in fake_store.new)
    assert out["shown"] == 6
    # One vendor request for each subject, and every one asked for strict safe search.
    assert len(world.searches) == 3
    assert {r.url.params["safesearch"] for r in world.searches} == {"strict"}
    # The cost of each billed request is recorded, with its own model id and purpose.
    assert [c["purpose"] for c in costs] == ["picture_search"] * 3
    assert {c["model"] for c in costs} == {"brave/images"} and {c["provider"] for c in costs} == {
        "brave"
    }
    assert all(c["cost_usd"] == settings.brave_search_cost_per_call_usd for c in costs)


async def test_the_result_for_the_model_holds_titles_and_links_but_no_bytes(
    world: FakeWorld, fake_store: FakeStore, costs: list[dict[str, Any]]
) -> None:
    world.sites["/a1.jpg"] = _site_ok()
    world.results = {"Fennec fox": ["/a1.jpg"]}
    out = await tool.show_pictures_executor(["Fennec fox"], ctx=_ctx())
    text = json.dumps(out)
    first = out["subjects"][0]["pictures"][0]  # type: ignore[index]
    assert set(first) == {"n", "title", "site", "link", "shown"}
    assert "JFIF" not in text and "RIFF" not in text and "base64" not in text
    assert first["link"] == "https://pages.example.test/Fennec-fox-1"


# -- AC 2: a picture that cannot be fetched keeps its place ---------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(lambda: httpx.Response(404), id="404"),
        pytest.param(
            lambda: httpx.Response(
                200,
                content=b'<svg xmlns="http://www.w3.org/2000/svg"/>',
                headers={"content-type": "image/png"},
            ),
            id="svg-as-png",
        ),
        pytest.param(
            lambda: httpx.Response(200, content=b"plain text, no picture"), id="not-a-picture"
        ),
        pytest.param(
            lambda: httpx.Response(200, content=b"\x00" * (10 * 1024 * 1024 + 1)), id="too-large"
        ),
    ],
)
async def test_a_picture_that_fails_keeps_its_place_with_title_and_link(
    bad: Callable[[], httpx.Response],
    world: FakeWorld,
    fake_store: FakeStore,
    costs: list[dict[str, Any]],
) -> None:
    world.sites["/bad.jpg"] = bad
    world.results = {"Louvre": ["/bad.jpg"]}
    out = await tool.show_pictures_executor(["Louvre"], ctx=_ctx())
    [meta] = fake_store.rows
    assert (
        meta.status == "failed"
        and meta.title == "Louvre 1"
        and meta.page_url.startswith("https://")
    )
    assert fake_store.new[0].webp is None
    assert out["subjects"][0]["pictures"][0]["shown"] is False  # type: ignore[index]
    assert out["shown"] == 0


async def test_a_good_spare_result_takes_the_place_of_a_failed_one(
    world: FakeWorld, fake_store: FakeStore, costs: list[dict[str, Any]]
) -> None:
    world.sites["/bad.jpg"] = lambda: httpx.Response(500)
    world.sites["/g1.jpg"] = _site_ok()
    world.sites["/g2.jpg"] = _site_ok()
    world.sites["/g3.jpg"] = _site_ok()
    world.results = {"Louvre": ["/bad.jpg", "/g1.jpg", "/g2.jpg", "/g3.jpg"]}
    await tool.show_pictures_executor(["Louvre"], ctx=_ctx())
    assert [m.status for m in fake_store.rows] == ["ok", "ok"]
    assert [m.title for m in fake_store.rows] == ["Louvre 2", "Louvre 3"]


async def test_one_good_and_one_failed_shows_both_places(
    world: FakeWorld, fake_store: FakeStore, costs: list[dict[str, Any]]
) -> None:
    world.sites["/g.jpg"] = _site_ok()
    world.sites["/bad.jpg"] = lambda: httpx.Response(404)
    world.results = {"Louvre": ["/g.jpg", "/bad.jpg"]}
    await tool.show_pictures_executor(["Louvre"], ctx=_ctx())
    assert sorted(m.status for m in fake_store.rows) == ["failed", "ok"]


async def test_a_private_address_in_a_result_is_never_requested(
    world: FakeWorld,
    fake_store: FakeStore,
    costs: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def only_private(hostname: str) -> bool:
        return hostname == "img.example.test"

    monkeypatch.setattr("personal_agent.tools.fetch._resolves_to_private_or_internal", only_private)
    world.sites["/a.jpg"] = _site_ok()
    world.results = {"Louvre": ["/a.jpg"]}
    await tool.show_pictures_executor(["Louvre"], ctx=_ctx())
    assert world.fetched == [] and fake_store.rows[0].status == "failed"


# -- the limits -----------------------------------------------------------------------------------


async def test_at_most_two_for_each_subject_and_eight_for_each_answer(
    world: FakeWorld, fake_store: FakeStore, costs: list[dict[str, Any]]
) -> None:
    subjects = [f"S{i}" for i in range(6)]
    for i, name in enumerate(subjects):
        world.results[name] = [f"/{i}-{k}.jpg" for k in range(5)]
        for k in range(5):
            world.sites[f"/{i}-{k}.jpg"] = _site_ok()
    out = await tool.show_pictures_executor(subjects, ctx=_ctx())
    per_subject = {s: sum(1 for m in fake_store.rows if m.subject == s) for s in subjects}
    assert per_subject == {"S0": 2, "S1": 2, "S2": 2, "S3": 2, "S4": 0, "S5": 0}
    assert len(fake_store.rows) == 8
    rows = out["subjects"]  # type: ignore[index]
    assert rows[4]["skipped"].startswith("no free place") and rows[5]["pictures"] == []
    assert len(world.searches) == 4, "a subject with no place is not searched"


async def test_places_of_earlier_calls_of_the_turn_count_against_the_eight(
    world: FakeWorld, fake_store: FakeStore, costs: list[dict[str, Any]]
) -> None:
    fake_store.preset = 7
    for k in range(2):
        world.sites[f"/{k}.jpg"] = _site_ok()
    world.results = {"A": ["/0.jpg", "/1.jpg"], "B": ["/0.jpg"]}
    await tool.show_pictures_executor(["A", "B"], ctx=_ctx())
    assert len(fake_store.rows) == 1 and fake_store.rows[0].subject == "A"


async def test_a_full_answer_refuses_another_call(
    world: FakeWorld, fake_store: FakeStore, costs: list[dict[str, Any]]
) -> None:
    fake_store.preset = 8
    with pytest.raises(tool.PicturesToolError) as err:
        await tool.show_pictures_executor(["A"], ctx=_ctx())
    assert err.value.code == "answer_full" and world.searches == [] and costs == []


async def test_a_subject_with_no_result_says_so(
    world: FakeWorld, fake_store: FakeStore, costs: list[dict[str, Any]]
) -> None:
    world.sites["/a.jpg"] = _site_ok()
    world.results = {"A": ["/a.jpg"], "Nothing here": []}
    out = await tool.show_pictures_executor(["A", "Nothing here"], ctx=_ctx())
    assert out["subjects"][1]["skipped"] == "no picture found"  # type: ignore[index]
    assert len(costs) == 2, "the empty search was billed"


async def test_the_deadline_holds_when_a_site_is_slow_and_the_place_keeps_its_title(
    world: FakeWorld,
    fake_store: FakeStore,
    costs: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "pictures_deadline_seconds", 1)
    world.sites["/fast.jpg"] = _site_ok()

    class Slow(httpx.AsyncBaseTransport):
        def __init__(self, inner: FakeWorld) -> None:
            self.inner = inner

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/slow.jpg":
                await asyncio.sleep(30)
            return self.inner.handler(request)  # type: ignore[return-value]

    real = download.make_picture_client
    monkeypatch.setattr(tool, "make_picture_client", lambda **kw: real(transport=Slow(world), **kw))
    world.results = {"A": ["/fast.jpg", "/slow.jpg"]}
    started = time.monotonic()
    out = await tool.show_pictures_executor(["A"], ctx=_ctx())
    elapsed = time.monotonic() - started
    assert elapsed < 3, f"the call took {elapsed:.1f} s past a 1 s deadline"
    assert sorted(m.status for m in fake_store.rows) == ["failed", "ok"]
    assert out["shown"] == 1


# -- failures of the vendor -----------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 403])
async def test_a_plan_without_images_is_a_clear_failure_and_is_not_billed(
    status: int, world: FakeWorld, fake_store: FakeStore, costs: list[dict[str, Any]]
) -> None:
    world.vendor_status = 403 if status == 403 else 400
    if status == 400:
        real = world.handler
        world.handler = lambda r: (  # type: ignore[method-assign]
            httpx.Response(400, content=b'{"error":{"code":"OPTION_NOT_IN_PLAN"}}')
            if r.url.host == "api.search.brave.com"
            else real(r)
        )
    with pytest.raises(tool.PicturesToolError) as err:
        await tool.show_pictures_executor(["A"], ctx=_ctx())
    assert err.value.code == "search_unavailable" and not err.value.retryable
    assert costs == [] and fake_store.rows == []


async def test_no_key_is_a_clear_failure(
    world: FakeWorld,
    fake_store: FakeStore,
    costs: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "brave_api_key", None)
    with pytest.raises(tool.PicturesToolError) as err:
        await tool.show_pictures_executor(["A"], ctx=_ctx())
    assert err.value.code == "search_unavailable" and world.searches == []


# -- the arguments and the identity ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (["A", " b  c ", "a", ""], ["A", "b c"]),
        ('["One", "Two"]', ["One", "Two"]),
        ("One\nTwo\n", ["One", "Two"]),
        ([f"s{i}" for i in range(12)], [f"s{i}" for i in range(8)]),
        ([1, None, "ok"], ["ok"]),
        (None, []),
        (5, []),
    ],
)
async def test_subjects_are_read_from_a_list_json_text_or_lines(
    raw: object, expected: list[str]
) -> None:
    assert tool.parse_subjects(raw) == expected


async def test_no_subject_is_a_failure(world: FakeWorld, fake_store: FakeStore) -> None:
    with pytest.raises(tool.PicturesToolError) as err:
        await tool.show_pictures_executor([], ctx=_ctx())
    assert err.value.code == "missing_subjects"


async def test_a_call_with_no_user_or_session_is_refused(
    world: FakeWorld, fake_store: FakeStore
) -> None:
    for ctx in (
        TraceContext(trace_id=TRACE, user_id=None, session_id=str(SESSION)),
        TraceContext(trace_id=TRACE, user_id=USER, session_id=None),
        TraceContext(trace_id=TRACE, user_id=USER, session_id="not-a-uuid"),
    ):
        with pytest.raises(tool.PicturesToolError) as err:
            await tool.show_pictures_executor(["A"], ctx=ctx)
        assert err.value.code == "no_conversation"
    assert world.searches == []


@pytest.mark.parametrize(
    ("free", "expected"),
    [(8, [2, 2, 2, 2, 0]), (5, [2, 2, 1, 0, 0]), (1, [1, 0, 0, 0, 0]), (0, [0] * 5)],
)
async def test_places_are_given_in_order_two_each(free: int, expected: list[int]) -> None:
    assert tool.allocate_slots(5, free) == expected


async def test_the_definition_is_skill_provided_and_its_subjects_are_private() -> None:
    d = tool.show_pictures_tool
    assert d.skill_provided and d.requires_approval is False
    assert d.parameters[0].private is True
    assert d.error_codes == {
        "missing_subjects",
        "no_conversation",
        "answer_full",
        "search_unavailable",
    }
