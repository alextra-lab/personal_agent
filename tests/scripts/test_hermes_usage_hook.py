# ruff: noqa: D103
"""FRE-1854: the Hermes usage hook (`docker/hermes/usage-hook.py`) and the files around it.

The script is not a package module (Hermes runs it with `python -I -S`), so the tests load it by path
and also run it as a process, as Hermes does. The check against the real Hermes image is
`docker/hermes/check-bump.py`, check 13. These tests need no image.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_HERMES = _ROOT / "docker" / "hermes"
_SCRIPT = _HERMES / "usage-hook.py"
_TEMPLATE = _ROOT / "docker" / "elasticsearch" / "hermes-telemetry-index-template.json"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("usage_hook_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # No `__pycache__` next to the script: test_hermes_signal.py reads every file of docker/hermes as text.
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


hook = _load()

# The shape of the real payload (agent/turn_response_intake.py `_fire_post_api_request_hook`, Hermes
# v1.0.3), as the shell-hook serializer writes it: `session_id` at the top, the rest under `extra`.
_TURN = "20261214_100000_abcd1234:11111111-2222-4333-8444-555555555555:0a1b2c3d"


def _payload(**override: object) -> dict[str, object]:
    extra: dict[str, object] = {
        "task_id": "t1",
        "turn_id": _TURN,
        "api_request_id": "req-1",
        "platform": "signal",
        "model": "model-test",
        "provider": "provider-test",
        "base_url": "https://BASE-URL-MARKER.example.test/v1",
        "api_mode": "chat_completions",
        "api_call_count": 3,
        "api_duration": 1.23456,
        "started_at": 1756000000.5,
        "ended_at": 1756000001.7,
        "finish_reason": "stop",
        "message_count": 9,
        "response": {"text": "REPLY-TEXT-MARKER", "tool_calls": []},
        "assistant_message": "ASSISTANT-MARKER",
        "usage": {
            "input_tokens": 120,
            "output_tokens": 45,
            "cache_read_tokens": 100,
            "cache_write_tokens": 5,
            "reasoning_tokens": 7,
            "total_tokens": 170,
            "cost_usd": 0.5,
        },
        "context_length": 200000,
        "cwd": "/work/PATH-MARKER",
        "tool_input": {"command": "TOOL-INPUT-MARKER"},
    }
    extra.update(override)
    return {
        "hook_event_name": "post_api_request",
        "session_id": "20261214_100000_abcd1234",
        "extra": extra,
    }


def _run(stdin: str, folder: Path | None) -> subprocess.CompletedProcess[str]:
    """Run the script as Hermes does: `python -I -S`, the payload on stdin."""
    command = [sys.executable, "-I", "-S", str(_SCRIPT)]
    if folder is not None:
        command.append(str(folder))
    return subprocess.run(
        command, input=stdin, capture_output=True, text=True, timeout=20, check=False
    )


def _rows(folder: Path, name: str = "usage.jsonl") -> list[dict[str, object]]:
    path = folder / name
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# ── the projection ──────────────────────────────────────────────────────────────────────────────


def test_golden_payload_gives_exactly_the_allowed_fields_with_the_timestamp_first() -> None:
    row = hook.project(_payload())
    assert list(row) == [
        "ts_ms",
        "session",
        "turn",
        "platform",
        "model",
        "provider",
        "finish_reason",
        "api_duration",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "api_call_count",
    ]
    assert row["ts_ms"] == 1756000000500
    assert row["api_duration"] == 1.235
    assert row["input_tokens"] == 120 and row["reasoning_tokens"] == 7


def test_ids_are_kept_as_written() -> None:
    """The owner's rule: session, turn and trace ids stay. They carry no person's identifier."""
    row = hook.project(_payload())
    assert row["session"] == "20261214_100000_abcd1234"
    assert row["turn"] == _TURN


def test_no_reply_text_no_base_url_no_cost_no_path_reaches_the_row() -> None:
    text = json.dumps(hook.project(_payload()))
    for marker in (
        "REPLY-TEXT-MARKER",
        "ASSISTANT-MARKER",
        "BASE-URL-MARKER",
        "PATH-MARKER",
        "TOOL-INPUT-MARKER",
        "cost",
        "total_tokens",
    ):
        assert marker not in text, marker


def test_a_new_field_in_a_later_hermes_version_is_not_copied() -> None:
    payload = _payload(brand_new_field="NEW-FIELD-MARKER")
    assert "NEW-FIELD-MARKER" not in json.dumps(hook.project(payload))


def test_every_row_key_is_a_mapped_field_of_the_index() -> None:
    """`dynamic: strict`: a key that the template does not map makes Elasticsearch reject the event."""
    mapped = set(
        json.loads(_TEMPLATE.read_text())["template"]["mappings"]["properties"]["hermes"][
            "properties"
        ]
    )
    aux = hook.project(_payload(aux_task="title_generation"))
    assert set(hook.project(_payload())) <= mapped
    assert set(aux) <= mapped and aux["aux_task"] == "title_generation"


def test_the_auxiliary_event_has_the_same_shape_plus_the_task() -> None:
    payload = _payload(aux_task="title_generation")
    payload["hook_event_name"] = "post_auxiliary_call"
    row = hook.project(payload)
    assert row["aux_task"] == "title_generation"
    assert row["input_tokens"] == 120


@pytest.mark.parametrize(
    "bad",
    [None, [], "text", 5, {"extra": "text"}, {"extra": {"usage": [1]}}, {"session_id": {"a": 1}}],
)
def test_a_malformed_payload_never_raises(bad: object) -> None:
    assert isinstance(hook.project(bad, now=1.0), dict)


def test_a_wrong_type_is_dropped_not_copied() -> None:
    row = hook.project(
        _payload(
            usage={"input_tokens": "120", "output_tokens": True, "cache_read_tokens": -4},
            api_duration="fast",
            model={"a": 1},
        )
    )
    assert "input_tokens" not in row and "output_tokens" not in row
    assert row["cache_read_tokens"] == 0  # clamped, not negative
    assert "api_duration" not in row and "model" not in row


def test_a_long_text_is_cut() -> None:
    row = hook.project(_payload(model="m" * 5000))
    assert len(row["model"]) == hook.MAX_TEXT


# ── the process, as Hermes runs it ──────────────────────────────────────────────────────────────


def test_the_process_writes_one_line_and_prints_nothing(tmp_path: Path) -> None:
    done = _run(json.dumps(_payload()), tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    [row] = _rows(tmp_path)
    assert row["input_tokens"] == 120 and row["platform"] == "signal"
    text = (tmp_path / "usage.jsonl").read_text()
    assert text.count("\n") == 1 and "REPLY-TEXT-MARKER" not in text


def test_the_file_is_world_readable_so_the_shipper_can_read_it(tmp_path: Path) -> None:
    previous = os.umask(0o077)
    try:
        assert _run(json.dumps(_payload()), tmp_path).returncode == 0
    finally:
        os.umask(previous)
    assert (tmp_path / "usage.jsonl").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize(
    "stdin", ["", "{not json", "[]", "null", "\x00\xff", '{"extra": 1}', json.dumps({"a": "b"})]
)
def test_every_error_exits_0_with_no_stdout_and_no_stderr(tmp_path: Path, stdin: str) -> None:
    done = _run(stdin, tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert _rows(tmp_path) == []


def test_an_unwritable_folder_is_silent(tmp_path: Path) -> None:
    done = _run(json.dumps(_payload()), tmp_path / "does" / "not" / "exist")
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


def test_a_traceback_cannot_reach_stderr(tmp_path: Path) -> None:
    """Hermes copies 400 characters of the hook's stderr into agent.log. A folder that is a file
    makes `os.open` raise inside the script: nothing may come out.
    """
    blocker = tmp_path / "blocker"
    blocker.write_text("not a folder")
    done = _run(json.dumps(_payload()), blocker)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


def test_the_script_runs_with_isolated_mode_and_no_site() -> None:
    """`python -I -S`: the standard library only. A third-party import would fail there."""
    tree = (_SCRIPT).read_text()
    imported = {
        line.split()[1].split(".")[0]
        for line in tree.splitlines()
        if line.startswith(("import ", "from ")) and "__future__" not in line
    } | {"fcntl"}
    assert imported <= set(sys.stdlib_module_names)


# ── rotation ────────────────────────────────────────────────────────────────────────────────────


def _fill(folder: Path, size: int) -> None:
    (folder / "usage.jsonl").write_text("x" * size)


def test_a_file_over_the_limit_is_renamed_one_step(tmp_path: Path) -> None:
    _fill(tmp_path, hook.ROTATE_BYTES + 10)
    (tmp_path / "usage.jsonl.1").write_text("one")
    (tmp_path / "usage.jsonl.2").write_text("two")
    (tmp_path / "usage.jsonl.3").write_text("three")
    assert _run(json.dumps(_payload()), tmp_path).returncode == 0
    assert (tmp_path / "usage.jsonl.3").read_text() == "two"  # the old .3 is gone
    assert (tmp_path / "usage.jsonl.2").read_text() == "one"
    assert (tmp_path / "usage.jsonl.1").stat().st_size == hook.ROTATE_BYTES + 10
    assert len(_rows(tmp_path)) == 1  # a fresh file with the new row


def test_a_file_under_the_limit_is_not_rotated(tmp_path: Path) -> None:
    _fill(tmp_path, 100)
    assert _run(json.dumps(_payload()), tmp_path).returncode == 0
    assert not (tmp_path / "usage.jsonl.1").exists()


def test_a_busy_lock_skips_the_rotation_and_still_appends(tmp_path: Path) -> None:
    """Another process rotates: this one must not wait and must not lose its row."""
    import fcntl

    _fill(tmp_path, hook.ROTATE_BYTES + 10)
    holder = os.open(tmp_path / ".lock", os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        done = _run(json.dumps(_payload()), tmp_path)
    finally:
        os.close(holder)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert not (tmp_path / "usage.jsonl.1").exists()
    text = (tmp_path / "usage.jsonl").read_text()
    assert text.endswith("\n") and '"input_tokens":120' in text.splitlines()[-1]


def test_parallel_writers_never_mix_lines(tmp_path: Path) -> None:
    rows = 40

    def write(index: int) -> None:
        hook.append(hook.project(_payload(model=f"model-{index}")), str(tmp_path))

    threads = [threading.Thread(target=write, args=(i,)) for i in range(rows)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    models = sorted(str(row["model"]) for row in _rows(tmp_path))
    assert models == sorted(f"model-{i}" for i in range(rows))


# ── the files around the hook ───────────────────────────────────────────────────────────────────

_COMMAND = "/opt/hermes/.venv/bin/python -I -S /opt/usage-hook.py"
_EVENTS = ("post_api_request", "post_auxiliary_call")


def _config() -> dict[str, object]:
    return yaml.safe_load((_HERMES / "config.yaml").read_text())  # type: ignore[no-any-return]


def test_the_command_is_equal_in_the_config_the_allowlist_and_the_mount() -> None:
    """Consent is a match of the exact (event, command) pair. One character of drift = no hook."""
    hooks = _config()["hooks"]
    assert sorted(hooks) == sorted(_EVENTS)  # type: ignore[arg-type]
    for event in _EVENTS:
        assert hooks[event] == [{"command": _COMMAND, "timeout": 2}]  # type: ignore[index]
    approvals = json.loads((_HERMES / "shell-hooks-allowlist.json").read_text())["approvals"]
    assert sorted((a["event"], a["command"]) for a in approvals) == sorted(
        (e, _COMMAND) for e in _EVENTS
    )
    assert all(
        a["script_mtime_at_approval"] is None for a in approvals
    )  # a checkout mtime cannot matter
    compose = yaml.safe_load((_HERMES / "docker-compose.yml").read_text())
    mounts = compose["services"]["hermes"]["volumes"]
    assert {
        "type": "bind",
        "source": "./usage-hook.py",
        "target": "/opt/usage-hook.py",
        "read_only": True,
        "bind": {"create_host_path": False},
    } in mounts
    assert _COMMAND.endswith("/opt/usage-hook.py")


def test_hooks_are_never_auto_accepted_and_the_overlay_pins_that() -> None:
    assert _config()["hooks_auto_accept"] is False
    overlay = yaml.safe_load((_HERMES / "managed-config.yaml").read_text())
    assert overlay["hooks_auto_accept"] is False
    assert overlay["logging"] == {"level": "INFO"}
    for path in (_HERMES / "docker-compose.yml", _HERMES / "README.md", _HERMES / "write-env.sh"):
        text = path.read_text()
        assert "HERMES_ACCEPT_HOOKS" not in text.replace("`HERMES_ACCEPT_HOOKS`", ""), path.name
        assert "--accept-hooks" not in text.replace("`--accept-hooks`", ""), path.name


def test_hermes_config_copies_the_consent_file_and_makes_the_log_folders() -> None:
    compose = yaml.safe_load((_HERMES / "docker-compose.yml").read_text())
    config = compose["services"]["hermes-config"]
    command = " ".join(config["command"])
    assert "cp /seed/shell-hooks-allowlist.json /opt/data/shell-hooks-allowlist.json" in command
    assert "chmod 600 /opt/data/shell-hooks-allowlist.json" in command
    assert "/opt/data/logs/usage" in command
    assert "chmod 755 /opt/data/logs /opt/data/logs/usage" in command
    assert "./shell-hooks-allowlist.json:/seed/shell-hooks-allowlist.json:ro" in config["volumes"]


def test_the_hook_is_not_on_the_signal_or_proxy_services() -> None:
    compose = yaml.safe_load((_HERMES / "docker-compose.yml").read_text())
    for name, service in compose["services"].items():
        mounted = json.dumps(service.get("volumes", []))
        assert ("usage-hook.py" in mounted) == (name == "hermes"), name
