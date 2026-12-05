# ruff: noqa: D103
"""FRE-1809 AC-2: the lock-file audit fails on a seeded high advisory and passes on a clean report.

The tests use canned reports from ``pip-audit`` and ``npm audit``. A real vulnerable lock file
would raise Dependabot alerts in this public repository, so the live probe on a seeded lock file
runs outside the repository (see the pull request).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]
from scripts.check_lock_advisories import (
    IGNORE_PATH,
    Finding,
    apply_policy,
    load_ignore,
    main,
    npm_audit_findings,
    pip_audit_findings,
)


def _npm(
    severity: str, fix: object, url: str = "https://github.com/advisories/GHSA-aaaa-bbbb-cccc"
) -> dict[str, object]:
    return {
        "vulnerabilities": {
            "left-pad": {
                "name": "left-pad",
                "severity": severity,
                "fixAvailable": fix,
                "via": [{"source": 1, "title": "seeded", "url": url, "severity": severity}],
            }
        }
    }


def _pip(fix_versions: list[str]) -> dict[str, object]:
    return {
        "dependencies": [
            {
                "name": "seeded",
                "version": "1.0",
                "vulns": [
                    {
                        "id": "PYSEC-0000-1",
                        "aliases": ["GHSA-xxxx-yyyy-zzzz"],
                        "fix_versions": fix_versions,
                    }
                ],
            },
            {"name": "clean", "version": "2.0", "vulns": []},
        ]
    }


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_npm_high_or_critical_with_a_fix_fails(severity: str) -> None:
    result = apply_policy(npm_audit_findings(_npm(severity, True), "lock"), {})
    assert len(result.failing) == 1


@pytest.mark.parametrize(
    ("severity", "fix"),
    [("moderate", True), ("low", True), ("high", False), ("critical", False)],
)
def test_npm_below_the_gate_or_without_a_fix_passes(severity: str, fix: bool) -> None:
    result = apply_policy(npm_audit_findings(_npm(severity, fix), "lock"), {})
    assert result.failing == []
    assert len(result.other) == 1


def test_npm_fix_given_as_an_object_counts_as_a_fix() -> None:
    fix = {"name": "x", "version": "2.0.0", "isSemVerMajor": True}
    assert len(apply_policy(npm_audit_findings(_npm("high", fix), "lock"), {}).failing) == 1


def test_npm_transitive_entry_with_only_a_package_name_is_skipped() -> None:
    report = {"vulnerabilities": {"a": {"severity": "high", "fixAvailable": True, "via": ["b"]}}}
    assert npm_audit_findings(report, "lock") == []


def test_python_advisory_with_a_fix_fails_and_without_a_fix_passes() -> None:
    assert len(apply_policy(pip_audit_findings(_pip(["1.1"])), {}).failing) == 1
    assert apply_policy(pip_audit_findings(_pip([])), {}).failing == []


def test_clean_reports_pass() -> None:
    assert apply_policy(npm_audit_findings({"vulnerabilities": {}}, "lock"), {}).failing == []
    assert apply_policy(pip_audit_findings({"dependencies": []}), {}).failing == []


def test_the_ignore_list_matches_the_id_or_an_alias() -> None:
    by_id = apply_policy(
        npm_audit_findings(_npm("high", True), "lock"), {"GHSA-aaaa-bbbb-cccc": "reason"}
    )
    assert by_id.failing == [] and len(by_id.ignored) == 1
    by_alias = apply_policy(pip_audit_findings(_pip(["1.1"])), {"GHSA-xxxx-yyyy-zzzz": "reason"})
    assert by_alias.failing == [] and len(by_alias.ignored) == 1


def test_an_id_that_is_not_on_the_list_still_fails() -> None:
    result = apply_policy(npm_audit_findings(_npm("high", True), "lock"), {"GHSA-other": "reason"})
    assert len(result.failing) == 1


def test_finding_without_severity_and_with_a_fix_fails() -> None:
    assert Finding("s", "p", ("X",), None, True).fails_gate()
    assert not Finding("s", "p", ("X",), None, False).fails_gate()


def test_the_committed_ignore_list_is_explicit() -> None:
    load_ignore()  # raises when an entry lacks a field
    for entry in yaml.safe_load(IGNORE_PATH.read_text(encoding="utf-8"))["ignored"]:
        assert {"id", "package", "reason", "added", "decision"} <= set(entry)


def test_the_pwa_lock_has_the_fixed_dompurify() -> None:
    """GHSA-hrxw-jjj6-2g2j (high): dompurify before 3.5.0 (FRE-1809)."""
    import json

    from scripts.third_party_inventory import REPO_ROOT

    lock = json.loads((REPO_ROOT / "seshat-pwa/package-lock.json").read_text(encoding="utf-8"))
    version = tuple(
        int(p) for p in lock["packages"]["node_modules/dompurify"]["version"].split(".")
    )
    assert version >= (3, 5, 0)


def test_an_ignore_entry_without_a_decision_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "ignore.yaml"
    path.write_text("ignored:\n  - id: GHSA-x\n    package: p\n    reason: r\n    added: d\n")
    with pytest.raises(ValueError, match="decision"):
        load_ignore(path)


def test_an_ignore_file_with_an_empty_ignored_key_is_an_empty_list(tmp_path: Path) -> None:
    path = tmp_path / "ignore.yaml"
    path.write_text("ignored:\n")  # YAML reads a bare key as None
    assert load_ignore(path) == {}


@pytest.mark.parametrize(
    "text", ["ignored:\n  - id: GHSA-x\n    package: p\n", "ignored: [: bad", "- a\n- b\n"]
)
def test_a_bad_ignore_file_exits_2_with_a_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    path = tmp_path / "ignore.yaml"
    path.write_text(text)
    assert main(["--skip-python", "--npm-dir", str(tmp_path), "--ignore-file", str(path)]) == 2
    assert "ignore" in capsys.readouterr().err.lower()
