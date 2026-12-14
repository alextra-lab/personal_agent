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
10. The Webapp (FRE-1842). The Webapp chat reads `platform_toolsets.cli`: it equals the Signal list, and
   it holds no denied toolset. The managed overlay (`managed-config.yaml`, which the README command mounts
   as HERMES_MANAGED_DIR) wins over a hostile user config (`terminal.backend: local`, an empty
   `agent.disabled_toolsets`, every toolset in `cli`, and `TERMINAL_ENV=local` in the user `.env`), read through
   Hermes' own `load_hermes_dotenv`, the `terminal.*` bridge and `load_config`. A control: with no overlay the
   same files give a local backend, so the check can fail.
11. Charts from the sandbox (FRE-1843). On Signal, a `MEDIA:` file in the sandbox is copied out into the document
   cache that `hermes-signal` mounts (a stub sandbox; a denied path and a missing file are refused). In the
   Webapp, the same path has no host path with the named scratch volume (a finding, with a control that
   translates a host mount). The `desktop` prompt hint still offers `MEDIA:` and `::preview{file=...}`, and the
   widget frame policy still lets a widget run inline scripts and load outside scripts (else a charting library
   must go into the sandbox image).
12. The sandbox media plugin (FRE-1848). The hook `transform_llm_output` exists and the turn finalizer fires it. The Webapp
   backend sends `response_transformed` and the shipped Webapp bundle reads it. Every Hermes name that the plugin imports
   exists. The Webapp names its turns `desktop`. The Webapp file routes read `cache/documents`, where
   `fetch_remote_media` puts its copy. When the plugin is in the image, it loads from the `plugins` block of
   `config.yaml` and registers the hook without `hold_stream`. A failure here means: read the plugin, or remove it when
   upstream has closed the gap (README, "Sandbox media plugin (FRE-1848)").
