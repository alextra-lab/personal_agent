# ruff: noqa: D103
"""The pure parts of the live dev-agent check, and its guard against touching production."""

from __future__ import annotations

import subprocess

import pytest
from scripts import verify_dev_agent_images as verify
from scripts.verify_dev_agent_images import (
    _DOCKERFILE_BROWSER,
    _DOCKERFILE_TOOLCHAINS,
    _WRAPPER_SCRIPT,
    canary_target_specs,
    fetch_isolation_specs,
    ip_literal_specs,
    main,
    parse_version,
    pinned_rust_version,
    pinned_uv_version,
    unpacked_image_bytes,
    wrapper_git_flags,
)

from personal_agent.dev_agent.verification import (
    FETCH_ADDRESS_STAGE_LABELS,
    FETCH_REQUIRED_DENIED_LABELS,
    REQUIRED_DENIED_LABELS,
)


@pytest.mark.parametrize(
    ("text", "version"),
    [("opencode v2.2.5\n", "2.2.5"), ("2.10.0", "2.10.0"), ("no version here", None), ("", None)],
)
def test_parse_version(text: str, version: str | None) -> None:
    assert parse_version(text) == version


def test_canary_specs_cover_every_required_service_label() -> None:
    specs = canary_target_specs("172.30.0.9")
    labels = {s.split("|")[0] for s in specs}
    services = {
        "postgres",
        "neo4j",
        "elasticsearch",
        "redis",
        "caddy-8600",
        "caddy-8601",
        "gateway",
    }
    assert services == labels
    assert services <= REQUIRED_DENIED_LABELS
    assert all(s.endswith("|direct|deny") and "|172.30.0.9|" in s for s in specs)


@pytest.mark.parametrize("flag", ["--up", "--down"])
def test_up_and_down_refuse_the_production_project(flag: str) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main([flag])
    assert exit_info.value.code == 2


def test_wrapper_flags_are_read_from_the_real_script() -> None:
    flags = wrapper_git_flags(_WRAPPER_SCRIPT.read_text(encoding="utf-8"))
    assert {
        "core.hooksPath=/dev/null",
        "core.fsmonitor=false",
        "safe.directory=*",
        "protocol.allow=never",
    } <= set(flags)


def test_wrapper_flags_of_a_script_without_overrides_are_empty() -> None:
    assert wrapper_git_flags("git bundle create x y\n") == []


def test_fetch_isolation_specs_use_the_labels_that_the_checker_requires() -> None:
    specs = fetch_isolation_specs(agent_proxy_ip="172.30.0.2", dev_agent_canary_ip="172.30.0.9")
    labels = {s.split("|")[0] for s in specs}
    assert labels == {"dev-agent-proxy-ip", "dev-broker-ip", "dev-agent-container-ip"}
    assert labels <= FETCH_REQUIRED_DENIED_LABELS
    assert labels <= FETCH_ADDRESS_STAGE_LABELS
    assert all(s.endswith("|direct|deny") for s in specs)
    joined = " ".join(specs)
    assert "dev-agent-proxy-ip|172.30.0.2|3128|" in joined
    assert "dev-broker-ip|172.30.0.9|8700|" in joined
    assert "dev-agent-container-ip|172.30.0.9|4096|" in joined


def test_the_canary_port_of_an_agent_container_matches_the_launcher() -> None:
    from personal_agent.dev_agent.launcher import OPENCODE_COMMAND

    assert OPENCODE_COMMAND[-1] == "4096"


def test_the_uv_pin_is_read_from_the_real_dockerfile() -> None:
    version = pinned_uv_version(_DOCKERFILE_BROWSER.read_text(encoding="utf-8"))
    assert version is not None and version.count(".") == 2


def test_a_dockerfile_without_a_digest_pin_gives_no_version() -> None:
    assert pinned_uv_version("COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /bin/uv") is None
    assert pinned_uv_version("") is None


# ── The Rust sandbox (ADR-0159 Amendment 2; FRE-1964) ─────────────────────────────────────────────


def test_the_rust_pin_is_read_from_the_real_dockerfile() -> None:
    assert pinned_rust_version(_DOCKERFILE_TOOLCHAINS.read_text(encoding="utf-8")) == "1.100.1"


@pytest.mark.parametrize(
    "text",
    ["", "ARG RUST_VERSION=1.100.1\nARG RUST_VERSION=1.101.0\n", "ARG RUST_VERSION=latest\n"],
)
def test_a_dockerfile_without_exactly_one_rust_pin_gives_none(text: str) -> None:
    assert pinned_rust_version(text) is None


def test_the_unpacked_size_is_the_sum_of_the_layers_and_not_the_store_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, ...]] = []

    def fake(*args: str, **_: object) -> subprocess.CompletedProcess[str]:
        seen.append(args)
        return subprocess.CompletedProcess(args, 0, "4096\n0\n652000000\n250000000\n", "")

    monkeypatch.setattr(verify, "docker", fake)
    assert unpacked_image_bytes("img:1") == 4096 + 652_000_000 + 250_000_000
    assert seen == [("history", "--human=false", "--format", "{{.Size}}", "img:1")]


def test_each_allowed_host_has_an_address_literal_that_must_be_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(verify.socket, "gethostbyname", lambda host: "203.0.113.7")
    specs = ip_literal_specs()
    labels = {spec.split("|")[0] for spec in specs}
    assert labels == {
        "registry-ip-via-proxy",
        "pypi-ip-via-proxy",
        "crates-index-ip-via-proxy",
        "crates-files-ip-via-proxy",
        "go-modules-ip-via-proxy",
        "go-sum-ip-via-proxy",
    }
    assert all(spec.endswith("|443|proxy|deny") for spec in specs)
