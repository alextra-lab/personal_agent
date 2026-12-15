# ruff: noqa: D103
"""FRE-1857: the Grafana alerts for the Hindsight memory (config/grafana/provisioning/alerting/hindsight_alerting.yaml).

Two layers.
- Structure (no Docker): one webhook contact point, one receiver on each rule, no notification policy, the grounding
  rule untouched, explicit no-data and error states, the time windows, and the compose variable.
- Queries against STORED shapes (the real Filebeat 8.19.0 runs on fixture lines, as in FRE-1854): each line of the
  shapes below goes through the production pipeline of `filebeat-hermes`, and the Lucene queries of the rules are
  evaluated on the events that come out. So a line that the guard drops, or a phrase that the `text` field would not
  match, fails here. The evaluator knows the subset of Lucene that the rules use.

The proof against a real Elasticsearch and a real Grafana 13.1.10 (rule states, one push per incident, an empty URL, an
Elasticsearch restart) is in the pull request and in docker/hermes/README.md ("Hindsight backup and alerts").
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from personal_agent.config.config_guard import repo_root
from tests.scripts import filebeat_hermes_harness as fb

_ROOT = repo_root()
_ALERTING = _ROOT / "config" / "grafana" / "provisioning" / "alerting"
_FILE = _ALERTING / "hindsight_alerting.yaml"
_GROUNDING = _ALERTING / "grounding_alerting.yaml"
_QUIET = 20 * 60
_SIX_HOURS = 6 * 3600


def _load(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


@pytest.fixture(scope="module")
def doc() -> dict[str, Any]:
    return _load(_FILE)


def _rules(doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    (group,) = doc["groups"]
    return {r["uid"]: r for r in group["rules"]}


def _query(rule: Mapping[str, Any], ref: str) -> dict[str, Any]:
    (found,) = [d for d in rule["data"] if d["refId"] == ref]
    return cast("dict[str, Any]", found)


# ---------------------------------------------------------------------------------------------------------
# Structure
# ---------------------------------------------------------------------------------------------------------


def test_one_webhook_contact_point_with_the_url_from_the_environment(doc: dict[str, Any]) -> None:
    (point,) = doc["contactPoints"]
    (receiver,) = point["receivers"]
    assert receiver["type"] == "webhook"
    assert receiver["settings"]["url"] == "${HINDSIGHT_ALERT_NTFY_URL}?template=grafana"
    assert receiver["settings"]["httpMethod"] == "POST"
    assert receiver["disableResolveMessage"] is True, "one push per incident, no resolved push"
    text = _FILE.read_text(encoding="utf-8")
    assert "ntfy.sh/" not in text, "the topic is the secret: it is never in the repository"


def test_the_url_is_never_empty_after_the_expansion(doc: dict[str, Any]) -> None:
    """Grafana 13.1.10 refuses to start on a webhook with an empty `url` (measured). The fixed suffix prevents it."""
    (receiver,) = doc["contactPoints"][0]["receivers"]
    expanded = re.sub(r"\$\{?[A-Za-z_]+\}?", "", receiver["settings"]["url"])
    assert expanded != ""


def test_no_notification_policy_is_provisioned_anywhere() -> None:
    """A provisioned policy replaces the whole tree of the instance: no alerting file may hold one."""
    files = sorted(p.name for p in _ALERTING.iterdir())
    assert files == ["grounding_alerting.yaml", "hindsight_alerting.yaml"]
    for path in _ALERTING.iterdir():
        assert "policies" not in _load(path), path.name


def test_the_grounding_rule_still_has_the_receiver_empty() -> None:
    (group,) = _load(_GROUNDING)["groups"]
    (rule,) = group["rules"]
    assert rule["notification_settings"] == {"receiver": "empty"}
    assert "contactPoints" not in _load(_GROUNDING)


def test_each_hindsight_rule_names_the_receiver_and_decides_no_data_and_errors(
    doc: dict[str, Any],
) -> None:
    rules = _rules(doc)
    assert set(rules) == {
        "hindsight-lookups-failing",
        "hindsight-no-saves",
        "hindsight-logs-silent",
    }
    for uid, rule in rules.items():
        assert rule["notification_settings"]["receiver"] == "hindsight-ntfy", uid
        assert rule["notification_settings"]["repeat_interval"] == "24h", uid
        # A query error (an Elasticsearch restart) must not push and must not resolve: KeepLast. No data is not an incident.
        assert rule["execErrState"] == "KeepLast", uid
        assert rule["noDataState"] == "OK", uid
        assert rule["condition"] == "D" and _query(rule, "D")["model"]["type"] == "threshold", uid
        assert rule["annotations"]["summary"] and rule["annotations"]["description"], uid
        assert rule["isPaused"] is False, uid


def test_every_count_uses_the_filters_bucket_so_that_a_quiet_period_reads_zero(
    doc: dict[str, Any],
) -> None:
    for uid, rule in _rules(doc).items():
        for ref in ("A", "B"):
            model = _query(rule, ref)["model"]
            assert model["bucketAggs"][0]["type"] == "filters", (uid, ref)
            assert model["metrics"] == [{"id": "1", "type": "count"}], (uid, ref)


def test_the_windows_and_the_for_periods(doc: dict[str, Any]) -> None:
    rules = _rules(doc)
    lookups = rules["hindsight-lookups-failing"]
    for ref in ("A", "B"):
        assert _query(lookups, ref)["relativeTimeRange"] == {"from": 900, "to": 0}
    assert _query(lookups, "C")["model"]["expression"] == "$A >= 3 || $B >= 1"
    assert lookups["for"] == "0s"

    saves = rules["hindsight-no-saves"]
    # Turns: the last 6 hours, ending 20 minutes ago (a retain runs after the reply, up to 280 s per try).
    assert _query(saves, "A")["relativeTimeRange"] == {"from": _SIX_HOURS + _QUIET, "to": _QUIET}
    # Saves: the same start, so a turn that is still in the turn window has its save in the save window; the end is now.
    assert _query(saves, "B")["relativeTimeRange"] == {"from": _SIX_HOURS + _QUIET, "to": 0}
    assert _query(saves, "C")["model"]["expression"] == "$A > 0 && $B == 0"
    assert saves["for"] == "5m"

    silent = rules["hindsight-logs-silent"]
    assert _query(silent, "A")["datasourceUid"] == "es-hermes-telemetry"
    assert _query(silent, "B")["datasourceUid"] == "es-agent-logs"
    assert (
        _query(silent, "A")["relativeTimeRange"]
        == _query(silent, "B")["relativeTimeRange"]
        == {"from": 900, "to": 0}
    )
    assert _query(silent, "C")["model"]["expression"] == "$A == 0 && $B == 0"


def test_the_cloud_compose_passes_the_ntfy_url_with_an_empty_default() -> None:
    cloud = yaml.safe_load((_ROOT / "docker-compose.cloud.yml").read_text(encoding="utf-8"))
    env = cloud["services"]["grafana"]["environment"]
    assert "HINDSIGHT_ALERT_NTFY_URL=${AGENT_OWNER_NTFY_URL:-}" in env
    local = yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert not any(
        "HINDSIGHT_ALERT_NTFY_URL" in str(e) for e in local["services"]["grafana"]["environment"]
    ), "the local file sets no variable: the fixed URL suffix is what keeps Grafana starting"


# ---------------------------------------------------------------------------------------------------------
# The queries, evaluated on events that the real Filebeat produced
# ---------------------------------------------------------------------------------------------------------

_TRACEBACK = """Traceback (most recent call last):
  File "/opt/hermes/plugins/memory/hindsight/__init__.py", line 2223, in _do_recall
    results = self._recall(query)
  File "/opt/hermes/.venv/lib/python3.14/site-packages/hindsight_client/hindsight_client.py", line 215, in _retry_on_capacity
    return await call()
