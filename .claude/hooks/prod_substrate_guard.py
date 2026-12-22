"""Judge a Bash command for a query or a load in the production Postgres or Neo4j container (FRE-1926).

``evaluate(command, cwd)`` returns a ``Verdict`` (``deny`` or ``ask``) or ``None``. ``None`` means
"say nothing": the normal permission flow decides.

Why this exists. ``.claude/settings.json`` holds a bare ``Bash`` allow rule, so a command that no
``ask`` or ``deny`` rule names runs with no prompt. ``docker exec cloud-sim-postgres psql -U agent``
is such a command, and ``agent`` is the superuser. Judging the SQL text cannot make it safe
(``select lo_create(0)``, ``select pg_reload_conf()`` and ``-U a -U b`` all read as a SELECT). So the
rule is by container, not by statement text:

* ``psql`` in the production container is denied. The one exception asks, and it is a narrow
  allowlist on the WHOLE command line: optional ``sudo``, ``docker exec`` (or the compose form)
  with ``psql`` as the direct program, connection options only, and one stdin redirect ``< FILE`` or
  ``0< FILE``, then at most ``2>&1``, ``| tail -N`` or ``| head -N``. FILE is a plain ``.sql`` file
  that git tracks under ``docker/postgres/`` and that equals its blob in HEAD. Nothing may stand
  before it: an earlier command can ``cd`` or write the file. ``psql -f`` is always denied: it
  names a path inside the container, and the container mounts no migrations.
* Neo4j has the same hole. ``cypher-shell`` in ``cloud-sim-neo4j`` (compose service ``neo4j``) is
  denied in every form, with no ask form. So are ``neo4j-admin`` subcommands that write (``database
  load``, ``import``, ``copy``, ``migrate``, and every other one except ``database info|check|dump``,
  ``server report`` and ``--version``) and an HTTP call to a ``/db/``, ``/tx`` or ``/query/v2`` path
  with ``curl`` or ``wget``. ``neo4j --version`` and ``cat`` of a log pass.
* Production reads go through ``scripts/diag/seshat-diag pg|neo4j '<query>'``.
* A target that the hook cannot resolve (``"$PG"``, a container id) gives ``ask`` when ``psql`` or a Neo4j
  client runs in it.

What counts as "a command that executes". ``role_commands.simple_commands`` reads the program and the
arguments of each simple command, so a commit message, a PR body, ``grep psql file``, a comment, or a
heredoc that writes a document never matches. This module adds the pieces that it does not follow:
``$(...)`` and backtick substitutions, ``eval``, a bundled ``-lc`` for a shell, a script that a
shell reads on stdin, and a wrapper option with a value (``sudo -u root docker ...``).

Limits. This stops mistakes. It is not a sandbox. It does not see a command that a script runs
(``harness.sh``, ``make`` targets), ``python -c`` that starts a process, ``ssh host '...'``,
a container that is addressed by a name other than
``cloud-sim-postgres``, or a psql on the host. A Neo4j query by another client (``python -c`` with the
bolt driver, ``nc``) and one that reaches the HTTP API by another tool is not matched.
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

from role_commands import _HEREDOC, _tokens, simple_commands

PROD_CONTAINER = "cloud-sim-postgres"
NEO4J_CONTAINER = "cloud-sim-neo4j"
# The service name in docker-compose.cloud.yml. The test and eval services have other names.
PROD_COMPOSE_SERVICE = "postgres"
NEO4J_COMPOSE_SERVICE = "neo4j"
MIGRATION_ROOT = "docker/postgres/"
MAX_DEPTH = 4

DENY_MESSAGE = (
    "Ad hoc SQL against the production Postgres container is denied (FRE-1926). "
    "Read with: /opt/seshat/scripts/diag/seshat-diag pg '<one query>' "
    "(docs/reference/READ_ONLY_DIAGNOSTICS.md). Try a new query shape on the test stack first "
    "(seshat-diag pg-test). A write or a schema change goes in a committed migration file under "
    "docker/postgres/migrations/. Apply it as: docker exec -i cloud-sim-postgres psql -U agent "
    "-d personal_agent -v ON_ERROR_STOP=1 < docker/postgres/migrations/NNNN_name.sql (this asks, "
    "and nothing else may stand before or around it). psql -f is denied: it names a path inside the "
    "container, and the container mounts no migrations."
)
DENY_NEO4J_MESSAGE = (
    "cypher-shell, a graph load or import, and an HTTP query inside the production Neo4j container "
    "are denied (FRE-1926). Read with: /opt/seshat/scripts/diag/seshat-diag neo4j '<one query>' "
    "(docs/reference/READ_ONLY_DIAGNOSTICS.md). Try a new query shape on the test stack first "
    "(seshat-diag neo4j-test). A repair goes in a reviewed script, or the owner types it in a shell."
)
ASK_FILE_MESSAGE = (
    "psql in the production Postgres container reads a migration file from the host: a plain .sql "
    "file that git tracks under docker/postgres/ and that equals its blob in HEAD. Confirm that this "
    "is the reviewed migration (FRE-1926)."
)
ASK_UNRESOLVED_MESSAGE = (
    "psql runs in a container that this hook cannot name (a variable, a substitution or a container "
    "id). It may be the production Postgres container. Confirm the target, or use "
    "/opt/seshat/scripts/diag/seshat-diag pg '<one query>' (FRE-1926)."
)
ASK_FAULT_MESSAGE = (
    "The production-substrate guard could not analyze this command, and the text names a "
    "production container and its client. Confirm it, or use /opt/seshat/scripts/diag/seshat-diag "
    "(pg or neo4j) '<one query>' (FRE-1926)."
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
_DENY_NEO4J = Verdict("deny", DENY_NEO4J_MESSAGE)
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


_WRAPPERS = {
    "sudo",
    "env",
    "nice",
    "nohup",
    "timeout",
    "time",
    "xargs",
    "setsid",
    "ionice",
    "stdbuf",
    "flock",
}


def _wrapped_docker(text: str) -> Iterator[list[str]]:
    """Yield ``docker ...`` after a wrapper whose own options take a value (``sudo -u root``, ``env -C d``).

    ``role_commands.simple_commands`` skips an option of a wrapper but not that option's value, so it
    reads the value as the program. This scans each command that starts with a wrapper for a ``docker``
    word. It over-matches unquoted prose after a wrapper, which is the safe direction here.
    """
    words: list[str] = []
    for token in [*_tokens(text), ";"]:
        if token and set(token) <= set("();<>|&") and "<" not in token and ">" not in token:
            if words and words[0] in _WRAPPERS:
                for start, word in enumerate(words[1:], 1):
                    if _base(word) in {"docker", "docker-compose"}:
                        yield words[start:]
                        break
            words = []
        else:
            words.append(token)


def _commands(text: str, depth: int = 0) -> Iterator[list[str]]:
    """Yield the words of every command that ``text`` runs, including nested ones."""
    if depth > MAX_DEPTH:
        return
    # Bash drops the heredoc bodies before it reads a substitution, and so does this.
    flat, inner = _split_substitutions(_HEREDOC.sub(r" \3\n", text))
    for _assignments, words in simple_commands(flat):
        yield words
        program = _base(words[0])
        if program in _SHELLS or program in _SU:
            script = _shell_script(words)
            if script is not None:
                yield from _commands(script, depth + 1)
        elif program == "eval":
            yield from _commands(" ".join(words[1:]), depth + 1)
    yield from _wrapped_docker(flat)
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


def _programs_in(inside: Sequence[str]) -> Iterator[tuple[str, list[str]]]:
    """Yield ``(program, arguments)`` for each command that the command inside a container runs.

    A shell script (``sh -c '...'``), a prefix (``env``, ``exec``) and a user switch (``gosu``) are
    followed, so ``sh -c 'exec cypher-shell -u "${NEO4J_AUTH%%/*}" ...'`` reads as ``cypher-shell``.
    """
    for words in _commands(shlex.join(inside), 1):
        candidates = words if words[0] in _EXTRA_WRAPPERS else words[:1]
        for start, word in enumerate(candidates):
            yield _base(word), words[start + 1 :]
            if _base(word) in {"psql", "cypher-shell", "neo4j-admin", "curl", "wget"}:
                break


# `neo4j-admin` subcommands that do not write the database or the server. Every other one is denied.
_NEO4J_ADMIN_READ_ONLY = {
    ("database", "info"), ("database", "check"), ("database", "dump"), ("server", "report"),
    ("--version",), ("version",), ("--help",), ("help",),
}  # fmt: skip
# A Neo4j HTTP API path: a transaction, a database, a v2 query.
_NEO4J_HTTP_PATH = re.compile(r"/db/|/tx(?:/|$)|/query/v2")


def _judge_neo4j(program: str, args: Sequence[str]) -> Verdict | None:
    """Judge one command that runs in the production Neo4j container."""
    if program == "cypher-shell":
        return _DENY_NEO4J
    if program == "neo4j-admin":
        words = tuple(a for a in args if not a.startswith("-") or a in {"--version", "--help"})
        return (
            None
            if words[:2] in _NEO4J_ADMIN_READ_ONLY or words[:1] in _NEO4J_ADMIN_READ_ONLY
            else _DENY_NEO4J
        )
    if program in {"curl", "wget"} and any(_NEO4J_HTTP_PATH.search(arg) for arg in args):
        return _DENY_NEO4J
    return None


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


def _judge_psql(args: Sequence[str]) -> Verdict | None:
    """Judge one ``psql`` that runs in the production container: deny, unless no SQL can run.

    ``psql -l`` and ``--version`` run no SQL. Every other form is denied here. The one form that asks
    is decided on the whole command line by ``_is_exact_migration_command``.
    """
    if list(args) in (["-l"], ["--list"], ["-V"], ["--version"], ["-?"], ["--help"]):
        return None
    return _DENY


_ASK_CHARACTERS = re.compile(r"[A-Za-z0-9_./=: |<>&-]+")
_ASK_FLAGS = {"-X", "-q", "-1", "--single-transaction", "--quiet", "--no-psqlrc"}
# The user and the database only. -h and -p would point psql at another server.
_ASK_LONG_OPTIONS = {"--username": "-U", "--dbname": "-d"}
_ASK_EXEC_FLAGS = {"-i", "-t", "-it", "-ti", "-T", "--interactive", "--tty", "--no-TTY"}
_ASK_VALUE = re.compile(r"[A-Za-z0-9_.:][A-Za-z0-9_.:-]*")
_ASK_COUNT = re.compile(r"-\d+|-n\d+")


def _connection_options_only(args: Sequence[str]) -> bool:
    """True when ``args`` hold connection options and nothing else (no SQL source, no variable)."""
    short_options = set(_ASK_LONG_OPTIONS.values())
    seen: set[str] = set()
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg in _ASK_FLAGS:
            continue
        name, equals, value = arg.partition("=")
        if arg in short_options or arg in _ASK_LONG_OPTIONS or arg == "-v":
            name = _ASK_LONG_OPTIONS.get(arg, arg)
            value = args[i] if i < len(args) else ""
            i += 1
        elif name in _ASK_LONG_OPTIONS and equals:
            name = _ASK_LONG_OPTIONS[name]
        elif arg[:2] in short_options | {"-v"} and len(arg) > 2 and arg[1] != "-":
            name, value = arg[:2], arg[2:]
        else:
            return False  # a positional, -c, -f, -o, -L, an unknown flag
        valid = value == "ON_ERROR_STOP=1" if name == "-v" else bool(_ASK_VALUE.fullmatch(value))
        if name in seen or not valid:
            return False
        seen.add(name)
    return True


def _output_filter_only(tail: Sequence[str]) -> bool:
    """True when ``tail`` is empty or ``2>&1``, ``| tail -N``, ``| head -N``, or ``2>&1`` and one of them."""
    rest = list(tail)
    if rest[:3] == ["2", ">&", "1"]:
        rest = rest[3:]
    if not rest:
        return True
    if len(rest) < 3 or rest[0] != "|" or rest[1] not in {"tail", "head"}:
        return False
    count = rest[2:]
    return (len(count) == 1 and bool(_ASK_COUNT.fullmatch(count[0]))) or (
        len(count) == 2 and count[0] == "-n" and count[1].isdigit()
    )


def _is_exact_migration_command(command: str, cwd: str | None) -> bool:
    """True when the whole command line is one psql in the production container that reads a file.

    This is the only form that asks. The command line is exactly: optional ``sudo``, then
    ``docker exec [-i|-t|-T] cloud-sim-postgres psql [connection options] < FILE`` (or ``0< FILE``),
    or the compose form ``docker compose [-f docker-compose.cloud.yml] exec postgres ...``, and then
    at most an output filter. Nothing may stand before it (no ``cd``, no earlier command, no env
    prefix), because an earlier command can change the directory or write the file. No wrapper, no
    quote, no variable, no substitution and no second redirect, because each hides where the input
    comes from. FILE must be a committed migration (``_is_committed_migration``). ``psql -f`` never
    asks: it names a path inside the container, and the container mounts no migrations.
    """
    if not _ASK_CHARACTERS.fullmatch(
        command
    ):  # no quote, backslash, $, backtick, newline, ; ( ) * ? ~
        return False
    tokens = _tokens(command)
    punctuation = [i for i, token in enumerate(tokens) if set(token) <= set("();<>|&")]
    if not punctuation or tokens[punctuation[0]] != "<":
        return False
    at = punctuation[0]
    head, file, tail = tokens[:at], tokens[at + 1 : at + 2], tokens[at + 2 :]
    if len(file) != 1 or not _output_filter_only(tail) or "<" in tail:
        return False
    if head[-1:] == ["0"]:
        head = head[:-1]
    if head[:1] == ["sudo"]:
        head = head[1:]
    compose = False
    if head[:1] == ["docker-compose"]:
        compose, head = True, head[1:]
    elif head[:2] == ["docker", "compose"]:
        compose, head = True, head[2:]
    elif head[:2] == ["docker", "exec"]:
        head = head[1:]
    else:
        return False
    if compose and head[:2] == ["-f", "docker-compose.cloud.yml"]:
        head = head[2:]
    if head[:1] != ["exec"]:
        return False
    head = head[1:]
    while head[:1] and head[0] in _ASK_EXEC_FLAGS:
        head = head[1:]
    expected = PROD_COMPOSE_SERVICE if compose else PROD_CONTAINER
    if head[:2] != [expected, "psql"] or not _connection_options_only(head[2:]):
        return False
    return _is_committed_migration(file[0], cwd)


def _findings(command: str, cwd: str | None) -> Iterator[Verdict]:
    for words in _commands(command):
        target = _exec_target(words)
        if target is None:
            continue
        name, inside, compose = target
        postgres = name == (PROD_COMPOSE_SERVICE if compose else PROD_CONTAINER)
        neo4j = name == (NEO4J_COMPOSE_SERVICE if compose else NEO4J_CONTAINER)
        unresolved = (
            "$" in name or "`" in name or (not compose and bool(_CONTAINER_ID.fullmatch(name)))
        )
        if not (postgres or neo4j or unresolved):
            continue
        for program, args in _programs_in(inside):
            verdicts = []
            if postgres or unresolved:
                verdicts.append(_judge_psql(args) if program == "psql" else None)
            if neo4j or unresolved:
                verdicts.append(_judge_neo4j(program, args))
            for verdict in verdicts:
                if verdict is not None:
                    yield verdict if not unresolved else _ASK_UNRESOLVED


def evaluate(command: str, cwd: str | None = None) -> Verdict | None:
    """Return ``deny`` or ``ask`` for SQL in the production container, else ``None``.

    The worst verdict wins, so one denied segment denies the whole command.

    Args:
        command: The Bash command from the hook payload.
        cwd: The working directory of the session, to resolve a relative migration path.

    Returns:
        A ``Verdict``, or ``None`` when the command does not run psql in the production container.
    """
    found = set(_findings(command, cwd))
    if found == {_DENY} and _is_exact_migration_command(command, cwd):
        return _ASK_FILE
    for verdict in (_DENY, _DENY_NEO4J, _ASK_FILE, _ASK_UNRESOLVED):
        if verdict in found:
            return verdict
    return None


def fallback(command: str) -> Verdict | None:
    """Judge a command after ``evaluate`` raised an unexpected error.

    Fail open for a command that cannot be the target (nothing to block, and an error must not stop
    every Bash call). Ask when the raw text names a production container and its client: ``psql`` in
    ``cloud-sim-postgres``, ``cypher-shell`` or ``neo4j-admin`` in ``cloud-sim-neo4j``.
    """
    if re.search(r"cloud-sim-postgres(?![\w-])", command) and "psql" in command:
        return Verdict("ask", ASK_FAULT_MESSAGE)
    if re.search(r"cloud-sim-neo4j(?![\w-])", command) and re.search(
        r"cypher-shell|neo4j-admin|/db/", command
    ):
        return Verdict("ask", ASK_FAULT_MESSAGE)
    return None
