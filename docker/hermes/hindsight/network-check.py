"""Check what the Hindsight networks can reach (FRE-1856, code review). Master runs it after the deploy.

    python3 network-check.py <model|link>

Run it from a throwaway container on the network that you want to test (README, "Hindsight memory trial",
step 7). It sends plain HTTP requests and prints one line each. No call leaves the host, and none costs anything.
The only request that reaches a service behind Caddy is `GET /health` on :8600, which Caddy forwards to the model
server (a read, no model call).

  model  the network `seshat_hindsight_model` (the one `hindsight` uses to reach Caddy). Caddy must answer 403 on
         every listener but :8600 (guard `hermes_refuse`), 403 on :8600 for any path but the four of the model
         API, and the Hermes Webapp must not be reachable at all: `hermes` is not on this network.
  link   the network `hermes_hindsight-link` (Hermes and Hindsight only). `hindsight:8888` answers, Caddy is
         not on it, and the Webapp of Hermes (:9120, bound to its Caddy-facing address only) refuses.
"""

# print() is used on purpose: this script runs once, in a throwaway container with no structlog, and its printed
# lines are the result that master reads.

from __future__ import annotations

import http.client
import sys

# (host, port, path, expectation). An expectation is a status code, `not403` (any answer but the guard's 403,
# including a gateway error when the model server is down), or `unreachable` (no answer at all).
MODEL: list[tuple[str, int, str, str]] = [
    ("caddy", 80, "/", "403"),
    ("caddy", 8601, "/", "403"),
    ("caddy", 9200, "/", "403"),
    ("caddy", 8600, "/other", "403"),
    ("caddy", 8600, "/health", "not403"),
    ("hermes", 9120, "/", "unreachable"),
]
LINK: list[tuple[str, int, str, str]] = [
    ("hindsight", 8888, "/health", "200"),
    ("hermes", 9120, "/", "unreachable"),
    ("caddy", 8600, "/health", "unreachable"),
]


def status_of(host: str, port: int, path: str) -> str:
    """Send one plain HTTP GET and read the status line.

    A connection error is not raised: it is the answer that an unreachable target gives.

    Args:
        host: The host name to dial.
        port: The TCP port.
        path: The request path.

    Returns:
        The status code as text (`"200"`, `"403"`), or `error:<ExceptionClass>` when there is no answer.
    """
    try:
        conn = http.client.HTTPConnection(host, port, timeout=15)
        conn.request("GET", path, headers={"Host": host})
        status = str(conn.getresponse().status)
        conn.close()
    except (OSError, http.client.HTTPException) as exc:
        return f"error:{type(exc).__name__}"
    return status


def matches(expected: str, got: str) -> bool:
    """Compare an answer with its expectation.

    Args:
        expected: A status code, `not403` or `unreachable`.
        got: The result of `status_of`.

    Returns:
        True when `got` meets `expected`.
    """
    if expected == "unreachable":
        return got.startswith("error:")
    if expected == "not403":
        return not got.startswith("error:") and got != "403"
    return got == expected


def main(argv: list[str]) -> int:
    """Run the checks of one network and print one line each.

    Args:
        argv: The command line: the script name, then `model` or `link`.

    Returns:
        0 when every line matches, 1 when one does not, 2 for a wrong command line.
    """
    if len(argv) != 2 or argv[1] not in ("model", "link"):
        print(__doc__)
        return 2
    failed = 0
    for host, port, path, expected in MODEL if argv[1] == "model" else LINK:
        got = status_of(host, port, path)
        ok = matches(expected, got)
        failed += not ok
        print(
            f"{'ok  ' if ok else 'FAIL'} GET {host}:{port}{path:10s} expected {expected} got {got}"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
