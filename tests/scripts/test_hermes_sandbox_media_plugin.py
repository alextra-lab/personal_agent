# ruff: noqa: D103
"""The sandbox media plugin (FRE-1848): a chart or a widget that Hermes makes in the sandbox reaches the Webapp.

Two kinds of test:
- Host tests. The plugin logic imports nothing from Hermes at module level, so they run in CI with a stand-in
  copier. They cover the path rules, the text rewrite, the hook's failure mode and the files that pin the plugin.
- Image tests (`needs_image`). They run `hermes_sandbox_media_probe.py` inside the Hermes image (offline, scratch
  home), with the real plugin discovery, the real hook dispatch and Hermes's own `fetch_remote_media`, over a stub
  sandbox. They skip when the image is not local (CI has no image).
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_HERMES = _ROOT / "docker" / "hermes"
_PLUGIN_DIR = _HERMES / "plugins" / "seshat-sandbox-media"
_PROBE = _ROOT / "tests" / "scripts" / "hermes_sandbox_media_probe.py"
_IMAGE = "seshat-hermes:1.0.3"
_README = (_HERMES / "README.md").read_text(encoding="utf-8")
_CACHE = "/opt/data/cache/documents"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "seshat_sandbox_media_under_test", _PLUGIN_DIR / "__init__.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # No bytecode: a __pycache__ in docker/hermes would be read as text by the phone-number scan of test_hermes_signal.py.
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = keep
    return module


plugin = _load()


class _Copier:
    """A stand-in for the copy: it records each call and answers with a fixed host path, or refuses."""

    def __init__(self, refuse: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self.refuse = refuse or set()

    def __call__(self, path: str) -> str | None:
        self.calls.append(path)
        if path in self.refuse:
            return None
        return f"{_CACHE}/remote_{len(self.calls):02d}_{path.rsplit('/', 1)[-1]}"


# ---------------------------------------------------------------- the path rules


@pytest.mark.parametrize(
    ("raw", "relative", "expected"),
    [
        ("/workspace/chart.png", False, "/workspace/chart.png"),
        (
            "/workspace/a/b/../c.png",
            False,
            None,
        ),  # a `..` part is refused as written, never normalized away
        ("/workspace/./chart.png", False, "/workspace/chart.png"),
        ("/workspace//chart.png", False, "/workspace/chart.png"),
        ("/workspace/../etc/passwd", False, None),
        ("/workspace/..", False, None),
        ("/workspace", False, None),
        ("/workspace/", False, None),
        ("//workspace/chart.png", False, None),
        ("/workspacex/chart.png", False, None),
        ("/etc/passwd", False, None),
        ("/tmp/chart.png", False, None),
        ("/opt/data/cache/documents/remote_01_chart.png", False, None),
        ("~/chart.png", False, None),
        ("chart.png", False, None),
        ("chart.html", True, "/workspace/chart.html"),
        ("sub/chart.html", True, "/workspace/sub/chart.html"),
        ("../chart.html", True, None),
        ("~/chart.html", True, None),
        ("file:///workspace/chart.html", True, None),
        ("https://example.com/chart.html", True, None),
        ("/workspace/a\x00b.png", False, None),
        ("/workspace\\chart.png", False, None),
        ("", False, None),
    ],
)
def test_sandbox_path_accepts_only_a_file_under_the_workspace(
    raw: str, relative: bool, expected: str | None
) -> None:
    assert plugin.sandbox_path(raw, allow_relative=relative) == expected


# ---------------------------------------------------------------- the rewrite (AC-1, host side)


def test_a_media_path_and_a_preview_path_are_rewritten_to_the_copies() -> None:
    copier = _Copier()
    text = 'Chart:\nMEDIA:/workspace/chart.png\n\n::preview{file="/workspace/w.html" height="300"}\nEnd.'
    out = plugin.rewrite_reply(text, copier)
    assert copier.calls == ["/workspace/chart.png", "/workspace/w.html"]
    assert out == (
        f'Chart:\nMEDIA:{_CACHE}/remote_01_chart.png\n\n::preview{{file="{_CACHE}/remote_02_w.html" height="300"}}\nEnd.'
    )


@pytest.mark.parametrize(
    "text",
    [
        "MEDIA:/etc/passwd",
        "MEDIA:/tmp/chart.png",
        "MEDIA:/workspace/../etc/passwd",
        "MEDIA:/workspace/a/../../etc/passwd",
        "MEDIA:~/chart.png",
        "MEDIA:/opt/data/config.yaml",
        '::preview{file="../etc/passwd"}',
        '::preview{file="/etc/passwd"}',
        '::preview{file="file:///workspace/w.html"}',
        "A chart is at /workspace/chart.png.",
        "no reference at all",
    ],
)
def test_a_path_outside_the_workspace_is_left_alone_and_nothing_is_copied(text: str) -> None:
    copier = _Copier()
    assert plugin.rewrite_reply(text, copier) == text
    assert copier.calls == []


def test_a_refused_or_missing_file_leaves_its_path_and_copies_nothing_else() -> None:
    copier = _Copier(refuse={"/workspace/none.png"})
    text = "MEDIA:/workspace/none.png and MEDIA:/workspace/chart.png"
    out = plugin.rewrite_reply(text, copier)
    assert out == f"MEDIA:/workspace/none.png and MEDIA:{_CACHE}/remote_02_chart.png"


def test_the_seeded_negative_the_workspace_gate_is_what_keeps_an_outside_path_from_the_copier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the gate open, the same texts reach the copier: so the test above can fail."""
    monkeypatch.setattr(
        plugin, "sandbox_path", lambda raw, **_: raw if raw.startswith("/") else None
    )
    copier = _Copier()
    plugin.rewrite_reply(
        "MEDIA:/etc/passwd MEDIA:/workspace/../etc/passwd MEDIA:/tmp/chart.png", copier
    )
    assert copier.calls == ["/etc/passwd", "/workspace/../etc/passwd", "/tmp/chart.png"]


