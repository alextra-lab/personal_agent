"""Find the integration tests that no run executes (FRE-1156).

CI runs the integration tests that the `-k` expression of `.github/workflows/ci.yml` selects.
The nightly run (`scripts/nightly_integration_tests.py`) runs the files that `tests/integration_coverage.toml`
lists under `nightly`. A file under `exception` runs nowhere, and says why. This script collects the
integration tests three times, and fails when a test is in none of the three groups, or when a manifest
entry matches no integration file.

    python scripts/check_integration_coverage.py            # the check (CI runs it)
    python scripts/check_integration_coverage.py --nightly-files   # the files of the nightly run

Standard library only, so that the nightly runner can call it before it has an environment.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = REPO_ROOT / "tests" / "integration_coverage.toml"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
#: The marker expression of the nightly run. A test with one of these marks needs more than the databases.
NIGHTLY_MARKERS = "integration and not requires_llm_server and not evaluation"


class ManifestError(Exception):
    """The manifest or the workflow file is not in the expected form."""


@dataclass(frozen=True)
class ExceptionEntry:
    """One group of files that no run executes, with the reason."""

    globs: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class Manifest:
    """The nightly folders and the exceptions."""

    nightly: tuple[str, ...]
    exceptions: tuple[ExceptionEntry, ...]


@dataclass(frozen=True)
class Report:
    """The outcome of one reconciliation."""

    counts: Counter[str]
    uncovered: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when every test is covered and no entry is stale."""
        return not self.uncovered and not self.stale


def load_manifest(path: Path = MANIFEST) -> Manifest:
    """Read the manifest and refuse an exception without a reason."""
    data = tomllib.loads(path.read_text())
    exceptions = []
    for entry in data.get("exception", []):
        reason = str(entry.get("reason", "")).strip()
        if not reason or not entry.get("globs"):
            raise ManifestError(f"an exception needs globs and a reason: {entry}")
        exceptions.append(ExceptionEntry(tuple(entry["globs"]), reason))
    return Manifest(tuple(data.get("nightly", [])), tuple(exceptions))


def ci_expression(workflow_text: str) -> str:
    """Return the `-k` expression of the CI integration step, as the workflow states it."""
    found = re.search(r'-m integration\s*\\?\s*-k\s+"([^"]+)"', workflow_text)
    if found is None:
        raise ManifestError('ci.yml: no `pytest -m integration -k "..."` step found')
    return found.group(1)


def _matches(path: str, globs: Sequence[str]) -> bool:
    return any(fnmatch.fnmatch(path, glob) for glob in globs)


def nightly_files(manifest: Manifest, root: Path = REPO_ROOT) -> list[str]:
    """Return the test files that the nightly run names.

    A file counts when a listed folder holds it, no exception names it, and its text says
    `integration` (so the run does not collect the whole unit suite to find the marked tests).
    """
    excepted = [glob for entry in manifest.exceptions for glob in entry.globs]
    found = []
    for path in sorted((root / "tests").rglob("test_*.py")):
        name = path.relative_to(root).as_posix()
        if _matches(name, manifest.nightly) and not _matches(name, excepted):
            if "integration" in path.read_text(errors="replace"):
                found.append(name)
    return found


def parse_ids(listing: str) -> list[str]:
    """Return the test ids of a `pytest --collect-only -q` listing."""
    return [line for line in listing.splitlines() if "::" in line and not line.startswith(" ")]


def reconcile(
    *, all_ids: Sequence[str], ci_ids: Sequence[str], nightly_ids: Sequence[str], manifest: Manifest
) -> Report:
    """Put every integration test in CI, nightly or an exception, and list what is left.

    Args:
        all_ids: Every test with the mark `integration`.
        ci_ids: The ones that the CI expression selects.
        nightly_ids: The ones that the nightly command collects.
        manifest: The nightly folders and the exceptions.

    Returns:
        The counts by group, the uncovered ids, and the manifest entries that match no file.
    """
    counts: Counter[str] = Counter()
    uncovered = []
    ci, nightly = set(ci_ids), set(nightly_ids)
    for test_id in all_ids:
        path = test_id.split("::")[0]
        reason = next((e.reason for e in manifest.exceptions if _matches(path, e.globs)), None)
        if test_id in ci:
            counts["ci"] += 1
        elif test_id in nightly:
            counts["nightly"] += 1
        elif reason is not None:
            counts[f"exception: {reason}"] += 1
        else:
            uncovered.append(test_id)
    files = {test_id.split("::")[0] for test_id in all_ids}
    globs = [*manifest.nightly, *(g for e in manifest.exceptions for g in e.globs)]
    stale = [glob for glob in globs if not any(fnmatch.fnmatch(f, glob) for f in files)]
    return Report(counts, uncovered, stale)


def _collect(*args: str) -> list[str]:
    done = subprocess.run(  # noqa: S603 - fixed arguments, no shell
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )
    if done.returncode not in (0, 5):  # 5: nothing collected
        raise ManifestError(
            f"the collection failed (exit {done.returncode}):\n{done.stdout[-2000:]}"
        )
    return parse_ids(done.stdout)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check, or print the nightly files.

    Returns:
        0 when every integration test is covered, 1 when one is not or an entry is stale.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--nightly-files", action="store_true")
    args = parser.parse_args(argv)
    manifest = load_manifest()
    files = nightly_files(manifest)
    if args.nightly_files:
        print("\n".join(files))
        return 0
    expression = ci_expression(WORKFLOW.read_text())
    report = reconcile(
        all_ids=_collect("-m", "integration"),
        ci_ids=_collect("-m", "integration", "-k", expression),
        nightly_ids=_collect("-m", NIGHTLY_MARKERS, *files),
        manifest=manifest,
    )
    total = sum(report.counts.values()) + len(report.uncovered)
    print(f"{total} integration tests")
    for name, count in sorted(report.counts.items()):
        print(f"  {count:5d}  {name}")
    for test_id in report.uncovered[:20]:
        print(f"UNCOVERED {test_id}")
    if len(report.uncovered) > 20:
        print(f"... and {len(report.uncovered) - 20} more uncovered")
    for glob in report.stale:
        print(f"STALE entry in tests/integration_coverage.toml: {glob}")
    if report.uncovered:
        print(
            f"{len(report.uncovered)} integration test(s) run nowhere. Put the folder under `nightly`, "
            "or the file under `exception` with a reason, in tests/integration_coverage.toml."
        )
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
