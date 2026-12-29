# ruff: noqa: D103
"""FRE-1857: the nightly Hindsight backup (docker/hermes/backup/hindsight-backup).

The script runs for real, in a temporary folder, with:
- a `docker` shim on PATH (the container answers `ps`, `pg_dump`, `pg_restore --list` and `psql`; a test
  can make the dump fail part-way),
- the real `curl` (a wrapper records its arguments), against a local S3 double and a local ntfy double on
  127.0.0.1 (the S3 double checks the SigV4 headers, refuses a delete inside the bucket lock, and keeps
  the metadata),
- the real `gpg` with a throwaway key pair (a wrapper records its arguments).

Nothing touches Docker, a database, R2 or ntfy. The live proof is the runbook in docker/hermes/README.md.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_BACKUP_DIR = _ROOT / "docker" / "hermes" / "backup"
_SCRIPT = _BACKUP_DIR / "hindsight-backup"
_BUCKET = "test-bucket"
_KEY_ID = "TESTKEYID0001"
_SECRET = "TESTSECRETVALUE0123456789"
_TOPIC = "secret-topic-q7x9"
_DAY = 86400

requires_tools = pytest.mark.skipif(
    shutil.which("gpg") is None or shutil.which("curl") is None,
    reason="needs gpg and curl",
)


# ---------------------------------------------------------------------------------------------------------
# The doubles
# ---------------------------------------------------------------------------------------------------------


@dataclass
class S3Object:
    """One object of the S3 double."""

    body: bytes
    headers: dict[str, str]
    modified: datetime


@dataclass
class S3State:
    """What the S3 double holds and what it saw."""

    objects: dict[str, S3Object] = field(default_factory=dict)
    lock_days: float = 13.0
    bad_requests: list[str] = field(default_factory=list)
    deletes: list[str] = field(default_factory=list)
    refused_deletes: list[str] = field(default_factory=list)
    title_case_headers: bool = False

    def put(self, key: str, body: bytes, age_days: float, meta_sha: str = "x") -> None:
        """Store an object that is `age_days` old."""
        self.objects[key] = S3Object(
            body, {"x-amz-meta-sha256": meta_sha}, datetime.now(UTC) - timedelta(days=age_days)
        )


@dataclass
class NtfyState:
    """The posts that the ntfy double received."""

    posts: list[dict[str, str]] = field(default_factory=list)
    status: int = 200


def _handler_for(s3: S3State, ntfy: NtfyState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:  # silence
            return

        def _reply(
            self, code: int, body: bytes = b"", headers: Mapping[str, str] | None = None
        ) -> None:
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _check_signature(self, body: bytes) -> bool:
            auth = self.headers.get("Authorization", "")
            m = re.match(
                r"AWS4-HMAC-SHA256 Credential=([^/]+)/\d{8}/auto/s3/aws4_request, "
                r"SignedHeaders=([^,]+), Signature=[0-9a-f]{64}$",
                auth,
            )
            if not m or m.group(1) != _KEY_ID:
                s3.bad_requests.append(f"bad Authorization on {self.command} {self.path}")
                return False
            signed = m.group(2).split(";")
            if "host" not in signed or "x-amz-date" not in signed:
                s3.bad_requests.append("host or x-amz-date is not signed")
                return False
            if self.command == "PUT":
                sent = self.headers.get("x-amz-content-sha256", "")
                if "x-amz-content-sha256" not in signed or sent != hashlib.sha256(body).hexdigest():
                    s3.bad_requests.append(
                        "the payload hash is not signed or does not match the body"
                    )
                    return False
                if self.headers.get("x-amz-meta-sha256") and "x-amz-meta-sha256" not in signed:
                    s3.bad_requests.append("the metadata header is not signed")
                    return False
            return True

        def _route(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            url = urlparse(self.path)
            if self.headers.get("Host", "").startswith("127.0.0.1") is False:
                self._reply(400)
                return
            if not self._check_signature(body):
                self._reply(403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
                return
            parts = url.path.lstrip("/").split("/", 1)
            if parts[0] != _BUCKET:
                self._reply(404, b"<Error><Code>NoSuchBucket</Code></Error>")
                return
            key = parts[1] if len(parts) > 1 else ""
            if self.command == "PUT":
                headers = {
                    k.lower(): v
                    for k, v in self.headers.items()
                    if k.lower().startswith("x-amz-meta-")
                }
                s3.objects[key] = S3Object(body, headers, datetime.now(UTC))
                self._reply(200, headers={"ETag": '"x"'})
            elif self.command == "HEAD":
                obj = s3.objects.get(key)
                if obj is None:
                    self._reply(404)
                else:
                    meta = {
                        (k.title() if s3.title_case_headers else k): v
                        for k, v in obj.headers.items()
                    }
                    self._reply(200, headers={"Content-Type": "application/octet-stream", **meta})
            elif self.command == "DELETE":
                obj = s3.objects.get(key)
                if obj is not None and datetime.now(UTC) - obj.modified < timedelta(
                    days=s3.lock_days
                ):
                    s3.refused_deletes.append(key)
                    self._reply(403, b"<Error><Code>AccessDenied</Code></Error>")
                    return
                s3.objects.pop(key, None)
                s3.deletes.append(key)
                self._reply(204)
            elif self.command == "GET":
                prefix = parse_qs(url.query).get("prefix", [""])[0]
                items = "".join(
                    f"<Contents><Key>{k}</Key><LastModified>{o.modified.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"
                    f"</LastModified><Size>{len(o.body)}</Size></Contents>"
                    for k, o in sorted(s3.objects.items())
                    if k.startswith(prefix)
                )
                xml = (
                    f"<ListBucketResult><IsTruncated>false</IsTruncated>{items}</ListBucketResult>"
                )
                self._reply(200, xml.encode())
            else:
                self._reply(405)

        def do_PUT(self) -> None:
            self._route()

        def do_HEAD(self) -> None:
            self._route()

        def do_DELETE(self) -> None:
            self._route()

        def do_GET(self) -> None:
            self._route()

        def do_POST(self) -> None:  # the ntfy double: the topic path
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode() if length else ""
            if self.path == f"/{_TOPIC}":
                ntfy.posts.append(
                    {
                        "title": self.headers.get("Title", ""),
                        "priority": self.headers.get("Priority", ""),
                        "body": body,
                    }
                )
            self._reply(ntfy.status)

    return Handler


@dataclass
class Rig:
    """One test: the doubles, the folders, the key pair and the environment of the script."""

    tmp: Path
    s3: S3State
    ntfy: NtfyState
    bin: Path
    backup_dir: Path
    state_file: Path
    public_key: Path
    private_home: Path
    port: int
    env: dict[str, str]

    def run(self, *args: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
        """Run the script with the environment of the rig plus `extra_env`."""
        env = {**self.env, **extra_env}
        return subprocess.run(  # noqa: S603 - fixed argv
            ["bash", str(_SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def shim_calls(self) -> list[str]:
        """The command lines that the docker shim saw."""
        log = self.tmp / "docker.log"
        return log.read_text().splitlines() if log.exists() else []

    def curl_calls(self) -> list[str]:
        """The argument lines of every curl call."""
        log = self.tmp / "curl.log"
        return log.read_text().splitlines() if log.exists() else []

    def gpg_calls(self) -> list[str]:
        """The argument lines of every gpg call."""
        log = self.tmp / "gpg.log"
        return log.read_text().splitlines() if log.exists() else []

    def dumps(self) -> list[str]:
        """The local dump files, sorted."""
        return sorted(p.name for p in self.backup_dir.glob("hindsight-*.dump"))

    def remote_dumps(self) -> list[str]:
        """The encrypted dump keys in the S3 double, sorted."""
        return sorted(k for k in self.s3.objects if k.endswith(".dump.gpg"))


_DOCKER_SHIM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$SHIM_LOG_DIR/docker.log"
[ "$1" = compose ] && { echo "the job must not call docker compose" >&2; exit 99; }
case "$1" in
  ps)
    n=$(( $(cat "$SHIM_LOG_DIR/ps.count" 2>/dev/null || echo 0) + 1 ))
    echo "$n" >"$SHIM_LOG_DIR/ps.count"
    case "${STUB_DB:-up}" in
      up) echo "cid0123456789" ;;
      up_after_*) [ "$n" -gt "${STUB_DB#up_after_}" ] && echo "cid0123456789" ;;
    esac
    # the harness is switched to seshat while the job waits
    if [ -n "${STUB_FLIP_STATE_AFTER:-}" ] && [ "$n" -ge "$STUB_FLIP_STATE_AFTER" ]; then
      echo seshat >"$HINDSIGHT_BACKUP_STATE_FILE"
    fi
    exit 0 ;;
  exec)
    case " $* " in
      *" pg_dump "*)
        case "${STUB_DUMP:-ok}" in
          ok) for i in $(seq 1 200); do echo "PGDMP-stub-dump-line-$i"; done ;;
          fail_midway) echo "PGDMP-partial"; echo "pg_dump: error: connection lost" >&2; exit 1 ;;
          empty) ;;
        esac ;;
      *" pg_restore "*)
        cat >/dev/null
        if [ "${STUB_RESTORE:-ok}" = ok ]; then printf '; Archive created\n218; 1259 16713 TABLE public t1 hindsight\n'; else
          echo "pg_restore: error: could not read from input file" >&2; exit 1; fi ;;
      *" psql "*) echo "${STUB_DB_SIZE:-11534336}" ;;
    esac
    exit 0 ;;
esac
exit 0
"""

