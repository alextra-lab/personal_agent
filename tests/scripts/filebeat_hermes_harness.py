"""Run the real Filebeat 8.19.0 of Dockerfile.filebeat on fixture files (FRE-1854, level L3).

The helper writes a config and fixture files to a temporary folder, starts the pinned image with
`output.console`, reads the JSON events from standard output, and stops when every marker line was
seen. No Elasticsearch is involved, and nothing is written outside the temporary folder.

Rule for CI (design D3, O3): outside CI a missing Docker or a missing image skips the test. When the
environment variable `CI` is set, the helper pulls the pinned image, and a missing Docker or a failed
pull is a **failure**. A skip in CI would hide a broken filter.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from personal_agent.config.config_guard import repo_root
from personal_agent.telemetry.redaction import redact_text

CONFIG_DIR = "config/filebeat"
HERMES_CONFIG = "config/filebeat/filebeat-hermes.yml"
REDACT_SCRIPT = "config/filebeat/hermes-redact.js"


def pinned_image() -> str:
    """Return the Filebeat image reference (tag and digest) of `Dockerfile.filebeat`.

    Returns:
        The first `FROM` reference of the file.

    Raises:
        AssertionError: When the file has no `FROM` line.
    """
    text = (repo_root() / "Dockerfile.filebeat").read_text(encoding="utf-8")
    match = re.search(r"^FROM\s+(\S+)", text, flags=re.MULTILINE)
    assert match is not None, "Dockerfile.filebeat has no FROM line"
    return match.group(1)


def require_filebeat() -> str:
    """Make sure Docker and the pinned Filebeat image are there.

    Returns:
        The image reference.
    """
    image = pinned_image()
    in_ci = bool(os.environ.get("CI"))
    if shutil.which("docker") is None:
        if in_ci:
            pytest.fail("CI has no docker CLI: the Filebeat filter test (L3) must run in CI")
        pytest.skip("requires the docker CLI (L3 runs in CI)")
    present = (
        subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True, text=True, check=False
        ).returncode
        == 0
    )
    if not present:
        if not in_ci:
            pytest.skip(f"the pinned Filebeat image is not on this host: {image}")
        pulled = subprocess.run(
            ["docker", "pull", "--quiet", image], capture_output=True, text=True, check=False
        )
        if pulled.returncode != 0:
            pytest.fail(f"CI could not pull {image}: {pulled.stderr[-300:]}")
    return image


def load_config(path: str = HERMES_CONFIG) -> dict[str, Any]:
    """Load a Filebeat YAML file of the repository.

    Args:
        path: Path relative to the repository root.

    Returns:
        The parsed mapping.
    """
    loaded = yaml.safe_load((repo_root() / path).read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def console_variant(
    config: Mapping[str, object],
    inputs: Sequence[Mapping[str, object]],
    processors: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Build a test config: the given inputs and processors, console output, no Elasticsearch.

    Args:
        config: The production config (kept for its other top-level keys).
        inputs: The `filebeat.inputs` list.
        processors: The `processors` list.

    Returns:
        A new config mapping.
    """
    variant = {k: v for k, v in config.items() if k not in ("output.elasticsearch",)}
    variant["filebeat.inputs"] = list(inputs)
    variant["processors"] = list(processors)
    variant["output.console"] = {"pretty": False}
    for key in [k for k in variant if k.startswith(("setup.", "output.elasticsearch"))]:
        del variant[key]
    return variant


def run_filebeat(
    config: Mapping[str, object],
    files: Mapping[str, str | bytes],
    *,
    markers: Sequence[str],
    timeout: float = 90.0,
    redact_script: str | None = None,
    heartbeat_files: Mapping[str, str | bytes] | None = None,
) -> list[dict[str, object]]:
    """Run Filebeat on fixture files and return its events.

    The paths in the config start with `/var/log/hermes`. The helper mounts the fixture folder there.
    The config must have been written for that layout.

    Args:
        config: The Filebeat config (a mapping).
        files: Relative path under `/var/log/hermes` to the content of the fixture file.
        markers: Texts that each end a file. The run stops when every marker was seen in an event.
        timeout: Seconds to wait for the markers.
        redact_script: Text of a script to mount in place of `hermes-redact.js` (a variant that
            throws, for the fail-open test). None mounts the file of the repository.
        heartbeat_files: Relative path under `/var/log/harness-heartbeat` (its own read-only mount,
            FRE-1857) to the content. None mounts no such folder.

    Returns:
        The events in the order that Filebeat wrote them.

    Raises:
        AssertionError: When a marker did not show up in time.
    """
    image = require_filebeat()
    with tempfile.TemporaryDirectory(prefix="fre1854-fb-") as tmp:
        root = Path(tmp)
        logs = root / "logs"
        for name, content in files.items():
            target = logs / name
            target.parent.mkdir(parents=True, exist_ok=True)
            data = content.encode("utf-8") if isinstance(content, str) else content
            target.write_bytes(data)
        beat = root / "heartbeat"
        beat.mkdir()
        for name, content in (heartbeat_files or {}).items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            (beat / name).write_bytes(data)
        conf = root / "conf"
        conf.mkdir()
        (conf / "filebeat.yml").write_text(yaml.safe_dump(dict(config)), encoding="utf-8")
        if redact_script is None:
            shutil.copy(repo_root() / REDACT_SCRIPT, conf / "hermes-redact.js")
        else:
            (conf / "hermes-redact.js").write_text(redact_script, encoding="utf-8")
        for path in (root, logs, beat, conf):
            path.chmod(0o755)
        name = f"fre1854-test-{uuid.uuid4().hex[:8]}"
        argv = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "--user",
            "root",
            "-v",
            f"{logs}:/var/log/hermes:ro",
            "-v",
            f"{beat}:/var/log/harness-heartbeat:ro",
            "-v",
            f"{conf}/filebeat.yml:/usr/share/filebeat/test.yml:ro",
            "-v",
            f"{conf}/hermes-redact.js:/usr/share/filebeat/hermes-redact.js:ro",
            "--entrypoint",
            "filebeat",
            image,
            "-e",
            "--strict.perms=false",
            "-c",
            "/usr/share/filebeat/test.yml",
            "--path.data",
            "/tmp/fbdata",
        ]
        events: list[dict[str, object]] = []
        pending = set(markers)
        stderr_path = root / "stderr.log"
        stderr_file = stderr_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            argv, stdout=subprocess.PIPE, stderr=stderr_file, text=True
        )
        deadline = time.monotonic() + timeout
        try:
            assert proc.stdout is not None
            while pending and time.monotonic() < deadline:
                line = proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                events.append(event)
                text = json.dumps(event)
                for marker in list(pending):
                    if marker in text:
                        pending.discard(marker)
        finally:
            subprocess.run(["docker", "kill", name], capture_output=True, check=False)
            proc.wait(timeout=30)
            stderr_file.close()
        errors = [
            line[300:900]
            for line in stderr_path.read_text(encoding="utf-8").splitlines()
            if '"log.level":"error"' in line
        ][:3]
        assert not pending, (
            f"Filebeat did not reach the markers {sorted(pending)} in {timeout} s; errors: {errors}"
        )
        return events


