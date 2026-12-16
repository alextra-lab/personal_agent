# ruff: noqa: D103
"""Guards for the Hermes sandbox image with numpy, pandas, matplotlib and Pillow (FRE-1843).

Static, except the install-script cases, which run the real script text against fake `docker`, `podman` and
`df` commands. The image itself is built and measured by hand (docker/hermes/README.md, "Sandbox image"); a
test that builds it would need the network.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import yaml  # type: ignore[import-untyped]

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_HERMES = _ROOT / "docker" / "hermes"
_SANDBOX = _HERMES / "sandbox"
_PODMAN = _HERMES / "podman"
_PACKAGES = {"numpy", "pandas", "matplotlib", "pillow"}
_DIGEST = "sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
# FRE-1876: the Node.js build of Seshat's own sandbox (docker/sandbox/Dockerfile.python, FRE-1875), from
# https://nodejs.org/dist/v26.15.0/SHASUMS256.txt.
_NODE_VERSION = "26.15.0"
_NODE_SHA256_X64 = "a531f5c08156828506cb0db029ef0ed4c4411482a2961763bcb1408ff2dbc0c0"
_NODE_SHA256_ARM64 = "7fee839b2ac4e5f1ed4cf56c2e484b317e9ca8e06b7829fa10ba465a98251e67"


def _config_image() -> str:
    config = yaml.safe_load((_HERMES / "config.yaml").read_text(encoding="utf-8"))
    image = config["terminal"]["docker_image"]
    assert isinstance(image, str)
    return image


def _inputs_hash(sandbox: Path = _SANDBOX) -> str:
    """First 12 hex digits of the SHA-256 of Dockerfile.sandbox and requirements-sandbox.txt, in that order."""
    data = (sandbox / "Dockerfile.sandbox").read_bytes() + (
        sandbox / "requirements-sandbox.txt"
    ).read_bytes()
    return hashlib.sha256(data).hexdigest()[:12]


def _inputs_sha(sandbox: Path = _SANDBOX) -> str:
    """The full SHA-256 that the build writes into the image label."""
    data = (sandbox / "Dockerfile.sandbox").read_bytes() + (
        sandbox / "requirements-sandbox.txt"
    ).read_bytes()
    return hashlib.sha256(data).hexdigest()


def _bad_requirements(text: str) -> list[str]:
    """Names of requirement entries that are not an exact version with at least one sha256 hash."""
    bad: list[str] = []
    entries = re.split(
        r"\n(?=[A-Za-z0-9_.\-\[\]]+\s*[=<>!~])",
        "\n" + "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#")),
    )
    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue
        head = entry.split("\\")[0].strip()
        name = re.split(r"[=<>!~ ]", head)[0]
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+==[A-Za-z0-9_.+!\-]+", head) or not re.search(
            r"--hash=sha256:[0-9a-f]{64}", entry
        ):
            bad.append(name)
    return bad


def _pinned(text: str) -> dict[str, str]:
    return {
        m.group(1).lower(): m.group(2)
        for m in re.finditer(r"^([A-Za-z0-9_.\-]+)==(\S+) \\$", text, re.M)
    }


# ----------------------------------------------------------------------------- the image inputs


def test_the_config_tag_ends_with_the_hash_of_the_two_build_inputs() -> None:
    image = _config_image()
    want = _inputs_hash()
    assert image.endswith(f"-{want}"), (
        f"terminal.docker_image must end with -{want} (the hash of sandbox/Dockerfile.sandbox and "
        f"sandbox/requirements-sandbox.txt); it is {image}"
    )
    assert image.startswith("localhost/seshat-hermes-sandbox:")


def test_the_requirements_pin_the_whole_closure_with_hashes() -> None:
    text = (_SANDBOX / "requirements-sandbox.txt").read_text(encoding="utf-8")
    assert _bad_requirements(text) == []
    pinned = _pinned(text)
    wanted = {
        line.strip().lower()
        for line in (_SANDBOX / "requirements-sandbox.in").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert wanted == _PACKAGES
    assert _PACKAGES <= set(pinned), "every package that the ticket names is pinned"
    # The closure that matplotlib and pandas need is in the file: pip runs with --no-deps.
    assert {"contourpy", "cycler", "fonttools", "kiwisolver", "packaging", "pyparsing"} <= set(
        pinned
    )
    assert {"python-dateutil", "tzdata"} <= set(pinned)


def test_seeded_negative_the_requirement_check_flags_a_range_and_a_missing_hash() -> None:
    good = f"numpy==2.5.5 \\\n    --hash=sha256:{'a' * 64}\npandas==3.1.2 \\\n    --hash=sha256:{'b' * 64}\n"
    assert _bad_requirements(good) == []
    assert _bad_requirements(good + "pillow>=13\n") == ["pillow"]
    assert _bad_requirements(good + "kiwisolver==1.5.1\n") == ["kiwisolver"]
    assert _bad_requirements("numpy==2.5.5 \\\n    --hash=sha256:short\n") == ["numpy"]


def test_the_dockerfile_installs_only_hash_pinned_binary_wheels_on_the_pinned_base() -> None:
    text = (_SANDBOX / "Dockerfile.sandbox").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert re.search(rf"^FROM python:3\.13-slim-trixie@{_DIGEST}$", code, re.M)
    installs = re.findall(r"pip install(?:[^\n\\]|\\\n)*", code)
    assert len(installs) == 1
    for flag in (
        "--require-hashes",
        "--no-deps",
        "--only-binary=:all:",
        "-r /tmp/requirements-sandbox.txt",
    ):
        assert flag in installs[0], flag
    assert "pip check" in code, "the build fails on a missing or conflicting dependency"
    assert not re.search(r"apk |curl|wget|git clone|--index-url|--extra-index-url", code)
    # FRE-1876: apt-get is allowed for the one library that the node binary needs, and for nothing else.
    apt_installs = re.findall(r"apt-get install[^\n]*", code)
    assert [re.sub(r"\s+\\$", "", line) for line in apt_installs] == [
        "apt-get install -y --no-install-recommends libatomic1"
    ]
    assert "USER " not in code and "ENTRYPOINT" not in code, (
        "Hermes starts it with `sleep infinity` as root"
    )


def _node_args(text: str) -> dict[str, str]:
    return dict(re.findall(r"^ARG (NODE_[A-Z0-9_]+)=(\S+)$", text, re.M))


def test_the_dockerfile_pins_the_node_version_and_both_checksums() -> None:
    text = (_SANDBOX / "Dockerfile.sandbox").read_text(encoding="utf-8")
    assert _node_args(text) == {
        "NODE_VERSION": _NODE_VERSION,
        "NODE_SHA256_X64": _NODE_SHA256_X64,
        "NODE_SHA256_ARM64": _NODE_SHA256_ARM64,
    }
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    # The checksum is checked before the file is unpacked, and only the node binary is kept, owned by root.
    assert code.index("sha256sum -c -") < code.index("tar -xzf")
    assert "--no-same-owner" in code
    assert re.search(r"/bin/node\"; \\\n\s+rm -f", code), "only bin/node comes out of the tarball"
    assert "npm" not in code and "corepack" not in code
    assert "node --version" in code, "the build fails when the binary does not start"


def test_the_hermes_node_build_equals_the_one_of_seshats_sandbox() -> None:
    """A web-page test must run the same engine in both agents (the Hermes and Seshat comparison)."""
    hermes = _node_args((_SANDBOX / "Dockerfile.sandbox").read_text(encoding="utf-8"))
    seshat = _node_args(
        (_ROOT / "docker" / "sandbox" / "Dockerfile.python").read_text(encoding="utf-8")
    )
    assert hermes == seshat


def test_seeded_negative_a_changed_checksum_or_version_is_caught() -> None:
    text = (_SANDBOX / "Dockerfile.sandbox").read_text(encoding="utf-8")
    good = _node_args(text)
    assert good["NODE_SHA256_X64"] == _NODE_SHA256_X64
    assert (
        _node_args(text.replace(_NODE_SHA256_X64, "0" * 64))["NODE_SHA256_X64"] != _NODE_SHA256_X64
    )
    assert _node_args(text.replace(_NODE_VERSION, "26.15.1"))["NODE_VERSION"] != _NODE_VERSION


def test_the_inventory_lists_the_node_build_in_both_dockerfiles() -> None:
    inventory = yaml.safe_load(
        (_ROOT / "config" / "third_party_inventory.yaml").read_text(encoding="utf-8")
    )
    entry = {c["id"]: c for c in inventory["components"]}["sandbox-nodejs"]
    assert entry["reference"] == f"NODE_VERSION={_NODE_VERSION}"
    assert entry["version"] == _NODE_VERSION
    assert "docker/hermes/sandbox/Dockerfile.sandbox" in entry["pinned_in"]
    assert "docker/sandbox/Dockerfile.python" in entry["pinned_in"]


def test_the_config_names_node_in_the_comment_above_the_image_and_keeps_the_network_off() -> None:
    config = yaml.safe_load((_HERMES / "config.yaml").read_text(encoding="utf-8"))
    assert config["terminal"]["docker_network"] is False
    text = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    assert f"Node.js {_NODE_VERSION}" in text


def test_the_soul_file_says_that_the_sandbox_holds_python_and_node() -> None:
    soul = (_HERMES / "SOUL.md").read_text(encoding="utf-8")
    assert "Python and Node.js" in soul
    assert "`node`" in soul


def test_matplotlib_uses_agg_and_a_cache_directory_on_the_tmp_tmpfs() -> None:
    """The root is read-only: a cache directory in the image is refused, so it must be on a tmpfs that Hermes mounts."""
    code = (_SANDBOX / "Dockerfile.sandbox").read_text(encoding="utf-8")
    assert re.search(r"MPLBACKEND=Agg", code)
    assert re.search(r"MPLCONFIGDIR=/tmp/matplotlib", code)
    config = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    assert '"--read-only"' in config, "the premise of the paragraph above"
    # Hermes mounts /tmp itself (terminal_backends/docker.py _BASE_SECURITY_ARGS); config.yaml records it.
    assert "/tmp 512 MB" in config


def test_the_inventory_lists_the_base_and_each_package_at_its_pinned_version() -> None:
    inventory = yaml.safe_load(
        (_ROOT / "config" / "third_party_inventory.yaml").read_text(encoding="utf-8")
    )
    by_id = {c["id"]: c for c in inventory["components"]}
    base = by_id["hermes-sandbox-python"]
    assert _DIGEST.removeprefix("sha256:") in base["reference"]
    assert "docker/hermes/sandbox/Dockerfile.sandbox" in base["pinned_in"]
    pinned = _pinned((_SANDBOX / "requirements-sandbox.txt").read_text(encoding="utf-8"))
    for name in sorted(_PACKAGES):
        entry = by_id[f"hermes-sandbox-{name}"]
        assert entry["reference"] == f"{name}=={pinned[name]}", name
        assert entry["version"].startswith(pinned[name]), name
        assert "docker/hermes/sandbox/requirements-sandbox.txt" in entry["pinned_in"], name
        assert entry["upstream"] == {"pypi": name}, name


def test_the_readme_names_the_new_image_variables_and_the_chart_paths() -> None:
    readme = (_HERMES / "README.md").read_text(encoding="utf-8")
    for needle in ("MPLBACKEND", "MPLCONFIGDIR", "## Sandbox image", "FRE-1843"):
        assert needle in readme, needle


# ----------------------------------------------------------------------------- install-podman.sh


_FAKE_DOCKER = """#!/bin/bash
echo "docker $*" >> "$FAKE_LOG"
case "$1 $2" in
  "image inspect")
    case "$*" in *Labels*) echo "${FAKE_LABEL-}"; exit 0 ;; esac
    if [ -f "$FAKE_DIR/has" ] || [ "${FAKE_DOCKER_HAS-0}" = 1 ]; then
      case "$*" in *Size*) echo "${FAKE_SIZE-500000000}" ;; esac
      exit 0
    fi
    exit 1 ;;
  "image ls") for i in ${FAKE_IMAGES-}; do echo "$i"; done; exit 0 ;;
