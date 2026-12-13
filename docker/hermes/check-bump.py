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
3. The names of the secrets that write-env.sh writes are refused for sandbox passthrough (the name rule
   `HERMES_PROVIDER_*`). A control name must be accepted, or the instrument is broken.
"""

# mypy: disable-error-code="import-not-found"
from __future__ import annotations

import sys

FAKE_SECRET_NAMES = [
    "HERMES_PROVIDER_LINEAR_API_KEY",
    "EXA_API_KEY",
    "BRAVE_SEARCH_API_KEY",
    "SIGNAL_ACCOUNT",
    "SIGNAL_ALLOWED_USERS",
]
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
    from cron.scheduler import _resolve_cron_disabled_toolsets, _resolve_cron_enabled_toolsets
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

    # 3. the secret names are not passed to the sandbox
    refused = register_env_passthrough(FAKE_SECRET_NAMES)
    check(
        sorted(refused) == sorted(FAKE_SECRET_NAMES),
        f"passthrough refuses every secret name (accepted: {sorted(set(FAKE_SECRET_NAMES) - set(refused))})",
    )
    check(register_env_passthrough([CONTROL_NAME]) == [], "control: a plain name is accepted")

    print(f"{'FAILED' if failures else 'PASSED'}: {len(failures)} failure(s)")
    sys.exit(1 if failures else 0)


main()