ConnectionRefusedError: [Errno 111] Connect call failed ('10.213.0.5', 8888)

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
aiohttp.client_exceptions.ClientConnectorError: Cannot connect to host hindsight:8888 ssl:default [Connect call failed ('10.213.0.5', 8888)]
"""
_SID = "[20261215_120000_abcd1234]"
_CONNECT = (
    "Cannot connect to host hindsight:8888 ssl:default [Connect call failed ('10.213.0.5', 8888)]"
)
_RETAIN_RECORD = """\

============================================================
RETAIN_BATCH START: hermes
Batch size: 1 content items, 534 chars
============================================================
  Extract facts: 1 facts, 1 chunks from 1 contents in 3.875s
============================================================
STREAMING RETAIN COMPLETE: 1 units across 1 batches in 4.251s
Document: local-00
============================================================
"""
_ABORTED_RECORD = _RETAIN_RECORD.replace(
    "STREAMING RETAIN COMPLETE: 1 units across 1 batches in 4.251s",
    (
        "STREAMING RETAIN ABORTED: document local-00 was taken over by a concurrent request after 1.000s"
    ),
)
_START_RECORD = _RETAIN_RECORD.split("STREAMING RETAIN COMPLETE")[0]

# (name, file, level, logger, text after the colon). The traceback and the multi-line records follow their first line.
_AGENT_LINES: list[tuple[str, str, str, str, str]] = [
    (
        "recall_failed",
        "agent",
        "WARNING",
        f"{_SID} plugins.memory.hindsight",
        f"Hindsight recall failed: {_CONNECT}\n{_TRACEBACK}",
    ),
    (
        "tool_recall_failed",
        "agent",
        "WARNING",
        f"{_SID} plugins.memory.hindsight",
        f"hindsight_recall failed: {_CONNECT}\n{_TRACEBACK}",
    ),
    (
        "tool_reflect_failed",
        "agent",
        "WARNING",
        f"{_SID} plugins.memory.hindsight",
        f"hindsight_reflect failed: {_CONNECT}\n{_TRACEBACK}",
    ),
    (
        "retain_failed",
        "agent",
        "WARNING",
        f"{_SID} plugins.memory.hindsight",
        f"Hindsight retain failed (attempt 1), will resend it with the next retain: {_CONNECT}",
    ),
    (
        "visibility_timeout",
        "agent",
        "WARNING",
        f"{_SID} plugins.memory.hindsight",
        "Prefetch: server retain visibility timed out after 10.0s; dropping 1 unresolved op(s) so later prefetches stay bounded",
    ),
    (
        "registered",
        "agent",
        "INFO",
        f"{_SID} agent.memory_manager",
        "Memory provider 'hindsight' registered (6 tools)",
    ),
    (
        "start_unavailable",
        "agent",
        "WARNING",
        "run_agent",
        "⚠ Memory provider 'hindsight' is selected but reports unavailable — external memory is disabled for this "
        "session (built-in memory still works). Check the provider's credentials/config with 'hermes memory status'.",
    ),
    (
        "start_not_installed",
        "agent",
        "WARNING",
        "run_agent",
        "⚠ Memory provider 'hindsight' is installed but failed to load, so external memory is off for this session",
    ),
    (
        "other_provider",
        "agent",
        "WARNING",
        "run_agent",
        "⚠ Memory provider 'other' is selected but reports unavailable — external memory is disabled",
    ),
    (
        "turn_signal",
        "agent",
        "INFO",
        "gateway.run",
        "response ready: platform=signal chat=<account> session=agent:main:signal:dm:<account> time=7.6s api_calls=1 response=ok",
    ),
    (
        "turn_cron",
        "agent",
        "INFO",
        "gateway.run",
        "response ready: platform=cron chat=<account> session=cron:job time=7.6s api_calls=1 response=ok",
    ),
    ("turn_other_logger", "agent", "INFO", "gateway.other", "response ready: platform=signal"),
    ("sentinel_agent", "agent", "INFO", "seed.done", "SENTINEL-AGENT-DONE"),
]
_HINDSIGHT_LINES: list[tuple[str, str, str, str, str]] = [
    ("save_ok", "hindsight", "INFO", "hindsight_api.engine.retain.orchestrator", _RETAIN_RECORD),
    (
        "save_aborted",
        "hindsight",
        "INFO",
        "hindsight_api.engine.retain.orchestrator",
        _ABORTED_RECORD,
    ),
    (
        "save_started_only",
        "hindsight",
        "INFO",
        "hindsight_api.engine.retain.orchestrator",
        _START_RECORD,
    ),
    (
        "retain_timing",
        "hindsight",
        "INFO",
        "hindsight_api.engine.retain.timing",
        "[retain-timing] bank=hermes store=PostgresMemories docs=1 wall=5.681s",
    ),
    (
        "poller",
        "hindsight",
        "INFO",
        "hindsight_api.worker.poller",
        "[WORKER_STATS] worker=hindsight slots=0/10 | reserved: [consolidation=0/2(avail=2)]",
    ),
    (
        "poller_warning",
        "hindsight",
        "WARNING",
        "hindsight_api.worker.poller",
        "Worker hindsight failed to release tasks for schema None: [Errno 111] Connection refused",
    ),
    ("sentinel_hindsight", "hindsight", "INFO", "seed.done", "SENTINEL-HINDSIGHT-DONE"),
]


def _fixture(lines: list[tuple[str, str, str, str, str]]) -> str:
    """Lines in the shape of the Hermes log: `<date> <time> <LEVEL> [<session>] <logger>: <message>`, one second apart."""
    return (
        "\n".join(
            f"2026-12-15 12:00:{n:02d},100 {level} {logger}: {text.rstrip(chr(10))}"
            for n, (_name, _kind, level, logger, text) in enumerate(lines)
        )
        + "\n"
    )


@pytest.fixture(scope="module")
def events() -> dict[str, dict[str, Any]]:
    """The events of the real Filebeat for each named line (None when the guard dropped it)."""
    config = fb.load_config()
    variant = fb.console_variant(config, config["filebeat.inputs"], config["processors"])
    result = fb.run_filebeat(
        variant,
        {
            "agent.log": _fixture(_AGENT_LINES),
            "hindsight/hindsight.log": _fixture(_HINDSIGHT_LINES),
        },
        markers=["SENTINEL-AGENT-DONE", "SENTINEL-HINDSIGHT-DONE"],
    )
    by_second: dict[str, dict[str, Any]] = {}
    names = {n: e[0] for n, e in enumerate(_AGENT_LINES)}
    h_names = {n: e[0] for n, e in enumerate(_HINDSIGHT_LINES)}
    for event in result:
        ts = str(event["@timestamp"])
        second = int(ts[17:19])
        hermes = cast("dict[str, Any]", event["hermes"])
        if hermes["kind"] != "log":
            continue
        is_hindsight = str(hermes["logger"]).startswith("hindsight_api") or hermes[
            "message"
        ].startswith("SENTINEL-HIND")
        name = (h_names if is_hindsight else names)[second]
        by_second[name] = hermes
    return by_second


class _Lucene:
    """The subset of Lucene that the rules use: AND, OR, NOT, parentheses, field:"phrase", field:TERM."""

    _TOKEN = re.compile(r'\(|\)|AND\b|OR\b|NOT\b|[\w.]+:"[^"]*"|[\w.]+:[\w*]+')

    def __init__(self, query: str) -> None:
        self.tokens: list[str] = self._TOKEN.findall(query)
        assert "".join(self.tokens).replace(" ", "") == re.sub(r"\s+", "", query), (
            f"cannot parse: {query}"
        )
        self.pos = 0

    def matches(self, hermes: Mapping[str, Any]) -> bool:
        self.pos = 0
        value = self._or(hermes)
        assert self.pos == len(self.tokens)
        return value

    def _or(self, h: Mapping[str, Any]) -> bool:
        value = self._and(h)
        while self.pos < len(self.tokens) and self.tokens[self.pos] == "OR":
            self.pos += 1
            right = self._and(h)
            value = value or right
        return value

    def _and(self, h: Mapping[str, Any]) -> bool:
        value = self._not(h)
        while self.pos < len(self.tokens) and self.tokens[self.pos] == "AND":
            self.pos += 1
            right = self._not(h)
            value = value and right
        return value

    def _not(self, h: Mapping[str, Any]) -> bool:
        if self.tokens[self.pos] == "NOT":
            self.pos += 1
            return not self._not(h)
        return self._atom(h)

    def _atom(self, h: Mapping[str, Any]) -> bool:
        token = self.tokens[self.pos]
        self.pos += 1
        if token == "(":
            value = self._or(h)
            assert self.tokens[self.pos] == ")"
            self.pos += 1
            return value
        field, _, raw = token.partition(":")
        key = field.removeprefix("hermes.")
        if field == "hermes.message":
            # A `text` field: the standard analyzer lowercases and splits on non-word characters. Only a phrase is allowed.
            assert raw.startswith('"'), "hermes.message is a text field: use a phrase query"
            want = re.findall(r"\w+", raw.strip('"').lower())
            have = re.findall(r"\w+", str(h["message"]).lower())
            return any(have[i : i + len(want)] == want for i in range(len(have) - len(want) + 1))
        # keyword fields: the whole value
        return str(h.get(key)) == raw.strip('"')


def _matcher(doc: Mapping[str, Any], uid: str, ref: str) -> Callable[[Mapping[str, Any]], bool]:
    query = _query(_rules(doc)[uid], ref)["model"]["query"]
    return _Lucene(query).matches


def test_every_fixture_line_survives_the_real_filebeat(events: dict[str, dict[str, Any]]) -> None:
    """The guard drops an event that it does not like. None of the failure shapes may be dropped."""
    expected = {e[0] for e in _AGENT_LINES + _HINDSIGHT_LINES}
    assert set(events) == expected, f"dropped: {sorted(expected - set(events))}"
    assert "Traceback (most recent call last):" in events["recall_failed"]["message"], (
        "one event with its traceback"
    )


def test_the_lookup_query_matches_the_failed_lookups_and_nothing_else(
    doc: dict[str, Any], events: dict[str, dict[str, Any]]
) -> None:
    match = _matcher(doc, "hindsight-lookups-failing", "A")
    hits = sorted(name for name, h in events.items() if match(h))
    assert hits == ["recall_failed", "tool_recall_failed", "tool_reflect_failed"]


def test_the_start_query_matches_the_start_warnings_of_the_provider_and_not_the_registered_line(
    doc: dict[str, Any], events: dict[str, dict[str, Any]]
) -> None:
    match = _matcher(doc, "hindsight-lookups-failing", "B")
    hits = sorted(name for name, h in events.items() if match(h))
    assert hits == ["start_not_installed", "start_unavailable"]
    assert not match(events["registered"]), "the INFO line of every start holds the same words"


def test_the_turn_query_matches_answered_turns_and_not_a_cron_run(
    doc: dict[str, Any], events: dict[str, dict[str, Any]]
) -> None:
    match = _matcher(doc, "hindsight-no-saves", "A")
    assert sorted(name for name, h in events.items() if match(h)) == ["turn_signal"]


def test_the_save_query_matches_the_finished_retain_only(
    doc: dict[str, Any], events: dict[str, dict[str, Any]]
) -> None:
    """Never any line under the retain logger: the START, the timing and the aborted records are not saves."""
    match = _matcher(doc, "hindsight-no-saves", "B")
    assert sorted(name for name, h in events.items() if match(h)) == ["save_ok"]


def test_the_poller_query_matches_every_line_of_the_worker(
    doc: dict[str, Any], events: dict[str, dict[str, Any]]
) -> None:
    match = _matcher(doc, "hindsight-logs-silent", "A")
    assert sorted(name for name, h in events.items() if match(h)) == ["poller", "poller_warning"]
