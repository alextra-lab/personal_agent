# ruff: noqa: D103
"""Guards for the Hindsight memory fixes of FRE-1877.

Two parts. The retain mission of the server is pinned in the compose file. The cleanup script of
`docker/hermes/hindsight/memory-cleanup.py` is tested with a fake HTTP function: no test here reaches a
Hindsight server, and the fixtures hold invented text only.
"""

from __future__ import annotations

import ast
import importlib.util
import json
from types import ModuleType
from typing import cast

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_HERMES = _ROOT / "docker" / "hermes"
_COMPOSE = _HERMES / "docker-compose.yml"
_SCRIPT = _HERMES / "hindsight" / "memory-cleanup.py"
_CONFIG_JSON = _HERMES / "hindsight" / "config.json"

_BANK = "/v1/default/banks/hermes"

# Invented patterns for the invented units below. The real ones are never in the repository.
_ARGS = (
    "--match",
    "trip order=(?=.*oslo)(?=.*rome).*\\bafter\\s+(?:the\\s+)?rome\\b",
    "--match",
    "food rule=\\bprefers?\\s+nut-?\\s?free\\b",
)


# ---------------------------------------------------------------- the retain mission


def _hindsight_env() -> dict[str, str]:
    doc = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    env = doc["services"]["hindsight"]["environment"]
    assert isinstance(env, dict)
    return {k: str(v) for k, v in env.items()}


def test_the_server_has_a_retain_mission_that_drops_relayed_web_content_and_guesses() -> None:
    mission = _hindsight_env().get("HINDSIGHT_API_RETAIN_MISSION", "")
    assert mission.strip(), "no retain mission: web research is extracted as facts about the User"
    low = mission.lower()
    # What stays: what the User says, plans, decides.
    assert "the user says" in low and "decides" in low
    # What goes: relayed web / tool content, even when the Assistant repeats it.
    for needle in ("web search", "tool result", "repeats or summarises"):
        assert needle in low, needle
    # What goes: the Assistant's own guess or question.
    assert "guess" in low and "question" in low
    # A rule of another person is not the User's preference.
    assert "another person" in low


def test_the_mission_is_one_line_and_the_extraction_mode_stays_default() -> None:
    env = _hindsight_env()
    assert "\n" not in env["HINDSIGHT_API_RETAIN_MISSION"].strip()
    # A mission steers every mode; changing the mode would change the extraction prompt as well.
    assert "HINDSIGHT_API_RETAIN_EXTRACTION_MODE" not in env


def test_the_mission_cites_its_source_lines() -> None:
    text = _COMPOSE.read_text(encoding="utf-8")
    for needle in ("config.py:959", "fact_extraction.py:1819"):
        assert needle in text, needle


def test_the_plugin_config_does_not_carry_the_mission() -> None:
    """The plugin has no mission key; a made-up key in config.json would be ignored without an error."""
    cfg = json.loads(_CONFIG_JSON.read_text(encoding="utf-8"))
    assert not any("mission" in key for key in cfg)


# ---------------------------------------------------------------- the cleanup script


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hindsight_memory_cleanup", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _unit(
    uid: str, text: str, fact_type: str = "world", sources: list[str] | None = None
) -> dict[str, object]:
    return {
        "id": uid,
        "text": text,
        "fact_type": fact_type,
        "state": "valid",
        "source_memory_ids": sources or [],
    }


