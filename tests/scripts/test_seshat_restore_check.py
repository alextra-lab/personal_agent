# ruff: noqa: D103
"""FRE-1881: the restore check of the Seshat backup (infrastructure/backup/seshat-restore-check).

A backup runs first (the doubles of `seshat_backup_rig.py`), then the check restores the newest local copy of each
store into the TEST stack of the shim: a scratch Postgres database, `restorecheck-` Elasticsearch indices, and the
test Neo4j. Production is never a target.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.scripts.seshat_backup_rig import RESTORE, TS, Rig, make_rig, requires_tools
from tests.scripts.test_hindsight_backup import key_pair  # noqa: F401 - the fixture

COPY = "COPY public.t1 (a) FROM stdin;\n1\n2\n\\.\nCOPY public.t2 (a) FROM stdin;\n\\.\n"
COUNTS = "public.t1|2\npublic.t2|0\npublic.ev|9"  # `ev` is a partitioned parent: not in the dump, not compared


@pytest.fixture
def rig(tmp_path: Path, key_pair: tuple[Path, Path]) -> Iterator[Rig]:  # noqa: F811
    yield from make_rig(tmp_path, key_pair)


@pytest.fixture
def backed_up(rig: Rig) -> Rig:
    """A rig with one full backup in place, and the test stack of the shim ready."""
    done = rig.run()
    assert done.returncode == 0, done.stderr
    rig.es.expect_user = ""  # the test Elasticsearch runs with security off
    (rig.tmp / "docker.log").unlink()
    (rig.tmp / "curl.log").unlink()
    return rig


def _check(rig: Rig, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    stubs = {"STUB_PG_COPY": COPY, "STUB_PG_COUNTS": COUNTS, "STUB_NODES": "100", "STUB_RELS": "50"}
    return rig.run_script(RESTORE, *args, **{**stubs, **env})


def _docker(rig: Rig) -> list[str]:
    return rig.log("docker")


# ---------------------------------------------------------------------------------------------------------
# 1. A good restore of each store, then of all three
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_all_three_stores_restore_into_the_test_stack_and_the_counts_are_printed(
    backed_up: Rig,
) -> None:
    done = _check(backed_up)
    assert done.returncode == 0, done.stderr
    out = done.stdout
    assert "table\tpublic.t1\t2" in out and "TOTAL\t2 tables\t2 rows" in out
    assert "index\tuser-turn-ratings-2026-12\t3 documents restored\t3 recorded by the backup" in out
    assert "index\tagent-insights-2026-12\t2 documents restored\t2 recorded by the backup" in out
    assert "nodes\t100 restored\t100 recorded by the backup" in out
    assert "relationships\t50 restored\t50 recorded by the backup" in out
    assert "done: all three stores restored into the test stack" in out
    assert backed_up.n4_state() == "running"


@requires_tools
def test_production_is_never_a_target(backed_up: Rig) -> None:
    done = _check(backed_up)
    assert done.returncode == 0, done.stderr
    services = {
        m
        for line in _docker(backed_up)
        for m in re.findall(r"label=com\.docker\.compose\.service=(\S+)", line)
    }
    assert services == {"postgres-test", "elasticsearch-test", "neo4j-test"}
    # Every Elasticsearch request went to the port of the test container (the shim publishes it), and every
    # index that the check made carries the prefix.
    assert backed_up.es.created_bodies and all(
        name.startswith("restorecheck-") for name in backed_up.es.created_bodies
    )


@requires_tools
@pytest.mark.parametrize(
    "env",
    [
        {"SESHAT_RESTORE_PG_SERVICE": "postgres"},
        {"SESHAT_RESTORE_ES_SERVICE": "elasticsearch"},
        {"SESHAT_RESTORE_NEO4J_SERVICE": "neo4j"},
    ],
)
def test_a_service_that_is_not_a_test_service_is_refused_before_any_docker_call(
    backed_up: Rig, env: dict[str, str]
) -> None:
    done = _check(backed_up, **env)
    assert done.returncode != 0 and "is not a test service" in done.stderr
    assert _docker(backed_up) == []


# ---------------------------------------------------------------------------------------------------------
# 2. Postgres
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_postgres_restores_into_a_scratch_database_and_drops_it(backed_up: Rig) -> None:
    done = _check(backed_up, "--store", "postgres")
    assert done.returncode == 0, done.stderr
    lines = _docker(backed_up)
    restore = [line for line in lines if "pg_restore -U agent -d restore_check" in line]
    assert restore and "--exit-on-error" in restore[0] and "--no-owner" in restore[0]
    psql = [line for line in lines if "psql" in line]
    assert (
        "CREATE DATABASE restore_check" in psql[0]
        and "DROP DATABASE IF EXISTS restore_check" in psql[0]
    )
    assert "DROP DATABASE IF EXISTS restore_check" in psql[-1]  # the last thing it does
    assert not any("personal_agent" in line for line in lines)


@requires_tools
@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"STUB_PG_COUNTS": "public.t1|3\npublic.t2|0"}, "the restored row counts differ"),
        ({"STUB_PG_COUNTS": "public.t1|2"}, "the restored row counts differ"),
        ({"STUB_PG_COPY": ""}, "the dump holds no table data"),
        ({"STUB_PG_RESTORE": "bad"}, "pg_restore failed"),
        ({"STUB_PG": "down"}, "is not running"),
    ],
)
def test_postgres_failures_are_loud(backed_up: Rig, env: dict[str, str], message: str) -> None:
    done = _check(backed_up, "--store", "postgres", **env)
    assert done.returncode != 0 and message in done.stderr
    if "STUB_PG_COUNTS" in env:
        assert "DIFFERENT" in done.stderr or "MISSING" in done.stderr


# ---------------------------------------------------------------------------------------------------------
# 3. Elasticsearch
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_elasticsearch_restores_under_a_prefix_with_the_settings_and_mapping_and_deletes_it(
    backed_up: Rig,
) -> None:
    es = backed_up.es
    done = _check(backed_up, "--store", "elasticsearch")
    assert done.returncode == 0, done.stderr
    assert set(es.created_bodies) == {
        "restorecheck-user-turn-ratings-2026-12",
        "restorecheck-agent-insights-2026-12",
        "restorecheck-agent-captains-captures-2026-12",
        "restorecheck-agent-captains-reflections-2026-12",
    }
    body = es.created_bodies["restorecheck-user-turn-ratings-2026-12"]
    assert body["settings"] == {"index": {"number_of_shards": "1", "number_of_replicas": "0"}}
    assert body["mappings"]["properties"]["trace_id"] == {"type": "keyword"}  # type: ignore[index]
    assert es.restored == {}  # deleted at the end
    assert set(es.deleted) >= set(es.created_bodies)
    # The documents came back whole, in the bulk call (a count was checked against the record before the delete).
    assert "3 documents restored" in done.stdout


@requires_tools
def test_an_elasticsearch_count_mismatch_names_the_index(backed_up: Rig) -> None:
    counts = next(backed_up.backup_dir.glob("seshat-es-*.counts"))
    counts.write_text(
        counts.read_text().replace("user-turn-ratings-2026-12\t3", "user-turn-ratings-2026-12\t4")
    )
    done = _check(backed_up, "--store", "elasticsearch")
    assert done.returncode != 0
    assert "user-turn-ratings-2026-12: 3 documents came back, the backup recorded 4" in done.stderr
    assert backed_up.es.restored == {}  # cleaned up also after a failure


# ---------------------------------------------------------------------------------------------------------
# 4. Neo4j
# ---------------------------------------------------------------------------------------------------------


def _loads(rig: Rig) -> list[str]:
    return [line for line in _docker(rig) if "neo4j-admin database load neo4j" in line]


@requires_tools
def test_neo4j_saves_the_test_graph_loads_the_copy_and_puts_the_test_graph_back(
    backed_up: Rig,
) -> None:
    done = _check(backed_up, "--store", "neo4j")
    assert done.returncode == 0, done.stderr
    lines = _docker(backed_up)
    stop = next(i for i, line in enumerate(lines) if line.startswith("stop -t 60 n4cid0123456"))
    save = next(i for i, line in enumerate(lines) if "neo4j-admin database dump neo4j" in line)
    load = next(i for i, line in enumerate(lines) if "neo4j-admin database load neo4j" in line)
    starts = [i for i, line in enumerate(lines) if line.startswith("start n4cid0123456")]
    stops = [i for i, line in enumerate(lines) if line.startswith("stop -t 60 n4cid0123456")]
    assert stop < save < load < starts[0]
    assert "--to-path=/backups" in lines[save] and "/saved:/backups" in lines[save]
    assert "--from-path=/backups --overwrite-destination=true" in lines[load]
    assert "/n4:/backups:ro" in lines[load] and "--network none" in lines[load]
    assert "neo4j:5.26.33-community@sha256:abc123" in lines[load]
    # The saved graph goes back: a second stop, a second load from the saved folder, a second start.
    loads = _loads(backed_up)
    assert len(loads) == 2 and "/saved:/backups:ro" in loads[1]
    assert len(stops) == 2 and len(starts) == 2 and stops[1] > starts[0] and starts[1] > stops[1]
    assert backed_up.n4_state() == "running"
    assert "the saved graph of the test stack is back" in done.stdout


@requires_tools
def test_a_small_difference_in_neo4j_counts_is_inside_the_slack_and_a_large_one_fails(
    backed_up: Rig,
) -> None:
    near = _check(backed_up, "--store", "neo4j", STUB_NODES="110")
    assert near.returncode == 0, near.stderr
    far = _check(backed_up, "--store", "neo4j", STUB_NODES="500")
    assert far.returncode != 0 and "nodes: 500 restored, 100 recorded" in far.stderr
    assert (
        len(_loads(backed_up)) == 4
    )  # the graph of the test stack was put back after each of the two runs
    assert backed_up.n4_state() == "running"


@requires_tools
def test_a_failed_load_still_puts_the_test_graph_back(backed_up: Rig) -> None:
    done = _check(backed_up, "--store", "neo4j", STUB_N4_LOAD="fail_first")
    assert done.returncode != 0 and "neo4j-admin load failed" in done.stderr
    loads = _loads(backed_up)
    assert len(loads) == 2 and "/saved:/backups:ro" in loads[1]
    assert backed_up.n4_state() == "running"


@requires_tools
def test_a_neo4j_that_does_not_answer_after_the_load_still_gets_the_test_graph_back(
    backed_up: Rig,
) -> None:
    done = _check(
        backed_up, "--store", "neo4j", STUB_N4_SLOW="99", SESHAT_RESTORE_NEO4J_WAIT_SECONDS="0"
    )
    assert done.returncode != 0 and "did not answer within 0s" in done.stderr
    assert len(_loads(backed_up)) == 2


@requires_tools
def test_when_the_test_graph_cannot_be_saved_nothing_is_loaded(backed_up: Rig) -> None:
    done = _check(backed_up, "--store", "neo4j", STUB_N4_DUMP="fail")
    assert (
        done.returncode != 0
        and "could not save the graph of the test Neo4j; nothing was loaded" in done.stderr
    )
    assert _loads(backed_up) == []
    assert backed_up.n4_state() == "running"


@requires_tools
def test_a_test_neo4j_that_was_stopped_stays_stopped(backed_up: Rig) -> None:
    (backed_up.tmp / "n4.state").write_text("stopped\n")
    done = _check(backed_up, "--store", "neo4j")
    assert done.returncode == 0, done.stderr
    assert len(_loads(backed_up)) == 2
    assert backed_up.n4_state() == "stopped"


@requires_tools
def test_counts_that_the_backup_could_not_take_are_printed_not_compared(rig: Rig) -> None:
    done = rig.run("--store", "neo4j", STUB_N4="stopped")
    assert done.returncode == 0, done.stderr
    (rig.tmp / "n4.state").write_text("running\n")
    checked = _check(rig, "--store", "neo4j")
    assert checked.returncode == 0, checked.stderr
    assert "recorded no counts" in checked.stdout
    assert "nodes\t100 restored\tunknown recorded by the backup" in checked.stdout


# ---------------------------------------------------------------------------------------------------------
# 5. The copy is the one that R2 holds; the test suite's lock; the whole run
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_a_changed_local_copy_is_refused_before_anything_is_restored(backed_up: Rig) -> None:
    dump = next(backed_up.backup_dir.glob("seshat-pg-*.dump"))
    dump.write_bytes(dump.read_bytes() + b"x")
    done = _check(backed_up, "--store", "postgres")
    assert done.returncode != 0 and "does not match its .sha256 file" in done.stderr
    assert not any("pg_restore" in line for line in _docker(backed_up))


@requires_tools
def test_an_r2_object_with_another_hash_is_refused(backed_up: Rig) -> None:
    obj = backed_up.s3.objects[f"seshat-pg-{TS}.dump.gpg"]
    obj.headers["x-amz-meta-sha256"] = "0" * 64
    done = _check(backed_up, "--store", "postgres")
    assert done.returncode != 0 and "does not carry the SHA-256 of the local copy" in done.stderr
    skipped = _check(backed_up, "--store", "postgres", "--no-remote")
    assert skipped.returncode == 0, skipped.stderr
    assert "the R2 object was NOT checked" in skipped.stdout


@requires_tools
def test_without_the_r2_settings_the_run_asks_for_no_remote(backed_up: Rig) -> None:
    done = _check(backed_up, SESHAT_BACKUP_S3_BUCKET="")
    assert done.returncode != 0 and "SESHAT_BACKUP_S3_BUCKET is empty" in done.stderr
    assert _docker(backed_up) == []


@requires_tools
def test_no_local_copy_fails(rig: Rig) -> None:
    rig.backup_dir.mkdir(mode=0o700)
    done = _check(rig, "--store", "postgres")
    assert done.returncode != 0 and "no local copy of pg" in done.stderr


@requires_tools
def test_the_run_waits_for_the_lock_of_the_test_suite(backed_up: Rig) -> None:
    lock = Path(backed_up.env["SESHAT_RESTORE_LOCK"])
    lock.touch()
    holder = subprocess.Popen(["flock", str(lock), "sleep", "30"])  # noqa: S603, S607
    try:
        for _ in range(50):
            if subprocess.run(["flock", "-n", str(lock), "true"], check=False).returncode != 0:  # noqa: S603, S607
                break
            subprocess.run(["sleep", "0.1"], check=False)  # noqa: S603, S607
        done = _check(backed_up)
        assert done.returncode != 0 and "the test stack is busy" in done.stderr
        assert _docker(backed_up) == []
    finally:
        holder.kill()
        holder.wait()


@requires_tools
def test_an_existing_lock_file_is_opened_read_only_and_a_missing_one_is_created_open_to_all(
    backed_up: Rig,
) -> None:
    """Root may not open another user's file in sticky /tmp with O_CREAT (fs.protected_regular=2).

    A file with mode 0444 fails an O_CREAT open for a plain user the same way, so it stands in for that rule here.
    """
    lock = Path(backed_up.env["SESHAT_RESTORE_LOCK"])
    lock.touch(mode=0o444)
    lock.chmod(0o444)
    whole = _check(backed_up)
    assert whole.returncode == 0, whole.stderr
    assert oct(lock.stat().st_mode & 0o777) == "0o444"  # left as it was
    lock.chmod(0o644)
    lock.unlink()
    created = _check(backed_up)
    assert created.returncode == 0, created.stderr
    assert (
        oct(lock.stat().st_mode & 0o777) == "0o666"
    )  # a file that root made would lock the test suite out


@requires_tools
def test_every_store_is_tried_and_the_failed_one_is_named(backed_up: Rig) -> None:
    done = _check(backed_up, STUB_PG_RESTORE="bad", STUB_N4_LOAD="fail")
    assert done.returncode != 0
    assert "the restore check failed for: postgres neo4j" in done.stderr
    assert "store elasticsearch: restore check OK" in done.stdout


# ---------------------------------------------------------------------------------------------------------
# 6. A cleanup that fails is a failure of the check, and it names what stays in the test stack
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_a_scratch_database_that_cannot_be_dropped_fails_the_check_and_is_named(
    backed_up: Rig,
) -> None:
    done = _check(backed_up, "--store", "postgres", STUB_PG_DROP_FAIL="1")
    assert done.returncode != 0
    assert "LEFT BEHIND: the scratch database restore_check in the test Postgres" in done.stderr
    assert "TOTAL\t2 tables" in done.stdout  # the restore itself worked


@requires_tools
def test_an_index_that_cannot_be_deleted_fails_the_check_and_is_named(backed_up: Rig) -> None:
    backed_up.es.fail_delete = True
    done = _check(backed_up, "--store", "elasticsearch")
    assert done.returncode != 0
    assert (
        "LEFT BEHIND: the index restorecheck-user-turn-ratings-2026-12 in the test Elasticsearch"
        in done.stderr
    )
    assert "HTTP 500" in done.stderr


@requires_tools
def test_a_test_graph_that_cannot_be_put_back_fails_the_check_and_is_named(backed_up: Rig) -> None:
    done = _check(backed_up, "--store", "neo4j", STUB_N4_LOAD="fail_after_first")
    assert done.returncode != 0
    assert (
        "LEFT BEHIND: the test Neo4j" in done.stderr and "holds the PRODUCTION graph" in done.stderr
    )
    assert "make test-infra-reset" in done.stderr


@requires_tools
def test_the_restore_check_unit_loads_no_backup_user_credential() -> None:
    unit = (RESTORE.parent / "seshat-backup-restore-check.service").read_text()
    files = [m for m in unit.splitlines() if m.startswith("EnvironmentFile=")]
    assert files == ["EnvironmentFile=-/etc/seshat-backup/backup.env"]
