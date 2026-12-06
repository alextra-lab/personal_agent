"""Telemetry of a coding-agent job: the agent's shell actions and the phase times (FRE-1831).

**Phase times.** :class:`PhaseClock` splits the time of one job run into phases. A phase starts when
the next one is entered, so the phases leave no gap: their sum is the run's wall time, and
``queued`` (the wait before the supervisor took the job) comes on top.

**Shell actions.** :func:`label_command` turns a shell command of the agent into a bounded, redacted
label (the program and, when it is a known subcommand, its first argument) and says whether the
command ran a test program. :class:`ShellLog` emits one ``dev_job_shell_action`` event for each
action and counts the job's test runs and failed test runs.

**What never leaves this module.** The command itself, its arguments, its output and every
environment assignment. A label is built from an allowlist: the program name must look like a
program, and the first argument is kept only when it is in :data:`SUBCOMMANDS`. A secret in a command
line, as an assignment (``TOKEN=x pytest``), a flag value or a bare argument, is dropped, not masked.
"""

from __future__ import annotations

import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import structlog

log = structlog.get_logger(__name__)

#: The longest label, in characters.
MAX_LABEL = 96
#: How many segments of a compound command appear in its label.
MAX_SEGMENTS = 4
#: The most characters of a command that are read. A longer command is cut, never kept.
MAX_COMMAND_CHARS = 4096

_PROGRAM = re.compile(r"[A-Za-z][A-Za-z0-9_.+-]{0,31}")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
#: Words that run another program. The label names the program that they run.
_WRAPPERS = frozenset({"env", "time", "command", "nohup", "exec", "sudo", "timeout"})

#: The first arguments that a label keeps. Anything else is dropped, so a secret passed as the
#: first argument never reaches an event.
SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "run", "test", "tests", "check", "lint", "format", "fmt", "build", "install", "add",
        "remove", "sync", "lock", "init", "start", "dev", "publish", "exec", "list", "show",
        "freeze", "version", "help", "status", "diff", "log", "commit", "push", "pull", "fetch",
        "checkout", "branch", "clone", "merge", "rebase", "reset", "stash", "tag", "config",
        "-m", "-c", "-V", "-h", "--version", "--help",
    }
)  # fmt: skip

_PYTHON = re.compile(r"python(3(\.\d+)?)?")
_RUNNERS = frozenset({"uv", "uvx", "poetry", "pipx", "hatch", "pdm", "pipenv", "npx"})
_NODE_RUNNERS = frozenset({"npm", "pnpm", "yarn", "bun"})


Phase = Literal[
    "queued",
    "prepare",
    "agent_run",
    "budget_pause",
    "stop",
    "save",
    "fetch",
    "check",
    "delivery",
    "cleanup",
]
#: The phases of a job, in the order that they are stored. Every job has a value for each.
PHASES: tuple[Phase, ...] = (
    "queued",
    "prepare",
    "agent_run",
    "budget_pause",
    "stop",
    "save",
    "fetch",
    "check",
    "delivery",
    "cleanup",
)


class PhaseClock:
    """The phase times of one job run, on the process's monotonic clock.

    ``begin`` starts the run in ``prepare``. ``enter`` closes the current phase and opens the next,
    so the phases leave no gap. ``enter`` before ``begin`` does nothing: a job that a recovery took
    over (another process ran its first phases) records no partial times. ``finish`` closes the
    run and returns the seconds of every phase, 0.0 for a phase that did not happen.
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        """Create a clock that has not begun.

        Args:
            now: Returns seconds on a clock that never goes back. Not the supervisor's injectable
                clock: a test moves that one by hand, and a job's phases are real time.
        """
        self._now = now
        self._seconds: dict[Phase, float] = dict.fromkeys(PHASES, 0.0)
        self._current: Phase | None = None
        self._since = 0.0
        self._started = 0.0
        self._wall: float | None = None
        self._result: dict[str, float] | None = None

    @property
    def began(self) -> bool:
        """Whether :meth:`begin` ran."""
        return self._current is not None or self._result is not None

    def begin(self, queued_seconds: float) -> None:
        """Start the run in ``prepare``.

        Args:
            queued_seconds: How long the job waited between its creation and this start.
        """
        if self.began:
            return
        self._seconds["queued"] = max(queued_seconds, 0.0)
        self._started = self._since = self._now()
        self._current = "prepare"

    def enter(self, phase: Phase) -> None:
        """Close the current phase and open ``phase``.

        Args:
            phase: The next phase.

        Raises:
            ValueError: If ``phase`` is not one that a run can enter.
        """
        if phase not in PHASES or phase == "queued":
            raise ValueError(f"{phase!r} is not a phase that a run enters")
        if self._current is None or self._result is not None:
            return
        now = self._now()
        self._seconds[self._current] += now - self._since
        self._current, self._since = phase, now

    def finish(self) -> dict[str, float] | None:
        """Close the run and return the seconds of each phase.

        A second call returns the first result: an end that is retried keeps its numbers.

        Returns:
            The seconds, keyed by phase in :data:`PHASES` order, or ``None`` when the run never began.
        """
        if self._result is not None:
            return self._result
        if self._current is None:
            return None
        now = self._now()
        self._seconds[self._current] += now - self._since
        self._wall = now - self._started
        self._current = None
        self._result = {phase: round(self._seconds[phase], 3) for phase in PHASES}
        return self._result

    def wall_seconds(self) -> float:
        """Return the seconds from ``begin`` to ``finish`` (to now, before the finish)."""
        if self._wall is not None:
            return round(self._wall, 3)
        return round(self._now() - self._started, 3) if self.began else 0.0


@dataclass(frozen=True)
class CommandLabel:
    """The telemetry view of one shell command.

    Attributes:
        label: The bounded, redacted label.
        test_run: Whether the command ran a test program.
    """

    label: str
    test_run: bool


@dataclass(frozen=True)
class ShellTotals:
    """What a job's shell actions came to.

    Attributes:
        actions: All shell actions that ended.
        test_runs: The actions that ran a test program.
        test_failures: The test runs that ended with a non-zero exit code, or with no exit code
            (the tool itself failed).
    """

    actions: int
    test_runs: int
    test_failures: int


def _segments(command: str) -> list[list[str]] | None:
    """Split ``command`` into the argument lists of its simple commands, or ``None``.

    Operators (``&&``, ``;``, ``|``) end a segment. A redirect operator drops the word after it,
    which is a file name. Returns ``None`` when the shell syntax does not parse.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    segments: list[list[str]] = [[]]
    skip_next = False
    try:
        for token in lexer:
            if skip_next:
                skip_next = False
                continue
            if token and all(char in "();<>|&" for char in token):
                if any(char in "<>" for char in token):
                    skip_next = True
                elif segments[-1]:
                    segments.append([])
                continue
            segments[-1].append(token)
    except ValueError:
        return None
    return [s for s in segments if s]


