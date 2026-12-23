# ruff: noqa: D101, D102, D103, D107
"""The Go sandbox: profiles, images, hosts and sizes (ADR-0159 Amendment 2, B2-B4, B6, B7; FRE-1967).

No Go job can start yet (stage 6). These tests pin what stage 5 adds: three container profiles, the Go
targets of the Dockerfile, the pins, the size rule of the built images (AC-18), and the probe and report
sets of the two Go hosts (AC-19). The live parts run in ``make dev-agent-verify``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from personal_agent.dev_agent.container_spec import (
    ContainerProfile,
    ContainerProfiles,
    build_create_args,
    load_profiles,
)
from personal_agent.dev_agent.verification import (
    ADDRESS_STAGE_LABELS,
    FETCH_ADDRESS_STAGE_LABELS,
    FETCH_REQUIRED_ALLOWED_LABELS,
    FETCH_REQUIRED_DENIED_LABELS,
    GO_IMAGE_SIZE_LIMITS_BYTES,
    IMAGE_SIZE_LIMITS_BYTES,
    REQUIRED_ALLOWED_LABELS,
    REQUIRED_DENIED_LABELS,
    cgroup_violations,
    image_size_violations,
)

_ROOT = Path(__file__).resolve().parents[3]
_DOCKER = _ROOT / "docker" / "dev-agent"
_TOOLCHAINS = _DOCKER / "Dockerfile.toolchains"
_MB = 1000 * 1000
_PINNED_DIGEST = "sha256:9e90ede802d84ae4c908cea5ebd9751386bd5c925d94e51c45b38844341e4e50"

GO_PROFILES = ("go_agent", "go_check", "go_fetch")


@pytest.fixture(scope="module")
def profiles() -> ContainerProfiles:
    return load_profiles()


def _flag(args: list[str], flag: str) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


def _volumes(p: ContainerProfile) -> dict[str, str]:
    return {m.target: f"vol{i}" for i, m in enumerate(p.mounts)}


class TestTheThreeProfiles:
    def test_the_go_agent_has_the_limits_of_b3(self, profiles: ContainerProfiles) -> None:
        p = profiles.go_agent
        assert (p.memory_mb, p.cpus, p.pids_limit, p.wall_clock_seconds) == (3072, 2.0, 512, 3600)
        assert p.network == "dev-agent"
        assert p.image == "seshat-dev-go-agent:0.1"
        assert dict(p.volume_caps_mb) == {"/build": 2 * 1024}

    def test_the_go_check_has_the_limits_of_b3_and_no_network(
        self, profiles: ContainerProfiles
    ) -> None:
        p = profiles.go_check
        assert (p.memory_mb, p.cpus, p.pids_limit) == (2048, 2.0, 512)
        assert p.network == "none"
        assert p.image == "seshat-dev-go-check:0.1"
        assert p.wall_clock_seconds == 280
        assert dict(p.volume_caps_mb) == {"/build": 1024}

    def test_the_go_fetch_runs_the_check_image_on_the_fetch_network(
        self, profiles: ContainerProfiles
    ) -> None:
        p = profiles.go_fetch
        assert (p.memory_mb, p.cpus, p.pids_limit, p.wall_clock_seconds) == (2048, 1.0, 256, 200)
        assert p.network == "dev-fetch"
        assert p.image == profiles.go_check.image
        # The fetch script holds its own limit on /env (1 GiB, 100,000 files), as fetch-env.py does.
        assert dict(p.volume_caps_mb) == {}

    @pytest.mark.parametrize("name", GO_PROFILES)
    def test_each_keeps_the_flags_of_d33_and_adds_the_two_new_ones(
        self, profiles: ContainerProfiles, name: str
    ) -> None:
        p: ContainerProfile = getattr(profiles, name)
        assert p.name == name
        assert p.user == "10001:10001"
        assert p.read_only_root and p.no_new_privileges
        assert p.cap_drop == ("ALL",)
        assert (p.cpu_shares, p.oom_score_adj) == (128, 1000)
        args = build_create_args(p, name="x", network_name="net", labels={}, volumes=_volumes(p))
        assert _flag(args, "--cpu-shares") == ["128"]
        assert _flag(args, "--oom-score-adj") == ["1000"]
        assert _flag(args, "--memory-swap") == _flag(args, "--memory")

    @pytest.mark.parametrize("name", GO_PROFILES)
    def test_tmp_is_a_noexec_tmpfs_and_nothing_runs_from_memory(
        self, profiles: ContainerProfiles, name: str
    ) -> None:
        p: ContainerProfile = getattr(profiles, name)
        tmp = [t for t in p.tmpfs if t.path == "/tmp"]
        assert len(tmp) == 1 and tmp[0].exec is False

    def test_the_build_output_is_on_a_disk_volume_and_never_a_tmpfs(
        self, profiles: ContainerProfiles
    ) -> None:
        for p in (profiles.go_agent, profiles.go_check):
            assert "/build" in {m.target for m in p.mounts}
            assert "/build" not in {t.path for t in p.tmpfs}

    def test_the_agent_build_volume_is_writable_and_not_in_the_workspace(
        self, profiles: ContainerProfiles
    ) -> None:
        mounts = {m.target: m.read_only for m in profiles.go_agent.mounts}
        assert mounts == {"/workspace": False, "/build": False}

    def test_the_check_reads_the_module_cache_and_the_repo_and_writes_only_the_build(
        self, profiles: ContainerProfiles
    ) -> None:
        mounts = {m.target: m.read_only for m in profiles.go_check.mounts}
        assert mounts == {"/env": True, "/repo": True, "/build": False}

    def test_the_fetch_gets_only_go_mod_and_go_sum_and_writes_only_the_module_cache(
        self, profiles: ContainerProfiles
    ) -> None:
        mounts = {m.target: m.read_only for m in profiles.go_fetch.mounts}
        assert mounts == {"/input": True, "/env": False}

    def test_only_the_agent_gets_the_job_credentials(self, profiles: ContainerProfiles) -> None:
        assert profiles.go_agent.env_from_launcher == (
            "SESHAT_JOB_TOKEN",
            "OPENCODE_SERVER_PASSWORD",
        )
        assert profiles.go_check.env_from_launcher == ()
        assert profiles.go_fetch.env_from_launcher == ()


_BASE = {"PATH", "HOME", "LANG", "LC_ALL", "TZ"}


class TestTheEnvironmentOfB34:
    def test_the_agent_environment_is_b34(self, profiles: ContainerProfiles) -> None:
        env = dict(profiles.go_agent.env_fixed)
        assert env["GOPATH"] == "/build/go"
        assert env["GOMODCACHE"] == "/build/go/mod"
        assert env["GOCACHE"] == "/build/go/cache"
        assert env["GOTMPDIR"] == "/build/tmp"
        assert env["GOTOOLCHAIN"] == "local"
        assert env["GOPROXY"] == "https://proxy.golang.org"
        assert env["GOVCS"] == "*:off"
        assert env["GOWORK"] == "off"
        assert env["CGO_ENABLED"] == "0"
        assert env["GOMAXPROCS"] == "2"
        assert env["HTTPS_PROXY"] == "http://dev-agent-proxy:3128"
        assert env["OPENCODE_CONFIG"] == "/etc/opencode/opencode.json"
        assert set(env) == _BASE | {
            "OPENCODE_CONFIG", "HTTPS_PROXY", "GOPATH", "GOMODCACHE", "GOCACHE", "GOTMPDIR",
            "GOTOOLCHAIN", "GOPROXY", "GOVCS", "GOWORK", "CGO_ENABLED", "GOMAXPROCS",
        }  # fmt: skip

    def test_the_agent_leaves_goflags_unset_so_that_go_get_can_write_go_mod(
        self, profiles: ContainerProfiles
    ) -> None:
        assert "GOFLAGS" not in profiles.go_agent.env_fixed

    def test_the_check_environment_is_b34_and_offline(self, profiles: ContainerProfiles) -> None:
        env = dict(profiles.go_check.env_fixed)
        assert env["GOMODCACHE"] == "/env/gomod"
        assert env["GOCACHE"] == "/build/gocache"
        assert env["GOTMPDIR"] == "/build/tmp"
        assert env["GOPROXY"] == "off"
        assert env["GOFLAGS"] == "-mod=readonly"
        assert env["GOTOOLCHAIN"] == "local"
        assert env["GOWORK"] == "off"
        assert env["CGO_ENABLED"] == "0"
        assert env["GOMAXPROCS"] == "2"
        assert "HTTPS_PROXY" not in env
        assert set(env) == _BASE | {
            "GOMODCACHE", "GOCACHE", "GOTMPDIR", "GOTOOLCHAIN", "GOPROXY", "GOFLAGS", "GOWORK",
            "CGO_ENABLED", "GOMAXPROCS",
        }  # fmt: skip

    def test_the_fetch_environment_is_b34(self, profiles: ContainerProfiles) -> None:
        env = dict(profiles.go_fetch.env_fixed)
        assert env["GOMODCACHE"] == "/env/gomod"
        assert env["GOCACHE"] == "/tmp/gocache"
        assert env["GOTOOLCHAIN"] == "local"
        assert env["GOPROXY"] == "https://proxy.golang.org"
        assert env["GOVCS"] == "*:off"
        assert env["GOFLAGS"] == "-mod=readonly"
        assert env["GOWORK"] == "off"
        assert env["HTTPS_PROXY"] == "http://dev-fetch-proxy:3128"
        assert set(env) == _BASE | {
            "GOMODCACHE", "GOCACHE", "GOTOOLCHAIN", "GOPROXY", "GOVCS", "GOFLAGS", "GOWORK",
            "HTTPS_PROXY",
        }  # fmt: skip

    @pytest.mark.parametrize("name", GO_PROFILES)
    def test_no_toolchain_comes_from_a_host_in_any_go_profile(
        self, profiles: ContainerProfiles, name: str
    ) -> None:
        """B4.3: ``GOTOOLCHAIN=local`` is in every Go profile. The default ``auto`` would fetch it."""
        p: ContainerProfile = getattr(profiles, name)
        assert p.env_fixed["GOTOOLCHAIN"] == "local"

    @pytest.mark.parametrize("name", GO_PROFILES)
    def test_cgo_is_off_wherever_go_builds_and_no_proxy_has_a_direct_fallback(
        self, profiles: ContainerProfiles, name: str
    ) -> None:
        p: ContainerProfile = getattr(profiles, name)
        env = dict(p.env_fixed)
        if name != "go_fetch":
            assert env["CGO_ENABLED"] == "0"
        assert "direct" not in env.get("GOPROXY", "")


class TestTheCapsOfTheOlderProfilesAreUnchanged:
    def test_the_older_profiles_have_no_cap_flags_and_no_volume_cap(
        self, profiles: ContainerProfiles
    ) -> None:
        for p in (profiles.agent, profiles.check, profiles.python_check, profiles.handoff):
            assert p.cpu_shares is None and p.oom_score_adj is None
            assert dict(p.volume_caps_mb) == {}


class TestTheDockerfile:
    @pytest.fixture
    def text(self) -> str:
        return _TOOLCHAINS.read_text(encoding="utf-8")

    @pytest.fixture
    def code(self, text: str) -> str:
        return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))

    def test_it_has_a_go_check_and_a_go_agent_target(self, text: str) -> None:
        targets = re.findall(r"^FROM .+ AS (\S+)$", text, re.M)
        assert "go-check" in targets and "go-agent" in targets

    def test_go_comes_from_the_official_image_by_tag_and_digest_and_only_usr_local_go_is_copied(
        self, text: str
    ) -> None:
        match = re.search(r"^FROM (golang:\S+) AS go-dist$", text, re.M)
        assert match is not None
        assert match.group(1) == f"golang:1.27.5-trixie@{_PINNED_DIGEST}"
        assert "COPY --from=go-dist /usr/local/go /usr/local/go" in text

    def test_the_go_version_is_one_arg_and_the_build_checks_that_go_prints_it(
        self, text: str
    ) -> None:
        assert re.findall(r"^ARG GO_VERSION=(\S+)$", text, re.M) == ["1.27.5"]
        assert 'grep -q "go version go${GO_VERSION} linux/amd64"' in text

    def test_the_two_go_pins_agree(self, text: str) -> None:
        arg = re.search(r"^ARG GO_VERSION=(\S+)$", text, re.M)
        image = re.search(r"^FROM golang:(\d+\.\d+\.\d+)-trixie@", text, re.M)
        assert arg is not None and image is not None
        assert arg.group(1) == image.group(1)

    def test_the_go_images_hold_no_c_compiler_no_rust_no_node_no_browser_and_no_downloader(
        self, code: str
    ) -> None:
        go_images = code.split("AS go-check", 1)[1].lower()
        for word in (
            "gcc", "libc6-dev", "g++", "cmake", "pkg-config", "rustup", "cargo", "nodejs", "npm",
            "playwright", "chromium", "curl", "wget",
        ):  # fmt: skip
            assert word not in go_images, word

    def test_the_check_target_holds_the_packages_of_b21_and_the_agent_adds_git(
        self, code: str
    ) -> None:
        check = code.split(" AS go-check", 1)[1].split(" AS go-agent", 1)[0]
        for package in ("ca-certificates", "python3"):
            assert re.search(rf"\b{package}\b", check)
        assert "python3-minimal" not in check
        assert " git" not in check
        agent = code.split(" AS go-agent", 1)[1]
        assert re.search(r"apt-get install[^\n]*\bgit\b", agent.replace("\\\n", " "))

    def test_the_agent_target_extends_the_check_target_so_that_its_layers_are_shared(
        self, text: str
    ) -> None:
        assert re.search(r"^FROM go-check AS go-agent$", text, re.M)

    def test_go_and_gofmt_are_linked_into_the_path_that_every_profile_shares(
        self, text: str
    ) -> None:
        assert "ln -s /usr/local/go/bin/go /usr/local/bin/go" in text
        assert "ln -s /usr/local/go/bin/gofmt /usr/local/bin/gofmt" in text
        for name in GO_PROFILES:
            path = dict(getattr(load_profiles(), name).env_fixed)["PATH"].split(":")
            assert "/usr/local/bin" in path

    def test_the_two_scripts_of_the_check_and_the_probe_are_in_the_check_image(
        self, text: str
    ) -> None:
        go_part = text.split("AS go-check", 1)[1]
        assert "COPY probe.py /opt/probe/probe.py" in go_part
        assert "COPY fetch-go.py /opt/fetch/fetch-go.py" in go_part
        assert "COPY go-check.py /opt/check/go-check.py" in go_part
        assert (_DOCKER / "fetch-go.py").is_file() and (_DOCKER / "go-check.py").is_file()

    def test_the_agent_copies_the_pinned_opencode_binary_and_the_config_from_the_agent_image(
        self, text: str
    ) -> None:
        go_agent = text.split("AS go-agent", 1)[1]
        assert "COPY --from=agent" in go_agent
        assert "/etc/opencode/opencode.json" in go_agent

    def test_the_images_run_as_the_job_user_with_the_mount_points_owned_by_it(
        self, text: str
    ) -> None:
        go_part = text.split("AS go-check", 1)[1]
        assert "USER 10001:10001" in go_part
        assert "/build/tmp" in go_part  # GOTMPDIR of every profile
        for mount_point in ("/workspace", "/build", "/env", "/repo", "/input"):
            assert mount_point in go_part

    def test_the_dockerfile_sets_no_environment_that_the_profiles_do_not_declare(
        self, text: str
    ) -> None:
        assert not re.search(r"^ENV ", text, re.M)


class TestTheMakeTarget:
    def test_dev_agent_build_builds_the_two_go_images_from_the_toolchains_file(self) -> None:
        make = (_ROOT / "Makefile").read_text(encoding="utf-8")
        block = make.split("dev-agent-build:", 1)[1].split("\n\n", 1)[0]
        assert "seshat-dev-go-check:0.1" in block
        assert "seshat-dev-go-agent:0.1" in block
        assert "--target go-check" in block and "--target go-agent" in block
        assert block.count("--build-context agent=docker-image://seshat-dev-agent:0.1") == 2

    def test_the_images_of_the_profiles_are_the_images_that_the_target_builds(
        self, profiles: ContainerProfiles
    ) -> None:
        make = (_ROOT / "Makefile").read_text(encoding="utf-8")
        block = make.split("dev-agent-build:", 1)[1].split("\n\n", 1)[0]
        for p in (profiles.go_agent, profiles.go_check, profiles.go_fetch):
            assert f"-t {p.image} " in block


class TestTheInventory:
    @pytest.fixture
    def entries(self) -> dict[str, dict[str, object]]:
        data = yaml.safe_load(
            (_ROOT / "config" / "third_party_inventory.yaml").read_text(encoding="utf-8")
        )
        return {e["id"]: e for e in data["components"]}

    def test_the_go_image_has_an_entry_that_follows_the_pin(
        self, entries: dict[str, dict[str, object]]
    ) -> None:
        entry = entries["go-toolchain-image"]
        assert entry["kind"] == "image"
        assert entry["reference"] == f"golang:1.27.5-trixie@{_PINNED_DIGEST}"
        assert entry["upstream"] == {"github": "golang/go", "source": "tags", "track": "go1.27."}
        assert entry["pinned_in"] == ["docker/dev-agent/Dockerfile.toolchains"]

    def test_the_go_version_has_an_entry_that_follows_the_pin(
        self, entries: dict[str, dict[str, object]]
    ) -> None:
        entry = entries["go-version"]
        assert entry["kind"] == "dockerfile_arg"
        assert entry["reference"] == "GO_VERSION=1.27.5"
        assert entry["upstream"] == {"github": "golang/go", "source": "tags", "track": "go1.27."}
        assert entry["pinned_in"] == ["docker/dev-agent/Dockerfile.toolchains"]


class TestTheSizeRuleOfAc18:
    def test_sizes_inside_the_limits_are_clean(self) -> None:
        sizes = {"go_check": 435 * _MB, "go_agent": 821 * _MB}
        assert image_size_violations(sizes, GO_IMAGE_SIZE_LIMITS_BYTES) == []

    def test_a_check_image_over_0_5_gb_is_reported(self) -> None:
        found = image_size_violations(
            {"go_check": 501 * _MB, "go_agent": 1 * _MB}, GO_IMAGE_SIZE_LIMITS_BYTES
        )
        assert len(found) == 1 and "go_check" in found[0]

    def test_an_agent_image_over_0_95_gb_is_reported(self) -> None:
        found = image_size_violations(
            {"go_check": 1 * _MB, "go_agent": 951 * _MB}, GO_IMAGE_SIZE_LIMITS_BYTES
        )
        assert len(found) == 1 and "go_agent" in found[0]

    def test_an_image_that_was_not_measured_is_a_violation_and_never_a_pass(self) -> None:
        assert len(image_size_violations({}, GO_IMAGE_SIZE_LIMITS_BYTES)) == 2

    def test_the_table_of_all_limits_holds_the_four_images(self) -> None:
        assert set(IMAGE_SIZE_LIMITS_BYTES) == {"rust_check", "rust_agent", "go_check", "go_agent"}
        assert len(image_size_violations({}, IMAGE_SIZE_LIMITS_BYTES)) == 4


class TestTheHostLabelSets:
    def test_the_agent_must_reach_the_two_go_hosts(self) -> None:
        assert {"go-modules-https-via-proxy", "go-sum-https-via-proxy"} <= REQUIRED_ALLOWED_LABELS

    def test_the_agent_must_be_refused_the_two_go_hosts_on_port_80(self) -> None:
        assert {
            "go-modules-port-80-via-proxy",
            "go-sum-port-80-via-proxy",
        } <= REQUIRED_DENIED_LABELS

    def test_every_go_probe_through_the_proxy_must_fail_at_the_proxy_and_not_at_name_lookup(
        self,
    ) -> None:
        assert {
            "go-modules-https-via-proxy",
            "go-sum-https-via-proxy",
            "go-modules-port-80-via-proxy",
            "go-sum-port-80-via-proxy",
        } <= ADDRESS_STAGE_LABELS

    def test_the_fetch_container_must_reach_the_go_module_proxy(self) -> None:
        assert "go-modules-https-via-proxy" in FETCH_REQUIRED_ALLOWED_LABELS
        assert "go-modules-https-via-proxy" in FETCH_ADDRESS_STAGE_LABELS

    def test_the_fetch_container_must_be_refused_the_go_checksum_host(self) -> None:
        assert "go-sum-via-fetch-proxy" in FETCH_REQUIRED_DENIED_LABELS
        assert "go-sum-via-fetch-proxy" in FETCH_ADDRESS_STAGE_LABELS
        assert "go-sum-https-via-proxy" not in FETCH_REQUIRED_ALLOWED_LABELS


class TestTheCgroupReadingsOfAc22:
    def _readings(self, p: ContainerProfile) -> dict[str, str]:
        return {
            "memory.max": str(p.memory_mb * 1024 * 1024),
            "cpu.max": f"{int(p.cpus * 100000)} 100000",
            "cpu.weight": "21",
            "pids.max": str(p.pids_limit),
            "oom_score_adj": "1000",
        }

    @pytest.mark.parametrize("name", GO_PROFILES)
    def test_the_values_of_the_spec_are_clean(self, profiles: ContainerProfiles, name: str) -> None:
        p: ContainerProfile = getattr(profiles, name)
        assert cgroup_violations(p, self._readings(p)) == []

    @pytest.mark.parametrize("name", GO_PROFILES)
    def test_a_container_without_the_limits_is_reported(
        self, profiles: ContainerProfiles, name: str
    ) -> None:
        p: ContainerProfile = getattr(profiles, name)
        readings = self._readings(p) | {"memory.max": "max", "oom_score_adj": "0"}
        assert len(cgroup_violations(p, readings)) == 2
