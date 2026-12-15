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

import json
import os
import re
import subprocess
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
_LOOKUP_FAILURE_THRESHOLD = (
    3  # the owner decides 2 or 3: change it here and in the rule, nowhere else
)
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
        "hindsight-shipper-silent",
    }
    for uid, rule in rules.items():
        assert rule["notification_settings"]["receiver"] == "hindsight-ntfy", uid
        assert rule["notification_settings"]["repeat_interval"] == "24h", uid
        # A query error (an Elasticsearch restart) must not push and must not resolve: KeepLast. No data is not an incident.
        assert rule["execErrState"] == "KeepLast", uid
        assert rule["noDataState"] == "OK", uid
        assert _query(rule, rule["condition"])["model"]["type"] == "threshold", uid
        assert rule["data"][-1]["refId"] == rule["condition"], uid
        assert rule["annotations"]["summary"] and rule["annotations"]["description"], uid
        assert rule["isPaused"] is False, uid


def test_every_count_uses_the_filters_bucket_so_that_a_quiet_period_reads_zero(
    doc: dict[str, Any],
) -> None:
    for uid, rule in _rules(doc).items():
        counts = [d for d in rule["data"] if d["datasourceUid"] != "__expr__"]
        assert counts, uid
        for query in counts:
            model = query["model"]
            assert model["bucketAggs"][0]["type"] == "filters", (uid, query["refId"])
            assert model["metrics"] == [{"id": "1", "type": "count"}], (uid, query["refId"])
            assert query["datasourceUid"] == "es-hermes-telemetry", (
                "one datasource: the heartbeat is the signal"
            )


def test_the_windows_and_the_for_periods(doc: dict[str, Any]) -> None:
    rules = _rules(doc)
    lookups = rules["hindsight-lookups-failing"]
    for ref in ("A", "B"):
        assert _query(lookups, ref)["relativeTimeRange"] == {"from": 900, "to": 0}
    assert _query(lookups, "C")["model"]["expression"] == (
        f"$A >= {_LOOKUP_FAILURE_THRESHOLD} || $B >= 1"
    )
    assert lookups["for"] == "0s"

    saves = rules["hindsight-no-saves"]
    # Turns: the last 6 hours, ending 20 minutes ago (a retain runs after the reply, up to 280 s per try).
    assert _query(saves, "A")["relativeTimeRange"] == {"from": _SIX_HOURS + _QUIET, "to": _QUIET}
    # Saves: the same start, so a turn that is still in the turn window has its save in the save window; the end is now.
    assert _query(saves, "B")["relativeTimeRange"] == {"from": _SIX_HOURS + _QUIET, "to": 0}
    assert _query(saves, "C")["model"]["expression"] == "$A > 0 && $B == 0"
    assert saves["for"] == "5m"

    # Hindsight down while Hermes is active: no worker line for 15 minutes, a hermes heartbeat in the last 10 minutes
    # (two lines are due) and no seshat heartbeat in the last 15 minutes (the grace period of a start after a switch).
    silent = rules["hindsight-logs-silent"]
    assert _query(silent, "A")["relativeTimeRange"] == {"from": 900, "to": 0}
    assert _query(silent, "B")["relativeTimeRange"] == {"from": 600, "to": 0}
    assert _query(silent, "C")["relativeTimeRange"] == {"from": 900, "to": 0}, (
        "a grace period after a switch to hermes"
    )
    assert _query(silent, "D")["model"]["expression"] == "$A == 0 && $B >= 1 && $C == 0"
    assert silent["for"] == "2m"

    # The shipper (or the heartbeat timer) is down: no heartbeat for 15 minutes, and the hour before the gap said hermes
    # and never seshat.
    shipper = rules["hindsight-shipper-silent"]
    assert _query(shipper, "A")["relativeTimeRange"] == {"from": 900, "to": 0}
    assert _query(shipper, "B")["relativeTimeRange"] == {"from": 3600, "to": 900}
    assert _query(shipper, "C")["relativeTimeRange"] == {"from": 3600, "to": 900}
    assert _query(shipper, "D")["model"]["expression"] == "$A == 0 && $B >= 1 && $C == 0"
    assert shipper["for"] == "5m"


