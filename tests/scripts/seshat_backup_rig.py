"""FRE-1881: doubles for the tests of the Seshat backup and its restore check (no test in this file).

`seshat-backup` and `seshat-restore-check` run for real, in a temporary folder, with:
- a `docker` shim on PATH (it answers `ps`, `inspect`, `stop`, `start`, `exec` and the one-shot `run`, and it keeps the
  state of the Neo4j container in a file, so a test can see the order of stop, dump and start),
- the real `curl` and `gpg` (wrappers record the arguments), against the S3 and ntfy doubles of the Hindsight test and an
  Elasticsearch double on 127.0.0.1 (PIT, search_after, bulk, count),
- a throwaway key pair.
Nothing touches Docker, a database, Elasticsearch, R2 or ntfy.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest

from personal_agent.config.config_guard import repo_root
from tests.scripts.test_hindsight_backup import (
    NtfyState,
    S3State,
    _handler_for,
    _write_exec,
)

ROOT = repo_root()
BACKUP_DIR = ROOT / "infrastructure" / "backup"
BACKUP = BACKUP_DIR / "seshat-backup"
RESTORE = BACKUP_DIR / "seshat-restore-check"
BUCKET = "test-bucket"
KEY_ID = "TESTKEYID0001"
SECRET = "TESTSECRETVALUE0123456789"
TOPIC = "secret-topic-q7x9"
ES_PASSWORD = "ES-SENTINEL-PW-9X7Q"
TS = "20261221T034500Z"
requires_tools = pytest.mark.skipif(
    shutil.which("gpg") is None or shutil.which("curl") is None or shutil.which("jq") is None,
    reason="needs gpg, curl and jq",
)

DEFAULT_PATTERNS = (
    "user-turn-ratings-*",
    "agent-captains-captures-*",
    "agent-captains-reflections-*",
    "agent-insights-*",
)


@dataclass
class EsState:
    """The Elasticsearch double: the source indices, what it saw, and what a restore wrote."""

    indices: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    total_skew: dict[str, int] = field(default_factory=dict)
    fail_search: set[str] = field(default_factory=set)
    requests: list[tuple[str, str, str]] = field(default_factory=list)  # method, path, user
    restored: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    created_bodies: dict[str, dict[str, object]] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    expect_user: str = "seshat_backup"
    expect_password: str = ES_PASSWORD
    bad_auth: list[str] = field(default_factory=list)
    fail_delete: bool = False


def _es_handler(es: EsState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            return

        def _reply(self, code: int, obj: Mapping[str, object] | None = None) -> None:
            body = json.dumps(obj if obj is not None else {}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _route(self) -> None:
            body = self._body()
            url = urlparse(self.path)
            path = unquote(url.path)
            auth = self.headers.get("Authorization", "")
            user = ""
            if auth.startswith("Basic "):
                user, _, password = base64.b64decode(auth[6:]).decode().partition(":")
                if (user, password) != (es.expect_user, es.expect_password):
                    es.bad_auth.append(f"{self.command} {path}")
                    self._reply(401, {"error": "bad credential"})
                    return
            elif es.expect_user:
                es.bad_auth.append(f"{self.command} {path} (no credential)")
                self._reply(401, {"error": "no credential"})
                return
            es.requests.append((self.command, path, user))
            parts = [p for p in path.split("/") if p]
            cmd = self.command
            if cmd == "GET" and len(parts) == 1 and not parts[0].startswith("_"):
                patterns = parts[0].split(",")
                out = {
                    name: {
                        "settings": {
                            "index": {
                                "number_of_shards": "1",
                                "number_of_replicas": "0",
                                "uuid": "u-" + name,
                                "creation_date": "1",
                                "provided_name": name,
                                "version": {"created": "8"},
                                "lifecycle": {"name": "p"},
                                "routing": {"allocation": {"include": {"_tier_preference": "x"}}},
                                "blocks": {"write": "true"},
                            }
                        },
                        "mappings": {
                            "dynamic": "false",
                            "properties": {"trace_id": {"type": "keyword"}},
                        },
                    }
                    for name in es.indices
                    if any(fnmatch.fnmatch(name, p) for p in patterns)
                }
                self._reply(200, out)
            elif cmd == "POST" and len(parts) == 2 and parts[1] == "_pit":
                self._reply(200, {"id": "PIT:" + parts[0]})
            elif cmd == "POST" and parts == ["_search"]:
                req = json.loads(body)
                name = req["pit"]["id"].split(":", 1)[1]
                if name in es.fail_search:
                    self._reply(500, {"error": "boom"})
                    return
                docs = es.indices[name]
                start = (req.get("search_after") or [-1])[0] + 1
                page = docs[start : start + int(req["size"])]
                hits = [
                    {"_index": name, "_id": d["_id"], "_source": d["_source"], "sort": [start + i]}
                    for i, d in enumerate(page)
                ]
                total = len(docs) + es.total_skew.get(name, 0)
                self._reply(
                    200,
                    {"pit_id": req["pit"]["id"], "hits": {"total": {"value": total}, "hits": hits}},
                )
            elif cmd == "DELETE" and parts == ["_pit"]:
                self._reply(200, {"succeeded": True})
            elif cmd == "PUT" and len(parts) == 1:
                es.created_bodies[parts[0]] = json.loads(body)
                es.restored[parts[0]] = []
                self._reply(200, {"acknowledged": True})
            elif cmd == "DELETE" and len(parts) == 1 and es.fail_delete:
                self._reply(500, {"error": "cannot delete"})
            elif cmd == "DELETE" and len(parts) == 1:
                es.deleted.append(parts[0])
                es.restored.pop(parts[0], None)
                self._reply(200, {"acknowledged": True})
            elif cmd == "POST" and parts == ["_bulk"]:
                lines = [json.loads(line) for line in body.decode().splitlines() if line]
                for action, source in zip(lines[0::2], lines[1::2], strict=True):
                    meta = action["index"]
                    es.restored.setdefault(meta["_index"], []).append(
                        {"_id": meta["_id"], "_source": source}
                    )
                self._reply(200, {"errors": False, "items": []})
            elif cmd == "POST" and len(parts) == 2 and parts[1] == "_refresh":
                self._reply(200, {})
            elif cmd == "GET" and len(parts) == 2 and parts[1] == "_count":
                self._reply(200, {"count": len(es.restored.get(parts[0], []))})
            else:
                self._reply(404, {"error": f"no route {cmd} {path}"})

        do_GET = do_POST = do_PUT = do_DELETE = _route  # noqa: N815

    return Handler


@dataclass
class Rig:
    """One test: the doubles, the folders and the environment of the scripts."""

    tmp: Path
    s3: S3State
    ntfy: NtfyState
    es: EsState
    backup_dir: Path
    private_home: Path
    port: int
    es_port: int
    env: dict[str, str]

    def run(self, *args: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
        """Run `seshat-backup` with the environment of the rig plus `extra_env`."""
        return self.run_script(BACKUP, *args, **extra_env)

    def run_script(
        self, script: Path, *args: str, **extra_env: str
    ) -> subprocess.CompletedProcess[str]:
        """Run a script with the environment of the rig plus `extra_env`."""
        env = {**self.env, **extra_env}
        return subprocess.run(  # noqa: S603 - fixed argv
            ["bash", str(script), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    def log(self, name: str) -> list[str]:
        """The lines of a recorded log (docker, curl or gpg)."""
        path = self.tmp / f"{name}.log"
        return path.read_text().splitlines() if path.exists() else []

    def everything(self, done: subprocess.CompletedProcess[str]) -> str:
        """All text a run could leak a secret into: output, the three call logs and the local file names."""
        names = " ".join(p.name for p in self.backup_dir.glob("*"))
        return "\n".join(
            [
                done.stdout,
                done.stderr,
                *self.log("docker"),
                *self.log("curl"),
                *self.log("gpg"),
                names,
            ]
        )

    def n4_state(self) -> str:
        """`running` or `stopped`: the state of the Neo4j container of the shim."""
        return (self.tmp / "n4.state").read_text().strip()

    def remote(self, suffix: str) -> list[str]:
        """The keys in the S3 double that end with `suffix`, sorted."""
        return sorted(k for k in self.s3.objects if k.endswith(suffix))


DOCKER_SHIM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$SHIM_LOG_DIR/docker.log"
state_file="$SHIM_LOG_DIR/n4.state"
[ -f "$state_file" ] || echo "${STUB_N4:-running}" >"$state_file"
n4_state() { cat "$state_file"; }
case "$1" in
  compose) echo "the job must not call docker compose" >&2; exit 99 ;;
  ps)
    svc=""; running=0; byname=0
    for a in "$@"; do
      case "$a" in
        label=com.docker.compose.service=*) svc=${a##*=} ;;
        status=running) running=1 ;;
        name=*) byname=1 ;;
      esac
    done
    if [ "$byname" = 1 ]; then [ -f "$SHIM_LOG_DIR/dump.running" ] && echo dumpcid0123456; exit 0; fi
    case "$svc" in
      postgres | postgres-test) [ "${STUB_PG:-up}" = down ] || echo pgcid0123456 ;;
      elasticsearch-test) echo escid0123456 ;;
      neo4j | neo4j-test)
        [ "${STUB_N4_PRESENT:-yes}" = yes ] || exit 0
        if [ "$running" = 1 ] && [ "$(n4_state)" != running ]; then exit 0; fi
        echo n4cid0123456 ;;
    esac
    exit 0 ;;
  inspect)
    case "$*" in
      *Config.Image*) echo "neo4j:5.26.33-community@sha256:abc123" ;;
      *State.Running*) [ "$(n4_state)" = running ] && echo true || echo false ;;
    esac
    exit 0 ;;
  rm)
    [ "${STUB_RM_FAIL:-0}" = 1 ] && { echo "cannot remove" >&2; exit 1; }
    rm -f "$SHIM_LOG_DIR/dump.running"; exit 0 ;;
  stop)
    [ "${STUB_N4_STOP_FAIL:-0}" = 1 ] && exit 1
    echo stopped >"$state_file"; echo "$3" ; exit 0 ;;
  start)
    [ "${STUB_N4_START_FAIL:-0}" = 1 ] && { echo "start failed" >&2; exit 1; }
    echo running >"$state_file"; echo 0 >"$SHIM_LOG_DIR/n4.answers"; echo "$2"; exit 0 ;;
  port)
    echo "127.0.0.1:${STUB_ES_PORT:-9201}"; exit 0 ;;
  exec)
    shift
    [ "$1" = -i ] && shift
    cid=$1; shift
    case "$cid" in
      pgcid*)
        case "$1" in
          pg_dump)
            case "${STUB_DUMP:-ok}" in
              ok) for i in $(seq 1 200); do echo "PGDMP-stub-dump-line-$i"; done ;;
              fail_midway) echo "PGDMP-partial"; echo "pg_dump: error: connection lost" >&2; exit 1 ;;
              empty) ;;
            esac ;;
          pg_restore)
            case "$*" in
              *--list*) cat >/dev/null
                if [ "${STUB_RESTORE:-ok}" = ok ]; then printf '; Archive created\n218; 1259 16713 TABLE public t1 agent\n'; else
                  echo "pg_restore: error: could not read from input file" >&2; exit 1; fi ;;
              *--data-only*) cat >/dev/null; printf '%s\n' "${STUB_PG_COPY:-}" ;;
              *) cat >/dev/null; [ "${STUB_PG_RESTORE:-ok}" = ok ] || { echo "pg_restore: error: boom" >&2; exit 1; } ;;
            esac ;;
          psql)
            case "$*" in
              *"count(*)"*) printf '%s\n' "${STUB_PG_COUNTS:-}" ;;
              *"DROP DATABASE"*)
                case "$*" in *"CREATE DATABASE"*) ;; *) [ "${STUB_PG_DROP_FAIL:-0}" = 1 ] && exit 1 ;; esac ;;
            esac ;;
        esac
        exit 0 ;;
      n4cid*)
        [ "$(n4_state)" = running ] || { echo "the container is not running" >&2; exit 1; }
        query=${!#}
        case "$query" in
          "RETURN 1")
            n=$(cat "$SHIM_LOG_DIR/n4.answers" 2>/dev/null || echo 0)
            if [ "$n" -lt "${STUB_N4_SLOW:-0}" ]; then echo $((n + 1)) >"$SHIM_LOG_DIR/n4.answers"; exit 1; fi
            echo 1 ;;
          *"count(n)"*) [ "${STUB_N4_COUNT_FAIL:-0}" = 1 ] && exit 1; printf 'count(n)\n%s\n' "${STUB_NODES:-100}" ;;
          *"count(r)"*) printf 'count(r)\n%s\n' "${STUB_RELS:-50}" ;;
        esac
        exit 0 ;;
    esac
    exit 0 ;;
  run)
    host=""
    for a in "$@"; do case "$a" in *:/backups | *:/backups:ro) host=${a%%:/backups*} ;; esac; done
    case " $* " in *" --network none "*) ;; *) echo "the one-shot container must run with --network none" >&2; exit 98 ;; esac
    case " $* " in
      *" neo4j-admin database dump "*)
        if [ "$(n4_state)" != stopped ]; then echo "ERROR The database is in use. Stop database 'neo4j' and try again." >&2; exit 1; fi
        case "${STUB_N4_DUMP:-ok}" in
          ok) ;;
          hang_leave) touch "$SHIM_LOG_DIR/dump.running"; echo "timed out" >&2; exit 1 ;;
          *) echo "Dump failed for databases: 'neo4j'" >&2; exit 1 ;;
        esac
        printf 'NEO4J-DUMP-STUB' >"$host/neo4j.dump"; exit 0 ;;
      *" neo4j-admin database load "*)
        [ "$(n4_state)" = stopped ] || { echo "the database is in use" >&2; exit 1; }
        [ -f "$host/neo4j.dump" ] || { echo "no dump file" >&2; exit 1; }
        n=$(( $(cat "$SHIM_LOG_DIR/loads.count" 2>/dev/null || echo 0) + 1 )); echo "$n" >"$SHIM_LOG_DIR/loads.count"
        case "${STUB_N4_LOAD:-ok}" in
          fail) echo "load failed" >&2; exit 1 ;;
          fail_first) [ "$n" -gt 1 ] || { echo "load failed" >&2; exit 1; } ;;
          fail_after_first) [ "$n" -lt 2 ] || { echo "load failed" >&2; exit 1; } ;;
        esac
        exit 0 ;;
    esac
    exit 0 ;;
esac
exit 0
"""

