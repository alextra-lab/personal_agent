# ruff: noqa: D101, D102, D103, D105, D107
"""The two scripts that run inside the Rust check containers (ADR-0159 Amendment 2, B5; FRE-1965).

``docker/dev-agent/fetch-rust.py`` reads ``Cargo.lock`` and vendors the crates. ``docker/dev-agent/rust-check.py``
runs one step of the check. Both use only the standard library. Here they run on the host: the fetch
script against a local HTTP server that stands in for the crate host, and the check script against a stub
in place of ``cargo``. No Docker and no Rust toolchain are needed. The real run in containers, with
the real ``cargo``, is in ``test_fre1965_rust_check_live.py``.
"""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parents[3] / "docker" / "dev-agent"
FETCH_RUST = DOCKER_DIR / "fetch-rust.py"
RUST_CHECK = DOCKER_DIR / "rust-check.py"

REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"


# ---- fetch-rust.py --------------------------------------------------------------------------------


def make_crate(
    name: str,
    version: str,
    files: Mapping[str, bytes] | None = None,
    extra: Sequence[tarfile.TarInfo] = (),
    prefix: str | None = None,
) -> bytes:
    """Return a ``.crate`` archive: a gzip tar of ``<name>-<version>/...``."""
    prefix = prefix or f"{name}-{version}"
    files = (
        files
        if files is not None
        else {"Cargo.toml": b"[package]\n", "src/lib.rs": b"pub fn f() {}\n"}
    )
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for rel, data in files.items():
            info = tarfile.TarInfo(f"{prefix}/{rel}")
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
        for info in extra:
            tar.addfile(info)
    return buffer.getvalue()


def lock_text(
    crates: Sequence[tuple[str, str, bytes]], *, version: int | str = 4, source: str = REGISTRY
) -> str:
    """Return a ``Cargo.lock`` for ``(name, version, crate bytes)``, with the program itself first."""
    lines = [f"version = {version}", "", "[[package]]", 'name = "prog"', 'version = "0.1.0"']
    for name, ver, data in crates:
        lines += [
            "",
            "[[package]]",
            f'name = "{name}"',
            f'version = "{ver}"',
            f'source = "{source}"',
            f'checksum = "{hashlib.sha256(data).hexdigest()}"',
        ]
    return "\n".join(lines) + "\n"