_WRAPPER = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$SHIM_LOG_DIR/__NAME__.log"
exec __REAL__ "$@"
"""


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture(scope="module")
def key_pair() -> Iterator[tuple[Path, Path]]:
    """A throwaway GnuPG key pair: the private home, and the armored public key file."""
    if shutil.which("gpg") is None:
        pytest.skip("needs gpg")
    base = Path(tempfile.mkdtemp(prefix="fre1857-gpg-", dir="/tmp"))
    home = base / "h"
    home.mkdir(mode=0o700)
    params = base / "params"
    params.write_text(
        "%no-protection\nKey-Type: eddsa\nKey-Curve: ed25519\nSubkey-Type: ecdh\nSubkey-Curve: cv25519\n"
        "Name-Real: test\nName-Email: test@example.invalid\nExpire-Date: 0\n%commit\n"
    )
    subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--gen-key", str(params)],
        check=True,
        capture_output=True,
    )
    pub = base / "public.asc"
    out = subprocess.run(
        ["gpg", "--homedir", str(home), "--armor", "--export"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    pub.write_text(out)
    yield home, pub
    subprocess.run(
        ["gpgconf", "--homedir", str(home), "--kill", "all"], check=False, capture_output=True
    )
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def rig(tmp_path: Path, key_pair: tuple[Path, Path]) -> Iterator[Rig]:
    home, pub = key_pair
    s3, ntfy = S3State(), NtfyState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(s3, ntfy))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "docker", _DOCKER_SHIM)
    for name in ("curl", "gpg"):
        real = shutil.which(name)
        assert real
        _write_exec(bin_dir / name, _WRAPPER.replace("__NAME__", name).replace("__REAL__", real))
    backup_dir = tmp_path / "backups"
    state_file = tmp_path / "harness_state"
    state_file.write_text("hermes\n")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "SHIM_LOG_DIR": str(tmp_path),
        "HINDSIGHT_BACKUP_DIR": str(backup_dir),
        "HINDSIGHT_BACKUP_STATE_FILE": str(state_file),
        "HINDSIGHT_BACKUP_PUBLIC_KEY_FILE": str(pub),
        "HINDSIGHT_BACKUP_S3_ENDPOINT": f"http://127.0.0.1:{port}",
        "HINDSIGHT_BACKUP_S3_BUCKET": _BUCKET,
        "HINDSIGHT_BACKUP_S3_ACCESS_KEY_ID": _KEY_ID,
        "HINDSIGHT_BACKUP_S3_SECRET_ACCESS_KEY": _SECRET,
        "HINDSIGHT_BACKUP_NTFY_URL": f"http://127.0.0.1:{port}/{_TOPIC}",
        "HINDSIGHT_BACKUP_TIMESTAMP": "20261215T023000Z",
        "HINDSIGHT_BACKUP_WAIT_SECONDS": "0",
    }
    yield Rig(tmp_path, s3, ntfy, bin_dir, backup_dir, state_file, pub, home, port, env)
    server.shutdown()
    server.server_close()


def _seed_local(rig: Rig, count: int) -> list[str]:
    """Old local dumps (and their hash files), oldest first. Names count down from 2026-12-01."""
    rig.backup_dir.mkdir(mode=0o700, exist_ok=True)
    names = []
    for n in range(count):
        day = datetime(2026, 11, 1, 2, 30, tzinfo=UTC) + timedelta(days=n)
        name = f"hindsight-{day.strftime('%Y%m%dT%H%M%SZ')}.dump"
        (rig.backup_dir / name).write_bytes(b"old")
        (rig.backup_dir / f"{name}.sha256").write_text("x")
        names.append(name)
    return names


def _seed_remote(rig: Rig, ages_days: list[float]) -> list[str]:
    """Old R2 objects with the given ages, each with its .sha256 object. Returns the dump keys.

    The ages count from the real clock, so the new dump of the run gets the real time too.
    """
    rig.env["HINDSIGHT_BACKUP_TIMESTAMP"] = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    keys = []
    for n, age in enumerate(ages_days):
        day = datetime.now(UTC) - timedelta(days=age)
        key = f"hindsight-{(day - timedelta(minutes=n)).strftime('%Y%m%dT%H%M%SZ')}.dump.gpg"
        rig.s3.put(key, b"enc", age)
        rig.s3.put(key.replace(".gpg", ".sha256"), b"sha", age)
        keys.append(key)
    return keys


# ---------------------------------------------------------------------------------------------------------
# 1. Skip only when the state is `seshat`; fail when it is not
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_the_state_seshat_skips_with_exit_0_and_touches_nothing(rig: Rig) -> None:
    rig.state_file.write_text("seshat\n")
    done = rig.run()
    assert done.returncode == 0, done.stderr
    assert "skipped" in done.stdout
    assert rig.shim_calls() == [], "a skip must not even look at Docker"
    assert rig.ntfy.posts == [] and rig.s3.objects == {}
    assert not rig.backup_dir.exists() or list(rig.backup_dir.iterdir()) == []


@requires_tools
def test_the_state_hermes_with_the_database_down_fails_and_does_not_look_like_a_skip(
    rig: Rig,
) -> None:
    done = rig.run(STUB_DB="down")
    assert done.returncode != 0
    assert "skipped" not in done.stdout + done.stderr
    assert "hindsight-db is not running" in done.stderr
    assert rig.ntfy.posts == [], "the run must not push by itself: the OnFailure unit does it, once"
    assert rig.dumps() == [] and rig.s3.objects == {}


def _ps_calls(rig: Rig) -> int:
    return sum(1 for line in rig.shim_calls() if line.startswith("ps "))


@requires_tools
def test_a_boot_race_waits_for_the_database_and_then_backs_up(rig: Rig) -> None:
    """`Persistent=true` runs the missed job at boot, maybe before the Hermes stack is up (FRE-1857, review)."""
    done = rig.run(
        STUB_DB="up_after_2", HINDSIGHT_BACKUP_WAIT_SECONDS="20", HINDSIGHT_BACKUP_WAIT_INTERVAL="1"
    )
    assert done.returncode == 0, done.stderr
    assert _ps_calls(rig) == 3, "it looked again until the container was there"
    assert rig.dumps() == ["hindsight-20261215T023000Z.dump"] and rig.remote_dumps()
    assert "waiting" in done.stdout


@requires_tools
def test_a_database_that_stays_down_still_fails_after_the_wait(rig: Rig) -> None:
    started = time.monotonic()
    done = rig.run(
        STUB_DB="down", HINDSIGHT_BACKUP_WAIT_SECONDS="3", HINDSIGHT_BACKUP_WAIT_INTERVAL="1"
    )
    assert done.returncode != 0 and "hindsight-db is not running" in done.stderr
    assert "skipped" not in done.stdout + done.stderr
    assert 3 <= time.monotonic() - started < 30, "it waited the bounded time, no longer"
    assert _ps_calls(rig) >= 3
    assert rig.dumps() == [] and rig.s3.objects == {}


@requires_tools
def test_the_wait_ends_in_a_skip_when_the_harness_switches_to_seshat(rig: Rig) -> None:
    done = rig.run(
        STUB_DB="down",
        STUB_FLIP_STATE_AFTER="2",
        HINDSIGHT_BACKUP_WAIT_SECONDS="30",
        HINDSIGHT_BACKUP_WAIT_INTERVAL="1",
    )
    assert done.returncode == 0, done.stderr
    assert "skipped" in done.stdout
    assert rig.dumps() == [] and rig.s3.objects == {} and rig.ntfy.posts == []


@requires_tools
def test_the_state_both_waits_for_the_database_like_hermes_and_does_not_warn(rig: Rig) -> None:
    """FRE-1868: Hermes runs in `both`, so a boot race is waited out, and `both` is no unknown value."""
    rig.state_file.write_text("both\n")
    done = rig.run(
        STUB_DB="up_after_2", HINDSIGHT_BACKUP_WAIT_SECONDS="20", HINDSIGHT_BACKUP_WAIT_INTERVAL="1"
    )
    assert done.returncode == 0, done.stderr
    assert _ps_calls(rig) == 3, "it looked again until the container was there"
    assert rig.dumps() == ["hindsight-20261215T023000Z.dump"] and rig.remote_dumps()
    assert "waiting" in done.stdout
    assert "unknown value" not in done.stdout + done.stderr


@pytest.mark.parametrize("state", [None, "garbage"])
@requires_tools
def test_the_wait_applies_only_to_the_state_hermes(rig: Rig, state: str | None) -> None:
    """A missing or unknown state is not a boot race: the run fails at once, as before."""
    if state is None:
        rig.state_file.unlink()
    else:
        rig.state_file.write_text(state)
    started = time.monotonic()
    done = rig.run(
        STUB_DB="down", HINDSIGHT_BACKUP_WAIT_SECONDS="60", HINDSIGHT_BACKUP_WAIT_INTERVAL="1"
    )
    assert done.returncode != 0 and time.monotonic() - started < 10
    assert _ps_calls(rig) == 1


def test_the_default_wait_is_ten_minutes_and_fits_the_unit_timeout() -> None:
    assert "HINDSIGHT_BACKUP_WAIT_SECONDS:-600" in _SCRIPT.read_text()
    assert re.search(r"^TimeoutStartSec=45min$", _unit("hindsight-backup.service"), re.M)


@pytest.mark.parametrize("state", [None, "", "garbage"])
@requires_tools
def test_a_missing_or_unreadable_state_is_not_seshat(rig: Rig, state: str | None) -> None:
    """harness.sh reads a missing file as `seshat`. The backup must not: it fails with the database down."""
    if state is None:
        rig.state_file.unlink()
    else:
        rig.state_file.write_text(state)
    done = rig.run(STUB_DB="down")
    assert done.returncode != 0 and "skipped" not in done.stdout


@requires_tools
def test_a_missing_state_with_the_database_up_backs_up(rig: Rig) -> None:
    rig.state_file.unlink()
    done = rig.run()
    assert done.returncode == 0, done.stderr
    assert len(rig.dumps()) == 1


# ---------------------------------------------------------------------------------------------------------
# 2. The dump
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_the_dump_goes_through_container_by_label_and_never_through_compose(rig: Rig) -> None:
    done = rig.run()
    assert done.returncode == 0, done.stderr
    calls = rig.shim_calls()
    assert any("label=com.docker.compose.service=hindsight-db" in c for c in calls)
    assert any("label=com.docker.compose.project=hermes" in c for c in calls)
    assert any("pg_dump -Fc" in c for c in calls)
    assert not any(c.startswith("compose") for c in calls)


@requires_tools
def test_a_pg_dump_that_fails_part_way_leaves_no_file_with_a_final_name(rig: Rig) -> None:
    done = rig.run(STUB_DUMP="fail_midway")
    assert done.returncode != 0
    assert list(rig.backup_dir.iterdir()) == [], "no final file, and the temporary file is removed"
    assert rig.s3.objects == {}


@requires_tools
def test_an_empty_dump_and_a_dump_that_pg_restore_cannot_read_are_refused(rig: Rig) -> None:
    for scenario in ({"STUB_DUMP": "empty"}, {"STUB_RESTORE": "fail"}):
        done = rig.run(**scenario)
        assert done.returncode != 0, scenario
        assert list(rig.backup_dir.iterdir()) == [], scenario
    assert rig.s3.objects == {}


@requires_tools
def test_the_local_set_is_mode_700_with_files_mode_600(rig: Rig) -> None:
    assert rig.run().returncode == 0
    assert stat.S_IMODE(rig.backup_dir.stat().st_mode) == 0o700
    files = list(rig.backup_dir.iterdir())
    assert files, "the dump and its hash file"
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name


# ---------------------------------------------------------------------------------------------------------
# 3. The off-VPS copy: gpg with the recipient file, the SHA-256 travels with the upload
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_the_upload_is_encrypted_to_the_recipient_file_and_the_sha256_travels_with_it(
    rig: Rig,
) -> None:
    done = rig.run()
    assert done.returncode == 0, done.stderr
    dump = rig.backup_dir / "hindsight-20261215T023000Z.dump"
    plain_sha = hashlib.sha256(dump.read_bytes()).hexdigest()
    obj = rig.s3.objects["hindsight-20261215T023000Z.dump.gpg"]
    assert obj.headers["x-amz-meta-sha256"] == plain_sha
    side = rig.s3.objects["hindsight-20261215T023000Z.dump.sha256"].body.decode()
    assert side == f"{plain_sha}  hindsight-20261215T023000Z.dump\n"
    assert dump.read_bytes() not in obj.body and b"PGDMP-stub" not in obj.body, (
        "the upload is not the plaintext"
    )
    assert rig.s3.bad_requests == []
    # gpg: the recipient file only, a throwaway homedir, never a keyring recipient
    (encrypt,) = [c for c in rig.gpg_calls() if "--encrypt" in c]
    assert f"--recipient-file {rig.public_key}" in encrypt
    assert not re.search(r"(^| )(-r|--recipient|--default-key|--hidden-recipient)( |$)", encrypt)
    assert "--homedir" in encrypt and str(rig.private_home) not in encrypt
    # the private key decrypts it to the same bytes, and the packet is a public-key encryption
    enc = rig.tmp / "enc.gpg"
    enc.write_bytes(obj.body)
    packets = subprocess.run(
        ["gpg", "--homedir", str(rig.tmp / "nohome"), "--batch", "--list-packets", str(enc)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ":pubkey enc packet:" in packets.stdout
    plain = subprocess.run(
        ["gpg", "--homedir", str(rig.private_home), "--batch", "--decrypt", str(enc)],
        capture_output=True,
        check=True,
    ).stdout
    assert hashlib.sha256(plain).hexdigest() == plain_sha


@pytest.mark.parametrize("title_case", [False, True])
@requires_tools
def test_the_check_reads_the_metadata_header_in_any_letter_case(rig: Rig, title_case: bool) -> None:
    """R2 answers in lowercase (HTTP/2); other S3 servers send X-Amz-Meta-Sha256. Both must pass the check."""
    rig.s3.title_case_headers = title_case
    assert rig.run().returncode == 0


@requires_tools
def test_a_private_key_file_is_refused_as_the_recipient(rig: Rig, tmp_path: Path) -> None:
    secret = subprocess.run(
        ["gpg", "--homedir", str(rig.private_home), "--armor", "--export-secret-keys"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    bad = tmp_path / "private.asc"
    bad.write_text(
        secret.replace("PRIVATE KEY BLOCK", "PUBLIC KEY BLOCK")
        + "\n-----BEGIN PGP PRIVATE KEY BLOCK-----\n"
    )
    done = rig.run(HINDSIGHT_BACKUP_PUBLIC_KEY_FILE=str(bad))
    assert done.returncode != 0 and "private key" in done.stderr
    assert rig.s3.objects == {}


@requires_tools
def test_a_failed_upload_fails_the_run_and_prunes_nothing(rig: Rig) -> None:
    _seed_local(rig, 16)
    done = rig.run(HINDSIGHT_BACKUP_S3_BUCKET="wrong-bucket")
    assert done.returncode != 0 and "upload" in done.stderr
    assert len(rig.dumps()) == 17, "the local set is not pruned before the upload worked"
    assert rig.ntfy.posts == [], "the failure push belongs to the OnFailure unit"


@requires_tools
def test_the_upload_must_come_back_with_the_same_sha256(rig: Rig) -> None:
    """If the stored object lost its metadata, the run fails and prunes nothing."""
    _seed_local(rig, 16)
    shim = rig.bin / "curl"
    real = shutil.which("curl", path=os.environ["PATH"])
    assert real
    # a curl that strips the metadata header of the PUT
    _write_exec(
        shim,
        "#!/usr/bin/env bash\nargs=()\nwhile [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "-H" ] && [[ "$2" == x-amz-meta-sha256:* ]]; then shift 2; continue; fi\n'
        f'  args+=("$1"); shift\ndone\nexec {real} "${{args[@]}}"\n',
    )
    done = rig.run()
    assert done.returncode != 0 and "SHA-256" in done.stderr
    assert len(rig.dumps()) == 17


# ---------------------------------------------------------------------------------------------------------
# 4. Retention by count, after a checked and uploaded dump
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_prune_by_count_keeps_the_newest_14_locally_after_a_good_run(rig: Rig) -> None:
    old = _seed_local(rig, 16)
    done = rig.run()
    assert done.returncode == 0, done.stderr
    kept = rig.dumps()
    assert len(kept) == 14
    assert "hindsight-20261215T023000Z.dump" in kept, "the new dump stays"
    assert old[0] not in kept and old[1] not in kept and old[2] not in kept
    assert not (rig.backup_dir / f"{old[0]}.sha256").exists(), "the hash file goes with its dump"


@requires_tools
def test_no_prune_when_the_new_dump_is_not_good(rig: Rig) -> None:
    _seed_local(rig, 16)
    assert rig.run(STUB_DUMP="fail_midway").returncode != 0
    assert len(rig.dumps()) == 16
    assert rig.run(STUB_RESTORE="fail").returncode != 0
    assert len(rig.dumps()) == 16


@requires_tools
def test_r2_prune_deletes_an_object_only_outside_the_newest_14_and_older_than_the_lock(
    rig: Rig,
) -> None:
    """Master's rule: outside the newest 14 AND older than 13 days. 14 young objects, then 3 old ones."""
    young = _seed_remote(rig, [1 + n for n in range(13)])  # 13 young + the new one = 14
    old = _seed_remote(rig, [14.5, 15.5, 16.5])
    done = rig.run()
    assert done.returncode == 0, done.stderr
    assert sorted(rig.s3.deletes) == sorted(
        k for key in old for k in (key, key.replace(".gpg", ".sha256"))
    )
    assert all(k in rig.s3.objects for k in young)
    assert rig.s3.refused_deletes == []


