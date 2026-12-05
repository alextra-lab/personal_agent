# ruff: noqa: D103
"""FRE-1809 AC-1 and AC-3: the inventory lists every third-party component, and no image floats.

AC-1: a compose file, a Dockerfile or a workflow that names an image or a version argument that
``config/third_party_inventory.yaml`` does not list fails this test.
AC-3: no third-party image uses ``latest`` or a tag without a version, and each has a digest.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]
from scripts.third_party_inventory import (
    INVENTORY_PATH,
    REPO_ROOT,
    check_inventory,
    discover_files,
    image_problems,
    load_inventory,
    scan_files,
    scan_repo,
)

DIGEST = "sha256:" + "a" * 64

# First-party images that the repository builds itself and tags `latest`. The eval compose files
# use them. They are not third-party, and a new one needs a review, so each is named here.
FIRST_PARTY_LATEST_ALLOWLIST = {
    ("docker-compose.eval.yml", "seshat-gateway:latest"),
    (
        "scripts/eval/fre1615/docker-compose.fre1615.yml",
        "${FRE1615_TREATMENT_IMAGE:-seshat-gateway:latest}",
    ),
}


# ── The real repository ────────────────────────────────────────────────────────


def test_inventory_lists_every_component_in_the_repo() -> None:
    problems = check_inventory(scan_repo(), load_inventory())
    assert problems == []


def test_scanner_finds_the_files_by_pattern_not_by_a_fixed_list() -> None:
    names = {p.relative_to(REPO_ROOT).as_posix() for p in discover_files()}
    assert "docker-compose.yml" in names
    assert "docker/dev-agent/Dockerfile.browser" in names
    assert ".github/workflows/ci.yml" in names


def test_scanner_finds_the_version_argument_and_the_floating_pieces() -> None:
    found = {(f.kind, f.reference) for f in scan_repo().found}
    assert ("dockerfile_arg", "OPENCODE_VERSION=2.2.5") in found
    assert any(kind == "image" and ref.startswith("caddy:") for kind, ref in found)
    assert any(
        kind == "github_action" and ref.startswith("actions/checkout@") for kind, ref in found
    )


def test_no_third_party_image_floats() -> None:
    bad = [
        f"{item.file}: {item.reference}: {', '.join(image_problems(item.reference))}"
        for item in scan_repo().found
        if item.kind == "image" and image_problems(item.reference)
    ]
    assert bad == []


def test_every_github_action_is_pinned_to_a_commit_sha() -> None:
    bad = [
        f"{item.file}: {item.reference}"
        for item in scan_repo().found
        if item.kind == "github_action"
        and not (
            len(item.reference.partition("@")[2]) == 40
            and set(item.reference.partition("@")[2]) <= set("0123456789abcdef")
        )
    ]
    assert bad == []


def test_first_party_latest_images_are_the_named_ones() -> None:
    latest = {(f, i) for f, i in scan_repo().first_party if ":latest" in i}
    assert latest == FIRST_PARTY_LATEST_ALLOWLIST


def test_inventory_entries_have_the_fields_the_report_needs() -> None:
    for entry in load_inventory():
        ident = entry.get("id")
        assert ident, entry
        for field in ("kind", "reference", "status", "last_checked", "pinned_in"):
            assert field in entry, f"{ident}: missing {field}"
        assert entry["status"] in {"pinned", "range", "unpinned", "not_in_repo", "manifest"}, ident


def test_inventory_ids_are_unique() -> None:
    ids = [e["id"] for e in load_inventory()]
    assert len(ids) == len(set(ids))


def test_toolkit_entry_points_at_the_manifest_and_does_not_copy_it() -> None:
    entries = [e for e in load_inventory() if e["kind"] == "artifact_toolkit"]
    assert len(entries) == 1
    assert entries[0]["reference"] == "config/artifact_lib_manifest.json"
    assert (REPO_ROOT / "config/artifact_lib_manifest.json").is_file()
    assert "assets" not in entries[0]


def test_inventory_has_no_hostname_or_address() -> None:
    text = INVENTORY_PATH.read_text(encoding="utf-8")
    for needle in ("@icloud", "@gmail", ".local"):
        assert needle not in text


# ── Seeded negatives: the check must fail on a file that the inventory does not list ──────────


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _inventory(*entries: Mapping[str, object]) -> list[Mapping[str, object]]:
    return list(entries)


def test_compose_image_missing_from_the_inventory_fails(tmp_path: Path) -> None:
    compose = _write(
        tmp_path,
        "docker-compose.yml",
        f"services:\n  db:\n    image: example/db:1.2.3@{DIGEST}\n",
    )
    problems = check_inventory(scan_files([compose], tmp_path), _inventory(), tmp_path)
    assert any("example/db:1.2.3" in p and "not in the inventory" in p for p in problems)


def test_dockerfile_base_image_and_version_arg_missing_from_the_inventory_fail(
    tmp_path: Path,
) -> None:
    dockerfile = _write(
        tmp_path,
        "docker/x/Dockerfile.tool",
        f"FROM example/base:2.0.0@{DIGEST} AS build\nARG TOOL_VERSION=9.9.9\n"
        f"FROM build AS final\nCOPY --from=example/helper:3.1@{DIGEST} /h /h\n",
    )
    problems = check_inventory(scan_files([dockerfile], tmp_path), _inventory(), tmp_path)
    joined = "\n".join(problems)
    assert "example/base:2.0.0" in joined
    assert "TOOL_VERSION=9.9.9" in joined
    assert "example/helper:3.1" in joined
    assert "'build'" not in joined  # a stage name is not an image


def test_a_listed_component_passes(tmp_path: Path) -> None:
    ref = f"example/db:1.2.3@{DIGEST}"
    compose = _write(tmp_path, "docker-compose.yml", f"services:\n  db:\n    image: {ref}\n")
    entry = {"kind": "image", "reference": ref, "pinned_in": ["docker-compose.yml"]}
    assert check_inventory(scan_files([compose], tmp_path), _inventory(entry), tmp_path) == []


def test_an_entry_whose_file_no_longer_names_it_is_stale(tmp_path: Path) -> None:
    compose = _write(tmp_path, "docker-compose.yml", "services: {}\n")
    entry = {"kind": "image", "reference": "example/db:1", "pinned_in": ["docker-compose.yml"]}
    problems = check_inventory(scan_files([compose], tmp_path), _inventory(entry), tmp_path)
    assert any("stale" in p for p in problems)


def test_first_party_images_are_not_third_party(tmp_path: Path) -> None:
    compose = _write(
        tmp_path,
        "docker-compose.yml",
        "services:\n  gw:\n    build: .\n    image: seshat-gw:latest\n  p:\n    image: seshat-proxy:0.1\n",
    )
    scan = scan_files([compose], tmp_path)
    assert scan.found == ()
    assert len(scan.first_party) == 2


def test_workflow_docker_run_image_and_action_are_found(tmp_path: Path) -> None:
    wf = _write(
        tmp_path,
        ".github/workflows/x.yml",
        "jobs:\n  a:\n    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - run: |\n"
        '          docker run --rm -v "$PWD/c:/c:ro" \\\n'
        "            caddy:2-alpine caddy validate --config /c\n",
    )
    refs = {(f.kind, f.reference) for f in scan_files([wf], tmp_path).found}
    assert ("github_action", "actions/checkout@v4") in refs
    assert ("image", "caddy:2-alpine") in refs


def test_npm_and_pip_installs_are_found(tmp_path: Path) -> None:
    dockerfile = _write(
        tmp_path,
        "Dockerfile",
        "FROM x:1@" + DIGEST + "\n"
        "RUN npm install -g --no-audit tool@^1 && npm cache clean --force\n"
        "RUN pip install --no-cache-dir requests httpx\n",
    )
    refs = {(f.kind, f.reference) for f in scan_files([dockerfile], tmp_path).found}
    assert ("npm_package", "tool@^1") in refs
    assert ("pip_package", "requests") in refs
    assert ("pip_package", "httpx") in refs


# ── The pin rules (AC-3) ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        (f"redis:7.4.12-alpine@{DIGEST}", []),
        (f"docker.elastic.co/beats/filebeat:8.19.0@{DIGEST}", []),
        ("cloudflare/cloudflared:latest", ["no @sha256 digest", "tag is latest"]),
        (f"cloudflare/cloudflared:latest@{DIGEST}", ["tag is latest"]),
        ("caddy:2-alpine", ["no @sha256 digest"]),
        (f"node:lts-alpine@{DIGEST}", ["tag has no version"]),
        (f"redis@{DIGEST}", ["no tag"]),
        ("redis", ["no @sha256 digest", "no tag"]),
    ],
)
def test_image_pin_rules(reference: str, expected: list[str]) -> None:
    assert image_problems(reference) == expected


def test_the_inventory_file_parses_as_yaml_with_a_schema_key() -> None:
    doc = yaml.safe_load(INVENTORY_PATH.read_text(encoding="utf-8"))
    assert doc["schema"] == 1
    assert doc["last_reviewed"]


# ── Dependabot covers each directory with a Dockerfile (FRE-1809 Stage B) ──────


def test_dependabot_has_a_docker_entry_for_each_dockerfile_directory() -> None:
    doc = yaml.safe_load((REPO_ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    entries = {(u["package-ecosystem"], u["directory"]) for u in doc["updates"]}
    directories = {
        "/" + p.parent.relative_to(REPO_ROOT).as_posix() if p.parent != REPO_ROOT else "/"
        for p in discover_files()
        if p.name.startswith("Dockerfile")
    }
    for directory in directories:
        assert ("docker", directory) in entries, directory
    assert ("docker-compose", "/") in entries
    assert ("github-actions", "/") in entries


def test_tests_start_caddy_from_the_pinned_compose_image() -> None:
    from tests._helpers.images import caddy_image

    image = caddy_image()
    assert image_problems(image) == []
    fixture = (
        REPO_ROOT / "tests/scripts/fixtures/fre1243_harness/docker-compose.harness.yml"
    ).read_text(encoding="utf-8")
    assert f"image: {image}" in fixture


def test_no_workflow_installs_a_floating_uv() -> None:
    for path in (REPO_ROOT / ".github/workflows").glob("*.yml"):
        text = path.read_text(encoding="utf-8")
        assert 'version: "latest"' not in text, path.name
        if "astral-sh/setup-uv@" in text:
            assert 'version: "0.13.12"' in text, path.name


def test_dependabot_watches_every_npm_lock_file() -> None:
    doc = yaml.safe_load((REPO_ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    entries = {(u["package-ecosystem"], u["directory"]) for u in doc["updates"]}
    tracked = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "*package-lock.json"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert tracked
    for lock in tracked:
        parent = lock.rpartition("/")[0]
        assert ("npm", "/" + parent if parent else "/") in entries, lock


# ── Review fixes (FRE-1809, /code-review high) ─────────────────────────────────


def _dockerfile_refs(tmp_path: Path, body: str) -> set[tuple[str, str]]:
    dockerfile = _write(tmp_path, "Dockerfile", f"FROM x:1@{DIGEST}\n{body}")
    return {(f.kind, f.reference) for f in scan_files([dockerfile], tmp_path).found}


def test_a_comment_inside_a_backslash_continuation_is_dropped(tmp_path: Path) -> None:
    refs = _dockerfile_refs(
        tmp_path, "RUN apt-get update && \\\n# mermaid\n    npm install -g foo@1\n"
    )
    assert ("npm_package", "foo@1") in refs


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("pip3 install --no-cache-dir alpha", ("pip_package", "alpha")),
        ("python -m pip install beta==1", ("pip_package", "beta==1")),
        ("python3 -m pip install -r req.txt gamma", ("pip_package", "gamma")),
        ("uv pip install delta", ("pip_package", "delta")),
        ("uv tool install eps@2.0", ("pip_package", "eps@2.0")),
        ("uv tool run zeta@3 check .", ("pip_package", "zeta@3")),
        ('uv run --no-project --with "eta>=5" python x.py', ("pip_package", "eta>=5")),
        ("npm add -g theta@4", ("npm_package", "theta@4")),
        ("env X=1 npm install iota", ("npm_package", "iota")),
        ("sudo -E npm install kappa@1", ("npm_package", "kappa@1")),
        ("yarn add lambda@1", ("npm_package", "lambda@1")),
    ],
)
def test_every_install_form_is_recognised(
    tmp_path: Path, command: str, expected: tuple[str, str]
) -> None:
    dockerfile = _write(tmp_path, "Dockerfile", f"FROM x:1@{DIGEST}\nRUN {command}\n")
    scan = scan_files([dockerfile], tmp_path)
    assert expected in {(f.kind, f.reference) for f in scan.found}
    assert scan.unrecognised == ()


def test_an_install_command_that_the_scanner_does_not_know_is_reported(tmp_path: Path) -> None:
    body = f"FROM x:1@{DIGEST}\nRUN cargo install ripgrep && gem install rake\n"
    scan = scan_files([_write(tmp_path, "Dockerfile", body)], tmp_path)
    assert len(scan.unrecognised) == 2
    assert "cargo install ripgrep" in scan.unrecognised[0][1]


def test_non_package_installs_are_not_reported(tmp_path: Path) -> None:
    body = (
        "RUN npm ci && uv sync --frozen && uv python install 3.14 && "
        "apt-get install -y curl && apk add git && npx playwright install chromium\n"
    )
    scan = scan_files([_write(tmp_path, "Dockerfile", f"FROM x:1@{DIGEST}\n{body}")], tmp_path)
    assert scan.unrecognised == ()
    assert [f.kind for f in scan.found] == ["image"]


def test_no_install_command_of_the_repository_is_unrecognised() -> None:
    assert scan_repo().unrecognised == ()


def test_workflow_service_and_container_images_are_found(tmp_path: Path) -> None:
    wf = _write(
        tmp_path,
        ".github/workflows/x.yml",
        "jobs:\n  a:\n    container: example/runner:1.0\n    services:\n      db:\n"
        "        image: example/db:2.0\n  b:\n    container:\n      image: example/other:3.0\n"
        "    steps: []\n",
    )
    refs = {(f.kind, f.reference) for f in scan_files([wf], tmp_path).found}
    assert {
        ("image", "example/runner:1.0"),
        ("image", "example/db:2.0"),
        ("image", "example/other:3.0"),
    } <= refs


@pytest.mark.parametrize(
    "line",
    [
        "docker run --platform linux/amd64 example/a:1 cmd",
        "docker run --env-file .env example/a:1 cmd",
        "docker run --memory 1g --cpus 2 example/a:1 cmd",
        "docker run -l k=v --label x=y example/a:1 cmd",
        "docker run --add-host h:1.2.3.4 --tmpfs /tmp example/a:1 cmd",
        "docker run --cap-add NET_ADMIN --log-driver none example/a:1 cmd",
        "docker run --memory=1g --name=x example/a:1 cmd",
    ],
)
def test_docker_run_value_flags_do_not_hide_the_image(tmp_path: Path, line: str) -> None:
    wf = _write(
        tmp_path, ".github/workflows/x.yml", f"jobs:\n  a:\n    steps:\n      - run: {line}\n"
    )
    refs = {f.reference for f in scan_files([wf], tmp_path).found}
    assert "example/a:1" in refs