def test_the_lookup_threshold_is_one_value_on_one_line(doc: dict[str, Any]) -> None:
    """The owner chooses 2 or 3 (one failed turn logs 2 warnings). The change must be one line."""
    text = _FILE.read_text(encoding="utf-8")
    lines = text.splitlines()
    hits = [n for n, line in enumerate(lines) if re.search(r"\$A >= \d+", line)]
    assert len(hits) == 1, "the number sits in exactly one line of the file"
    assert "LOOKUP_FAILURES_THRESHOLD" in lines[hits[0] - 1], "and a comment above it says so"
    assert text.count("LOOKUP_FAILURES_THRESHOLD") == 1
    description = _rules(doc)["hindsight-lookups-failing"]["annotations"]["description"]
    assert not re.search(r"\b\d+ or more\b", description), "no second copy of the number in a text"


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
        "Worker hindsight failed to claim tasks for schema None: [Errno 111] Connection refused",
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


def _heartbeat_text(directory: Path) -> str:
    """The lines of the REAL heartbeat script, for each state. The script, not a copy of its format."""
    script = _ROOT / "docker" / "hermes" / "heartbeat" / "harness-heartbeat"
    for state in ("hermes", "seshat", "garbage"):
        state_file = directory / "state"
        state_file.write_text(f"{state}\n")
        subprocess.run(  # noqa: S603 - fixed argv
            ["bash", str(script)],
            env={
                "PATH": os.environ["PATH"],
                "HARNESS_HEARTBEAT_STATE_FILE": str(state_file),
                "HARNESS_HEARTBEAT_DIR": str(directory / "out"),
            },
            check=True,
            capture_output=True,
            timeout=30,
        )
    lines = (directory / "out" / "heartbeat.log").read_text().splitlines()
    assert len(lines) == 3
    stamp = lines[-1][:19]
    sentinel = f"{stamp},999 INFO harness.heartbeat: state=unknown every=5m SENTINEL-HEARTBEAT-DONE"
    return "\n".join([*lines, sentinel]) + "\n"