"""

# mypy: disable-error-code="import-not-found"
from __future__ import annotations

import json
import os
import shutil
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
SUBCOMMANDS = {"version", "run", "image", "exec", "stop", "rm", "ps", "inspect"}
PROBE_FLAGS = {"--rm", "--cpus", "--memory", "--pids-limit"}
SANDBOX_FLAGS = {
    "-d", "--init", "--name", "--label", "-w", "--cap-drop", "--cap-add", "--tmpfs", "--security-opt",
    "--cpus", "--memory", "--pids-limit", "--shm-size", "--network=none", "-v", "--read-only",
}  # fmt: skip
SANDBOX_CAPS = {"DAC_OVERRIDE", "CHOWN", "FOWNER", "SETUID", "SETGID"}
LIMIT_FLAGS = ("--cpus", "--memory", "--pids-limit")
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
elif a[:1] == ["run"] and "-d" not in a:
    sys.exit(int(os.environ.get("FAKE_PROBE_EXIT", "0")))
elif a[:1] == ["run"]:
    print("1" * 64)
elif a[:1] == ["ps"]:
    if os.environ.get("FAKE_REUSE") == "1":
        print("1" * 64 + "\\trunning")
elif a[:1] == ["inspect"]:
    text = " ".join(a)
    if "Config.Image" in text:
        print(os.environ["FAKE_REPORTED_IMAGE"])
    elif "NetworkMode" in text:
        print("none")
    else:
        print("[]")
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
    plugins_cfg = dict(
        cfg.get("plugins") or {}
    )  # check 10 rewrites the user config: keep this for check 12
    model_tools.get_tool_definitions(enabled_toolsets=["terminal"], quiet_mode=True)  # loads tools
    by_toolset: dict[str, set[str]] = {}
    for name in registry.get_all_tool_names():
        by_toolset.setdefault(str(registry.get_toolset_for_tool(name)), set()).add(name)

    allowed = set(cfg["platform_toolsets"]["signal"])
    cron = set(cfg["platform_toolsets"]["cron"])
    webapp = set(cfg["platform_toolsets"]["cli"])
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
    if cli:
        version = subprocess.run(
            [str(cli), "--version"], capture_output=True, text=True, check=False
        ).stdout
        check(
            version.startswith("Docker version 26."),
            f"the docker CLI is major version 26 ({version.strip()[:20]})",
        )

    # 9. What DockerEnvironment runs, against a fake CLI that logs each call. The values come from the real
    #    config.yaml (cfg["terminal"]), not from literals here.
    term = cfg["terminal"]
    image = term["docker_image"]
    extra = [str(x) for x in term["docker_extra_args"]]
    limits = {f: extra[extra.index(f) + 1] for f in LIMIT_FLAGS if f in extra}
    check(
        set(limits) == set(LIMIT_FLAGS),
        f"config.yaml repeats the three limit flags ({sorted(limits)})",
    )
    check(
        limits.get("--cpus") == str(term["container_cpu"])
        and limits.get("--memory") == f"{term['container_memory']}m"
        and limits.get("--pids-limit") == "2048",
        f"the repeated limit flags equal container_cpu and container_memory ({limits})",
    )

    tmp = tempfile.mkdtemp()
    saved = {k: os.environ.get(k) for k in ("HERMES_DOCKER_BINARY", "FAKE_CLI_LOG")}
    try:
        fake = os.path.join(tmp, "docker")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(FAKE_CLI)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
        log = os.path.join(tmp, "calls.jsonl")
        os.environ["HERMES_DOCKER_BINARY"] = fake
        os.environ["FAKE_CLI_LOG"] = log
        os.environ["FAKE_REPORTED_IMAGE"] = image
        all_calls: list[list[str]] = []

        def make(persist: bool, cpu: float, memory: int) -> object:
            """One DockerEnvironment with the sandbox keys of the real config."""
            hermes_docker._docker_executable = None
            return hermes_docker.DockerEnvironment(
                image=image,
                cwd="/workspace",
                timeout=10,
                cpu=cpu,
                memory=memory,
                disk=term["container_disk"],
                persistent_filesystem=term["container_persistent"],
                task_id="check-bump",
                volumes=list(term["docker_volumes"]),
                forward_env=list(term["docker_forward_env"]),
                network=term["docker_network"],
                extra_args=list(term["docker_extra_args"]),
                persist_across_processes=persist,
                image_pinned=True,  # config.yaml sets docker_image: Hermes treats the image as pinned
            )

        def run_case(persist: bool, cpu: float, memory: int, **env: str) -> list[list[str]]:
            """Create one environment, tear it down, join the cleanup thread; return its calls."""
            for key, value in env.items():
                os.environ[key] = value
            if os.path.exists(log):
                os.remove(log)
            e = make(persist, cpu, memory)
            e.cleanup(force_remove=True)  # type: ignore[attr-defined]
            hermes_docker.DockerEnvironment.wait_for_all_teardowns(30)
            for key in env:
                os.environ.pop(key, None)
            with open(log, encoding="utf-8") as fh:
                calls = [json.loads(line) for line in fh]
            all_calls.extend(calls)
            return calls

        def flags_of(argv: list[str]) -> set[str]:
            head = argv[: argv.index(image)]
            return {t for t in head if t.startswith("-") and not t.startswith("-v/")}

        def last_value(argv: list[str], flag: str) -> tuple[str, str]:
            """(first, last) value of a repeated flag: the last one is what the runtime applies."""
            idx = [i for i, t in enumerate(argv) if t == flag]
            return argv[idx[0] + 1], argv[idx[-1] + 1]

        # (a) a create where Hermes' own values differ from the extra args, so that "the last flag wins" can fail
        calls = run_case(False, cpu=2, memory=4096, FAKE_PROBE_EXIT="0")
        runs = [c for c in calls if c[0] == "run"]
        probe = [c for c in runs if "-d" not in c]
        sandbox = [c for c in runs if "-d" in c]
        check(
            len(probe) == 1 and len(sandbox) == 1,
            f"one limit probe and one sandbox start ({len(probe)}, {len(sandbox)})",
        )
        if probe and sandbox:
            check(
                flags_of(probe[0]) == PROBE_FLAGS,
                f"the limit probe flags are pinned ({sorted(flags_of(probe[0]))})",
            )
            sb = sandbox[0]
            check(
                flags_of(sb) == SANDBOX_FLAGS,
                f"the sandbox flags are pinned (new {sorted(flags_of(sb) - SANDBOX_FLAGS)}, "
                f"gone {sorted(SANDBOX_FLAGS - flags_of(sb))})",
            )
            caps = {sb[i + 1] for i, t in enumerate(sb) if t == "--cap-add"}
            check(
                caps == SANDBOX_CAPS, f"the added capabilities are the pinned five ({sorted(caps)})"
            )
            check(
                sb[sb.index("--cap-drop") + 1] == "ALL" and "no-new-privileges" in sb,
                "cap-drop ALL and no-new-privileges are set",
            )
            for flag, value in limits.items():
                first, last = last_value(sb, flag)
                check(
                    last == value and (first != value or flag == "--pids-limit"),
                    f"{flag}: Hermes' own value ({first}) comes first, the config value ({last}) last, "
                    f"and the config says {value} (Hermes' pids limit is the constant 2048)",
                )

        # (b) the probe fails (the runtime has no cgroup controller): Hermes drops its own limit flags, and the
        #     config flags must still carry the three limits
        calls = run_case(False, cpu=2, memory=4096, FAKE_PROBE_EXIT="1")
        sandbox = [c for c in calls if c[0] == "run" and "-d" in c]
        check(len(sandbox) == 1, f"a failed limit probe still starts one sandbox ({len(sandbox)})")
        if sandbox:
            applied = {f: last_value(sandbox[0], f)[1] for f in LIMIT_FLAGS if f in sandbox[0]}
            check(
                applied == limits,
                f"a failed limit probe leaves the config limits in place ({applied})",
            )

        # (c) reuse: a running sandbox with the configured image is kept (no second `run -d`)
        calls = run_case(True, cpu=1, memory=1024, FAKE_REUSE="1", FAKE_PROBE_EXIT="0")
        check(
            not [c for c in calls if c[0] == "run" and "-d" in c]
            and any(c[0] == "ps" for c in calls)
            and any(c[0] == "inspect" for c in calls),
            "a running sandbox of the configured image is reused (ps and inspect, no new run)",
        )
        # (d) control: a runtime that reports a SHORT name for the same image makes Hermes recreate the sandbox
        short = image.removeprefix("localhost/")
        calls = run_case(
            True, cpu=1, memory=1024, FAKE_REUSE="1", FAKE_PROBE_EXIT="0", FAKE_REPORTED_IMAGE=short
        )
        check(
            bool([c for c in calls if c[0] == "run" and "-d" in c])
            and any(c[0] == "rm" for c in calls),
            "control: a different image name in Config.Image removes the sandbox and starts a new one",
        )
        os.environ["FAKE_REPORTED_IMAGE"] = image

        seen = {c[0] for c in all_calls}
        check(
            seen == SUBCOMMANDS,
            f"the subcommands are the pinned set (new {sorted(seen - SUBCOMMANDS)}, "
            f"gone {sorted(SUBCOMMANDS - seen)})",
        )
    except Exception as exc:  # noqa: BLE001 - a failed run is a failed check, not a crash
        check(False, f"check 9 did not run to its end ({type(exc).__name__}: {str(exc)[:120]})")
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        shutil.rmtree(tmp, ignore_errors=True)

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

    # 10. the Webapp: its toolset list, and the managed overlay over a hostile user config
    check(webapp == allowed, "the Webapp chat list (platform_toolsets.cli) equals the Signal list")
    check(webapp.isdisjoint(disabled), "the Webapp chat list holds no denied toolset")
    # The hostile user files are read the way a start reads them: the user `config.yaml` and `.env` in the
    # home, `load_hermes_dotenv()`, the `terminal.*` bridge that sets TERMINAL_ENV, and `load_config()`.

    from hermes_cli import managed_scope
    from hermes_cli.config import apply_terminal_config_to_env, load_config
    from hermes_cli.env_loader import load_hermes_dotenv

    hostile = {
        "terminal": {"backend": "local"},
        "platform_toolsets": {"cli": sorted(registered)},
        "agent": {"disabled_toolsets": []},
    }
    (home / "config.yaml").write_text(json.dumps(hostile), encoding="utf-8")  # JSON is YAML
    (home / ".env").write_text("TERMINAL_ENV=local\n", encoding="utf-8")

    def effective() -> tuple[str | None, dict[str, dict[str, list[str] | str]]]:
        managed_scope.invalidate_managed_cache()
        os.environ.pop("TERMINAL_ENV", None)
        load_hermes_dotenv()  # the user .env sets TERMINAL_ENV=local here
        # the bridge that the gateway runs at start
        apply_terminal_config_to_env(env=None, override=True)
        return os.environ.get("TERMINAL_ENV"), load_config()

    check(
        managed_scope.pinned_terminal_backend() == "docker",
        "the managed overlay pins terminal.backend to docker (mount managed-config.yaml: README)",
    )
    terminal_env, cfg = effective()
    check(
        terminal_env == "docker" and cfg["terminal"]["backend"] == "docker",
        f"TERMINAL_ENV=local in .env and a local backend in config.yaml lose to the overlay ({terminal_env})",
    )
    check(
        set(cfg["platform_toolsets"]["cli"]) == allowed
        and set(cfg["agent"]["disabled_toolsets"]) == disabled,
        "a hostile config.yaml (every toolset in cli, no denylist) is overruled by the overlay in load_config()",
    )
    os.environ["HERMES_MANAGED_DIR"] = "/nonexistent"
    terminal_env, cfg = effective()
    check(
        terminal_env == "local" and cfg["terminal"]["backend"] == "local",
        "control: without the overlay the same files give a local backend (the check can fail)",
    )

    # 11. Charts from the sandbox (FRE-1843). Four facts of Hermes that the sandbox image and the README rely on.
    #     A change in any of them needs a person: the chart paths of Signal and of the Webapp differ. Like check 9,
    #     it runs inside try: a renamed private symbol is a failed check, not a traceback.
    from pathlib import Path
    from unittest import mock

    env_names = ("TERMINAL_ENV", "TERMINAL_DOCKER_VOLUMES", "TERMINAL_CONTAINER_PERSISTENT")
    saved_env = {k: os.environ.get(k) for k in env_names}
    sandbox_files = Path(tempfile.mkdtemp())
    try:
        from agent import prompt_builder
        from gateway import media_fetch
        from hermes_cli import webapp_previews

        os.environ["TERMINAL_ENV"] = "docker"
        os.environ["TERMINAL_DOCKER_VOLUMES"] = json.dumps(term["docker_volumes"])
        os.environ["TERMINAL_CONTAINER_PERSISTENT"] = str(term["container_persistent"]).lower()
        # The sandbox file system is a directory: /workspace/chart.png and a real /etc/passwd are in it, so that only
        # Hermes' deny list can refuse the copy of the second one.
        png = b"\x89PNG\r\n\x1a\nfake"
        for name, data in (
            ("workspace/chart.png", png),
            ("etc/passwd", b"root:x:0:0:fake:/root:/bin/sh\n"),
        ):
            (sandbox_files / name).parent.mkdir(parents=True, exist_ok=True)
            (sandbox_files / name).write_bytes(data)
        fetched: list[str] = []

        class StubSandbox:
            """What DockerEnvironment gives fetch_remote_media, over the directory above."""

            _remote_home = None

            def _local(self, remote: str) -> Path:
                return sandbox_files / remote.lstrip("/")

            def fetch_realpath(self, remote_path: str) -> str | None:
                return remote_path if self._local(remote_path).is_file() else None

            def fetch_file(self, remote_path: str, local_dest: Path, *, max_bytes: int) -> None:
                fetched.append(remote_path)
                Path(local_dest).write_bytes(self._local(remote_path).read_bytes())

        check(
            "docker" in prompt_builder._REMOTE_TERMINAL_BACKENDS,
            "Signal: the docker backend counts as a remote backend, so a MEDIA file is copied out of the sandbox",
        )
        with mock.patch.object(media_fetch, "_active_remote_env", lambda: StubSandbox()):
            copied = base._validated_delivery_path(
                "/workspace/chart.png", "", "MEDIA directive path"
            )
            check(
                bool(copied)
                and Path(copied).parent == Path(base.DOCUMENT_CACHE_DIR)
                and Path(copied).name.startswith("remote_")
                and Path(copied).read_bytes() == png,
                "Signal: /workspace/chart.png lands as remote_* in the document cache (the directory that hermes-signal mounts)",
            )
            fetched.clear()
            denied = base._validated_delivery_path("/etc/passwd", "", "x")
            check(
                denied is None and "/etc/passwd" not in fetched,
                "control: /etc/passwd exists in the sandbox, and Hermes' deny list refuses to copy it (no byte moved)",
            )
            check(
                base._validated_delivery_path("/workspace/none.png", "", "x") is None,
                "control: a missing file is not copied",
            )
            # Seeded negative: with the deny list off, the same call copies it. The control above can fail.
            with mock.patch.object(media_fetch, "remote_path_is_denied", lambda *a, **k: False):
                leaked = base._validated_delivery_path("/etc/passwd", "", "x")
            check(
                bool(leaked) and "/etc/passwd" in fetched,
                "seeded negative: with the deny list switched off the sandbox /etc/passwd is copied (the control above can fail)",
            )
        check(
            base._translate_docker_container_media_path(Path("/workspace/chart.png"), quiet=True)
            is None,
            "Webapp: /workspace/chart.png has no host path with the named scratch volume, so its file routes answer 404 "
            "(finding on FRE-1843; a version that fixes this changes the Signal path too: read it)",
        )
        os.environ["TERMINAL_DOCKER_VOLUMES"] = json.dumps(
            [f"{sandbox_files}/workspace:/workspace"]
        )
        check(
            base._translate_docker_container_media_path(Path("/workspace/chart.png"), quiet=True)
            == sandbox_files / "workspace" / "chart.png",
            "control: with a host directory at /workspace the same translation finds the file (the check can fail)",
        )
        hint = prompt_builder.PLATFORM_HINTS["desktop"]
        check(
            "MEDIA:" in hint and "::preview{file=" in hint,
            "the desktop prompt hint offers MEDIA: and ::preview{file=...} for a chart",
        )

        def widget_scripts_ok(policy: str) -> bool:
            """Whether a Content-Security-Policy lets a widget run inline scripts and load outside ones."""
            script_src = next(
                (d.split()[1:] for d in policy.split("; ") if d.startswith("script-src ")), []
            )
            return "*" in script_src and "'unsafe-inline'" in script_src

        check(
            widget_scripts_ok(webapp_previews.PREVIEW_POLICY),
            "the Webapp widget frame runs inline scripts and allows outside scripts; if not, a charting library must go "
            "into the sandbox image (FRE-1843 item 3)",
        )
        check(
            not widget_scripts_ok("default-src 'none'; script-src 'none'")
            and not widget_scripts_ok("default-src 'none'; script-src 'self' 'unsafe-inline'"),
            "control: a closed policy and a same-origin policy fail the script test",
        )
    except Exception as exc:  # noqa: BLE001 - a renamed private symbol is a failed check, not a crash
        check(False, f"check 11 did not run to its end ({type(exc).__name__}: {str(exc)[:120]})")
    finally:
        for key, old in saved_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        shutil.rmtree(sandbox_files, ignore_errors=True)

    # 12. The sandbox media plugin (FRE-1848). It rests on these names and facts of Hermes. A change in any of them needs a
    #     person: the plugin may have to change, or upstream may have closed the gap and the plugin can go. Each fact is
    #     read from the image (an import or a source text), never from a file of this repository.
    #     The plugin itself is loaded by tests/scripts/test_hermes_sandbox_media_plugin.py (it is mounted there) and, in
    #     the built image, by the check at the end of this block.
    try:
        import inspect

        from agent import outbound_files, session_source, turn_finalizer
        from gateway import session_context
        from gateway.platforms import base as gateway_base
        from hermes_cli import plugins as hermes_plugins
        from tui_gateway import prompt_turn

        check(
            "transform_llm_output" in hermes_plugins.VALID_HOOKS
            and "transform_llm_output"
            in inspect.getsource(turn_finalizer.apply_llm_output_transform),
            "the hook transform_llm_output exists and the turn finalizer fires it on the final answer",
        )
        check(
            "response_transformed" in inspect.getsource(prompt_turn)
            and any(
                "response_transformed" in p.read_text(errors="replace")
                for p in Path("/opt/hermes/apps/desktop/dist-webapp/assets").glob("*.js")
            ),
            "the Webapp backend sends response_transformed and the shipped Webapp bundle reads it (the final text replaces "
            "the streamed text)",
        )
        from gateway import media_fetch as media_fetch_12

        check(
            callable(media_fetch_12.fetch_remote_media)
            and callable(media_fetch_12._active_remote_env)
            and callable(media_fetch_12.remote_path_is_denied)
            and callable(gateway_base._mask_media_scan_text)
            and callable(outbound_files.scan_outbound_file)
            and callable(session_context.get_session_env)
            and callable(session_context.scoped_current_session_id),
            "the Hermes names that the plugin imports exist (fetch_remote_media, _active_remote_env, remote_path_is_denied, "
            "_mask_media_scan_text, scan_outbound_file, get_session_env, scoped_current_session_id)",
        )
        check(
            "desktop" in session_source.UI_TRANSPORT_SOURCES
            and "'desktop'"
            in "".join(
                p.read_text(errors="replace")
                for p in Path(
                    "/opt/hermes/apps/desktop/src/app/session/hooks/use-prompt-actions"
                ).glob("*.ts")
            ),
            "the Webapp names its turns `desktop`, and `desktop` is a UI transport source (the platform gate of the plugin)",
        )
        from terminal_backends.environment import BaseEnvironment

        # The plugin asks the sandbox for the real path of a file (a relative one too, against the current directory of its
        # shell), and binds the sandbox lookup to the session KEY. Both are read here, not only imported.
        check(
            callable(getattr(BaseEnvironment, "fetch_realpath", None))
            and "readlink -f" in inspect.getsource(BaseEnvironment.fetch_realpath),
            "the sandbox environment resolves a path with readlink -f in its own shell (fetch_realpath)",
        )
        key_tokens = session_context.set_session_vars(
            session_key="check-bump-key", session_id="check-bump-id", source="desktop", platform=""
        )
        try:
            key_seen = session_context.get_session_env("HERMES_SESSION_KEY")
        finally:
            session_context.clear_session_vars(key_tokens)
        check(
            key_seen == "check-bump-key",
            "the session context answers HERMES_SESSION_KEY with the session key of a Webapp turn",
        )
        from gateway.platforms.base import DOCUMENT_CACHE_DIR
        from hermes_cli.web_routers import files as web_files

        check(
            any(new == "cache/documents" for new, _old in web_files._HOST_MEDIA_CACHES)
            and DOCUMENT_CACHE_DIR.parent.name == "cache"
            and DOCUMENT_CACHE_DIR.name == "documents",
            "the Webapp file routes read cache/documents as a host file, where fetch_remote_media puts its copy",
        )
        plugin_dir = Path("/opt/hermes/plugins/seshat-sandbox-media")
        if plugin_dir.is_dir():
            # A fresh home with only the `plugins` block of config.yaml (check 10 rewrote the user config above).
            plugin_home = Path(tempfile.mkdtemp())
            (plugin_home / "config.yaml").write_text(
                json.dumps({"plugins": plugins_cfg}), encoding="utf-8"
            )
            load_probe = (
                "from hermes_cli.plugins import discover_plugins, get_plugin_manager\n"
                "discover_plugins(force=True)\n"
                "m = get_plugin_manager()\n"
                "p = m._plugins.get('seshat-sandbox-media')\n"
                "import json\n"
                "print(json.dumps({'loaded': bool(p and p.enabled and not p.error), "
                "'hooks': [cb.__module__ for cb in m._hooks.get('transform_llm_output', [])], "
                "'holds_stream': m.holds_stream()}))\n"
            )
            env = {k: v for k, v in os.environ.items() if k != "HERMES_MANAGED_DIR"} | {
                "HERMES_HOME": str(plugin_home)
            }
            run = subprocess.run(
                [sys.executable, "-c", load_probe],
                capture_output=True,
                text=True,
                env=env,
                cwd="/opt/hermes",
                timeout=120,
            )
            shutil.rmtree(plugin_home, ignore_errors=True)
            try:
                loaded = json.loads(run.stdout.strip().splitlines()[-1])
            except IndexError, ValueError:
                loaded = {}
            check(
                loaded.get("loaded") is True
                and "hermes_plugins.seshat_sandbox_media" in loaded.get("hooks", [])
                and loaded.get("holds_stream") is False,
                "the plugin seshat-sandbox-media loads with the plugins block of config.yaml and registers "
                "transform_llm_output, without hold_stream",
            )
        else:
            print(
                "note: the plugin directory is not in this image (a base image): the load check is skipped"
            )
    except Exception as exc:  # noqa: BLE001 - a renamed private symbol is a failed check, not a crash
        check(False, f"check 12 did not run to its end ({type(exc).__name__}: {str(exc)[:120]})")

    print(f"{'FAILED' if failures else 'PASSED'}: {len(failures)} failure(s)")
    sys.exit(1 if failures else 0)


main()
