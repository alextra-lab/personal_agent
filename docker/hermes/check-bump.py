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
   name rules; the three vendor key names are refused because config.yaml names them in `key_env`). Two control
   names must be accepted, or the instrument is broken: a plain one and a vendor-key-like one that no `key_env` names.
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
12. The sandbox output folder (FRE-1848). Hermes translates `/output/chart.png` to a host file through the `docker_volumes`
   entry `/opt/data/output:/output` (the export mount of `gateway/run.py`, `_DOCKER_MEDIA_OUTPUT_CONTAINER_PATHS`), and the
   Webapp file routes read it because it is under the managed root `/opt/data`. The check pins: the constant, the volume in
   `config.yaml` and the translation through it (a config without the volume fails; a link that leaves the folder is refused),
   the Signal delivery check on the translated path, the managed read root, and the approval cost (a host path in
   `docker_volumes` makes the sandbox "not isolated", so a dangerous-looking command asks the owner). A failure here means: read
   the README, "Sandbox output folder (FRE-1848)".
13. The usage hook (FRE-1854). Both usage hooks register from the committed `config.yaml` and the committed
   allowlist; a hook that is not in the allowlist is refused (a control with `hooks_auto_accept: true` registers it); a
   missing script, a timeout and a non-zero exit end the call with no directive; the real script, fed by Hermes'
   own payload serializer, writes one row with the ids and counters and no reply text or base URL, and prints nothing
   and exits 0 on every error. A failure here means: read the README, "Hermes telemetry: logs and usage into Elasticsearch (FRE-1854)".
14. The group of the log files (FRE-1854). `filebeat-hermes` reads `agent.log` through `group_add: ["10000"]` in
   docker-compose.cloud.yml (it runs as root with no capability, and Hermes writes the log 0660 in managed mode). The
   `hermes` group of the image is gid 10000 (the boot hook, docker/stage2-hook.sh, keeps it while HERMES_GID and PGID are
   unset; tests/scripts/test_filebeat_hermes_compose.py pins that the compose file sets neither), and the real logging code, run as
   uid 10001 with that group, creates `agent.log`, `errors.log` and `gateway.log` as 0660 with group 10000. A failure
   here means: change `group_add` and `SHIPPER_LOG_GID` together (README, "Hermes telemetry (FRE-1854)", the row on the scanner warning).
15. Every dict under `auxiliary` of the merged config (Hermes defaults under `config.yaml`) has provider `qwen4`
   (FRE-1845), so a version that adds a task block on `auto` fails here, with a seeded negative. A task that a
   plugin registers at run time is not in the merged config; no bundled plugin registers one in v1.0.3.
16. Vendor models (FRE-1845). The default effort that reaches the wire for the two Scaleway models is `low` (the entry clamp
   of the chat transport after `agent.reasoning_overrides`), and the Anthropic adapter sends no thinking and no effort
   field for the default Anthropic model (Haiku 5.5: adaptive thinking with effort `medium`, no sampling field), with a model before Haiku 5.5 as control.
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

# The gid that docker-compose.cloud.yml gives to `filebeat-hermes` (`group_add`). tests/scripts/test_filebeat_hermes_compose.py
# checks that the two numbers are equal.
SHIPPER_LOG_GID = 10000