@requires_tools
def test_r2_prune_never_tries_to_delete_a_young_object_beyond_the_newest_14(rig: Rig) -> None:
    """Manual runs add extra objects. Three of them sit beyond the newest 14, all younger than 13 days."""
    _seed_remote(
        rig, [0.2 + n * 0.5 for n in range(16)]
    )  # 16 seeded + the new one = 17 objects, all young
    done = rig.run()
    assert done.returncode == 0, done.stderr
    assert rig.s3.deletes == [] and rig.s3.refused_deletes == [], "no delete was even tried"
    assert len(rig.remote_dumps()) == 17
    assert "kept in R2" in done.stdout


@requires_tools
def test_r2_prune_skips_an_object_inside_the_clock_margin(rig: Rig) -> None:
    """13 days and 2 hours old is older than the lock, but inside the 6 hours of margin: kept."""
    _seed_remote(rig, [1 + n for n in range(13)])
    (edge,) = _seed_remote(rig, [13 + 2 / 24])
    assert rig.run().returncode == 0
    assert edge in rig.s3.objects


@requires_tools
def test_a_lock_refusal_that_still_happens_fails_the_run(rig: Rig) -> None:
    """The bucket lock is stricter than the script believes (20 days): R2 refuses, and the run fails."""
    rig.s3.lock_days = 20
    _seed_remote(rig, [1 + n for n in range(13)])
    _seed_remote(rig, [15.0])
    done = rig.run()
    assert done.returncode != 0 and "refused" in done.stderr
    assert len(rig.s3.refused_deletes) == 1