def test_the_same_file_is_copied_once_and_replaced_everywhere() -> None:
    copier = _Copier()
    out = plugin.rewrite_reply("MEDIA:/workspace/c.png then MEDIA:/workspace/c.png", copier)
    assert copier.calls == ["/workspace/c.png"]
    assert out.count(f"{_CACHE}/remote_01_c.png") == 2


def test_one_answer_copies_at_most_max_files_distinct_files() -> None:
    copier = _Copier()
    text = "\n".join(f"MEDIA:/workspace/f{i}.png" for i in range(plugin.MAX_FILES + 3))
    out = plugin.rewrite_reply(text, copier)
    assert len(copier.calls) == plugin.MAX_FILES
    assert out.count("/workspace/f") == 3


@pytest.mark.parametrize(
    ("text", "written", "sandbox"),
    [
        ('MEDIA:"/workspace/my chart.png"', "/workspace/my chart.png", "/workspace/my chart.png"),
        ("MEDIA:`/workspace/chart.png`", "/workspace/chart.png", "/workspace/chart.png"),
        ("MEDIA:'/workspace/chart.png'", "/workspace/chart.png", "/workspace/chart.png"),
        ("see MEDIA:/workspace/chart.png.", "/workspace/chart.png", "/workspace/chart.png"),
        ("(MEDIA:/workspace/chart.png), then", "/workspace/chart.png", "/workspace/chart.png"),
        ("MEDIA: /workspace/chart.png", "/workspace/chart.png", "/workspace/chart.png"),
        ("media:/workspace/chart.png", "/workspace/chart.png", "/workspace/chart.png"),
        ('::preview{file="chart.html"}', "chart.html", "/workspace/chart.html"),
        ("::preview{file='/workspace/c.html'}", "/workspace/c.html", "/workspace/c.html"),
        (
            '::preview{height="200" file="/workspace/c.html"}',
            "/workspace/c.html",
            "/workspace/c.html",
        ),
    ],
)
def test_the_forms_that_the_webapp_reads_are_found(text: str, written: str, sandbox: str) -> None:
    copier = _Copier()
    out = plugin.rewrite_reply(text, copier)
    assert copier.calls == [sandbox]
    assert out == text.replace(written, f"{_CACHE}/remote_01_{sandbox.rsplit('/', 1)[-1]}")


def test_a_sentence_mark_after_the_path_stays_after_the_copy() -> None:
    out = plugin.rewrite_reply("see MEDIA:/workspace/chart.png.", _Copier())
    assert out == f"see MEDIA:{_CACHE}/remote_01_chart.png."


def test_a_masked_span_is_not_read() -> None:
    """The mask hides code and quotes (Hermes's `_mask_media_scan_text`); a hidden reference copies nothing."""

    def mask(text: str) -> str:
        return re.sub(r"`[^`]+`", lambda m: " " * len(m.group(0)), text)

    copier = _Copier()
    text = "`MEDIA:/workspace/a.png` and MEDIA:/workspace/b.png"
    out = plugin.rewrite_reply(text, copier, mask=mask)
    assert copier.calls == ["/workspace/b.png"]
    assert out.startswith("`MEDIA:/workspace/a.png` and ")


