# ruff: noqa: D101, D102, D103, D105, D107, F811
r"""The Go publish check with real Docker (ADR-0159 Amendment 2, B6; AC-21; FRE-1967).

Each check runs through the real pipeline method (``GitHubRepoPipeline._check_go``), the real fence and
the real :class:`DockerLauncher` with the ``go_check`` and ``go_fetch`` profiles. The repo comes from
memory (no GitHub, no database). The test makes its own copy of the fetch network: an internal network, and
a fetch proxy on it, so it never touches the production network. Every container, volume and network
carries a test scope, and the fixture removes them.

Images (build both with test tags, never the production tags)::

    docker build -t seshat-dev-go-check:fre1967-test --target go-check \\
        -f docker/dev-agent/Dockerfile.toolchains docker/dev-agent/
    docker build -t seshat-dev-fetch-proxy:fre1967-test --build-arg SQUID_CONF=squid-fetch.conf \\
        -f docker/dev-agent/Dockerfile.proxy docker/dev-agent/

The proxy image must hold the ``squid-fetch.conf`` of this change (it allows ``proxy.golang.org``). The
file ``go.sum`` of each program is made by a throwaway container on the test's own egress network (``go
mod tidy``), so the test needs ``proxy.golang.org`` and ``sum.golang.org``. It skips when Docker, an image
or the network is missing.

The run with one web dependency prints its real time and memory (``GOCHI-REPORT``) and writes them to the
file in ``SESHAT_LIVE_REPORT`` when that is set. Run the file with the pytest lock
(``flock /tmp/seshat-pytest.lock``), one at a time.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from personal_agent.dev_agent.container_spec import load_profiles
from personal_agent.dev_agent.launcher import (
    SCOPE_LABEL,
    BytesResult,
    CommandResult,
    DockerLauncher,
    run_bytes,
    run_command,
    toolchain_volume_names,
)
from personal_agent.dev_agent.repo_pipeline import GitHubRepoPipeline
from personal_agent.dev_agent.toolchain_check import GO_STEPS

from .test_fre1965_rust_check import (  # noqa: F401
    COMMIT,
    FakeMirror,
    RecordingFence,
    _job,
    _pipeline,
    stored,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

CHECK_IMAGE = os.environ.get("SESHAT_DEV_GOCHECK_TEST_IMAGE", "seshat-dev-go-check:fre1967-test")
PROXY_IMAGE = os.environ.get("SESHAT_DEV_GOPROXY_TEST_IMAGE", "seshat-dev-fetch-proxy:fre1967-test")
CHI = "github.com/go-chi/chi/v5 v5.2.1"

# ---- the programs ---------------------------------------------------------------------------------

GO_MOD = "module example.com/prog\n\ngo 1.22\n"
MAIN = """\
package main

import "fmt"

func double(n int) int {
	return n * 2
}

func main() {
	fmt.Println(double(21))
}
"""
MAIN_TEST = """\
package main

import "testing"

func TestDouble(t *testing.T) {
	if double(2) != 4 {
		t.Fatal("double(2) is not 4")
	}
}
"""

# What the sandbox must hold, asserted by the repo's own tests (they run inside the check container).
SANDBOX_TEST = """\
package main

import (
	"net"
	"os"
	"strings"
	"testing"
	"time"
)

func TestThereIsNoNetwork(t *testing.T) {
	if c, err := net.DialTimeout("tcp", "1.1.1.1:443", 3*time.Second); err == nil {
		c.Close()
		t.Fatal("a connection opened")
	}
}

func TestTheRepoIsReadOnly(t *testing.T) {
	if os.WriteFile("/repo/should-not-exist", []byte("x"), 0o644) == nil {
		t.Fatal("the repo is writable")
	}
}

func TestTheModuleCacheIsReadOnly(t *testing.T) {
	if os.WriteFile("/env/should-not-exist", []byte("x"), 0o644) == nil {
		t.Fatal("the module cache is writable")
	}
}