# ---------------------------------------------------------------------------
# The same patterns in Python, for the tests that need no Docker (levels L1 and L2).
# The config is the single source: nothing below holds a pattern of its own.
# ---------------------------------------------------------------------------


def _processor_list(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    processors = config["processors"]
    assert isinstance(processors, list)
    return [p for p in processors if isinstance(p, dict)]


def _applies(when: object, kind: str) -> bool:
    """Tell whether a `when` condition of the kind `equals: fields.kind: <x>` holds for `kind`."""
    if when is None:
        return True
    assert isinstance(when, dict) and set(when) == {"equals"}, f"unsupported condition: {when}"
    return bool(when["equals"]["fields.kind"] == kind)


def replace_patterns(config: Mapping[str, object], kind: str) -> list[tuple[re.Pattern[str], str]]:
    """Return the `replace` rules of the config for one input kind, in order.

    Args:
        config: The production config.
        kind: `log` or `usage`.

    Returns:
        Pairs of a compiled pattern and a Python replacement template.
    """
    rules: list[tuple[re.Pattern[str], str]] = []
    for processor in _processor_list(config):
        spec = processor.get("replace")
        if not isinstance(spec, dict) or not _applies(spec.get("when"), kind):
            continue
        for item in spec["fields"]:
            template = re.sub(r"\$(\d)", r"\\g<\1>", item["replacement"])
            rules.append((re.compile(item["pattern"]), template))
    return rules


def scrub(text: str, kind: str, config: Mapping[str, object]) -> str:
    """Apply the `replace` rules of the config to a line (not the script).

    Args:
        text: The raw line.
        kind: `log` or `usage`.
        config: The production config.

    Returns:
        The scrubbed line.
    """
    for pattern, template in replace_patterns(config, kind):
        text = pattern.sub(template, text)
    return text


def pipeline(text: str, kind: str, config: Mapping[str, object]) -> str:
    """Apply the pipeline of the config in its order, in Python: secrets first, then contact rules.

    `redact_text` stands for the script (the parity test P2 proves that the script gives the same
    text in the real Filebeat). The order is the one of the config: the script comes first.

    Args:
        text: The raw line.
        kind: `log` or `usage`.
        config: The production config.

    Returns:
        The text that stands before the guard.
    """
    return scrub(redact_text(text), kind, config)


def guard_patterns(config: Mapping[str, object], kind: str) -> list[re.Pattern[str]]:
    """Return the shape patterns of the guard (the `drop_event` with an `or` list) for one kind.

    Args:
        config: The production config.
        kind: `log` or `usage`.

    Returns:
        Compiled patterns that drop an event when they match its `message`.
    """
    found: list[re.Pattern[str]] = []
    for processor in _processor_list(config):
        if "dissect" in processor:
            break  # the guard stands before the parse
        spec = processor.get("drop_event")
        if not isinstance(spec, dict):
            continue
        when = spec.get("when")
        if not isinstance(when, dict) or "or" not in when:
            continue
        for entry in when["or"]:
            if "regexp" in entry:
                found.append(re.compile(entry["regexp"]["message"]))
            elif "and" in entry:
                kinds, rx = entry["and"]
                if kinds["equals"]["fields.kind"] == kind:
                    found.append(re.compile(rx["regexp"]["message"]))
            else:  # pragma: no cover - a new condition shape needs a new branch here
                raise AssertionError(f"unsupported guard entry: {entry}")
    return found


def guard_hits(text: str, kind: str, config: Mapping[str, object]) -> bool:
    """Tell whether the guard would drop a line.

    Args:
        text: The line after the scrub.
        kind: `log` or `usage`.
        config: The production config.

    Returns:
        True when one guard pattern matches.
    """
    return any(p.search(text) for p in guard_patterns(config, kind))