def test_a_mask_that_changes_the_length_leaves_the_text_alone() -> None:
    copier = _Copier()
    assert (
        plugin.rewrite_reply("MEDIA:/workspace/a.png", copier, mask=lambda t: t[:-1])
        == "MEDIA:/workspace/a.png"
    )
    assert copier.calls == []


def test_the_hook_never_raises_and_returns_none_without_hermes() -> None:
    """On the host there is no Hermes: the imports inside the hook fail, and the answer stays as it is."""
    assert plugin.transform_llm_output("MEDIA:/workspace/a.png", "desktop") is None
    assert plugin.transform_llm_output(None, "desktop") is None


def test_register_hooks_only_transform_llm_output_and_never_holds_the_stream() -> None:
    class Ctx:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Callable[..., object], dict[str, object]]] = []

        def register_hook(self, name: str, cb: Callable[..., object], **kwargs: object) -> None:
            self.calls.append((name, cb, kwargs))

    ctx = Ctx()
    plugin.register(ctx)
    assert [(n, cb) for n, cb, _ in ctx.calls] == [
        ("transform_llm_output", plugin.transform_llm_output)
    ]
    assert "hold_stream" not in ctx.calls[0][2]


# ---------------------------------------------------------------- the files that pin the plugin (AC-4, AC-5)


