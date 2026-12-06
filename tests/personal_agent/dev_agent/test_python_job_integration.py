# ruff: noqa: D101, D102, D103
"""A whole ``python`` job through the real supervisor and pipeline (ADR-0159 A3.4, A3.5; FRE-1827).

The supervisor and the pipeline are real, on the test stack (:5433). GitHub is local bare repos, R2
is in memory, and the containers are fakes. The real containers are in
``test_python_check_live.py``. Apply migrations 0039 to 0045 to the test stack first.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from personal_agent.dev_agent import repo_pipeline
from personal_agent.dev_agent.python_check import PYTHON_STEPS
from personal_agent.exceptions import DevAgentLaunchError

from .conftest import MakeJob
from .delivery_fakes import Delivery, FakePythonChecker, Seed, wait_end

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PYPROJECT = (
    '[project]\nname = "prog"\nversion = "0.1.0"\n\n[project.scripts]\nprog = "prog.cli:main"\n'
)
GOOD_FILES = {
    "pyproject.toml": PYPROJECT,
    "uv.lock": "version = 1\n",
    "src/prog/__init__.py": "",
    "src/prog/cli.py": "def main():\n    return 0\n",
    "tests/test_cli.py": "from prog.cli import main\n\n\ndef test_main():\n    assert main() == 0\n",
    # The files that must never reach the fetch container.
    "vendor/evil/setup.py": "open('/env/MARKER', 'w').write('ran')\n",
}


def names_of(tar_bytes: bytes) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
        return sorted(tar.getnames())


async def run_job(
    delivery: Delivery, make_job: MakeJob, checker: FakePythonChecker, seed: Seed | None = None
) -> tuple[object, dict[str, object]]:
    job = await delivery.job(make_job, seed or Seed(None, files=GOOD_FILES), kind="python")
    sup = delivery.supervisor("sup-a", checker)  # type: ignore[arg-type]
    await sup.scan_once()
    await wait_end(sup)
    row = await delivery.pool.fetchrow(
        "SELECT state, failure_reason, kind, repo, result_commit, result_artifact_id, "
        "main_moved, check_result FROM dev_jobs WHERE id = $1",
        job.id,
    )
    return job, dict(row)


class TestAPassingPythonJob:
    async def test_it_moves_main_and_publishes_no_artifact(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        """A3.5: main moves by fast-forward, no artifact, no R2 object, no artifact event."""
        checker = FakePythonChecker()
        job, row = await run_job(delivery, make_job, checker)

        assert (row["state"], row["failure_reason"], row["kind"]) == ("succeeded", None, "python")
        assert row["result_artifact_id"] is None
        assert row["main_moved"] is True
        assert delivery.host.ref(str(row["repo"]), "refs/heads/main") == row["result_commit"]
        assert await delivery.artifact_rows(job.user_id) == []  # type: ignore[attr-defined]
        assert delivery.r2.objects == {} and delivery.r2.puts == 0
        assert delivery.events == []
        assert checker.ran == ["fetch", "import", "entry_points", "repo_tests"]

    async def test_the_job_starts_from_the_python_template_not_the_page_template(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        checker = FakePythonChecker()
        _, row = await run_job(delivery, make_job, checker)
        repo = str(row["repo"])
        base_files = delivery.host.blob(repo, "main~1:AGENTS.md").decode()
        assert "uv" in base_files and "Playwright" not in base_files
        pyproject = delivery.host.blob(repo, "main~1:pyproject.toml").decode()
        assert "[dependency-groups]" in pyproject and "pytest" in pyproject
        assert delivery.host.blob(repo, "main~1:uv.lock")

    async def test_the_stored_result_has_four_steps_and_both_image_digests(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        """AC-4: the check result stores the image digests."""
        checker = FakePythonChecker(
            image_id="sha256:" + "1" * 64, fetch_image_id="sha256:" + "2" * 64
        )
        _, row = await run_job(delivery, make_job, checker)
        stored = json.loads(str(row["check_result"]))
        assert stored["passed"] is True and stored["kind"] == "python"
        assert [s["name"] for s in stored["steps"]] == list(PYTHON_STEPS)
        assert stored["image_digest"] == "sha256:" + "1" * 64
        assert stored["fetch_image_digest"] == "sha256:" + "2" * 64

    async def test_no_dist_page_is_needed(self, delivery: Delivery, make_job: MakeJob) -> None:
        """The page rule of D8.8.3 applies to a page job only: no ``dist/index.html`` here."""
        _, row = await run_job(delivery, make_job, FakePythonChecker())
        assert row["state"] == "succeeded"
        with pytest.raises(Exception):  # noqa: B017, PT011 — git cat-file fails: no such blob
            delivery.host.blob(str(row["repo"]), f"{row['result_commit']}:dist/index.html")


class TestWhatTheFetchContainerReceives:
    async def test_only_pyproject_and_the_lock_of_the_result_commit(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        """AC-1 (marker): a repo with a path dependency's ``setup.py`` sends only two files."""
        checker = FakePythonChecker()
        job, _ = await run_job(delivery, make_job, checker)
        sent = checker.fetch_inputs[job.id]  # type: ignore[attr-defined]
        assert names_of(sent) == ["pyproject.toml", "uv.lock"]
        with tarfile.open(fileobj=io.BytesIO(sent)) as tar:
            member = tar.extractfile("pyproject.toml")
            assert member is not None and member.read() == PYPROJECT.encode()

    async def test_the_check_containers_get_the_whole_committed_tree(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        checker = FakePythonChecker()
        job, _ = await run_job(delivery, make_job, checker)
        found = names_of(checker.repos[job.id])  # type: ignore[attr-defined]
        assert set(GOOD_FILES) <= set(found)
        assert "AGENTS.md" in found


class TestAFailingPythonJob:
    @pytest.mark.parametrize("step", PYTHON_STEPS)
    async def test_a_failed_step_ends_failed_check_and_main_stays(
        self, delivery: Delivery, make_job: MakeJob, step: str
    ) -> None:
        checker = FakePythonChecker(failing=frozenset({step}))
        job, row = await run_job(delivery, make_job, checker)

        assert (row["state"], row["failure_reason"]) == ("failed_check", "check_failed")
        assert row["main_moved"] is None
        repo = str(row["repo"])
        assert delivery.host.ref(repo, "refs/heads/main") != row["result_commit"]
        # The work is kept on its branch (A2.3).
        assert delivery.host.ref(repo, f"refs/heads/job/{job.id}") == row["result_commit"]  # type: ignore[attr-defined]
        stored = json.loads(str(row["check_result"]))
        assert stored["passed"] is False
        assert {s["name"] for s in stored["steps"] if not s["passed"]} >= {step}
        assert await delivery.artifact_rows(job.user_id) == []  # type: ignore[attr-defined]

    async def test_a_failed_fetch_runs_no_step_and_says_so(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        checker = FakePythonChecker(failing=frozenset({"fetch"}))
        _, row = await run_job(delivery, make_job, checker)
        stored = json.loads(str(row["check_result"]))
        assert checker.ran == ["fetch"]
        assert stored["steps"][0]["messages"][-1].startswith("error: no binary distribution")
        assert all("not run" in s["messages"][0] for s in stored["steps"][1:])
        assert stored["image_digest"].startswith("sha256:")

    async def test_every_step_runs_after_a_failed_import(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        checker = FakePythonChecker(failing=frozenset({"import"}))
        await run_job(delivery, make_job, checker)
        assert checker.ran == ["fetch", "import", "entry_points", "repo_tests"]

    async def test_a_file_name_with_a_backslash_fails_the_check_not_the_job(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        """Review NOTE 2a: a path that the tar refuses is a problem of the repo, not of the check."""
        checker = FakePythonChecker()
        seed = Seed(None, files={**GOOD_FILES, "src/prog/we\\ird.py": "x = 1\n"})
        _, row = await run_job(delivery, make_job, checker, seed)
        assert (row["state"], row["failure_reason"]) == ("failed_check", "check_failed")
        stored = json.loads(str(row["check_result"]))
        assert stored["passed"] is False and checker.ran == []
        assert "we" in stored["steps"][0]["messages"][0]

    async def test_a_nul_byte_in_a_steps_output_does_not_end_the_job_in_error(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        """Review NOTE 2b: the stored result is valid for jsonb, and the job passes."""
        checker = FakePythonChecker(nul_in_output=True)
        _, row = await run_job(delivery, make_job, checker)
        assert (row["state"], row["failure_reason"]) == ("succeeded", None)
        assert "\\u0000" not in str(row["check_result"])

    async def test_a_check_that_cannot_run_ends_failed_and_cleans_up(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        checker = FakePythonChecker(fail=DevAgentLaunchError("seeded: docker is down"))
        job, row = await run_job(delivery, make_job, checker)
        assert (row["state"], row["failure_reason"]) == ("failed", "check_unavailable")
        assert checker.removed == [job.id]  # type: ignore[attr-defined]

    async def test_the_check_resources_are_removed_after_a_normal_run(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        checker = FakePythonChecker()
        job, _ = await run_job(delivery, make_job, checker)
        assert checker.removed == [job.id]  # type: ignore[attr-defined]

    async def test_a_repo_over_the_cap_fails_the_check_with_a_stored_result(
        self, delivery: Delivery, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(repo_pipeline, "MAX_REPO_FILES", 3)
        checker = FakePythonChecker()
        _, row = await run_job(delivery, make_job, checker)
        stored = json.loads(str(row["check_result"]))
        assert row["state"] == "failed_check"
        assert "cap" in stored["steps"][0]["messages"][0]
        assert checker.ran == []
        assert stored["image_digest"] is None


class TestPageJobsAreUnchanged:
    async def test_a_page_job_still_uses_the_page_check_and_publishes(
        self, delivery: Delivery, make_job: MakeJob
    ) -> None:
        from .delivery_fakes import FakeChecker

        job = await delivery.job(make_job, Seed("<!doctype html><title>p</title>"))
        sup = delivery.supervisor("sup-a", FakeChecker())
        await sup.scan_once()
        await wait_end(sup)
        row = await delivery.row(job.id)
        assert row["state"] == "succeeded" and row["result_artifact_id"] is not None


def test_the_python_template_is_a_uv_project_with_a_lock_and_no_test() -> None:
    root = Path(repo_pipeline.DEFAULT_PYTHON_TEMPLATE_DIR)
    assert (root / "pyproject.toml").is_file() and (root / "uv.lock").is_file()
    assert (root / "AGENTS.md").is_file()
    assert [p.name for p in (root / "tests").iterdir()] == [".gitkeep"], "no test: it must fail"


@pytest.mark.parametrize(
    "template", [repo_pipeline.DEFAULT_TEMPLATE_DIR, repo_pipeline.DEFAULT_PYTHON_TEMPLATE_DIR]
)
def test_every_agents_md_requires_tests_and_a_validation_run(template: Path) -> None:
    """A3.2: each kind's AGENTS.md says that tests and a validation run come before the end."""
    text = (Path(template) / "AGENTS.md").read_text().lower()
    assert "test" in text and "(required)" in text
    assert "run" in text and ("validation" in text or "test loop" in text)


def test_the_python_agents_md_names_the_no_install_rules() -> None:
    text = (Path(repo_pipeline.DEFAULT_PYTHON_TEMPLATE_DIR) / "AGENTS.md").read_text()
    assert "PYTHONPATH" in text and "console script by name" in text
    assert "package metadata" in text and "uv.lock" in text and "pytest" in text
