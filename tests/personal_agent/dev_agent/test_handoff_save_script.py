# ruff: noqa: D101, D102
"""The save step of ``handoff-bundle.sh`` (ADR-0159 Amendment 1, A2; FRE-1822).

The script runs here on plain folders, with its three paths moved by environment variables. It
runs the same git plumbing as in the handoff container. What this cannot show (the read-only
mount, user 10001, the 64 MB tmpfs, the image's own shell) is shown by ``test_repo_live.py`` against
a built handoff image.

Host git: the version on the machine that runs the test. The handoff image has the git of its
Debian release.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from personal_agent.dev_agent.save_policy import (
    MAX_SAVE_FILE_BYTES,
    MAX_SAVE_FILES,
    MAX_SAVE_TOTAL_BYTES,
    SAVE_EXCLUDE_ANY_DEPTH,
    SAVE_EXCLUDE_ROOT,
)

SCRIPT = Path(__file__).resolve().parents[3] / "docker" / "dev-agent" / "handoff-bundle.sh"
BRANCH = "job/11111111-2222-3333-4444-555555555555"
MIB = 1024 * 1024

EXIT_NOTHING_TO_SAVE = 10
EXIT_TOO_LARGE = 12


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    out = subprocess.run(
        ["git", "-c", "user.name=agent", "-c", "user.email=a@a", *args],
        cwd=cwd,
        capture_output=True,
        check=False,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
    )
    if check and out.returncode != 0:
        raise AssertionError(out.stderr.decode())
    return out.stdout.decode()


@dataclass
class Box:
    """One workspace, one output folder and one clean-repo path."""

    root: Path

    @property
    def ws(self) -> Path:
        return self.root / "workspace"

    @property
    def out(self) -> Path:
        return self.root / "out"

    @property
    def clean(self) -> Path:
        return self.root / "clean.git"

    def run(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        self.out.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "HANDOFF_WORKSPACE": str(self.ws),
            "HANDOFF_OUT": str(self.out),
            "HANDOFF_CLEAN": str(self.clean),
        }
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True)

    def save(self) -> subprocess.CompletedProcess[bytes]:
        return self.run("--save", BRANCH)

    def saved_head(self) -> str:
        listing = _git(self.root, "bundle", "list-heads", str(self.out / "save.bundle"))
        return listing.split()[0]

    def saved_tree(self) -> dict[str, str]:
        """Path to ``mode`` for every entry of the save commit, read from the bundle."""
        scratch = self.root / "read"
        _git(self.root, "init", "-q", "--bare", str(scratch))
        _git(scratch, "fetch", "-q", str(self.out / "save.bundle"), f"+refs/heads/{BRANCH}:refs/x")
        listing = _git(scratch, "ls-tree", "-r", "-z", "refs/x")
        entries: dict[str, str] = {}
        for item in listing.split("\0"):
            if item:
                meta, _, path = item.partition("\t")
                entries[path] = meta.split()[0]
        return entries

    def saved_blob(self, path: str) -> bytes:
        scratch = self.root / "read"
        if not scratch.exists():
            self.saved_tree()
        return subprocess.run(
            ["git", "-C", str(scratch), "cat-file", "blob", f"refs/x:{path}"],
            capture_output=True,
            check=True,
        ).stdout

    def saved_parents(self) -> list[str]:
        scratch = self.root / "read"
        return _git(scratch, "rev-list", "--parents", "-n1", "refs/x").split()[1:]


@pytest.fixture
def box(tmp_path: Path) -> Box:
    """A workspace on ``BRANCH`` with one commit: README, src/app.py, old.txt."""
    b = Box(tmp_path)
    b.ws.mkdir()
    _git(b.ws, "init", "-q", "-b", BRANCH)
    (b.ws / "README").write_text("one\n")
    (b.ws / "old.txt").write_text("old\n")
    (b.ws / "src").mkdir()
    (b.ws / "src" / "app.py").write_text("print(1)\n")
    _git(b.ws, "add", "-A")
    _git(b.ws, "commit", "-qm", "base")
    return b


def _head(b: Box) -> str:
    return _git(b.ws, "rev-parse", "HEAD").strip()


class TestSaveContent:
    def test_uncommitted_new_changed_and_deleted_files_are_saved(self, box: Box) -> None:
        (box.ws / "README").write_text("two\n")
        (box.ws / "new.py").write_text("x = 1\n")
        (box.ws / "src" / "more.py").write_text("y = 2\n")
        (box.ws / "old.txt").unlink()
        done = box.save()
        assert done.returncode == 0, done.stderr.decode()
        tree = box.saved_tree()
        assert set(tree) == {"README", "new.py", "src/app.py", "src/more.py"}
        assert box.saved_blob("README") == b"two\n"
        assert box.saved_parents() == [_head(box)]

    def test_an_executable_file_keeps_its_mode(self, box: Box) -> None:
        run = box.ws / "run.sh"
        run.write_text("#!/bin/sh\n")
        run.chmod(0o755)
        (box.ws / "plain.txt").write_text("p\n")
        assert box.save().returncode == 0
        tree = box.saved_tree()
        assert tree["run.sh"] == "100755"
        assert tree["plain.txt"] == "100644"

    def test_the_bundle_of_the_last_commit_is_still_written_by_the_old_call(self, box: Box) -> None:
        (box.ws / "new.py").write_text("x\n")
        done = box.run(BRANCH)
        assert done.returncode == 0, done.stderr.decode()
        assert (box.out / "job.bundle").is_file()
        assert not (box.out / "save.bundle").exists()

    def test_nothing_uncommitted_means_no_save_commit(self, box: Box) -> None:
        done = box.save()
        assert done.returncode == EXIT_NOTHING_TO_SAVE
        assert not (box.out / "save.bundle").exists()

    def test_a_path_with_a_newline_is_left_out(self, box: Box) -> None:
        (box.ws / "bad\nname.txt").write_text("b\n")
        (box.ws / "good.txt").write_text("g\n")
        assert box.save().returncode == 0
        assert "good.txt" in box.saved_tree()
        assert not [p for p in box.saved_tree() if "\n" in p]


class TestSaveHostileNames:
    """A name must never make the save read another file (review finding B1)."""

    def test_a_name_in_double_quotes_is_saved_as_itself_and_never_as_another_file(
        self, box: Box
    ) -> None:
        (box.ws / "notes").write_text("the plain file\n")
        (box.ws / '"notes".md').write_text("the quoted name\n")
        assert box.save().returncode == 0
        tree = box.saved_tree()
        assert box.saved_blob("notes") == b"the plain file\n"
        assert box.saved_blob('"notes".md') == b"the quoted name\n"
        assert set(tree) >= {"notes", '"notes".md'}

    def test_a_name_with_octal_escapes_is_not_unquoted(self, box: Box) -> None:
        (box.ws / "a").write_text("plain a\n")
        (box.ws / '"\\141"').write_text("literal backslash name\n")
        assert box.save().returncode == 0
        assert box.saved_blob("a") == b"plain a\n"
        assert box.saved_blob('"\\141"') == b"literal backslash name\n"

    def test_a_name_with_no_closing_quote_is_saved_as_itself(self, box: Box) -> None:
        (box.ws / '"open').write_text("no end\n")
        (box.ws / "good.txt").write_text("g\n")
        assert box.save().returncode == 0
        assert box.saved_blob('"open') == b"no end\n"
        assert box.saved_blob("good.txt") == b"g\n"

    def test_a_folder_named_by_a_quote_cannot_reach_a_path_outside_the_workspace(
        self, box: Box, tmp_path: Path
    ) -> None:
        outside = tmp_path / "secret.txt"
        outside.write_text("OUTSIDE\n")
        (box.ws / '"' / "etc").mkdir(parents=True)
        (box.ws / '"' / "etc" / 'passwd"').write_text("inside\n")
        assert box.save().returncode == 0
        assert box.saved_blob('"/etc/passwd"') == b"inside\n"

    def test_a_link_cannot_be_read_through_a_quoted_name(self, box: Box, tmp_path: Path) -> None:
        secret = tmp_path / "secret.txt"
        secret.write_text("OUTSIDE\n")
        (box.ws / "lnk").symlink_to(secret)
        (box.ws / '"lnk"').write_text("own bytes\n")
        assert box.save().returncode == 0
        assert "lnk" not in box.saved_tree()
        assert box.saved_blob('"lnk"') == b"own bytes\n"
        for path in box.saved_tree():
            assert box.saved_blob(path) != b"OUTSIDE\n", path


class TestOneBadNameDoesNotFailTheSave:
    """A name that git refuses is left out, like a name with a newline (review finding N1)."""

    @pytest.mark.parametrize("bad", [".GIT/x", "git~1/x", "dir/.git /y", "name\r"])
    def test_the_refused_path_is_left_out_and_the_rest_is_saved(self, box: Box, bad: str) -> None:
        target = box.ws / bad
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("refused\n")
        (box.ws / "good.txt").write_text("g\n")
        done = box.save()
        assert done.returncode == 0, done.stderr.decode()
        tree = box.saved_tree()
        assert box.saved_blob("good.txt") == b"g\n"
        assert bad not in tree
        assert not [p for p in tree if p.lower().startswith((".git/", "git~1"))]


class TestSaveExclusions:
    def test_no_excluded_path_link_nested_repo_or_big_file_is_saved(self, box: Box) -> None:
        ws = box.ws
        (ws / "keep.py").write_text("k\n")
        (ws / "dist").mkdir()
        (ws / "dist" / "index.html").write_text("<html>\n")
        (ws / "src" / "build").mkdir()
        (ws / "src" / "build" / "tool.py").write_text("t\n")
        for folder in (
            "node_modules/pkg",
            ".venv/lib",
            "src/__pycache__",
            ".cache/uv",
            ".uv-cache/wheels",
            ".npm/_cacache",
            "build",
            "out",
            "coverage",
            "web/node_modules/deep",
        ):
            (ws / folder).mkdir(parents=True)
            (ws / folder / "x.js").write_text("x\n")
        (ws / "vendor" / "lib").mkdir(parents=True)
        _git(ws / "vendor" / "lib", "init", "-q")
        (ws / "vendor" / "lib" / "inner.py").write_text("i\n")
        (ws / "link-to-file").symlink_to("keep.py")
        (ws / "link-to-dir").symlink_to("src")
        (ws / "src" / "dangling").symlink_to("/nowhere")
        for name, size in (("big50.bin", 51 * MIB), ("big100.bin", 101 * MIB)):
            with (ws / name).open("wb") as handle:
                handle.truncate(size)
        done = box.save()
        assert done.returncode == 0, done.stderr.decode()
        assert set(box.saved_tree()) == {
            "README",
            "old.txt",
            "keep.py",
            "dist/index.html",
            "src/app.py",
            "src/build/tool.py",
        }

    def test_a_gitignore_with_a_negation_does_not_bring_a_folder_back(self, box: Box) -> None:
        (box.ws / ".gitignore").write_text("*\n!*/\n!node_modules/\n!node_modules/**\n!.venv/**\n")
        (box.ws / "node_modules" / "pkg").mkdir(parents=True)
        (box.ws / "node_modules" / "pkg" / "i.js").write_text("n\n")
        (box.ws / ".venv").mkdir()
        (box.ws / ".venv" / "pyvenv.cfg").write_text("v\n")
        (box.ws / "keep.py").write_text("k\n")
        assert box.save().returncode == 0
        tree = box.saved_tree()
        assert "keep.py" in tree
        assert ".gitignore" in tree
        assert not [p for p in tree if p.startswith(("node_modules", ".venv"))]

    def test_a_file_at_the_per_file_limit_is_saved_and_one_byte_over_is_not(self, box: Box) -> None:
        with (box.ws / "at.bin").open("wb") as handle:
            handle.truncate(MAX_SAVE_FILE_BYTES)
        with (box.ws / "over.bin").open("wb") as handle:
            handle.truncate(MAX_SAVE_FILE_BYTES + 1)
        assert box.save().returncode == 0
        tree = box.saved_tree()
        assert "at.bin" in tree
        assert "over.bin" not in tree

    def test_a_committed_link_stays_in_the_save_tree_so_the_gateway_refuses_the_head(
        self, box: Box
    ) -> None:
        (box.ws / "committed-link").symlink_to("README")
        _git(box.ws, "add", "-A")
        _git(box.ws, "commit", "-qm", "link")
        (box.ws / "new.py").write_text("x\n")
        assert box.save().returncode == 0
        tree = box.saved_tree()
        assert tree["committed-link"] == "120000"
        assert "new.py" in tree

    def test_a_tracked_file_that_became_a_link_keeps_its_committed_content(self, box: Box) -> None:
        (box.ws / "old.txt").unlink()
        (box.ws / "old.txt").symlink_to("README")
        (box.ws / "new.py").write_text("x\n")
        assert box.save().returncode == 0
        assert box.saved_tree()["old.txt"] == "100644"
        assert box.saved_blob("old.txt") == b"old\n"


class TestSaveLimits:
    def test_a_total_over_the_limit_stops_before_any_object_is_written(self, box: Box) -> None:
        part = MAX_SAVE_TOTAL_BYTES // 2 + MIB
        for name in ("a.bin", "b.bin"):
            with (box.ws / name).open("wb") as handle:
                handle.truncate(part)
        done = box.save()
        assert done.returncode == EXIT_TOO_LARGE
        assert not (box.out / "save.bundle").exists()
        assert (
            not any((box.out / "objects").glob("??/*")) if (box.out / "objects").exists() else True
        )

    def test_a_total_at_the_limit_is_saved(self, box: Box) -> None:
        with (box.ws / "a.bin").open("wb") as handle:
            handle.truncate(MAX_SAVE_FILE_BYTES)
        with (box.ws / "b.bin").open("wb") as handle:
            handle.truncate(MAX_SAVE_TOTAL_BYTES - MAX_SAVE_FILE_BYTES - 100)
        assert box.save().returncode == 0

    def test_files_that_the_exclude_list_drops_do_not_count_toward_the_total(
        self, box: Box
    ) -> None:
        (box.ws / "node_modules").mkdir()
        for i in range(3):
            with (box.ws / "node_modules" / f"{i}.bin").open("wb") as handle:
                handle.truncate(MAX_SAVE_FILE_BYTES)
        (box.ws / "new.py").write_text("x\n")
        assert box.save().returncode == 0

    def test_too_many_files_is_too_large_too(self, box: Box) -> None:
        many = box.ws / "many"
        many.mkdir()
        for i in range(20001):
            (many / f"f{i}").write_bytes(b"")
        assert box.save().returncode == EXIT_TOO_LARGE


class TestSaveIsDeterministic:
    def test_two_saves_of_the_same_work_give_the_same_commit_id(self, box: Box) -> None:
        (box.ws / "README").write_text("two\n")
        (box.ws / "new.py").write_text("x = 1\n")
        first = box.save()
        assert first.returncode == 0
        again = Box(box.root / "second")
        again.out.mkdir(parents=True)
        again_env = {
            "PATH": os.environ["PATH"],
            "HOME": str(again.root),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "HANDOFF_WORKSPACE": str(box.ws),
            "HANDOFF_OUT": str(again.out),
            "HANDOFF_CLEAN": str(again.clean),
        }
        done = subprocess.run(
            ["bash", str(SCRIPT), "--save", BRANCH], env=again_env, capture_output=True
        )
        assert done.returncode == 0, done.stderr.decode()
        assert box.saved_head() == again.saved_head()

    def test_the_author_and_the_dates_are_fixed(self, box: Box) -> None:
        (box.ws / "new.py").write_text("x\n")
        assert box.save().returncode == 0
        box.saved_tree()
        shown = _git(box.root / "read", "log", "-1", "--format=%an|%ae|%at|%cn|%ce|%ct", "refs/x")
        assert shown.strip() == (
            "Seshat dev agent|dev-agent@seshat.invalid|946684800"
            "|Seshat dev agent|dev-agent@seshat.invalid|946684800"
        )


class TestSaveIgnoresTheAgentsGit:
    def test_attributes_and_hostile_config_change_no_byte_and_run_nothing(self, box: Box) -> None:
        marker = box.root / "PWNED"
        _git(box.ws, "config", "core.fsmonitor", f"touch {marker} #")
        _git(box.ws, "config", "filter.x.clean", f"touch {marker}; cat")
        _git(box.ws, "config", "core.hooksPath", str(box.root / "hooks"))
        (box.ws / ".gitattributes").write_text("* text eol=crlf filter=x ident\n")
        (box.ws / "lf.txt").write_bytes(b"a\nb\n$Id$\n")
        done = box.save()
        assert done.returncode == 0, done.stderr.decode()
        assert "lf.txt" in box.saved_tree()
        assert box.saved_blob("lf.txt") == b"a\nb\n$Id$\n"
        assert not marker.exists()


class TestExcludeListIsOneList:
    def test_the_script_and_the_gateway_name_the_same_folders(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        any_depth = re.search(r'^EXCLUDE_ANY_DEPTH="([^"]*)"$', text, re.MULTILINE)
        root = re.search(r'^EXCLUDE_ROOT="([^"]*)"$', text, re.MULTILINE)
        assert any_depth is not None and root is not None
        assert tuple(any_depth.group(1).split()) == SAVE_EXCLUDE_ANY_DEPTH
        assert tuple(root.group(1).split()) == SAVE_EXCLUDE_ROOT

    def test_the_script_and_the_gateway_use_the_same_limits(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        per_file = re.search(r"^MAX_FILE_BYTES=(\d+)$", text, re.MULTILINE)
        total = re.search(r"^MAX_TOTAL_BYTES=(\d+)$", text, re.MULTILINE)
        assert per_file is not None and total is not None
        assert int(per_file.group(1)) == MAX_SAVE_FILE_BYTES
        assert int(total.group(1)) == MAX_SAVE_TOTAL_BYTES

    def test_the_file_count_limit_is_the_same_in_the_script_and_the_gateway(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        count = re.search(r"^MAX_FILES=(\d+)$", text, re.MULTILINE)
        assert count is not None
        assert int(count.group(1)) == MAX_SAVE_FILES

    def test_the_uv_cache_of_the_agent_is_on_both_lists_by_its_exact_name(self) -> None:
        """FRE-1825 sets UV_CACHE_DIR=/workspace/.uv-cache. The save must never keep it."""
        from personal_agent.dev_agent.save_policy import is_excluded_path

        assert ".uv-cache" in SAVE_EXCLUDE_ANY_DEPTH
        assert (
            ".uv-cache"
            in SCRIPT.read_text(encoding="utf-8").split('EXCLUDE_ANY_DEPTH="')[1].split()
        )
        assert is_excluded_path(".uv-cache/wheels-v5/x.whl")
