"""Probe of the sandbox media plugin (FRE-1848), run INSIDE the Hermes image by the tests.

The tests mount this file, the plugin directory and docker/hermes/config.yaml, and run it with the Python of the
Hermes venv, offline, with no secret. It loads the plugin through the real plugin discovery, binds the session
context as `tui_gateway` does, registers a stub sandbox where the terminal tool would, and fires the real
`transform_llm_output` hook. The stub sandbox is a temporary directory, with a real `/etc/passwd`, a symlink out of
the workspace and a credential directory, so that only the rules of the plugin and of Hermes can refuse a copy.

It prints one JSON object. Names and counts only. The argument `--seed NAME` switches one rule off, to show that the
case that guards it can fail:
  gate        the `/workspace` gate of the plugin (`sandbox_path`) accepts any path
  deny        Hermes's deny list (`remote_path_is_denied`) allows everything
  context     the lookup key is not bound to the session key (the plugin uses the session id, as Hermes does)
  guard       the outbound file guard accepts every copy
"""

# mypy: disable-error-code="import-not-found"
from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, "/opt/hermes")

PLUGIN_DIR = "/opt/hermes/plugins/seshat-sandbox-media"
PNG = b"\x89PNG\r\n\x1a\nfake chart"
HTML = b"<html><body><svg></svg></body></html>"
KEY = "20261214_probe"
SECRET_FILE = b"aws_secret_access_key = AKIAIOSFODNN7EXAMPLE\nsk-ant-api03-" + b"A" * 80 + b"\n"
TREE = {
    "workspace/chart.png": PNG,
    "workspace/widget.html": HTML,
    "workspace/sub/dir/plot.png": PNG,
    "workspace/.ssh/id.png": PNG,
    "workspace/boom.png": PNG,
    "workspace/notes.txt": SECRET_FILE,
    "tmp/outside.png": PNG,
    "etc/passwd": b"root:x:0:0:fake:/root:/bin/sh\n",
}
SYMLINKS = {
    "workspace/to_tmp.png": "/tmp/outside.png",
    "workspace/to_passwd.png": "../etc/passwd",
    "workspace/sub/to_out.png": "/tmp/outside.png",
}
# The current directory of the stub sandbox shell. It is NOT /workspace, as in the real sandbox (the shell starts in
# the home of the container, and nothing in config.yaml sets terminal.cwd): a relative path must follow it.
SANDBOX_CWD = "/workspace/sub"