WRONG_ORDER_WORLD = _unit(
    "w-order",
    "User has a trip to Oslo planned (possibly after the Rome trip) | Where: Oslo",
)
WRONG_ORDER_OBS = _unit(
    "o-order",
    "The user has a trip to Oslo planned, possibly after the Rome trip.",
    "observation",
    ["w-order"],
)
WRONG_ORDER_BEFORE = _unit("w-before", "The Rome trip comes before the Oslo trip.")
RIGHT_ORDER = _unit("w-right", "The Rome trip in May is after the Oslo trip in March.")
NUT_WORLD = _unit("w-nut", "User prefers nut-free food (assistant searched for dining in Rome)")
NUT_OBS = _unit("o-nut", "The user prefers nut-free food.", "observation", ["w-nut"])
NUT_RIGHT = _unit("w-friend", "The User's friend has a nut allergy: avoid dishes with nuts.")
UNRELATED = _unit("w-other", "User is flying from Paris on a Tuesday.")
ALL = [
    WRONG_ORDER_WORLD,
    WRONG_ORDER_OBS,
    WRONG_ORDER_BEFORE,
    RIGHT_ORDER,
    NUT_WORLD,
    NUT_OBS,
    NUT_RIGHT,
    UNRELATED,
]


class FakeServer:
    """Records every call. GET /memories/list answers from `units`; a PATCH removes the unit from the list."""

    def __init__(self, units: list[dict[str, object]]) -> None:
        """Hold the units that the fake server lists."""
        self.units = list(units)
        self.archived: set[str] = set()
        self.calls: list[tuple[str, str, object]] = []

    def __call__(self, method: str, path: str, body: object = None) -> object:
        """Answer one request, and record it."""
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith(f"{_BANK}/memories/list"):
            offset = int(path.split("offset=")[1].split("&")[0]) if "offset=" in path else 0
            limit = int(path.split("limit=")[1].split("&")[0]) if "limit=" in path else 100
            page = self.units[offset : offset + limit]
            return {"items": page, "total": len(self.units), "limit": limit, "offset": offset}
        if method == "PATCH" and path.startswith(f"{_BANK}/memories/"):
            uid = path.rsplit("/", 1)[1]
            self.archived.add(uid)
            # Consolidation re-derives an observation whose every source is gone: here it just disappears.
            self.units = [
                u
                for u in self.units
                if u["id"] != uid
                and not (
                    u["fact_type"] == "observation"
                    and u["source_memory_ids"]
                    and all(
                        src in self.archived for src in cast("list[str]", u["source_memory_ids"])
                    )
                )
            ]
            return {"id": uid, "state": "invalidated"}
        if method == "DELETE" and path.endswith("/observations"):
            return {"deleted_count": 1}
        raise AssertionError(f"unexpected call {method} {path}")

    def writes(self) -> list[tuple[str, str, object]]:
        """Every call that is not a GET."""
        return [c for c in self.calls if c[0] != "GET"]