esac
case "$1" in
  build|tag) touch "$FAKE_DIR/has" ;;
  save) echo "tar-bytes" ;;
esac
exit 0
"""
_FAKE_PODMAN = """#!/bin/bash
shift 3
echo "podman $*" >> "$FAKE_LOG"
case "$1 $2" in
  "image exists") [ "${FAKE_PODMAN_HAS-0}" = 1 ]; exit $? ;;
  "load ") cat > /dev/null ;;
esac
[ "$1" = load ] && cat > /dev/null
exit 0
"""
_FAKE_DF = '#!/bin/bash\necho Avail\necho "${FAKE_AVAIL-3800000000}"\n'


def _image_fragment() -> str:
    text = (_PODMAN / "install-podman.sh").read_text(encoding="utf-8")
    start = text.index("# Refuse a Docker image that does not carry the label")
    end = text.index("# Hermes reuses a sandbox by label")
    return text[start:end]


def _run_image_step(
    tmp_path: Path, image_src: str = "", **extra: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("docker", _FAKE_DOCKER), ("podman", _FAKE_PODMAN), ("df", _FAKE_DF)):
        (bin_dir / name).write_text(body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    script = tmp_path / "fragment.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"DRY=0\nSKIP_IMAGE=0\nIMAGE={_config_image()}\nIMAGE_SRC={image_src!r}\n"
        f"SANDBOX_DIR={_SANDBOX}\nDATA={tmp_path}\nPM=(podman --remote --url unix://x)\n"
        f"SANDBOX_SHA={_inputs_sha()}\nSANDBOX_LABEL=org.seshat.hermes-sandbox.inputs-sha256\n"
        + _image_fragment(),
        encoding="utf-8",
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": "/nonexistent",
        "FAKE_LOG": str(tmp_path / "calls.log"),
        "FAKE_DIR": str(tmp_path),
        "SANDBOX_BUILD_MIN_KB": "0",
        "FAKE_LABEL": _inputs_sha(),
        **extra,
    }
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, check=False, env=env
    )


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_a_missing_image_is_built_from_the_sandbox_directory_then_loaded(tmp_path: Path) -> None:
    result = _run_image_step(tmp_path)
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    image = _config_image()
    build = (
        f"docker build --build-arg SANDBOX_INPUTS_SHA256={_inputs_sha()} "
        f"-t {image} -f {_SANDBOX}/Dockerfile.sandbox {_SANDBOX}"
    )
    assert build in calls
    # `docker save` and `podman load` are the two ends of one pipe: they start together, so only the build is ordered.
    assert calls.index(build) < min(calls.index(f"docker save {image}"), calls.index("podman load"))


def test_an_image_that_docker_has_is_loaded_without_a_build(tmp_path: Path) -> None:
    result = _run_image_step(tmp_path, FAKE_DOCKER_HAS="1")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert not [c for c in calls if c.startswith("docker build")]
    assert f"docker save {_config_image()}" in calls and "podman load" in calls


def test_an_image_that_podman_has_is_left_alone(tmp_path: Path) -> None:
    result = _run_image_step(tmp_path, FAKE_PODMAN_HAS="1")
    assert result.returncode == 0, result.stderr
    assert not [c for c in _calls(tmp_path) if c.startswith(("docker", "podman load"))]


def test_image_source_tags_an_existing_image_instead_of_building(tmp_path: Path) -> None:
    result = _run_image_step(tmp_path, image_src="abc123def456")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert f"docker tag abc123def456 {_config_image()}" in calls
    assert not [c for c in calls if c.startswith("docker build")]


def test_no_build_runs_when_memory_is_low(tmp_path: Path) -> None:
    result = _run_image_step(tmp_path, SANDBOX_BUILD_MIN_KB="999999999999")
    assert result.returncode == 1
    assert "not building" in result.stderr
    assert not [c for c in _calls(tmp_path) if c.startswith(("docker build", "docker save"))]


def test_the_image_is_not_loaded_when_the_store_is_too_small(tmp_path: Path) -> None:
    # 500 MB image: it needs 750 MB. 700 MB free is not enough; the control below has room.
    refused = _run_image_step(tmp_path, FAKE_DOCKER_HAS="1", FAKE_AVAIL="700000000")
    assert refused.returncode == 1
    assert "not loading it" in refused.stderr
    assert not [c for c in _calls(tmp_path) if c.startswith(("docker save", "podman load"))]
    ok = _run_image_step(tmp_path, FAKE_DOCKER_HAS="1", FAKE_AVAIL="800000000")
    assert ok.returncode == 0, ok.stderr


def test_the_free_space_check_refuses_a_value_that_is_not_a_number(tmp_path: Path) -> None:
    # An empty or text value used to make `[ -lt ]` fail inside `if`, which set -e ignores: the load ran.
    bad_cases = ({"FAKE_AVAIL": ""}, {"FAKE_AVAIL": "abc"}, {"FAKE_SIZE": ""}, {"FAKE_SIZE": "n/a"})
    for index, bad in enumerate(bad_cases):
        work = tmp_path / f"bad{index}"
        work.mkdir()
        result = _run_image_step(work, FAKE_DOCKER_HAS="1", **bad)
        assert result.returncode == 1, (bad, result.stderr)
        assert "cannot read the size" in result.stderr
        assert not [c for c in _calls(work) if c.startswith(("docker save", "podman load"))]
    # Control: numbers pass.
    (tmp_path / "ok").mkdir()
    assert _run_image_step(tmp_path / "ok", FAKE_DOCKER_HAS="1").returncode == 0


def test_a_docker_image_without_the_matching_label_is_refused(tmp_path: Path) -> None:
    # An image under the tag with no label, or with the hash of other inputs, is not loaded.
    for name, label in (("none", ""), ("other", "0" * 64)):
        work = tmp_path / name
        work.mkdir()
        result = _run_image_step(work, FAKE_DOCKER_HAS="1", FAKE_LABEL=label)
        assert result.returncode == 1, result.stderr
        assert "does not carry the label" in result.stderr
        assert not [c for c in _calls(work) if c.startswith(("docker save", "podman load"))]
    # --image-source: an image that was tagged by hand is refused before docker tag runs.
    src = tmp_path / "src"
    src.mkdir()
    result = _run_image_step(src, image_src="abc123def456", FAKE_LABEL="")
    assert result.returncode == 1
    assert not [c for c in _calls(src) if c.startswith(("docker tag", "docker save"))]
    # Control: the same image source with the right label is tagged and loaded.
    good = tmp_path / "good"
    good.mkdir()
    assert _run_image_step(good, image_src="abc123def456").returncode == 0
    assert "docker save " + _config_image() in _calls(good)


def test_the_dockerfile_writes_the_label_from_a_build_argument() -> None:
    text = (_SANDBOX / "Dockerfile.sandbox").read_text(encoding="utf-8")
    assert re.search(r"^ARG SANDBOX_INPUTS_SHA256=\s*$", text, re.M)
    assert 'LABEL org.seshat.hermes-sandbox.inputs-sha256="${SANDBOX_INPUTS_SHA256}"' in text


def test_after_a_load_the_other_tags_leave_dockers_store_but_never_the_loaded_one(
    tmp_path: Path,
) -> None:
    image = _config_image()
    repo = image.rsplit(":", 1)[0]
    old = f"{repo}:python-3.13-slim-trixie-168d3a5d10f2"
    older = f"{repo}:python-3.13-sci-aaaaaaaaaaaa"
    result = _run_image_step(
        tmp_path,
        FAKE_DOCKER_HAS="1",
        FAKE_IMAGES=f"{old} {image} {older} localhost/other:tag python:3.13",
    )
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    removed = [c for c in calls if c.startswith("docker image rm")]
    assert sorted(removed) == sorted([f"docker image rm {old}", f"docker image rm {older}"])
    # The cleanup comes after the load, and only the sandbox repository is touched.
    assert calls.index("podman load") < calls.index(f"docker image rm {old}")
    # A refused load removes nothing.
    refused = tmp_path / "refused"
    refused.mkdir()
    _run_image_step(refused, FAKE_DOCKER_HAS="1", FAKE_AVAIL="1", FAKE_IMAGES=old)
    assert not [c for c in _calls(refused) if c.startswith("docker image rm")]


def _tree_with_tag(tmp_path: Path, tag: str) -> Path:
    """A copy of the install script, config and sandbox inputs, with `tag` in the config."""
    hermes = tmp_path / "hermes"
    (hermes / "podman").mkdir(parents=True)
    shutil.copy(_PODMAN / "install-podman.sh", hermes / "podman" / "install-podman.sh")
    shutil.copytree(_SANDBOX, hermes / "sandbox")
    text = (_HERMES / "config.yaml").read_text(encoding="utf-8")
    (hermes / "config.yaml").write_text(text.replace(_config_image(), tag), encoding="utf-8")
    return hermes / "podman" / "install-podman.sh"


def _dry_run(script: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "bash",
            str(script),
            "--dry-run",
            "--repo-root",
            str(tmp_path),
            "--admin-home",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ["PATH"], "HOME": "/nonexistent"},
    )


def test_the_install_refuses_a_tag_that_does_not_match_the_build_inputs(tmp_path: Path) -> None:
    good = _tree_with_tag(tmp_path / "good", _config_image())
    assert _dry_run(good, tmp_path / "good").returncode == 0
    # The old tag of the plain Python image (the hash of the digest, not of the inputs) is refused.
    stale = _tree_with_tag(
        tmp_path / "stale", "localhost/seshat-hermes-sandbox:python-3.13-slim-trixie-168d3a5d10f2"
    )
    result = _dry_run(stale, tmp_path / "stale")
    assert result.returncode == 1
    assert f"must end with -{_inputs_hash()}" in result.stderr
    # A changed input needs a new tag.
    edited = _tree_with_tag(tmp_path / "edited", _config_image())
    requirements = edited.parent.parent / "sandbox" / "requirements-sandbox.txt"
    requirements.write_text(
        requirements.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8"
    )
    assert _dry_run(edited, tmp_path / "edited").returncode == 1


def test_the_dry_run_shows_the_build_and_the_load() -> None:
    result = subprocess.run(
        [
            "bash",
            str(_PODMAN / "install-podman.sh"),
            "--dry-run",
            "--repo-root",
            "/nonexistent",
            "--admin-home",
            "/nonexistent",
        ],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ["PATH"], "HOME": "/nonexistent"},
    )
    assert result.returncode == 0, result.stderr
    build = f"docker build --build-arg SANDBOX_INPUTS_SHA256={_inputs_sha()} -t " + _config_image()
    assert build in result.stdout
    assert f"org.seshat.hermes-sandbox.inputs-sha256={_inputs_sha()}" in result.stdout
    assert "remove the other localhost/seshat-hermes-sandbox:* tags" in result.stdout
    assert "docker save " + _config_image() in result.stdout


def test_check_bump_checks_the_chart_facts_that_the_image_relies_on() -> None:
    bump = (_HERMES / "check-bump.py").read_text(encoding="utf-8")
    for needle in (
        "# 11. Charts from the sandbox",
        "_REMOTE_TERMINAL_BACKENDS",
        "_validated_delivery_path",
        "_translate_docker_container_media_path",
        "PLATFORM_HINTS",
        "PREVIEW_POLICY",
        "control: a closed policy and a same-origin policy fail the script test",
    ):
        assert needle in bump, needle
