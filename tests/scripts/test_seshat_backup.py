# ruff: noqa: D103
"""FRE-1881: the nightly Seshat backup (infrastructure/backup/seshat-backup).

The script runs for real against the doubles of `seshat_backup_rig.py`. The live proof is the guide
docs/guides/SESHAT_BACKUP.md and the PR body.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.scripts.seshat_backup_rig import (
    BACKUP,
    DEFAULT_PATTERNS,
    ES_PASSWORD,
    SECRET,
    TOPIC,
    TS,
    Rig,
    make_rig,
    requires_tools,
)
from tests.scripts.test_hindsight_backup import key_pair  # noqa: F401 - the fixture

SECRETS = (SECRET, ES_PASSWORD, TOPIC)


@pytest.fixture
def rig(tmp_path: Path, key_pair: tuple[Path, Path]) -> Iterator[Rig]:  # noqa: F811
    yield from make_rig(tmp_path, key_pair)


def _decrypt(rig: Rig, body: bytes) -> bytes:
    return subprocess.run(  # noqa: S603 - fixed argv
        ["gpg", "--homedir", str(rig.private_home), "--batch", "--decrypt"],
        input=body,
        capture_output=True,
        check=True,
    ).stdout


def _docker_lines(rig: Rig) -> list[str]:
    return rig.log("docker")


def _index_of(lines: list[str], needle: str) -> int:
    return next(i for i, line in enumerate(lines) if needle in line)


# ---------------------------------------------------------------------------------------------------------
# 1. The whole run: the right commands, three stores, an encrypted copy of each
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_a_full_run_copies_all_three_stores_and_builds_the_commands_from_the_defaults(
    rig: Rig,
) -> None:
    done = rig.run()
    assert done.returncode == 0, done.stderr
    docker = _docker_lines(rig)
    # Postgres: one dump as the superuser of the container, the custom format, checked by pg_restore --list.
    assert "exec cid" not in "".join(docker)
    assert any(
        line == "exec pgcid0123456 pg_dump -Fc -U agent -d personal_agent" for line in docker
    )
    assert any("pg_restore --list" in line for line in docker)
    # Containers are found by compose labels, never by `docker compose`.
    assert any(
        "label=com.docker.compose.project=seshat" in line
        and "label=com.docker.compose.service=postgres" in line
        for line in docker
    )
    assert not any(line.startswith("compose") for line in docker)
    # Neo4j: count, stop, one-shot dump of the SAME image, start, answer, in this order.
    first_count = _index_of(docker, "exec n4cid0123456 sh -c")
    stop = _index_of(docker, "stop -t 120 n4cid0123456")
    dump = _index_of(
        docker, "neo4j-admin database dump neo4j --to-path=/backups --overwrite-destination=true"
    )
    start = _index_of(docker, "start n4cid0123456")
    assert first_count < stop < dump < start
    assert "neo4j:5.26.33-community@sha256:abc123" in docker[dump]
    assert "--network none" in docker[dump] and "--volumes-from n4cid0123456" in docker[dump]
    assert rig.n4_state() == "running"
    assert not (rig.backup_dir / ".neo4j-stopped-by-backup").exists()
    # Every store has its copy locally and in R2: the encrypted object, its hash object, and (es, neo4j) its counts.
    assert sorted(
        p.name
        for p in rig.backup_dir.glob("seshat-*")
        if not p.name.endswith((".sha256", ".counts"))
    ) == [
        f"seshat-es-{TS}.ndjson.gz",
        f"seshat-neo4j-{TS}.dump",
        f"seshat-pg-{TS}.dump",
    ]
    assert rig.remote(".gpg") == [
        f"seshat-es-{TS}.ndjson.gz.gpg",
        f"seshat-neo4j-{TS}.dump.gpg",
        f"seshat-pg-{TS}.dump.gpg",
    ]
    assert rig.remote(".sha256") == [
        f"seshat-es-{TS}.ndjson.gz.sha256",
        f"seshat-neo4j-{TS}.dump.sha256",
        f"seshat-pg-{TS}.dump.sha256",
    ]
    assert rig.remote(".counts") == [
        f"seshat-es-{TS}.ndjson.gz.counts",
        f"seshat-neo4j-{TS}.dump.counts",
    ]
    assert rig.s3.bad_requests == []
    # The object decrypts with the private key to exactly the local file, and its metadata carries the hash.
    for name in (f"seshat-pg-{TS}.dump", f"seshat-neo4j-{TS}.dump", f"seshat-es-{TS}.ndjson.gz"):
        plain = (rig.backup_dir / name).read_bytes()
        remote = rig.s3.objects[f"{name}.gpg"]
        assert _decrypt(rig, remote.body) == plain
        assert remote.headers["x-amz-meta-sha256"] == hashlib.sha256(plain).hexdigest()
        assert (rig.backup_dir / f"{name}.sha256").read_text().split()[0] == hashlib.sha256(
            plain
        ).hexdigest()
    # The counts that a restore check compares with.
    assert (
        rig.backup_dir / f"seshat-neo4j-{TS}.dump.counts"
    ).read_text() == "nodes\t100\nrelationships\t50\n"
    assert (rig.backup_dir / f"seshat-es-{TS}.ndjson.gz.counts").read_text() == (
        "agent-captains-captures-2026-12\t2\nagent-captains-reflections-2026-12\t1\n"
        "agent-insights-2026-12\t2\nuser-turn-ratings-2026-12\t3\n"
    )
    # Folder and files are private.
    assert oct(rig.backup_dir.stat().st_mode & 0o777) == "0o700"
    assert all(oct(p.stat().st_mode & 0o777) == "0o600" for p in rig.backup_dir.glob("seshat-*"))
    # The script never pushes its own success or failure.
    assert rig.ntfy.posts == []


@requires_tools
def test_the_elasticsearch_export_asks_for_the_non_log_indices_only_as_the_backup_user(
    rig: Rig,
) -> None:
    done = rig.run("--store", "elasticsearch")
    assert done.returncode == 0, done.stderr
    first = rig.es.requests[0]
    assert first[0] == "GET" and first[2] == "seshat_backup"
    for pattern in DEFAULT_PATTERNS:
        assert pattern in first[1]
    assert "agent-logs" not in first[1]
    assert {user for _, _, user in rig.es.requests} == {"seshat_backup"}
    assert rig.es.bad_auth == []
    # The export is NDJSON: for each index one settings-and-mapping line, then one line for each document.
    lines = [
        json.loads(line)
        for line in gzip.decompress(
            (rig.backup_dir / f"seshat-es-{TS}.ndjson.gz").read_bytes()
        ).splitlines()
    ]
    metas = [line for line in lines if line.get("_meta") == "index"]
    assert [m["name"] for m in metas] == [
        "agent-captains-captures-2026-12",
        "agent-captains-reflections-2026-12",
        "agent-insights-2026-12",
        "user-turn-ratings-2026-12",
    ]
    for meta in metas:  # the identity and the lifecycle of the source index are not exported
        assert set(meta["settings"]) == {"number_of_shards", "number_of_replicas"}
        assert (
            "blocks" not in meta["settings"]
        )  # index.blocks.write would make a restored index refuse every bulk item
        assert meta["mappings"]["properties"]["trace_id"] == {"type": "keyword"}
    docs = [line for line in lines if "_source" in line]
    assert len(docs) == 8
    assert {d["_index"] for d in docs} == {m["name"] for m in metas}  # no log index in the export
    assert any(d["_source"].get("title") == "line\nbreak é" for d in docs)


@requires_tools
def test_the_export_pages_through_an_index_with_search_after(rig: Rig) -> None:
    rig.es.indices = {
        "user-turn-ratings-2026-12": [{"_id": f"r{i}", "_source": {"n": i}} for i in range(11)]
    }
    done = rig.run(
        "--store",
        "elasticsearch",
        SESHAT_BACKUP_ES_PAGE_SIZE="4",
        SESHAT_BACKUP_ES_INDICES="user-turn-ratings-*",
    )
    assert done.returncode == 0, done.stderr
    searches = [r for r in rig.es.requests if r[1] == "/_search"]
    assert len(searches) == 4  # 4 + 4 + 3 documents, then an empty page
    counts = (rig.backup_dir / f"seshat-es-{TS}.ndjson.gz.counts").read_text()
    assert counts == "user-turn-ratings-2026-12\t11\n"


@requires_tools
def test_the_commands_follow_the_settings(rig: Rig) -> None:
    done = rig.run(
        SESHAT_BACKUP_COMPOSE_PROJECT="other",
        SESHAT_BACKUP_PG_SERVICE="postgres-test",
        SESHAT_BACKUP_PG_USER="dba",
        SESHAT_BACKUP_PG_DB="seshat_db",
        SESHAT_BACKUP_NEO4J_SERVICE="neo4j-test",
        SESHAT_BACKUP_NEO4J_DB="graph",
        SESHAT_BACKUP_NEO4J_STOP_SECONDS="30",
        SESHAT_BACKUP_ES_INDICES="user-turn-ratings-*",
        SESHAT_BACKUP_ES_USER="other_user",
    )
    # The Elasticsearch double only accepts seshat_backup, so the store fails; the other two follow the settings.
    docker = _docker_lines(rig)
    assert any(line == "exec pgcid0123456 pg_dump -Fc -U dba -d seshat_db" for line in docker)
    assert any("label=com.docker.compose.project=other" in line for line in docker)
    assert any("label=com.docker.compose.service=neo4j-test" in line for line in docker)
    assert any("stop -t 30 n4cid0123456" in line for line in docker)
    assert any("neo4j-admin database dump graph --to-path=/backups" in line for line in docker)
    assert done.returncode != 0 and "elasticsearch" in done.stderr
    assert rig.es.requests == []  # every request was refused before a route was taken
    assert rig.es.bad_auth and rig.es.bad_auth[0].startswith("GET /user-turn-ratings-*")


# ---------------------------------------------------------------------------------------------------------
# 2. One store fails: the others are still copied, the run fails, the failed store is named
# ---------------------------------------------------------------------------------------------------------


FAILURES = {
    "postgres": {"STUB_DUMP": "fail_midway"},
    "elasticsearch": {"SESHAT_BACKUP_ES_PASSWORD": ""},
    "neo4j": {"STUB_N4_DUMP": "fail"},
}


@requires_tools
@pytest.mark.parametrize("failing", sorted(FAILURES))
def test_one_failing_store_does_not_stop_the_others_and_fails_the_run(
    rig: Rig, failing: str
) -> None:
    done = rig.run(**FAILURES[failing])
    assert done.returncode != 0
    assert f"these stores failed: {failing} " in done.stderr
    assert f"store {failing}: FAILED" in done.stderr
    shorts = {"postgres": "pg", "elasticsearch": "es", "neo4j": "neo4j"}
    for store, short in shorts.items():
        copied = [k for k in rig.remote(".gpg") if k.startswith(f"seshat-{short}-")]
        if store == failing:
            assert copied == [], store
            # No file with a final name for the failed store, and no partial file.
            assert not list(rig.backup_dir.glob(f"seshat-{short}-*")), store
        else:
            assert copied, store
            assert f"store {store}: ok" in done.stdout
    assert not list(rig.backup_dir.glob(".seshat-*.partial"))
    assert not list(rig.backup_dir.glob(".work.*"))
    assert rig.ntfy.posts == []  # the unit pushes, the script does not
    assert rig.n4_state() == "running"


@requires_tools
def test_every_failing_store_is_named_when_all_three_fail(rig: Rig) -> None:
    done = rig.run(STUB_DUMP="empty", SESHAT_BACKUP_ES_PASSWORD="", STUB_N4_DUMP="fail")
    assert done.returncode != 0
    assert "these stores failed: postgres elasticsearch neo4j " in done.stderr
    assert rig.remote(".gpg") == []
    assert (
        rig.n4_state() == "running"
    )  # Neo4j was stopped for the dump, and the job started it again


@requires_tools
def test_a_postgres_dump_that_pg_restore_cannot_read_is_not_kept(rig: Rig) -> None:
    done = rig.run("--store", "postgres", STUB_RESTORE="bad")
    assert done.returncode != 0 and "pg_restore --list does not read the dump" in done.stderr
    assert list(rig.backup_dir.glob("seshat-pg-*")) == []
    assert rig.remote(".gpg") == []


@requires_tools
def test_a_missing_postgres_container_fails_the_store(rig: Rig) -> None:
    done = rig.run("--store", "postgres", STUB_PG="down")
    assert done.returncode != 0 and "is not running" in done.stderr


@requires_tools
def test_an_export_whose_count_differs_from_the_point_in_time_total_fails(rig: Rig) -> None:
    rig.es.total_skew["agent-insights-2026-12"] = 1
    done = rig.run("--store", "elasticsearch")
    assert done.returncode != 0
    assert "agent-insights-2026-12 has 2 documents, and its point in time has 3" in done.stderr
    assert rig.remote(".gpg") == []


@requires_tools
def test_a_search_error_fails_the_store(rig: Rig) -> None:
    rig.es.fail_search.add("user-turn-ratings-2026-12")
    done = rig.run("--store", "elasticsearch")
    assert done.returncode != 0 and "the search of user-turn-ratings-2026-12 failed" in done.stderr


@requires_tools
def test_a_pattern_without_an_index_fails_the_store_after_the_other_indices_are_copied(
    rig: Rig,
) -> None:
    """With security on, a pattern that the role does not cover matches nothing: that must not stay green."""
    del rig.es.indices["agent-captains-captures-2026-12"]
    done = rig.run("--store", "elasticsearch")
    assert done.returncode != 0
    assert "no index matches agent-captains-captures-*" in done.stderr
    assert "no index matches: agent-captains-captures-*" in done.stderr
    assert "0 index(es) match agent-captains-captures-*" in done.stdout
    assert rig.remote(".gpg") == [
        f"seshat-es-{TS}.ndjson.gz.gpg"
    ]  # the other three families are copied
    rig.es.indices = {"agent-logs-2026-12": [{"_id": "l", "_source": {}}]}
    none = rig.run("--store", "elasticsearch")
    assert none.returncode != 0 and "no index matches any of" in none.stderr


# ---------------------------------------------------------------------------------------------------------
# 3. Neo4j: stopped by the job, started by the job, and only then
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_a_neo4j_that_the_harness_stopped_is_dumped_offline_and_not_started(rig: Rig) -> None:
    done = rig.run("--store", "neo4j", STUB_N4="stopped")
    assert done.returncode == 0, done.stderr
    docker = _docker_lines(rig)
    assert not any(line.startswith(("stop ", "start ")) for line in docker)
    assert not any("sh -c" in line for line in docker)  # no count is possible offline
    assert rig.n4_state() == "stopped"
    assert (rig.backup_dir / f"seshat-neo4j-{TS}.dump.counts").read_text() == (
        "nodes\tunknown\nrelationships\tunknown\n"
    )
    assert "dump offline" in done.stdout


@requires_tools
def test_a_failed_neo4j_dump_starts_neo4j_again_and_leaves_no_marker(rig: Rig) -> None:
    done = rig.run("--store", "neo4j", STUB_N4_DUMP="fail")
    assert done.returncode != 0 and "neo4j-admin dump failed" in done.stderr
    docker = _docker_lines(rig)
    assert _index_of(docker, "stop -t") < _index_of(docker, "start n4cid0123456")
    assert rig.n4_state() == "running"
    assert not (rig.backup_dir / ".neo4j-stopped-by-backup").exists()
    assert rig.remote(".gpg") == []


@requires_tools
def test_the_count_fails_before_anything_is_stopped(rig: Rig) -> None:
    done = rig.run("--store", "neo4j", STUB_N4_COUNT_FAIL="1")
    assert done.returncode != 0 and "nothing was stopped" in done.stderr
    assert not any(line.startswith("stop ") for line in _docker_lines(rig))
    assert rig.n4_state() == "running"


@requires_tools
def test_a_neo4j_that_does_not_answer_after_the_start_fails_the_run_but_the_dump_is_copied(
    rig: Rig,
) -> None:
    done = rig.run("--store", "neo4j", STUB_N4_SLOW="99")
    assert done.returncode != 0
    assert "Neo4j did not answer within 3s after the start" in done.stderr
    assert "the dump was copied" in done.stderr
    # A good dump is not lost: it has its final name, its hash and its counts, and it is in R2.
    assert (rig.backup_dir / f"seshat-neo4j-{TS}.dump").read_bytes() == b"NEO4J-DUMP-STUB"
    assert (rig.backup_dir / f"seshat-neo4j-{TS}.dump.counts").exists()
    assert rig.remote(".gpg") == [f"seshat-neo4j-{TS}.dump.gpg"]
    assert rig.n4_state() == "running"


@requires_tools
def test_a_neo4j_that_answers_late_is_waited_for(rig: Rig) -> None:
    done = rig.run("--store", "neo4j", STUB_N4_SLOW="2")
    assert done.returncode == 0, done.stderr
    assert "answering again" in done.stdout


@requires_tools
def test_a_neo4j_that_cannot_start_fails_loudly_copies_the_dump_and_ensure_up_finishes_the_start(
    rig: Rig,
) -> None:
    done = rig.run("--store", "neo4j", STUB_N4_START_FAIL="1")
    assert done.returncode != 0 and "Neo4j did not start again" in done.stderr
    assert rig.remote(".gpg") == [f"seshat-neo4j-{TS}.dump.gpg"]
    marker = rig.backup_dir / ".neo4j-stopped-by-backup"
    assert marker.read_text().strip() == "n4cid0123456"
    assert rig.n4_state() == "stopped"
    # The ExecStopPost step of the unit: now the start works.
    again = rig.run("--ensure-neo4j-up")
    assert again.returncode == 0, again.stderr
    assert rig.n4_state() == "running" and not marker.exists()


@requires_tools
def test_ensure_up_never_starts_a_container_that_the_job_did_not_stop(rig: Rig) -> None:
    (rig.tmp / "n4.state").write_text("stopped\n")  # the harness stopped it
    done = rig.run("--ensure-neo4j-up")
    assert done.returncode == 0
    assert not any(line.startswith("start ") for line in _docker_lines(rig))
    assert rig.n4_state() == "stopped"


@requires_tools
def test_ensure_up_only_drops_the_marker_when_neo4j_runs_already(rig: Rig) -> None:
    rig.backup_dir.mkdir(mode=0o700)
    (rig.backup_dir / ".neo4j-stopped-by-backup").write_text("n4cid0123456\n")
    done = rig.run("--ensure-neo4j-up")
    assert done.returncode == 0
    assert not (rig.backup_dir / ".neo4j-stopped-by-backup").exists()
    assert not any(line.startswith("start ") for line in _docker_lines(rig))


@requires_tools
def test_the_dump_container_is_removed_before_neo4j_starts_after_a_failed_dump(rig: Rig) -> None:
    done = rig.run("--store", "neo4j", STUB_N4_DUMP="hang_leave")
    assert done.returncode != 0
    docker = _docker_lines(rig)
    removes = [i for i, line in enumerate(docker) if line.startswith("rm -f dumpcid0123456")]
    start = _index_of(docker, "start n4cid0123456")
    assert removes and removes[-1] < start  # the one-shot container was gone before Neo4j started
    assert (
        "--name seshat-backup-neo4j-dump" in docker[_index_of(docker, "neo4j-admin database dump")]
    )
    assert rig.n4_state() == "running"
    assert not (rig.tmp / "dump.running").exists()


@requires_tools
def test_ensure_up_removes_a_running_dump_container_first_and_never_starts_over_it(
    rig: Rig,
) -> None:
    rig.backup_dir.mkdir(mode=0o700)
    (rig.backup_dir / ".neo4j-stopped-by-backup").write_text("n4cid0123456\n")
    (rig.tmp / "n4.state").write_text("stopped\n")
    (rig.tmp / "dump.running").touch()
    done = rig.run("--ensure-neo4j-up")
    assert done.returncode == 0, done.stderr
    docker = _docker_lines(rig)
    assert _index_of(docker, "rm -f dumpcid0123456") < _index_of(docker, "start n4cid0123456")
    # When the container cannot be removed, Neo4j is NOT started and the run fails with the command to finish by hand.
    (rig.backup_dir / ".neo4j-stopped-by-backup").write_text("n4cid0123456\n")
    (rig.tmp / "n4.state").write_text("stopped\n")
    (rig.tmp / "dump.running").touch()
    (rig.tmp / "docker.log").unlink()
    stuck = rig.run("--ensure-neo4j-up", STUB_RM_FAIL="1")
    assert stuck.returncode != 0 and "Neo4j was NOT started" in stuck.stderr
    assert not any(line.startswith("start ") for line in _docker_lines(rig))
    assert rig.n4_state() == "stopped"


@requires_tools
def test_a_leftover_dump_container_of_an_earlier_run_is_removed_before_the_dump(rig: Rig) -> None:
    (rig.tmp / "dump.running").touch()
    done = rig.run("--store", "neo4j")
    assert done.returncode == 0, done.stderr
    docker = _docker_lines(rig)
    assert _index_of(docker, "rm -f dumpcid0123456") < _index_of(
        docker, "neo4j-admin database dump"
    )


# ---------------------------------------------------------------------------------------------------------
# 4. No secret anywhere; no silent skip; early refusals
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_no_secret_reaches_a_log_a_command_line_or_a_file_name(rig: Rig) -> None:
    ok = rig.run()
    assert ok.returncode == 0
    rig.es.fail_search.add("agent-insights-2026-12")
    bad = rig.run(
        STUB_DUMP="fail_midway", STUB_N4_DUMP="fail", SESHAT_BACKUP_TIMESTAMP="20261221T034600Z"
    )
    assert bad.returncode != 0
    assert (
        "these stores failed: postgres elasticsearch neo4j " in bad.stderr
    )  # every error path ran
    wrong = rig.run("--store", "elasticsearch", SESHAT_BACKUP_ES_PASSWORD="wrong-" + ES_PASSWORD)
    assert (
        wrong.returncode != 0
        and "the index list of Elasticsearch could not be read" in wrong.stderr
    )
    for done in (ok, bad):
        text = rig.everything(done)
        for secret in SECRETS:
            assert secret not in text, secret
    assert "wrong-" + ES_PASSWORD not in rig.everything(wrong)
    # The password of Neo4j is read INSIDE the container: the command line names the variable, never a value.
    n4 = [line for line in _docker_lines(rig) if "n4cid0123456 sh -c" in line]
    assert n4 and all("NEO4J_AUTH" in line and "-e " not in line for line in n4)
    assert not any(
        "docker exec -e" in line or " -e " in line
        for line in _docker_lines(rig)
        if line.startswith("exec")
    )


@requires_tools
def test_a_missing_setting_fails_before_any_container_is_touched(rig: Rig) -> None:
    done = rig.run(SESHAT_BACKUP_S3_BUCKET="")
    assert done.returncode != 0 and "SESHAT_BACKUP_S3_BUCKET is empty" in done.stderr
    assert _docker_lines(rig) == []


@requires_tools
def test_a_missing_public_key_fails_every_store_and_nothing_is_uploaded(rig: Rig) -> None:
    done = rig.run(SESHAT_BACKUP_PUBLIC_KEY_FILE=str(rig.tmp / "nokey.asc"))
    assert done.returncode != 0
    assert "the public key file is missing or unreadable" in done.stderr
    assert "these stores failed: postgres elasticsearch neo4j " in done.stderr
    assert rig.s3.objects == {}
    assert (
        rig.n4_state() == "running"
    )  # Neo4j was stopped for the dump and is up again before the upload step


@requires_tools
def test_a_private_key_file_is_refused(rig: Rig) -> None:
    secret_key = subprocess.run(  # noqa: S603 - fixed argv
        ["gpg", "--homedir", str(rig.private_home), "--armor", "--export-secret-keys"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    path = rig.tmp / "private.asc"
    path.write_text(secret_key)
    done = rig.run("--store", "postgres", SESHAT_BACKUP_PUBLIC_KEY_FILE=str(path))
    assert done.returncode != 0 and "not an armored public key" in done.stderr
    assert rig.remote(".gpg") == []


@requires_tools
def test_too_little_free_space_fails_before_any_store_runs(rig: Rig) -> None:
    done = rig.run(SESHAT_BACKUP_MIN_FREE_MB="999999999")
    assert done.returncode != 0 and "are free in" in done.stderr
    assert _docker_lines(rig) == []


@requires_tools
@pytest.mark.parametrize("args", [(), ("--store", "postgres"), ("--store", "neo4j")])
def test_a_second_run_at_the_same_time_is_refused_also_a_manual_store(
    rig: Rig, args: tuple[str, ...]
) -> None:
    """A manual `--store postgres` could start Neo4j at its exit while the nightly dump runs, so it takes the lock too."""
    rig.backup_dir.mkdir(mode=0o700)
    holder = subprocess.Popen(  # noqa: S603 - fixed argv
        ["flock", str(rig.backup_dir / ".lock"), "sleep", "30"]
    )
    try:
        for _ in range(50):
            if (rig.backup_dir / ".lock").exists():
                break
            subprocess.run(["sleep", "0.1"], check=False)  # noqa: S603, S607
        done = rig.run(*args)
        assert done.returncode != 0 and "another run of the backup is active" in done.stderr
        assert _docker_lines(rig) == []
    finally:
        holder.kill()
        holder.wait()


# ---------------------------------------------------------------------------------------------------------
# 5. Prune: by count and by the lock, per store, and never a Hindsight object
# ---------------------------------------------------------------------------------------------------------


def _seed_remote(rig: Rig, store_ext: str, ages_days: list[float]) -> list[str]:
    keys = []
    for n, age in enumerate(ages_days):
        day = datetime.now(UTC) - timedelta(days=age)
        key = f"seshat-{store_ext}".replace(
            "TS", (day - timedelta(minutes=n)).strftime("%Y%m%dT%H%M%SZ")
        )
        rig.s3.put(key + ".gpg", b"enc", age)
        rig.s3.put(key + ".sha256", b"sha", age)
        keys.append(key + ".gpg")
    return keys


@requires_tools
def test_prune_deletes_only_old_objects_of_the_same_store_and_never_a_hindsight_object(
    rig: Rig,
) -> None:
    old = _seed_remote(rig, "pg-TS.dump", [30, 29, 28, 27])  # four old dumps
    young = _seed_remote(rig, "pg-TS.dump", [3])  # a manual run of three days ago: inside the lock
    other = _seed_remote(
        rig, "es-TS.ndjson.gz", [40, 39, 38, 37]
    )  # another store: this run touches no es object
    rig.s3.put("hindsight-20260101T023000Z.dump.gpg", b"h", 90)
    done = rig.run("--store", "postgres", SESHAT_BACKUP_KEEP="2")
    assert done.returncode == 0, done.stderr
    left = set(rig.s3.objects)
    # KEEP=2: the new dump and `young` are the newest two; the four old ones are outside the count and past the lock.
    for key in old:
        assert key not in left and key.replace(".gpg", ".sha256") not in left
    assert young[0] in left
    assert f"seshat-pg-{TS}.dump.gpg" in left
    for key in other:
        assert key in left
    assert "hindsight-20260101T023000Z.dump.gpg" in left
    assert rig.s3.refused_deletes == []


@requires_tools
def test_prune_keeps_an_object_that_the_bucket_lock_would_refuse(rig: Rig) -> None:
    young = _seed_remote(rig, "pg-TS.dump", [5, 4, 3])
    done = rig.run("--store", "postgres", SESHAT_BACKUP_KEEP="1")
    assert done.returncode == 0, done.stderr
    assert all(key in rig.s3.objects for key in young)
    assert rig.s3.refused_deletes == [] and rig.s3.deletes == []
    assert "kept in R2" in done.stdout


@requires_tools
def test_the_local_copies_are_pruned_by_count_for_each_store(rig: Rig) -> None:
    rig.backup_dir.mkdir(mode=0o700)
    for n in range(4):
        stamp = (datetime(2026, 11, 1, 1, 30, tzinfo=UTC) + timedelta(days=n)).strftime(
            "%Y%m%dT%H%M%SZ"
        )
        for name in (f"seshat-pg-{stamp}.dump", f"seshat-neo4j-{stamp}.dump"):
            (rig.backup_dir / name).write_bytes(b"old")
            (rig.backup_dir / f"{name}.sha256").write_text("x")
    done = rig.run("--store", "postgres", SESHAT_BACKUP_LOCAL_KEEP="2")
    assert done.returncode == 0, done.stderr
    assert len(list(rig.backup_dir.glob("seshat-pg-*.dump"))) == 2
    assert (
        len(list(rig.backup_dir.glob("seshat-neo4j-*.dump"))) == 4
    )  # another store: not this run's business


# ---------------------------------------------------------------------------------------------------------
# 6. The alert
# ---------------------------------------------------------------------------------------------------------


@requires_tools
@pytest.mark.parametrize(
    ("job", "title", "unit"),
    [
        ("backup", "Seshat backup failed", "seshat-backup -n 80"),
        ("restore-check", "Seshat restore check failed", "seshat-backup-restore-check -n 80"),
    ],
)
def test_the_failure_push_goes_to_the_ntfy_topic_once_and_names_the_journal(
    rig: Rig, job: str, title: str, unit: str
) -> None:
    done = rig.run("--notify-failure", job)
    assert done.returncode == 0, done.stderr
    assert len(rig.ntfy.posts) == 1
    assert rig.ntfy.posts[0]["title"] == title
    assert rig.ntfy.posts[0]["priority"] == "high", "normal priority did not notify the phone"
    assert unit in rig.ntfy.posts[0]["body"]
    assert TOPIC not in rig.everything(done)
    assert not any(line.startswith(("exec", "ps", "stop", "start")) for line in _docker_lines(rig))


@requires_tools
def test_the_failure_push_needs_no_r2_setting_and_fails_loudly_without_the_ntfy_url(
    rig: Rig,
) -> None:
    done = rig.run(
        "--notify-failure",
        "backup",
        SESHAT_BACKUP_S3_BUCKET="",
        SESHAT_BACKUP_S3_SECRET_ACCESS_KEY="",
        SESHAT_BACKUP_ES_PASSWORD="",
    )
    assert done.returncode == 0 and len(rig.ntfy.posts) == 1
    silent = rig.run("--notify-failure", "backup", SESHAT_BACKUP_NTFY_URL="")
    assert silent.returncode != 0 and "no ntfy URL is set" in silent.stderr
    unknown = rig.run("--notify-failure", "other")
    assert unknown.returncode != 0 and len(rig.ntfy.posts) == 1


@requires_tools
def test_a_failed_run_pushes_nothing_by_itself(rig: Rig) -> None:
    done = rig.run(STUB_DUMP="fail_midway")
    assert done.returncode != 0
    assert rig.ntfy.posts == []


# ---------------------------------------------------------------------------------------------------------
# 7. The units and the installer
# ---------------------------------------------------------------------------------------------------------


def _unit(name: str) -> str:
    return (BACKUP.parent / name).read_text()


def _directive(text: str, key: str) -> list[str]:
    return [m.group(1).strip() for m in re.finditer(rf"^{key}=(.*)$", text, re.MULTILINE)]


def test_the_backup_unit_alerts_on_failure_and_starts_neo4j_after_a_kill() -> None:
    text = _unit("seshat-backup.service")
    assert _directive(text, "OnFailure") == ["seshat-backup-failure@backup.service"]
    assert _directive(text, "ExecStart") == ["/usr/local/libexec/seshat-backup"]
    assert _directive(text, "ExecStopPost") == [
        "/usr/local/libexec/seshat-backup --ensure-neo4j-up"
    ]
    assert _directive(text, "Type") == ["oneshot"]
    assert _directive(text, "ReadWritePaths") == ["/var/backups/seshat"]
    assert _directive(text, "PrivateTmp") == [
        "yes"
    ]  # the work folder is under /var/backups/seshat, not /tmp


def test_only_the_backup_unit_loads_the_elasticsearch_password_file() -> None:
    assert "-/etc/seshat-backup/es.env" in _directive(
        _unit("seshat-backup.service"), "EnvironmentFile"
    )
    for name in ("seshat-backup-failure@.service", "seshat-backup-restore-check.service"):
        assert not any("es.env" in f for f in _directive(_unit(name), "EnvironmentFile")), name


def test_no_unit_loads_the_seshat_env_file() -> None:
    for name in (
        "seshat-backup.service",
        "seshat-backup-failure@.service",
        "seshat-backup-restore-check.service",
    ):
        files = _directive(_unit(name), "EnvironmentFile")
        assert all(f.startswith("-/etc/seshat-backup/") for f in files), name
        assert not any("/opt/seshat" in f for f in files), name


def test_the_failure_unit_loads_only_the_ntfy_file_and_takes_the_job_name() -> None:
    text = _unit("seshat-backup-failure@.service")
    assert _directive(text, "EnvironmentFile") == ["-/etc/seshat-backup/ntfy.env"]
    assert _directive(text, "ExecStart") == ["/usr/local/libexec/seshat-backup --notify-failure %i"]


def test_the_restore_check_unit_alerts_and_uses_the_real_tmp_for_the_test_lock() -> None:
    text = _unit("seshat-backup-restore-check.service")
    assert _directive(text, "OnFailure") == ["seshat-backup-failure@restore-check.service"]
    assert _directive(text, "ExecStart") == ["/usr/local/libexec/seshat-restore-check"]
    assert (
        _directive(text, "PrivateTmp") == []
    )  # a private /tmp would make a private lock that locks nothing
    assert "/tmp" in _directive(text, "ReadWritePaths")[0].split()


def test_the_timers_are_at_clear_slots_and_persistent() -> None:
    nightly = _unit("seshat-backup.timer")
    assert _directive(nightly, "OnCalendar") == ["*-*-* 01:30:00 UTC"]
    assert _directive(nightly, "Unit") == ["seshat-backup.service"]
    monthly = _unit("seshat-backup-restore-check.timer")
    assert _directive(monthly, "OnCalendar") == ["*-*-05 06:00:00 UTC"]
    assert _directive(monthly, "Unit") == ["seshat-backup-restore-check.service"]
    for text in (nightly, monthly):
        assert _directive(text, "Persistent") == ["true"]
        assert _directive(text, "WantedBy") == ["timers.target"]


def test_the_env_example_lists_the_bucket_settings_and_no_elasticsearch_password() -> None:
    names = set(re.findall(r"^([A-Z0-9_]+)=", _unit("env.example"), re.MULTILINE))
    assert names == {
        "SESHAT_BACKUP_S3_ENDPOINT",
        "SESHAT_BACKUP_S3_BUCKET",
        "SESHAT_BACKUP_S3_ACCESS_KEY_ID",
        "SESHAT_BACKUP_S3_SECRET_ACCESS_KEY",
    }
    script = BACKUP.read_text()
    for name in names | {"SESHAT_BACKUP_ES_PASSWORD"}:
        assert name in script


def test_the_installer_installs_every_unit_and_both_scripts_and_enables_nothing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    env_file = tmp_path / "main.env"
    env_file.write_text(
        f"ES_BACKUP_PASSWORD={ES_PASSWORD}\nAGENT_OWNER_NTFY_URL=http://example.invalid/{TOPIC}\n"
    )
    done = subprocess.run(  # noqa: S603 - fixed argv
        [
            "bash",
            str(BACKUP.parent / "install-seshat-backup.sh"),
            "--root",
            str(root),
            "--no-systemctl",
            "--es-password-from-env-file",
            str(env_file),
            "--ntfy-from-env-file",
            str(env_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    for secret in (ES_PASSWORD, TOPIC):
        assert secret not in done.stdout + done.stderr
    units = {p.name for p in (root / "etc/systemd/system").iterdir()}
    assert units == {p.name for p in BACKUP.parent.glob("*.service")} | {
        p.name for p in BACKUP.parent.glob("*.timer")
    }
    assert {p.name for p in (root / "usr/local/libexec").iterdir()} == {
        "seshat-backup",
        "seshat-restore-check",
    }
    conf = root / "etc/seshat-backup"
    assert oct(conf.stat().st_mode & 0o777) == "0o700"
    assert (conf / "es.env").read_text() == f"SESHAT_BACKUP_ES_PASSWORD={ES_PASSWORD}\n"
    assert (
        "ES_PASSWORD" not in (conf / "backup.env").read_text()
    )  # the restore check loads backup.env, not es.env
    assert (
        conf / "ntfy.env"
    ).read_text() == f"SESHAT_BACKUP_NTFY_URL=http://example.invalid/{TOPIC}\n"
    for f in (conf / "backup.env", conf / "ntfy.env", conf / "es.env"):
        assert oct(f.stat().st_mode & 0o777) == "0o600"
    assert "SESHAT_BACKUP_NTFY_URL" not in (conf / "backup.env").read_text()


def test_the_installer_refuses_a_public_key_without_its_fingerprint(tmp_path: Path) -> None:
    key = tmp_path / "k.asc"
    key.write_text("-----BEGIN PGP PUBLIC KEY BLOCK-----\nx\n-----END PGP PUBLIC KEY BLOCK-----\n")
    done = subprocess.run(  # noqa: S603 - fixed argv
        [
            "bash",
            str(BACKUP.parent / "install-seshat-backup.sh"),
            "--root",
            str(tmp_path / "r"),
            "--no-systemctl",
            "--public-key",
            str(key),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode != 0 and "--expect-fingerprint" in done.stderr
