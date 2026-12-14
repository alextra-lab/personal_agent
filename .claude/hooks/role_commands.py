"""Classify a Bash command for the two role hooks (FRE-1798).

Usage: ``role_commands.py deploy|push`` with the PreToolUse payload on stdin. It prints the class on
line 1 and the worker's agent id on line 2 (empty for master).

It reads the program and the arguments of each simple command. Thus a commit message, a PR text or a
search that only mentions a deploy does not match. The hooks stop mistakes. They are not a sandbox.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Iterator, Sequence

_HEREDOC = re.compile(
    r"<<-?[ \t]*(['\"]?)(\w+)\1(.*?)\n.*?^[ \t]*\2[ \t]*$", re.DOTALL | re.MULTILINE
)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
# Words that can stand before a program. The value is the number of arguments that the word takes.
_PREFIXES = {
    "sudo": 0, "env": 0, "time": 0, "nohup": 0, "exec": 0, "command": 0, "xargs": 0, "flock": 1,
    "timeout": 1, "if": 0, "then": 0, "else": 0, "elif": 0, "while": 0, "until": 0, "do": 0, "!": 0,
    "{": 0,
}  # fmt: skip
_GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
_PUSH_VALUE_OPTIONS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
_COMPOSE_VALUE_OPTIONS = {"-f", "--file", "-p", "--project-name", "--profile", "--env-file"}
_SHELLS = {"bash", "sh", "zsh"}
_SHELL_VALUE_OPTIONS = {"-o", "-O", "--rcfile", "--init-file"}
_MAKE_VALUE_OPTIONS = {"-C", "--directory", "-f", "--file", "-j", "--jobs"}
_MAKE_DEPLOY = {
    "rebuild",
    "rebuild-pwa",
    "deploy",
    "build",
    "build-full",
    "harness",
    "tunnel-up",
    "tunnel-down",
}
_MAKE_READ_ONLY = {"ps", "logs", "services", "health", "help", "harness-status"}
_CONTAINER_VERBS = {"restart", "stop", "start", "rm", "kill", "rename", "update"}
_COMPOSE_VERBS = {"up", "build", "down", "create", "pull", "push", "run"} | _CONTAINER_VERBS


def _tokens(command: str) -> list[str]:
    text = command.replace("\\\n", " ")
    text = _HEREDOC.sub(r" \3\n", text).replace("\n", " ; ")
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    except ValueError:  # an open quote
        return re.sub(r"([;&|()<>]+)", r" \1 ", text).split()


def simple_commands(command: str) -> Iterator[tuple[list[str], list[str]]]:
    """Yield the assignments and the words of each simple command, without redirects and prefixes."""
    words: list[str] = []
    commands = [words]
    skip_target = False
    for token in _tokens(command):
        if token and set(token) <= set("();<>|&"):
            if "<" in token or ">" in token:
                if words and words[-1].isdigit():  # the 2 in 2>&1
                    words.pop()
                skip_target = True
            else:
                words = []
                commands.append(words)
                skip_target = False
        elif skip_target:
            skip_target = False
        else:
            words.append(token)

    for words in commands:
        assignments: list[str] = []
        i = 0
        while i < len(words):
            if _ASSIGNMENT.match(words[i]):
                assignments.append(words[i])
                i += 1
            elif words[i] in _PREFIXES:
                values = _PREFIXES[words[i]]
                i += 1
                while i < len(words) and words[i].startswith("-"):
                    i += 1
                i += values
            else:
                break
        rest = words[i:]
        if not rest:
            continue
        rest[0] = rest[0].rsplit("/", 1)[-1]
        if rest[0] in {"bash", "sh", "zsh"} and "-c" in rest[1:-1]:
            yield from simple_commands(rest[rest.index("-c") + 1])
        else:
            yield assignments, rest


def _arguments(args: Sequence[str], value_options: set[str]) -> list[str]:
    """Return the arguments that are not options or option values. A comment ends the list."""
    result: list[str] = []
    i = 0
    while i < len(args) and not args[i].startswith("#"):
        if args[i].startswith("-"):
            i += 2 if args[i] in value_options else 1
        else:
            result.append(args[i])
            i += 1
    return result


def _hits_main(refspec: str) -> bool:
    target = refspec.split(":")[-1].lstrip("+")
    return (target.rsplit("/", 1)[-1] if target.startswith("refs/") else target) == "main"


def classify_push(command: str) -> str:
    """Return TARGETS_MAIN, BARE (no branch named), FEATURE or NONPUSH. The worst push wins."""
    found = {"NONPUSH"}
    for _, words in simple_commands(command):
        if words[0] != "git":
            continue
        git_args = _arguments(words[1:], _GIT_VALUE_OPTIONS)
        if not git_args or git_args[0] != "push":
            continue
        push_args = words[words.index("push") + 1 :]
        refspecs = _arguments(push_args, _PUSH_VALUE_OPTIONS)[1:]
        if {"--all", "--mirror"} & set(push_args) or any(_hits_main(r) for r in refspecs):
            found.add("TARGETS_MAIN")
        elif refspecs:
            found.add("FEATURE")
        elif "--tags" not in push_args:
            found.add("BARE")
    return next(c for c in ("TARGETS_MAIN", "BARE", "FEATURE", "NONPUSH") if c in found)


def _classify_docker(words: Sequence[str]) -> str:
    args = list(words[1:])
    if words[0] == "docker-compose" or args[:1] == ["compose"]:
        if not any(a.endswith("docker-compose.cloud.yml") for a in args):
            return "NONE"
        compose_args = args[1:] if args[:1] == ["compose"] else args
        verb = next(iter(_arguments(compose_args, _COMPOSE_VALUE_OPTIONS)), "")
        return "DEPLOY" if verb in _COMPOSE_VERBS else "EXEC" if verb in {"exec", "cp"} else "NONE"
    if args[:1] == ["container"]:
        args = args[1:]
    if not args or not any("cloud-sim-" in a for a in args):
        return "NONE"
    return (
        "DEPLOY" if args[0] in _CONTAINER_VERBS else "EXEC" if args[0] in {"exec", "cp"} else "NONE"
    )


def _harness_arguments(words: Sequence[str]) -> list[str] | None:
    """Return the arguments of ``harness.sh``, or None when the command is not that script.

    The script can run as ``harness.sh``, as ``bash [options] harness.sh``, or sourced with ``source``
    or ``.``. A shell option can take a value (``bash -o errexit harness.sh``).
    """
    if words[0] in _SHELLS:
        rest = _arguments(words[1:], _SHELL_VALUE_OPTIONS)
        script_at = words.index(rest[0], 1) if rest else len(words)
        if "-n" in words[1:script_at]:  # a syntax check: the shell reads the script, runs nothing
            return None
    elif words[0] in {"source", "."}:
        rest = _arguments(words[1:], set())
    else:
        rest = [words[0], *_arguments(words[1:], set())]
    if not rest or rest[0].rsplit("/", 1)[-1] != "harness.sh":
        return None
    return rest[1:]


def classify_deploy(command: str) -> str:
    """Return DEPLOY, MERGE, EXEC (a command inside a production container) or NONE."""
    found = {"NONE"}
    for assignments, words in simple_commands(command):
        if words[0] == "make":
            args = _arguments(words[1:], _MAKE_VALUE_OPTIONS)
            targets = {a for a in args if "=" not in a}
            cloud = "ENV=cloud" in assignments or "ENV=cloud" in args
            if targets & _MAKE_DEPLOY or (cloud and targets - _MAKE_READ_ONLY):
                found.add("DEPLOY")
        elif words[0] in {"docker", "docker-compose"}:
            found.add(_classify_docker(words))
        elif (harness := _harness_arguments(words)) is not None:
            # FRE-1852: the harness switch stops production services. Only `status` is read-only.
            if harness[:1] != ["status"]:
                found.add("DEPLOY")
        elif words[0] == "gh":
            args = _arguments(words[1:], {"-R", "--repo", "-X", "--method"})
            api_merge = args[:1] == ["api"] and any(re.search(r"/merge$", a) for a in args)
            if args[:2] == ["pr", "merge"] or (api_merge and "PUT" in words):
                found.add("MERGE")
    return next(c for c in ("DEPLOY", "MERGE", "EXEC", "NONE") if c in found)


def main() -> None:
    """Read the payload from stdin and print the class and the agent id."""
    data = json.load(sys.stdin)
    command = data.get("tool_input", {}).get("command") or ""
    classify = {"deploy": classify_deploy, "push": classify_push}[sys.argv[1]]
    sys.stdout.write(f"{classify(command)}\n{data.get('agent_id') or ''}\n")


if __name__ == "__main__":
    main()