WRAPPER = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$SHIM_LOG_DIR/__NAME__.log"
exec __REAL__ "$@"
"""


def make_rig(tmp_path: Path, key_pair: tuple[Path, Path]) -> Iterator[Rig]:
    """Build the rig: start the doubles, write the shims, and return the environment of the scripts."""
    home, pub = key_pair
    s3, ntfy, es = S3State(), NtfyState(), EsState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(s3, ntfy))
    es_server = ThreadingHTTPServer(("127.0.0.1", 0), _es_handler(es))
    for srv in (server, es_server):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    port, es_port = server.server_address[1], es_server.server_address[1]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "docker", DOCKER_SHIM)
    for name in ("curl", "gpg"):
        real = shutil.which(name)
        assert real
        _write_exec(bin_dir / name, WRAPPER.replace("__NAME__", name).replace("__REAL__", real))
    backup_dir = tmp_path / "backups"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "SHIM_LOG_DIR": str(tmp_path),
        "STUB_ES_PORT": str(es_port),
        "SESHAT_BACKUP_DIR": str(backup_dir),
        "SESHAT_BACKUP_PUBLIC_KEY_FILE": str(pub),
        "SESHAT_BACKUP_S3_ENDPOINT": f"http://127.0.0.1:{port}",
        "SESHAT_BACKUP_S3_BUCKET": BUCKET,
        "SESHAT_BACKUP_S3_ACCESS_KEY_ID": KEY_ID,
        "SESHAT_BACKUP_S3_SECRET_ACCESS_KEY": SECRET,
        "SESHAT_BACKUP_ES_URL": f"http://127.0.0.1:{es_port}",
        "SESHAT_BACKUP_ES_PASSWORD": ES_PASSWORD,
        "SESHAT_BACKUP_NTFY_URL": f"http://127.0.0.1:{port}/{TOPIC}",
        "SESHAT_BACKUP_TIMESTAMP": TS,
        "SESHAT_BACKUP_MIN_FREE_MB": "1",
        "SESHAT_BACKUP_NEO4J_WAIT_SECONDS": "3",
        "SESHAT_BACKUP_NEO4J_WAIT_INTERVAL": "1",
        "SESHAT_RESTORE_LOCK": str(tmp_path / "pytest.lock"),
        "SESHAT_RESTORE_LOCK_WAIT": "1",
        "SESHAT_RESTORE_LOCK_OWNER_REF": str(tmp_path),
    }
    es.indices = {
        "user-turn-ratings-2026-12": [
            {"_id": f"r{i}", "_source": {"trace_id": f"t{i}", "rating": i}} for i in range(3)
        ],
        "agent-insights-2026-12": [
            {"_id": f"i{i}", "_source": {"title": "line\nbreak é", "n": i}} for i in range(2)
        ],
        "agent-captains-captures-2026-12": [
            {"_id": "c0", "_source": {"trace_id": "t0", "capture": "x"}},
            {"_id": "c1", "_source": {"trace_id": "t1", "capture": "y"}},
        ],
        "agent-captains-reflections-2026-12": [{"_id": "f0", "_source": {"proposal": "p"}}],
        "agent-logs-2026-12": [{"_id": "l0", "_source": {"message": "a plain log"}}],
    }
    yield Rig(tmp_path, s3, ntfy, es, backup_dir, home, port, es_port, env)
    for srv in (server, es_server):
        srv.shutdown()
        srv.server_close()