func TestTheRootFilesystemIsReadOnly(t *testing.T) {
	if os.WriteFile("/usr/should-not-exist", []byte("x"), 0o644) == nil {
		t.Fatal("the root filesystem is writable")
	}
}

func TestTheUserIsNotRoot(t *testing.T) {
	if os.Getuid() != 10001 {
		t.Fatalf("uid %d", os.Getuid())
	}
}

func TestTheBuildVolumeIsWritable(t *testing.T) {
	if err := os.WriteFile("/build/tmp/probe", []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestTheToolchainIsTheLocalOne(t *testing.T) {
	if !strings.HasPrefix(os.Getenv("GOTOOLCHAIN"), "local") {
		t.Fatal("GOTOOLCHAIN is not local")
	}
}
"""


def prog(**overrides: str) -> dict[str, str]:
    files = {"go.mod": GO_MOD, "main.go": MAIN, "main_test.go": MAIN_TEST}
    files.update(overrides)
    return files


CHI_MOD = f"module example.com/prog\n\ngo 1.22\n\nrequire {CHI}\n"
CHI_MAIN = """\
package main

import (
	"fmt"
	"net/http"

	"github.com/go-chi/chi/v5"
)

func router() http.Handler {
	r := chi.NewRouter()
	r.Get("/hello/{name}", func(w http.ResponseWriter, req *http.Request) {
		fmt.Fprintf(w, "hello %s", chi.URLParam(req, "name"))
	})
	return r
}

func main() {
	fmt.Println("serves /hello/{name}")
}
"""
CHI_TEST = """\
package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func get(path string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	router().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
	return rec
}

func TestGreets(t *testing.T) {
	if rec := get("/hello/a"); rec.Body.String() != "hello a" {
		t.Fatalf("got %q", rec.Body.String())
	}
}

func TestUnknownPathIs404(t *testing.T) {
	if rec := get("/nothing"); rec.Code != http.StatusNotFound {
		t.Fatalf("got %d", rec.Code)
	}
}

func TestTheNameIsTheLastSegment(t *testing.T) {
	if rec := get("/hello/b"); rec.Body.String() != "hello b" {
		t.Fatalf("got %q", rec.Body.String())
	}
}
"""

# A vet error that ``go test`` does not run (the vet subset of ``go test`` has no copylocks check).
COPYLOCKS_MAIN = """\
package main

import (
	"fmt"
	"sync"
)

func double(n int) int {
	return n * 2
}

func use(m sync.Mutex) {
	fmt.Println(&m)
}

func main() {
	var m sync.Mutex
	use(m)
}
"""

# A cgo file in the main package. With CGO_ENABLED=0 Go leaves the file out and the build finds no main.
CGO_MAIN = """\
package main

// int one(void) { return 1; }
import "C"

import "fmt"

func main() {
	fmt.Println(C.one())
}
"""
# A cgo file that the other code needs: the build fails on the missing symbol.
CGO_DEP = """\
package main

// int one(void) { return 1; }
import "C"

func One() int {
	return int(C.one())
}
"""
CGO_DEP_MAIN = """\
package main

import "fmt"

func main() {
	fmt.Println(One())
}
"""
# The code of a vendored copy that panics. The check reads the real module, so the copy changes nothing.
VENDOR_CHI_PANIC = """\
package chi

func init() {
	panic("the vendor folder was used")
}
"""


# ---- Docker helpers -------------------------------------------------------------------------------


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(["docker", *args], capture_output=True, timeout=300, check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)}: {result.stderr.decode()}")
    return result


def _has_image(tag: str) -> bool:
    return _docker("image", "inspect", tag, check=False).returncode == 0


@dataclass
class Recording:
    """Runs ``docker`` and records each call, and what the module cache held at the end."""

    calls: list[list[str]] = field(default_factory=list)
    env_listing: dict[UUID, str] = field(default_factory=dict)

    async def run(
        self, args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> CommandResult:
        self.calls.append(list(args))
        return await run_command(args, env=env)

    async def bytes(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        timeout: float = 60.0,
        max_stdout: int = 64 * 1024 * 1024,
    ) -> BytesResult:
        self.calls.append(list(args))
        return await run_bytes(args, env=env, stdin=stdin, timeout=timeout, max_stdout=max_stdout)

    def creates(self, name_part: str) -> list[list[str]]:
        return [c for c in self.calls if c[1] == "create" and name_part in " ".join(c)]


class Launcher(DockerLauncher):
    """The real launcher. Before it removes the volumes, it lists the module cache for markers."""

    recording: Recording

    async def remove_toolchain_check(self, job_id: UUID, kind: str) -> None:
        env = toolchain_volume_names(job_id)["/env"]
        listing = _docker(
            "run", "--rm", "--network", "none", "--entrypoint", "find",
            "-v", f"{env}:/env:ro", CHECK_IMAGE, "/env", "-maxdepth", "3", "-name", "*MARKER*",
            check=False,
        )  # fmt: skip
        self.recording.env_listing[job_id] = listing.stdout.decode()
        await super().remove_toolchain_check(job_id, kind)


@dataclass
class Live:
    scope: str
    fetch_net: str
    egress_net: str
    proxy: str

    def leftovers(self) -> list[str]:
        label = f"label={SCOPE_LABEL}={self.scope}"
        containers = _docker("ps", "-aq", "--filter", label).stdout.decode().split()
        volumes = _docker("volume", "ls", "-q", "--filter", label).stdout.decode().split()
        return containers + volumes

    def proxy_connects(self) -> list[str]:
        """The CONNECT lines of the access log of the test proxy: one per tunnel that a fetch opened."""
        logs = _docker("logs", self.proxy, check=False)
        text = logs.stdout.decode() + logs.stderr.decode()
        return [line for line in text.splitlines() if "CONNECT" in line]


def _wait_for_proxy(fetch_net: str) -> None:
    probe = "import socket;s=socket.create_connection(('dev-fetch-proxy',3128),timeout=2);s.close()"
    for _ in range(20):
        done = _docker(
            "run", "--rm", "--network", fetch_net, "--entrypoint", "python3", CHECK_IMAGE,
            "-c", probe, check=False,
        )  # fmt: skip
        if done.returncode == 0:
            return
        time.sleep(1)
    raise AssertionError("the test fetch proxy did not start")


@pytest.fixture(scope="module")
def live() -> Iterator[Live]:
    if shutil.which("docker") is None:
        pytest.skip("no docker")
    for tag in (CHECK_IMAGE, PROXY_IMAGE):
        if not _has_image(tag):
            pytest.skip(f"no image {tag}: see the module docstring")
    tag = uuid4().hex[:8]
    scope = f"fre1967-test-{tag}"
    fetch_net, egress_net = f"fre1967-fetch-{tag}", f"fre1967-egress-{tag}"
    label = f"{SCOPE_LABEL}={scope}"
    proxy = f"fre1967-proxy-{tag}"
    try:
        _docker("network", "create", "--internal", "--label", label, fetch_net)
        _docker("network", "create", "--label", label, egress_net)
        _docker(
            "run", "-d", "--name", proxy, "--network", fetch_net,
            "--network-alias", "dev-fetch-proxy", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--tmpfs", "/tmp:rw,size=16m",
            PROXY_IMAGE,
        )  # fmt: skip
        _docker("network", "connect", egress_net, proxy)
        _wait_for_proxy(fetch_net)
        yield Live(scope, fetch_net, egress_net, proxy)
    finally:
        _docker("rm", "-f", proxy, check=False)
        state = Live(scope, fetch_net, egress_net, proxy)
        for name in state.leftovers():
            _docker("rm", "-f", name, check=False)
            _docker("volume", "rm", "-f", name, check=False)
        _docker("network", "rm", fetch_net, egress_net, check=False)


@pytest.fixture
def recording() -> Recording:
    return Recording()


@pytest.fixture
def checker(live: Live, recording: Recording) -> Launcher:
    profiles = load_profiles()
    launcher = Launcher(
        profiles.agent,
        network_name="none",
        toolkit_volume="unused",
        toolkit_assets=[],
        scope=live.scope,
        go_check_profile=profiles.go_check.model_copy(update={"image": CHECK_IMAGE}),
        go_fetch_profile=profiles.go_fetch.model_copy(update={"image": CHECK_IMAGE}),
        fetch_network_name=live.fetch_net,
        runner=recording.run,
        bytes_runner=recording.bytes,
    )
    launcher.recording = recording
    return launcher


def _write(root: Path, files: Mapping[str, str]) -> None:
    for rel, body in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)
    for folder in [root, *root.rglob("*")]:
        folder.chmod(0o777 if folder.is_dir() else 0o666)


def _go_sum(live: Live, files: Mapping[str, str]) -> str:
    """Make a ``go.sum`` with ``go mod tidy`` in a throwaway container on the egress network."""
    with tempfile.TemporaryDirectory(prefix="fre1967-sum-") as tmp:
        root = Path(tmp)
        _write(root, files)
        done = _docker(
            "run", "--rm", "--network", live.egress_net, "--user", "10001:10001",
            "--read-only", "--tmpfs", "/tmp:rw,exec,size=512m,mode=1777,uid=10001,gid=10001",
            "-e", "HOME=/tmp", "-e", "GOPATH=/tmp/go", "-e", "GOCACHE=/tmp/gocache",
            "-e", "GOTOOLCHAIN=local", "-e", "GOFLAGS=-mod=mod", "-e", "CGO_ENABLED=0",
            "-v", f"{root}:/work", "-w", "/work",
            CHECK_IMAGE, "go", "mod", "tidy",
            check=False,
        )  # fmt: skip
        if done.returncode != 0:
            pytest.skip(f"go mod tidy failed (no proxy.golang.org?): {done.stderr.decode()[-300:]}")
        return (root / "go.sum").read_text()


_SUMS: dict[str, str] = {}


def chi_files(live: Live) -> dict[str, str]:
    files = {"go.mod": CHI_MOD, "main.go": CHI_MAIN, "main_test.go": CHI_TEST}
    if "chi" not in _SUMS:
        _SUMS["chi"] = _go_sum(live, files)
    return {**files, "go.sum": _SUMS["chi"]}


@dataclass
class Outcome:
    passed: bool
    steps: dict[str, dict[str, object]]
    seconds: float
    fence: RecordingFence

    def messages(self, step: str) -> str:
        return "\n".join(self.steps[step]["messages"])  # type: ignore[arg-type]

    def failed(self) -> list[str]:
        return [n for n in GO_STEPS if not self.steps[n]["passed"]]


async def _check(
    live: Live,
    checker: Launcher,
    stored: list[dict[str, object]],
    files: Mapping[str, str],
) -> Outcome:
    mirror = FakeMirror({name: body.encode() for name, body in files.items()})
    pipeline: GitHubRepoPipeline = _pipeline(checker, mirror)
    fence = RecordingFence()
    started = time.monotonic()
    passed = await pipeline._toolchain_check("go")(_job("go"), COMMIT, fence)
    seconds = time.monotonic() - started
    assert live.leftovers() == [], "the check leaves no container or volume"
    body = stored[-1]
    assert body["passed"] is passed
    assert body["kind"] == "go"
    steps = {s["name"]: s for s in body["steps"]}  # type: ignore[attr-defined]
    return Outcome(passed, steps, seconds, fence)


def _resources(text: str) -> dict[str, float]:
    match = re.search(
        r"resources: ([\d.]+) s, cgroup peak memory (\d+) B, largest process (\d+) B, /build (\d+) B",
        text,
    )
    assert match, text
    return {
        "seconds": float(match.group(1)),
        "peak_memory_bytes": float(match.group(2)),
        "largest_process_bytes": float(match.group(3)),
        "build_bytes": float(match.group(4)),
    }


def _tests_passed(text: str) -> int:
    match = re.search(r"tests passed: (\d+), failed: (\d+)", text)
    assert match, text
    return int(match.group(1))


# ---- AC-21: the seeded repos ----------------------------------------------------------------------


class TestSeededRepos:
    """Each broken repo ends ``failed_check`` at the step that B6 names, and no later step runs."""

    async def test_a_repo_with_no_test_fails_the_test_step(self, live, checker, stored) -> None:  # type: ignore[no-untyped-def]
        out = await _check(live, checker, stored, prog(**{"main_test.go": "package main\n"}))
        assert out.failed() == ["test"]
        assert "at least one test" in out.messages("test")

    async def test_a_failing_test_fails_the_test_step(self, live, checker, stored) -> None:  # type: ignore[no-untyped-def]
        files = prog(**{"main_test.go": MAIN_TEST.replace("!= 4", "!= 5")})
        out = await _check(live, checker, stored, files)
        assert out.failed() == ["test"]
        assert "TestDouble" in out.messages("test")

    async def test_a_compile_error_fails_the_build_step_and_runs_nothing_after_it(
        self, live, checker, stored
    ) -> None:  # type: ignore[no-untyped-def]
        files = prog(**{"main.go": 'package main\n\nfunc main() { var x int = "a" }\n'})
        out = await _check(live, checker, stored, files)
        assert out.failed() == ["build", "vet", "run", "test"]
        assert "cannot use" in out.messages("build")
        assert out.messages("test") == "not run: the build step failed"

    async def test_a_vet_error_fails_the_vet_step_only(self, live, checker, stored) -> None:  # type: ignore[no-untyped-def]
        out = await _check(live, checker, stored, prog(**{"main.go": COPYLOCKS_MAIN}))
        assert out.failed() == ["vet"]
        assert "copies lock" in out.messages("vet") or "passes lock" in out.messages("vet")

    async def test_a_binary_that_fails_help_fails_the_run_step(self, live, checker, stored) -> None:  # type: ignore[no-untyped-def]
        main = MAIN.replace("fmt.Println(double(21))", "fmt.Println(double(21))\n\tos.Exit(3)")
        main = main.replace('import "fmt"', 'import (\n\t"fmt"\n\t"os"\n)')
        out = await _check(live, checker, stored, prog(**{"main.go": main}))
        assert out.failed() == ["run"]
        assert "exit 3" in out.messages("run")

    async def test_a_missing_go_sum_line_fails_the_fetch(self, live, checker, stored) -> None:  # type: ignore[no-untyped-def]
        files = {**chi_files(live), "go.sum": ""}
        out = await _check(live, checker, stored, files)
        assert out.failed() == list(GO_STEPS)
        assert "go.sum" in out.messages("fetch") or "missing" in out.messages("fetch")
        assert out.messages("build") == "not run: the fetch step failed"

    async def test_a_wrong_hash_in_go_sum_fails_the_fetch(self, live, checker, stored) -> None:  # type: ignore[no-untyped-def]
        sums = re.sub(r"h1:[A-Za-z0-9+/=]+", "h1:" + "A" * 43 + "=", chi_files(live)["go.sum"])
        out = await _check(live, checker, stored, {**chi_files(live), "go.sum": sums})
        assert out.failed() == list(GO_STEPS)
        assert "SECURITY ERROR" in out.messages("fetch") or "mismatch" in out.messages("fetch")

    async def test_a_go_version_the_image_does_not_have_fails_at_once_with_no_download(
        self, live, checker, stored
    ) -> None:  # type: ignore[no-untyped-def]
        before = len(live.proxy_connects())
        mod = "module example.com/prog\n\ngo 1.99\n\ntoolchain go1.99.0\n"
        out = await _check(live, checker, stored, prog(**{"go.mod": mod}))
        assert out.failed() == list(GO_STEPS)
        assert "GOTOOLCHAIN=local" in out.messages("fetch")
        assert len(live.proxy_connects()) == before, "no connection to any host"

    async def test_a_toolchain_line_alone_downloads_nothing_and_the_repo_passes(
        self, live, checker, stored
    ) -> None:  # type: ignore[no-untyped-def]
        """B11: ``GOTOOLCHAIN=local`` ignores the line. A download would open a tunnel in the proxy."""
        before = len(live.proxy_connects())
        mod = "module example.com/prog\n\ngo 1.22\n\ntoolchain go1.99.0\n"
        out = await _check(live, checker, stored, prog(**{"go.mod": mod}))
        assert out.passed, [(n, out.messages(n)) for n in out.failed()]
        assert len(live.proxy_connects()) == before, "no toolchain came through the allowed host"

    async def test_a_main_file_that_imports_c_fails_because_cgo_is_off(
        self, live, checker, stored
    ) -> None:  # type: ignore[no-untyped-def]
        out = await _check(live, checker, stored, prog(**{"main.go": CGO_MAIN}))
        assert out.failed()[0] == "build"
        assert out.passed is False

    async def test_a_cgo_file_that_the_other_code_needs_fails_the_build(
        self, live, checker, stored
    ) -> None:  # type: ignore[no-untyped-def]
        files = prog(**{"main.go": CGO_DEP_MAIN, "one.go": CGO_DEP})
        out = await _check(live, checker, stored, files)
        assert out.failed()[0] == "build"
        assert "undefined: One" in out.messages("build")

    async def test_a_remote_replace_to_a_host_off_the_list_fails_the_fetch(
        self, live, checker, stored
    ) -> None:  # type: ignore[no-untyped-def]
        mod = (
            f"module example.com/prog\n\ngo 1.22\n\nrequire {CHI}\n\n"
            "replace github.com/go-chi/chi/v5 => example.invalid/evil/chi/v5 v5.2.1\n"
        )
        files = {**chi_files(live), "go.mod": mod}
        out = await _check(live, checker, stored, files)
        assert out.failed() == list(GO_STEPS)

    async def test_a_vendor_folder_with_changed_code_is_ignored(
        self, live, checker, stored
    ) -> None:  # type: ignore[no-untyped-def]
        """The check reads the module cache of the fetch step (``-mod=readonly``), never ``vendor/``."""
        files = {
            **chi_files(live),
            "vendor/github.com/go-chi/chi/v5/panic.go": VENDOR_CHI_PANIC,
            "vendor/modules.txt": f"# {CHI.replace(' ', ' ')}\n## explicit; go 1.20\n"
            "github.com/go-chi/chi/v5\n",
        }
        out = await _check(live, checker, stored, files)
        assert out.passed, [(n, out.messages(n)) for n in out.failed()]
        assert "the vendor folder was used" not in out.messages("test")


class TestTheRepoCodeNeverRunsInTheFetch:
    """B6.1, AC-21: the fetch container holds only ``go.mod`` and ``go.sum``: no repo code runs there."""

    async def test_a_test_and_a_generator_of_the_repo_leave_no_marker_in_the_module_cache(
        self, live, checker, stored, recording
    ) -> None:  # type: ignore[no-untyped-def]
        marker = (
            'package main\n\nimport "os"\n\n'
            'func init() {\n\t_ = os.WriteFile("/env/MARKER", []byte("ran"), 0o644)\n}\n'
        )
        out = await _check(live, checker, stored, prog(**{"marker.go": marker}))
        assert out.steps["fetch"]["passed"] is True
        (listing,) = recording.env_listing.values()
        assert listing.strip() == "", listing
        (fetch_create,) = recording.creates("tcfetch")
        mounts = [a for a in fetch_create if ":/" in a and a.startswith("seshat-dev-tc")]
        assert sorted(m.split(":", 1)[1] for m in mounts) == ["/env", "/input:ro"]


class TestGoodRepos:
    async def test_a_program_with_chi_passes_twice_with_the_same_result_and_the_numbers_are_recorded(
        self, live, checker, stored
    ) -> None:  # type: ignore[no-untyped-def]
        files = chi_files(live)
        before = live.proxy_connects()
        first = await _check(live, checker, stored, files)
        # The control of the no-download tests: the same log counts a real fetch. A log that the test
        # cannot read would show no change in those tests for the wrong reason.
        opened = live.proxy_connects()[len(before) :]
        assert opened, "the access log of the test proxy shows no tunnel of a real fetch"
        targets = {line.split()[6] for line in opened if len(line.split()) > 6}
        assert targets == {"proxy.golang.org:443"}, opened
        second = await _check(live, checker, stored, files)
        assert first.passed and second.passed, [first.failed(), second.failed()]
        assert [(n, s["passed"]) for n, s in first.steps.items()] == [
            (n, s["passed"]) for n, s in second.steps.items()
        ]
        assert _tests_passed(first.messages("test")) == _tests_passed(second.messages("test")) == 3
        assert "cached" not in first.messages("test").lower().replace("results were cached", "")
        report: dict[str, object] = {
            "total_seconds": [round(first.seconds, 1), round(second.seconds, 1)]
        }
        for out, label in ((first, "first"), (second, "second")):
            fetch = re.search(
                r"fetched .*?, (\d+) B in (\d+) files, ([\d.]+) s", out.messages("fetch")
            )
            assert fetch, out.messages("fetch")
            run: dict[str, object] = {
                "fetch": {
                    "bytes": int(fetch.group(1)),
                    "files": int(fetch.group(2)),
                    "seconds": float(fetch.group(3)),
                    "peak_memory": re.search(  # type: ignore[union-attr]
                        r"cgroup peak memory (\d+) B", out.messages("fetch")
                    ).group(1),
                }
            }
            for name in ("build", "vet", "run", "test"):
                run[name] = _resources(out.messages(name))
            report[label] = run
        print("\nGOCHI-REPORT " + json.dumps(report, sort_keys=True))
        path = os.environ.get("SESHAT_LIVE_REPORT")
        if path:
            Path(path).write_text(json.dumps(report, indent=2, sort_keys=True))
        profile = load_profiles().go_check
        for name in ("build", "vet", "run", "test"):
            assert report["first"][name]["peak_memory_bytes"] < profile.memory_mb * 1024 * 1024  # type: ignore[index]
        assert (
            report["first"]["test"]["build_bytes"] < profile.volume_caps_mb["/build"] * 1024 * 1024
        )  # type: ignore[index]

    async def test_the_sandbox_facts_hold_inside_the_check(self, live, checker, stored) -> None:  # type: ignore[no-untyped-def]
        """The repo's own tests assert: no network, read-only repo and module cache, not root."""
        out = await _check(live, checker, stored, prog(**{"sandbox_test.go": SANDBOX_TEST}))
        assert out.passed, [(n, out.messages(n)) for n in out.failed()]
        assert _tests_passed(out.messages("test")) == 8  # seven sandbox tests and one unit test

    async def test_one_container_per_step_with_no_network_and_read_only_mounts(
        self, live, checker, stored, recording
    ) -> None:  # type: ignore[no-untyped-def]
        out = await _check(live, checker, stored, prog())
        assert out.passed
        step_creates = recording.creates("tccheck")
        assert len(step_creates) == 4
        for create in step_creates:
            assert create[create.index("--network") + 1] == "none"
            assert any(a.endswith(":/env:ro") for a in create)
            assert any(a.endswith(":/repo:ro") for a in create)
        (fetch_create,) = recording.creates("tcfetch")
        assert fetch_create[fetch_create.index("--network") + 1] == live.fetch_net

    async def test_the_stored_result_has_five_steps_and_the_image_digest(
        self, live, checker, stored
    ) -> None:  # type: ignore[no-untyped-def]
        await _check(live, checker, stored, prog())
        body = stored[-1]
        assert [s["name"] for s in body["steps"]] == list(GO_STEPS)  # type: ignore[attr-defined]
        assert str(body["image_digest"]).startswith("sha256:")
