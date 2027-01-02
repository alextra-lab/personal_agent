# ruff: noqa: D103
"""The Hermes Qwen4 window, the compaction ceiling and the three SOUL rules (FRE-1861).

Hermes compacts at 75% of the window of the main model, and the window of the compression model only caps that value
(`agent/conversation_compression.py:1865-1876`, `2051-2060`, Hermes v1.0.3). The files are pinned together here so that
one cannot drift from the others: the Qwen4 window (provider and model level), the compression window, the output cap,
the SOUL rules and the README deploy steps. The threshold itself is computed by Hermes's own code in the image:
`docker/hermes/threshold-probe.py` (one opt-in test below runs it, `SESHAT_HERMES_IMAGE_TESTS=1`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_HERMES = _ROOT / "docker" / "hermes"
_QWEN = "unsloth/qwen4-35b-a3b"
_WINDOW = 98304
_CEILING = 65536
_README = (_HERMES / "README.md").read_text(encoding="utf-8")
_SOUL = (_HERMES / "SOUL.md").read_text(encoding="utf-8")


def _d(value: object) -> dict[str, object]:
    assert isinstance(value, dict), type(value)
    return value


def _config() -> dict[str, object]:
    return _d(yaml.safe_load((_HERMES / "config.yaml").read_text(encoding="utf-8")))


def _section(heading: str) -> str:
    start = _README.index(heading)
    rest = _README[start + len(heading) :]
    return rest[: rest.index("\n## ")]


# ---------------------------------------------------------------- AC-1: the window and the ceiling


def test_the_qwen4_window_is_98304_at_the_provider_and_the_model_level() -> None:
    qwen = _d(_d(_config()["providers"])["qwen4"])
    assert qwen["context_length"] == _WINDOW
    assert _d(_d(qwen["models"])[_QWEN])["context_length"] == _WINDOW


def test_the_compression_window_is_the_65536_ceiling() -> None:
    compression = _d(_d(_config()["auxiliary"])["compression"])
    assert compression["context_length"] == _CEILING


def test_the_ceiling_plus_the_output_cap_fits_in_the_qwen4_window() -> None:
    config = _config()
    qwen = _d(_d(config["providers"])["qwen4"])
    cap = _d(qwen["extra_body"])["max_tokens"]
    ceiling = _d(_d(config["auxiliary"])["compression"])["context_length"]
    window = qwen["context_length"]
    assert cap == 16384
    assert isinstance(cap, int)
    assert isinstance(ceiling, int)
    assert isinstance(window, int)
    assert ceiling + cap <= window
    # The window must stay inside the pool of the Mac: 131,072 tokens, shared by all slots.
    assert window <= 131072


def test_no_vendor_window_is_below_the_ceiling() -> None:
    config = _config()
    ceiling = _d(_d(config["auxiliary"])["compression"])["context_length"]
    assert isinstance(ceiling, int)
    for name, provider in _d(config["providers"]).items():
        if not name.startswith("vendor-"):
            continue
        for model, conf in _d(_d(provider)["models"]).items():
            assert _d(conf)["context_length"] >= ceiling, (name, model)  # type: ignore[operator]


def test_the_threshold_probe_is_documented_and_checks_the_three_numbers() -> None:
    probe = (_HERMES / "threshold-probe.py").read_text(encoding="utf-8")
    assert "CEILING = 65536" in probe
    assert "ensure_compression_feasibility_checked" in probe
    assert "threshold + out_cap > window" in probe
    assert "`threshold-probe.py`" in _README


_OPT_IN = "SESHAT_HERMES_IMAGE_TESTS"
_IMAGE = "seshat-hermes:1.0.3-hs1"


def _have_image() -> bool:
    if os.environ.get(_OPT_IN) != "1" or shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "image", "inspect", _IMAGE], capture_output=True, check=False, timeout=60
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return probe.returncode == 0


@pytest.mark.skipif(
    not _have_image(), reason=f"set {_OPT_IN}=1, with Docker and the Hermes image local, to run it"
)
def test_hermes_own_code_gives_a_65536_threshold_for_qwen4_and_for_a_200k_vendor_session(
    tmp_path: Path,
) -> None:
    def run(config: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "docker", "run", "--rm", "--network", "none", "--tmpfs", "/h:rw,mode=755",
                "-v", f"{config}:/seed/config.yaml:ro",
                "-v", f"{_HERMES / 'threshold-probe.py'}:/threshold-probe.py:ro",
                "-e", "HERMES_HOME=/h", "-e", "HERMES_ANTHROPIC_KEY=fake",
                "-e", "HERMES_OPENAI_KEY=fake",
                "-e", "HERMES_SCALEWAY_KEY=fake",
                "--entrypoint", "/bin/sh", _IMAGE,
                "-c", "cp /seed/config.yaml /h/config.yaml && cd /opt/hermes && "
                "/opt/hermes/.venv/bin/python /threshold-probe.py",
            ],
            capture_output=True, text=True, check=False, timeout=900,
        )  # fmt: skip

    good = run(_HERMES / "config.yaml")
    assert good.returncode == 0, good.stdout[-2000:]
    assert f"qwen4: window={_WINDOW} threshold=65,536" in good.stdout
    assert "claude-sonnet-5: window=200000 threshold=65,536" in good.stdout
    # FRE-2049: the default Anthropic model is Haiku 5.5 (window 1,000,000; the price rises above 100,000 input tokens).
    assert "claude-haiku-5-5: window=1000000 threshold=65,536" in good.stdout
    # Seeded negative: without the key, Qwen4 compacts at 73,728 and a paid session at 98,304.
    config = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    aux = config.index("\nauxiliary:\n")
    key = f"    context_length: {_CEILING}\n"
    at = config.index(key, aux)
    bad_file = tmp_path / "config-without-the-ceiling.yaml"
    bad_file.write_text(config[:at] + config[at + len(key) :], encoding="utf-8")
    bad = run(bad_file)
    assert bad.returncode == 1
    assert "qwen4: window=98304 threshold=73,728" in bad.stdout
    assert "claude-sonnet-5: window=200000 threshold=98,304" in bad.stdout
    assert "claude-haiku-5-5: window=1000000 threshold=98,304" in bad.stdout


# ---------------------------------------------------------------- AC-2: the three SOUL rules


def test_the_soul_file_holds_the_three_rules_one_per_line() -> None:
    lines = [ln for ln in _SOUL.splitlines() if ln.startswith("- ")]
    masked = [ln for ln in lines if "`***`" in ln]
    links = [ln for ln in lines if "link of each source" in ln]
    ask = [ln for ln in lines if "invites questions" in ln]
    assert len(masked) == len(links) == len(ask) == 1
    assert masked[0].startswith("- Do not copy `***` from a read-back into a file.")
    assert "Write the file from your own content." in masked[0]
    assert links[0].startswith("- Put the link of each source next to the claim that it supports.")
    assert ask[0].startswith("- When the request invites questions")
    assert "ask them before you build" in ask[0]


def test_the_ask_first_rule_comes_before_the_ask_only_when_stuck_rule() -> None:
    assert _SOUL.index("invites questions") < _SOUL.index(
        "Ask a question only when you cannot go on"
    )


# ---------------------------------------------------------------- AC-3: the deploy steps


def test_the_readme_deploy_steps_keep_the_owners_saves() -> None:
    section = _section("## Compaction window and SOUL rules (FRE-1861)")
    for needle in (
        "HERMES_CONFIG_RESEED=1",
        "config.yaml.before-reseed",
        "2026-12-16 at 06:45 UTC",
        "The live `config.yaml` is not the file in git",
        "Put the owner's saves back",
        "65,536 threshold (context=98,304",
    ):
        assert needle in section, needle
    reseed = section.index("run --rm -e HERMES_CONFIG_RESEED=1 hermes-config")
    assert section.index("list the owner's saves") < reseed
    assert reseed < section.index("Put the owner's saves back")
    assert section.index("Put the owner's saves back") < section.index("up -d --force-recreate")


def _keypath_diff() -> object:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "config_keypath_diff", _HERMES / "config-keypath-diff.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_keypath_diff_reports_changed_added_and_removed_paths_and_hides_secrets() -> None:
    diff = _keypath_diff().diff  # type: ignore[attr-defined]
    first = {"a": {"b": 1, "c": [1, 2]}, "gone": "x", "same": {"k": True}}
    second = {"a": {"b": 2, "c": [1, 2]}, "new": {"api_key": "secret-value"}, "same": {"k": True}}
    assert diff(first, second) == [
        "~ a.b: 1 -> 2",
        "- gone: 'x'",
        "+ new.api_key: <hidden>",
    ]
    assert diff(first, first) == []


def test_the_readme_check_table_reads_the_compaction_line_not_the_init_line() -> None:
    section = _section("## Compaction window and SOUL rules (FRE-1861)")
    assert "Pre-API compression: ~N request tokens >= 65,536 threshold" in section
    assert "threshold=73728` is written before the cap takes effect" in section
    assert "config-keypath-diff.py" in section


# ---------------------------------------------------------------- FRE-1871: the sandbox idle lifetime


def test_the_sandbox_outlives_an_idle_hour_so_the_tmpfs_workspace_keeps_the_build() -> None:
    """FRE-1871: the 300 s default reaped the sandbox mid-turn and emptied the tmpfs /workspace."""
    terminal = _d(_config()["terminal"])
    lifetime = terminal["lifetime_seconds"]
    assert isinstance(lifetime, int)
    assert lifetime >= 3600