FAKE_SECRET_NAMES = [
    "EXA_API_KEY",
    "BRAVE_SEARCH_API_KEY",
    "SIGNAL_ACCOUNT",
    "SIGNAL_ALLOWED_USERS",
    # The three vendor keys (FRE-1845, FRE-2049). Hermes refuses them for passthrough because config.yaml names them in
    # `providers.*.key_env` (terminal_backends/local_env_policy.py `_home_declared_key_env`, :268-299).
    "HERMES_ANTHROPIC_KEY",
    "HERMES_OPENAI_KEY",
    "HERMES_SCALEWAY_KEY",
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
# A second control (FRE-1845): a name that looks like a vendor key but that no `key_env` names. It must be ACCEPTED, so
# the refusal of the three real names is shown to come from `key_env` and not from a pattern on the name.
CONTROL_KEY_LIKE_NAME = "HERMES_PROBE_KEY"
AUX_PIN_PROVIDER = "qwen4"  # every auxiliary task runs on the main model (config.yaml, section 3)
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


def unpinned_auxiliary(aux: object) -> list[str]:
    """Names of the auxiliary task blocks whose provider is not the pinned one.

    Args:
        aux: The `auxiliary` section of the merged config (Hermes defaults under `config.yaml`).

    Returns:
        The sorted names of the dict entries whose `provider` is not `AUX_PIN_PROVIDER`.
        Scalar keys such as `free_only` are not task blocks and are skipped.
    """
    if not isinstance(aux, dict):
        return ["<auxiliary is not a mapping>"]
    return sorted(
        k for k, v in aux.items() if isinstance(v, dict) and v.get("provider") != AUX_PIN_PROVIDER
    )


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
    check(
        register_env_passthrough([CONTROL_KEY_LIKE_NAME]) == [],
        "control: a vendor-key-like name that no key_env names is accepted (the refusal comes from key_env)",
    )

    # 15. every auxiliary task is pinned (FRE-1845). A task that a Hermes version adds has a default block with
    # `provider: auto`, which follows the live main model: after a switch it would run on a paid model.
    unpinned = unpinned_auxiliary(cfg.get("auxiliary"))
    check(
        not unpinned,
        f"every auxiliary task block of the merged config is on {AUX_PIN_PROVIDER} (unpinned: {unpinned})",
    )
    aux_blocks = [k for k, v in cfg["auxiliary"].items() if isinstance(v, dict)]
    check(
        len(aux_blocks) >= 20,
        f"the merged config has the 20 pinned task blocks ({len(aux_blocks)} found)",
    )
    check(
        unpinned_auxiliary(
            {"pinned": {"provider": AUX_PIN_PROVIDER}, "probe_new_task": {"provider": "auto"}}
        )
        == ["probe_new_task"],
        "seeded negative: a new task block on auto is found (the check above can fail)",
    )

    # 16. Vendor models (FRE-1845): the effort that goes out for the Scaleway models and what the Anthropic adapter sends for
    # the default Anthropic model. A change in any of these functions fails here and a person reads the README, "Vendor models".
    from agent.anthropic_adapter import build_anthropic_kwargs
    from agent.reasoning_effort import clamp_chat_reasoning
    from hermes_constants import resolve_reasoning_config

    scaleway_url = cfg["providers"]["vendor-scaleway"]["api"]
    for model in ("glm-5.3", "deepseek-v4.1-flash-1214"):
        resolved = resolve_reasoning_config(cfg, model)
        sent = clamp_chat_reasoning(
            resolved or {"enabled": True, "effort": "medium"}, model, scaleway_url
        )
        check(
            isinstance(sent, dict) and sent.get("effort") == "low",
            f"{model}: the default effort that reaches the wire is low (output cap {cfg['providers']['vendor-scaleway']['extra_body']['max_tokens']})",
        )
    # FRE-2049 (after FRE-2044): glm-5.3 declares [low, high, max], so Hermes clamps an unset `medium` to `low` by itself
    # (measured in v1.0.3). The override keeps `low` explicit. The control proves that `medium` never reaches Scaleway
    # (Scaleway turns `medium` into `max`) and that the clamp is not a constant: `high` stays `high`.
    for unset_model in ("glm-5.3", "deepseek-v4.1-flash-1214"):
        unset = clamp_chat_reasoning(
            {"enabled": True, "effort": "medium"}, unset_model, scaleway_url
        )
        check(
            isinstance(unset, dict) and unset.get("effort") == "low",
            f"control: an unset effort (medium) for {unset_model} is clamped to low and never sent as medium",
        )
    high = clamp_chat_reasoning({"enabled": True, "effort": "high"}, "glm-5.3", scaleway_url)
    check(
        isinstance(high, dict) and high.get("effort") == "high",
        "control: the clamp keeps a declared level (high stays high), so the checks above can fail",
    )
    ant_default = cfg["providers"]["vendor-anthropic"]["default_model"]
    ant_kwargs = build_anthropic_kwargs(
        ant_default,
        [{"role": "user", "content": "x"}],
        None,
        None,
        {"enabled": True, "effort": "medium"},
        base_url=cfg["providers"]["vendor-anthropic"]["api"],
    )
    check(
        ant_kwargs.get("thinking", {}).get("type") == "adaptive"
        and ant_kwargs.get("output_config") == {"effort": "medium"}
        and not {"temperature", "top_p", "top_k"} & set(ant_kwargs),
        f"{ant_default}: the Anthropic adapter sends adaptive thinking with effort medium and no sampling field "
        f"(sent keys: {sorted(ant_kwargs)})",
    )
    ant_before_haiku_5_5 = build_anthropic_kwargs(
        "claude-haiku-4-5-20251001",
        [{"role": "user", "content": "x"}],
        None,
        None,
        {"enabled": True, "effort": "medium"},
        base_url=cfg["providers"]["vendor-anthropic"]["api"],
    )
    check(
        not {"thinking", "output_config"} & set(ant_before_haiku_5_5),
        "control: a Haiku before 5.5 (claude-haiku-4-5-20251001) gets no thinking and no effort field (the check above can fail)",
    )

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

    # 12. The sandbox output folder (FRE-1848). Facts of Hermes that the `/output` mount rests on. A change in any of them needs a
    #     person. Each is read from the image (an import or a source text), never from a file of this repository. The host
    #     side of the volume is moved into a temporary directory for the translation (the image has no /opt/data/output).
    import re

    out_env_names = ("TERMINAL_ENV", "TERMINAL_DOCKER_VOLUMES", "TERMINAL_CONTAINER_PERSISTENT")
    saved_out_env = {k: os.environ.get(k) for k in out_env_names}
    out_root = Path(tempfile.mkdtemp())
    try:
        from approval import gate as approval_gate
        from hermes_cli import web_server_files
        from tools import terminal_tool

        host_side = "/opt/data/output"
        png = b"\x89PNG\r\n\x1a\nfake"
        (out_root / "output").mkdir()
        (out_root / "output" / "chart.png").write_bytes(png)
        (out_root / "output" / "escape.png").symlink_to("/etc/passwd")
        os.environ["TERMINAL_ENV"] = "docker"
        os.environ["TERMINAL_CONTAINER_PERSISTENT"] = str(term["container_persistent"]).lower()

        def output_translates(volumes: list[str], name: str = "chart.png") -> Path | None:
            """What Hermes makes of `/output/<name>` with these volumes (the host side moved into the temporary directory)."""
            moved = [
                v.replace(host_side + ":", f"{out_root}/output:", 1)
                if v.startswith(host_side + ":")
                else v
                for v in volumes
            ]
            os.environ["TERMINAL_DOCKER_VOLUMES"] = json.dumps(moved)
            return base._translate_docker_container_media_path(Path("/output/" + name), quiet=True)

        gateway_run = Path("/opt/hermes/gateway/run.py").read_text(errors="replace")
        check(
            re.search(r'_DOCKER_MEDIA_OUTPUT_CONTAINER_PATHS\s*=\s*\{[^}]*"/output"', gateway_run)
            is not None,
            "Hermes names /output as the export mount of a Docker sandbox (_DOCKER_MEDIA_OUTPUT_CONTAINER_PATHS)",
        )
        volumes = list(term["docker_volumes"])
        check(
            f"{host_side}:/output" in volumes
            and [v for v in volumes if v.startswith("/")] == [f"{host_side}:/output"],
            "config.yaml mounts the host folder /opt/data/output at /output, and no other host path",
        )
        check(
            output_translates(volumes) == out_root / "output" / "chart.png",
            "Hermes translates /output/chart.png to the file in the folder through the volume of config.yaml",
        )
        check(
            output_translates([v for v in volumes if not v.endswith(":/output")]) is None,
            "seeded negative: a config without the /output volume does not translate the path (the check above can fail)",
        )
        check(
            output_translates(volumes, "escape.png") is None
            and output_translates(volumes, "../x.png") is None,
            "a link in the folder that leaves it, and a path with .., are not translated",
        )
        output_translates(volumes)  # leaves TERMINAL_DOCKER_VOLUMES set for the delivery check
        check(
            base.validate_media_delivery_path("/output/chart.png")
            == str(out_root / "output" / "chart.png"),
            "Signal: the delivery check accepts the translated path, which is the path that signal-cli gets (hermes-signal mounts the folder)",
        )
        root = web_server_files._HOSTED_MANAGED_FILES_ROOT
        check(
            root == Path("/opt/data")
            and web_server_files._hosted_fs_path_allowed(root, Path(host_side) / "chart.png")
            and not web_server_files._hosted_fs_path_allowed(root, Path("/etc/passwd")),
            "Webapp: the file routes read under the managed root /opt/data, so the folder /opt/data/output is readable "
            "and a path outside it is not (a host folder elsewhere would answer 403)",
        )
        has_access = lambda vols: terminal_tool._docker_has_host_access(  # noqa: E731
            {"env_type": "docker", "docker_volumes": vols}
        )
        check(
            has_access(volumes) is True
            and has_access(["seshat_hermes_scratch:/workspace"]) is False
            and approval_gate._should_skip_container_guards("docker", has_host_access=True)
            is False,
            "a host path in docker_volumes makes the sandbox not isolated: a dangerous-looking command asks the owner "
            "(the cost that the owner accepted; README, 'Sandbox output folder (FRE-1848)')",
        )
    except Exception as exc:  # noqa: BLE001 - a renamed private symbol is a failed check, not a crash
        check(False, f"check 12 did not run to its end ({type(exc).__name__}: {str(exc)[:120]})")
    finally:
        for key, old in saved_out_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        shutil.rmtree(out_root, ignore_errors=True)

    # 13. The usage hook (FRE-1854). The README command mounts the script at /opt/usage-hook.py and the consent
    # file at /seed/shell-hooks-allowlist.json. The hook is Hermes internals (payload keys, consent rules, the
    # failure paths), so a bump must re-prove them: both usage hooks register from the committed config and
    # allowlist; a hook that is not in the allowlist is refused (a control with `hooks_auto_accept: true`
    # registers it, so the instrument can fail); a missing script, a timeout and a non-zero exit do not stop
    # the call; and the script itself prints nothing and exits 0 on every error and copies no reply text.
    from pathlib import Path

    scratch13 = Path(tempfile.mkdtemp())
    saved_home = os.environ.get("HERMES_HOME")
    saved_accept = os.environ.pop("HERMES_ACCEPT_HOOKS", None)
    try:
        from agent import shell_hooks
        from hermes_cli.config_backend import read_config_doc

        # The committed file itself, read the way Hermes reads it (`cfg` above may be changed by an earlier check).
        hook_cfg = dict(read_config_doc(Path("/seed/config.yaml")))
        os.environ["HERMES_HOME"] = str(scratch13)
        shutil.copy("/seed/shell-hooks-allowlist.json", scratch13 / "shell-hooks-allowlist.json")
        events = ("post_api_request", "post_auxiliary_call")
        command = hook_cfg["hooks"]["post_api_request"][0]["command"]
        check(
            hook_cfg.get("hooks_auto_accept") is False
            and all(
                [(h["command"], h["timeout"]) for h in hook_cfg["hooks"][e]] == [(command, 2)]
                for e in events
            ),
            "config.yaml: hooks_auto_accept is false, and both usage events run one command with timeout 2",
        )
        shell_hooks.reset_for_tests()
        specs = shell_hooks.register_from_config(hook_cfg)
        check(
            sorted((s.event, s.command) for s in specs) == sorted((e, command) for e in events),
            "both usage hooks register from the committed config and the committed allowlist",
        )
        control_cfg = {
            **hook_cfg,
            "hooks": {
                **hook_cfg["hooks"],
                "pre_tool_call": [{"command": "/opt/not-allowlisted.sh", "timeout": 2}],
            },
        }
        shell_hooks.reset_for_tests()
        specs = shell_hooks.register_from_config(control_cfg)
        check(
            "pre_tool_call" not in {s.event for s in specs} and len(specs) == 2,
            "a hook that is not in the allowlist is refused",
        )
        shell_hooks.reset_for_tests()
        specs = shell_hooks.register_from_config({**control_cfg, "hooks_auto_accept": True})
        check(
            "pre_tool_call" in {s.event for s in specs},
            "seeded negative: with hooks_auto_accept true the same hook registers (the refusal above can fail)",
        )

        # The failure paths. Each returns None (no block, no raise) and stays inside its timeout.
        slow = scratch13 / "slow.sh"
        loud = scratch13 / "loud.sh"
        slow.write_text("#!/bin/sh\nsleep 30\n")
        loud.write_text("#!/bin/sh\necho 'STDERR-MARKER' >&2\nexit 3\n")
        for script in (slow, loud):
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
        import time

        outcomes: dict[str, tuple[object, float]] = {}
        for label, path, seconds in (
            ("missing script", scratch13 / "missing.sh", 2),
            ("timeout", slow, 1),
            ("non-zero exit", loud, 2),
        ):
            spec = shell_hooks.ShellHookSpec(
                event="post_api_request", command=str(path), timeout=seconds
            )
            started = time.monotonic()
            result = shell_hooks._make_callback(spec)(session_id="s1", platform="signal")
            outcomes[label] = (result, time.monotonic() - started)
        check(
            all(result is None for result, _ in outcomes.values()) and outcomes["timeout"][1] < 5,
            "a missing script, a timeout and a non-zero exit all end the call with no directive and no exception",
        )

        # The real script, run as Hermes runs it. The payload comes from Hermes' own serializer.
        hook_dir = scratch13 / "usage"
        hook_dir.mkdir()
        payload = shell_hooks._serialize_payload(
            "post_api_request",
            {
                "session_id": "20261214_100000_abcd1234",
                "turn_id": "20261214_100000_abcd1234:11111111-2222-4333-8444-555555555555:0a1b2c3d",
                "platform": "signal",
                "model": "m-test",
                "provider": "p-test",
                "base_url": "https://BASE-URL-MARKER.example.test",
                "api_call_count": 2,
                "api_duration": 1.25,
                "started_at": 1756000000.5,
                "finish_reason": "stop",
                "response": {"text": "REPLY-TEXT-MARKER"},
                "assistant_message": "ASSISTANT-MARKER",
                "usage": {"input_tokens": 11, "output_tokens": 7, "cache_read_tokens": 3},
            },
        )

        def run_hook(stdin: str, folder: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-I", "-S", "/opt/usage-hook.py", str(folder)],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )

        done = run_hook(payload, hook_dir)
        written = (
            (hook_dir / "usage.jsonl").read_text() if (hook_dir / "usage.jsonl").exists() else ""
        )
        row = json.loads(written) if written.count("\n") == 1 else {}
        check(
            done.returncode == 0
            and done.stdout == ""
            and done.stderr == ""
            and row.get("input_tokens") == 11
            and row.get("output_tokens") == 7
            and row.get("cache_read_tokens") == 3
            and row.get("platform") == "signal"
            and row.get("model") == "m-test"
            and row.get("api_call_count") == 2
            and str(row.get("session", "")).startswith("20261214_100000_abcd1234")
            and str(row.get("turn", "")).endswith(":0a1b2c3d")
            and row.get("ts_ms") == 1756000000500,
            "the real payload of Hermes gives one row with the session, turn, platform, model and token counters",
        )
        check(
            all(
                m not in written
                for m in ("REPLY-TEXT-MARKER", "ASSISTANT-MARKER", "BASE-URL-MARKER")
            ),
            "the row holds no reply text and no base URL",
        )
        quiet = [
            run_hook(text, folder)
            for text, folder in (
                ("", hook_dir),
                ("{not json", hook_dir),
                ("[]", hook_dir),
                (payload, scratch13 / "no-such-folder"),
            )
        ]
        check(
            all(r.returncode == 0 and r.stdout == "" and r.stderr == "" for r in quiet),
            "the script prints nothing and exits 0 on an empty input, bad JSON, a non-object and an unwritable folder",
        )
    except Exception as exc:  # noqa: BLE001 - a renamed private symbol is a failed check, not a crash
        check(False, f"check 13 did not run to its end ({type(exc).__name__}: {str(exc)[:120]})")
    finally:
        if saved_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = saved_home
        if saved_accept is not None:
            os.environ["HERMES_ACCEPT_HOOKS"] = saved_accept
        shutil.rmtree(scratch13, ignore_errors=True)

    # 14. The group of the log files (FRE-1854). The shipper runs as root with all capabilities dropped, so it reads the
    # 0660 log files only through a supplementary group. The numbers below are those of the image, not of a guess.
    scratch14 = Path(tempfile.mkdtemp())
    try:
        group = subprocess.run(
            ["getent", "group", "hermes"], capture_output=True, text=True, check=False
        ).stdout.split(":")
        check(
            len(group) > 2 and group[2] == str(SHIPPER_LOG_GID),
            f"the hermes group of the image is gid {SHIPPER_LOG_GID} (the value of group_add)",
        )
        probe = (
            "import logging, os, sys\n"
            "os.environ['HERMES_HOME'] = sys.argv[1]\n"
            "sys.path.insert(0, '/opt/hermes')\n"
            "import hermes_logging\n"
            "hermes_logging.setup_logging(mode='gateway')\n"
            "logging.getLogger('probe').info('line')\n"
            "for h in logging.getLogger().handlers:\n"
            "    h.flush()\n"
            "for n in ('agent.log', 'errors.log', 'gateway.log'):\n"
            "    st = os.stat(os.path.join(sys.argv[1], 'logs', n))\n"
            "    print(n, oct(st.st_mode & 0o777), st.st_gid)\n"
        )
        os.chown(scratch14, 10001, SHIPPER_LOG_GID)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HERMES_MANAGED": "true",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        made = subprocess.run(
            [
                "setpriv",
                "--reuid=10001",
                f"--regid={SHIPPER_LOG_GID}",
                "--clear-groups",
                sys.executable,
                "-c",
                probe,
                str(scratch14),
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd="/opt/hermes",
            env=env,
        )
        rows = [line.split() for line in made.stdout.splitlines()]
        check(
            [r[0] for r in rows] == ["agent.log", "errors.log", "gateway.log"]
            and all(r[1] == "0o660" and r[2] == str(SHIPPER_LOG_GID) for r in rows),
            "in managed mode as uid 10001 and the hermes group, the three log files are mode 0660 with group 10000"
            + ("" if rows else f" (the probe failed: {made.stderr[-120:].strip()})"),
        )
    except Exception as exc:  # noqa: BLE001 - a missing tool or a changed module is a failed check
        check(False, f"check 14 did not run to its end ({type(exc).__name__}: {str(exc)[:120]})")
    finally:
        shutil.rmtree(scratch14, ignore_errors=True)

    print(f"{'FAILED' if failures else 'PASSED'}: {len(failures)} failure(s)")
    sys.exit(1 if failures else 0)


main()
