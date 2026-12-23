# ruff: noqa: D101, D102, D103, D107
"""The Rust sandbox: profiles, images, hosts and sizes (ADR-0159 Amendment 2, B2-B4, B7; FRE-1964).

No Rust job can start yet. These tests pin what stage 2 adds: three container profiles, the
Dockerfile of the two Rust images, the pins, the size rule of the built images (AC-18), and the
probe and report sets of the new hosts (AC-19). The live parts run in ``make dev-agent-verify``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]
from pydantic import ValidationError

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
    REQUIRED_ALLOWED_LABELS,
    REQUIRED_DENIED_LABELS,
    RUST_IMAGE_SIZE_LIMITS_BYTES,
    cgroup_violations,
    image_size_violations,
    inspect_violations,
)

_ROOT = Path(__file__).resolve().parents[3]
_DOCKER = _ROOT / "docker" / "dev-agent"
_TOOLCHAINS = _DOCKER / "Dockerfile.toolchains"
_MB = 1000 * 1000
_GIB = 1024 * 1024 * 1024


@pytest.fixture(scope="module")
def profiles() -> ContainerProfiles:
    return load_profiles()


def _flag(args: list[str], flag: str) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


class TestTheThreeProfiles:
    def test_the_rust_agent_has_the_limits_of_b3(self, profiles: ContainerProfiles) -> None:
        p = profiles.rust_agent
        assert (p.memory_mb, p.cpus, p.pids_limit, p.wall_clock_seconds) == (6144, 3.0, 1024, 3600)
        assert p.network == "dev-agent"
        assert p.image == "seshat-dev-rust-agent:0.1"

    def test_the_rust_check_has_the_limits_of_b3_and_no_network(
        self, profiles: ContainerProfiles
    ) -> None:
        p = profiles.rust_check
        assert (p.memory_mb, p.cpus, p.pids_limit) == (4096, 2.0, 512)
        assert p.network == "none"
        assert p.image == "seshat-dev-rust-check:0.1"
        assert p.wall_clock_seconds == 840

    def test_the_rust_fetch_runs_the_check_image_on_the_fetch_network(
        self, profiles: ContainerProfiles
    ) -> None:
        p = profiles.rust_fetch
        assert (p.memory_mb, p.cpus, p.pids_limit, p.wall_clock_seconds) == (1024, 1.0, 256, 200)
        assert p.network == "dev-fetch"
        assert p.image == profiles.rust_check.image

    @pytest.mark.parametrize("name", ["rust_agent", "rust_check", "rust_fetch"])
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

    @pytest.mark.parametrize("name", ["rust_agent", "rust_check", "rust_fetch"])
    def test_tmp_is_a_noexec_tmpfs_and_nothing_runs_from_memory(
        self, profiles: ContainerProfiles, name: str
    ) -> None:
        p: ContainerProfile = getattr(profiles, name)
        tmp = [t for t in p.tmpfs if t.path == "/tmp"]
        assert len(tmp) == 1 and tmp[0].exec is False

    def test_the_build_output_is_on_a_disk_volume_and_never_a_tmpfs(
        self, profiles: ContainerProfiles
    ) -> None:
        for p in (profiles.rust_agent, profiles.rust_check):
            assert "/build" in {m.target for m in p.mounts}
            assert "/build" not in {t.path for t in p.tmpfs}

    def test_the_agent_build_volume_is_writable_and_not_in_the_workspace(
        self, profiles: ContainerProfiles
    ) -> None:
        mounts = {m.target: m.read_only for m in profiles.rust_agent.mounts}
        assert mounts == {"/workspace": False, "/build": False}

    def test_the_check_reads_the_vendor_folder_and_the_repo_and_writes_only_the_build(
        self, profiles: ContainerProfiles
    ) -> None:
        mounts = {m.target: m.read_only for m in profiles.rust_check.mounts}
        assert mounts == {"/env": True, "/repo": True, "/build": False}

    def test_the_fetch_gets_only_the_lock_and_writes_only_the_vendor_folder(
        self, profiles: ContainerProfiles
    ) -> None:
        mounts = {m.target: m.read_only for m in profiles.rust_fetch.mounts}
        assert mounts == {"/input": True, "/env": False}

    def test_only_the_agent_gets_the_job_credentials(self, profiles: ContainerProfiles) -> None:
        assert profiles.rust_agent.env_from_launcher == (
            "SESHAT_JOB_TOKEN",
            "OPENCODE_SERVER_PASSWORD",
        )
        assert profiles.rust_check.env_from_launcher == ()
        assert profiles.rust_fetch.env_from_launcher == ()

    def test_the_agent_environment_is_b34(self, profiles: ContainerProfiles) -> None:
        env = dict(profiles.rust_agent.env_fixed)
        assert env["CARGO_HOME"] == "/build/cargo"
        assert env["CARGO_TARGET_DIR"] == "/build/target"
        assert env["TMPDIR"] == "/build/tmp"
        assert env["CARGO_BUILD_JOBS"] == "3"
        assert env["CARGO_PROFILE_DEV_DEBUG"] == "0"
        assert env["HTTPS_PROXY"] == "http://dev-agent-proxy:3128"
        assert env["OPENCODE_CONFIG"] == "/etc/opencode/opencode.json"
        assert set(env) == {
            "PATH", "HOME", "LANG", "LC_ALL", "TZ", "OPENCODE_CONFIG", "HTTPS_PROXY",
            "CARGO_HOME", "CARGO_TARGET_DIR", "TMPDIR", "CARGO_BUILD_JOBS",
            "CARGO_PROFILE_DEV_DEBUG",
        }  # fmt: skip

    def test_the_check_environment_is_b34_and_offline(self, profiles: ContainerProfiles) -> None:
        env = dict(profiles.rust_check.env_fixed)
        assert env["CARGO_HOME"] == "/tmp/cargo"
        assert env["CARGO_TARGET_DIR"] == "/build/target"
        assert env["TMPDIR"] == "/build/tmp"
        assert env["CARGO_BUILD_JOBS"] == "2"
        assert env["CARGO_PROFILE_DEV_DEBUG"] == "0"
        assert env["CARGO_INCREMENTAL"] == "0"
        assert env["CARGO_NET_OFFLINE"] == "true"
        assert "HTTPS_PROXY" not in env

    def test_the_fetch_environment_holds_the_proxy_and_nothing_of_the_toolchain(
        self, profiles: ContainerProfiles
    ) -> None:
        env = dict(profiles.rust_fetch.env_fixed)
        assert env["HTTPS_PROXY"] == "http://dev-fetch-proxy:3128"
        assert not [n for n in env if n.startswith(("CARGO", "RUST", "GO"))]

    def test_the_agent_may_write_five_gib_to_the_build_volume_and_the_check_three_gib(
        self, profiles: ContainerProfiles
    ) -> None:
        assert dict(profiles.rust_agent.volume_caps_mb) == {"/build": 5 * 1024}
        assert dict(profiles.rust_check.volume_caps_mb) == {"/build": 3 * 1024}
        # The fetch script of stage 3 holds its own limit on /env (1 GiB, 100,000 files), as fetch-env.py does.
        assert dict(profiles.rust_fetch.volume_caps_mb) == {}

    def test_the_older_profiles_have_no_cap_flags_and_no_volume_cap(
        self, profiles: ContainerProfiles
    ) -> None:
        for p in (profiles.agent, profiles.check, profiles.python_check, profiles.handoff):
            assert p.cpu_shares is None and p.oom_score_adj is None
            assert dict(p.volume_caps_mb) == {}


def _volumes(p: ContainerProfile) -> dict[str, str]:
    return {m.target: f"vol{i}" for i, m in enumerate(p.mounts)}


class TestAVolumeCapNamesAMount:
    def test_a_cap_for_a_path_that_is_not_a_mount_is_refused(
        self, profiles: ContainerProfiles
    ) -> None:
        data = profiles.rust_check.model_dump()
        data["volume_caps_mb"] = {"/nowhere": 10}
        with pytest.raises(ValidationError):
            ContainerProfile.model_validate(data)

    @pytest.mark.parametrize("cap", [0, -5])
    def test_a_cap_that_is_not_positive_is_refused(
        self, profiles: ContainerProfiles, cap: int
    ) -> None:
        data = profiles.rust_check.model_dump()
        data["volume_caps_mb"] = {"/build": cap}
        with pytest.raises(ValidationError):
            ContainerProfile.model_validate(data)


class TestInspectChecksTheTwoNewFlags:
    def _inspect(self, p: ContainerProfile) -> dict[str, object]:
        memory = p.memory_mb * 1024 * 1024
        return {
            "Config": {"User": p.user, "Env": [f"{k}={v}" for k, v in p.env_fixed.items()]
                       + list(p.env_from_launcher)},
            "HostConfig": {
                "CapDrop": list(p.cap_drop), "SecurityOpt": ["no-new-privileges"],
                "Privileged": False, "Memory": memory, "MemorySwap": memory,
                "NanoCpus": int(p.cpus * 1e9), "PidsLimit": p.pids_limit,
                "ReadonlyRootfs": True, "Init": p.init, "PidMode": "", "IpcMode": "private",
                "UsernsMode": "", "Devices": [], "PortBindings": {}, "NetworkMode": "none",
                "CpuShares": p.cpu_shares, "OomScoreAdj": p.oom_score_adj,
                "Tmpfs": {},
            },
            "NetworkSettings": {"Networks": {"none": {}}},
            "Mounts": [],
        }  # fmt: skip

    def _found(self, p: ContainerProfile, inspect: dict[str, object]) -> list[str]:
        # Only the two flags are in question: the other differences (tmpfs, mounts) are filtered.
        found = inspect_violations(p, inspect, network_name="none", volumes={})
        return [v for v in found if "CpuShares" in v or "OomScoreAdj" in v]

    def test_matching_values_are_clean(self, profiles: ContainerProfiles) -> None:
        p = profiles.rust_check
        assert self._found(p, self._inspect(p)) == []

    def test_a_container_without_the_shares_is_reported(self, profiles: ContainerProfiles) -> None:
        p = profiles.rust_check
        inspect = self._inspect(p)
        inspect["HostConfig"]["CpuShares"] = 0  # type: ignore[index]
        assert self._found(p, inspect)

    def test_a_container_without_the_oom_score_is_reported(
        self, profiles: ContainerProfiles
    ) -> None:
        p = profiles.rust_check
        inspect = self._inspect(p)
        inspect["HostConfig"]["OomScoreAdj"] = 0  # type: ignore[index]
        assert self._found(p, inspect)

    def test_a_profile_without_the_flags_does_not_ask_for_them(
        self, profiles: ContainerProfiles
    ) -> None:
        p = profiles.check
        inspect = self._inspect(p)
        inspect["HostConfig"].pop("CpuShares")  # type: ignore[attr-defined]
        inspect["HostConfig"].pop("OomScoreAdj")  # type: ignore[attr-defined]
        assert self._found(p, inspect) == []


class TestTheDockerfile:
    @pytest.fixture
    def text(self) -> str:
        return _TOOLCHAINS.read_text(encoding="utf-8")

    def test_it_has_a_rust_check_and_a_rust_agent_target(self, text: str) -> None:
        targets = re.findall(r"^FROM .+ AS (\S+)$", text, re.M)
        assert "rust-check" in targets and "rust-agent" in targets

    def test_the_base_is_the_digest_pin_of_the_handoff_and_proxy_images(self, text: str) -> None:
        pin = re.search(r"debian:trixie-\d+-slim@sha256:[0-9a-f]{64}", text)
        assert pin is not None
        for other in ("Dockerfile.handoff", "Dockerfile.proxy"):
            assert pin.group(0) in (_DOCKER / other).read_text(encoding="utf-8")

    def test_the_toolchain_version_is_one_arg_with_one_checksum_for_each_archive(
        self, text: str
    ) -> None:
        assert re.search(r"^ARG RUST_VERSION=1\.100\.1$", text, re.M)
        sums = dict(re.findall(r"^ARG RUST_SHA256_(\w+)=([0-9a-f]{64})$", text, re.M))
        assert sorted(sums) == ["CARGO", "CLIPPY", "RUSTC", "RUSTFMT", "RUST_STD"]
        assert sums["RUSTC"] == "e8e8f0a79da23a7526aea34f2da59e96ea8f51e4ef5e5a3831f71f41e63a495e"
        assert sums["CARGO"] == "f0a81f7ea2e3238e85fadb3b9f5bc03111ed368697a04dd350567f6ed836d638"
        assert (
            sums["RUST_STD"] == "27c6ff8ce7d6a968dc98c74e0c214a92a1e7b61d7c2b027189040bc649a4bdc1"
        )
        assert sums["CLIPPY"] == "b52b5e99cefde12a46f861c39f335a4fc441e5c56bddf1f4884536ebf29a6fd7"
        assert sums["RUSTFMT"] == "26c96dbf9253c9be9c340233d91ca9e385095335fd8a97a2698373e188620461"

    def test_each_archive_is_checked_against_its_sum_and_installed_from_the_dated_url(
        self, text: str
    ) -> None:
        assert re.search(r"^ARG RUST_DIST_DATE=2026-11-27$", text, re.M)
        assert "https://static.rust-lang.org/dist/${RUST_DIST_DATE}" in text
        assert text.count("sha256sum -c") >= 1
        assert "install.sh" in text

    def test_the_images_hold_no_rustup_no_node_no_browser_and_no_downloader(
        self, text: str
    ) -> None:
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#")).lower()
        # The download stage is not an image, and the Go stages of FRE-1967 follow the Rust ones.
        images = code.split(" as rust-check", 1)[1].split("\nfrom golang", 1)[0]
        for word in ("rustup", "nodejs", "npm", "playwright", "chromium", "golang", "curl", "wget"):
            assert word not in images, word
        # The download stage may hold curl and xz-utils, and nothing else of the images may.
        assert "curl" in code.split(" as rust-check", 1)[0]

    def test_the_check_target_holds_the_packages_of_b21_and_the_agent_adds_git(
        self, text: str
    ) -> None:
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        check = code.split(" AS rust-check", 1)[1].split(" AS rust-agent", 1)[0]
        for package in ("ca-certificates", "python3", "gcc", "libc6-dev"):
            assert re.search(rf"\b{package}\b", check)
            assert package in check
        assert "python3-minimal" not in check  # it lacks ssl and http (found by the build)
        assert " git" not in check
        agent = code.split(" AS rust-agent", 1)[1].split("\nFROM golang", 1)[0]
        assert re.search(r"apt-get install[^\n]*\bgit\b", agent.replace("\\\n", " "))

    def test_the_check_target_ends_before_the_agent_so_that_its_layers_are_shared(
        self, text: str
    ) -> None:
        assert re.search(r"^FROM rust-check AS rust-agent$", text, re.M)

    def test_the_agent_copies_the_pinned_opencode_binary_and_the_config_from_the_agent_image(
        self, text: str
    ) -> None:
        assert "COPY --from=agent" in text
        assert "/etc/opencode/opencode.json" in text

    def test_the_images_run_as_the_job_user_with_the_mount_points_owned_by_it(
        self, text: str
    ) -> None:
        assert "10001" in text
        assert re.search(r"USER 10001:10001", text)
        assert "/build/tmp" in text  # TMPDIR of every profile
        for mount_point in ("/workspace", "/build", "/env", "/repo", "/input"):
            assert mount_point in text

    def test_the_images_hold_the_probe(self, text: str) -> None:
        assert "probe.py" in text

    def test_the_dockerfile_sets_no_environment_that_the_profiles_do_not_declare(
        self, text: str
    ) -> None:
        # The AC-3 probe compares the container environment with env_fixed. An ENV line here would
        # be a variable that only one side knows.
        assert not re.search(r"^ENV ", text, re.M)


class TestTheMakeTarget:
    def test_dev_agent_build_builds_the_two_rust_images_from_the_toolchains_file(self) -> None:
        make = (_ROOT / "Makefile").read_text(encoding="utf-8")
        block = make.split("dev-agent-build:", 1)[1].split("\n\n", 1)[0]
        assert "seshat-dev-rust-check:0.1" in block
        assert "seshat-dev-rust-agent:0.1" in block
        assert "--target rust-check" in block and "--target rust-agent" in block
        assert "Dockerfile.toolchains" in block
        # The named context that holds the OpenCode binary (B2.1).
        assert "--build-context agent=docker-image://seshat-dev-agent:0.1" in block


class TestTheInventory:
    def test_the_rust_toolchain_has_an_entry_that_follows_the_pin(self) -> None:
        data = yaml.safe_load(
            (_ROOT / "config" / "third_party_inventory.yaml").read_text(encoding="utf-8")
        )
        entries = {e["id"]: e for e in data["components"]}
        entry = entries["rust-toolchain"]
        assert entry["kind"] == "dockerfile_arg"
        assert entry["reference"] == "RUST_VERSION=1.100.1"
        assert entry["upstream"] == {"github": "rust-lang/rust", "track": "1.100."}
        assert entry["pinned_in"] == ["docker/dev-agent/Dockerfile.toolchains"]


class TestTheSizeRuleOfAc18:
    def test_sizes_inside_the_limits_are_clean(self) -> None:
        sizes = {
            "rust_check": 1000 * _MB,
            "rust_agent": 1400 * _MB,
        }
        assert image_size_violations(sizes, RUST_IMAGE_SIZE_LIMITS_BYTES) == []

    def test_a_check_image_over_1_2_gb_is_reported(self) -> None:
        found = image_size_violations(
            {"rust_check": 1201 * _MB, "rust_agent": 1 * _MB}, RUST_IMAGE_SIZE_LIMITS_BYTES
        )
        assert len(found) == 1 and "rust_check" in found[0]

    def test_an_agent_image_over_1_6_gb_is_reported(self) -> None:
        found = image_size_violations(
            {"rust_check": 1 * _MB, "rust_agent": 1601 * _MB}, RUST_IMAGE_SIZE_LIMITS_BYTES
        )
        assert len(found) == 1 and "rust_agent" in found[0]

    def test_the_limits_are_decimal_gigabytes_and_not_gibibytes(self) -> None:
        # 1.2 GB = 1200 MB. 1.2 GiB = 1288 MB would let a 7 percent larger image pass.
        assert image_size_violations(
            {"rust_check": 1250 * _MB, "rust_agent": 1 * _MB}, RUST_IMAGE_SIZE_LIMITS_BYTES
        )

    def test_an_image_that_is_not_in_the_list_is_a_violation_and_never_a_pass(self) -> None:
        found = image_size_violations({}, RUST_IMAGE_SIZE_LIMITS_BYTES)
        assert len(found) == 2

    def test_an_unknown_image_is_reported_so_a_new_one_gets_a_limit(self) -> None:
        sizes = {"rust_check": 1 * _MB, "rust_agent": 1 * _MB}
        sizes["seshat-dev-other:0.1"] = 1 * _MB
        assert image_size_violations(sizes, RUST_IMAGE_SIZE_LIMITS_BYTES)


class TestTheHostLabelSets:
    def test_the_agent_must_reach_the_two_crate_hosts(self) -> None:
        assert {
            "crates-index-https-via-proxy",
            "crates-files-https-via-proxy",
        } <= REQUIRED_ALLOWED_LABELS

    def test_the_agent_must_be_refused_the_hosts_of_b42_and_the_crate_hosts_on_port_80(
        self,
    ) -> None:
        assert {
            "crates-web-api-via-proxy",
            "rust-toolchain-host-via-proxy",
            "go-dev-via-proxy",
            "go-download-host-via-proxy",
            "google-storage-via-proxy",
            "golang-org-via-proxy",
            "crates-index-port-80-via-proxy",
            "crates-files-port-80-via-proxy",
        } <= REQUIRED_DENIED_LABELS

    def test_every_refusal_through_the_proxy_must_fail_at_the_proxy_and_not_at_name_lookup(
        self,
    ) -> None:
        new = {
            "crates-index-https-via-proxy",
            "crates-files-https-via-proxy",
            "crates-web-api-via-proxy",
            "rust-toolchain-host-via-proxy",
            "go-dev-via-proxy",
            "go-download-host-via-proxy",
            "google-storage-via-proxy",
            "golang-org-via-proxy",
            "crates-index-port-80-via-proxy",
            "crates-files-port-80-via-proxy",
        }
        assert new <= ADDRESS_STAGE_LABELS

    def test_the_fetch_container_must_reach_only_the_crate_files_host_and_the_go_proxy_besides_pypi(
        self,
    ) -> None:
        assert FETCH_REQUIRED_ALLOWED_LABELS == {
            "pypi-https-via-proxy",
            "pythonhosted-https-via-proxy",
            "crates-files-https-via-proxy",
            "go-modules-https-via-proxy",
        }

    def test_the_fetch_container_must_be_refused_the_crate_index_and_the_go_checksum_host(
        self,
    ) -> None:
        wanted = {"crates-index-via-fetch-proxy", "go-sum-via-fetch-proxy"}
        assert wanted <= FETCH_REQUIRED_DENIED_LABELS
        assert wanted <= FETCH_ADDRESS_STAGE_LABELS
        assert "crates-files-https-via-proxy" in FETCH_ADDRESS_STAGE_LABELS


class TestTheCgroupReadingsOfAc22:
    def _readings(self, p: ContainerProfile) -> dict[str, str]:
        return {
            "memory.max": str(p.memory_mb * 1024 * 1024),
            "cpu.max": f"{int(p.cpus * 100000)} 100000",
            "cpu.weight": "21",
            "pids.max": str(p.pids_limit),
            "oom_score_adj": "1000",
        }

    @pytest.mark.parametrize("name", ["rust_agent", "rust_check", "rust_fetch"])
    def test_the_values_of_the_spec_are_clean(self, profiles: ContainerProfiles, name: str) -> None:
        p: ContainerProfile = getattr(profiles, name)
        assert cgroup_violations(p, self._readings(p)) == []

    @pytest.mark.parametrize(
        ("key", "bad"),
        [
            ("memory.max", "max"),
            ("cpu.max", "max 100000"),
            ("cpu.weight", "100"),
            ("pids.max", "max"),
            ("oom_score_adj", "0"),
        ],
    )
    def test_each_value_that_differs_is_reported(
        self, profiles: ContainerProfiles, key: str, bad: str
    ) -> None:
        p = profiles.rust_agent
        readings = self._readings(p) | {key: bad}
        found = cgroup_violations(p, readings)
        assert len(found) == 1 and key in found[0]

    def test_a_value_that_was_not_read_is_reported(self, profiles: ContainerProfiles) -> None:
        p = profiles.rust_agent
        readings = self._readings(p)
        del readings["pids.max"]
        assert any("pids.max" in v for v in cgroup_violations(p, readings))

    def test_the_agent_profile_of_today_is_not_asked_for_the_new_flags(
        self, profiles: ContainerProfiles
    ) -> None:
        p = profiles.agent
        readings = self._readings(p)
        del readings["cpu.weight"], readings["oom_score_adj"]
        assert cgroup_violations(p, readings) == []
