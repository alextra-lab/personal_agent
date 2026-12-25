"""The table of retention rules names every folder under the telemetry root (FRE-1994).

A writer that uses a folder with no row in the table fails this test. The scan reads the
source with ``ast``, so it needs no running service.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from pathlib import Path

from personal_agent.telemetry.lifecycle import RETENTION_POLICIES
from personal_agent.telemetry.retention_table import FOLDER_RULES, covered_names

_REPO = Path(__file__).resolve().parents[2]
_SCAN_ROOTS = (_REPO / "src", _REPO / "scripts")

# A string that starts with this is a path under the telemetry root.
_PATH_STRING = re.compile(r"^(?:/app/)?telemetry/([A-Za-z0-9_.\-]+)")
_ROOT_CALLS = frozenset({"_telemetry_root"})


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """Return the module-level names that hold one plain string."""
    out: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            out[node.targets[0].id] = node.value.value
    return out


def _chain(node: ast.expr) -> list[ast.expr]:
    """Flatten ``a / b / c`` into ``[a, b, c]``."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return [*_chain(node.left), node.right]
    return [node]


def _text(node: ast.expr, consts: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return None


def _is_root_marker(node: ast.expr) -> bool:
    """True for ``_telemetry_root()`` and for ``<x>.log_dir.parent``."""
    if isinstance(node, ast.Call):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        return name in _ROOT_CALLS
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        inner = node.value
        return isinstance(inner, ast.Attribute) and inner.attr == "log_dir"
    return False


def _is_path_of_telemetry(node: ast.expr) -> bool:
    """True for ``Path("telemetry")``."""
    return (
        isinstance(node, ast.Call)
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "telemetry"
    )


def _first_segment(value: str) -> str:
    return value.strip("/").split("/")[0]


def find_telemetry_names(tree: ast.Module) -> set[str]:
    """Return the first path part under the telemetry root that a module names."""
    consts = _module_constants(tree)
    found: set[str] = set()

    docstrings = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstrings:
                continue
            match = _PATH_STRING.match(node.value)
            if match and not match.group(1).endswith(".py"):
                found.add(match.group(1))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = _chain(node)
            for index, part in enumerate(parts[:-1]):
                is_marker = _is_root_marker(part) or _is_path_of_telemetry(part)
                if not is_marker:
                    text = _text(part, consts)
                    is_marker = index > 0 and text == "telemetry"
                if not is_marker:
                    continue
                nxt = _text(parts[index + 1], consts)
                if nxt:
                    found.add(_first_segment(nxt))
    return found


def scan_writers(roots: Iterable[Path]) -> dict[str, list[str]]:
    """Return ``{first part under the telemetry root: [files that name it]}``."""
    out: dict[str, list[str]] = {}
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError, UnicodeDecodeError:
                continue
            for name in find_telemetry_names(tree):
                out.setdefault(name, []).append(str(path.relative_to(_REPO)))
    return out


def unlisted(found: dict[str, list[str]], table: frozenset[str]) -> dict[str, list[str]]:
    """Return the folders in ``found`` that have no row in the table."""
    return {name: files for name, files in found.items() if name not in table}


def test_every_writer_folder_has_a_row() -> None:
    """AC: a writer that uses a folder with no row in the table fails."""
    found = scan_writers(_SCAN_ROOTS)
    assert found, "the scan found no writer: the scan itself is broken"
    missing = unlisted(found, covered_names())
    assert not missing, (
        "These folders under the telemetry root have no row in "
        "personal_agent/telemetry/retention_table.py. Add a row with a term or "
        f"'kept on purpose' and a reason: {missing}"
    )


def test_scan_finds_the_known_writers() -> None:
    """The scan is not blind: it finds a folder of each code shape."""
    found = scan_writers(_SCAN_ROOTS)
    for expected in (
        "logs",  # project_root / "telemetry" / "logs"
        "error_patterns",  # Path("telemetry/error_patterns") as a default argument
        "user_feedback",  # project_root / "telemetry" / "user_feedback"
        "prefix_start_record.json",  # root / "telemetry" / _FILE_NAME (module constant)
        "freshness_tier_snapshot.json",  # cfg.log_dir.parent / "..."
        "archive",  # _telemetry_root() / "archive"
        "security",  # Path("telemetry/security/domain_blocklist.json")
        "prompt_debug",  # / "telemetry" / ("prompt_debug")
    ):
        assert expected in found, f"the scan misses the shape of {expected}"


def test_a_seeded_unknown_folder_fails_the_scan(tmp_path: Path) -> None:
    """Seeded negative: a sample writer with a new folder is reported, in each code shape."""
    sample = tmp_path / "writer.py"
    sample.write_text(
        '"""telemetry/in_a_docstring is not a writer."""\n'
        "from pathlib import Path\n"
        "_NAME = 'via_constant'\n"
        "a = Path('telemetry/shape_string')\n"
        "b = root / 'telemetry' / 'shape_chain'\n"
        "c = Path('telemetry') / 'shape_path_call'\n"
        "d = cfg.log_dir.parent / 'shape_log_dir_parent'\n"
        "e = _telemetry_root() / 'shape_root_call'\n"
        "f = root / 'telemetry' / _NAME\n"
        "g = '/app/telemetry/shape_app_prefix/x.json'\n"
        "h = 'see telemetry/in_prose for details'\n"
    )
    tree = ast.parse(sample.read_text())
    assert find_telemetry_names(tree) == {
        "shape_string",
        "shape_chain",
        "shape_path_call",
        "shape_log_dir_parent",
        "shape_root_call",
        "via_constant",
        "shape_app_prefix",
    }
    missing = unlisted({n: ["writer.py"] for n in find_telemetry_names(tree)}, covered_names())
    assert set(missing) == find_telemetry_names(tree)


def test_each_row_has_a_reason_and_a_valid_term() -> None:
    """Every row says why. A lifecycle row points at a real policy with a term."""
    names = [rule.name for rule in FOLDER_RULES]
    assert len(names) == len(set(names)), "a name has two rows"
    for rule in FOLDER_RULES:
        assert len(rule.reason.split()) >= 4, f"{rule.name}: the reason is too short"
        if rule.enforcement == "lifecycle":
            assert rule.policy_key in RETENTION_POLICIES, rule.name
            assert rule.term_days is not None and rule.term_days > 0, rule.name
            assert rule.patterns, f"{rule.name}: a lifecycle row names its file patterns"
        elif rule.enforcement == "own_code":
            assert rule.own_term_days and rule.own_term_days > 0, rule.name
        else:
            assert rule.term_days is None, rule.name


def test_the_new_folders_have_a_rule() -> None:
    """The folders that the ticket names have a term, not a silence."""
    by_name = {rule.name: rule for rule in FOLDER_RULES}
    for name in (
        "user_feedback",
        "graph_quality",
        "freshness_review",
        "context_quality",
        "error_patterns",
        "tool_result_digest",
        "within_session_compression",
    ):
        assert by_name[name].enforcement == "lifecycle", name
    assert by_name["prompt_debug"].enforcement == "own_code"
    assert by_name["prompt_debug"].own_term_days == 7
    assert by_name["feedback_history"].enforcement == "kept"


def test_state_files_are_never_in_a_pattern() -> None:
    """A rule never matches a file that code reads as state, in the folder of the rule."""
    import fnmatch

    state_files = {
        "feedback_history": ("suppressed_fingerprints.json", "feedback_poller_state.json"),
        "security": ("domain_blocklist.json", "egress_novelty_seen.json"),
        "captains_log": ("es_backfill_checkpoint.json",),
    }
    for rule in FOLDER_RULES:
        for name in state_files.get(rule.name, ()):
            assert not any(fnmatch.fnmatch(name, p) for p in rule.patterns), (rule.name, name)
    assert not {r.name for r in FOLDER_RULES if r.enforcement == "lifecycle"} & {
        "feedback_history",
        "security",
    }


def test_every_purged_data_type_has_a_row() -> None:
    """The weekly purge visits only data types that have a row in the table."""
    from personal_agent.telemetry.lifecycle import GATED_DATA_TYPES, PURGE_DATA_TYPES
    from personal_agent.telemetry.retention_table import rule_for_policy

    for data_type in PURGE_DATA_TYPES:
        assert rule_for_policy(data_type).enforcement == "lifecycle", data_type
    assert GATED_DATA_TYPES <= set(PURGE_DATA_TYPES)
    # The rules that work today are not gated.
    assert not GATED_DATA_TYPES & {"captains_log_captures", "captains_log_reflections"}
