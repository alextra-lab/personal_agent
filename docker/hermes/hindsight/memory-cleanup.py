"""Invalidate the memory units of one Hindsight bank that match given patterns (FRE-1877). Master runs it.

    docker exec -i hermes-hindsight-1 python - --match LABEL=REGEX --dry-run < docker/hermes/hindsight/memory-cleanup.py
    docker exec -i hermes-hindsight-1 python - --match LABEL=REGEX --apply   < docker/hermes/hindsight/memory-cleanup.py

The patterns are NOT in the repository: each `--match LABEL=REGEX` (repeatable, at least one, case-insensitive) comes
from the command line. Without one the script exits with status 2 and a usage line.

The server listens on the internal network `hindsight-link` only, so the script runs inside the `hindsight`
container (stdlib only, no package to install) and dials 127.0.0.1:8888. It uses the HTTP API of the server and
no SQL. The routes (hindsight-api 1.3.0, hindsight_api/api/http.py):

  GET    /v1/default/banks/{bank}/memories/list           :5188  list the units (read only)
  PATCH  /v1/default/banks/{bank}/memories/{id}           :5455  `state: invalidated` moves the unit to the archive
  DELETE /v1/default/banks/{bank}/memories/{id}/observations  :9270  clear the observations of one unit

The server has no delete route for one unit and no merge route. An invalidated unit leaves recall, consolidation and
the graph, and `state: valid` brings it back (engine/memory_engine.py:13189-13222), so the removal is reversible.
Observations cannot be curated (they are derived). Invalidating their source facts re-derives them. An observation
that also rests on a source this run keeps is cleared with the DELETE route, and consolidation then builds it again
without the matched fact. Near-duplicate units are NOT handled: no route merges units.

--dry-run (the default) makes GET calls only. Every write call is inside `apply_changes`, which `main` reaches only
with --apply.
"""

# print() is used on purpose: this script runs once, inside the container of the server with no structlog, and its
# printed lines are the result that master reads.

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence

DEFAULT_API = "http://127.0.0.1:8888"
DEFAULT_BANK = "hermes"
PAGE = 1000  # the server trims a larger limit to 1000 (list_memories, http.py:5200)
SHOW = 70  # characters of text printed for one unit
REASON = "FRE-1877: matched {rule}"

Rule = tuple[str, re.Pattern[str]]
Http = Callable[[str, str, object], object]


def match_rule(text: str, rules: Sequence[Rule]) -> str | None:
    """Find the rule that a unit text matches.

    Args:
        text: The text of one memory unit.
        rules: The (label, pattern) pairs from the command line.

    Returns:
        The label of the first matching rule, or None when no pattern matches.
    """
    for label, pattern in rules:
        if pattern.search(text):
            return label
    return None


def parse_match(value: str) -> Rule:
    """Parse one `--match LABEL=REGEX` argument.

    Args:
        value: The argument text. The first `=` ends the label.

    Returns:
        The label and the compiled case-insensitive pattern.

    Raises:
        argparse.ArgumentTypeError: The label is empty, there is no `=`, or the pattern does not compile.
    """
    label, sep, pattern = value.partition("=")
    if not sep or not label.strip() or not pattern:
        raise argparse.ArgumentTypeError("expected LABEL=REGEX")
    try:
        return label.strip(), re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise argparse.ArgumentTypeError(f"bad pattern for {label.strip()}: {exc}") from exc