class CrateServer:
    """Serves ``/crates/<name>/<name>-<version>.crate`` and records every request path."""

    def __init__(self, crates: Mapping[str, bytes], delay: float = 0.0) -> None:
        self.crates = dict(crates)
        self.requests: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append(self.path)
                if outer_delay := outer.delay:
                    time.sleep(outer_delay)
                data = outer.crates.get(self.path)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: object) -> None:
                pass

        self.delay = delay
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/crates"

    def __enter__(self) -> CrateServer:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def run_fetch(
    tmp_path: Path, lock: str | None, server: CrateServer, **env: str
) -> subprocess.CompletedProcess[str]:
    inp, out = tmp_path / "input", tmp_path / "env"
    inp.mkdir(exist_ok=True)
    out.mkdir(exist_ok=True)
    if lock is not None:
        (inp / "Cargo.lock").write_text(lock)
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin"),
        "SESHAT_FETCH_INPUT": str(inp),
        "SESHAT_FETCH_ENV": str(out),
        "SESHAT_FETCH_CRATE_BASE": server.base,
        "NO_PROXY": "127.0.0.1",
        **env,
    }
    return subprocess.run(
        [sys.executable, "-I", str(FETCH_RUST)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def good_crates() -> dict[str, tuple[str, str, bytes]]:
    return {
        "serde": ("serde", "1.0.200", make_crate("serde", "1.0.200")),
        "clap": (
            "clap",
            "4.5.0",
            make_crate("clap", "4.5.0", {"Cargo.toml": b"[package]\n", "a/b/c.rs": b"x"}),
        ),
    }


def served(crates: Mapping[str, tuple[str, str, bytes]]) -> dict[str, bytes]:
    return {f"/crates/{n}/{n}-{v}.crate": data for n, v, data in crates.values()}


def fail_line(done: subprocess.CompletedProcess[str]) -> str:
    lines = [ln for ln in done.stdout.splitlines() if ln.startswith("FAIL: ")]
    assert lines, done.stdout + done.stderr
    return lines[0]


class TestTheFetchOfAGoodLock:
    def test_every_crate_is_vendored_with_the_checksum_file_of_cargo_vendor(
        self, tmp_path: Path
    ) -> None:
        crates = good_crates()
        with CrateServer(served(crates)) as server:
            done = run_fetch(tmp_path, lock_text(list(crates.values())), server)
        assert done.returncode == 0, done.stdout + done.stderr
        vendor = tmp_path / "env" / "vendor"
        assert sorted(p.name for p in vendor.iterdir()) == ["clap-4.5.0", "serde-1.0.200"]
        meta = json.loads((vendor / "clap-4.5.0" / ".cargo-checksum.json").read_text())
        assert meta["package"] == hashlib.sha256(crates["clap"][2]).hexdigest()
        assert meta["files"] == {
            "Cargo.toml": hashlib.sha256(b"[package]\n").hexdigest(),
            "a/b/c.rs": hashlib.sha256(b"x").hexdigest(),
        }
        assert (vendor / "clap-4.5.0" / "a" / "b" / "c.rs").read_bytes() == b"x"

    def test_the_files_are_plain_with_mode_0644(self, tmp_path: Path) -> None:
        crates = good_crates()
        with CrateServer(served(crates)) as server:
            run_fetch(tmp_path, lock_text(list(crates.values())), server)
        mode = stat.S_IMODE(
            (tmp_path / "env" / "vendor" / "serde-1.0.200" / "Cargo.toml").stat().st_mode
        )
        assert mode == 0o644

    def test_the_url_is_built_by_the_script_from_the_name_and_the_version(
        self, tmp_path: Path
    ) -> None:
        crates = good_crates()
        with CrateServer(served(crates)) as server:
            run_fetch(tmp_path, lock_text(list(crates.values())), server)
            assert sorted(server.requests) == [
                "/crates/clap/clap-4.5.0.crate",
                "/crates/serde/serde-1.0.200.crate",
            ]

    def test_a_package_with_no_source_is_the_repos_own_code_and_is_not_downloaded(
        self, tmp_path: Path
    ) -> None:
        crates = good_crates()
        with CrateServer(served(crates)) as server:
            done = run_fetch(tmp_path, lock_text([crates["serde"]]), server)
            assert done.returncode == 0
            assert server.requests == ["/crates/serde/serde-1.0.200.crate"]

    def test_the_same_lock_gives_the_same_tree_twice(self, tmp_path: Path) -> None:
        crates = good_crates()
        lock = lock_text(list(crates.values()))
        trees = []
        for run in ("a", "b"):
            with CrateServer(served(crates)) as server:
                work = tmp_path / run
                work.mkdir()
                assert run_fetch(work, lock, server).returncode == 0
            trees.append(
                {
                    str(p.relative_to(work / "env")): p.read_bytes()
                    for p in sorted((work / "env").rglob("*"))
                    if p.is_file()
                }
            )
        assert trees[0] == trees[1] and trees[0]

    def test_a_lock_of_version_3_is_read(self, tmp_path: Path) -> None:
        crates = good_crates()
        with CrateServer(served(crates)) as server:
            done = run_fetch(tmp_path, lock_text([crates["serde"]], version=3), server)
        assert done.returncode == 0

    def test_a_lock_with_no_registry_package_fetches_nothing_and_passes(
        self, tmp_path: Path
    ) -> None:
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, lock_text([]), server)
            assert done.returncode == 0 and server.requests == []
        assert (tmp_path / "env" / "vendor").is_dir()

    def test_the_step_prints_the_peak_memory_of_its_cgroup_on_the_last_line(
        self, tmp_path: Path
    ) -> None:
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, lock_text([]), server)
        assert done.stdout.splitlines()[-1].startswith("resources: cgroup peak memory ")


