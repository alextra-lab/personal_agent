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
7. The Webapp (FRE-1842). The Webapp chat reads `platform_toolsets.cli`: it equals the Signal list, and
   it holds no denied toolset. The managed overlay (`managed-config.yaml`, which the README command mounts
   as HERMES_MANAGED_DIR) wins over a hostile user config (`terminal.backend: local`, an empty
   `agent.disabled_toolsets`, every toolset in `cli`, and `TERMINAL_ENV=local` in the user `.env`), read through
   Hermes' own `load_hermes_dotenv`, the `terminal.*` bridge and `load_config`. A control: with no overlay the
   same files give a local backend, so the check can fail.
"""

# mypy: disable-error-code="import-not-found"
from __future__ import annotations

import os
import sys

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

    # 7. the Webapp: its toolset list, and the managed overlay over a hostile user config
    check(webapp == allowed, "the Webapp chat list (platform_toolsets.cli) equals the Signal list")
    check(webapp.isdisjoint(disabled), "the Webapp chat list holds no denied toolset")
    # The hostile user files are read the way a start reads them: the user `config.yaml` and `.env` in the
    # home, `load_hermes_dotenv()`, the `terminal.*` bridge that sets TERMINAL_ENV, and `load_config()`.
    import json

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

    def effective() -> tuple[str | None, dict]:
        managed_scope.invalidate_managed_cache()
        os.environ.pop("TERMINAL_ENV", None)
        load_hermes_dotenv()  # the user .env sets TERMINAL_ENV=local here
        apply_terminal_config_to_env(env=None, override=True)  # the bridge that the gateway runs at start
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

    print(f"{'FAILED' if failures else 'PASSED'}: {len(failures)} failure(s)")
    sys.exit(1 if failures else 0)


main()
