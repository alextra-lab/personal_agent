"""Check a Hermes image against docker/hermes/config.yaml. Run it before and after a version bump.

It runs INSIDE the Hermes image, offline, with fake values only. It prints names and counts, never a
value. It exits with status 1 when a check fails. See docker/hermes/README.md, "Hermes version bump".

The exact command is in the README.

Checks:
1. Every toolset that the image registers a tool for is either allowed (the Signal platform list) or
   denied (`agent.disabled_toolsets`). A toolset that the new version adds fails here, and a person
   must decide. (tests/scripts/test_hermes_signal.py pins the v1.0.3 list as a constant. It cannot see
   a new image: this script can.)
2. A scheduled job that names every toolset it can still gets no tool from a denied toolset. (No Docker socket here, so the terminal tool is
   off in this run, and the memory tool shows that the instrument sees tools.)
3. The names of the secrets that write-env.sh writes are refused for sandbox passthrough (Hermes' own
   name rules). A control name must be accepted, or the instrument is broken.
4. The tools of every allowed toolset are exactly the pinned table `PINNED_TOOLS`. A new or renamed
   tool fails, and a cron job gets no tool outside the table.
5. `cron.max_parallel_jobs` resolves to 1 (one scheduled job, so one job sandbox, at a time).
6. The directories from which Hermes may send a file (the media delivery cache subdirectories) are
   the six that docker-compose.yml was written for, and on an empty home the three that `hermes-signal`
   mounts resolve to `cache/{documents,images,audio}`. A populated legacy directory (`document_cache`,
   `image_cache`, `audio_cache`) would win over them, and a profile has its own caches. The check proves the
   legacy rule (a control), so the live check in the README (no legacy directory, no
   profile) is needed.
7. The read-only bind sources that Hermes adds to every sandbox (FRE-1841) are exactly the 14 pinned
   directories of `/opt/data`. The sandbox runtime (Podman) never creates a bind source: a new
   directory makes the sandbox fail to start until a person creates it on the host (README, "Podman
   sandbox runtime").
8. `find_docker()` returns `/usr/bin/docker`, and the CLI is major version 26 (the Docker-compatible API
   of Podman 5.4 covers 1.24 to 1.41, and a newer CLI may refuse it).
9. The subcommands and flags that `DockerEnvironment` builds (a create and a cleanup against a fake CLI that
   logs its arguments) are exactly the pinned sets. A new flag fails here: a person tests it against Podman.
"""

# mypy: disable-error-code="import-not-found"
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile

FAKE_SECRET_NAMES = [
    "EXA_API_KEY",
    "BRAVE_SEARCH_API_KEY",
    "SIGNAL_ACCOUNT",
    "SIGNAL_ALLOWED_USERS",
]
# The tools of every ALLOWED toolset in Hermes v1.0.3 (measured in the image with tools.registry,
# 2026-12-13). A new or renamed tool fails check 4: a person must read it and decide. Update this
# table in the same change as `_V103_TOOLSETS` in tests/scripts/test_hermes_signal.py.
PINNED_TOOLS: dict[str, set[str]] = {
    "clarify": {"clarify"},
    "cronjob": {"cronjob_manage"},
    "file": {"patch", "read_file", "search_files", "write_file"},
    "memory": {"memory"},
    "session_search": {"session_search"},
    "skills": {"skill_manage", "skill_view", "skills_list"},
    "terminal": {"process_manage", "terminal"},
    "todo": {"todo_list"},
    "web": {"web_extract", "web_search"},
}
# The media delivery cache subdirectories of Hermes v1.0.3 (gateway/platforms/base.py
# _MEDIA_DELIVERY_CACHE_SUBDIRS). A new one fails check 6: add it to the mounts of hermes-signal or disable
# the toolset that feeds it, and update this set and `_SEND_SUBPATHS` in tests/scripts/test_hermes_signal.py.
DELIVERY_SUBDIRS = {"images", "audio", "videos", "documents", "screenshots", "generated"}
# Tools that Hermes adds to every run outside the toolsets (the lazy MCP tool loader).
META_TOOLS = {"tool_call", "tool_describe", "tool_search"}
CONTROL_NAME = "PROBE_PLAIN_VALUE"  # Hermes does not know it: passthrough must accept it
# The 14 read-only bind sources of every sandbox, relative to the Hermes home (= `/opt/data` on the host), as
# `get_skills_directory_mount()` and `get_cache_directory_mounts()` return them on an empty home (v1.0.3).
RO_BIND_SOURCES = {
    "skills",
    "attachments",
    "composer-pastes",
    "images",
    "cache/audio",
    "cache/delegation",
    "cache/documents",
    "cache/generated",
    "cache/images",
    "cache/pruned",
    "cache/screenshots",
    "cache/spillover",
    "cache/videos",
    "cache/web",
}
# What `DockerEnvironment` runs against the CLI for a create (measured with v1.0.3, FRE-1841).
SUBCOMMANDS = {"version", "run", "image", "exec"}
PROBE_FLAGS = {"--rm", "--cpus", "--memory", "--pids-limit"}
SANDBOX_FLAGS = {
    "-d", "--init", "--name", "--label", "-w", "--cap-drop", "--cap-add", "--tmpfs", "--security-opt",
    "--cpus", "--memory", "--pids-limit", "--shm-size", "--network=none", "-v", "--read-only",
}  # fmt: skip
SANDBOX_CAPS = {"DAC_OVERRIDE", "CHOWN", "FOWNER", "SETUID", "SETGID"}
SANDBOX_IMAGE = "localhost/check-bump:probe"
# A fake CLI: it logs each call as one JSON line and answers just enough for a create and a cleanup.
FAKE_CLI = """#!/opt/hermes/.venv/bin/python
import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_CLI_LOG"], "a") as f:
    f.write(json.dumps(a[:3] if a[:1] == ["exec"] else a) + "\\n")
if a[:1] == ["version"]:
    print("26.1.5")
elif a[:2] == ["image", "inspect"]:
    print("null" if "Entrypoint" in " ".join(a) else "sha256:" + "0" * 64)
elif a[:1] == ["run"] and "-d" in a:
    print("1" * 64)
elif a[:1] == ["exec"]:
    sys.exit(1)
"""

failures: list[str] = []


def check(ok: bool, text: str) -> None:
    """Print one result line and remember a failure."""
    print(("ok   " if ok else "FAIL ") + text)
    if not ok:
        failures.append(text)