def test_the_plugin_manifest_names_the_one_hook_and_asks_for_no_capability() -> None:
    manifest = yaml.safe_load((_PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["name"] == "seshat-sandbox-media"
    assert manifest["provides_hooks"] == ["transform_llm_output"]
    assert "capabilities" not in manifest


def test_the_config_enables_the_plugin_and_the_hook_has_room_for_a_copy() -> None:
    plugins = yaml.safe_load((_HERMES / "config.yaml").read_text(encoding="utf-8"))["plugins"]
    assert plugins["enabled"] == ["seshat-sandbox-media"]
    assert 60 <= plugins["hook_callback_timeout"] <= 300
    assert "disabled" not in plugins


def test_the_image_bakes_the_plugin_into_the_bundled_plugin_directory() -> None:
    text = (_HERMES / "Dockerfile.hermes").read_text(encoding="utf-8")
    assert "COPY plugins/seshat-sandbox-media /opt/hermes/plugins/seshat-sandbox-media" in text
    assert "compileall" in text
    # the build context is docker/hermes, so the COPY source exists there
    compose = yaml.safe_load((_HERMES / "docker-compose.yml").read_text(encoding="utf-8"))
    assert compose["services"]["hermes-config"]["build"]["context"] == "."
    assert (_PLUGIN_DIR / "__init__.py").is_file() and (_PLUGIN_DIR / "plugin.yaml").is_file()


def test_the_plugin_source_does_not_hold_the_stream_or_print_or_read_the_environment() -> None:
    source = (_PLUGIN_DIR / "__init__.py").read_text(encoding="utf-8")
    code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    assert "hold_stream=" not in code
    assert not re.search(r"\bprint\(|os\.environ|os\.getenv", code)
    # Hermes is imported inside functions only, so the logic runs without it
    assert not re.search(
        r"^(?:from|import) (?:gateway|agent|hermes_cli|tools)\b", source, re.MULTILINE
    )


def test_the_bump_check_pins_the_hook_and_every_hermes_name_that_the_plugin_uses() -> None:
    bump = (_HERMES / "check-bump.py").read_text(encoding="utf-8")
    assert "# 12." in bump
    source = (_PLUGIN_DIR / "__init__.py").read_text(encoding="utf-8")
    used = set(re.findall(r"from (gateway\.\S+|agent\.\S+) import ([^\n]+)", source))
    assert used, "the plugin imports Hermes names inside its functions"
    for module, names in used:
        for name in (n.strip(" ()") for n in names.split(",")):
            assert name in bump, f"check-bump.py does not pin {module}.{name}"
    for text in (
        "transform_llm_output",
        "VALID_HOOKS",
        "fetch_remote_media",
        "response_transformed",
    ):
        assert text in bump, text


def test_the_readme_describes_the_plugin_its_deploy_order_and_the_upstream_gap() -> None:
    assert "## Sandbox media plugin (FRE-1848)" in _README
    section = _README.split("## Sandbox media plugin (FRE-1848)", 1)[1].split("\n## ", 1)[0]
    for text in (
        "transform_llm_output",
        "fetch_remote_media",
        "hold_stream",
        "response_transformed",
        "cache/documents",
        "24 hours",
        "docker compose -p hermes build",
        "check-bump.py",
        "needs_image",
    ):
        assert text in section, text
    inventory = (_ROOT / "config" / "third_party_inventory.yaml").read_text(encoding="utf-8")
    assert "seshat-sandbox-media" in inventory and "check 12" in inventory


# ---------------------------------------------------------------- inside the Hermes image (AC-1, AC-2, AC-4)


def _have_image() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return (
            subprocess.run(
                ["docker", "image", "inspect", _IMAGE], capture_output=True, check=False, timeout=60
            ).returncode
            == 0
        )
    except OSError, subprocess.TimeoutExpired:
        return False


needs_image = pytest.mark.skipif(
    not _have_image(), reason="needs Docker and the Hermes image locally (no pull)"
)


@cache
def _probe(seed: str = "") -> dict[str, Any]:
    """Run the probe in a throwaway container: no network, no capability, uid 10001, a scratch home."""
    args = ["--seed", seed] if seed else []
    proc = subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none", "--user", "10001:10001", "--cap-drop", "ALL",
            "--tmpfs", "/h:rw,mode=700,uid=10001,gid=10001",
            "-e", "HERMES_HOME=/h",
            "-v", f"{_HERMES / 'config.yaml'}:/seed/config.yaml:ro",
            "-v", f"{_PLUGIN_DIR}:/opt/hermes/plugins/seshat-sandbox-media:ro",
            "-v", f"{_PROBE}:/probe.py:ro",
            "--entrypoint", "/bin/sh", _IMAGE,
            "-c", "cp /seed/config.yaml /h/config.yaml && cd /opt/hermes && "
            f"exec /opt/hermes/.venv/bin/python /probe.py {' '.join(args)}",
        ],
        capture_output=True, text=True, check=False, timeout=300,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr[-800:]
    result: dict[str, Any] = json.loads(proc.stdout.strip().splitlines()[-1])
    return result


@pytest.fixture(scope="module")
def probe() -> Iterator[dict[str, Any]]:
    yield _probe()


_LEFT_ALONE = [
    "etc_passwd", "outside_tmp", "dotdot", "dotdot_preview", "missing", "denied_dir", "link_out", "link_passwd",
    "secret", "host_path", "home", "url", "in_code", "no_reference", "signal", "no_context",
]  # fmt: skip


@needs_image
def test_the_plugin_loads_through_real_discovery_with_the_real_config_and_does_not_hold_the_stream(
    probe: dict[str, Any],
) -> None:
    assert probe["loaded"] is True and probe["load_error"] is None
    assert probe["hooks"] == ["transform_llm_output"]
    assert probe["hold_stream"] is False


@needs_image
def test_in_the_image_a_media_path_and_a_preview_path_become_copies_with_equal_bytes(
    probe: dict[str, Any],
) -> None:
    media, preview = probe["media"], probe["preview"]
    assert media["unchanged"] is False and media["new_files"] == 1 and media["bytes_equal"] is True
    assert re.fullmatch(
        r"Here: MEDIA:<cache>/remote_[0-9a-f]{12}_chart\.png\nDone\.", str(media["result"])
    )
    assert (
        preview["unchanged"] is False
        and preview["new_files"] == 1
        and preview["bytes_equal"] is True
    )
    assert re.fullmatch(
        r'Widget:\n\n::preview\{file="<cache>/remote_[0-9a-f]{12}_widget\.html" height="300"\}\n',
        str(preview["result"]),
    )
    assert (
        probe["cache_dir"] == "<home>/cache/documents"
    )  # the folder that the Webapp file routes read


@needs_image
def test_in_the_image_a_relative_preview_a_quoted_path_and_a_repeat_are_handled(
    probe: dict[str, Any],
) -> None:
    assert probe["preview_relative"]["new_files"] == 1
    assert probe["quoted_spaces"]["new_files"] == 2 and "/workspace" not in str(
        probe["quoted_spaces"]["result"]
    )
    assert probe["same_twice"]["new_files"] == 1 and probe["same_twice"]["fetched"] == [
        "/workspace/chart.png"
    ]


@needs_image
@pytest.mark.parametrize("case", _LEFT_ALONE)
def test_in_the_image_a_path_that_must_not_move_stays_as_written_and_no_file_is_made(
    probe: dict[str, Any], case: str
) -> None:
    assert probe[case]["unchanged"] is True, case
    assert probe[case].get("new_files", 0) == 0, case


@needs_image
@pytest.mark.parametrize(
    "case",
    ["etc_passwd", "outside_tmp", "dotdot", "dotdot_preview", "missing", "denied_dir", "link_out", "link_passwd",
     "host_path", "home", "url", "in_code", "no_reference", "signal"],
)  # fmt: skip
def test_in_the_image_no_byte_leaves_the_sandbox_for_a_refused_path(
    probe: dict[str, Any], case: str
) -> None:
    assert probe[case]["fetched"] == [], case


@needs_image
def test_in_the_image_a_secret_in_a_workspace_file_is_refused_after_the_copy_and_the_copy_is_removed(
    probe: dict[str, Any],
) -> None:
    assert probe["secret"]["fetched"] == ["/workspace/notes.txt"]
    assert probe["secret"]["new_files"] == 0
    assert not any(name.endswith("notes.txt") for name in probe["leftovers"])


@needs_image
def test_in_the_image_signal_is_untouched_and_the_sandbox_files_are_not_changed(
    probe: dict[str, Any],
) -> None:
    assert probe["signal"]["unchanged"] is True and probe["signal"]["fetched"] == []
    assert probe["sources_intact"] is True


@needs_image
def test_in_the_image_the_copy_works_after_the_session_id_has_left_the_session_key(
    probe: dict[str, Any],
) -> None:
    """Context compression gives the agent a new session id; the sandbox stays under the session key."""
    assert (
        probe["session_id_rotated"]["unchanged"] is False
        and probe["session_id_rotated"]["new_files"] == 1
    )


@needs_image
@pytest.mark.parametrize(
    ("seed", "flipped"),
    [
        ("gate", ["outside_tmp", "link_out"]),
        ("deny", ["denied_dir"]),
        ("guard", ["secret"]),
        ("context", ["session_id_rotated"]),
    ],
)
def test_seeded_negative_each_rule_flips_its_own_case_when_it_is_switched_off(
    seed: str, flipped: list[str]
) -> None:
    """Switch one rule off and the case that guards it changes: the refusal tests above can fail."""
    seeded = _probe(seed)
    base = _probe()
    for case in flipped:
        assert base[case]["unchanged"] is (case != "session_id_rotated"), case
        assert seeded[case]["unchanged"] is (case == "session_id_rotated"), (seed, case)
    # the other refusals still hold: only the named rule moved
    for case in ("etc_passwd", "dotdot", "missing", "signal", "no_context"):
        assert seeded[case]["unchanged"] is True, (seed, case)


def _run_bump_check(plugin_dir: Path) -> subprocess.CompletedProcess[str]:
    """Run check-bump.py in the image (the README command) with `plugin_dir` where the built image holds the plugin."""
    return subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none", "--tmpfs", "/h:rw,mode=755",
            "-v", f"{_HERMES / 'config.yaml'}:/seed/config.yaml:ro",
            "-v", f"{_HERMES / 'managed-config.yaml'}:/m/config.yaml:ro", "-e", "HERMES_MANAGED_DIR=/m",
            "-v", f"{_HERMES / 'check-bump.py'}:/check-bump.py:ro",
            "-v", f"{plugin_dir}:/opt/hermes/plugins/seshat-sandbox-media:ro",
            "-e", "HERMES_HOME=/h", "--entrypoint", "/bin/sh", _IMAGE,
            "-c", "cp /seed/config.yaml /h/config.yaml && cd /opt/hermes && /opt/hermes/.venv/bin/python /check-bump.py",
        ],
        capture_output=True, text=True, check=False, timeout=300,
    )  # fmt: skip


@needs_image
def test_the_bump_check_passes_with_the_plugin_and_fails_when_the_hook_name_is_not_the_one_hermes_fires(
    tmp_path: Path,
) -> None:
    good = _run_bump_check(_PLUGIN_DIR)
    assert good.returncode == 0, good.stdout[-800:]
    assert "ok   the plugin seshat-sandbox-media loads with the plugins block" in good.stdout
    assert (
        "ok   the hook transform_llm_output exists and the turn finalizer fires it" in good.stdout
    )
    # Seeded negative: a plugin that hooks a name Hermes does not fire (what a rename upstream looks like) fails the check.
    renamed = tmp_path / "seshat-sandbox-media"
    shutil.copytree(_PLUGIN_DIR, renamed, ignore=shutil.ignore_patterns("__pycache__"))
    source = (renamed / "__init__.py").read_text(encoding="utf-8")
    (renamed / "__init__.py").write_text(
        source.replace('HOOK = "transform_llm_output"', 'HOOK = "transform_llm_answer"'),
        encoding="utf-8",
    )
    renamed.chmod(0o755)
    bad = _run_bump_check(renamed)
    assert bad.returncode == 1, bad.stdout[-800:]
    assert "FAIL the plugin seshat-sandbox-media loads" in bad.stdout
