"""Find every third-party component that the compose files, Dockerfiles and CI name (FRE-1809).

The inventory file ``config/third_party_inventory.yaml`` lists each component that no lock file
covers. This module scans the repository for those components, so that a test can compare the
two lists, and so that the weekly report can read the inventory.

What the scanner finds:

* ``image``: an image in a compose file, a ``FROM`` or ``COPY --from`` line of a Dockerfile, or a
  ``docker run`` line of a workflow. An image that the repository builds itself is first-party.
  The scanner skips it and lists it apart.
* ``dockerfile_arg``: an ``ARG`` whose name ends in ``_VERSION``.
* ``npm_package`` and ``pip_package``: a package that a Dockerfile installs outside a lock file.
* ``github_action``: a ``uses:`` line of a workflow.

Usage (dry run of the check, without pytest)::

    uv run python -m scripts.third_party_inventory
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parent.parent
INVENTORY_PATH = REPO_ROOT / "config" / "third_party_inventory.yaml"

# Kinds that the scanner finds. The inventory test checks them in both directions.
SCANNED_KINDS = frozenset(
    {"image", "dockerfile_arg", "npm_package", "pip_package", "github_action"}
)
# Kinds that only a person can list. The test checks that the text appears in each pinned_in file.
MANUAL_KINDS = frozenset({"ci_tool", "npm_manifest", "os_packages", "artifact_toolkit", "external"})

_COMPOSE_NAME = re.compile(r"^(docker-)?compose[^/]*\.ya?ml$|^docker-compose[^/]*\.ya?ml$")
_DOCKERFILE_NAME = re.compile(r"^Dockerfile(\..+)?$")
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
_ENV_DEFAULT = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?-([^}]*)\}")
_FIRST_PARTY_PREFIX = "seshat-"
# Flags of `docker run` that take a value. The next word is not the image.
_DOCKER_RUN_VALUE_FLAGS = frozenset(
    {
        "-v", "--volume", "-e", "--env", "--env-file", "-p", "--publish", "--name", "-w",
        "--workdir", "--network", "--net", "--entrypoint", "-u", "--user", "--mount",
        "--platform", "-m", "--memory", "--cpus", "--cpu-shares", "--cpuset-cpus", "-l",
        "--label", "--label-file", "--add-host", "--tmpfs", "--cap-add", "--cap-drop",
        "--log-driver", "--log-opt", "-h", "--hostname", "--pid", "--ipc", "--device",
        "--group-add", "--ulimit", "--restart", "--security-opt", "--shm-size", "--dns",
        "--link", "--volumes-from", "--stop-signal", "--pull", "--runtime", "--sysctl",
        "--health-cmd", "--annotation", "-a", "--attach", "--cgroupns", "--gpus",
    }
)  # fmt: skip

# Words that start an install command of a package manager that the scanner knows.
_PREFIX_WORDS = frozenset({"sudo", "env", "nohup", "time", "command", "exec"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_MANAGERS = frozenset(
    {
        "npm",
        "pnpm",
        "yarn",
        "pip",
        "pip3",
        "pipx",
        "uv",
        "uvx",
        "cargo",
        "gem",
        "go",
        "poetry",
        "conda",
        "brew",
    }
)
_NPM_INSTALL = frozenset({"install", "i", "add"})
_NPM_OTHER = frozenset(
    {"ci", "run", "test", "cache", "root", "config", "audit", "exec", "ls", "prune", "start",
     "build", "version", "clean-install", "cit"}
)  # fmt: skip
_NPM_VALUE_FLAGS = frozenset(
    {"--prefix", "--registry", "-C", "--workspace", "-w", "--tag", "--cache"}
)
_PIP_VALUE_FLAGS = frozenset(
    {"-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-i", "--index-url",
     "--extra-index-url", "-t", "--target", "--prefix", "--root", "-f", "--find-links", "--python"}
)  # fmt: skip
# `uv` subcommands that install no package from an index.
_UV_OTHER = frozenset(
    {"sync", "export", "lock", "venv", "build", "python", "cache", "tree", "version", "self",
     "init", "publish", "remove", "format", "help"}
)  # fmt: skip


@dataclass(frozen=True)
class Found:
    """One third-party component that a repository file names.

    Attributes:
        kind: One of ``SCANNED_KINDS``.
        reference: The text as the file writes it, for example ``redis:7.4.12-alpine@sha256:...``.
        file: The repository-relative path of the file.
    """

    kind: str
    reference: str
    file: str


@dataclass(frozen=True)
class ScanResult:
    """The result of one scan.

    Attributes:
        found: The third-party components.
        first_party: ``(file, image)`` pairs of images that the repository builds itself.
        unrecognised: ``(file, command)`` pairs of install commands that no rule of the scanner
            reads. A new form of install command must not pass without a rule.
    """

    found: tuple[Found, ...]
    first_party: tuple[tuple[str, str], ...]
    unrecognised: tuple[tuple[str, str], ...] = ()


def discover_files(root: Path = REPO_ROOT) -> list[Path]:
    """List the tracked files that can name a third-party component.

    Args:
        root: The repository root.

    Returns:
        Absolute paths of compose files, Dockerfiles and workflows. Paths under ``tests/`` are
        left out, because they hold fixtures.
    """
    out = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    files: list[Path] = []
    for rel in out.split("\0"):
        if not rel or rel.startswith("tests/"):
            continue
        name = rel.rsplit("/", 1)[-1]
        in_workflows = rel.startswith(".github/workflows/") and rel.endswith((".yml", ".yaml"))
        if _COMPOSE_NAME.match(name) or _DOCKERFILE_NAME.match(name) or in_workflows:
            files.append(root / rel)
    return sorted(files)


def scan_files(files: Iterable[Path], root: Path = REPO_ROOT) -> ScanResult:
    """Scan files for third-party components.

    Args:
        files: Compose files, Dockerfiles and workflows.
        root: The directory that relative paths in the result start from.

    Returns:
        The components that the files name.
    """
    found: list[Found] = []
    first_party: list[tuple[str, str]] = []
    unknown: list[tuple[str, str]] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        name = path.name
        if _DOCKERFILE_NAME.match(name):
            found.extend(_scan_dockerfile(path.read_text(encoding="utf-8"), rel, unknown))
        elif rel.startswith(".github/workflows/"):
            found.extend(_scan_workflow(path.read_text(encoding="utf-8"), rel, unknown))
        else:
            third, own = _scan_compose(path.read_text(encoding="utf-8"), rel)
            found.extend(third)
            first_party.extend(own)
    return ScanResult(tuple(found), tuple(first_party), tuple(unknown))


def scan_repo(root: Path = REPO_ROOT) -> ScanResult:
    """Scan every tracked compose file, Dockerfile and workflow.

    Args:
        root: The repository root.

    Returns:
        The components that the files name.
    """
    return scan_files(discover_files(root), root)


def _resolve_default(image: str) -> str:
    """Replace each ``${VAR:-default}`` by its default."""
    return _ENV_DEFAULT.sub(lambda m: m.group(1), image)


def _walk_dicts(node: object) -> Iterator[Mapping[str, object]]:
    if isinstance(node, Mapping):
        yield node
        for value in node.values():
            yield from _walk_dicts(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_dicts(value)


def _scan_compose(text: str, rel: str) -> tuple[list[Found], list[tuple[str, str]]]:
    third: list[Found] = []
    own: list[tuple[str, str]] = []
    doc = yaml.safe_load(text)
    for block in _walk_dicts(doc):
        image = block.get("image")
        if not isinstance(image, str):
            continue
        resolved = _resolve_default(image)
        if "build" in block or resolved.startswith(_FIRST_PARTY_PREFIX):
            own.append((rel, image))
        else:
            third.append(Found("image", image, rel))
    return third, own


def _logical_lines(text: str) -> list[str]:
    """Join lines that end in a backslash. Drop comment lines."""
    lines: list[str] = []
    buffer = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("#"):  # Docker drops a comment line inside a continuation too
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1].strip() + " "
            continue
        lines.append((buffer + stripped).strip())
        buffer = ""
    if buffer:
        lines.append(buffer.strip())
    return lines


def _scan_dockerfile(text: str, rel: str, unknown: list[tuple[str, str]]) -> list[Found]:
    found: list[Found] = []
    stages: set[str] = set()
    for line in _logical_lines(text):
        word, _, rest = line.partition(" ")
        keyword = word.upper()
        if keyword == "FROM":
            tokens = [t for t in rest.split() if not t.startswith("--")]
            if not tokens:
                continue
            image = tokens[0]
            if image.lower() not in stages and image != "scratch":
                found.append(Found("image", image, rel))
            if len(tokens) >= 3 and tokens[1].upper() == "AS":
                stages.add(tokens[2].lower())
        elif keyword == "COPY":
            match = re.search(r"--from=(\S+)", rest)
            if match:
                source = match.group(1)
                # A bare word is a stage or a named build context (``--build-context``), not an image.
                is_reference = any(c in source for c in ":/@")
                if source.lower() not in stages and not source.isdigit() and is_reference:
                    found.append(Found("image", source, rel))
        elif keyword == "ARG":
            match = re.match(r"([A-Z][A-Z0-9_]*_VERSION)=(\S+)$", rest.strip())
            if match:
                found.append(Found("dockerfile_arg", f"{match.group(1)}={match.group(2)}", rel))
        elif keyword == "RUN":
            found.extend(_scan_run(rest, rel, unknown))
    return found


def _strip_prefix(tokens: list[str]) -> list[str]:
    """Drop ``sudo``, ``env``, ``VAR=value`` and their flags. Read ``python -m pip`` as ``pip``."""
    index = 0
    in_prefix = False
    while index < len(tokens):
        token = tokens[index]
        if token in _PREFIX_WORDS:
            in_prefix = True
        elif _ASSIGNMENT.match(token) or (in_prefix and token.startswith("-")):
            pass
        else:
            break
        index += 1
    tokens = tokens[index:]
    if len(tokens) >= 3 and tokens[0] in ("python", "python3") and tokens[1:3] == ["-m", "pip"]:
        tokens = ["pip", *tokens[3:]]
    if tokens[:2] == ["uv", "pip"]:
        tokens = ["pip", *tokens[2:]]
    if tokens[:1] == ["uvx"]:
        tokens = ["uv", "tool", "run", *tokens[1:]]
    return tokens


def _plain_arguments(tokens: Sequence[str], value_flags: frozenset[str]) -> list[str]:
    """Return the words that are not flags and not the value of a flag."""
    words: list[str] = []
    skip = False
    for token in tokens:
        if skip:
            skip = False
        elif token in value_flags:
            skip = True
        elif not token.startswith("-"):
            words.append(token)
    return words


def _read_install(tokens: list[str], rel: str) -> tuple[list[Found], bool]:
    """Read one command. Return the packages that it installs, and whether it is an unknown form."""
    if not tokens or tokens[0] not in _MANAGERS:
        return [], False
    head = tokens[0]
    sub = tokens[1] if len(tokens) > 1 else ""
    install_words = {"install", "add", "i"} & set(tokens[1:])
    if head in ("npm", "pnpm", "yarn"):
        if sub in _NPM_INSTALL:
            packages = _plain_arguments(tokens[2:], _NPM_VALUE_FLAGS)
            return [Found("npm_package", t, rel) for t in packages], False
        return [], sub not in _NPM_OTHER and bool(install_words)
    if head in ("pip", "pip3"):
        if sub == "install":
            packages = _plain_arguments(tokens[2:], _PIP_VALUE_FLAGS)
            return [Found("pip_package", t, rel) for t in packages], False
        return [], "install" in tokens[1:] and sub not in ("uninstall", "download", "freeze")
    if head == "uv":
        if tokens[1:3] == ["tool", "install"]:
            return [
                Found("pip_package", t, rel)
                for t in _plain_arguments(tokens[3:], frozenset({"--from"}))
            ], False
        if tokens[1:3] == ["tool", "run"]:
            packages = _plain_arguments(tokens[3:], frozenset({"--from"}))[:1]
            return [Found("pip_package", t, rel) for t in packages], False
        if sub == "run":
            withs = [tokens[i + 1] for i, t in enumerate(tokens[:-1]) if t == "--with"] + [
                t.split("=", 1)[1] for t in tokens if t.startswith("--with=")
            ]
            return [Found("pip_package", t, rel) for t in withs], False
        return [], sub not in _UV_OTHER and bool(install_words)
    return [], bool(install_words)


def _scan_run(command: str, rel: str, unknown: list[tuple[str, str]]) -> list[Found]:
    found: list[Found] = []
    for segment in re.split(r"&&|\|\||;|\|", command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            tokens = segment.split()
        packages, is_unknown = _read_install(_strip_prefix(tokens), rel)
        found.extend(packages)
        if is_unknown:
            unknown.append((rel, segment.strip()))
    return found


def _scan_workflow(text: str, rel: str, unknown: list[tuple[str, str]]) -> list[Found]:
    found: list[Found] = []
    doc = yaml.safe_load(text)
    for block in _walk_dicts(doc):
        uses = block.get("uses")
        if isinstance(uses, str) and not uses.startswith("./"):
            found.append(Found("github_action", uses, rel))
        # `container:` (a string or a map with `image`) and `services.<name>.image`.
        container = block.get("container")
        if isinstance(container, str):
            found.append(Found("image", container, rel))
        image = block.get("image")
        if isinstance(image, str):
            found.append(Found("image", image, rel))
        run = block.get("run")
        if isinstance(run, str):
            for line in _logical_lines(run):
                docker_image = _docker_run_image(line)
                if docker_image:
                    found.append(Found("image", docker_image, rel))
                found.extend(_scan_run(line, rel, unknown))
    return found


def _docker_run_image(line: str) -> str | None:
    """Return the image of a ``docker run`` line, or None."""
    try:
        tokens = shlex.split(line)
    except ValueError:
        return None
    for index in range(len(tokens) - 2):
        if tokens[index] == "docker" and tokens[index + 1] == "run":
            rest = tokens[index + 2 :]
            position = 0
            while position < len(rest):
                token = rest[position]
                if token in _DOCKER_RUN_VALUE_FLAGS:
                    position += 2
                elif token.startswith("-"):
                    position += 1
                else:
                    return token
    return None


# ── Inventory file ─────────────────────────────────────────────────────────────


def load_inventory(path: Path = INVENTORY_PATH) -> list[dict[str, object]]:
    """Read the components of the inventory file.

    Args:
        path: The inventory file.

    Returns:
        The component entries.

    Raises:
        ValueError: If the file has no ``components`` list.
    """
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    components = doc.get("components") if isinstance(doc, dict) else None
    if not isinstance(components, list):
        raise ValueError(f"{path}: the file has no 'components' list")
    return [dict(c) for c in components]


def _as_str_list(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def check_inventory(
    scan: ScanResult,
    components: Sequence[Mapping[str, object]],
    root: Path = REPO_ROOT,
) -> list[str]:
    """Compare the scan with the inventory.

    Args:
        scan: The result of ``scan_repo``.
        components: The entries of the inventory.
        root: The repository root, for the manual entries.

    Returns:
        One text per problem. The list is empty when the two agree.
    """
    problems: list[str] = []
    index: dict[tuple[str, str], Mapping[str, object]] = {}
    for entry in components:
        key = (str(entry.get("kind")), str(entry.get("reference")))
        if key in index:
            problems.append(f"inventory: duplicate entry {key[0]} {key[1]}")
        index[key] = entry

    seen: set[tuple[str, str, str]] = set()
    for item in scan.found:
        seen.add((item.kind, item.reference, item.file))
        found_entry = index.get((item.kind, item.reference))
        if found_entry is None:
            problems.append(f"{item.file}: {item.kind} '{item.reference}' is not in the inventory")
        elif item.file not in _as_str_list(found_entry.get("pinned_in")):
            problems.append(
                f"{item.file}: {item.kind} '{item.reference}' is in the inventory, "
                "but this file is not in its pinned_in"
            )

    for (kind, reference), entry in index.items():
        files = _as_str_list(entry.get("pinned_in"))
        if kind in SCANNED_KINDS:
            for file in files:
                if (kind, reference, file) not in seen:
                    problems.append(
                        f"inventory: {kind} '{reference}' is not in {file} (stale entry)"
                    )
            if not files:
                problems.append(f"inventory: {kind} '{reference}' has an empty pinned_in")
        elif kind in MANUAL_KINDS:
            for file in files:
                target = root / file
                if not target.is_file() or reference not in target.read_text(encoding="utf-8"):
                    problems.append(f"inventory: {kind} '{reference}' does not appear in {file}")
        else:
            problems.append(f"inventory: unknown kind '{kind}' for '{reference}'")
    return problems


def image_problems(reference: str) -> list[str]:
    """Check one third-party image reference against the pin rules (FRE-1809 AC-3).

    A third-party image needs a tag with a version and a digest, so a rebuild cannot bring a
    version that nobody reviewed.

    Args:
        reference: For example ``redis:7.4.12-alpine@sha256:<64 hex>``.

    Returns:
        One text per broken rule.
    """
    problems: list[str] = []
    if not _DIGEST.search(reference):
        problems.append("no @sha256 digest")
    name = _DIGEST.sub("", reference)
    last = name.rsplit("/", 1)[-1]
    if ":" not in last:
        problems.append("no tag")
        return problems
    tag = last.split(":", 1)[1]
    if tag == "latest":
        problems.append("tag is latest")
    elif not re.search(r"\d", tag):
        problems.append("tag has no version")
    return problems


def main() -> int:
    """Print the problems of the repository, if any.

    Returns:
        0 when the inventory matches the files, 1 otherwise.
    """
    scan = scan_repo()
    problems = check_inventory(scan, load_inventory())
    for item in scan.found:
        if item.kind == "image":
            problems.extend(
                f"{item.file}: {item.reference}: {p}" for p in image_problems(item.reference)
            )
    for problem in problems:
        print(problem)
    print(f"{len(scan.found)} components found, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