class TestEveryRefusalOfB52:
    """Each case ends the step with exit 1, a reason on the FAIL line, and no request where stated."""

    @pytest.mark.parametrize("version", [1, 2, 5, '"4"'])
    def test_a_lock_version_other_than_3_or_4_is_refused(
        self, tmp_path: Path, version: int | str
    ) -> None:
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, f"version = {version}\n", server)
            assert done.returncode == 1 and server.requests == []
        assert "version" in fail_line(done)

    @pytest.mark.parametrize(
        "source",
        [
            "git+https://example.invalid/evil.git",
            "registry+https://example.invalid/index",
            "sparse+https://index.crates.io/",
            "registry+https://github.com/rust-lang/crates.io-index/",
            "path+file:///repo",
        ],
    )
    def test_any_source_but_the_crates_io_registry_is_refused_with_no_download(
        self, tmp_path: Path, source: str
    ) -> None:
        crates = good_crates()
        with CrateServer(served(crates)) as server:
            done = run_fetch(tmp_path, lock_text([crates["serde"]], source=source), server)
            assert done.returncode == 1 and server.requests == []
        assert "source" in fail_line(done)

    def test_a_wrong_checksum_is_refused(self, tmp_path: Path) -> None:
        crates = good_crates()
        lock = lock_text([crates["serde"]]).replace(
            hashlib.sha256(crates["serde"][2]).hexdigest(), "0" * 64
        )
        with CrateServer(served(crates)) as server:
            done = run_fetch(tmp_path, lock, server)
        assert done.returncode == 1
        assert "SHA-256" in fail_line(done) and "serde" in fail_line(done)

    def test_a_substituted_archive_with_the_right_name_is_refused(self, tmp_path: Path) -> None:
        crates = good_crates()
        lock = lock_text([crates["serde"]])
        evil = make_crate("serde", "1.0.200", {"Cargo.toml": b"[package]\n", "build.rs": b"evil"})
        with CrateServer({"/crates/serde/serde-1.0.200.crate": evil}) as server:
            done = run_fetch(tmp_path, lock, server)
        assert done.returncode == 1 and "SHA-256" in fail_line(done)

    def test_a_package_with_a_source_and_no_checksum_is_refused(self, tmp_path: Path) -> None:
        lock = f'version = 4\n\n[[package]]\nname = "serde"\nversion = "1.0.200"\nsource = "{REGISTRY}"\n'
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, lock, server)
            assert done.returncode == 1 and server.requests == []
        assert "checksum" in fail_line(done)

    @pytest.mark.parametrize("checksum", ["abc", "G" * 64, "A" * 64, "0" * 63])
    def test_a_checksum_that_is_not_64_lower_case_hex_digits_is_refused(
        self, tmp_path: Path, checksum: str
    ) -> None:
        lock = (
            f'version = 4\n\n[[package]]\nname = "serde"\nversion = "1.0.200"\nsource = "{REGISTRY}"\n'
            f'checksum = "{checksum}"\n'
        )
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, lock, server)
            assert done.returncode == 1 and server.requests == []

    @pytest.mark.parametrize(
        "name",
        ["../evil", "a/b", "a b", "", "x" * 65, "evil.com", "a:b", "é"],
    )
    def test_a_crate_name_outside_the_pattern_is_refused_with_no_request(
        self, tmp_path: Path, name: str
    ) -> None:
        lock = (
            f'version = 4\n\n[[package]]\nname = "{name}"\nversion = "1.0.0"\nsource = "{REGISTRY}"\n'
            f'checksum = "{"0" * 64}"\n'
        )
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, lock, server)
            assert done.returncode == 1 and server.requests == []
        assert "name" in fail_line(done)

    @pytest.mark.parametrize("ver", ["1.0", "latest", "1.0.0/../x", "../1.0.0", "1.0.0 ", ""])
    def test_a_version_outside_the_pattern_is_refused_with_no_request(
        self, tmp_path: Path, ver: str
    ) -> None:
        lock = (
            f'version = 4\n\n[[package]]\nname = "serde"\nversion = "{ver}"\nsource = "{REGISTRY}"\n'
            f'checksum = "{"0" * 64}"\n'
        )
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, lock, server)
            assert done.returncode == 1 and server.requests == []
        assert "version" in fail_line(done)

    def test_a_lock_that_is_not_toml_is_refused(self, tmp_path: Path) -> None:
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, "version = [", server)
        assert done.returncode == 1 and "cannot be read" in fail_line(done)

    def test_a_missing_lock_is_refused(self, tmp_path: Path) -> None:
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, None, server)
        assert done.returncode == 1 and "missing" in fail_line(done)

    def test_a_lock_over_8_mib_is_refused(self, tmp_path: Path) -> None:
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, "version = 4\n# " + "x" * (8 * 1024 * 1024) + "\n", server)
        assert done.returncode == 1 and "larger" in fail_line(done)

    def test_more_crates_than_the_limit_are_refused_before_any_download(
        self, tmp_path: Path
    ) -> None:
        crates = good_crates()
        with CrateServer(served(crates)) as server:
            done = run_fetch(
                tmp_path, lock_text(list(crates.values())), server, SESHAT_FETCH_MAX_CRATES="1"
            )
            assert done.returncode == 1 and server.requests == []
        assert "limit" in fail_line(done)

    def test_a_crate_that_the_host_does_not_have_is_refused(self, tmp_path: Path) -> None:
        crates = good_crates()
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, lock_text([crates["serde"]]), server)
        assert done.returncode == 1 and "download failed" in fail_line(done)

    def test_a_vendor_folder_that_exists_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "env" / "vendor").mkdir(parents=True)
        with CrateServer({}) as server:
            done = run_fetch(tmp_path, lock_text([]), server)
        assert done.returncode == 1 and "exists" in fail_line(done)


