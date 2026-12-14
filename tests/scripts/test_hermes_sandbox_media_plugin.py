# ruff: noqa: D103
"""The sandbox media plugin (FRE-1848): a chart or a widget that Hermes makes in the sandbox reaches the Webapp.

Two kinds of test:
- Host tests. The plugin logic imports nothing from Hermes at module level, so they run in CI with a stand-in
  copier. They cover the path rules, the text rewrite, the hook's failure mode and the files that pin the plugin.
- Image tests (`needs_image`). They run `hermes_sandbox_media_probe.py` inside the Hermes image (offline, scratch
  home), with the real plugin discovery, the real hook dispatch and Hermes's own `fetch_remote_media`, over a stub
  sandbox. They run only with `SESHAT_HERMES_IMAGE_TESTS=1`, Docker and the local image: they start about ten
  containers, and this server also runs production. CI has no image and skips them.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from types import ModuleType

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
        # A relative path stays relative: the sandbox resolves it against its own current directory.
        ("chart.html", True, "chart.html"),
        ("sub/chart.html", True, "sub/chart.html"),
        ("./sub//chart.html", True, "sub/chart.html"),
        (".", True, None),
        ("-n", True, None),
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


def test_a_refused_path_does_not_use_up_a_copy() -> None:
    """MAX_FILES counts copies, not tries: eight missing paths before a real chart must not hide the chart."""
    missing = {f"/workspace/none{i}.png" for i in range(plugin.MAX_FILES)}
    copier = _Copier(refuse=missing)
    text = " ".join(f"MEDIA:{path}" for path in sorted(missing)) + " MEDIA:/workspace/chart.png"
    out = plugin.rewrite_reply(text, copier)
    assert out.endswith(f"MEDIA:{_CACHE}/remote_{plugin.MAX_FILES + 1:02d}_chart.png")


def test_the_tries_are_bounded_too() -> None:
    """Refused paths do not count as copies, so a second bound keeps the hook short."""
    paths = [f"/workspace/none{i}.png" for i in range(plugin.MAX_PATHS + 5)]
    copier = _Copier(refuse=set(paths))
    plugin.rewrite_reply(" ".join(f"MEDIA:{p}" for p in paths), copier)
    assert len(copier.calls) == plugin.MAX_PATHS


def test_a_copy_that_raises_refuses_only_its_own_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """The second of two files fails inside the copy: the first copy is still used, the second path stays."""
    seen: list[str] = []

    def copy_one(path: str) -> str | None:
        seen.append(path)
        if path.endswith("boom.png"):
            raise OSError("the sandbox went away")
        return f"{_CACHE}/remote_01_{path.rsplit('/', 1)[-1]}"

    monkeypatch.setattr(plugin, "_copy_one", copy_one)
    out = plugin.rewrite_reply(
        "MEDIA:/workspace/chart.png and MEDIA:/workspace/boom.png and MEDIA:/workspace/b.png",
        plugin._copy_out,
    )
    assert seen == ["/workspace/chart.png", "/workspace/boom.png", "/workspace/b.png"]
    assert out == (
        f"MEDIA:{_CACHE}/remote_01_chart.png and MEDIA:/workspace/boom.png and MEDIA:{_CACHE}/remote_01_b.png"
    )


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
        ('::preview{file="chart.html"}', "chart.html", "chart.html"),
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


@pytest.mark.parametrize(
    ("text", "path", "tail"),
    [
        ("see MEDIA:/workspace/chart.png.", "/workspace/chart.png", "."),
        ("see MEDIA:/workspace/chart.png?!", "/workspace/chart.png", "?!"),
        ("MEDIA:/workspace/chart.png).", "/workspace/chart.png", ")."),
        ("(MEDIA:/workspace/plot_(1).png)", "/workspace/plot_(1).png", ")"),
        ("MEDIA:/workspace/plot_(1).png.", "/workspace/plot_(1).png", "."),
        # a mark that can be part of a file name stays in the name
        ("MEDIA:/workspace/chart_", "/workspace/chart_", ""),
        ("MEDIA:/workspace/a*b_*", "/workspace/a*b_*", ""),
    ],
)
def test_only_a_sentence_mark_or_an_unbalanced_bracket_ends_the_path(
    text: str, path: str, tail: str
) -> None:
    copier = _Copier()
    out = plugin.rewrite_reply(text, copier)
    assert copier.calls == [path]
    assert out.endswith(f"{_CACHE}/remote_01_{path.rsplit('/', 1)[-1]}{tail}")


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
    # The import lines above do not show the sandbox method and the session variable that the plugin reads. Each one is
    # in the plugin source, and check 12 reads each one from the image (the second string of each pair).
    for in_plugin, in_bump in (
        ("env.fetch_realpath(", "BaseEnvironment.fetch_realpath"),
        ('get_session_env("HERMES_SESSION_KEY")', 'get_session_env("HERMES_SESSION_KEY")'),
    ):
        assert in_plugin in source, in_plugin
        assert in_bump in bump, in_bump
    for text in (
        "transform_llm_output",
        "VALID_HOOKS",
        "fetch_remote_media",
        "response_transformed",
        "readlink -f",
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


_OPT_IN = "SESHAT_HERMES_IMAGE_TESTS"


def _have_image() -> bool:
    # Opt in by name: about ten throwaway containers load the host (this server also runs production), so a plain
    # `make test` never starts them, even when the image is local.
    if os.environ.get(_OPT_IN) != "1":
        return False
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
    not _have_image(),
    reason=f"set {_OPT_IN}=1, with Docker and the Hermes image local (no pull), to run the image tests",
)


_Probe = dict[str, object]


def _case(probe: _Probe, name: str) -> dict[str, object]:
    """One case of the probe result, narrowed to its own mapping."""
    value = probe[name]
    assert isinstance(value, dict), name
    return value


@cache
def _probe(seed: str = "") -> _Probe:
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
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert isinstance(result, dict)
    return result


@pytest.fixture(scope="module")
def probe() -> Iterator[_Probe]:
    yield _probe()


_LEFT_ALONE = [
    "etc_passwd", "outside_tmp", "dotdot", "dotdot_preview", "missing", "denied_dir", "link_out", "link_passwd",
    "secret", "host_path", "home", "url", "in_code", "no_reference", "signal", "no_context",
    "relative_not_in_cwd", "relative_link_out", "relative_dash",
]  # fmt: skip


@needs_image
def test_the_plugin_loads_through_real_discovery_with_the_real_config_and_does_not_hold_the_stream(
    probe: _Probe,
) -> None:
    assert probe["loaded"] is True and probe["load_error"] is None
    assert probe["hooks"] == ["transform_llm_output"]
    assert probe["hold_stream"] is False


@needs_image
def test_in_the_image_a_media_path_and_a_preview_path_become_copies_with_equal_bytes(
    probe: _Probe,
) -> None:
    media, preview = _case(probe, "media"), _case(probe, "preview")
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
def test_in_the_image_a_quoted_path_and_a_repeat_are_handled(probe: _Probe) -> None:
    quoted, twice = _case(probe, "quoted_spaces"), _case(probe, "same_twice")
    assert quoted["new_files"] == 2 and "/workspace" not in str(quoted["result"])
    assert twice["new_files"] == 1 and twice["fetched"] == ["/workspace/chart.png"]


@needs_image
def test_in_the_image_a_relative_preview_follows_the_current_directory_of_the_sandbox_shell(
    probe: _Probe,
) -> None:
    """The stub shell stands in /workspace/sub, not in /workspace: `dir/plot.png` is /workspace/sub/dir/plot.png."""
    relative = _case(probe, "preview_relative")
    assert relative["unchanged"] is False and relative["new_files"] == 1
    assert relative["fetched"] == ["/workspace/sub/dir/plot.png"]
    assert re.fullmatch(
        r'::preview\{file="<cache>/remote_[0-9a-f]{12}_plot\.png"\}', str(relative["result"])
    )
    # `sub/dir/plot.png` would be right only if the plugin guessed /workspace: it must not.
    assert _case(probe, "relative_not_in_cwd")["unchanged"] is True


@needs_image
@pytest.mark.parametrize("case", _LEFT_ALONE)
def test_in_the_image_a_path_that_must_not_move_stays_as_written_and_no_file_is_made(
    probe: _Probe, case: str
) -> None:
    result = _case(probe, case)
    assert result["unchanged"] is True, case
    assert result.get("new_files", 0) == 0, case


@needs_image
@pytest.mark.parametrize(
    "case",
    ["etc_passwd", "outside_tmp", "dotdot", "dotdot_preview", "missing", "denied_dir", "link_out", "link_passwd",
     "host_path", "home", "url", "in_code", "no_reference", "signal", "relative_not_in_cwd", "relative_link_out",
     "relative_dash"],
)  # fmt: skip
def test_in_the_image_no_byte_leaves_the_sandbox_for_a_refused_path(
    probe: _Probe, case: str
) -> None:
    assert _case(probe, case)["fetched"] == [], case


@needs_image
def test_in_the_image_a_secret_in_a_workspace_file_is_refused_after_the_copy_and_the_copy_is_removed(
    probe: _Probe,
) -> None:
    secret = _case(probe, "secret")
    leftovers = probe["leftovers"]
    assert isinstance(leftovers, list)
    assert secret["fetched"] == ["/workspace/notes.txt"]
    assert secret["new_files"] == 0
    assert not any(str(name).endswith("notes.txt") for name in leftovers)


@needs_image
def test_in_the_image_a_copy_that_raises_refuses_its_own_path_and_keeps_the_copy_before_it(
    probe: _Probe,
) -> None:
    raised = _case(probe, "second_raises")
    assert raised["fetched"] == ["/workspace/chart.png", "/workspace/boom.png"]
    assert raised["new_files"] == 1
    assert re.fullmatch(
        r"MEDIA:<cache>/remote_[0-9a-f]{12}_chart\.png MEDIA:/workspace/boom\.png",
        str(raised["result"]),
    )


@needs_image
def test_in_the_image_signal_is_untouched_and_the_sandbox_files_are_not_changed(
    probe: _Probe,
) -> None:
    signal = _case(probe, "signal")
    assert signal["unchanged"] is True and signal["fetched"] == []
    assert probe["sources_intact"] is True


@needs_image
def test_in_the_image_the_copy_works_after_the_session_id_has_left_the_session_key(
    probe: _Probe,
) -> None:
    """Context compression gives the agent a new session id; the sandbox stays under the session key."""
    rotated = _case(probe, "session_id_rotated")
    assert rotated["unchanged"] is False and rotated["new_files"] == 1


@needs_image
@pytest.mark.parametrize(
    ("seed", "flipped"),
    [
        ("gate", ["outside_tmp", "link_out", "relative_link_out"]),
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
        assert _case(base, case)["unchanged"] is (case != "session_id_rotated"), case
        assert _case(seeded, case)["unchanged"] is (case == "session_id_rotated"), (seed, case)
    # the other refusals still hold: only the named rule moved
    for case in ("etc_passwd", "dotdot", "missing", "signal", "no_context"):
        assert _case(seeded, case)["unchanged"] is True, (seed, case)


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