def make_http(api_url: str) -> Http:
    """Build the one function that sends every request of the script.

    Args:
        api_url: The origin of the server, with no path.

    Returns:
        A function `(method, path, body) -> decoded JSON`.
    """

    def http(method: str, path: str, body: object = None) -> object:
        """Send one request.

        Args:
            method: The HTTP method.
            path: The path with its query string.
            body: A JSON body, or None.

        Returns:
            The decoded JSON answer.
        """
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(  # noqa: S310 (a fixed http origin)
            api_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            return json.load(response)

    return http


def list_units(http: Http, bank: str) -> list[dict[str, object]]:
    """Read every unit of the bank, page by page (GET only).

    Args:
        http: The request function.
        bank: The bank id.

    Returns:
        The units, each a dict with at least `id`, `text`, `fact_type`, `state` and `source_memory_ids`.
    """
    units: list[dict[str, object]] = []
    offset = 0
    while True:
        page = http(
            "GET", f"/v1/default/banks/{bank}/memories/list?limit={PAGE}&offset={offset}", None
        )
        assert isinstance(page, dict)
        items = page.get("items") or []
        assert isinstance(items, list)
        units.extend(u for u in items if isinstance(u, dict))
        offset += PAGE
        total = page.get("total")
        if len(items) < PAGE or (isinstance(total, int) and offset >= total):
            return units


def find_matches(
    units: Sequence[dict[str, object]], rules: Sequence[Rule]
) -> list[tuple[dict[str, object], str]]:
    """Pick the live units that match a rule.

    Args:
        units: The units of the bank.
        rules: The (label, pattern) pairs.

    Returns:
        Pairs of (unit, rule name). Archived units are skipped.
    """
    found = []
    for unit in units:
        if unit.get("state") == "invalidated":
            continue
        rule = match_rule(str(unit.get("text", "")), rules)
        if rule is not None:
            found.append((unit, rule))
    return found


def _short(text: object) -> str:
    one_line = " ".join(str(text).split())
    return one_line if len(one_line) <= SHOW else one_line[: SHOW - 1] + "…"


def show(matches: Sequence[tuple[dict[str, object], str]]) -> None:
    """Print one line per matched unit: id, fact type, rule, short text.

    Args:
        matches: Pairs of (unit, rule name).
    """
    for unit, rule in matches:
        print(
            f"{unit['id']}  {unit.get('fact_type', '?'):<11} [{rule}]  {_short(unit.get('text'))}"
        )


def apply_changes(http: Http, bank: str, matches: Sequence[tuple[dict[str, object], str]]) -> int:
    """Invalidate the matched facts, then clear the observations that would survive. The only function that writes.

    Args:
        http: The request function.
        bank: The bank id.
        matches: Pairs of (unit, rule name) from `find_matches`.

    Returns:
        The number of write calls made.
    """
    calls = 0
    facts = [(u, r) for u, r in matches if u.get("fact_type") != "observation"]
    observations = [u for u, _ in matches if u.get("fact_type") == "observation"]
    invalidated = {str(u["id"]) for u, _ in facts}
    for unit, rule in facts:
        http(
            "PATCH",
            f"/v1/default/banks/{bank}/memories/{unit['id']}",
            {"state": "invalidated", "reason": REASON.format(rule=rule)},
        )
        calls += 1
        print(f"invalidated {unit['id']}")
    survivors: list[str] = []
    for obs in observations:
        sources = obs.get("source_memory_ids") or []
        assert isinstance(sources, list)
        for source in (str(s) for s in sources):
            if source not in invalidated and source not in survivors:
                survivors.append(source)
    for source in survivors:
        http("DELETE", f"/v1/default/banks/{bank}/memories/{source}/observations", None)
        calls += 1
        print(f"cleared the observations of {source}")
    return calls


def main(argv: Sequence[str], http: Http | None = None) -> int:
    """Run the dry run or the apply.

    Args:
        argv: The command line, program name first.
        http: A request function, or None for the real one (tests pass a fake).

    Returns:
        0 on success, 1 when a unit still matches after --apply. A missing or bad --match exits with 2.
    """
    parser = argparse.ArgumentParser(
        prog=argv[0], description="Find and remove the wrong units (FRE-1877)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="list the matches, write nothing (the default)"
    )
    mode.add_argument("--apply", action="store_true", help="invalidate the matched facts")
    parser.add_argument(
        "--match",
        action="append",
        type=parse_match,
        required=True,
        metavar="LABEL=REGEX",
        help="a unit whose text matches REGEX (case-insensitive) is listed or invalidated; repeatable, at least one",
    )
    parser.add_argument("--bank", default=DEFAULT_BANK)
    parser.add_argument("--api-url", default=DEFAULT_API)
    args = parser.parse_args(list(argv[1:]))
    send = http if http is not None else make_http(args.api_url)

    rules: list[Rule] = args.match
    matches = find_matches(list_units(send, args.bank), rules)
    print(f"{len(matches)} matching unit(s) in bank {args.bank}")
    show(matches)
    if not args.apply:
        print("dry-run: no write call made. Run again with --apply to invalidate the facts.")
        return 0
    if not matches:
        return 0
    calls = apply_changes(send, args.bank, matches)
    left = find_matches(list_units(send, args.bank), rules)
    print(
        f"{calls} write call(s). {len(left)} matching unit(s) left (observations are re-derived by consolidation)"
    )
    show(left)
    return 1 if left else 0


if __name__ == "__main__":
    # `python - --apply < file`: the code runs as __main__ with sys.argv = ["-", "--apply"].
    sys.exit(main(sys.argv))
