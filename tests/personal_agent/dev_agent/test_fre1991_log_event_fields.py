# ruff: noqa: D103
"""FRE-1991 -- a log event must not send a list or an object under a name that is a number.

``agent-logs-*`` maps ``steps``, ``caps`` and ``roles`` as ``long`` (another event writes a count
there). Elasticsearch rejects a whole event that writes a list or an object under such a name, and
keeps no other trace of it. ``dev_job_checked`` was lost that way since it exists.

The scan reads every ``log.<level>("event", name=value)`` call in ``src``. A value counts as a list
or an object when it is a literal, a comprehension, a ``list(...)``/``dict(...)``-style call, or a
name that the same function binds to one (an annotation or an assignment). It compares the names
with the numeric fields of ``agent-logs`` in the committed schema reference.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from personal_agent.dev_agent.repo_pipeline import GitHubRepoPipeline
from personal_agent.observability.schema_reference.reference import load_reference

_SRC = Path(__file__).resolve().parents[3] / "src"
_LEVELS = {"debug", "info", "warning", "error", "exception", "critical", "warn"}
_NUMERIC = {"long", "integer", "short", "byte", "double", "float", "half_float", "boolean", "date"}
_LIST_CALLS = {"sorted", "list", "tuple", "set", "frozenset"}
_OBJECT_CALLS = {"dict", "asdict", "model_dump"}
_LIST_ANNOTATIONS = ("list[", "List[", "Sequence[", "Iterable[", "tuple[", "set[", "frozenset[")
_OBJECT_ANNOTATIONS = ("dict[", "Dict[", "Mapping[")


def _shape(node: ast.AST) -> str | None:
    # An empty literal list holds no value, so Elasticsearch accepts it under any type.
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)) and not node.elts:
        return None
    # A list of numbers is a valid value of a numeric field (Elasticsearch takes an array of longs).
    if isinstance(node, (ast.ListComp, ast.GeneratorExp)) and (
        isinstance(node.elt, ast.Call) and getattr(node.elt.func, "id", "") == "len"
    ):
        return None
    if isinstance(node, (ast.Dict, ast.DictComp)):
        return "object"
    if isinstance(
        node, (ast.List, ast.ListComp, ast.Tuple, ast.Set, ast.SetComp, ast.GeneratorExp)
    ):
        return "list"
    if isinstance(node, ast.Call):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name in _LIST_CALLS:
            return "list"
        if name in _OBJECT_CALLS:
            return "object"
    return None


def _annotation_shape(annotation: ast.AST | None) -> str | None:
    text = ast.unparse(annotation) if annotation is not None else ""
    if text.startswith(_LIST_ANNOTATIONS):
        return "list"
    if text.startswith(_OBJECT_ANNOTATIONS):
        return "object"
    return None


def _bound_shapes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, str]:
    bound: dict[str, str] = {}
    for arg in [*function.args.args, *function.args.kwonlyargs]:
        shape = _annotation_shape(arg.annotation)
        if shape:
            bound[arg.arg] = shape
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            shape = _shape(node.value)
            for target in node.targets:
                if shape and isinstance(target, ast.Name):
                    bound[target.id] = shape
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            shape = _annotation_shape(node.annotation) or (node.value and _shape(node.value))
            if shape:
                bound[node.target.id] = shape
    return bound


def _clashes(numeric_names: set[str]) -> list[str]:
    found: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            bound = _bound_shapes(function)
            for call in ast.walk(function):
                if not (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr in _LEVELS
                    and call.args
                ):
                    continue
                receiver = call.func.value
                receiver_name = (
                    receiver.id if isinstance(receiver, ast.Name) else getattr(receiver, "attr", "")
                )
                if "log" not in receiver_name.lower():
                    continue
                for keyword in call.keywords:
                    if keyword.arg not in numeric_names:
                        continue
                    shape = _shape(keyword.value) or (
                        bound.get(keyword.value.id) if isinstance(keyword.value, ast.Name) else None
                    )
                    if shape:
                        event = ast.unparse(call.args[0])
                        found.append(
                            f"{path.relative_to(_SRC)}:{call.lineno} {event} {keyword.arg}"
                        )
    return sorted(set(found))


def test_no_log_event_sends_a_list_or_an_object_under_a_numeric_field_name() -> None:
    fields = load_reference().sources["elasticsearch/agent-logs"].fields
    numeric = {name for name, spec in fields.items() if spec.type in _NUMERIC}
    assert {"steps", "caps", "roles"} <= numeric, (
        "the reference no longer shows the clash it guards"
    )

    assert _clashes(numeric) == []


# --- the three renamed events ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_dev_job_checked_names_its_steps_check_steps() -> None:
    pipeline = GitHubRepoPipeline.__new__(GitHubRepoPipeline)
    fence = SimpleNamespace(lease=object(), run=AsyncMock())
    result = SimpleNamespace(
        passed=True,
        steps=[
            SimpleNamespace(name="build", passed=True),
            SimpleNamespace(name="test", passed=False),
        ],
        to_json=lambda: {"passed": True, "image_digest": "sha256:abc"},
    )
    job = SimpleNamespace(id=uuid4(), kind="go", trace_id=uuid4())

    with patch("personal_agent.dev_agent.repo_pipeline.log", MagicMock()) as log:
        await pipeline._record_check(job, fence, result)  # type: ignore[arg-type]

    (call,) = [c for c in log.info.call_args_list if c.args[0] == "dev_job_checked"]
    assert call.kwargs["check_steps"] == {"build": True, "test": False}
    assert "steps" not in call.kwargs