def _program_args(words: list[str]) -> list[str]:
    """Drop leading assignments and wrapper words, so the first word is the program."""
    index = 0
    while index < len(words):
        word = words[index]
        if _ASSIGNMENT.match(word) or word in _WRAPPERS:
            index += 1
            continue
        break
    return words[index:]


def _is_test_run(program: str, args: list[str]) -> bool:
    """Whether ``program`` with ``args`` runs a test program."""
    if program in ("pytest", "py.test", "tox", "nox"):
        return True
    if _PYTHON.fullmatch(program):
        return args[:2] == ["-m", "pytest"]
    if program in _RUNNERS:
        return "pytest" in args or any(
            _PYTHON.fullmatch(word) and args[i + 1 : i + 3] == ["-m", "pytest"]
            for i, word in enumerate(args)
        )
    if program in _NODE_RUNNERS:
        return args[:1] == ["test"] or args[:2] == ["run", "test"]
    if program == "make":
        return args[:1] in (["test"], ["tests"], ["check"])
    return program == "node" and "--test" in args


def _segment_label(words: list[str]) -> tuple[str, bool] | None:
    """Return the label and the test-run flag of one segment, or ``None`` when it is empty."""
    words = _program_args(words)
    if not words:
        return None
    program = words[0].rsplit("/", 1)[-1]
    if not _PROGRAM.fullmatch(program):
        return "other", False
    args = words[1:]
    label = program
    if args and args[0] in SUBCOMMANDS:
        label = f"{program} {args[0]}"
    return label, _is_test_run(program, args)


def label_command(command: str) -> CommandLabel:
    """Return the bounded, redacted label of a shell command, and whether it ran tests.

    Args:
        command: The command line of the agent's shell action.

    Returns:
        The label (at most :data:`MAX_LABEL` characters) and the test-run flag. A command that does
        not parse gets the label ``unparsed``, and counts as a test run only if the word ``pytest``
        stands in it alone.
    """
    command = command[:MAX_COMMAND_CHARS]
    segments = _segments(command)
    if segments is None:
        return CommandLabel(
            "unparsed", re.search(r"(?<![\w-])pytest(?![\w-])", command) is not None
        )
    labels: list[str] = []
    test_run = False
    for words in segments:
        result = _segment_label(words)
        if result is None:
            continue
        if len(labels) < MAX_SEGMENTS:
            labels.append(result[0])
        test_run = test_run or result[1]
    label = "; ".join(labels) if labels else "other"
    return CommandLabel(label[:MAX_LABEL], test_run)


class ShellLog:
    """Emits an event for each shell action of the agent and keeps each job's totals.

    The totals live in memory, for the one job that runs. The supervisor reads them when the job
    ends, writes them to the job row, and forgets them.
    """

    def __init__(self) -> None:
        """Create an empty log."""
        self._totals: dict[UUID, ShellTotals] = {}

    async def record(
        self, job_id: UUID, trace_id: UUID, command: str, exit_code: int | None
    ) -> None:
        """Record one ended shell action.

        Args:
            job_id: The job.
            trace_id: The job's trace.
            command: The command line. It is labelled here and never stored or logged.
            exit_code: The exit code, or ``None`` when the tool failed before it had one.
        """
        result = label_command(command)
        failed = exit_code != 0
        before = self._totals.get(job_id, ShellTotals(0, 0, 0))
        self._totals[job_id] = ShellTotals(
            actions=before.actions + 1,
            test_runs=before.test_runs + (1 if result.test_run else 0),
            test_failures=before.test_failures + (1 if result.test_run and failed else 0),
        )
        log.info(
            "dev_job_shell_action",
            job_id=str(job_id),
            trace_id=trace_id.hex,
            command_label=result.label,
            exit_code=exit_code,
            test_run=result.test_run,
        )

    def totals(self, job_id: UUID) -> ShellTotals | None:
        """Return the job's totals, or ``None`` when no shell action of it ended."""
        return self._totals.get(job_id)

    def forget(self, job_id: UUID) -> None:
        """Drop the job's totals."""
        self._totals.pop(job_id, None)