@requires_tools
def test_one_run_deletes_at_most_max_prune_objects(rig: Rig) -> None:
    _seed_remote(rig, [1 + n for n in range(13)])
    _seed_remote(rig, [20 + n for n in range(8)])
    assert rig.run(HINDSIGHT_BACKUP_MAX_PRUNE="3").returncode == 0
    assert len([k for k in rig.s3.deletes if k.endswith(".dump.gpg")]) == 3


# ---------------------------------------------------------------------------------------------------------
# 5. The size push, once
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_the_size_push_goes_out_once_above_the_threshold_and_is_armed_again_below(rig: Rig) -> None:
    big = {"STUB_DB_SIZE": str(2 * 1024**3)}
    assert rig.run(**big).returncode == 0
    assert len(rig.ntfy.posts) == 1
    assert "1 GB" in rig.ntfy.posts[0]["body"] and rig.ntfy.posts[0]["title"]
    assert rig.ntfy.posts[0]["priority"] == "high"
    assert rig.run(**big, HINDSIGHT_BACKUP_TIMESTAMP="20261216T023000Z").returncode == 0
    assert len(rig.ntfy.posts) == 1, "one message when it passes, not one every night"
    assert rig.run(HINDSIGHT_BACKUP_TIMESTAMP="20261217T023000Z").returncode == 0  # small again
    assert rig.run(**big, HINDSIGHT_BACKUP_TIMESTAMP="20261218T023000Z").returncode == 0
    assert len(rig.ntfy.posts) == 2, "it passed the limit a second time"