def main() -> None:
    """Run the three checks."""
    import model_tools
    from cron.scheduler import (
        _resolve_cron_disabled_toolsets,
        _resolve_cron_enabled_toolsets,
        _resolve_max_parallel_workers,
    )
    from hermes_cli.config import load_config
    from terminal_backends.env_passthrough import register_env_passthrough
    from tools.registry import registry
    from tools.schemas import get_tool_definitions

    cfg = load_config()
    model_tools.get_tool_definitions(enabled_toolsets=["terminal"], quiet_mode=True)  # loads tools
    by_toolset: dict[str, set[str]] = {}
    for name in registry.get_all_tool_names():
        by_toolset.setdefault(str(registry.get_toolset_for_tool(name)), set()).add(name)

    allowed = set(cfg["platform_toolsets"]["signal"])
    cron = set(cfg["platform_toolsets"]["cron"])
    disabled = set(cfg["agent"]["disabled_toolsets"])
    registered = set(by_toolset)

    # 1. every registered toolset is classified
    unclassified = sorted(registered - allowed - disabled)
    check(
        not unclassified,
        f"every registered toolset is allowed or denied (unclassified: {unclassified})",
    )
    check(allowed.isdisjoint(disabled), "no toolset is both allowed and denied")
    check(cron <= allowed, "the cron list holds nothing that the Signal list lacks")
    gone = sorted((allowed | disabled) - registered - {"cronjob", "clarify"})
    print(f"info {len(registered)} toolsets registered; config names without a tool: {gone}")

    # 2. a cron job cannot widen its toolsets past the denylist
    denied_tools = {t for ts in disabled for t in by_toolset.get(ts, set())}
    disabled_resolved = _resolve_cron_disabled_toolsets(cfg)
    attack = sorted(registered | {"hermes-cron", "hermes-cli", "hermes-signal"})
    job = _resolve_cron_enabled_toolsets({"enabled_toolsets": attack}, cfg)
    got = {
        d["function"]["name"]
        for d in get_tool_definitions(
            enabled_toolsets=job, disabled_toolsets=disabled_resolved, quiet_mode=True
        )
    }
    check(
        not (got & denied_tools),
        f"a job that names every toolset gets no denied tool ({sorted(got & denied_tools)})",
    )
    check("memory" in got, "the same job still has the memory tool (the instrument sees tools)")
    control = {
        d["function"]["name"]
        for d in get_tool_definitions(
            enabled_toolsets=job,
            disabled_toolsets=["cronjob", "messaging", "clarify"],
            quiet_mode=True,
        )
    }
    check(
        bool(control & denied_tools),
        "control: without the denylist the same job does get denied tools",
    )

    # 4. the tools of the allowed toolsets are exactly the pinned ones (no new or renamed tool)
    check(
        allowed == set(PINNED_TOOLS),
        f"the pinned table covers exactly the allowed toolsets ({sorted(allowed ^ set(PINNED_TOOLS))})",
    )
    for toolset in sorted(allowed):
        have = by_toolset.get(toolset, set())
        want = PINNED_TOOLS.get(toolset, set())
        check(
            have == want,
            f"toolset {toolset}: new {sorted(have - want)}, missing or renamed {sorted(want - have)}",
        )
    pinned_all = set().union(*PINNED_TOOLS.values()) | META_TOOLS
    check(
        not (got - pinned_all),
        f"a cron job gets no tool outside the pinned table ({sorted(got - pinned_all)})",
    )

    # 5. one scheduled job at a time
    check(_resolve_max_parallel_workers() == 1, "cron.max_parallel_jobs resolves to 1")

    # 3. the secret names are not passed to the sandbox
    refused = register_env_passthrough(FAKE_SECRET_NAMES)
    check(
        sorted(refused) == sorted(FAKE_SECRET_NAMES),
        f"passthrough refuses every secret name (accepted: {sorted(set(FAKE_SECRET_NAMES) - set(refused))})",
    )
    check(register_env_passthrough([CONTROL_NAME]) == [], "control: a plain name is accepted")

    # 7, 8, 9. the sandbox runtime (Podman): bind sources, CLI, and the calls that Hermes makes
    from hermes_constants import get_hermes_home
    from terminal_backends import credential_files as cf
    from terminal_backends import docker as hermes_docker

    home = get_hermes_home()
    sources = {
        m["host_path"][len(str(home)) + 1 :]
        for m in cf.get_skills_directory_mount() + cf.get_cache_directory_mounts()
    }
    check(
        sources == RO_BIND_SOURCES,
        f"the read-only bind sources are the pinned 14 (new {sorted(sources - RO_BIND_SOURCES)}, "
        f"gone {sorted(RO_BIND_SOURCES - sources)}): create a new one on the host as root, mode 755",
    )

    os.environ.pop("HERMES_DOCKER_BINARY", None)
    hermes_docker._docker_executable = None
    cli = hermes_docker.find_docker()
    check(cli == "/usr/bin/docker", f"find_docker() returns /usr/bin/docker ({cli})")
    version = subprocess.run(
        [str(cli), "--version"], capture_output=True, text=True, check=False
    ).stdout
    check(
        version.startswith("Docker version 26."),
        f"the docker CLI is major version 26 ({version.strip()[:20]})",
    )

    tmp = tempfile.mkdtemp()
    fake = os.path.join(tmp, "docker")
    with open(fake, "w", encoding="utf-8") as fh:
        fh.write(FAKE_CLI)
    os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
    log = os.path.join(tmp, "calls.jsonl")
    os.environ["HERMES_DOCKER_BINARY"] = fake
    os.environ["FAKE_CLI_LOG"] = log
    hermes_docker._docker_executable = None
    env = hermes_docker.DockerEnvironment(
        image=SANDBOX_IMAGE,
        cwd="/workspace",
        timeout=10,
        cpu=1,
        memory=1024,
        disk=0,
        persistent_filesystem=False,
        task_id="check-bump",
        volumes=["seshat_hermes_scratch:/workspace"],
        network=False,
        extra_args=["--read-only", "--cpus", "1", "--memory", "1024m", "--pids-limit", "2048"],
        persist_across_processes=False,
    )
    env.cleanup(force_remove=True)
    calls = [json.loads(line) for line in open(log, encoding="utf-8")]
    seen = {c[0] for c in calls}
    check(
        seen == SUBCOMMANDS,
        f"the subcommands are the pinned set (new {sorted(seen - SUBCOMMANDS)}, gone {sorted(SUBCOMMANDS - seen)})",
    )
    runs = [c for c in calls if c[0] == "run"]
    probe = [c for c in runs if "-d" not in c]
    sandbox = [c for c in runs if "-d" in c]
    check(
        len(probe) == 1 and len(sandbox) == 1,
        f"one limit probe and one sandbox start ({len(probe)}, {len(sandbox)})",
    )

    def flags_of(argv: list[str]) -> set[str]:
        head = argv[: argv.index(SANDBOX_IMAGE)]
        return {t for t in head if t.startswith("-") and not t.startswith("-v/")}

    if probe and sandbox:
        check(
            flags_of(probe[0]) == PROBE_FLAGS,
            f"the limit probe flags are pinned ({sorted(flags_of(probe[0]))})",
        )
        sb = sandbox[0]
        check(
            flags_of(sb) == SANDBOX_FLAGS,
            f"the sandbox flags are pinned (new {sorted(flags_of(sb) - SANDBOX_FLAGS)}, gone {sorted(SANDBOX_FLAGS - flags_of(sb))})",
        )
        caps = {sb[i + 1] for i, t in enumerate(sb) if t == "--cap-add"}
        check(caps == SANDBOX_CAPS, f"the added capabilities are the pinned five ({sorted(caps)})")
        check(
            sb[sb.index("--cap-drop") + 1] == "ALL" and "no-new-privileges" in sb,
            "cap-drop ALL and no-new-privileges are set",
        )
        # Hermes' own flags come first and ours last, so the last repeated flag wins (config.yaml).
        for flag, value in (("--cpus", "1"), ("--memory", "1024m"), ("--pids-limit", "2048")):
            last = len(sb) - 1 - sb[::-1].index(flag)
            check(
                sb[last + 1] == value,
                f"the last {flag} of the sandbox start is {value} ({sb[last + 1]})",
            )

    # 6. the directories from which a file can be sent
    from gateway.platforms import base
    from hermes_constants import get_hermes_dir, get_hermes_home

    check(
        set(base._MEDIA_DELIVERY_CACHE_SUBDIRS) == DELIVERY_SUBDIRS,
        f"the delivery cache subdirectories are the pinned six ({sorted(set(base._MEDIA_DELIVERY_CACHE_SUBDIRS) ^ DELIVERY_SUBDIRS)})",
    )
    home = get_hermes_home()
    for new, old in (
        ("cache/documents", "document_cache"),
        ("cache/images", "image_cache"),
        ("cache/audio", "audio_cache"),
    ):
        check(get_hermes_dir(new, old) == home / new, f"on an empty home {old} resolves to {new}")
    legacy = home / "document_cache"
    legacy.mkdir()
    (legacy / "x").write_text("x")
    check(
        get_hermes_dir("cache/documents", "document_cache") == legacy,
        "control: a populated legacy directory wins over the new path (the live check is needed)",
    )

    print(f"{'FAILED' if failures else 'PASSED'}: {len(failures)} failure(s)")
    sys.exit(1 if failures else 0)


main()
