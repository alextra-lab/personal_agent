"""Fail-closed check of the Hermes managed overlay (FRE-1842).

Hermes ignores an unreadable or unparsable managed file and only logs a warning. Then the Webapp
would start with a user config that a signed-in user can change (`terminal.backend: local` runs a
model command in the Hermes process). This script exits 1 unless the overlay is really in force.

It runs in two places, with the same image and the same overlay mount:
  - the one-shot compose service `hermes-overlay-check`, which `hermes` waits for
    (`service_completed_successfully`): a bad overlay stops `hermes` from starting;
  - the `healthcheck` of `hermes`: a file that goes bad later turns the container unhealthy.

It reads the file the way Hermes does (`hermes_cli.managed_scope`, strict mode, which raises instead of
ignoring), as the user that runs Hermes (uid 10001), and then asks `load_config()` for the effective
values. It prints names only.

Run: `/opt/hermes/.venv/bin/python /opt/check-overlay.py` (HERMES_HOME set, as for Hermes).
"""

# mypy: disable-error-code="import-not-found"
from __future__ import annotations

import os
import sys

PINNED_KEYS = (
    "terminal.backend",
    "platform_toolsets.signal",
    "platform_toolsets.cron",
    "platform_toolsets.cli",
    "agent.disabled_toolsets",
    "memory.write_approval",
    "skills.write_approval",
    # FRE-1856. The memory provider of the Hindsight trial.
    "memory.provider",
    # FRE-1854. A shell hook runs only if its (event, command) pair is in the consent file, and the
    # shipper reads INFO and above. `hooks.*` is NOT here: hermes-config overwrites config.yaml before
    # this check runs, so a pinned `hooks.*` would stop Hermes from starting after a rollback.
    "hooks_auto_accept",
    "logging.level",
)


def problems() -> list[str]:
    """Return one line for each fault of the managed overlay (an empty list means it is in force)."""
    # HERMES_MANAGED=true (compose) makes Hermes refuse to initialise a home: this check only reads. The overlay
    # does not depend on that variable.
    os.environ.pop("HERMES_MANAGED", None)
    from hermes_cli import managed_scope

    found: list[str] = []
    managed_dir = managed_scope.get_managed_dir()
    if managed_dir is None:
        return ["the managed directory is missing (HERMES_MANAGED_DIR or /etc/hermes)"]
    path = managed_dir / "config.yaml"
    if not path.is_file():
        return [f"{path} is not a regular file (a missing bind source becomes a directory)"]
    if not os.access(path, os.R_OK):
        return [f"{path} is not readable by uid {os.getuid()}"]
    try:
        managed_scope.invalidate_managed_cache()
        managed_scope.load_managed_config(strict=True)
    except Exception as exc:  # strict mode raises on a read or parse failure: report the class only
        return [f"{path} cannot be loaded: {type(exc).__name__}"]
    for key in PINNED_KEYS:
        if not managed_scope.is_key_managed(key):
            found.append(f"the overlay does not pin {key}")
    if managed_scope.pinned_terminal_backend() != "docker":
        found.append("the overlay does not pin terminal.backend to docker")
    from hermes_cli.config import apply_terminal_config_to_env, load_config
    from hermes_cli.env_loader import load_hermes_dotenv

    os.environ.pop("TERMINAL_ENV", None)
    load_hermes_dotenv()
    apply_terminal_config_to_env(env=None, override=True)
    if os.environ.get("TERMINAL_ENV") != "docker":
        found.append("the effective TERMINAL_ENV is not docker")
    config = load_config()
    if config.get("terminal", {}).get("backend") != "docker":
        found.append("the effective terminal.backend is not docker")
    for section in ("memory", "skills"):
        if config.get(section, {}).get("write_approval") is not True:
            found.append(f"the effective {section}.write_approval is not true")
    if config.get("memory", {}).get("provider") != "hindsight":
        found.append("the effective memory.provider is not hindsight")
    if config.get("hooks_auto_accept") is not False:
        found.append("the effective hooks_auto_accept is not false")
    if str(config.get("logging", {}).get("level", "")).upper() != "INFO":
        found.append("the effective logging.level is not INFO")
    return found


def main() -> None:
    """Print the faults or the ok line. Exit 1 on any fault, also when the check itself fails."""
    try:
        found = problems()
    except Exception as exc:  # any failure to check is a failure
        found = [f"the check itself failed: {type(exc).__name__}"]
    for line in found:
        print(f"FAILED {line}")
    if not found:
        print(
            "ok the managed overlay is in force (terminal.backend docker, both write approvals on)"
        )
    sys.exit(1 if found else 0)


main()