@requires_tools
def test_no_size_push_below_the_threshold_and_a_failed_push_is_tried_again(rig: Rig) -> None:
    assert rig.run().returncode == 0 and rig.ntfy.posts == []
    rig.ntfy.status = 500
    big = {"STUB_DB_SIZE": str(2 * 1024**3)}
    done = rig.run(**big, HINDSIGHT_BACKUP_TIMESTAMP="20261216T023000Z")
    assert done.returncode == 0, "a failed size push must not fail the backup"
    assert not (rig.backup_dir / ".size-alert-sent").exists()
    rig.ntfy.status = 200
    assert rig.run(**big, HINDSIGHT_BACKUP_TIMESTAMP="20261217T023000Z").returncode == 0
    assert (rig.backup_dir / ".size-alert-sent").exists()


# ---------------------------------------------------------------------------------------------------------
# 6. The failure push, and secrets
# ---------------------------------------------------------------------------------------------------------


@requires_tools
def test_notify_failure_sends_one_push_and_nothing_else(rig: Rig) -> None:
    done = rig.run("--notify-failure")
    assert done.returncode == 0, done.stderr
    assert len(rig.ntfy.posts) == 1
    assert "journalctl -u hindsight-backup" in rig.ntfy.posts[0]["body"]
    assert rig.shim_calls() == [] and rig.s3.objects == {}
    assert _TOPIC not in done.stdout + done.stderr


