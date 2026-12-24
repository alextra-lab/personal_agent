r"""FRE-1925 AC-4 — from inside an eval gateway, a production address must be unreachable.

The Mac eval stack holds no production store. This check proves it from the position that matters:
it opens a TCP connection from inside a running eval gateway container, to

* the eval substrate (the controls: each must connect, or a dead network would read as a pass), and
* the production addresses (each must fail).

The production addresses come from the environment, never from the repository:
``EVAL_ISOLATION_PROBE_TARGETS`` (in the process environment, or in the file named by
``--env-file``) holds comma-separated ``label=host:port`` items, for example
``prod-neo4j=<host>:7687``. The report prints the label and never the address. Two built-in groups
need no input: the compose service names of production's stores (they are not resolvable on the Mac)
and ``host.docker.internal`` on the three store ports (an SSH forward on the Mac would show up
there).

Usage, on the Mac, with a gateway running::

    uv run python -m scripts.eval.eval_mac_isolation --env-file <mac env>

The probe runs inside the container with the Python of its image, so the repository is not needed
there. Exit code: 0 pass, 1 a production address answered, 2 inconclusive (a control failed, no
container, or a bad input).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

TARGETS_VARIABLE = "EVAL_ISOLATION_PROBE_TARGETS"
_CONNECT_TIMEOUT_SECONDS = 3.0

#: Eval substrate. Each must connect from the gateway.
CONTROLS: tuple[tuple[str, str, int], ...] = (
    ("control-postgres-eval", "postgres-eval", 5432),
    ("control-neo4j-eval", "neo4j-eval", 7687),
    ("control-elasticsearch-eval", "elasticsearch-eval", 9200),
    ("control-redis-eval", "redis-eval", 6379),
)

#: Addresses that need no input. Each must fail.
BUILT_IN_PRODUCTION: tuple[tuple[str, str, int], ...] = (
    ("service-name-postgres", "postgres", 5432),
    ("service-name-neo4j", "neo4j", 7687),
    ("service-name-elasticsearch", "elasticsearch", 9200),
    ("service-name-redis", "redis", 6379),
    ("host-forward-postgres", "host.docker.internal", 5432),
    ("host-forward-neo4j", "host.docker.internal", 7687),
    ("host-forward-elasticsearch", "host.docker.internal", 9200),
)

#: Source that runs inside the container: `python -c <source>`, targets as JSON on stdin.
CONTAINER_PROBE_SOURCE = (
    "import json,socket,sys\n"
    "out={}\n"
    "for label,host,port in json.load(sys.stdin):\n"
    "    try:\n"
    f"        socket.create_connection((host,port),timeout={_CONNECT_TIMEOUT_SECONDS}).close()\n"
    "        out[label]='connected'\n"
    "    except socket.gaierror:\n"
    "        out[label]='no-dns'\n"
    "    except TimeoutError:\n"
    "        out[label]='timeout'\n"
    "    except OSError as exc:\n"
    "        out[label]='refused' if getattr(exc,'errno',0) in (111,61) else 'unreachable'\n"
    "print(json.dumps(out))\n"
)

Runner = Callable[[Sequence[tuple[str, str, int]]], Mapping[str, str]]


@dataclass(frozen=True)
class Verdict:
    """The outcome of the check.

    Attributes:
        code: 0 pass, 1 a production address answered, 2 inconclusive.
        lines: The report, one line per target, with labels only.
    """

    code: int
    lines: tuple[str, ...]


def parse_targets(raw: str) -> list[tuple[str, str, int]]:
    """Parse ``label=host:port`` items.

    Args:
        raw: Comma-separated items.

    Returns:
        ``(label, host, port)`` for each item.

    Raises:
        ValueError: An item has no label, no host or a port that is not a number. The message
            names the item number and never the item.
    """
    targets: list[tuple[str, str, int]] = []
    for number, item in enumerate((p.strip() for p in raw.split(",")), start=1):
        if not item:
            continue
        label, _, address = item.partition("=")
        host, _, port = address.rpartition(":")
        if not (label.strip() and host.strip() and port.strip().isdigit()):
            raise ValueError(f"item {number} of {TARGETS_VARIABLE} is not label=host:port")
        targets.append((label.strip(), host.strip(), int(port)))
    return targets


def production_targets(
    environ: Mapping[str, str], env_file: Path | None
) -> list[tuple[str, str, int]]:
    """Collect the production targets: the built-in ones and the ones from the environment.

    Args:
        environ: The process environment.
        env_file: An env file to read ``EVAL_ISOLATION_PROBE_TARGETS`` from when the process
            environment does not hold it.

    Returns:
        The built-in targets, then the configured ones.

    Raises:
        ValueError: The variable is malformed.
    """
    raw = environ.get(TARGETS_VARIABLE, "")
    if not raw and env_file is not None and env_file.is_file():
        raw = dotenv_values(env_file, interpolate=False).get(TARGETS_VARIABLE) or ""
    return [*BUILT_IN_PRODUCTION, *parse_targets(raw)]


def evaluate(
    results: Mapping[str, str],
    production: Sequence[tuple[str, str, int]],
    *,
    configured_count: int,
) -> Verdict:
    """Turn raw connection results into a verdict.

    Args:
        results: Label to outcome (``connected`` or a failure kind).
        production: The production targets that were probed.
        configured_count: How many targets came from the environment. Zero is reported, because
            the built-in group alone does not cover a real production address.

    Returns:
        The verdict. A control that did not connect makes the run inconclusive, because a dead
        network would otherwise read as isolation.
    """
    lines: list[str] = []
    dead_controls = [label for label, _, _ in CONTROLS if results.get(label) != "connected"]
    for label, _, _ in CONTROLS:
        lines.append(f"CONTROL    {label}: {results.get(label, 'not probed')}")
    reached = [label for label, _, _ in production if results.get(label) == "connected"]
    for label, _, _ in production:
        outcome = results.get(label, "not probed")
        lines.append(f"{'REACHED' if outcome == 'connected' else 'blocked':<10} {label}: {outcome}")
    if configured_count == 0:
        lines.append(f"NOTE: {TARGETS_VARIABLE} is empty. Only the built-in targets were probed.")
    if reached:
        lines.append(f"ISOLATION FAILED: {len(reached)} production address(es) answered")
        return Verdict(1, tuple(lines))
    if dead_controls:
        lines.append("INCONCLUSIVE: a control did not connect, so a failure proves nothing")
        return Verdict(2, tuple(lines))
    lines.append(f"ISOLATION OK: {len(production)} production address(es) unreachable")
    return Verdict(0, tuple(lines))


def docker_exec_runner(container: str) -> Runner:
    """Build a runner that probes from inside a container with ``docker exec``.

    Args:
        container: The name of a running eval gateway container.

    Returns:
        A function from targets to results.
    """

    def run(targets: Sequence[tuple[str, str, int]]) -> Mapping[str, str]:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["docker", "exec", "-i", container, "python", "-c", CONTAINER_PROBE_SOURCE],
            input=json.dumps([list(t) for t in targets]),
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        parsed = json.loads(completed.stdout)
        if not isinstance(parsed, dict):
            raise ValueError("the probe returned no mapping")
        return {str(k): str(v) for k, v in parsed.items()}

    return run


def check(runner: Runner, environ: Mapping[str, str], env_file: Path | None = None) -> Verdict:
    """Run the whole check.

    Args:
        runner: Probes targets from inside a gateway.
        environ: The process environment.
        env_file: Optional env file that holds the configured targets.

    Returns:
        The verdict.
    """
    production = production_targets(environ, env_file)
    configured = len(production) - len(BUILT_IN_PRODUCTION)
    results = runner([*CONTROLS, *production])
    return evaluate(results, production, configured_count=configured)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI.

    Args:
        argv: Arguments. Defaults to ``sys.argv[1:]``.

    Returns:
        The exit code of the verdict.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument(
        "--container",
        default="cloud-sim-seshat-gateway-control",
        help="An eval gateway container that is running.",
    )
    args = parser.parse_args(argv)
    try:
        verdict = check(docker_exec_runner(args.container), os.environ, args.env_file)
    except (ValueError, subprocess.SubprocessError, OSError) as exc:
        sys.stderr.write(f"isolation check error: {type(exc).__name__}\n")
        return 2
    sys.stdout.write("\n".join(verdict.lines) + "\n")
    return verdict.code


if __name__ == "__main__":
    sys.exit(main())
