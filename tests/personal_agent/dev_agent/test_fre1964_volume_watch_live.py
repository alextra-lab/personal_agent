# ruff: noqa: D101, D102, D103
r"""The size watcher on a real container of the Rust agent profile (ADR-0159 AC-22; FRE-1964).

A seeded job has a ``/build`` cap of 64 MB (a test setting) and writes 128 MB. The real
:class:`DockerResourceSampler` reads it with ``docker exec``, and the watcher stops it. The container
carries the name that the launcher gives (``agent_container_name``) and the real ``rust_agent`` profile,
so the test also shows that a fresh ``/build`` volume is writable by the job user.

Build the image with a test tag, never the production tag (the agent target needs the existing agent image)::

    docker build -t seshat-dev-rust-agent:fre1964-test --target rust-agent \\
        --build-context agent=docker-image://seshat-dev-agent:0.1 \\
        -f docker/dev-agent/Dockerfile.toolchains docker/dev-agent/

The test makes its own internal network, and removes its container, volumes and network at the end.
It skips when Docker or the image is missing.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import shutil
import subprocess
from collections.abc import Iterator
from uuid import uuid4

import pytest

from personal_agent.dev_agent.container_spec import (
    agent_container_name,
    build_create_args,
    load_profiles,
)
from personal_agent.dev_agent.volume_watch import (
    VOLUME_TOO_LARGE,
    DockerResourceSampler,
    VolumeWatcher,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

IMAGE = os.environ.get("SESHAT_DEV_RUST_TEST_IMAGE", "seshat-dev-rust-agent:fre1964-test")
_MIB = 1024 * 1024
_CAP_MB = 64
_WRITE_MB = 128


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["docker", *args], capture_output=True, text=True, check=check, timeout=120
    )


@pytest.fixture(scope="module", autouse=True)
def _docker_and_image() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    found = _docker("image", "inspect", IMAGE, check=False)
    if found.returncode != 0:
        pytest.skip(f"the image {IMAGE} is missing; see the module docstring")


class _Sleeper:
    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@pytest.fixture
def rig() -> Iterator[dict[str, str]]:
    suffix = secrets.token_hex(4)
    names = {
        "network": f"fre1964-live-net-{suffix}",
        "build": f"fre1964-live-build-{suffix}",
        "workspace": f"fre1964-live-ws-{suffix}",
    }
    _docker("network", "create", "--internal", names["network"])
    _docker("volume", "create", names["build"])
    _docker("volume", "create", names["workspace"])
    names["created"] = ""  # the container name that the test sets, so the fixture removes it
    try:
        yield names
    finally:
        for container in names["created"].split():
            _docker("rm", "-f", container, check=False)
        _docker("volume", "rm", "-f", names["build"], names["workspace"], check=False)
        _docker("network", "rm", names["network"], check=False)


async def test_a_job_that_writes_128_mb_under_a_cap_of_64_mb_is_stopped_for_volume_too_large(
    rig: dict[str, str],
) -> None:
    profiles = load_profiles()
    profile = profiles.rust_agent.model_copy(
        update={"image": IMAGE, "volume_caps_mb": {"/build": _CAP_MB}}
    )
    job_id = uuid4()
    name = agent_container_name(job_id)
    rig["created"] = name
    args = build_create_args(
        profile,
        name=name,
        network_name=rig["network"],
        labels={"seshat.dev_agent.test": "fre1964"},
        volumes={"/workspace": rig["workspace"], "/build": rig["build"]},
    )
    env = {**os.environ, "SESHAT_JOB_TOKEN": "x", "OPENCODE_SERVER_PASSWORD": "x"}
    script = f"dd if=/dev/zero of=/build/big bs=1M count={_WRITE_MB} 2>/dev/null; sleep 120"
    subprocess.run(  # noqa: S603
        [*args, "sh", "-c", script], check=True, capture_output=True, env=env, timeout=60
    )
    _docker("start", name)

    stops: list[str] = []

    async def stop(reason: str) -> None:
        stops.append(reason)

    watcher = VolumeWatcher(
        job_id=job_id,
        sampler=DockerResourceSampler(),
        sleeper=_Sleeper(),
        caps_bytes={"/build": _CAP_MB * _MIB},
        interval_seconds=0.5,
    )
    async with asyncio.timeout(60):
        await watcher.run(stop)

    assert stops == [VOLUME_TOO_LARGE]
    assert watcher.peaks.sizes["/build"] > _CAP_MB * _MIB
    assert watcher.peaks.sizes["/build"] >= _WRITE_MB * _MIB * 0.95
    assert watcher.peaks.memory_bytes > 0, "memory.peak was not read"


async def test_a_job_under_its_cap_is_left_alone_and_its_peak_is_read(
    rig: dict[str, str],
) -> None:
    profiles = load_profiles()
    profile = profiles.rust_agent.model_copy(update={"image": IMAGE})
    job_id = uuid4()
    name = agent_container_name(job_id)
    rig["created"] = name
    args = build_create_args(
        profile,
        name=name,
        network_name=rig["network"],
        labels={"seshat.dev_agent.test": "fre1964"},
        volumes={"/workspace": rig["workspace"], "/build": rig["build"]},
    )
    env = {**os.environ, "SESHAT_JOB_TOKEN": "x", "OPENCODE_SERVER_PASSWORD": "x"}
    subprocess.run(  # noqa: S603
        [*args, "sh", "-c", "dd if=/dev/zero of=/build/small bs=1M count=8 2>/dev/null; sleep 60"],
        check=True, capture_output=True, env=env, timeout=60,
    )  # fmt: skip
    _docker("start", name)
    stops: list[str] = []

    async def stop(reason: str) -> None:
        stops.append(reason)

    watcher = VolumeWatcher(
        job_id=job_id,
        sampler=DockerResourceSampler(),
        sleeper=_Sleeper(),
        caps_bytes={"/build": int(profile.volume_caps_mb["/build"]) * _MIB},
        interval_seconds=0.5,
    )
    task = asyncio.create_task(watcher.run(stop))
    try:
        async with asyncio.timeout(30):
            while watcher.peaks.reads < 3:
                await asyncio.sleep(0.2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert stops == []
    assert 8 * _MIB <= watcher.peaks.sizes["/build"] < 40 * _MIB