def _run(server: FakeServer, *args: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    mod = _load()
    code = mod.main(["memory-cleanup.py", *_ARGS, *args], http=server)
    return code, capsys.readouterr().out


def test_the_matcher_finds_the_order_fact_and_the_food_fact_and_nothing_else() -> None:
    mod = _load()
    rules = [mod.parse_match(a) for a in _ARGS[1::2]]
    hits = {u["id"] for u in ALL if mod.match_rule(str(u["text"]), rules) is not None}
    assert hits == {"w-order", "o-order", "w-nut", "o-nut"}


def test_the_friend_fact_and_the_right_order_are_never_matched() -> None:
    mod = _load()
    rules = [mod.parse_match(a) for a in _ARGS[1::2]]
    for unit in (NUT_RIGHT, RIGHT_ORDER, WRONG_ORDER_BEFORE, UNRELATED):
        assert mod.match_rule(str(unit["text"]), rules) is None, unit["id"]


def test_dry_run_is_the_default_prints_the_ids_and_issues_no_write_call(
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = FakeServer(ALL)
    code, out = _run(server, capsys=capsys)
    assert code == 0
    assert server.writes() == []
    assert all(c[0] == "GET" for c in server.calls)
    for uid in ("w-order", "o-order", "w-nut", "o-nut"):
        assert uid in out, uid
    assert "w-friend" not in out and "w-right" not in out
    assert "dry-run" in out.lower()


def test_explicit_dry_run_also_writes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    server = FakeServer(ALL)
    code, _ = _run(server, "--dry-run", capsys=capsys)
    assert code == 0 and server.writes() == []


def test_dry_run_and_apply_together_are_refused_before_any_call(
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = FakeServer(ALL)
    mod = _load()
    with pytest.raises(SystemExit):
        mod.main(["memory-cleanup.py", *_ARGS, "--dry-run", "--apply"], http=server)
    assert server.calls == []


def test_apply_invalidates_the_world_facts_with_a_reason_and_leaves_the_rest(
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = FakeServer(ALL)
    code, _ = _run(server, "--apply", capsys=capsys)
    assert code == 0
    patched = [(m, p, b) for m, p, b in server.writes() if m == "PATCH"]
    assert {p.rsplit("/", 1)[1] for _, p, _ in patched} == {"w-order", "w-nut"}
    for _, _, body in patched:
        assert isinstance(body, dict)
        assert body["state"] == "invalidated"
        assert "FRE-1877" in str(body["reason"])
    # No unit outside the matched set is touched, and no call deletes a unit or a bank.
    assert all(m in ("PATCH", "DELETE") for m, _, _ in server.writes())
    assert not any(p.endswith("/memories") or p.endswith("/hermes") for _, p, _ in server.writes())


def test_apply_clears_the_observation_of_a_source_that_the_run_does_not_invalidate(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An observation that merged a wrong fact with a kept one is not re-derived by an invalidation."""
    kept = _unit("w-kept", "User is planning a trip in March.")
    merged = _unit(
        "o-merged",
        "The user has a trip to Oslo planned, possibly after the Rome trip.",
        "observation",
        ["w-order", "w-kept"],
    )
    server = FakeServer([WRONG_ORDER_WORLD, kept, merged])
    _run(server, "--apply", capsys=capsys)
    deletes = [p for m, p, _ in server.writes() if m == "DELETE"]
    assert deletes == [f"{_BANK}/memories/w-kept/observations"]


def test_apply_pages_through_every_unit(capsys: pytest.CaptureFixture[str]) -> None:
    filler = [_unit(f"f{i}", f"Invented filler fact {i}.") for i in range(2500)]
    server = FakeServer([*filler, NUT_WORLD])
    code, out = _run(server, capsys=capsys)
    assert code == 0 and "w-nut" in out
    assert len([c for c in server.calls if c[0] == "GET"]) >= 3


def test_without_a_match_argument_the_script_exits_2_with_a_usage_line_and_makes_no_call(
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = FakeServer(ALL)
    mod = _load()
    for argv in (["memory-cleanup.py"], ["memory-cleanup.py", "--apply"]):
        with pytest.raises(SystemExit) as exc:
            mod.main(argv, http=server)
        assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err and "--match" in err
    assert server.calls == []


@pytest.mark.parametrize(
    "bad", ["no-equals-sign", "=pattern-without-label", "label=", "label=(unclosed"]
)
def test_a_malformed_match_argument_exits_2_before_any_call(bad: str) -> None:
    server = FakeServer(ALL)
    mod = _load()
    with pytest.raises(SystemExit) as exc:
        mod.main(["memory-cleanup.py", "--match", bad], http=server)
    assert exc.value.code == 2
    assert server.calls == []


def test_a_pattern_is_case_insensitive() -> None:
    mod = _load()
    rule = mod.parse_match("x=OSLO")
    assert mod.match_rule("a trip to oslo", [rule]) == "x"


def test_the_script_has_a_single_http_function_and_writes_only_behind_apply() -> None:
    """Every write method name sits in a function that main() reaches only when --apply is set."""
    tree = ast.parse(_SCRIPT.read_text(encoding="utf-8"))
    writers = {
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef)
        and any(
            isinstance(n, ast.Constant) and n.value in ("PATCH", "DELETE", "POST", "PUT")
            for n in ast.walk(fn)
        )
    }
    assert writers <= {"apply_changes"}, writers
