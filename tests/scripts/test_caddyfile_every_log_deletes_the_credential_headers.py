"""FRE-1981: every Caddy log block deletes the full list of credential request headers.

``reverse_proxy`` logs the whole request in some of its messages, for example "aborting with
incomplete response" when a client closes a streamed answer early. That message goes to the default
logger (stderr), not to an access log. The request holds the headers that ``header_up`` set, so the
Cloudflare Access service token of the model route would show in the output without a filter. The
error log of a refused upstream carries the request too.

So the global ``log default`` block and every access log block must delete the same request headers.
The list is the union of what the adapted loggers delete, with a fixed floor under it: a header that
all blocks drop together would otherwise leave the union and pass.

The Caddyfile is adapted with the real ``caddy`` binary of the pinned image (as the sibling tests
do), and the test reads the resulting JSON. The behaviour on a live Caddy is shown in the PR.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

import pytest

from personal_agent.config.config_guard import repo_root
from tests._helpers.images import caddy_image

CADDYFILE = repo_root() / "config" / "cloud-sim" / "Caddyfile"

#: The headers that no log may hold. A header of any log block joins this list through the union.
FLOOR = frozenset(
    {
        "Cf-Access-Client-Id",
        "Cf-Access-Client-Secret",
        "Cf-Access-Jwt-Assertion",
        "X-Cf-Access-Jwt-Assertion",
        "X-Internal-Token",
        "Cf-Access-Authenticated-User-Email",
        "Cookie",
        "Authorization",
        "Sec-Websocket-Protocol",
        "X-Hermes-Window-Ticket",
        "Es-Security-Runas-User",
        "Es-Secondary-Authorization",
    }
)
_PREFIX = "request>headers>"
#: The Hermes ticket names in a query string. The Webapp socket carries them in the URI.
QUERY_TICKETS = frozenset({"ticket", "token", "relay_ticket", "display_ticket"})


def deleted_headers(logger: Mapping[str, Any]) -> frozenset[str]:
    """Return the request headers that an adapted logger deletes."""
    encoder = logger.get("encoder", {})
    if encoder.get("format") != "filter":
        return frozenset()
    fields = encoder.get("fields", {})
    return frozenset(
        name.removeprefix(_PREFIX)
        for name, action in fields.items()
        if name.startswith(_PREFIX) and action == {"filter": "delete"}
    )


def required_headers(loggers: Mapping[str, Mapping[str, Any]]) -> frozenset[str]:
    """Return the floor and every header that some logger deletes."""
    union: frozenset[str] = frozenset().union(*(deleted_headers(c) for c in loggers.values()))
    return FLOOR | union


def missing_by_logger(loggers: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """Return, for each logger, the required headers that it does not delete."""
    required = required_headers(loggers)
    gaps = {name: sorted(required - deleted_headers(cfg)) for name, cfg in loggers.items()}
    return {name: gap for name, gap in gaps.items() if gap}


@lru_cache(maxsize=1)
def _adapted_loggers() -> dict[str, dict[str, Any]]:
    if shutil.which("docker") is None:
        pytest.skip("requires the docker CLI")
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-v",
            f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
            caddy_image(),
            "caddy",
            "adapt",
            "--config",
            "/etc/caddy/Caddyfile",
            "--adapter",
            "caddyfile",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    logs: dict[str, dict[str, Any]] = json.loads(result.stdout)["logging"]["logs"]
    return logs


def test_the_default_logger_is_one_of_the_blocks() -> None:
    """``log default`` exists, so the log of Caddy itself is filtered."""
    loggers = _adapted_loggers()
    assert "default" in loggers
    assert len(loggers) >= 10  # default, three egress loggers, six inbound loggers


def test_every_log_block_deletes_the_full_list_of_headers() -> None:
    """No logger, the default one included, misses a header of the list."""
    gaps = missing_by_logger(_adapted_loggers())
    assert gaps == {}, f"a log block logs a credential header: {gaps}"


def test_the_floor_is_deleted_by_every_logger() -> None:
    """The service token headers are on the list, whatever the union holds."""
    loggers = _adapted_loggers()
    for name, cfg in loggers.items():
        assert FLOOR <= deleted_headers(cfg), name


def test_every_filtered_logger_still_writes_json() -> None:
    """The filter wraps json, so Filebeat and `docker logs` keep their format."""
    for name, cfg in _adapted_loggers().items():
        assert cfg["encoder"]["wrap"]["format"] == "json", name


def test_the_default_logger_stays_on_stderr() -> None:
    """``log default`` sets the encoder only: no writer, so the output stays stderr."""
    assert "writer" not in _adapted_loggers()["default"]


def test_the_default_logger_still_excludes_the_access_loggers() -> None:
    """The access loggers keep their own files and are not copied to stderr."""
    default = _adapted_loggers()["default"]
    access = {f"http.log.access.{n}" for n in _adapted_loggers() if n != "default"}
    assert access <= set(default["exclude"])


def test_the_default_logger_deletes_the_hermes_tickets_of_the_query() -> None:
    """The abort message of ``reverse_proxy`` also logs the URI, with the ticket of a Webapp socket."""
    action = _adapted_loggers()["default"]["encoder"]["fields"]["request>uri"]
    deleted = {a["parameter"] for a in action["actions"] if a["type"] == "delete"}
    assert QUERY_TICKETS <= deleted


class TestTheGuardCanFail:
    """Seeded negatives on adapted-shape data: the checks above must be able to fail."""

    @staticmethod
    def _logger(headers: frozenset[str]) -> dict[str, Any]:
        return {
            "encoder": {
                "format": "filter",
                "fields": {f"{_PREFIX}{h}": {"filter": "delete"} for h in headers},
                "wrap": {"format": "json"},
            }
        }

    def test_a_block_that_misses_one_header_is_reported(self) -> None:
        """The old inbound blocks missed the two service token headers."""
        loggers = {
            "good": self._logger(FLOOR),
            "old": self._logger(FLOOR - {"Cf-Access-Client-Secret"}),
        }
        assert missing_by_logger(loggers) == {"old": ["Cf-Access-Client-Secret"]}

    def test_a_logger_with_no_filter_is_reported_with_the_whole_list(self) -> None:
        """The egress blocks wrote plain json."""
        loggers = {"good": self._logger(FLOOR), "egress": {"encoder": {"format": "json"}}}
        assert missing_by_logger(loggers) == {"egress": sorted(FLOOR)}

    def test_a_missing_default_logger_is_not_hidden_by_the_others(self) -> None:
        """A file with no ``log default`` has no ``default`` key: the first test fails on it."""
        assert "default" not in {"log0": self._logger(FLOOR)}

    def test_a_header_that_all_blocks_drop_is_still_required(self) -> None:
        """The union alone would pass here. The floor does not."""
        loggers = {n: self._logger(FLOOR - {"Cf-Access-Client-Secret"}) for n in ("a", "b")}
        assert set(missing_by_logger(loggers)) == {"a", "b"}

    def test_a_new_header_in_one_block_is_required_of_all(self) -> None:
        """A header that one block deletes joins the list."""
        loggers = {"a": self._logger(FLOOR | {"X-New-Token"}), "b": self._logger(FLOOR)}
        assert missing_by_logger(loggers) == {"b": ["X-New-Token"]}

    def test_a_header_kept_under_another_action_is_not_a_delete(self) -> None:
        """Only the ``delete`` action counts, not a replace or a hash."""
        cfg = self._logger(FLOOR)
        cfg["encoder"]["fields"][f"{_PREFIX}Cookie"] = {"filter": "replace", "value": "x"}
        assert "Cookie" not in deleted_headers(cfg)
