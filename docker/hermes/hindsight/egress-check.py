"""Check the allowlist of the egress proxy from one network (FRE-1856, AC3). Master runs it after the deploy.

    python3 egress-check.py <hindsight|hermes> [proxy-host]

It sends one HTTP CONNECT for each host and compares the status line with the expected one. A CONNECT opens a
tunnel and sends nothing through it, so there is no API call and no cost. Run it from a throwaway container on
the network of the source that you want to test (README, "Hindsight memory trial", step 6): the proxy decides
by the source address, and the squid log then shows the same lines with that address.

  hindsight  expects 200 for its two vendor hosts, 403 for everything else (the Hermes hosts included)
  hermes     expects 200 for the seven Hermes hosts (three tool hosts, four model vendors), 403 for the rest
             (api.voyageai.com included; the OVH host is a Hermes host since FRE-1845)
"""

# print() is used on purpose: this script runs once, in a throwaway container with no structlog, and its printed
# lines are the result that master reads.

from __future__ import annotations

import socket
import sys

VENDOR = ("oai.endpoints.kepler.ai.cloud.ovh.net", "api.voyageai.com")
# The three tool hosts, then the four model vendors (FRE-1845). The OVH host is also in VENDOR: Hindsight uses it
# for the embedder, Hermes for its own provider.
HERMES = (
    "api.exa.ai",
    "api.search.brave.com",
    "mcp.context7.com",
    "api.anthropic.com",
    "api.openai.com",
    "oai.endpoints.kepler.ai.cloud.ovh.net",
    "api.scaleway.ai",
)
REFUSED = (
    "api.hindsight.vectorize.io",
    "github.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
    "pypi.org",
    "files.pythonhosted.org",
)


def status_of(proxy: str, target: str) -> str:
    """Send one CONNECT through the proxy and read the status line.

    A connection error (a timeout, a refused or reset connection, an unknown proxy name) is not raised: it returns
    `error:<ExceptionClass>`, which matches no expected status, so `main` prints FAIL for that line and goes on.

    Args:
        proxy: The host name of the proxy (port 3128).
        target: `host:port` for the CONNECT line.

    Returns:
        The status code as text (`"200"`, `"403"`), or `error:<ExceptionClass>` when there is no answer.
    """
    try:
        with socket.create_connection((proxy, 3128), timeout=30) as sock:
            sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            line = sock.recv(200).split(b"\r\n")[0].decode(errors="replace")
    except OSError as exc:
        return f"error:{type(exc).__name__}"
    return line.split(" ")[1] if line.count(" ") >= 1 else line


def expectations(source: str) -> list[tuple[str, str]]:
    """List the CONNECT targets of the check and the status that each must get.

    Args:
        source: `hindsight` or `hermes`: the network that the check runs on.

    Returns:
        `(host:port, expected status)` pairs.
    """
    if source == "hindsight":
        allowed = set(VENDOR)
    else:
        allowed = set(HERMES)
    pairs = [
        (f"{h}:443", "200" if h in allowed else "403") for h in dict.fromkeys((*VENDOR, *HERMES))
    ]
    pairs += [(f"{h}:443", "403") for h in REFUSED]
    pairs += [(f"{VENDOR[0]}:8443", "403"), ("10.0.0.5:443", "403")]
    return pairs


def main(argv: list[str]) -> int:
    """Run the checks and print one line each.

    Args:
        argv: The command line: the script name, `hindsight` or `hermes`, and an optional proxy host.

    Returns:
        0 when every status matches, 1 when one does not, 2 for a wrong command line.

    Raises:
        OSError: When this container cannot resolve its own host name (the first line prints its address).
    """
    if len(argv) < 2 or argv[1] not in ("hindsight", "hermes"):
        print(__doc__)
        return 2
    source = argv[1]
    proxy = argv[2] if len(argv) > 2 else "hermes-proxy"
    print(f"source address: {socket.gethostbyname(socket.gethostname())}  source: {source}")
    failed = 0
    for target, expected in expectations(source):
        got = status_of(proxy, target)
        mark = "ok  " if got == expected else "FAIL"
        failed += got != expected
        print(f"{mark} CONNECT {target:48s} expected {expected} got {got}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
