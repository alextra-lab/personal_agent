# ruff: noqa: D103
"""The sandbox output folder of the Hermes stack (FRE-1848).

The model writes a chart or a widget to `/output` in the sandbox. Hermes translates `/output/x` to the host path
`/opt/data/output/x` (its own export mount, `gateway/run.py` `_DOCKER_MEDIA_OUTPUT_CONTAINER_PATHS`), so the Webapp file
routes and Signal read it. The host folder is a 128 MB loop file system. The path is the same in five places, and these tests
pin them together, and each script and unit that handles the folder:

- `config.yaml`, `docker-compose.yml` (two binds), `hermes-podman.service`, `install-podman.sh`, `hermes-podman-check`.
- The install section (a fragment of the script, against fake commands), the daily prune (the real `find` commands of the unit,
  against a temporary tree), the check against a mount that is gone, and the removal of the old media plugin.
- One image test (opt-in, `SESHAT_HERMES_IMAGE_TESTS=1`): `check-bump.py` in the Hermes image passes with the real config and
  FAILS with a config that has no `/output` volume.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from personal_agent.config.config_guard import repo_root

_ROOT = repo_root()
_HERMES = _ROOT / "docker" / "hermes"
_PODMAN = _HERMES / "podman"
_OUT = "/opt/data/output"
_IMG = "/var/lib/hermes-output.img"
_FSTAB_OPTIONS = "loop,nodev,nosuid,nofail,x-systemd.before=docker.service"
_FSTAB_LINE = f"{_IMG} {_OUT} ext4 {_FSTAB_OPTIONS} 0 2"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _unit(name: str) -> dict[str, list[str]]:
    """A systemd unit file as `Section/Key -> [values]` (comments and blank lines dropped)."""
    out: dict[str, list[str]] = {}
    section = ""
    for raw in _read(_PODMAN / name).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        key, _, value = line.partition("=")
        out.setdefault(f"{section}/{key}", []).append(value)
    return out


# ---------------------------------------------------------------- one path in every file


def _output_bind_problems(volumes: list[object]) -> list[str]:
    """What is wrong with the binds of the output folder in one service of the compose file."""
    binds = [v for v in volumes if isinstance(v, dict) and v.get("source") == _OUT]
    if len(binds) != 1:
        return [f"{len(binds)} binds of {_OUT}"]
    bind = binds[0]
    problems = []
    if bind.get("type") != "bind":
        problems.append("not a bind mount")
    if bind.get("target") != _OUT:
        problems.append(f"mounted at {bind.get('target')}: the path must be the same on both sides")
    if bind.get("read_only") is not True:
        problems.append("writable: only the sandbox writes the folder")
    options = bind.get("bind")
    if not isinstance(options, dict) or options.get("create_host_path") is not False:
        problems.append("Docker may create a plain directory on the root disk")
    if not isinstance(options, dict) or options.get("propagation") != "rslave":
        problems.append("a mount made after the container started must reach it (rslave)")
    return problems


def _compose_services() -> dict[str, dict[str, object]]:
    services: dict[str, dict[str, object]] = yaml.safe_load(_read(_HERMES / "docker-compose.yml"))[
        "services"
    ]
    return services


@pytest.mark.parametrize("service", ["hermes", "hermes-signal"])
def test_hermes_and_signal_cli_bind_the_output_folder_read_only_at_the_same_path(
    service: str,
) -> None:
    """Hermes reads the translated host path, and Hermes passes that PATH to signal-cli, so both need it."""
    volumes = _compose_services()[service]["volumes"]
    assert isinstance(volumes, list)
    assert _output_bind_problems(volumes) == []


def test_seeded_negative_the_bind_check_flags_every_way_to_get_the_folder_wrong() -> None:
    good: dict[str, object] = {
        "type": "bind",
        "source": _OUT,
        "target": _OUT,
        "read_only": True,
        "bind": {"create_host_path": False, "propagation": "rslave"},
    }
    assert _output_bind_problems([good]) == []  # the control
    assert any("same" in p for p in _output_bind_problems([{**good, "target": "/output"}]))
    assert any("writable" in p for p in _output_bind_problems([{**good, "read_only": False}]))
    assert any("plain directory" in p for p in _output_bind_problems([{**good, "bind": {}}]))
    private = {**good, "bind": {"create_host_path": False}}
    assert any("rslave" in p for p in _output_bind_problems([private])), (
        "the default (rprivate) is the bug"
    )
    assert _output_bind_problems([]) == [f"0 binds of {_OUT}"]
    assert _output_bind_problems([good, good]) == [f"2 binds of {_OUT}"]


def test_the_config_volume_the_install_script_the_units_and_the_check_name_one_folder() -> None:
    term = yaml.safe_load(_read(_HERMES / "config.yaml"))["terminal"]
    assert f"{_OUT}:/output" in term["docker_volumes"]
    install = _read(_PODMAN / "install-podman.sh")
    assert re.search(rf"^OUTPUT_DIR={_OUT}$", install, re.M)
    assert re.search(rf"^OUTPUT_IMG={_IMG}$", install, re.M)
    assert re.search(r"^OUTPUT_SIZE=128M$", install, re.M)
    assert f'OUTPUT_FSTAB_LINE="$OUTPUT_IMG $OUTPUT_DIR ext4 {_FSTAB_OPTIONS} 0 2"' in install
    assert f"OUTPUT_DIR=$ROOT{_OUT}" in _read(_PODMAN / "uninstall-podman.sh")
    assert f"OUTPUT_IMG=$ROOT{_IMG}" in _read(_PODMAN / "uninstall-podman.sh")
    assert "OUTPUT_DIR=${OUTPUT_DIR:-" + _OUT + "}" in _read(_PODMAN / "hermes-podman-check")
    assert "OUTPUT_DIR='$OUTPUT_DIR'" in install, "check.env carries the path to the check"
    service = _unit("hermes-podman.service")
    assert _OUT in service["Unit/AssertPathIsMountPoint"]
    assert _OUT in service["Service/ReadWritePaths"]
    prune = _unit("hermes-output-prune.service")
    assert prune["Unit/ConditionPathIsMountPoint"] == [_OUT]
    assert prune["Service/ReadWritePaths"] == [_OUT]


def test_the_output_folder_stays_under_the_managed_read_root_of_the_webapp() -> None:
    """The Webapp file routes lock reads to /opt/data (`_hosted_fs_read_guard`): a folder elsewhere answers 403."""
    assert _OUT.startswith("/opt/data/")


# ---------------------------------------------------------------- the install section, against fake commands

_FAKE_INSTALL = """#!/bin/bash
echo "install $*" >> "$FAKE_LOG"
args=("$@")
[ "${args[0]}" = -d ] && mkdir -p "${args[$((${#args[@]} - 1))]}"
exit 0
"""
_FAKE_MOUNT = '#!/bin/bash\necho "mount $*" >> "$FAKE_LOG"\ntouch "$1/.fake-mounted"\n'
_FAKE_MOUNTPOINT = '#!/bin/bash\n[ -e "${2:-$1}/.fake-mounted" ]\n'
_FAKE_LOG = '#!/bin/bash\necho "$(basename "$0") $*" >> "$FAKE_LOG"\n'


def _install_section() -> str:
    """The helper functions of the install script and its section 4b (the output folder), as one script text."""
    text = _read(_PODMAN / "install-podman.sh")
    funcs = text[text.index("say() {") : text.index("\n", text.index("have() {"))]
    section = text[text.index("# --- 4b.") : text.index("# --- 5. Configuration")]
    return funcs + "\n" + section


def _run_section(
    tmp_path: Path, *, dry: bool = False
) -> tuple[subprocess.CompletedProcess[str], dict[str, Path]]:
    paths = {
        "etc": tmp_path / "etc",
        "state": tmp_path / "etc" / "rollback.env",
        "fstab": tmp_path / "fstab",
        "out": tmp_path / "opt" / "data" / "output",
        "img": tmp_path / "hermes-output.img",
        "log": tmp_path / "calls.log",
    }
    paths["etc"].mkdir(exist_ok=True)
    paths["fstab"].touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, text in (
        ("install", _FAKE_INSTALL),
        ("mount", _FAKE_MOUNT),
        ("mountpoint", _FAKE_MOUNTPOINT),
        ("mkfs.ext4", _FAKE_LOG),
        ("chown", _FAKE_LOG),
        ("systemctl", _FAKE_LOG),
    ):
        (bin_dir / name).write_text(text, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    user = os.environ.get("USER") or "tester"
    script = tmp_path / "section.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"DRY={int(dry)}\nSB_USER={user}\nSTATE={paths['state']}\nFSTAB={paths['fstab']}\n"
        f"OUTPUT_DIR={paths['out']}\nOUTPUT_IMG={paths['img']}\nOUTPUT_SIZE=128M\n"
        + _install_section(),
        encoding="utf-8",
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": "/nonexistent",
        "FAKE_LOG": str(paths["log"]),
    }
    result = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, check=False, env=env
    )
    return result, paths


def _calls(paths: dict[str, Path]) -> str:
    return _read(paths["log"]) if paths["log"].exists() else ""


@pytest.fixture(params=[0o022, 0o002], ids=["umask022", "umask002"])
def _umask(request: pytest.FixtureRequest) -> Iterator[int]:
    """The test runs under both common umasks: the folder that the test (or `install -d`) makes differs by it."""
    old = os.umask(request.param)
    try:
        yield int(request.param)
    finally:
        os.umask(old)


@pytest.mark.usefixtures("_umask")
def test_the_install_section_makes_a_128_mb_loop_file_system_with_one_fstab_line(
    tmp_path: Path,
) -> None:
    out = tmp_path / "opt" / "data" / "output"
    out.mkdir(parents=True)  # an empty plain directory: the mount covers it
    # A state that forces the chown whatever the umask: mode 700 is not the owner:755 that the script wants. (Under
    # umask 022 the directory is 755 already and the owner is the test user, so the script would rightly skip the chown.)
    out.chmod(0o700)
    result, paths = _run_section(tmp_path)
    assert result.returncode == 0, result.stderr
    calls = _calls(paths)
    assert f"mkfs.ext4 -q -m 0 -L hsoutput {paths['img']}" in calls
    assert paths["img"].stat().st_size == 128 * 1024 * 1024
    assert oct(paths["img"].stat().st_mode & 0o777) == "0o600"
    fstab = _read(paths["fstab"]).splitlines()
    assert fstab == [f"{paths['img']} {paths['out']} ext4 {_FSTAB_OPTIONS} 0 2"]
    assert "x-systemd.before=docker.service" in fstab[0], (
        "mounted before Docker starts hermes (nofail does not order it)"
    )
    assert f"mount {paths['out']}" in calls
    user = os.environ.get("USER") or "tester"
    assert f"chown {user}:{user} {paths['out']}" in calls
    assert oct(paths["out"].stat().st_mode & 0o777) == "0o755", "hermes (uid 10001) reads as other"
    state = _read(paths["state"])
    assert "OUTPUT_IMG_CREATED=yes" in state and "OUTPUT_FSTAB_LINE_ADDED=yes" in state
    assert "OUTPUT_DIR_CREATED" not in state, (
        "the directory existed: the uninstall must not remove it"
    )


def test_the_install_section_records_a_directory_that_it_created(tmp_path: Path) -> None:
    result, paths = _run_section(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "OUTPUT_DIR_CREATED=yes" in _read(paths["state"])


@pytest.mark.usefixtures("_umask")
def test_a_second_run_changes_nothing(tmp_path: Path) -> None:
    first, paths = _run_section(tmp_path)
    assert first.returncode == 0, first.stderr
    state, fstab, img = (
        _read(paths["state"]),
        _read(paths["fstab"]),
        paths["img"].stat().st_mtime_ns,
    )
    paths["log"].write_text("", encoding="utf-8")
    second, paths = _run_section(tmp_path)
    assert second.returncode == 0, second.stderr
    calls = _calls(paths)
    for action in ("mkfs", "mount ", "install -d", "chown", "systemctl"):
        assert action not in calls, action
    assert _read(paths["fstab"]) == fstab and _read(paths["state"]) == state
    assert paths["img"].stat().st_mtime_ns == img


def test_the_install_section_refuses_a_plain_directory_with_files_and_changes_nothing(
    tmp_path: Path,
) -> None:
    out = tmp_path / "opt" / "data" / "output"
    out.mkdir(parents=True)
    (out / "left-over.png").write_bytes(b"x")
    result, paths = _run_section(tmp_path)
    assert result.returncode == 1
    assert "plain directory with files in it" in result.stderr
    assert not paths["img"].exists() and _read(paths["fstab"]) == ""
    for action in ("mkfs", "mount", "chown"):
        assert action not in _calls(paths), action
    assert (out / "left-over.png").exists(), "never touches the files"


def test_the_refusal_does_not_apply_to_a_directory_that_is_already_a_mount_point(
    tmp_path: Path,
) -> None:
    """The control for the refusal: a mounted folder with files is the normal state of a re-run."""
    out = tmp_path / "opt" / "data" / "output"
    out.mkdir(parents=True)
    (out / ".fake-mounted").touch()
    (out / "chart.png").write_bytes(b"x")
    result, _ = _run_section(tmp_path)
    assert result.returncode == 0, result.stderr


def test_the_install_section_in_dry_run_prints_every_step_and_changes_nothing(
    tmp_path: Path,
) -> None:
    result, paths = _run_section(tmp_path, dry=True)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    steps = [
        "+ record OUTPUT_IMG_CREATED=yes",
        f"+ truncate -s 128M {paths['img']}",
        f"+ mkfs.ext4 -q -m 0 -L hsoutput {paths['img']}",
        f"+ append to {paths['fstab']}: {paths['img']} {paths['out']} ext4 {_FSTAB_OPTIONS} 0 2",
        f"+ mount {paths['out']}",
        "+ chown ",
        f"+ chmod 755 {paths['out']}",
    ]
    last = -1
    for step in steps:
        assert step in out, step
        assert out.index(step) > last, f"out of order: {step}"
        last = out.index(step)
    assert not paths["img"].exists() and _read(paths["fstab"]) == "" and not paths["state"].exists()
    assert _calls(paths) == ""


def test_the_real_install_script_dry_run_names_the_output_section_between_store_and_files(
    tmp_path: Path,
) -> None:
    result = subprocess.run(
        ["bash", str(_PODMAN / "install-podman.sh"), "--dry-run", "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ["PATH"], "HOME": "/nonexistent"},
    )
    if result.returncode != 0 and "plain directory with files in it" in result.stderr:
        pytest.skip("this host has files in a plain /opt/data/output: the refusal under test")
    assert result.returncode == 0, result.stderr
    assert result.stdout.index("== home and store") < result.stdout.index(
        f"== output folder {_OUT}"
    )
    assert result.stdout.index(f"== output folder {_OUT}") < result.stdout.index("== files")
    assert "hermes-output-prune.timer" in result.stdout


def test_the_prune_units_are_installed_enabled_and_removed_by_the_scripts() -> None:
    install = _read(_PODMAN / "install-podman.sh")
    assert "hermes-output-prune.service hermes-output-prune.timer" in install
    assert (
        "enable --now hermes-podman-check.timer hermes-podman-canary.timer hermes-output-prune.timer"
        in install
    )
    uninstall = _read(_PODMAN / "uninstall-podman.sh")
    for name in ("hermes-output-prune.service", "hermes-output-prune.timer"):
        assert name in uninstall


def test_a_change_to_the_prune_units_alone_does_not_restart_the_sandbox_runtime() -> None:
    """`changed=1` makes the install script restart hermes-podman.service, which stops every sandbox."""
    install = _read(_PODMAN / "install-podman.sh")
    runtime_loop = install[
        install.index("for u in hermes-podman.socket") : install.index(
            "# The prune units run on their own"
        )
    ]
    assert "hermes-output-prune" not in runtime_loop and "changed=1" in runtime_loop
    start = install.index("for u in hermes-output-prune.service")
    prune_loop = install[start : install.index("done", start)]
    assert "hermes-output-prune.timer" in prune_loop and "changed" not in prune_loop
    assert "install -m 644" in prune_loop


# ---------------------------------------------------------------- the daily prune


def _prune_problems(service: dict[str, list[str]], timer: dict[str, list[str]]) -> list[str]:
    """What is wrong with the prune: who runs it, where it may write, whether it stays on the file system."""
    problems = []
    if service.get("Service/User") != ["hermes-sandbox"]:
        problems.append("it must run as the sandbox user, not as root")
    if service.get("Service/ProtectSystem") != ["strict"] or service.get(
        "Service/ReadWritePaths"
    ) != [_OUT]:
        problems.append("it may write only the folder")
    if service.get("Unit/ConditionPathIsMountPoint") != [_OUT]:
        problems.append("it must be skipped when the folder is not a mount point")
    lines = service.get("Service/ExecStart", [])
    if not lines or any(not c.startswith("-") for c in lines):
        problems.append(
            "one entry that the user cannot remove must not fail the unit or skip the second pass (leading -)"
        )
    commands = [c.removeprefix("-") for c in lines]
    if not commands or any(f"/usr/bin/find {_OUT} -xdev " not in c for c in commands):
        problems.append("every find needs -xdev")
    if len(commands) != 2 or "-mtime +13 " not in commands[0]:
        problems.append(
            "the file pass needs -mtime +13: 14 days or more, so that 'older than 14 days' is true"
        )
    if len(commands) == 2 and "-mtime" in commands[1]:
        problems.append(
            "the directory pass must not test the time: deleting a file sets the mtime of its directory"
        )
    if any(f"-path {_OUT}/lost+found -prune" not in c for c in commands):
        problems.append("lost+found is not readable by the sandbox user and must be pruned")
    if timer.get("Timer/OnCalendar") != ["daily"]:
        problems.append("a daily timer")
    return problems


def test_the_prune_runs_as_the_sandbox_user_with_xdev_on_a_daily_timer() -> None:
    service, timer = _unit("hermes-output-prune.service"), _unit("hermes-output-prune.timer")
    assert _prune_problems(service, timer) == []
    assert service["Service/Type"] == ["oneshot"]
    assert service["Service/PrivateNetwork"] == ["yes"]
    assert service["Service/NoNewPrivileges"] == ["yes"]
    assert timer["Timer/Persistent"] == ["true"]
    assert timer["Install/WantedBy"] == ["timers.target"]


def test_seeded_negative_the_prune_check_flags_root_a_missing_xdev_and_a_weekly_timer() -> None:
    service, timer = _unit("hermes-output-prune.service"), _unit("hermes-output-prune.timer")
    assert _prune_problems(service, timer) == []  # the control
    as_root = {**service, "Service/User": ["root"]}
    assert "it must run as the sandbox user, not as root" in _prune_problems(as_root, timer)
    no_xdev = {
        **service,
        "Service/ExecStart": [c.replace(" -xdev", "") for c in service["Service/ExecStart"]],
    }
    assert "every find needs -xdev" in _prune_problems(no_xdev, timer)
    no_mount = {k: v for k, v in service.items() if k != "Unit/ConditionPathIsMountPoint"}
    assert any("mount point" in p for p in _prune_problems(no_mount, timer))
    assert "a daily timer" in _prune_problems(service, {**timer, "Timer/OnCalendar": ["weekly"]})
    no_dash = {
        **service,
        "Service/ExecStart": [c.removeprefix("-") for c in service["Service/ExecStart"]],
    }
    assert any("leading -" in p for p in _prune_problems(no_dash, timer))
    fifteen = {
        **service,
        "Service/ExecStart": [
            c.replace("-mtime +13", "-mtime +14") for c in service["Service/ExecStart"]
        ],
    }
    assert any("+13" in p for p in _prune_problems(fifteen, timer))
    timed_dirs = {
        **service,
        "Service/ExecStart": [
            service["Service/ExecStart"][0],
            service["Service/ExecStart"][1] + " -mtime +13",
        ],
    }
    assert any("directory pass" in p for p in _prune_problems(timed_dirs, timer))


def _age(path: Path, days: float) -> None:
    then = time.time() - days * 86400
    os.utime(path, (then, then), follow_symlinks=False)


def _run_prune(folder: Path) -> list[subprocess.CompletedProcess[str]]:
    """Run each ExecStart line of the unit, with the real `find`, against `folder`."""
    results = []
    for line in _unit("hermes-output-prune.service")["Service/ExecStart"]:
        # systemd: a leading `-` means "a failure of this line is not a failure of the unit"; the exit code is still returned.
        argv = shlex.split(line.removeprefix("-").replace(_OUT, str(folder)))
        results.append(subprocess.run(argv, capture_output=True, text=True, check=False))
    return results


def test_the_prune_deletes_old_files_and_links_and_empty_directories_and_keeps_the_rest(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "output"
    folder.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("must stay", encoding="utf-8")
    old_file, new_file = folder / "old.png", folder / "new.png"
    old_file.write_bytes(b"x")
    new_file.write_bytes(b"x")
    old_link = folder / "old-link.png"
    old_link.symlink_to(outside)
    old_dir, kept_dir, new_dir = folder / "old-empty", folder / "has-new-file", folder / "new-empty"
    for d in (old_dir, kept_dir, new_dir):
        d.mkdir()
    # A directory that held an old file: deleting the file sets its mtime to now. It must go in the same run.
    emptied = folder / "emptied-today"
    emptied.mkdir()
    (emptied / "old.png").write_bytes(b"x")
    _age(emptied / "old.png", 14.5)
    (kept_dir / "chart.png").write_bytes(b"x")
    # lost+found of a fresh ext4: root-owned, mode 700. The sandbox user cannot read it.
    lost = folder / "lost+found"
    lost.mkdir()
    lost.chmod(0)
    for path in (old_file, old_link, old_dir):
        _age(path, 15)
    _age(new_file, 13.5)
    boundary = folder / "just-over.png"
    boundary.write_bytes(b"x")
    _age(boundary, 14.5)
    try:
        results = _run_prune(folder)
        assert [r.returncode for r in results] == [0, 0], [r.stderr for r in results]
        assert not old_file.exists() and not old_link.is_symlink(), "an old file and an old link go"
        assert outside.read_text(encoding="utf-8") == "must stay", (
            "a link is removed, never followed"
        )
        assert not boundary.exists(), "a file of 14.5 days is older than 14 days"
        assert new_file.exists(), "a file of 13.5 days stays"
        assert not old_dir.exists() and not emptied.exists(), (
            "an empty directory goes, whatever its mtime"
        )
        assert not new_dir.exists(), "an empty directory of today goes too: it holds nothing"
        assert kept_dir.exists()
        assert (kept_dir / "chart.png").exists()
        assert lost.exists(), "lost+found is never touched, and its mode does not fail the unit"
    finally:
        lost.chmod(0o700)


def test_one_directory_that_the_user_cannot_empty_does_not_stop_the_rest_of_the_prune(
    tmp_path: Path,
) -> None:
    """A directory of mode 555, one of mode 0 (or one that a subuid of the sandbox made) makes `find` exit 1."""
    if os.geteuid() == 0:
        pytest.skip("root removes a file in a mode 555 directory")
    folder = tmp_path / "output"
    folder.mkdir()
    locked, readonly = folder / "locked", folder / "readonly"
    locked.mkdir()
    readonly.mkdir()
    (readonly / "old.png").write_bytes(b"x")
    _age(readonly / "old.png", 20)
    plain_old, later = folder / "a-old.png", folder / "z-old.png"
    sub = folder / "sub"
    sub.mkdir()
    for f in (plain_old, later, sub / "old.png"):
        f.write_bytes(b"x")
        _age(f, 20)
    empty_dir = folder / "zz-empty-dir"
    empty_dir.mkdir()
    readonly.chmod(0o555)
    locked.chmod(0)
    try:
        results = _run_prune(folder)
        assert results[0].returncode == 1, (
            "the premise: the first pass fails, so a unit without `-` would stop here"
        )
        assert not plain_old.exists() and not later.exists() and not (sub / "old.png").exists(), (
            "find went on after the error: files before and after the bad entry are gone"
        )
        assert not empty_dir.exists(), "the second pass ran"
        assert (readonly / "old.png").exists(), (
            "what the user may not remove stays (no root, no force)"
        )
    finally:
        readonly.chmod(0o755)
        locked.chmod(0o755)


def test_the_naive_prune_fails_on_lost_and_found_so_that_the_prune_flag_is_needed(
    tmp_path: Path,
) -> None:
    """The control: without `-prune` for lost+found the same tree makes find exit 1 (skipped as root, who reads it)."""
    if os.geteuid() == 0:
        pytest.skip("root can read a mode 0 directory")
    folder = tmp_path / "output"
    folder.mkdir()
    lost = folder / "lost+found"
    lost.mkdir()
    lost.chmod(0)
    try:
        naive = subprocess.run(
            ["/usr/bin/find", str(folder), "-xdev", "-mindepth", "1", "-mtime", "+14", "-delete"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert naive.returncode == 1
    finally:
        lost.chmod(0o700)


# ---------------------------------------------------------------- the unit and the check


def test_the_service_unit_writes_one_folder_of_opt_data_and_needs_its_mount() -> None:
    unit = _unit("hermes-podman.service")
    assert unit["Unit/RequiresMountsFor"] == ["/var/lib/hermes-sandbox/data", _OUT]
    assert unit["Unit/AssertPathIsMountPoint"] == ["/var/lib/hermes-sandbox/data", _OUT]
    assert unit["Service/ReadWritePaths"] == ["/var/lib/hermes-sandbox/data", _OUT]
    assert unit["Service/BindReadOnlyPaths"] == ["-/opt/data"], (
        "the rest of /opt/data stays read-only"
    )


# ---------------------------------------------------------------- the media plugin is gone


def test_nothing_of_the_media_plugin_is_left() -> None:
    assert not (_HERMES / "plugins").exists()
    assert not (_ROOT / "tests" / "scripts" / "test_hermes_sandbox_media_plugin.py").exists()
    assert not (_ROOT / "tests" / "scripts" / "hermes_sandbox_media_probe.py").exists()
    needle = "seshat" + "-sandbox-media"
    for path in (
        _HERMES / "Dockerfile.hermes",
        _HERMES / "config.yaml",
        _HERMES / "check-bump.py",
        _HERMES / "README.md",
        _ROOT / "config" / "third_party_inventory.yaml",
    ):
        text = _read(path)
        assert needle not in text and needle.replace("-", "_") not in text, path.name
    assert "plugins" not in yaml.safe_load(_read(_HERMES / "config.yaml")), "no plugin is enabled"
    # FRE-1856 bakes the Hindsight memory plugin into plugins/memory/hindsight; no other plugin path may appear.
    # Only the folder of that one plugin (and the Hermes loader file that the comment names) may appear.
    dockerfile = re.sub(
        r"plugins/memory/(hindsight\b|__init__\.py)", "", _read(_HERMES / "Dockerfile.hermes")
    )
    assert "plugins/" not in dockerfile


# ---------------------------------------------------------------- the model learns about /output, and the docs


def test_the_soul_file_tells_the_model_to_write_shown_files_to_output() -> None:
    soul = _read(_HERMES / "SOUL.md")
    for needle in (
        "`/output`",
        "MEDIA:/output/<name>",
        '::preview{file="/output/<name>"}',
        "14 days",
    ):
        assert needle in soul, needle
    assert "keep nothing private" in soul, "every session can read the folder"


def test_the_soul_file_puts_the_preview_in_the_final_reply_after_every_tool_call() -> None:
    """The Webapp folds a settled turn up to its last tool call (FRE-1876, live 2026-12-16).

    A memory call after `::preview` hid a working page in the "Worked for" line
    (apps/desktop/src/components/assistant-ui/thread/turn-work-fold.tsx:10-23 in the v1.0.3 image).
    """
    soul = _read(_HERMES / "SOUL.md")
    assert "in your final reply, and make no tool call after it, not even a memory call" in soul


def test_the_soul_file_sends_the_file_tools_to_workspace_and_copies_to_output() -> None:
    """`write_file` refuses `/output` (HERMES_WRITE_SAFE_ROOT=/workspace, FRE-1839).

    A direct write to `/output` failed and left a "File-mutation verifier" warning in the reply (live 2026-12-16).
    """
    soul = _read(_HERMES / "SOUL.md")
    assert "may write only in `/workspace`" in soul
    assert "to `/output` with `cp` in `terminal`" in soul


def test_the_readme_states_the_cost_the_shared_folder_and_the_paths_of_signal_cli() -> None:
    readme = _read(_HERMES / "README.md")
    assert "## Sandbox output folder (FRE-1848)" in readme
    section = readme[readme.index("## Sandbox output folder (FRE-1848)") :]
    section = section[: section.index("\n## ", 5)]
    for needle in (
        "approval",  # the cost: a host path makes the sandbox not isolated
        "_docker_has_host_access",
        "rm -rf",
        "shared by every sandbox",  # the folder is shared
        "-32603",  # signal-cli needs the same path
        "/opt/data/output",
        "hermes-output-prune",
        "install-podman.sh",
        "Rollback",
    ):
        assert needle in section, needle
    for needle in (
        "rslave",
        "x-systemd.before=docker.service",
        "sees another file system",
        "recreate `hermes` and `hermes-signal`",
    ):
        assert needle in readme, needle
    # Deploy order: the stack stops BEFORE the install script runs, so no old-config sandbox is reused, and it comes up after.
    order = readme[readme.index("### Deploy order (master)") :]
    order = order[: order.index("### Rollback")]
    stop = order.index("docker compose -p hermes stop hermes hermes-signal")
    install = order.index("install-podman.sh --dry-run")
    recreate = order.index("up -d --force-recreate --no-deps hermes hermes-signal")
    assert stop < install < recreate
    # The signal-cli table lists the fourth directory, and the old "keep /opt/data unused" text names the exception.
    signal_table = readme[readme.index("## Attachments and the signal-cli log") :]
    assert "| `/opt/data/output` |" in signal_table[: signal_table.index("**Limit: legacy")]
    assert "except `/opt/data/output`" in readme


# ---------------------------------------------------------------- inside the Hermes image (opt-in)

_OPT_IN = "SESHAT_HERMES_IMAGE_TESTS"
_IMAGE = "seshat-hermes:1.0.3"


def _have_image() -> bool:
    if os.environ.get(_OPT_IN) != "1" or shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "image", "inspect", _IMAGE], capture_output=True, check=False, timeout=60
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return probe.returncode == 0


needs_image = pytest.mark.skipif(
    not _have_image(),
    reason=f"set {_OPT_IN}=1, with Docker and the Hermes image local (no pull), to run the image tests",
)


def _check_bump(config: Path) -> subprocess.CompletedProcess[str]:
    """`check-bump.py` in the Hermes image with `config` as config.yaml: the command of README, "Hermes version bump"."""
    return subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none", "--tmpfs", "/h:rw,mode=755",
            "-v", f"{config}:/seed/config.yaml:ro",
            "-v", f"{_HERMES / 'managed-config.yaml'}:/m/config.yaml:ro", "-e", "HERMES_MANAGED_DIR=/m",
            "-v", f"{_HERMES / 'check-bump.py'}:/check-bump.py:ro", "-e", "HERMES_HOME=/h",
            "--entrypoint", "/bin/sh", _IMAGE,
            "-c", "cp /seed/config.yaml /h/config.yaml && cd /opt/hermes && /opt/hermes/.venv/bin/python /check-bump.py",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )  # fmt: skip


@needs_image
def test_check_bump_passes_with_the_real_config_and_fails_without_the_output_volume(
    tmp_path: Path,
) -> None:
    good = _check_bump(_HERMES / "config.yaml")
    assert good.returncode == 0, "\n".join(
        ln for ln in good.stdout.splitlines() if ln.startswith("FAIL")
    )
    assert "ok   Hermes translates /output/chart.png to the file in the folder" in good.stdout
    assert (
        "ok   seeded negative: a config without the /output volume does not translate"
        in good.stdout
    )
    config = _read(_HERMES / "config.yaml")
    assert config.count(', "/opt/data/output:/output"]') == 1
    bad_file = tmp_path / "config-without-the-volume.yaml"
    bad_file.write_text(config.replace(', "/opt/data/output:/output"]', "]"), encoding="utf-8")
    bad = _check_bump(bad_file)
    assert bad.returncode == 1
    fails = [ln for ln in bad.stdout.splitlines() if ln.startswith("FAIL")]
    assert any("Hermes translates /output/chart.png" in ln for ln in fails), fails
    assert any("mounts the host folder /opt/data/output" in ln for ln in fails), fails