@requires_tools
def test_notify_failure_without_a_url_exits_1(rig: Rig) -> None:
    done = rig.run("--notify-failure", HINDSIGHT_BACKUP_NTFY_URL="")
    assert done.returncode == 1 and rig.ntfy.posts == []


@requires_tools
def test_no_secret_and_no_ntfy_url_reach_a_command_line_or_a_log(rig: Rig) -> None:
    assert rig.run(STUB_DB_SIZE=str(2 * 1024**3)).returncode == 0
    assert rig.run("--notify-failure").returncode == 0
    for line in rig.curl_calls() + rig.gpg_calls() + rig.shim_calls():
        assert _SECRET not in line and _TOPIC not in line and _KEY_ID not in line, line
    assert rig.curl_calls(), "curl ran"
    assert all("-K -" in c for c in rig.curl_calls()), (
        "every curl call takes its config from standard input"
    )
    assert any(c.startswith("-4 ") or " -4 " in c for c in rig.curl_calls()), "ntfy goes over IPv4"


@requires_tools
def test_an_empty_r2_setting_fails_before_any_work(rig: Rig) -> None:
    done = rig.run(HINDSIGHT_BACKUP_S3_SECRET_ACCESS_KEY="")
    assert done.returncode != 0 and "SECRET_ACCESS_KEY" in done.stderr
    assert rig.shim_calls() == [] or all(not c.startswith("exec") for c in rig.shim_calls())


def test_the_script_is_valid_bash_and_executable() -> None:
    assert os.access(_SCRIPT, os.X_OK)
    assert (
        subprocess.run(["bash", "-n", str(_SCRIPT)], capture_output=True, check=False).returncode
        == 0
    )
    text = _SCRIPT.read_text()
    assert "set -Eeuo pipefail" in text
    assert "--recipient-file" in text
    assert "docker compose" not in re.sub(r"#.*", "", text)


# ---------------------------------------------------------------------------------------------------------
# 7. The units and the installer
# ---------------------------------------------------------------------------------------------------------


def _unit(name: str) -> str:
    return (_BACKUP_DIR / name).read_text()


def test_the_timer_runs_at_0230_utc_and_catches_up() -> None:
    timer = _unit("hindsight-backup.timer")
    assert re.search(r"^OnCalendar=\*-\*-\* 02:30:00 UTC$", timer, re.M)
    assert re.search(r"^Persistent=true$", timer, re.M)
    assert "WantedBy=timers.target" in timer


def test_the_service_runs_the_script_as_root_with_a_failure_unit_and_without_the_seshat_env_file() -> (
    None
):
    svc = _unit("hindsight-backup.service")
    assert re.search(r"^OnFailure=hindsight-backup-failure.service$", svc, re.M)
    assert _environment_files(svc) == [
        "-/etc/hindsight-backup/backup.env",
        "-/etc/hindsight-backup/ntfy.env",
    ], "optional: the script names the empty setting, and the failure push still goes out"
    assert re.search(r"^ExecStart=/usr/local/libexec/hindsight-backup$", svc, re.M)
    assert re.search(r"^Type=oneshot$", svc, re.M)
    assert "/opt/seshat/.env" not in re.sub(r"(?m)^#.*$", "", svc) and not re.search(
        r"^User=", svc, re.M
    ), "root, and no Seshat secrets"
    assert re.search(r"^ReadWritePaths=/var/backups/hindsight$", svc, re.M)
    fail = _unit("hindsight-backup-failure.service")
    assert "ExecStart=/usr/local/libexec/hindsight-backup --notify-failure" in fail
    assert "OnFailure" not in fail
    assert _environment_files(fail) == ["-/etc/hindsight-backup/ntfy.env"], (
        "the failure unit needs the ntfy URL only: a missing or broken backup.env must not stop the push"
    )


def _environment_files(unit: str) -> list[str]:
    """The `EnvironmentFile=` values of a unit, comments left out."""
    return re.findall(r"^EnvironmentFile=(\S+)$", re.sub(r"(?m)^\s*#.*$", "", unit), re.M)


