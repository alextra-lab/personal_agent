"""The fetch step of the Rust publish check (ADR-0159 Amendment 2, B5.1, B5.2; FRE-1965).

The gateway runs this script in the fetch container (the ``rust-check`` image), on the ``dev-fetch``
network. That network reaches only the PyPI hosts and ``static.crates.io``, through its own proxy. The
container gets only ``Cargo.lock`` of the result commit, at ``/input``, read-only. It does not get
``Cargo.toml`` or any other file of the repo, and no ``cargo`` runs here, so no repo code can run.

What the script does:

1. Read ``Cargo.lock`` with ``tomllib``. Refuse a ``version`` other than 3 or 4.
2. For each package with a ``source``: the source must be exactly the crates.io registry. Any other
   source (a git URL, another registry, the ``sparse+`` form) fails the step. A package with no
   ``source`` is code of the repo and is skipped.
3. Check the name, the version and the checksum against fixed patterns. Build the URL itself:
   ``https://static.crates.io/crates/<name>/<name>-<version>.crate``. The URL never comes from the lock.
4. Download through the proxy (the ``HTTPS_PROXY`` of the container) and check the SHA-256 of the
   archive against the ``checksum`` of the lock. A missing or wrong checksum fails the step.
5. Extract only regular files below ``<name>-<version>/``. Refuse links, absolute paths, ``..``, and a
   file over the per-file cap. Write ``/env/vendor/<name>-<version>/`` and in it ``.cargo-checksum.json``
   with the SHA-256 of each file and ``"package"`` set to the checksum of the lock. This is the format
   of ``cargo vendor``.
6. Stop at a time limit, at a count of crates, and at a size cap, as ``fetch-env.py`` does for Python.

The exit status decides the step: 0 passes, anything else fails. The script prints one line for the
reason of a failure, and the gateway keeps the tail of the output as the messages of the step.
This file uses only the standard library.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

INPUT = Path(os.environ.get("SESHAT_FETCH_INPUT", "/input"))
ENV_DIR = Path(os.environ.get("SESHAT_FETCH_ENV", "/env"))
#: Where the crates come from. Only a test sets this variable: the container profile has a fixed
#: environment, and the repo cannot add to it.
CRATE_BASE = os.environ.get("SESHAT_FETCH_CRATE_BASE", "https://static.crates.io/crates")

#: The one registry that a package may name (B5.2 step 2).
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
LOCK_VERSIONS = (3, 4)
MAX_LOCK_BYTES = 8 * 1024 * 1024
MAX_CRATES = int(os.environ.get("SESHAT_FETCH_MAX_CRATES", "1500"))
#: The time limit of the whole step. The gateway's run limit (200 s) is above it.
TOTAL_SECONDS = float(os.environ.get("SESHAT_FETCH_TOTAL_SECONDS", "170"))
REQUEST_SECONDS = 30.0
#: The largest archive, and the largest file in an archive.
MAX_CRATE_BYTES = int(os.environ.get("SESHAT_FETCH_MAX_CRATE_BYTES", str(64 * 1024 * 1024)))
MAX_FILE_BYTES = int(os.environ.get("SESHAT_FETCH_MAX_FILE_BYTES", str(32 * 1024 * 1024)))
MAX_ENV_BYTES = int(os.environ.get("SESHAT_FETCH_MAX_ENV_BYTES", str(1024 * 1024 * 1024)))
MAX_ENV_FILES = int(os.environ.get("SESHAT_FETCH_MAX_ENV_FILES", "100000"))
CHUNK = 1024 * 1024

NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
VERSION = re.compile(
    r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}(-[0-9A-Za-z.-]{1,64})?(\+[0-9A-Za-z.-]{1,64})?"
)
CHECKSUM = re.compile(r"[0-9a-f]{64}")


#: The errors of reading a number from a file. A tuple in a name, because the formatter of this repo
#: (Python 3.14 syntax) would write ``except OSError, ValueError:``, and the image runs Python 3.13.
UNREADABLE = (OSError, ValueError)


class FetchError(Exception):
    """A reason to fail the step. The message is printed on the line that starts with ``FAIL``."""


def read_lock(path: Path) -> list[tuple[str, str, str]]:
    """Return ``(name, version, checksum)`` of each registry package, sorted.

    Args:
        path: The ``Cargo.lock``.

    Returns:
        The packages that must be downloaded. A package with no ``source`` is left out.

    Raises:
        FetchError: If the file is missing, too large or not valid, or a package breaks a rule.
    """
    try:
        size = path.stat().st_size
    except OSError:
        raise FetchError("Cargo.lock is missing from the result commit") from None
    if size > MAX_LOCK_BYTES:
        raise FetchError(f"Cargo.lock is larger than {MAX_LOCK_BYTES} bytes")
    try:
        lock = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise FetchError(f"Cargo.lock cannot be read: {type(exc).__name__}") from None
    version = lock.get("version")
    if isinstance(version, bool) or version not in LOCK_VERSIONS:
        raise FetchError(f"Cargo.lock has version {version!r}, and only 3 and 4 are read")
    packages = lock.get("package", [])
    if not isinstance(packages, list):
        raise FetchError("Cargo.lock has no list of packages")
    found: dict[tuple[str, str], str] = {}
    for package in packages:
        if not isinstance(package, dict):
            raise FetchError("Cargo.lock has a package that is not a table")
        source = package.get("source")
        if source is None:
            continue  # code of the repo, not a download
        name, version_text = package.get("name"), package.get("version")
        if not (isinstance(name, str) and NAME.fullmatch(name)):
            raise FetchError(f"a package name is not valid: {str(name)[:40]!r}")
        if not (isinstance(version_text, str) and VERSION.fullmatch(version_text)):
            raise FetchError(f"{name}: the version is not valid: {str(version_text)[:40]!r}")
        if source != REGISTRY:
            raise FetchError(f"{name} {version_text}: the source is not the crates.io registry")
        checksum = package.get("checksum")
        if not (isinstance(checksum, str) and CHECKSUM.fullmatch(checksum)):
            raise FetchError(f"{name} {version_text}: the checksum is missing or not valid")
        key = (name, version_text)
        if key in found and found[key] != checksum:
            raise FetchError(f"{name} {version_text}: two different checksums")
        found[key] = checksum
    if len(found) > MAX_CRATES:
        raise FetchError(f"the lock names {len(found)} crates, and the limit is {MAX_CRATES}")
    return sorted((name, ver, checksum) for (name, ver), checksum in found.items())


def download(name: str, version: str, deadline: float) -> bytes:
    """Download one archive through the proxy and return its bytes.

    Args:
        name: The crate name (already checked).
        version: The version (already checked).
        deadline: The ``time.monotonic`` value after which the step must stop.

    Returns:
        The archive bytes, at most ``MAX_CRATE_BYTES``.

    Raises:
        FetchError: On a network error, a time limit, or an archive over the cap.
    """
    url = f"{CRATE_BASE}/{name}/{name}-{version}.crate"
    left = deadline - time.monotonic()
    if left <= 0:
        raise FetchError(f"the step passed its time limit of {TOTAL_SECONDS:.0f} s")
    request = urllib.request.Request(url, headers={"User-Agent": "seshat-dev-fetch"})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=min(REQUEST_SECONDS, left)) as response:  # noqa: S310
            data = response.read(MAX_CRATE_BYTES + 1)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise FetchError(f"{name} {version}: the download failed ({type(exc).__name__})") from None
    if len(data) > MAX_CRATE_BYTES:
        raise FetchError(f"{name} {version}: the archive is larger than {MAX_CRATE_BYTES} bytes")
    return data


def safe_relative(member_name: str, prefix: str) -> str:
    """Return the path of a member below ``prefix``, or raise.

    Args:
        member_name: The name in the archive.
        prefix: ``<name>-<version>``.

    Returns:
        The path relative to the crate folder, with ``/`` separators.

    Raises:
        FetchError: If the name is absolute, has ``..``, an empty part, a backslash or a NUL byte, or
            is not below ``prefix``.
    """
    parts = member_name.split("/")
    if (
        not member_name
        or member_name.startswith("/")
        or "\\" in member_name
        or "\x00" in member_name
        or "" in parts
        or ".." in parts
        or "." in parts
        or parts[0] != prefix
        or len(parts) < 2
    ):
        raise FetchError(
            f"{prefix}: the archive has a path that is not allowed: {member_name[:80]!r}"
        )
    return "/".join(parts[1:])


class Budget:
    """The size and the file count that all crates together may write."""

    def __init__(self) -> None:
        """Start at zero."""
        self.bytes = 0
        self.files = 0

    def add(self, size: int) -> None:
        """Count one file of ``size`` bytes.

        Raises:
            FetchError: If a cap is passed.
        """
        self.bytes += size
        self.files += 1
        if self.bytes > MAX_ENV_BYTES or self.files > MAX_ENV_FILES:
            raise FetchError(
                f"the environment passed the size limit ({self.bytes} B of {MAX_ENV_BYTES} B, "
                f"{self.files} files of {MAX_ENV_FILES})"
            )


def extract(
    name: str, version: str, checksum: str, data: bytes, vendor: Path, budget: Budget
) -> None:
    """Check an archive and write it as one folder of the vendor directory.

    Args:
        name: The crate name.
        version: The version.
        checksum: The SHA-256 of the archive, from the lock.
        data: The archive bytes.
        vendor: The ``vendor`` folder.
        budget: The size and file count of the whole step.

    Raises:
        FetchError: If the checksum differs, or the archive breaks a rule.
    """
    label = f"{name} {version}"
    if hashlib.sha256(data).hexdigest() != checksum:
        raise FetchError(f"{label}: the SHA-256 of the archive differs from the lock")
    prefix = f"{name}-{version}"
    root = vendor / prefix
    seen: set[str] = set()
    sums: dict[str, str] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar:
                if member.isdir():
                    top = member.name.rstrip("/")
                    if top != prefix:
                        safe_relative(top, prefix)
                    continue
                if not member.isreg():
                    raise FetchError(
                        f"{label}: the archive holds a link or a special file: {member.name[:80]!r}"
                    )
                rel = safe_relative(member.name, prefix)
                if rel in seen:
                    raise FetchError(f"{label}: the archive holds {rel!r} twice")
                seen.add(rel)
                if member.size > MAX_FILE_BYTES:
                    raise FetchError(f"{label}: {rel!r} is larger than {MAX_FILE_BYTES} bytes")
                handle = tar.extractfile(member)
                if handle is None:
                    raise FetchError(f"{label}: {rel!r} cannot be read")
                budget.add(member.size)
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                written = 0
                with open(target, "xb") as out:
                    while chunk := handle.read(CHUNK):
                        written += len(chunk)
                        if written > member.size:
                            raise FetchError(f"{label}: {rel!r} is larger than its header says")
                        digest.update(chunk)
                        out.write(chunk)
                os.chmod(target, 0o644)
                sums[rel] = digest.hexdigest()
    except (tarfile.TarError, EOFError, OSError, UnicodeError) as exc:
        if isinstance(exc, FileExistsError):
            raise FetchError(f"{label}: the archive holds a path twice") from None
        raise FetchError(f"{label}: the archive cannot be read ({type(exc).__name__})") from None
    if "Cargo.toml" not in sums:
        raise FetchError(f"{label}: the archive has no Cargo.toml")
    (root / ".cargo-checksum.json").write_text(
        json.dumps(
            {"files": dict(sorted(sums.items())), "package": checksum}, separators=(",", ":")
        ),
        encoding="utf-8",
    )


def main() -> int:
    """Fetch the crates of ``Cargo.lock`` under the limits. Return the exit status."""
    started = time.monotonic()
    deadline = started + TOTAL_SECONDS
    try:
        crates = read_lock(INPUT / "Cargo.lock")
        vendor = ENV_DIR / "vendor"
        try:
            vendor.mkdir(parents=True)
        except FileExistsError:
            raise FetchError("the vendor folder exists already") from None
        budget = Budget()
        for name, version, checksum in crates:
            extract(name, version, checksum, download(name, version, deadline), vendor, budget)
    except FetchError as exc:
        print(f"FAIL: {exc}")
        return 1
    print(
        f"fetched {len(crates)} crates, {budget.bytes} B in {budget.files} files, "
        f"{time.monotonic() - started:.1f} s"
    )
    return 0


def cgroup_peak() -> str:
    """Return the peak memory of this container's cgroup, as text, or ``unknown``."""
    try:
        return f"{int(Path('/sys/fs/cgroup/memory.peak').read_text().strip())} B"
    except UNREADABLE:
        return "unknown"


if __name__ == "__main__":
    code = main()
    print(f"resources: cgroup peak memory {cgroup_peak()}")
    sys.exit(code)
