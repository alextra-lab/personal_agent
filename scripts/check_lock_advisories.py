"""Fail when a lock file has a high or critical advisory that has a fix (FRE-1809 AC-2).

Python: ``uv.lock`` goes through ``uv export`` and ``pip-audit``. ``pip-audit`` reports no severity,
so the Python gate is stricter than the npm gate: it fails on any advisory that has a fixed version.

Hash-pinned requirements files that a Dockerfile installs (the Hermes sandbox image, FRE-1843) go through
``pip-audit`` too, with the same rule.

npm: ``npm audit --json`` for each lock file. The gate fails on an advisory with severity high or
critical, when the package has a fix.

Ignore list: ``config/lock_audit_ignore.yaml``. An advisory id on the list does not fail the gate.
The list names the reason, the date and the owner decision of each id. The weekly report shows it.

Usage::

    uv run python scripts/check_lock_advisories.py
    uv run python scripts/check_lock_advisories.py --skip-python --npm-dir /path/with/lock
    uv run python scripts/check_lock_advisories.py --skip-requirements

Exit code: 0 when no advisory fails the gate, 1 when one does, 2 when an audit tool gave no result.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import yaml  # type: ignore[import-untyped]

REPO_ROOT = Path(__file__).resolve().parent.parent
IGNORE_PATH = REPO_ROOT / "config" / "lock_audit_ignore.yaml"
DEFAULT_NPM_DIRS = ("seshat-pwa", "e2e/artifact-lib")
# Pinned requirements files outside uv.lock. Each one is a file that a Dockerfile installs with --require-hashes.
DEFAULT_REQUIREMENTS = ("docker/hermes/sandbox/requirements-sandbox.txt",)
PIP_AUDIT_COMMAND = ("uv", "tool", "run", "pip-audit@2.10.1")
FAILING_SEVERITIES = frozenset({"high", "critical"})


@dataclass(frozen=True)
class Finding:
    """One advisory on one package.

    Attributes:
        source: The lock file that the advisory comes from.
        package: The package name.
        ids: The advisory id and its aliases.
        severity: ``high``, ``critical`` and so on. None when the tool reports no severity.
        has_fix: True when a fixed version exists.
        title: A short text of the advisory.
    """

    source: str
    package: str
    ids: tuple[str, ...]
    severity: str | None
    has_fix: bool
    title: str = ""

    def fails_gate(self) -> bool:
        """Return True when the policy treats this advisory as a failure.

        Returns:
            True for a fixable advisory with severity high or critical, or with no severity.
        """
        if not self.has_fix:
            return False
        return self.severity is None or self.severity in FAILING_SEVERITIES


@dataclass(frozen=True)
class Result:
    """The outcome of the policy over many findings.

    Attributes:
        failing: Findings that fail the gate.
        ignored: Findings that the ignore list excuses.
        other: Findings that do not fail the gate (no fix, or a lower severity).
    """

    failing: list[Finding] = field(default_factory=list)
    ignored: list[Finding] = field(default_factory=list)
    other: list[Finding] = field(default_factory=list)


def load_ignore(path: Path = IGNORE_PATH) -> dict[str, str]:
    """Read the ignore list.

    Args:
        path: The YAML file.

    Returns:
        A map from advisory id to the reason.

    Raises:
        ValueError: If the file is not a map, or an entry has no id, no reason, no date or no
            decision.
    """
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: the top level must be a map with an 'ignored' list")
    ignored: dict[str, str] = {}
    for entry in doc.get("ignored") or []:  # a bare `ignored:` key reads as None
        if not isinstance(entry, dict):
            raise ValueError(f"{path}: an ignore entry must be a map: {entry}")
        for key in ("id", "package", "reason", "added", "decision"):
            if not entry.get(key):
                raise ValueError(f"{path}: an ignore entry has no '{key}': {entry}")
        ignored[str(entry["id"])] = str(entry["reason"])
    return ignored


def pip_audit_findings(report: Mapping[str, object], source: str = "uv.lock") -> list[Finding]:
    """Read the JSON report of ``pip-audit``.

    Args:
        report: The parsed JSON.
        source: The name of the lock file.

    Returns:
        One finding for each advisory of each dependency.
    """
    findings: list[Finding] = []
    dependencies = report.get("dependencies", [])
    if not isinstance(dependencies, list):
        return findings
    for dep in dependencies:
        for vuln in dep.get("vulns", []) or []:
            ids = (str(vuln["id"]), *[str(a) for a in vuln.get("aliases", [])])
            findings.append(
                Finding(
                    source=source,
                    package=f"{dep['name']} {dep.get('version', '')}".strip(),
                    ids=ids,
                    severity=None,
                    has_fix=bool(vuln.get("fix_versions")),
                    title=str(vuln.get("description", ""))[:120],
                )
            )
    return findings


def npm_audit_findings(report: Mapping[str, object], source: str) -> list[Finding]:
    """Read the JSON report of ``npm audit``.

    Args:
        report: The parsed JSON.
        source: The directory of the lock file.

    Returns:
        One finding for each advisory. Entries that only name another package are skipped.
    """
    findings: list[Finding] = []
    vulnerabilities = report.get("vulnerabilities", {})
    if not isinstance(vulnerabilities, dict):
        return findings
    for name, vuln in vulnerabilities.items():
        has_fix = bool(vuln.get("fixAvailable"))
        for via in vuln.get("via", []):
            if not isinstance(via, dict):
                continue
            url = str(via.get("url", ""))
            ids = (url.rsplit("/", 1)[-1],) if url else (str(via.get("source", "")),)
            findings.append(
                Finding(
                    source=source,
                    package=str(name),
                    ids=ids,
                    severity=str(via.get("severity", "")).lower() or None,
                    has_fix=has_fix,
                    title=str(via.get("title", ""))[:120],
                )
            )
    return findings


def apply_policy(findings: Sequence[Finding], ignored: Mapping[str, str]) -> Result:
    """Sort findings into failing, ignored and other.

    Args:
        findings: All advisories.
        ignored: The ignore list, by advisory id.

    Returns:
        The sorted result.
    """
    result = Result()
    for finding in findings:
        if not finding.fails_gate():
            result.other.append(finding)
        elif any(i in ignored for i in finding.ids):
            result.ignored.append(finding)
        else:
            result.failing.append(finding)
    return result


def _run_json(command: Sequence[str], cwd: Path, out_file: Path | None = None) -> dict[str, object]:
    """Run an audit tool. Both tools exit non-zero when they find an advisory, so read the JSON."""
    proc = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False)
    text = out_file.read_text(encoding="utf-8") if out_file and out_file.exists() else proc.stdout
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"{' '.join(command[:3])}: no JSON result (exit {proc.returncode}): {proc.stderr[-400:]}"
        ) from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{' '.join(command[:3])}: unexpected JSON")
    return parsed


def _pip_audit(requirements: Path, root: Path, out_file: Path) -> dict[str, object]:
    """Run ``pip-audit`` on a pinned requirements file, without resolving or installing anything."""
    return _run_json(
        [
            *PIP_AUDIT_COMMAND,
            "-r",
            str(requirements),
            "--no-deps",
            "--disable-pip",
            "-f",
            "json",
            "-o",
            str(out_file),
        ],
        root,
        out_file,
    )


def audit_python(root: Path) -> list[Finding]:
    """Audit ``uv.lock``, with all extras.

    Args:
        root: The repository root.

    Returns:
        The advisories.
    """
    with tempfile.TemporaryDirectory() as tmp:
        requirements = Path(tmp) / "requirements.txt"
        out_file = Path(tmp) / "audit.json"
        subprocess.run(
            [
                "uv",
                "export",
                "--frozen",
                "--all-extras",
                "--no-hashes",
                "--no-emit-project",
                "--format",
                "requirements-txt",
                "-o",
                str(requirements),
            ],
            cwd=root,
            check=True,
            capture_output=True,
        )
        report = _pip_audit(requirements, root, out_file)
    return pip_audit_findings(report)


def audit_requirements(root: Path, relative: str) -> list[Finding]:
    """Audit one pinned requirements file.

    Args:
        root: The repository root.
        relative: The path of the file below the root.

    Returns:
        The advisories, with the path as their source.

    Raises:
        RuntimeError: If the file is missing, or the report names no dependency (an empty report
            would pass the gate without an audit).
    """
    path = root / relative
    if not path.is_file():
        raise RuntimeError(f"requirements file not found: {relative}")
    with tempfile.TemporaryDirectory() as tmp:
        report = _pip_audit(path, root, Path(tmp) / "audit.json")
    if not report.get("dependencies"):
        raise RuntimeError(f"pip-audit on {relative}: the report names no dependency")
    return pip_audit_findings(report, source=relative)


def audit_npm(directory: Path, label: str) -> list[Finding]:
    """Audit one npm lock file.

    Args:
        directory: The directory with ``package-lock.json``.
        label: The name to show in the report.

    Returns:
        The advisories.
    """
    report = _run_json(["npm", "audit", "--json"], directory)
    if "vulnerabilities" not in report:
        raise RuntimeError(f"npm audit in {label}: no 'vulnerabilities' key: {list(report)[:5]}")
    return npm_audit_findings(report, label)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the audits and apply the policy.

    Args:
        argv: Command line arguments.

    Returns:
        The exit code. See the module text.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else "")
    parser.add_argument("--skip-python", action="store_true", help="do not audit uv.lock")
    parser.add_argument(
        "--skip-requirements",
        action="store_true",
        help="do not audit the pinned requirements files (the Hermes sandbox image)",
    )
    parser.add_argument(
        "--npm-dir",
        action="append",
        help="a directory with package-lock.json (repeatable). Default: the repository lock files.",
    )
    parser.add_argument("--ignore-file", type=Path, default=IGNORE_PATH)
    args = parser.parse_args(argv)

    try:
        ignored = load_ignore(args.ignore_file)
    except (ValueError, OSError, yaml.YAMLError) as exc:
        print(f"bad ignore file: {exc}", file=sys.stderr)
        return 2
    findings: list[Finding] = []
    try:
        if not args.skip_python:
            findings.extend(audit_python(REPO_ROOT))
        if not args.skip_requirements:
            for relative in DEFAULT_REQUIREMENTS:
                findings.extend(audit_requirements(REPO_ROOT, relative))
        for raw in args.npm_dir or DEFAULT_NPM_DIRS:
            directory = Path(raw)
            if not directory.is_absolute():
                directory = REPO_ROOT / directory
            findings.extend(audit_npm(directory, raw))
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"audit tool failed: {exc}", file=sys.stderr)
        return 2

    result = apply_policy(findings, ignored)
    for finding in result.ignored:
        print(f"IGNORED  {finding.source}: {finding.package} {', '.join(finding.ids)}")
    for finding in result.other:
        print(
            f"allowed  {finding.source}: {finding.package} {', '.join(finding.ids)} ({finding.severity or 'no severity'}, fix: {finding.has_fix})"
        )
    for finding in result.failing:
        print(
            f"FAIL     {finding.source}: {finding.package} {', '.join(finding.ids)} ({finding.severity or 'no severity'}) {finding.title}"
        )
    print(
        f"{len(result.failing)} failing, {len(result.ignored)} ignored, {len(result.other)} below the gate"
    )
    return 1 if result.failing else 0


if __name__ == "__main__":
    sys.exit(main())