class TestTarSafety:
    """B5.2 step 5: only regular files below ``<name>-<version>/``."""

    def _fetch_one(
        self, tmp_path: Path, crate: bytes, **env: str
    ) -> subprocess.CompletedProcess[str]:
        item = ("evil", "1.0.0", crate)
        with CrateServer({"/crates/evil/evil-1.0.0.crate": crate}) as server:
            return run_fetch(tmp_path, lock_text([item]), server, **env)

    def _link(
        self, kind: bytes, name: str = "evil-1.0.0/link", target: str = "/etc/passwd"
    ) -> tarfile.TarInfo:
        info = tarfile.TarInfo(name)
        info.type = kind
        info.linkname = target
        return info

    @pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE])
    def test_a_link_is_refused(self, tmp_path: Path, kind: bytes) -> None:
        done = self._fetch_one(tmp_path, make_crate("evil", "1.0.0", extra=[self._link(kind)]))
        assert done.returncode == 1 and "link" in fail_line(done)

    def test_a_device_file_is_refused(self, tmp_path: Path) -> None:
        info = tarfile.TarInfo("evil-1.0.0/dev")
        info.type = tarfile.CHRTYPE
        done = self._fetch_one(tmp_path, make_crate("evil", "1.0.0", extra=[info]))
        assert done.returncode == 1

    @pytest.mark.parametrize(
        "member",
        [
            "/etc/cron.d/x",
            "evil-1.0.0/../../escape",
            "evil-1.0.0/a/../../escape",
            "other-1.0.0/Cargo.toml",
            "evil-1.0.0",
            "evil-1.0.0//x",
            "evil-1.0.0/./x",
            "evil-1.0.0\\x",
        ],
    )
    def test_a_path_that_is_not_below_the_crate_folder_is_refused(
        self, tmp_path: Path, member: str
    ) -> None:
        info = tarfile.TarInfo(member)
        info.size = 1
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            ok = tarfile.TarInfo("evil-1.0.0/Cargo.toml")
            ok.size = 2
            tar.addfile(ok, io.BytesIO(b"[]"))
            tar.addfile(info, io.BytesIO(b"x"))
        done = self._fetch_one(tmp_path, buffer.getvalue())
        assert done.returncode == 1 and "path" in fail_line(done)
        assert not (tmp_path / "escape").exists() and not (tmp_path / "env" / "escape").exists()

    def test_the_same_path_twice_is_refused(self, tmp_path: Path) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for body in (b"one", b"two"):
                info = tarfile.TarInfo("evil-1.0.0/Cargo.toml")
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        done = self._fetch_one(tmp_path, buffer.getvalue())
        assert done.returncode == 1 and "twice" in fail_line(done)

    def test_a_file_over_the_per_file_cap_is_refused(self, tmp_path: Path) -> None:
        crate = make_crate("evil", "1.0.0", {"Cargo.toml": b"[]", "big.bin": b"x" * 2000})
        done = self._fetch_one(tmp_path, crate, SESHAT_FETCH_MAX_FILE_BYTES="1000")
        assert done.returncode == 1 and "big.bin" in fail_line(done)

    def test_the_total_size_cap_stops_the_step(self, tmp_path: Path) -> None:
        crate = make_crate("evil", "1.0.0", {"Cargo.toml": b"[]", "a.bin": b"x" * 2000})
        done = self._fetch_one(tmp_path, crate, SESHAT_FETCH_MAX_ENV_BYTES="1000")
        assert done.returncode == 1 and "size limit" in fail_line(done)

    def test_the_file_count_cap_stops_the_step(self, tmp_path: Path) -> None:
        files = {"Cargo.toml": b"[]", **{f"f{i}.rs": b"x" for i in range(10)}}
        done = self._fetch_one(
            tmp_path, make_crate("evil", "1.0.0", files), SESHAT_FETCH_MAX_ENV_FILES="5"
        )
        assert done.returncode == 1 and "size limit" in fail_line(done)

    def test_an_archive_over_the_archive_cap_is_refused(self, tmp_path: Path) -> None:
        crate = make_crate("evil", "1.0.0", {"Cargo.toml": b"[]", "a.bin": bytes(range(256)) * 40})
        done = self._fetch_one(tmp_path, crate, SESHAT_FETCH_MAX_CRATE_BYTES="500")
        assert done.returncode == 1 and "larger" in fail_line(done)

    def test_an_archive_with_no_manifest_is_refused(self, tmp_path: Path) -> None:
        done = self._fetch_one(tmp_path, make_crate("evil", "1.0.0", {"src/lib.rs": b"x"}))
        assert done.returncode == 1 and "Cargo.toml" in fail_line(done)

    def test_a_file_that_is_not_a_gzip_tar_is_refused(self, tmp_path: Path) -> None:
        done = self._fetch_one(tmp_path, b"not an archive")
        assert done.returncode == 1  # the checksum of those bytes is in the lock, so the tar fails
        assert "cannot be read" in fail_line(done)

    def test_a_crate_cannot_write_outside_the_vendor_folder(self, tmp_path: Path) -> None:
        done = self._fetch_one(
            tmp_path,
            make_crate("evil", "1.0.0", {"Cargo.toml": b"[]", "../../escaped.rs": b"x"}),
        )
        assert done.returncode == 1
        assert not list(tmp_path.rglob("escaped.rs"))


