"""Judge a Bash command for SQL that runs in the production Postgres container (FRE-1926).

``evaluate(command, cwd)`` returns a ``Verdict`` (``deny`` or ``ask``) or ``None``. ``None`` means
"say nothing": the normal permission flow decides.

Why this exists. ``.claude/settings.json`` holds a bare ``Bash`` allow rule, so a command that no
``ask`` or ``deny`` rule names runs with no prompt. ``docker exec cloud-sim-postgres psql -U agent``
is such a command, and ``agent`` is the superuser. Judging the SQL text cannot make it safe
(``select lo_create(0)``, ``select pg_reload_conf()`` and ``-U a -U b`` all read as a SELECT). So the
rule is by container, not by statement text:

* ``psql`` in the production container is denied. One exception: a single ``-f FILE``, or a single
  ``< FILE`` redirect, where FILE is a plain ``.sql`` file that git tracks under ``docker/postgres/``
  and that equals its blob in HEAD, gives ``ask``. Everything else is denied: ``-c``, ``--command``,
  a pipe, ``<<<``, a heredoc, ``<(...)``, a second input, an interactive session. The hook does not
  detect each SQL source, so a source that it does not model is denied too.
* Production reads go through ``scripts/diag/seshat-diag pg '<query>'``.
* A target that the hook cannot resolve (``"$PG"``, a container id) gives ``ask`` when ``psql`` runs
  in it.

What counts as "a command that executes". ``role_commands.simple_commands`` reads the program and the
arguments of each simple command, so a commit message, a PR body, ``grep psql file``, a comment, or a
heredoc that writes a document never matches. This module adds the pieces that it does not follow:
``$(...)`` and backtick substitutions, ``eval``, and a bundled ``-lc`` for a shell.

Limits. This stops mistakes. It is not a sandbox. It does not see a command that a script runs
(``harness.sh``, ``make`` targets), ``python -c`` that starts a process, ``ssh host '...'``,
``sudo -u USER docker ...``, a container that is addressed by a name other than
``cloud-sim-postgres``, or a psql on the host. Cypher-shell in ``cloud-sim-neo4j`` is not covered.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from role_commands import _ASSIGNMENT, _HEREDOC, _PREFIXES, _tokens, simple_commands

PROD_CONTAINER = "cloud-sim-postgres"
# The service name in docker-compose.cloud.yml. The test and eval services have other names.
PROD_COMPOSE_SERVICE = "postgres"
MIGRATION_ROOT = "docker/postgres/"
MAX_DEPTH = 4

DENY_MESSAGE = (
    "Ad hoc SQL against the production Postgres container is denied (FRE-1926). "
    "Read with: /opt/seshat/scripts/diag/seshat-diag pg '<one query>' "
    "(docs/reference/READ_ONLY_DIAGNOSTICS.md). Try a new query shape on the test stack first "
    "(seshat-diag pg-test). A write or a schema change goes in a committed migration file under "
    "docker/postgres/migrations/, and master applies it after the merge."
)
ASK_FILE_MESSAGE = (
    "psql -f in the production Postgres container with a file that git tracks under "
    "docker/postgres/. Confirm that this is a reviewed migration (FRE-1926)."
)
ASK_UNRESOLVED_MESSAGE = (
    "psql runs in a container that this hook cannot name (a variable, a substitution or a container "
    "id). It may be the production Postgres container. Confirm the target, or use "
    "/opt/seshat/scripts/diag/seshat-diag pg '<one query>' (FRE-1926)."
)
ASK_FAULT_MESSAGE = (
    "The production-Postgres guard could not analyze this command, and the text names "
    "cloud-sim-postgres and psql. Confirm it, or use /opt/seshat/scripts/diag/seshat-diag pg "
    "'<one query>' (FRE-1926)."
)

_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
_SU = {"su", "runuser"}
# Wrappers that role_commands does not strip. Used only inside the container.
_EXTRA_WRAPPERS = {"gosu", "su-exec", "nice", "setsid", "ionice", "stdbuf", "chroot"}
_DOCKER_GLOBAL_VALUE = {
    "-H", "--host", "-c", "--context", "-l", "--log-level", "--config",
    "--tlscacert", "--tlscert", "--tlskey",
}  # fmt: skip
_COMPOSE_GLOBAL_VALUE = {
    "-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--project-directory",
    "--ansi", "--parallel", "-H", "--host", "--context",
}  # fmt: skip
_EXEC_VALUE = {
    "-e",
    "--env",
    "-u",
    "--user",
    "-w",
    "--workdir",
    "--env-file",
    "--detach-keys",
    "--index",
}
# psql short options that take a value, except -c and -f, which the parser reads itself.
_PSQL_VALUE_SHORT = set("dFhLopPRTUv")
# A heredoc with its body, for a script that a shell reads on stdin (`bash <<EOF`, `cat <<EOF | bash`).
_HEREDOC_BODY = re.compile(
    r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n(.*?)^[ \t]*\2[ \t]*$", re.DOTALL | re.MULTILINE
)
_SHELL_NAME = r"(?:\S*/)?(?:bash|sh|zsh|dash|ksh)"
_ENDS_WITH_SHELL = re.compile(rf"(?:^|[\s;&|(])(?:sudo\s+)?{_SHELL_NAME}(?:\s+-\S+)*\s*$")
_PIPES_TO_SHELL = re.compile(rf"\|\s*(?:sudo\s+)?{_SHELL_NAME}\b")
# `bash <<< 'script'` and `echo 'script' | bash`.
_SHELL_FROM_STRING = re.compile(
    rf"(?:{_SHELL_NAME}\b[^\n;|&]*<<<\s*|\b(?:echo|printf)\s+(?:-\S+\s+)*)('[^']*'|\"[^\"]*\")"
    rf"(?:[^|\n;]*\|\s*(?:sudo\s+)?{_SHELL_NAME}\b)?"
)
_CONTAINER_ID = re.compile(r"[0-9a-f]{6,64}")
_SHELL_C = re.compile(r"-[A-Za-z]*c[A-Za-z]*")


@dataclass(frozen=True)
class Verdict:
    """A hook decision: ``deny`` or ``ask``, with the message for the operator."""

    decision: Literal["deny", "ask"]
    reason: str


_DENY = Verdict("deny", DENY_MESSAGE)
_ASK_FILE = Verdict("ask", ASK_FILE_MESSAGE)
_ASK_UNRESOLVED = Verdict("ask", ASK_UNRESOLVED_MESSAGE)


def _base(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _skip_options(args: Sequence[str], value_options: set[str]) -> int:
    """Return the index of the first word that is not an option or an option value."""
    short_value = {o[1] for o in value_options if len(o) == 2}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return i + 1
        if not arg.startswith("-") or arg == "-":
            return i
        if arg.startswith("--"):
            i += 2 if arg in value_options else 1
            continue
        for index, char in enumerate(arg[1:], 1):
            if char in short_value:
                i += 1 if arg[index + 1 :] else 2
                break
        else:
            i += 1
    return i


def _split_substitutions(text: str) -> tuple[str, list[str]]:
    """Replace each ``$(...)`` and backtick pair that bash would run by ``$_SUBST_``.

    Returns the flattened text and the inner texts. The flat text keeps a substitution as one word,
    so ``docker exec $(docker ps -q) psql`` still reads as a ``docker exec`` of an unknown container.
    Text in single quotes is inert and stays as it is.
    """
    flat: list[str] = []
    inner: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            flat.append(text[i : i + 2])
            i += 2
        elif char == "'":
            end = text.find("'", i + 1)
            if end < 0:
                flat.append(text[i:])
                break
            flat.append(text[i : end + 1])
            i = end + 1
        elif char == "$" and text[i + 1 : i + 2] == "(" and text[i + 2 : i + 3] != "(":
            end = _matching_paren(text, i + 2)
            if end < 0:
                flat.append(text[i:])
                break
            inner.append(text[i + 2 : end])
            flat.append("$_SUBST_")
            i = end + 1
        elif char == "`":
            end = text.find("`", i + 1)
            if end < 0:
                flat.append(text[i:])
                break
            inner.append(text[i + 1 : end])
            flat.append("$_SUBST_")
            i = end + 1
        else:
            flat.append(char)
            i += 1
    return "".join(flat), inner


def _matching_paren(text: str, start: int) -> int:
    """Return the index of the ``)`` that closes the ``(`` before ``start``, or -1."""
    depth, i = 1, start
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char in "'\"":
            end = text.find(char, i + 1)
            if end < 0:
                return -1
            i = end + 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _shell_script(words: Sequence[str]) -> str | None:
    """Return the script of ``bash -c SCRIPT`` or ``su -c SCRIPT``, also for a bundle (``-lc``)."""
    for index, word in enumerate(words[1:], 1):
        if _SHELL_C.fullmatch(word) or word == "--command":
            return words[index + 1] if index + 1 < len(words) else None
    return None


def _groups(text: str) -> list[tuple[list[str], list[tuple[str, str]]]]:
    """Split ``text`` into simple commands. Each has its words and its redirects ``(operator, target)``.

    ``role_commands.simple_commands`` drops the redirects. A ``<`` decides whether a ``psql`` in a
    container reads a committed migration file, so this keeps them.
    """
    words: list[str] = []
    redirects: list[tuple[str, str]] = []
    groups = [(words, redirects)]
    operator: str | None = None
    for token in _tokens(text):
        if token and set(token) <= set("();<>|&"):
            if "<" in token or ">" in token:
                if words and words[-1].isdigit():  # the 2 in 2>&1
                    words.pop()
                operator = token
            else:
                words, redirects, operator = [], [], None
                groups.append((words, redirects))
        elif operator is not None:
            redirects.append((operator, token))
            operator = None
        else:
            words.append(token)
    return groups


def _strip_prefix(words: Sequence[str]) -> list[str]:
    """Drop the assignments and the prefix words (``sudo``, ``env``, ``timeout 5``) before a program."""
    i = 0
    while i < len(words):
        if _ASSIGNMENT.match(words[i]):
            i += 1
        elif words[i] in _PREFIXES:
            values = _PREFIXES[words[i]]
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 1
            i += values
        else:
            break
    return list(words[i:])


def _commands(
    text: str, depth: int = 0, inherited: Sequence[tuple[str, str]] = ()
) -> Iterator[tuple[list[str], list[tuple[str, str]]]]:
    """Yield the words and the redirects of every command that ``text`` runs, including nested ones.

    ``inherited`` holds the ``<`` redirects of a shell that runs ``text`` as a ``-c`` script. A command
    in the script that has no input of its own reads them.
    """
    if depth > MAX_DEPTH:
        return
    # Bash drops the heredoc bodies before it reads a substitution, and so does this. The heredoc stays
    # as a here-string of a dummy word, so that a redirect scan still sees an input that is not a file.
    flat, inner = _split_substitutions(
        _HEREDOC.sub(lambda m: f" <<< __heredoc__ {m.group(3)}\n", text)
    )
    for raw, own in _groups(flat):
        if not raw:
            continue
        redirects = list(own)
        if not any("<" in operator for operator, _ in own):
            redirects += [r for r in inherited if "<" in r[0]]
        rest = _strip_prefix(raw)
        if rest and (_base(rest[0]) in _SHELLS or _base(rest[0]) in _SU):
            script = _shell_script(rest)
            if script is not None:
                yield from _commands(script, depth + 1, redirects)
                continue
        for _assignments, words in simple_commands(shlex.join(raw)):
            yield words, redirects
            if _base(words[0]) == "eval":
                yield from _commands(" ".join(words[1:]), depth + 1)
    for text_inside in inner:
        yield from _commands(text_inside, depth + 1)
    for script in _scripts_for_a_shell(text):
        yield from _commands(script, depth + 1)


def _scripts_for_a_shell(text: str) -> Iterator[str]:
    """Yield a script that a shell reads on stdin: a heredoc, a here-string, or an echo into a pipe."""
    for match in _HEREDOC_BODY.finditer(text):
        line_start = text.rfind("\n", 0, match.start()) + 1
        if _ENDS_WITH_SHELL.search(text[line_start : match.start()]) or _PIPES_TO_SHELL.search(
            match.group(3)
        ):
            yield match.group(4)
    for match in _SHELL_FROM_STRING.finditer(text):
        feeds_a_shell = match.group(0).startswith(("bash", "sh", "zsh", "dash", "ksh", "/")) or (
            _PIPES_TO_SHELL.search(match.group(0)) is not None
        )
        if feeds_a_shell:
            yield match.group(1)[1:-1]


def _exec_target(words: Sequence[str]) -> tuple[str, list[str], bool] | None:
    """Return ``(container or service, command in it, via compose)`` for an exec, else ``None``."""
    program, args, compose = _base(words[0]), list(words[1:]), False
    if program == "docker-compose":
        compose = True
    elif program == "docker":
        args = args[_skip_options(args, _DOCKER_GLOBAL_VALUE) :]
        verb = args[:1]
        args = args[1:]
        if verb == ["container"] and args[:1] == ["exec"]:
            verb, args = ["exec"], args[1:]
        if verb == ["compose"]:
            compose = True
        elif verb != ["exec"]:
            return None
    else:
        return None
    if compose:
        args = args[_skip_options(args, _COMPOSE_GLOBAL_VALUE) :]
        if args[:1] != ["exec"]:
            return None
        args = args[1:]
    args = args[_skip_options(args, _EXEC_VALUE) :]
    if not args:
        return None
    return args[0], args[1:], compose


def _psql_calls(inside: Sequence[str]) -> Iterator[list[str]]:
    """Yield the arguments of each ``psql`` that the command inside a container runs."""
    for words, _redirects in _commands(shlex.join(inside), 1):
        candidates = words if words[0] in _EXTRA_WRAPPERS else words[:1]
        for start, word in enumerate(candidates):
            if _base(word) == "psql":
                yield words[start + 1 :]
                break


def _is_committed_migration(path: str, cwd: str | None) -> bool:
    """True when ``path`` is a plain ``.sql`` file that git tracks under ``docker/postgres/``, as committed.

    The owner approves the committed content, so the file must equal its blob in ``HEAD``: an edited,
    staged or new file is refused. The repository is the one of the session's working directory, not
    the one that the path names, so a file in a repository that someone planted elsewhere does not
    count. A symlink is resolved first, so it cannot lead to another file.
    """
    if not path or "$" in path or "`" in path:
        return False
    try:
        base = cwd or os.getcwd()
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = Path(base) / candidate
        real = Path(os.path.realpath(candidate))  # resolves "..", and a symlink to elsewhere
        if real.suffix != ".sql" or not real.is_file():
            return False

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "-C", base, *args], capture_output=True, text=True, timeout=5, check=False
            )

        top = git("rev-parse", "--show-toplevel")
        if top.returncode != 0:
            return False
        root = top.stdout.strip()
        relative = real.relative_to(Path(os.path.realpath(root))).as_posix()
        if not relative.startswith(MIGRATION_ROOT):
            return False
        if git("ls-files", "--error-unmatch", "--", str(real)).returncode != 0:
            return False
        committed = git("rev-parse", f"HEAD:{relative}")
        on_disk = git("hash-object", "--", str(real))
        return (
            committed.returncode == 0
            and on_disk.returncode == 0
            and committed.stdout.strip() == on_disk.stdout.strip()
        )
    except Exception:  # any failure to prove "committed" means "not committed"
        return False


def _judge_psql(
    args: Sequence[str], redirects: Sequence[tuple[str, str]], cwd: str | None
) -> Verdict | None:
    """Judge one ``psql`` that runs in the production container.

    ``redirects`` are the redirects of the command line that starts it. Only a ``<`` matters here.
    """
    statements: list[str] = []
    files: list[str] = []
    informational = False
    stdin = [(operator, target) for operator, target in redirects if "<" in operator]
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            break
        if arg.startswith("--"):
            name, equals, value = arg.partition("=")
            if name in {"--command", "--file"}:
                if not equals:
                    value = args[i] if i < len(args) else ""
                    i += 1
                (statements if name == "--command" else files).append(value)
            elif name in {"--list", "--version", "--help"}:
                informational = True
            continue
        if not arg.startswith("-") or arg == "-":
            continue
        for index, char in enumerate(arg[1:], 1):
            attached = arg[index + 1 :]
            if char in "cf":
                value = attached
                if not attached:
                    value = args[i] if i < len(args) else ""
                    i += 1
                (statements if char == "c" else files).append(value)
                break
            if char in _PSQL_VALUE_SHORT:
                i += 0 if attached else 1
                break
            if char in "lV?":
                informational = True
    if statements:
        return _DENY
    if files:  # exactly one committed file, and no other input
        if len(files) == 1 and not stdin and _is_committed_migration(files[0], cwd):
            return _ASK_FILE
        return _DENY
    if stdin:  # exactly one `< file`: a heredoc, a here-string and `<(...)` are not files
        if len(stdin) == 1 and stdin[0][0] == "<" and _is_committed_migration(stdin[0][1], cwd):
            return _ASK_FILE
        return _DENY
    if informational:
        return None  # `psql -l`, `--version`: no SQL runs
    return _DENY


def _findings(command: str, cwd: str | None) -> Iterator[Verdict]:
    for words, redirects in _commands(command):
        target = _exec_target(words)
        if target is None:
            continue
        name, inside, compose = target
        production = name == (PROD_COMPOSE_SERVICE if compose else PROD_CONTAINER)
        unresolved = (
            "$" in name or "`" in name or (not compose and bool(_CONTAINER_ID.fullmatch(name)))
        )
        if not production and not unresolved:
            continue
        for args in _psql_calls(inside):
            verdict = _judge_psql(args, redirects, cwd)
            if verdict is None:
                continue
            yield verdict if production else _ASK_UNRESOLVED


def evaluate(command: str, cwd: str | None = None) -> Verdict | None:
    """Return ``deny`` or ``ask`` for SQL in the production container, else ``None``.

    The worst verdict wins, so one denied segment denies the whole command.

    Args:
        command: The Bash command from the hook payload.
        cwd: The working directory of the session, to resolve a relative ``-f`` path.

    Returns:
        A ``Verdict``, or ``None`` when the command does not run psql in the production container.
    """
    found = set(_findings(command, cwd))
    for verdict in (_DENY, _ASK_FILE, _ASK_UNRESOLVED):
        if verdict in found:
            return verdict
    return None


def fallback(command: str) -> Verdict | None:
    """Judge a command after ``evaluate`` raised an unexpected error.

    Fail open for a command that cannot be the target (nothing to block, and an error must not stop
    every Bash call). Ask when the raw text names the production container and ``psql``.
    """
    if re.search(r"cloud-sim-postgres(?![\w-])", command) and "psql" in command:
        return Verdict("ask", ASK_FAULT_MESSAGE)
    return None