def _systemd_environment(unit: str, files: Mapping[str, str]) -> dict[str, str] | None:
    """What systemd does with `EnvironmentFile=`: the variables, or None when the unit cannot start.

    A path with no `-` in front that is missing stops the start of the unit. A path with `-` is skipped. A line that is
    not NAME=value is ignored. This is the documented behaviour (systemd.exec).
    """
    env: dict[str, str] = {}
    for spec in _environment_files(unit):
        optional = spec.startswith("-")
        path = spec.lstrip("-")
        if path not in files:
            if optional:
                continue
            return None
        for line in files[path].splitlines():
            m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
            if m:
                env[m.group(1)] = m.group(2)
    return env


def _script_env(rig: Rig, unit_env: Mapping[str, str]) -> dict[str, str]:
    """The rig environment without any backup setting, plus what the unit loaded."""
    base = {k: v for k, v in rig.env.items() if not k.startswith("HINDSIGHT_BACKUP_S3_")}
    base.pop("HINDSIGHT_BACKUP_NTFY_URL")
    return {**base, **unit_env}


@requires_tools
def test_a_missing_backup_env_still_gives_exactly_one_push(rig: Rig) -> None:
    """Review finding: the failure unit loaded backup.env without `-`, so a missing file stopped the push too."""
    ntfy_env = f"HINDSIGHT_BACKUP_NTFY_URL=http://127.0.0.1:{rig.port}/{_TOPIC}\n"
    files = {"/etc/hindsight-backup/ntfy.env": ntfy_env}  # backup.env is missing
    main_env = _systemd_environment(_unit("hindsight-backup.service"), files)
    assert main_env is not None, "the main unit starts, and the script names the empty setting"
    ran = subprocess.run(  # noqa: S603 - fixed argv
        ["bash", str(_SCRIPT)],
        env=_script_env(rig, main_env),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert ran.returncode != 0 and "HINDSIGHT_BACKUP_S3_ENDPOINT is empty" in ran.stderr
    assert rig.ntfy.posts == [], "the run itself never pushes"
    fail_env = _systemd_environment(_unit("hindsight-backup-failure.service"), files)
    assert fail_env is not None, "the failure unit must start with no backup.env"
    pushed = subprocess.run(  # noqa: S603 - fixed argv
        ["bash", str(_SCRIPT), "--notify-failure"],
        env=_script_env(rig, fail_env),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert pushed.returncode == 0, pushed.stderr
    assert len(rig.ntfy.posts) == 1


@requires_tools
def test_a_broken_backup_env_does_not_stop_the_failure_push(rig: Rig) -> None:
    files = {
        "/etc/hindsight-backup/backup.env": "this is not an env file\n\x00\x01\n=\n",
        "/etc/hindsight-backup/ntfy.env": f"HINDSIGHT_BACKUP_NTFY_URL=http://127.0.0.1:{rig.port}/{_TOPIC}\n",
    }
    fail_env = _systemd_environment(_unit("hindsight-backup-failure.service"), files)
    assert fail_env == {"HINDSIGHT_BACKUP_NTFY_URL": f"http://127.0.0.1:{rig.port}/{_TOPIC}"}
    pushed = subprocess.run(  # noqa: S603 - fixed argv
        ["bash", str(_SCRIPT), "--notify-failure"],
        env=_script_env(rig, fail_env),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert pushed.returncode == 0 and len(rig.ntfy.posts) == 1


def test_the_emulation_of_environmentfile_knows_the_dash() -> None:
    """The helper must fail on the OLD unit shape (no `-`), or the two tests above prove nothing."""
    old = "[Service]\nEnvironmentFile=/etc/hindsight-backup/backup.env\n"
    assert _systemd_environment(old, {}) is None
    assert _systemd_environment(old.replace("=/", "=-/"), {}) == {}


def test_the_env_example_names_every_setting_and_holds_no_value() -> None:
    text = (_BACKUP_DIR / "env.example").read_text()
    names = re.findall(r"^([A-Z0-9_]+)=", text, re.M)
    assert names == [
        "HINDSIGHT_BACKUP_S3_ENDPOINT",
        "HINDSIGHT_BACKUP_S3_BUCKET",
        "HINDSIGHT_BACKUP_S3_ACCESS_KEY_ID",
        "HINDSIGHT_BACKUP_S3_SECRET_ACCESS_KEY",
    ], "the ntfy URL has its own file (ntfy.env)"
    assert all(
        line.split("=", 1)[1] == "" for line in text.splitlines() if re.match(r"^[A-Z0-9_]+=", line)
    )
    for name in names:
        assert name in _SCRIPT.read_text()


def _install(
    root: Path, *args: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv
        [
            "bash",
            str(_BACKUP_DIR / "install-hindsight-backup.sh"),
            "--root",
            str(root),
            "--no-systemctl",
            *args,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        timeout=60,
        check=False,
    )


def _fingerprint_of(home: Path) -> str:
    """The primary fingerprint of the throwaway key."""
    listing = subprocess.run(
        ["gpg", "--homedir", str(home), "--with-colons", "--fingerprint", "--list-keys"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))


def test_the_installer_dry_run_changes_nothing(tmp_path: Path) -> None:
    done = _install(tmp_path / "r", "--dry-run")
    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "r").exists()
    assert "hindsight-backup.timer" in done.stdout


@requires_tools
def test_the_installer_puts_files_in_place_with_root_only_modes(
    tmp_path: Path, key_pair: tuple[Path, Path]
) -> None:
    home, pub = key_pair
    dotenv = tmp_path / "seshat.env"
    dotenv.write_text("OTHER=1\nAGENT_OWNER_NTFY_URL=https://ntfy.example/topic-abc\nMORE=2\n")
    root = tmp_path / "r"
    done = _install(
        root,
        "--public-key",
        str(pub),
        "--expect-fingerprint",
        _fingerprint_of(home),
        "--ntfy-from-env-file",
        str(dotenv),
    )
    assert done.returncode == 0, done.stderr
    assert "topic-abc" not in done.stdout + done.stderr, "no value is printed"
    env_file = root / "etc/hindsight-backup/backup.env"
    ntfy_file = root / "etc/hindsight-backup/ntfy.env"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(ntfy_file.stat().st_mode) == 0o600
    assert ntfy_file.read_text() == "HINDSIGHT_BACKUP_NTFY_URL=https://ntfy.example/topic-abc\n"
    assert "NTFY" not in env_file.read_text(), "the URL is in its own file, not in backup.env"
    assert stat.S_IMODE((root / "etc/hindsight-backup").stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "var/backups/hindsight").stat().st_mode) == 0o700
    assert (root / "usr/local/libexec/hindsight-backup").stat().st_mode & stat.S_IXUSR
    assert (root / "etc/systemd/system/hindsight-backup.timer").exists()
    assert (
        stat.S_IMODE((root / "etc/hindsight-backup/backup-public-key.asc").stat().st_mode) == 0o600
    )


@requires_tools
def test_the_installer_refuses_a_private_key_and_a_wrong_fingerprint(
    tmp_path: Path, key_pair: tuple[Path, Path]
) -> None:
    home, pub = key_pair
    secret = tmp_path / "secret.asc"
    secret.write_text(
        subprocess.run(
            ["gpg", "--homedir", str(home), "--armor", "--export-secret-keys"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    done = _install(
        tmp_path / "r1", "--public-key", str(secret), "--expect-fingerprint", _fingerprint_of(home)
    )
    assert done.returncode != 0 and "private" in done.stderr
    done = _install(tmp_path / "r2", "--public-key", str(pub), "--expect-fingerprint", "0" * 40)
    assert done.returncode != 0 and "fingerprint" in done.stderr
    assert not (tmp_path / "r2/etc/hindsight-backup/backup-public-key.asc").exists()


@requires_tools
@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_the_installer_requires_the_expected_fingerprint_with_a_public_key(
    tmp_path: Path, key_pair: tuple[Path, Path], extra: list[str]
) -> None:
    """The job never checks which key it encrypts to; the fingerprint at install is the only proof (AC 3b)."""
    _home, pub = key_pair
    root = tmp_path / "r"
    done = _install(root, "--public-key", str(pub), *extra)
    assert done.returncode != 0
    assert "--expect-fingerprint" in done.stderr
    assert not (root / "etc/hindsight-backup/backup-public-key.asc").exists()
    assert not (root / "usr/local/libexec").exists(), "it stops before anything is installed"


def test_a_fingerprint_without_a_public_key_is_refused(tmp_path: Path) -> None:
    done = _install(tmp_path / "r", "--expect-fingerprint", "0" * 40)
    assert done.returncode != 0 and "--public-key" in done.stderr


@requires_tools
def test_the_installer_accepts_the_right_fingerprint_and_sets_env_values_from_stdin(
    tmp_path: Path, key_pair: tuple[Path, Path]
) -> None:
    home, pub = key_pair
    fpr = subprocess.run(
        ["gpg", "--homedir", str(home), "--with-colons", "--fingerprint", "--list-keys"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    fingerprint = next(line.split(":")[9] for line in fpr.splitlines() if line.startswith("fpr:"))
    root = tmp_path / "r"
    assert (
        _install(root, "--public-key", str(pub), "--expect-fingerprint", fingerprint).returncode
        == 0
    )
    done = subprocess.run(
        [
            "bash",
            str(_BACKUP_DIR / "install-hindsight-backup.sh"),
            "--root",
            str(root),
            "--no-systemctl",
            "--set-env",
            "HINDSIGHT_BACKUP_S3_SECRET_ACCESS_KEY",
        ],
        input="the-secret-value\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "the-secret-value" not in done.stdout + done.stderr
    text = (root / "etc/hindsight-backup/backup.env").read_text()
    assert text.count("HINDSIGHT_BACKUP_S3_SECRET_ACCESS_KEY=the-secret-value") == 1
    bad = subprocess.run(
        [
            "bash",
            str(_BACKUP_DIR / "install-hindsight-backup.sh"),
            "--root",
            str(root),
            "--no-systemctl",
            "--set-env",
            "PATH",
        ],
        input="x\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0, "only the settings of the backup can be set"
    ntfy = subprocess.run(  # noqa: S603 - fixed argv
        [
            "bash",
            str(_BACKUP_DIR / "install-hindsight-backup.sh"),
            "--root",
            str(root),
            "--no-systemctl",
            "--set-env",
            "HINDSIGHT_BACKUP_NTFY_URL",
        ],
        input="https://ntfy.example/other\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert ntfy.returncode == 0, ntfy.stderr
    assert "other" not in ntfy.stdout + ntfy.stderr
    assert (root / "etc/hindsight-backup/ntfy.env").read_text() == (
        "HINDSIGHT_BACKUP_NTFY_URL=https://ntfy.example/other\n"
    )
    assert "NTFY" not in (root / "etc/hindsight-backup/backup.env").read_text()


def test_the_installer_adds_the_two_paths_to_the_unreadable_list_once(tmp_path: Path) -> None:
    root = tmp_path / "r"
    listing = root / "etc/hermes-podman/unreadable-paths"
    listing.parent.mkdir(parents=True)
    listing.write_text("/opt/seshat/.env\n")
    for _ in range(2):
        assert _install(root).returncode == 0
    lines = listing.read_text().splitlines()
    assert lines.count("/var/backups/hindsight") == 1 and lines.count("/etc/hindsight-backup") == 1
    assert lines[0] == "/opt/seshat/.env", "an old line stays"


def test_the_timer_is_enabled_only_when_asked(tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [
            "bash",
            str(_BACKUP_DIR / "install-hindsight-backup.sh"),
            "--root",
            str(tmp_path / "r"),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0
    assert "+ systemctl enable" not in done.stdout
    assert "+ systemctl daemon-reload" in done.stdout
    done = subprocess.run(  # noqa: S603
        [
            "bash",
            str(_BACKUP_DIR / "install-hindsight-backup.sh"),
            "--root",
            str(tmp_path / "r"),
            "--dry-run",
            "--enable-timer",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert "systemctl enable --now hindsight-backup.timer" in done.stdout
