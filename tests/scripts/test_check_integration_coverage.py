# ruff: noqa: D103
"""FRE-1156: every integration test is run by CI, by the nightly run, or named in an exception.

The reconciliation (`scripts/check_integration_coverage.py`) compares the collected integration
tests with the three. These tests give it a seeded negative for each failure it must find, and
they read the real manifest and the real workflow file, without a collection.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts import check_integration_coverage as cov

REPO = Path(__file__).resolve().parents[2]


def _manifest(tmp_path: Path, text: str) -> cov.Manifest:
    path = tmp_path / "integration_coverage.toml"
    path.write_text(text)
    return cov.load_manifest(path)


GOOD = """
nightly = ["tests/db/*"]

[[exception]]
globs = ["tests/db/test_live.py"]
reason = "needs a live model"
"""


def test_a_test_in_no_run_is_uncovered(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, GOOD)
    report = cov.reconcile(
        all_ids=["tests/db/test_a.py::t", "tests/elsewhere/test_b.py::t"],
        ci_ids=[],
        nightly_ids=["tests/db/test_a.py::t"],
        manifest=manifest,
    )
    assert report.uncovered == ["tests/elsewhere/test_b.py::t"]
    assert not report.ok


def test_a_test_that_ci_runs_needs_no_other_cover(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, GOOD)
    report = cov.reconcile(
        all_ids=["tests/elsewhere/test_b.py::t"],
        ci_ids=["tests/elsewhere/test_b.py::t"],
        nightly_ids=[],
        manifest=manifest,
    )
    assert report.uncovered == []
    assert report.counts["ci"] == 1


def test_a_nightly_folder_test_that_the_nightly_run_does_not_select_is_uncovered(
    tmp_path: Path,
) -> None:
    """The folder is listed, but the marker filter removed the test: nobody runs it."""
    manifest = _manifest(tmp_path, GOOD)
    report = cov.reconcile(
        all_ids=["tests/db/test_a.py::t", "tests/db/test_c.py::needs_model"],
        ci_ids=[],
        nightly_ids=["tests/db/test_a.py::t"],
        manifest=manifest,
    )
    assert report.uncovered == ["tests/db/test_c.py::needs_model"]


def test_an_excepted_file_is_covered_and_counted_by_reason(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, GOOD)
    report = cov.reconcile(
        all_ids=["tests/db/test_live.py::t1", "tests/db/test_live.py::t2"],
        ci_ids=[],
        nightly_ids=[],
        manifest=manifest,
    )
    assert report.uncovered == []
    assert report.counts["exception: needs a live model"] == 2


def test_an_entry_that_matches_no_integration_file_is_stale(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, GOOD)
    report = cov.reconcile(
        all_ids=["tests/db/test_a.py::t"],
        ci_ids=[],
        nightly_ids=["tests/db/test_a.py::t"],
        manifest=manifest,
    )
    assert report.stale == ["tests/db/test_live.py"]
    assert not report.ok


def test_an_exception_without_a_reason_is_refused(tmp_path: Path) -> None:
    with pytest.raises(cov.ManifestError, match="reason"):
        _manifest(tmp_path, '[[exception]]\nglobs = ["tests/x.py"]\nreason = " "\n')


def test_the_nightly_files_leave_out_the_excepted_and_the_unmarked_ones(tmp_path: Path) -> None:
    (tmp_path / "tests/db").mkdir(parents=True)
    for name in ("test_a.py", "test_live.py", "helper.py"):
        (tmp_path / "tests/db" / name).write_text("pytestmark = pytest.mark.integration")
    (tmp_path / "tests/db/test_unit.py").write_text("def test_x(): ...")
    manifest = _manifest(tmp_path, GOOD)
    assert cov.nightly_files(manifest, tmp_path) == ["tests/db/test_a.py"]


def test_the_ci_expression_is_read_from_the_workflow() -> None:
    text = (REPO / ".github/workflows/ci.yml").read_text()
    expression = cov.ci_expression(text)
    assert "transport" in expression
    assert "\\" not in expression


def test_a_workflow_without_the_integration_step_is_an_error() -> None:
    with pytest.raises(cov.ManifestError, match="ci.yml"):
        cov.ci_expression("jobs: {}")


def test_the_collected_ids_are_read_from_the_quiet_listing() -> None:
    out = (
        "tests/a/test_x.py::test_one\ntests/a/test_x.py::T::test_two[a b]\n\n2/9 tests collected\n"
    )
    assert cov.parse_ids(out) == [
        "tests/a/test_x.py::test_one",
        "tests/a/test_x.py::T::test_two[a b]",
    ]


def test_the_real_manifest_loads_and_every_exception_has_a_reason() -> None:
    manifest = cov.load_manifest(REPO / "tests/integration_coverage.toml")
    assert manifest.nightly
    assert all(entry.reason for entry in manifest.exceptions)
