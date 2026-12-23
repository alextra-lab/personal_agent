"""What the save step of a dev-agent job keeps and leaves out (ADR-0159 Amendment 1, A2; FRE-1822).

``docker/dev-agent/handoff-bundle.sh`` applies these values when it saves the agent's uncommitted
work. The gateway checks the same values again on the save commit, in its own clean mirror. A test
fails if the script and this module name different folders or limits.

The lists name folders by their name, never by a pattern, and they never read the agent's
``.gitignore``. A ``!`` line in that file cannot put a folder back.
"""

from __future__ import annotations

#: Folder names that the save step leaves out at any depth: dependencies, virtual environments,
#: byte-code and tool caches (the ``uv`` and npm caches included).
SAVE_EXCLUDE_ANY_DEPTH: tuple[str, ...] = (
    "node_modules",
    ".venv",
    "__pycache__",
    ".cache",
    ".npm",
    ".uv-cache",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
)

#: Build output that the save step leaves out at the top of the workspace only. A folder of the
#: same name deeper down can be source code. ``dist/`` is never on this list: it is the page.
#: ``target`` is the output of ``cargo`` (ADR-0159 Amendment 2, B10).
SAVE_EXCLUDE_ROOT: tuple[str, ...] = (
    "build",
    "out",
    "coverage",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    "target",
)

#: A file over this size is left out. GitHub refuses a file over 100 MB.
MAX_SAVE_FILE_BYTES = 50 * 1024 * 1024
#: The save stops when the files that it would keep add up to more than this. It is the size cap of
#: a bundle, so a bundle of the saved work cannot pass the gateway's cap on its own.
MAX_SAVE_TOTAL_BYTES = 64 * 1024 * 1024
#: The save stops when it would keep more files than this.
MAX_SAVE_FILES = 20000

#: The exit status of ``handoff-bundle.sh --save`` when no file differs from the last commit.
EXIT_NOTHING_TO_SAVE = 10
#: The exit status when the files to keep pass the total size limit or the file limit.
EXIT_SAVE_TOO_LARGE = 12

#: What the job records when the save step fails (A2.2.4).
SAVE_TOO_LARGE = "save_too_large"
SAVE_FAILED = "save_failed"


def is_excluded_path(path: str) -> bool:
    """Return whether the save step leaves ``path`` out.

    Args:
        path: A path of the workspace, relative to its root, with ``/`` between names.

    Returns:
        ``True`` when a folder of the path is on an exclude list, or a ``.git`` entry is in it.
    """
    parts = path.split("/")
    if ".git" in parts:
        return True
    if parts[0] in SAVE_EXCLUDE_ROOT and len(parts) > 1:
        return True
    return any(part in SAVE_EXCLUDE_ANY_DEPTH for part in parts[:-1])
