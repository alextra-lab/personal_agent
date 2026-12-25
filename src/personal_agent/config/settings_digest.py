"""Salted digests of every effective ``AppConfig`` setting (FRE-1992).

The parity check of the evaluation copy (``scripts/eval/eval_env_parity.py``) compares the
effective settings of the production gateway with those of the copy. The two run on different
machines, and a value must not leave either of them. So each side prints one HMAC-SHA256 digest per
setting, keyed with a salt that both sides share, and the check compares the digests.

Run it inside the gateway image, with the Python of the image (not ``uv run``)::

    python -m personal_agent.config.settings_digest                # fresh salt (production side)
    python -m personal_agent.config.settings_digest --salt <salt>  # the salt of the other side

The settings load prints log lines to stdout, and those lines hold values. So the manifest is the
one line that starts with :data:`LINE_PREFIX`. A reader filters for that line.

What it reads: the settings as a fresh process of the image loads them (environment, env file
and defaults). A saved choice of the owner in the override store applies only inside the running
gateway, so it is not in this manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import secrets
import sys
from collections.abc import Mapping, Sequence
from enum import Enum
from pathlib import PurePath
from typing import TYPE_CHECKING

from pydantic import BaseModel, SecretStr

if TYPE_CHECKING:
    from personal_agent.config.settings import AppConfig

#: Kind and version of the manifest. ``scripts/eval/eval_env_parity.py`` checks both.
MANIFEST_KIND = "effective_settings"
MANIFEST_VERSION = 1
#: The manifest line starts with this text. Log lines of the settings load do not.
LINE_PREFIX = "SETTINGS_DIGEST "


def canonical(value: object) -> object:
    """Turn a setting value into a JSON value that is the same in every process.

    A secret is unwrapped, so that two different secrets give two different digests. A set is
    sorted, because its order depends on the hash seed of the process.

    Args:
        value: The value of one ``AppConfig`` field.

    Returns:
        A JSON-ready value.

    Raises:
        TypeError: The type has no stable form. A new field type must be added here.
    """
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, Enum):
        return canonical(value.value)
    if isinstance(value, PurePath):
        return str(value)
    if isinstance(value, BaseModel):
        return canonical(dict(value))
    if isinstance(value, Mapping):
        return {str(k): canonical(v) for k, v in value.items()}
    if isinstance(value, set | frozenset):
        return sorted((canonical(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, list | tuple):
        return [canonical(v) for v in value]
    raise TypeError(f"no stable form for a setting of type {type(value).__name__}")


def digest_settings(config: AppConfig, salt: str) -> dict[str, str]:
    """Compute the salted digest of every field of a settings object.

    Args:
        config: The settings object.
        salt: The salt that the two sides share.

    Returns:
        Field name to a hex digest of ``name=<value as JSON>``. No value is in the result.

    Raises:
        TypeError: A field has a type that :func:`canonical` does not know.
    """
    digests: dict[str, str] = {}
    for name in sorted(type(config).model_fields):
        text = json.dumps(canonical(getattr(config, name)), sort_keys=True, separators=(",", ":"))
        digests[name] = hmac.new(
            salt.encode(), f"{name}={text}".encode(), hashlib.sha256
        ).hexdigest()
    return digests


def build_manifest(config: AppConfig, salt: str | None = None) -> dict[str, object]:
    """Build the manifest of one settings object.

    Args:
        config: The settings object.
        salt: The salt. A fresh random one by default.

    Returns:
        A JSON-ready mapping with the kind, the version, the salt and the digests.
    """
    used_salt = salt or secrets.token_hex(16)
    return {
        "kind": MANIFEST_KIND,
        "version": MANIFEST_VERSION,
        "salt": used_salt,
        "digests": digest_settings(config, used_salt),
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Print the manifest of the settings of this process.

    Args:
        argv: Arguments. Defaults to ``sys.argv[1:]``.

    Returns:
        0 on success.
    """
    parser = argparse.ArgumentParser(description="Print salted digests of the effective settings.")
    parser.add_argument("--salt", default=None, help="The salt of the other side. Default: fresh.")
    args = parser.parse_args(argv)
    from personal_agent.config.settings import get_settings

    manifest = build_manifest(get_settings(), args.salt)
    sys.stdout.write(LINE_PREFIX + json.dumps(manifest, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