def main() -> None:
    """Run every case and print the result as one JSON line."""
    seed = sys.argv[sys.argv.index("--seed") + 1] if "--seed" in sys.argv else ""
    root = Path(tempfile.mkdtemp())
    for name, data in TREE.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    for name, target in SYMLINKS.items():
        (root / name).symlink_to(
            target if not target.startswith("/") else root / target.lstrip("/")
        )
    fetched: list[str] = []

    class StubSandbox:
        """What DockerEnvironment gives fetch_remote_media, over a directory. It resolves real links."""

        env_type = "docker"
        _remote_home = None

        def _local(self, remote: str) -> Path:
            return root / remote.lstrip("/")

        def fetch_realpath(self, remote_path: str) -> str | None:
            """`readlink -f` in the shell of the sandbox: a relative path starts at its current directory."""
            full = remote_path if remote_path.startswith("/") else f"{SANDBOX_CWD}/{remote_path}"
            local = self._local(os.path.normpath(full))
            if not local.is_file():
                return None
            return "/" + os.path.relpath(os.path.realpath(local), os.path.realpath(root))

        def fetch_file(self, remote_path: str, local_dest: Path, *, max_bytes: int) -> None:
            fetched.append(remote_path)
            if "boom" in remote_path:
                raise OSError("stub failure")
            Path(local_dest).write_bytes(self._local(remote_path).read_bytes())

    os.environ["TERMINAL_ENV"] = "docker"
    os.environ["TERMINAL_CONTAINER_PERSISTENT"] = "false"
    os.environ["TERMINAL_DOCKER_VOLUMES"] = json.dumps(["seshat_hermes_scratch:/workspace"])

    import tools.terminal_tool as terminal_tool
    from gateway.platforms import base
    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_cli import plugins

    plugins.discover_plugins(force=True)
    manager = plugins.get_plugin_manager()
    loaded = manager._plugins.get("seshat-sandbox-media")
    out: dict[str, object] = {
        "loaded": bool(loaded and getattr(loaded, "enabled", True)),
        "load_error": getattr(loaded, "error", None),
        "hooks": sorted(
            h for h, cbs in manager._hooks.items() if h == "transform_llm_output" and cbs
        ),
        "hold_stream": manager.holds_stream(),
    }
    module = importlib.import_module(
        next(
            m
            for m in sys.modules
            if m.endswith("seshat_sandbox_media") or m.endswith("seshat-sandbox-media")
        )
    )

    def bind(session_id: str, platform: str = "desktop") -> list[object]:
        tokens = set_session_vars(
            session_key=KEY, session_id=session_id, source=platform, platform=""
        )
        terminal_tool._active_environments[terminal_tool._resolve_container_task_id(KEY)] = (
            StubSandbox()
        )
        return list(tokens)

    def fire(text: str, platform: str = "desktop") -> str:
        """The hook as turn_finalizer fires it: first string wins."""
        results = plugins.invoke_hook(
            "transform_llm_output",
            response_text=text,
            session_id=KEY,
            model="m",
            platform=platform,
            turn_id="t",
        )
        return next((r for r in results if isinstance(r, str) and r), text)

    patches = []
    if seed == "gate":
        patches.append(
            mock.patch.object(
                module,
                "sandbox_path",
                lambda raw, **k: os.path.normpath(raw) if raw else None,
            )
        )
    if seed == "deny":
        from gateway import media_fetch

        patches.append(
            mock.patch.object(media_fetch, "remote_path_is_denied", lambda *a, **k: False)
        )
    if seed == "guard":
        patches.append(mock.patch("agent.outbound_files.scan_outbound_file", lambda *a, **k: None))
    if seed == "context":
        patches.append(
            mock.patch(
                "gateway.session_context.scoped_current_session_id",
                lambda *a, **k: mock.MagicMock(),
            )
        )
    for patch in patches:
        patch.start()

    cache = Path(base.DOCUMENT_CACHE_DIR)
    out["cache_dir"] = str(cache).replace(str(cache.parent.parent), "<home>")

    def copies() -> list[Path]:
        return sorted(cache.glob("remote_*")) if cache.is_dir() else []

    def run_case(name: str, text: str, *, session_id: str = KEY, platform: str = "desktop") -> None:
        before = len(copies())
        fetched.clear()
        tokens = bind(session_id, platform)
        try:
            result = fire(text, platform)
        finally:
            clear_session_vars(tokens)
        out[name] = {
            "unchanged": result == text,
            "result": result.replace(str(cache), "<cache>"),
            "new_files": len(copies()) - before,
            "fetched": list(fetched),
        }

    sources = {
        p.name: p.read_bytes()
        for p in (root / "workspace").glob("*")
        if p.is_file() and not p.is_symlink()
    }
    run_case("media", "Here: MEDIA:/workspace/chart.png\nDone.")
    new = copies()
    out["media"]["bytes_equal"] = bool(new) and new[0].read_bytes() == PNG  # type: ignore[index]
    run_case("preview", 'Widget:\n\n::preview{file="/workspace/widget.html" height="300"}\n')
    out["preview"]["bytes_equal"] = any(c.read_bytes() == HTML for c in copies())  # type: ignore[index]
    # Relative to the shell of the sandbox (/workspace/sub), not to /workspace.
    run_case("preview_relative", '::preview{file="dir/plot.png"}')
    run_case("second_raises", "MEDIA:/workspace/chart.png MEDIA:/workspace/boom.png")
    run_case(
        "quoted_spaces", 'MEDIA:"/workspace/chart.png" and MEDIA:`/workspace/sub/dir/plot.png`.'
    )
    run_case("same_twice", "MEDIA:/workspace/chart.png MEDIA:/workspace/chart.png")
    for name, text in {
        "etc_passwd": "MEDIA:/etc/passwd",
        "outside_tmp": "MEDIA:/tmp/outside.png",
        "dotdot": "MEDIA:/workspace/../etc/passwd",
        "dotdot_preview": '::preview{file="../etc/passwd"}',
        "relative_not_in_cwd": '::preview{file="sub/dir/plot.png"}',
        "relative_link_out": '::preview{file="to_out.png"}',
        "relative_dash": '::preview{file="-n"}',
        "missing": "MEDIA:/workspace/none.png",
        "denied_dir": "MEDIA:/workspace/.ssh/id.png",
        "link_out": "MEDIA:/workspace/to_tmp.png",
        "link_passwd": "MEDIA:/workspace/to_passwd.png",
        "secret": "MEDIA:/workspace/notes.txt",
        "host_path": "MEDIA:/opt/data/config.yaml",
        "home": "MEDIA:~/x.png",
        "url": '::preview{file="file:///workspace/widget.html"}',
        "in_code": "```\nMEDIA:/workspace/chart.png\n```\nand `MEDIA:/workspace/chart.png`",
        "no_reference": "A chart is in /workspace/chart.png.",
    }.items():
        run_case(name, text)
    run_case("signal", "MEDIA:/workspace/chart.png", platform="signal")
    run_case("session_id_rotated", "MEDIA:/workspace/chart.png", session_id="20261214_child")
    # Control: with the session context cleared, no sandbox is found and nothing is copied.
    before = len(copies())
    terminal_tool._active_environments[terminal_tool._resolve_container_task_id(KEY)] = (
        StubSandbox()
    )
    text = "MEDIA:/workspace/chart.png"
    result = fire(text)
    out["no_context"] = {"unchanged": result == text, "new_files": len(copies()) - before}
    out["sources_intact"] = {
        p.name: p.read_bytes()
        for p in (root / "workspace").glob("*")
        if p.is_file() and not p.is_symlink()
    } == sources
    out["leftovers"] = sorted(p.name.split("_", 2)[2] for p in copies())
    print(json.dumps(out, sort_keys=True))


main()
