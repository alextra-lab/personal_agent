# ruff: noqa: D103
"""Tests for the rollback-image limit (FRE-1987).

A fake `docker` keeps the image list in a file. It records every call. No test touches the real
daemon. The script may call `docker rmi <name>:<tag>` and nothing else that removes.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_SCRIPT = _ROOT / "scripts" / "docker-rollback-prune.sh"
_MAKEFILE = _ROOT / "Makefile"

_FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/docker.log"
case "$1 $2" in
  "image ls") cat "$FAKE_DIR/images" ;;
  "ps -a")
    ref="${@: -1}"; ref="${ref#ancestor=}"
    grep -qxF "$ref" "$FAKE_DIR/in_use" && echo "abc123"
    exit 0 ;;
  "rmi "*|"rmi"*)
    [ "$1" = rmi ] || exit 1
    grep -vxF "$2" "$FAKE_DIR/images" > "$FAKE_DIR/images.new"; mv "$FAKE_DIR/images.new" "$FAKE_DIR/images" ;;
  *) echo "unexpected: $*" >&2; exit 9 ;;
esac
"""


def _rig(tmp_path: Path, images: list[str], in_use: list[str] | None = None) -> Path:
    (tmp_path / "bin").mkdir()
    docker = tmp_path / "bin" / "docker"
    docker.write_text(_FAKE_DOCKER)
    docker.chmod(0o755)
    (tmp_path / "images").write_text("\n".join(images) + "\n")
    (tmp_path / "in_use").write_text("\n".join(in_use or []) + "\n")
    return tmp_path


def _run(rig: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{rig / 'bin'}:{os.environ['PATH']}",
        "FAKE_DIR": str(rig),
    }
    return subprocess.run(
        ["bash", str(_SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _images(rig: Path) -> set[str]:
    return {ln for ln in (rig / "images").read_text().splitlines() if ln}


_GATEWAY = [
    f"seshat-gateway:rollback-{t}"
    for t in ("20261222a", "20261223b", "20261224a", "20261224h", "20261224c")
]
_PWA = [f"seshat-pwa:rollback-{t}" for t in ("20261220a", "20261224b", "20261221z")]
_OTHER = [
    "seshat-gateway:latest",
    "seshat-gateway:0.9",
    "seshat-sandbox-python:0.3",
    "seshat-gateway:rollback-pre-fre1500",  # a name that is not date form: never touched
    "<none>:<none>",
]


def test_script_is_executable_in_git() -> None:
    assert _SCRIPT.stat().st_mode & stat.S_IXUSR
    out = subprocess.run(
        ["git", "ls-files", "-s", str(_SCRIPT)],
        capture_output=True,
        text=True,
        cwd=_ROOT,
        check=False,
    ).stdout
    if out:
        assert out.startswith("100755"), out


def test_two_newest_stay_for_each_name_by_tag_name(tmp_path: Path) -> None:
    rig = _rig(tmp_path, _GATEWAY + _PWA + _OTHER)
    result = _run(rig)
    assert result.returncode == 0, result.stderr
    kept = {i for i in _images(rig) if ":rollback-2" in i}
    # Order of the tag name: ...224a < ...224c < ...224h. The newest two of the gateway are c and h.
    assert kept == {
        "seshat-gateway:rollback-20261224c",
        "seshat-gateway:rollback-20261224h",
        "seshat-pwa:rollback-20261224b",
        "seshat-pwa:rollback-20261221z",
    }


def test_a_tag_without_rollback_and_a_non_date_rollback_tag_are_never_touched(
    tmp_path: Path,
) -> None:
    rig = _rig(tmp_path, _GATEWAY + _OTHER)
    _run(rig)
    assert set(_OTHER) <= _images(rig)
    rmi = [ln for ln in (rig / "docker.log").read_text().splitlines() if ln.startswith("rmi")]
    assert all("rollback-2" in ln for ln in rmi)


def test_an_image_in_use_stays_and_does_not_count_as_removed(tmp_path: Path) -> None:
    in_use = "seshat-gateway:rollback-20261222a"
    rig = _rig(tmp_path, _GATEWAY, in_use=[in_use])
    result = _run(rig)
    assert in_use in _images(rig)
    assert f"keep {in_use}" in result.stdout
    assert "seshat-gateway:rollback-20261223b" not in _images(rig)


def test_when_docker_cannot_say_who_uses_an_image_it_stays(tmp_path: Path) -> None:
    rig = _rig(tmp_path, _GATEWAY)
    docker = rig / "bin" / "docker"
    docker.write_text(docker.read_text().replace('"ps -a")', '"ps -a") exit 1 ;;\n  "zz")'))
    result = _run(rig)
    assert _images(rig) == set(_GATEWAY)
    assert "rmi" not in (rig / "docker.log").read_text()
    assert result.returncode != 0


def test_dry_run_prints_what_it_would_remove_and_removes_nothing(tmp_path: Path) -> None:
    rig = _rig(tmp_path, _GATEWAY)
    result = _run(rig, "--dry-run")
    assert result.returncode == 0
    assert _images(rig) == set(_GATEWAY)
    assert "would remove seshat-gateway:rollback-20261222a" in result.stdout
    assert "would remove seshat-gateway:rollback-20261223b" in result.stdout
    assert "would remove seshat-gateway:rollback-20261224a" in result.stdout
    assert "rollback-20261224h" not in result.stdout
    assert "rmi" not in (rig / "docker.log").read_text()


def test_after_three_deploys_two_rollback_images_of_each_service_exist(tmp_path: Path) -> None:
    images = ["seshat-gateway:rollback-20261224a", "seshat-pwa:rollback-20261224a"]
    rig = _rig(tmp_path, images)
    for letter in ("b", "c", "d"):  # three deploys; each tags a rollback image by hand, then prunes
        with (rig / "images").open("a") as f:
            f.write(
                f"seshat-gateway:rollback-20261224{letter}\nseshat-pwa:rollback-20261224{letter}\n"
            )
        assert _run(rig).returncode == 0
    assert _images(rig) == {
        "seshat-gateway:rollback-20261224c",
        "seshat-gateway:rollback-20261224d",
        "seshat-pwa:rollback-20261224c",
        "seshat-pwa:rollback-20261224d",
    }


def test_a_failed_remove_goes_on_and_exits_nonzero(tmp_path: Path) -> None:
    rig = _rig(tmp_path, _GATEWAY)
    docker = rig / "bin" / "docker"
    docker.write_text(docker.read_text().replace('[ "$1" = rmi ] || exit 1', "exit 1"))
    result = _run(rig)
    assert result.returncode != 0
    assert result.stdout.count("could not remove") == 3


def test_only_rmi_of_a_name_and_tag_removes_anything() -> None:
    text = _SCRIPT.read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    for forbidden in (" prune", "volume", "rmi -f", "--force", "system", "rm -", "docker rm "):
        assert forbidden not in code, forbidden
    assert re.findall(r"docker rmi [^\n]*", code) == ['docker rmi "$ref" > /dev/null; then']


@pytest.mark.parametrize("target", ["rebuild", "rebuild-pwa"])
def test_the_deploy_targets_call_it_last_and_ignore_its_failure(target: str) -> None:
    lines = _MAKEFILE.read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(f"{target}:"))
    recipe = []
    for ln in lines[start + 1 :]:
        if not ln.startswith("\t"):
            break
        recipe.append(ln.strip())
    assert recipe[-1].startswith("@bash scripts/docker-rollback-prune.sh")
    assert "||" in recipe[-1]  # a failed prune never fails the deploy
    assert sum("docker-rollback-prune" in r for r in recipe) == 1