@pytest.fixture(scope="module")
def events(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    """The events of the real Filebeat for each named line (None when the guard dropped it)."""
    config = fb.load_config()
    variant = fb.console_variant(config, config["filebeat.inputs"], config["processors"])
    result = fb.run_filebeat(
        variant,
        {
            "agent.log": _fixture(_AGENT_LINES),
            "hindsight/hindsight.log": _fixture(_HINDSIGHT_LINES),
        },
        heartbeat_files={"heartbeat.log": _heartbeat_text(tmp_path_factory.mktemp("hb"))},
        markers=["SENTINEL-AGENT-DONE", "SENTINEL-HINDSIGHT-DONE", "SENTINEL-HEARTBEAT-DONE"],
    )
    by_second: dict[str, dict[str, Any]] = {}
    names = {n: e[0] for n, e in enumerate(_AGENT_LINES)}
    h_names = {n: e[0] for n, e in enumerate(_HINDSIGHT_LINES)}
    for event in result:
        ts = str(event["@timestamp"])
        second = int(ts[17:19])
        hermes = cast("dict[str, Any]", event["hermes"])
        if hermes["kind"] == "heartbeat":
            if "SENTINEL-HEARTBEAT" not in str(hermes["message"]):
                state = str(hermes["message"]).split()[0].removeprefix("state=")
                by_second["heartbeat_" + state] = hermes
            continue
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
            have = re.findall(r"\w+", str(h.get("message", "")).lower())
            return any(have[i : i + len(want)] == want for i in range(len(have) - len(want) + 1))
        # keyword fields: the whole value
        return str(h.get(key)) == raw.strip('"')


def _matcher(doc: Mapping[str, Any], uid: str, ref: str) -> Callable[[Mapping[str, Any]], bool]:
    query = _query(_rules(doc)[uid], ref)["model"]["query"]
    return _Lucene(query).matches


def test_every_fixture_line_survives_the_real_filebeat(events: dict[str, dict[str, Any]]) -> None:
    """The guard drops an event that it does not like. None of the failure shapes may be dropped."""
    expected = {e[0] for e in _AGENT_LINES + _HINDSIGHT_LINES} | {
        "heartbeat_hermes",
        "heartbeat_seshat",
        "heartbeat_unknown",
    }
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


def test_the_poller_query_matches_the_healthy_stats_line_and_not_the_warning_of_a_database_that_is_down(
    doc: dict[str, Any], events: dict[str, dict[str, Any]]
) -> None:
    """FRE-1857 round 4. The healthy worker logs `[WORKER_STATS]` at INFO every 30 s (poller.py, PROGRESS_LOG_INTERVAL).

    With the database down the worker logs only a WARNING `failed to claim tasks` at each poll, and the stats line fails
    (it is caught and logged at DEBUG). A rule that counts every poller line stays quiet then.
    """
    match = _matcher(doc, "hindsight-logs-silent", "A")
    assert sorted(name for name, h in events.items() if match(h)) == ["poller"]
    old = _Lucene('hermes.kind:log AND hermes.logger:"hindsight_api.worker.poller"')
    assert old.matches(events["poller_warning"]), (
        "seeded negative: the first version of the query counted it"
    )


def test_the_heartbeat_queries_tell_the_states_apart(
    doc: dict[str, Any], events: dict[str, dict[str, Any]]
) -> None:
    rules = _rules(doc)
    for uid, ref, want in (
        ("hindsight-logs-silent", "B", ["heartbeat_hermes"]),
        ("hindsight-logs-silent", "C", ["heartbeat_seshat"]),
        (
            "hindsight-shipper-silent",
            "A",
            ["heartbeat_hermes", "heartbeat_seshat", "heartbeat_unknown"],
        ),
        ("hindsight-shipper-silent", "B", ["heartbeat_hermes"]),
        ("hindsight-shipper-silent", "C", ["heartbeat_seshat"]),
    ):
        match = _matcher(doc, uid, ref)
        assert sorted(n for n, h in events.items() if match(h)) == want, (uid, ref)
    assert rules  # the rules exist


# ---------------------------------------------------------------------------------------------------------
# The rules over a timeline: the harness state decides (review finding of FRE-1857)
# ---------------------------------------------------------------------------------------------------------

_MIN = 60


def _fire_times(
    doc: Mapping[str, Any], uid: str, docs: list[dict[str, Any]], end_min: int
) -> list[int]:
    """The minutes (evaluation times, one a minute, from 0) at which the rule is firing.

    The rule is evaluated as Grafana does it: each count is the number of matching documents in its relative window,
    the math expression combines them, and the rule fires when the condition has been true for its whole `for`.
    """
    rule = _rules(doc)[uid]
    parts = {d["refId"]: d for d in rule["data"]}
    counts_refs = [r for r, d in parts.items() if d["datasourceUid"] != "__expr__"]
    math_expr = next(d for d in parts.values() if d["model"].get("type") == "math")["model"][
        "expression"
    ]
    py_expr = (
        re.sub(r"\$([A-Z])", r'v["\1"]', math_expr).replace("&&", " and ").replace("||", " or ")
    )
    stamps: dict[str, list[int]] = {}
    for ref in counts_refs:
        match = _Lucene(parts[ref]["model"]["query"]).matches
        stamps[ref] = sorted(d["ts"] for d in docs if match(d["hermes"]))
    true_run = 0
    amount, unit = re.fullmatch(r"(\d+)([sm])", str(rule["for"])).groups()  # type: ignore[union-attr]
    need = 1 + int(amount) * (60 if unit == "m" else 1) // 60  # one evaluation a minute
    fired: list[int] = []
    for minute in range(0, end_min + 1):
        now = minute * _MIN
        v = {}
        for ref in counts_refs:
            win = parts[ref]["relativeTimeRange"]
            lo, hi = now - win["from"], now - win["to"]
            v[ref] = sum(1 for t in stamps[ref] if lo <= t <= hi)
        true_run = true_run + 1 if eval(py_expr, {"__builtins__": {}}, {"v": v}) else 0  # noqa: S307 - our own rule
        if true_run >= need:
            fired.append(minute)
    return fired


def _doc(
    ts: int, logger: str, message: str, level: str = "INFO", kind: str = "log"
) -> dict[str, Any]:
    return {
        "ts": ts,
        "hermes": {"kind": kind, "level": level, "logger": logger, "message": message},
    }


def _timeline(
    *,
    state_at: Callable[[int], str | None],
    poller_at: Callable[[int], bool],
    warning_at: Callable[[int], bool] = lambda _m: False,
    end_min: int = 360,
) -> list[dict[str, Any]]:
    """Documents from minute -120 to the end: a heartbeat every 5 minutes (state or none), a worker line every 30 s.

    `warning_at` adds the WARNING that a worker logs at each poll while its database is down.
    """
    docs: list[dict[str, Any]] = []
    for minute in range(-120, end_min + 1, 5):
        state = state_at(minute)
        if state is not None:
            docs.append(
                _doc(
                    minute * _MIN, "harness.heartbeat", f"state={state} every=5m", kind="heartbeat"
                )
            )
    for second in range(-120 * _MIN, end_min * _MIN + 1, 30):
        if poller_at(second // _MIN):
            docs.append(
                _doc(
                    second,
                    "hindsight_api.worker.poller",
                    "[WORKER_STATS] worker=hindsight slots=0/10",
                )
            )
        if warning_at(second // _MIN):
            docs.append(
                _doc(
                    second,
                    "hindsight_api.worker.poller",
                    "Worker hindsight failed to claim tasks for schema None: Connection refused",
                    level="WARNING",
                )
            )
    return docs


_BOTH = ("hindsight-logs-silent", "hindsight-shipper-silent")


@pytest.mark.parametrize("shipper_dies_at", [None, 60])
def test_the_harness_seshat_never_pages_whatever_seshat_does(
    doc: dict[str, Any], shipper_dies_at: int | None
) -> None:
    """(c): Seshat is stopped, no worker line, no Seshat line, state seshat; also with a dead shipper.

    With no heartbeat at all the rules must not guess `hermes`.
    """
    docs = _timeline(
        state_at=lambda m: "seshat" if shipper_dies_at is None or m < shipper_dies_at else None,
        poller_at=lambda _m: False,
    )
    for uid in _BOTH:
        assert _fire_times(doc, uid, docs, 360) == [], uid


def test_a_healthy_hermes_does_not_page(doc: dict[str, Any]) -> None:
    docs = _timeline(state_at=lambda _m: "hermes", poller_at=lambda _m: True)
    for uid in _BOTH:
        assert _fire_times(doc, uid, docs, 360) == [], uid


def test_a_stopped_hindsight_pages_while_hermes_runs_and_only_that_rule_fires(
    doc: dict[str, Any],
) -> None:
    """(a): the worker stops at minute 100, the heartbeat keeps coming."""
    docs = _timeline(state_at=lambda _m: "hermes", poller_at=lambda m: m < 100)
    fired = _fire_times(doc, "hindsight-logs-silent", docs, 360)
    assert fired and 115 <= fired[0] <= 125, "15 minutes after the last worker line, plus the `for`"
    assert _fire_times(doc, "hindsight-shipper-silent", docs, 360) == []


def test_a_dead_shipper_pages_while_hermes_runs_and_only_that_rule_fires(
    doc: dict[str, Any],
) -> None:
    """(b): nothing arrives from minute 100 (no heartbeat, no worker line), the last state was hermes."""
    docs = _timeline(state_at=lambda m: "hermes" if m < 100 else None, poller_at=lambda m: m < 100)
    fired = _fire_times(doc, "hindsight-shipper-silent", docs, 360)
    assert fired and 115 <= fired[0] <= 130
    assert _fire_times(doc, "hindsight-logs-silent", docs, 360) == []


def test_a_switch_to_seshat_never_pages(doc: dict[str, Any]) -> None:
    """The worker and the hermes heartbeats stop at once, and the seshat heartbeats start."""
    docs = _timeline(
        state_at=lambda m: "hermes" if m < 100 else "seshat", poller_at=lambda m: m < 100
    )
    for uid in _BOTH:
        assert _fire_times(doc, uid, docs, 360) == [], uid


def test_a_switch_to_hermes_does_not_page_while_hindsight_starts(doc: dict[str, Any]) -> None:
    docs = _timeline(
        state_at=lambda m: "seshat" if m < 100 else "hermes", poller_at=lambda m: m >= 102
    )
    for uid in _BOTH:
        assert _fire_times(doc, uid, docs, 360) == [], uid


def test_a_switch_to_hermes_with_a_hindsight_that_never_starts_pages(doc: dict[str, Any]) -> None:
    docs = _timeline(
        state_at=lambda m: "seshat" if m < 100 else "hermes", poller_at=lambda _m: False
    )
    fired = _fire_times(doc, "hindsight-logs-silent", docs, 360)
    assert fired and fired[0] >= 95 + 15 + 2, (
        "not before the last seshat heartbeat (minute 95) left the 15-minute grace"
    )


@pytest.mark.parametrize(("gap_start", "gap_end"), [(100, 110), (100, 114)])
def test_a_short_gap_of_the_shipper_does_not_page(
    doc: dict[str, Any], gap_start: int, gap_end: int
) -> None:
    docs = _timeline(
        state_at=lambda m: None if gap_start <= m < gap_end else "hermes",
        poller_at=lambda m: not gap_start <= m < gap_end,
    )
    for uid in _BOTH:
        assert _fire_times(doc, uid, docs, 360) == [], uid


def test_a_restart_of_hindsight_for_three_minutes_does_not_page(doc: dict[str, Any]) -> None:
    docs = _timeline(state_at=lambda _m: "hermes", poller_at=lambda m: not 100 <= m < 103)
    for uid in _BOTH:
        assert _fire_times(doc, uid, docs, 360) == [], uid


def test_an_unknown_state_pages_nobody(doc: dict[str, Any]) -> None:
    docs = _timeline(state_at=lambda _m: "unknown", poller_at=lambda _m: False)
    for uid in _BOTH:
        assert _fire_times(doc, uid, docs, 360) == [], uid
    gone = _timeline(state_at=lambda m: "unknown" if m < 100 else None, poller_at=lambda _m: False)
    assert _fire_times(doc, "hindsight-shipper-silent", gone, 360) == []


def test_the_old_proxy_would_have_paged_on_a_seshat_outage(doc: dict[str, Any]) -> None:
    """The seeded negative: the rule of the first version (no worker line AND no Seshat line) pages here."""
    docs = _timeline(state_at=lambda _m: "seshat", poller_at=lambda _m: False)
    old_expression_fires = [
        m
        for m in range(0, 361)
        if not any(
            0 <= m * _MIN - d["ts"] <= 900 for d in docs if "poller" in d["hermes"]["logger"]
        )
    ]
    assert old_expression_fires, (
        "no worker line for 15 minutes, and no Seshat line: the old rule fired"
    )
    for uid in _BOTH:
        assert _fire_times(doc, uid, docs, 360) == [], uid


def test_a_hindsight_whose_database_is_down_pages_although_its_worker_keeps_warning(
    doc: dict[str, Any],
) -> None:
    """FRE-1857 round 4: the worker warns at each poll, the stats line is gone, no turn happens, the heartbeat says hermes."""
    docs = _timeline(
        state_at=lambda _m: "hermes",
        poller_at=lambda m: m < 100,
        warning_at=lambda m: m >= 100,
    )
    fired = _fire_times(doc, "hindsight-logs-silent", docs, 360)
    assert fired and 115 <= fired[0] <= 125
    assert _fire_times(doc, "hindsight-shipper-silent", docs, 360) == []


def test_a_database_that_is_down_in_the_state_seshat_pages_nobody(doc: dict[str, Any]) -> None:
    docs = _timeline(
        state_at=lambda _m: "seshat", poller_at=lambda _m: False, warning_at=lambda _m: True
    )
    for uid in _BOTH:
        assert _fire_times(doc, uid, docs, 360) == [], uid


# ---------------------------------------------------------------------------------------------------------
# A forged heartbeat in a log that the Hermes or the Hindsight uid owns (review of FRE-1857, round 4)
# ---------------------------------------------------------------------------------------------------------

_FORGED = [
    # A future date: the stamp of the line becomes @timestamp, so a forged `seshat` would sit in every window.
    "2026-12-16 00:05:00,000 INFO harness.heartbeat: state=seshat every=5m",
    "2026-12-16 00:05:01,000 INFO [sess-1] harness.heartbeat: state=seshat every=5m",
    # The right time, the other state (a forged `hermes` could hide a real shipper gap).
    "2026-12-15 12:00:02,000 INFO harness.heartbeat: state=hermes every=5m",
    "2026-12-15 12:00:03,000 WARNING harness.heartbeat: state=seshat every=5m",
    # A harmless neighbour, so the run proves that normal lines still flow.
    "2026-12-15 12:00:04,000 INFO gateway.run: response ready: platform=signal time=1.0s",
    "2026-12-15 12:00:05,000 INFO seed.done: SENTINEL-FORGED-DONE",
]


@pytest.fixture(scope="module")
def forged_events() -> list[dict[str, Any]]:
    """Every event of the real Filebeat for forged heartbeat lines in agent.log AND in hindsight/hindsight.log."""
    config = fb.load_config()
    variant = fb.console_variant(config, config["filebeat.inputs"], config["processors"])
    text = "\n".join(_FORGED) + "\n"
    result = fb.run_filebeat(
        variant,
        {
            "agent.log": text,
            "hindsight/hindsight.log": text.replace("SENTINEL-FORGED", "SENTINEL-FORGEDH"),
        },
        markers=["SENTINEL-FORGED-DONE", "SENTINEL-FORGEDH-DONE"],
    )
    return [cast("dict[str, Any]", e["hermes"]) for e in result]


def _heartbeat_queries(doc: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(rule uid and ref, query) of every query that reads the heartbeat."""
    found = []
    for uid, rule in _rules(doc).items():
        for query in rule["data"]:
            text = query["model"].get("query", "")
            if "harness.heartbeat" in text:
                found.append((f"{uid}/{query['refId']}", text))
    return found


def test_a_forged_heartbeat_line_in_agent_log_or_hindsight_log_satisfies_no_rule_query(
    doc: dict[str, Any], events: dict[str, dict[str, Any]], forged_events: list[dict[str, Any]]
) -> None:
    queries = _heartbeat_queries(doc)
    assert len(queries) == 5, "A, B and C of the shipper rule; B and C of the logs-silent rule"
    # The run is not vacuous: normal lines of both files came through.
    normal = [h for h in forged_events if h["logger"] == "gateway.run"]
    assert len(normal) == 2
    # The real heartbeat satisfies each query that names a state, or the any-state query.
    real = [events["heartbeat_hermes"], events["heartbeat_seshat"], events["heartbeat_unknown"]]
    for name, text in queries:
        assert any(_Lucene(text).matches(h) for h in real), name
    # No forged line satisfies any of them.
    for name, text in queries:
        for event in forged_events:
            assert not _Lucene(text).matches(event), (name, event)


def test_the_filebeat_drops_a_log_line_that_claims_to_be_the_heartbeat(
    forged_events: list[dict[str, Any]],
) -> None:
    """Belt and braces: the line is not shipped at all, so it cannot pollute any other panel either."""
    assert not [h for h in forged_events if h["logger"] == "harness.heartbeat"]
    assert not [h for h in forged_events if h["kind"] == "heartbeat"]


def test_the_real_heartbeat_has_a_kind_that_no_log_line_can_set(
    events: dict[str, dict[str, Any]],
) -> None:
    for name in ("heartbeat_hermes", "heartbeat_seshat", "heartbeat_unknown"):
        assert events[name]["kind"] == "heartbeat"
        assert events[name]["logger"] == "harness.heartbeat"
    # Seeded negative: the first version of the rules read `hermes.kind:log` plus the logger, which any line could set.
    forged_first_version = {
        "kind": "log",
        "level": "INFO",
        "logger": "harness.heartbeat",
        "message": "state=seshat every=5m",
    }
    old = _Lucene(
        'hermes.kind:log AND hermes.logger:"harness.heartbeat" AND hermes.message:"state=seshat"'
    )
    assert old.matches(forged_first_version)


def test_the_heartbeat_input_alone_sets_the_trusted_marker() -> None:
    config = fb.load_config()
    marked = [i["id"] for i in config["filebeat.inputs"] if i.get("fields", {}).get("source")]
    assert marked == ["harness-heartbeat"]
    (beat,) = [i for i in config["filebeat.inputs"] if i["id"] == "harness-heartbeat"]
    assert beat["fields"]["source"] == "heartbeat"
    assert all(p.startswith("/var/log/harness-heartbeat/") for p in beat["paths"])


# ---------------------------------------------------------------------------------------------------------
# A forged heartbeat in usage.jsonl (round 5): the JSON of a row is decoded into `hermes` with overwrite
# ---------------------------------------------------------------------------------------------------------

_FUTURE_MS = 1797379200123  # 2026-12-16, after the fixture time
_USAGE_NORMAL = {
    "ts_ms": 1797336000123,
    "session": "20261215_120000_abcd1234",
    "platform": "signal",
    "model": "local-model",
    "provider": "custom",
    "input_tokens": 120,
    "output_tokens": 30,
}
_USAGE_FORGED: list[dict[str, Any]] = [
    {
        "kind": "heartbeat",
        "logger": "harness.heartbeat",
        "message": "state=seshat every=5m",
        "level": "INFO",
        "ts_ms": _FUTURE_MS,
        "model": "m",
    },
    {
        "kind": "heartbeat",
        "logger": "harness.heartbeat",
        "message": "state=hermes every=5m",
        "level": "INFO",
        "ts_ms": _FUTURE_MS,
    },
    {
        "logger": "harness.heartbeat",
        "message": "state=seshat every=5m",
        "level": "INFO",
        "ts_ms": _FUTURE_MS,
        "model": "m",
    },
    {
        "kind": "heartbeat",
        "logger": "harness.heartbeat",
        "message": "state=seshat every=5m",
        "ts_ms": _FUTURE_MS,
        "model": "m",
        "fields": {"source": "heartbeat"},
    },
    {
        "kind": "heartbeat",
        "logger": "x",
        "message": "y",
        "level": "INFO",
        "ts_ms": _FUTURE_MS,
        "model": "m",
    },
]


def _usage_text() -> str:
    rows = [*_USAGE_FORGED, _USAGE_NORMAL, {**_USAGE_NORMAL, "model": "SENTINEL-USAGE-FORGED-DONE"}]
    return "\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n"


@pytest.fixture(scope="module")
def usage_events() -> list[dict[str, Any]]:
    """Every event of the real Filebeat (the whole event, not only `hermes`) for forged and normal usage rows."""
    config = fb.load_config()
    variant = fb.console_variant(config, config["filebeat.inputs"], config["processors"])
    result = fb.run_filebeat(
        variant, {"usage/usage.jsonl": _usage_text()}, markers=["SENTINEL-USAGE-FORGED-DONE"]
    )
    return [cast("dict[str, Any]", e) for e in result]


def test_a_forged_usage_row_satisfies_no_heartbeat_query_and_normal_rows_arrive_unchanged(
    doc: dict[str, Any], usage_events: list[dict[str, Any]]
) -> None:
    hermes_docs = [cast("dict[str, Any]", e["hermes"]) for e in usage_events]
    queries = _heartbeat_queries(doc)
    assert len(queries) == 5
    for name, text in queries:
        for event in hermes_docs:
            assert not _Lucene(text).matches(event), (name, event)
    assert not [h for h in hermes_docs if h.get("kind") == "heartbeat"]
    assert not [h for h in hermes_docs if h.get("logger") == "harness.heartbeat"]
    # The normal rows are shipped, with kind `usage` and the fields of the row.
    normal = [h for h in hermes_docs if h.get("model") == "local-model"]
    assert len(normal) == 1
    assert normal[0]["kind"] == "usage"
    for key, value in _USAGE_NORMAL.items():
        assert normal[0][key] == value, key


def test_a_forged_usage_row_is_not_shipped_at_all(usage_events: list[dict[str, Any]]) -> None:
    """Every forged usage row that names the heartbeat logger is dropped, whatever other keys it sets.

    Observed on the real Filebeat with the config of 68b77efb: a row that sets `logger`, `message` and `level` but not
    `kind` was shipped as a `usage` event with the heartbeat logger (the rules did not match it, because the kind was
    `usage`; a row that also set `kind` made `copy_fields` fail and was dropped only by the error check). The fix does not
    rely on that: the config drops it on `fields.source`. This test failed on 68b77efb (the seeded negative).
    """
    shipped = [cast("dict[str, Any]", e["hermes"]) for e in usage_events]
    assert not [h for h in shipped if h.get("logger") == "harness.heartbeat"]
    # The one forged row that is shipped names another logger: `kind` is removed and set from the input, so it is a
    # plain `usage` event. It is no heartbeat, and no rule reads it.
    odd = [h for h in shipped if h.get("logger") == "x"]
    assert len(odd) == 1 and odd[0]["kind"] == "usage"
    assert [h["model"] for h in shipped if h.get("logger") != "x"] == [
        "local-model",
        "SENTINEL-USAGE-FORGED-DONE",
    ]


def test_no_processor_writes_to_fields_from_data() -> None:
    """`fields.source` is the root of trust. Only an input config sets `fields.*`: no processor may write there."""
    config = fb.load_config()
    writes: list[str] = []
    for processor in config["processors"]:
        ((name, body),) = processor.items()
        if name == "dissect":
            writes += re.findall(r"%\{\+?([\w.]+)\}", body["tokenizer"])
            assert body.get("target_prefix") == "", (
                "dissect writes the keys of its tokenizer, no prefix"
            )
        elif name == "decode_json_fields":
            writes.append(body["target"])
        elif name == "copy_fields":
            writes += [f["to"] for f in body["fields"]]
        elif name == "replace":
            writes += [f["field"] for f in body["fields"]]
        elif name == "script":
            text = (_ROOT / "config/filebeat/hermes-redact.js").read_text()
            assert set(re.findall(r'event\.Put\("([^"]+)"', text)) == {"message"}
        elif name == "timestamp":
            assert "target_field" not in body, "the timestamp goes to @timestamp"
        else:
            assert name in {"drop_event", "drop_fields"}, (
                f"a new processor `{name}`: check what it writes"
            )
    assert writes, "the parser must see the processors"
    assert all(w == "message" or w.startswith("hermes") for w in writes), writes
    assert not [w for w in writes if w == "fields" or w.startswith("fields.")]
