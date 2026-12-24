# ruff: noqa: D103
"""The decision logic of scripts/verify_dev_broker.py (FRE-1683). The live run is post-deploy."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts.verify_dev_broker import EXPECTED_ENV, inspect_violations, scan_violations


def _good_inspect() -> dict[str, Any]:
    return {
        "HostConfig": {
            "ReadonlyRootfs": True,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "Privileged": False,
            "PortBindings": {},
        },
        "Config": {
            "User": "65534:65534",
            "Env": [f"{name}=x" for name in sorted(EXPECTED_ENV)] + ["PATH=/usr/bin", "LANG=C"],
        },
        "Mounts": [],
        "NetworkSettings": {"Networks": {"seshat_cloud-sim": {}, "seshat_dev-agent": {}}},
    }


def test_a_matching_container_has_no_violation() -> None:
    assert inspect_violations(_good_inspect()) == []


def test_each_boundary_change_is_reported() -> None:
    cases = [
        ("HostConfig", "ReadonlyRootfs", False, "writable"),
        ("HostConfig", "CapDrop", [], "capabilities"),
        ("HostConfig", "SecurityOpt", [], "no-new-privileges"),
        ("HostConfig", "Privileged", True, "privileged"),
        ("HostConfig", "PortBindings", {"8700/tcp": [{}]}, "publishes"),
        ("Config", "User", "", "root"),
    ]
    for section, key, value, word in cases:
        inspect = _good_inspect()
        inspect[section][key] = value
        assert any(word in v for v in inspect_violations(inspect)), (key, value)


def test_a_socket_mount_is_reported() -> None:
    inspect = _good_inspect()
    inspect["Mounts"] = [{"Destination": "/var/run/docker.sock"}]
    assert any("mounts" in v for v in inspect_violations(inspect))


def test_an_undeclared_variable_is_reported_by_name_only() -> None:
    inspect = _good_inspect()
    inspect["Config"]["Env"].append("AGENT_COHERE_API_KEY=sk-secret-value")
    [violation] = inspect_violations(inspect)
    assert "AGENT_COHERE_API_KEY" in violation
    assert "sk-secret-value" not in violation


def test_a_third_network_is_reported() -> None:
    inspect = _good_inspect()
    inspect["NetworkSettings"]["Networks"]["seshat_dev-agent-egress"] = {}
    assert any("3 networks" in v for v in inspect_violations(inspect))


def test_a_scan_with_only_the_listener_passes() -> None:
    scan = {"172.19.0.3": [8700], "172.25.0.9": []}
    assert scan_violations(scan, own="172.19.0.3", other="172.25.0.9", expected_port=8700) == []


def test_an_extra_open_port_fails() -> None:
    scan = {"172.19.0.3": [8700, 8701], "172.25.0.9": []}
    assert scan_violations(scan, own="172.19.0.3", other="172.25.0.9", expected_port=8700)


def test_a_missing_listener_fails() -> None:
    """A scan that finds nothing proves nothing: the listener must answer."""
    scan: dict[str, list[int]] = {"172.19.0.3": [], "172.25.0.9": []}
    assert scan_violations(scan, own="172.19.0.3", other="172.25.0.9", expected_port=8700)


def test_the_other_networks_address_answering_fails() -> None:
    scan = {"172.19.0.3": [8700], "172.25.0.9": [8701]}
    assert scan_violations(scan, own="172.19.0.3", other="172.25.0.9", expected_port=8700)


# ── FRE-1984: the broker runs only while a job needs it, so "off" is a normal state ─────────────


def _stopped(inspect: dict[str, Any]) -> dict[str, Any]:
    return {**inspect, "State": {"Running": False}}


def test_a_stopped_broker_passes_with_inspect_and_role_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import verify_dev_broker as verify

    def no_scan(*args: object, **kwargs: object) -> str:
        raise AssertionError("a scan container must not run while the broker is off")

    monkeypatch.setattr(verify, "_broker_inspect", lambda: _stopped(_good_inspect()))
    monkeypatch.setattr(verify, "_role_refusals", lambda: {"users": "refused"})
    monkeypatch.setattr(verify, "_in_scan_container", no_scan)
    assert verify.main([]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["result"].startswith("PASS (broker off")
    assert "off, which is normal" in report["live_checks"]
    assert report["inspect"] == [] and report["role"] == []


def test_a_stopped_broker_still_fails_on_a_boundary_change(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import verify_dev_broker as verify

    bad = _good_inspect()
    bad["HostConfig"]["Privileged"] = True
    monkeypatch.setattr(verify, "_broker_inspect", lambda: _stopped(bad))
    monkeypatch.setattr(verify, "_role_refusals", lambda: {"users": "refused"})
    assert verify.main([]) == 1
    assert json.loads(capsys.readouterr().out)["result"] == "FAIL"


def test_a_stopped_broker_still_fails_when_a_role_is_allowed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import verify_dev_broker as verify

    monkeypatch.setattr(verify, "_broker_inspect", lambda: _stopped(_good_inspect()))
    monkeypatch.setattr(verify, "_role_refusals", lambda: {"users": "ALLOWED"})
    assert verify.main([]) == 1


def test_the_listing_includes_a_stopped_container() -> None:
    import inspect as pyinspect

    from scripts import verify_dev_broker as verify

    assert '"ps", "-aq"' in pyinspect.getsource(verify._broker_inspect)


def test_the_expected_environment_is_the_environment_of_the_broker_service_in_compose() -> None:
    """A new variable of the service fails here, not in `make dev-broker-verify` after a deploy.

    The broker reads no `env_file`, so the names of its `environment` block are the names that
    its container holds (the image adds the names of `_IMAGE_ENV`).
    """
    compose = Path(__file__).resolve().parents[2] / "docker-compose.cloud.yml"
    service = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]["seshat-dev-broker"]
    assert "env_file" not in service
    assert set(service["environment"]) == set(EXPECTED_ENV)