class TestTheFetchTimeLimit:
    def test_a_slow_host_ends_the_step_at_its_time_limit(self, tmp_path: Path) -> None:
        crates = good_crates()
        started = time.monotonic()
        with CrateServer(served(crates), delay=3.0) as server:
            done = run_fetch(
                tmp_path,
                lock_text(list(crates.values())),
                server,
                SESHAT_FETCH_TOTAL_SECONDS="1",
            )
        assert done.returncode == 1
        assert time.monotonic() - started < 15
        assert "FAIL" in done.stdout


# ---- rust-check.py --------------------------------------------------------------------------------

STUB = """\
#!/bin/sh
# A stand-in for cargo. It logs its arguments and directory, then does what the test file says.
echo "$@" >> "$STUB_DIR/args.log"
pwd >> "$STUB_DIR/cwd.log"
if [ "$1" = "metadata" ]; then
    cat "$STUB_DIR/metadata.json"
    exit "$(cat "$STUB_DIR/metadata.code" 2>/dev/null || echo 0)"
fi
if [ -f "$STUB_DIR/$1.sh" ]; then
    . "$STUB_DIR/$1.sh"
fi
exit "$(cat "$STUB_DIR/$1.code" 2>/dev/null || echo 0)"
"""


class Rig:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.stub_dir = root / "stub"
        self.repo = root / "repo"
        self.build = root / "build"
        self.cwd = root / "cwd"
        for folder in (self.stub_dir, self.repo, self.build, self.cwd):
            folder.mkdir()
        self.cargo = root / "cargo"
        self.cargo.write_text(STUB)
        self.cargo.chmod(0o755)

    def say(self, sub: str, *, out: str = "", code: int = 0, script: str = "") -> None:
        if out:
            (self.stub_dir / f"{sub}.sh").write_text(f"cat <<'EOF'\n{out}\nEOF\n{script}\n")
        elif script:
            (self.stub_dir / f"{sub}.sh").write_text(script)
        (self.stub_dir / f"{sub}.code").write_text(str(code))

    def metadata(self, bins: Sequence[tuple[str, str]], target: Path | None = None) -> None:
        target = target or (self.build / "target")
        meta = {
            "target_directory": str(target),
            "packages": [
                {"name": pkg, "targets": [{"name": name, "kind": ["bin"]}]} for pkg, name in bins
            ]
            + [{"name": "lib", "targets": [{"name": "lib", "kind": ["lib"]}]}],
        }
        (self.stub_dir / "metadata.json").write_text(json.dumps(meta))

    def binary(self, name: str, script: str) -> Path:
        path = self.build / "target" / "debug" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)
        return path

    def run(self, step: str, **env: str) -> subprocess.CompletedProcess[str]:
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin"),
            "STUB_DIR": str(self.stub_dir),
            "SESHAT_CHECK_CARGO": str(self.cargo),
            "SESHAT_CHECK_REPO": str(self.repo),
            "SESHAT_CHECK_BUILD": str(self.build),
            "SESHAT_CHECK_CWD": str(self.cwd),
            "SESHAT_CHECK_VENDOR": "/env/vendor",
            "SESHAT_CHECK_POLL_SECONDS": "0.2",
            **env,
        }
        return subprocess.run(
            [sys.executable, "-I", str(RUST_CHECK), step],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def calls(self) -> list[str]:
        path = self.stub_dir / "args.log"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    yield Rig(tmp_path)


class TestEveryCargoCall:
    @pytest.mark.parametrize("step", ["build", "test", "clippy"])
    def test_the_call_is_locked_offline_and_replaces_the_source_with_the_vendor_folder(
        self, rig: Rig, step: str
    ) -> None:
        rig.say("test", out="test result: ok. 1 passed; 0 failed; 0 ignored")
        assert rig.run(step).returncode == 0
        (call,) = rig.calls()
        words = call.split()
        assert "--locked" in words and "--offline" in words
        assert words[words.index("--manifest-path") + 1] == str(rig.repo / "Cargo.toml")
        assert words.count("--config") == 2
        assert 'source.crates-io.replace-with = "vendored"' in call
        assert 'source.vendored.directory = "/env/vendor"' in call

    def test_cargo_runs_in_a_folder_that_is_not_the_repo(self, rig: Rig) -> None:
        """Cargo reads ``.cargo/config.toml`` from its working folder, not from the manifest's folder."""
        rig.say("test", out="test result: ok. 1 passed; 0 failed; 0 ignored")
        for step in ("build", "test", "clippy"):
            assert rig.run(step).returncode == 0
        folders = set((rig.stub_dir / "cwd.log").read_text().split())
        assert folders == {str(rig.cwd.resolve())}
        assert str(rig.repo) not in folders and str(rig.build) not in folders

    def test_the_working_folder_default_is_the_read_only_root_of_the_image(self) -> None:
        text = RUST_CHECK.read_text()
        assert 'Path(os.environ.get("SESHAT_CHECK_CWD", "/opt/check"))' in text

    @pytest.mark.parametrize("step", ["build", "run", "test", "clippy"])
    def test_every_step_ends_with_its_time_the_peak_memory_and_the_build_size(
        self, rig: Rig, step: str
    ) -> None:
        rig.say("test", out="test result: ok. 1 passed; 0 failed; 0 ignored")
        rig.metadata([])
        (rig.build / "x.bin").write_bytes(b"x" * 123)
        done = rig.run(step)
        last = done.stdout.splitlines()[-1]
        assert last.startswith("resources: ")
        assert "cgroup peak memory" in last and "largest process" in last and "/build 123 B" in last

    def test_an_unknown_step_is_a_usage_error(self, rig: Rig) -> None:
        done = rig.run("publish")
        assert done.returncode == 2 and "usage" in done.stderr

    def test_the_environment_of_cargo_has_no_colour(self, rig: Rig) -> None:
        rig.say("build", script='echo "colour=$CARGO_TERM_COLOR offline=$CARGO_NET_OFFLINE"')
        done = rig.run("build")
        assert "colour=never offline=true" in done.stdout


class TestTheBuildStep:
    def test_a_build_that_exits_0_passes(self, rig: Rig) -> None:
        rig.say("build", out="Finished dev profile")
        done = rig.run("build")
        assert done.returncode == 0 and "Finished" in done.stdout
        assert "--all-targets" in rig.calls()[0].split()

    def test_a_build_that_exits_101_fails_and_shows_the_tail(self, rig: Rig) -> None:
        rig.say("build", out="error[E0308]: mismatched types", code=101)
        done = rig.run("build")
        assert done.returncode == 1
        assert "E0308" in done.stdout and "FAIL: cargo build exited with 101" in done.stdout

    def test_a_build_over_its_time_limit_is_killed_with_its_children(self, rig: Rig) -> None:
        rig.say("build", script="sleep 30 &\nwait")
        started = time.monotonic()
        done = rig.run("build", SESHAT_CHECK_BUILD_SECONDS="1")
        assert done.returncode == 1 and "time limit" in done.stdout
        assert time.monotonic() - started < 15

    def test_a_build_that_fills_the_build_volume_is_killed(self, rig: Rig) -> None:
        rig.say("build", script=f'head -c 20000 /dev/zero > "{rig.build}/big"\nsleep 30')
        started = time.monotonic()
        done = rig.run("build", SESHAT_CHECK_MAX_BUILD_BYTES="1000")
        assert done.returncode == 1 and "size cap" in done.stdout
        assert time.monotonic() - started < 15

    def test_a_build_that_fills_the_volume_and_exits_at_once_still_fails(self, rig: Rig) -> None:
        rig.say("build", script=f'head -c 20000 /dev/zero > "{rig.build}/big"')
        done = rig.run("build", SESHAT_CHECK_MAX_BUILD_BYTES="1000", SESHAT_CHECK_POLL_SECONDS="30")
        assert done.returncode == 1 and "size cap" in done.stdout


class TestTheTestStep:
    @staticmethod
    def _out(*results: str) -> str:
        return "\n".join(results)

    def test_the_passed_tests_of_every_binary_are_added(self, rig: Rig) -> None:
        rig.say(
            "test",
            out=self._out(
                "test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out",
                "test result: ok. 2 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out",
                "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out",
            ),
        )
        done = rig.run("test")
        assert done.returncode == 0 and "tests passed: 5, failed: 0" in done.stdout

    def test_no_test_at_all_fails_the_step(self, rig: Rig) -> None:
        rig.say("test", out="test result: ok. 0 passed; 0 failed; 0 ignored")
        done = rig.run("test")
        assert done.returncode == 1 and "needs at least one test" in done.stdout

    def test_no_result_line_fails_the_step(self, rig: Rig) -> None:
        rig.say("test", out="running 0 tests")
        assert rig.run("test").returncode == 1

    def test_a_failed_test_fails_the_step(self, rig: Rig) -> None:
        rig.say(
            "test",
            out=self._out(
                "test result: FAILED. 1 passed; 1 failed; 0 ignored", "error: test failed"
            ),
            code=101,
        )
        done = rig.run("test")
        assert done.returncode == 1 and "FAIL" in done.stdout

    def test_a_failed_line_fails_the_step_even_when_cargo_exits_0(self, rig: Rig) -> None:
        rig.say(
            "test",
            out=self._out(
                "test result: ok. 4 passed; 0 failed; 0 ignored",
                "test result: FAILED. 0 passed; 1 failed; 0 ignored",
            ),
        )
        done = rig.run("test")
        assert done.returncode == 1 and "a test failed" in done.stdout

    def test_a_line_with_a_failed_count_fails_the_step_even_when_it_says_ok(self, rig: Rig) -> None:
        rig.say("test", out="test result: ok. 4 passed; 1 failed; 0 ignored")
        assert rig.run("test").returncode == 1

    def test_the_count_comes_from_the_whole_output_not_the_kept_tail(self, rig: Rig) -> None:
        many = "for i in $(seq 1 6000); do echo noise $i; done\n"
        rig.say("test", script=many + "echo 'test result: ok. 7 passed; 0 failed; 0 ignored'\n")
        done = rig.run("test")
        assert done.returncode == 0 and "tests passed: 7" in done.stdout

    def test_the_command_is_cargo_test_with_no_extra_flags(self, rig: Rig) -> None:
        rig.say("test", out="test result: ok. 1 passed; 0 failed; 0 ignored")
        rig.run("test")
        assert rig.calls()[0].split()[0] == "test"
        assert "--all-targets" not in rig.calls()[0]

    def test_the_time_limit_fails_the_step(self, rig: Rig) -> None:
        rig.say("test", script="sleep 30")
        done = rig.run("test", SESHAT_CHECK_TEST_SECONDS="1")
        assert done.returncode == 1 and "time limit" in done.stdout


class TestTheClippyStep:
    def test_warnings_are_errors_and_the_flag_comes_after_the_double_dash(self, rig: Rig) -> None:
        assert rig.run("clippy").returncode == 0
        words = rig.calls()[0].split()
        assert words[0] == "clippy" and "--all-targets" in words
        assert words[-3:] == ["--", "-D", "warnings"]

    def test_a_clippy_that_exits_101_fails(self, rig: Rig) -> None:
        rig.say("clippy", out="error: this could be rewritten", code=101)
        done = rig.run("clippy")
        assert done.returncode == 1 and "FAIL: cargo clippy exited with 101" in done.stdout


class TestTheRunStep:
    def test_a_repo_with_no_binary_passes_with_the_message(self, rig: Rig) -> None:
        rig.metadata([])
        done = rig.run("run")
        assert done.returncode == 0 and "no binary" in done.stdout

    def test_each_binary_is_run_with_help(self, rig: Rig) -> None:
        rig.metadata([("prog", "prog"), ("prog", "other")])
        for name in ("prog", "other"):
            rig.binary(name, f'echo "{name} got $*"')
        done = rig.run("run")
        assert done.returncode == 0
        assert "prog got --help" in done.stdout or "prog --help: exit 0" in done.stdout
        assert "prog --help: exit 0" in done.stdout and "other --help: exit 0" in done.stdout

    def test_a_binary_that_fails_help_fails_the_step(self, rig: Rig) -> None:
        rig.metadata([("prog", "prog")])
        rig.binary("prog", "echo 'usage: nothing'; exit 3")
        done = rig.run("run")
        assert done.returncode == 1 and "prog --help: exit 3" in done.stdout

    def test_a_binary_that_the_build_did_not_make_fails_the_step(self, rig: Rig) -> None:
        rig.metadata([("prog", "prog")])
        done = rig.run("run")
        assert done.returncode == 1 and "the build did not make" in done.stdout

    def test_a_binary_that_hangs_is_killed_at_its_time_limit(self, rig: Rig) -> None:
        rig.metadata([("prog", "prog")])
        rig.binary("prog", "sleep 30")
        started = time.monotonic()
        done = rig.run("run", SESHAT_CHECK_BIN_SECONDS="1")
        assert done.returncode == 1 and "time limit" in done.stdout
        assert time.monotonic() - started < 15

    def test_a_failed_cargo_metadata_fails_the_step(self, rig: Rig) -> None:
        rig.metadata([])
        (rig.stub_dir / "metadata.code").write_text("101")
        done = rig.run("run")
        assert done.returncode == 1 and "cargo metadata exited with 101" in done.stdout

    def test_output_that_is_not_json_fails_the_step(self, rig: Rig) -> None:
        (rig.stub_dir / "metadata.json").write_text("not json")
        done = rig.run("run")
        assert done.returncode == 1 and "no valid JSON" in done.stdout

    def test_metadata_is_asked_for_the_members_only_locked_and_offline(self, rig: Rig) -> None:
        rig.metadata([])
        rig.run("run")
        words = rig.calls()[0].split()
        assert words[:2] == ["metadata", "--no-deps"]
        assert "--locked" in words and "--offline" in words

    def test_a_lib_target_is_not_run(self, rig: Rig) -> None:
        rig.metadata([])
        done = rig.run("run")
        assert "lib" not in done.stdout.replace("cgroup", "")


def test_the_scripts_import_nothing_outside_the_standard_library() -> None:
    import ast

    stdlib = set(sys.stdlib_module_names)
    for script in (FETCH_RUST, RUST_CHECK):
        tree = ast.parse(script.read_text())
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module.split(".")[0]]
            for name in names:
                assert name in stdlib, f"{script.name} imports {name}"


@pytest.mark.parametrize("script", [FETCH_RUST, RUST_CHECK], ids=lambda p: p.name)
def test_the_scripts_use_the_syntax_of_the_python_of_the_image(script: Path) -> None:
    """The image runs Python 3.13. The formatter writes 3.14 syntax, which a 3.13 parser refuses.

    ``except A, B:`` with no ``as`` is valid in 3.14 only (PEP 758). A tuple in a name avoids it.
    """
    import ast
    import re

    source = script.read_text()
    ast.parse(source, feature_version=(3, 13))
    assert not re.search(r"^\s*except [^(\n:]*,[^\n:]*:\s*$", source, re.MULTILINE)
