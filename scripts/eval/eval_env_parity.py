r"""FRE-1925 AC-3 — compare the eval gateway settings of two env files without printing a secret.

`docker-compose.eval.yml` interpolates the behaviour settings of FRE-1372 (and the credentials of
the two cloud roles) from an env file. On the VPS that file is production's. On the Mac it is a
file that is built from the secret store. The two files live on different machines, and production's
file never leaves the VPS. So the check has two steps.

On the VPS, export a manifest. It holds the value of each non-secret name, and a salted digest
(HMAC-SHA256) of each secret value::

    uv run python -m scripts.eval.eval_env_parity manifest --env-file /opt/seshat/.env > manifest.json

On the Mac, compare the Mac env file with the manifest::

    uv run python -m scripts.eval.eval_env_parity check --env-file <mac env> --against manifest.json

The output has one line per name: ``MATCH``, ``DIFF``, ``MISSING`` or ``DUMMY``. A secret is never
printed, and neither is its digest. A non-secret value is printed on a ``DIFF`` line. The exit code
is 0 when every name is ``MATCH`` or ``DUMMY`` (a secret that you named in ``--allow-dummy``).

That check holds only the names that the compose file passes. FRE-1992 adds a second check of ALL
effective settings (``AppConfig`` fields), because a setting that the copy does not pass falls to
its default and the first check cannot see it. Each side runs ``personal_agent.config.settings_digest``
inside its gateway image. The output holds salted digests and no value. ``settings-check`` compares
the two manifests. A difference that is not in ``config/eval_parity_allowed_differences.yaml``
fails, and the output names the setting and nothing else::

    docker exec <production gateway> python -m personal_agent.config.settings_digest | grep '^SETTINGS_DIGEST ' > prod.json
    <copy gateway> python -m personal_agent.config.settings_digest --salt <salt of prod.json> | \
        uv run python -m scripts.eval.eval_env_parity settings-check --production prod.json --copy -

``make eval-parity-settings`` and ``make eval-mac-parity`` run these steps. Saved choices of the
owner (the override store) apply only inside the running gateway, so they are not in the manifest.

The names come from the compose file, never from a list in this module: each environment key of an
eval gateway whose value interpolates the variable of the same name. A new behaviour key in
``docker-compose.eval.yml`` is in the check at once. The manifest holds digests that can be
guessed offline for a low-entropy value: keep it off the repository and out of tickets, and delete
it after the check.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import secrets
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from dotenv import dotenv_values

_COMPOSE_FILE = "docker-compose.eval.yml"
_MAC_COMPOSE_FILE = "docker-compose.eval.mac.yml"
_GATEWAYS = ("seshat-gateway-control", "seshat-gateway-treatment")
_INTERPOLATION = re.compile(r"\$\{([A-Z][A-Z0-9_]*)")
_MANIFEST_VERSION = 1
# FRE-1992: the manifest of the effective settings. The same text is in
# personal_agent/config/settings_digest.py (that module runs inside the image, and this one does not
# import it). A test compares the two.
_SETTINGS_KIND = "effective_settings"
_SETTINGS_VERSION = 1
_SETTINGS_LINE_PREFIX = "SETTINGS_DIGEST "
_ALLOWED_FILE = "config/eval_parity_allowed_differences.yaml"
_ALLOWED_CATEGORIES = frozenset({"address", "credential", "off_on_purpose", "build"})

#: Names whose value is a credential or personal data. They are compared by digest and never
#: printed. A test fails when a name that looks like a credential is not in this set.
SECRET_NAMES: frozenset[str] = frozenset(
    {
        "AGENT_ANTHROPIC_API_KEY",
        "AGENT_OPENAI_API_KEY",
        "AGENT_MANAGED_EMBEDDING_TOKEN",
        "AGENT_VOYAGE_API_KEY",
        "AGENT_OWNER_EMAIL",
        "AGENT_OWNER_NAME",
    }
)

Status = Literal[
    "MATCH", "DIFF", "MISSING", "DUMMY", "ALLOWED", "ONLY_IN_PRODUCTION", "ONLY_IN_COPY"
]


@dataclass(frozen=True)
class Finding:
    """The result for one name.

    Attributes:
        name: The variable name.
        status: ``MATCH``, ``DIFF``, ``MISSING`` (set in production, empty here), or ``DUMMY``
            (a secret that differs and that the caller allowed). The settings check adds
            ``ALLOWED`` (a difference that the committed list allows), ``ONLY_IN_PRODUCTION`` and
            ``ONLY_IN_COPY`` (a setting that only one image has).
        detail: A short text with no secret value in it.
    """

    name: str
    status: Status
    detail: str = ""

    @property
    def ok(self) -> bool:
        """Return whether this finding passes the check."""
        return self.status in ("MATCH", "DUMMY", "ALLOWED")


def repo_root() -> Path:
    """Return the repository root without importing ``personal_agent``.

    Returns:
        The directory that holds ``docker-compose.eval.yml``.
    """
    return Path(__file__).resolve().parent.parent.parent


def parity_names(compose_file: Path | None = None) -> list[str]:
    """List the names that the check compares.

    Args:
        compose_file: One compose file to read. Defaults to ``docker-compose.eval.yml`` and the
            Mac override ``docker-compose.eval.mac.yml`` of the repository (the Mac file adds
            ``AGENT_VOYAGE_API_KEY``, FRE-1925).

    Returns:
        Each variable that an eval gateway reads under its own name, sorted. Variables that the
        stack deliberately keeps apart from production (``EVAL_*``, ``SESHAT_APP_EVAL_PASSWORD``)
        are not read under their own name, so they are not in the list.
    """
    paths = (
        [compose_file]
        if compose_file is not None
        else [repo_root() / _COMPOSE_FILE, repo_root() / _MAC_COMPOSE_FILE]
    )
    names: set[str] = set()
    for path in paths:
        document = yaml.safe_load(path.read_text())
        for service in _GATEWAYS:
            environment = document["services"][service]["environment"]
            for key, value in environment.items():
                match = _INTERPOLATION.search(str(value))
                if match is not None and match.group(1) == key:
                    names.add(key)
    return sorted(names)


def read_values(env_file: Path, names: Iterable[str]) -> dict[str, str]:
    """Read the named variables of an env file. An absent name reads as an empty string.

    Args:
        env_file: The env file. It is parsed, never sourced.
        names: The names to read.

    Returns:
        A mapping from each name to its value (``""`` for absent or empty), the way compose reads
        it.

    Raises:
        FileNotFoundError: ``env_file`` does not exist.
    """
    if not env_file.is_file():
        raise FileNotFoundError(f"env file not found: {env_file.name}")
    parsed = dotenv_values(env_file, interpolate=False)
    return {name: parsed.get(name) or "" for name in names}


def _digest(salt: str, name: str, value: str) -> str:
    return hmac.new(salt.encode(), f"{name}={value}".encode(), hashlib.sha256).hexdigest()


def build_manifest(values: Mapping[str, str], *, salt: str | None = None) -> dict[str, object]:
    """Build the manifest of one env file.

    Args:
        values: Name to value, from :func:`read_values`.
        salt: The salt of the digests. A fresh random one by default.

    Returns:
        A JSON-ready mapping. A non-secret entry holds its value. A secret entry holds a salted
        digest, or ``empty`` when the value is empty.
    """
    used_salt = salt or secrets.token_hex(16)
    entries: dict[str, dict[str, object]] = {}
    for name, value in sorted(values.items()):
        if name not in SECRET_NAMES:
            entries[name] = {"value": value}
        elif value == "":
            entries[name] = {"empty": True}
        else:
            entries[name] = {"digest": _digest(used_salt, name, value)}
    return {"version": _MANIFEST_VERSION, "salt": used_salt, "entries": entries}


def compare(
    manifest: Mapping[str, object],
    local: Mapping[str, str],
    *,
    allow_dummy: frozenset[str] = frozenset(),
) -> list[Finding]:
    """Compare local values with a manifest.

    Args:
        manifest: The manifest of production's env file.
        local: Name to value of the local env file.
        allow_dummy: Secret names whose local value may differ (a dummy on purpose).

    Returns:
        One finding per name in the manifest, sorted by name. A name that the local file lacks
        counts as empty.

    Raises:
        ValueError: The manifest has an unknown version or a malformed entry.
    """
    if manifest.get("version") != _MANIFEST_VERSION:
        raise ValueError("unknown manifest version")
    salt = manifest["salt"]
    entries = manifest["entries"]
    if not isinstance(salt, str) or not isinstance(entries, dict):
        raise ValueError("malformed manifest")
    findings: list[Finding] = []
    for name, entry in sorted(entries.items()):
        mine = local.get(name, "")
        if "value" in entry:
            findings.append(_compare_plain(name, str(entry["value"]), mine))
        elif entry.get("empty"):
            findings.append(_compare_secret(name, None, mine, salt, allow_dummy))
        elif "digest" in entry:
            findings.append(_compare_secret(name, str(entry["digest"]), mine, salt, allow_dummy))
        else:
            raise ValueError(f"malformed manifest entry for {name}")
    return findings


def _compare_plain(name: str, production: str, local: str) -> Finding:
    if production == local:
        return Finding(name, "MATCH", "same value" if production else "both empty")
    if local == "":
        return Finding(name, "MISSING", f"production={production!r}, local is empty")
    return Finding(name, "DIFF", f"production={production!r}, local={local!r}")


def _compare_secret(
    name: str, digest: str | None, local: str, salt: str, allow_dummy: frozenset[str]
) -> Finding:
    if digest is None and local == "":
        return Finding(name, "MATCH", "secret, both empty")
    if (
        digest is not None
        and local != ""
        and hmac.compare_digest(digest, _digest(salt, name, local))
    ):
        return Finding(name, "MATCH", "secret, values match")
    if name in allow_dummy and local != "":
        return Finding(name, "DUMMY", "secret, differs, allowed as a dummy")
    if local == "":
        return Finding(name, "MISSING", "secret is set in production, empty here")
    return Finding(name, "DIFF", "secret, values differ (not shown)")


def render(findings: Sequence[Finding], *, hide_match: bool = False) -> str:
    """Render findings, one line per name, with no secret in them.

    Args:
        findings: The result of :func:`compare`.
        hide_match: Leave out the lines of the names that match (for the long settings list).

    Returns:
        The text to print, ending with a summary line.
    """
    lines = [
        f"{f.status:<8} {f.name}  {f.detail}".rstrip()
        for f in findings
        if not (hide_match and f.status == "MATCH")
    ]
    failed = [f.name for f in findings if not f.ok]
    lines.append(
        "PARITY OK" if not failed else f"PARITY FAILED: {len(failed)} of {len(findings)} names"
    )
    return "\n".join(lines)


@dataclass(frozen=True)
class AllowedDifference:
    """One setting that may differ between production and the copy.

    Attributes:
        category: ``address``, ``credential``, ``off_on_purpose`` or ``build``.
        reason: Why the copy differs on purpose.
    """

    category: str
    reason: str


def load_allowed(path: Path | None = None) -> dict[str, AllowedDifference]:
    """Read the committed list of allowed differences.

    Args:
        path: The YAML file. Defaults to ``config/eval_parity_allowed_differences.yaml``.

    Returns:
        Setting name to its category and reason.

    Raises:
        ValueError: An entry has no name, an unknown category, an empty reason, or a name twice.
    """
    document = yaml.safe_load((path or repo_root() / _ALLOWED_FILE).read_text())
    allowed: dict[str, AllowedDifference] = {}
    for entry in document["allowed"]:
        name, category, reason = entry.get("name"), entry.get("category"), entry.get("reason")
        if not name or category not in _ALLOWED_CATEGORIES or not str(reason or "").strip():
            raise ValueError(f"malformed allowed entry: {name!r}")
        if name in allowed:
            raise ValueError(f"allowed entry twice: {name}")
        allowed[name] = AllowedDifference(category, str(reason).strip())
    return allowed


def parse_settings_manifest(text: str) -> dict[str, object]:
    """Read a manifest from the output of ``settings_digest``.

    Args:
        text: The raw output. Only the line that starts with ``SETTINGS_DIGEST `` counts, or the
            whole text when it is one JSON document. Log lines of the settings load are ignored.

    Returns:
        The manifest.

    Raises:
        ValueError: There is no manifest, or its kind or version is wrong.
    """
    lines = [ln for ln in text.splitlines() if ln.startswith(_SETTINGS_LINE_PREFIX)]
    body = lines[-1].removeprefix(_SETTINGS_LINE_PREFIX) if lines else text
    try:
        manifest = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError("no settings manifest in the input") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("kind") != _SETTINGS_KIND
        or manifest.get("version") != _SETTINGS_VERSION
        or not isinstance(manifest.get("salt"), str)
        or not isinstance(manifest.get("digests"), dict)
    ):
        raise ValueError("not a settings manifest of a known version")
    return manifest


def compare_settings(
    production: Mapping[str, object],
    copy: Mapping[str, object],
    allowed: Mapping[str, AllowedDifference],
    *,
    allow_dummy: frozenset[str] = frozenset(),
) -> list[Finding]:
    """Compare the digests of the effective settings of production and of the copy.

    Args:
        production: The manifest of the production gateway.
        copy: The manifest of the copy, made with the salt of ``production``.
        allowed: The committed list of allowed differences.
        allow_dummy: Setting names whose secret value may differ in this run (a dummy key).

    Returns:
        One finding per setting that either side has, sorted by name. A finding holds a name and a
        status, never a value.

    Raises:
        ValueError: The two manifests use different salts, so no digest can match.
    """
    if production["salt"] != copy["salt"]:
        raise ValueError("the two manifests use different salts: run the copy with --salt")
    mine, theirs = production["digests"], copy["digests"]
    assert isinstance(mine, dict) and isinstance(theirs, dict)
    findings: list[Finding] = []
    for name in sorted(set(mine) | set(theirs)):
        if name in mine and name in theirs and hmac.compare_digest(mine[name], theirs[name]):
            findings.append(Finding(name, "MATCH"))
        elif name in allow_dummy:
            findings.append(Finding(name, "DUMMY", "allowed as a dummy in this run"))
        elif name in allowed:
            findings.append(Finding(name, "ALLOWED", allowed[name].reason))
        elif name not in theirs:
            findings.append(
                Finding(name, "ONLY_IN_PRODUCTION", "the copy image has no such setting")
            )
        elif name not in mine:
            findings.append(
                Finding(name, "ONLY_IN_COPY", "the production image has no such setting")
            )
        else:
            findings.append(Finding(name, "DIFF", "differs, value not shown"))
    return findings


def _dummy_setting_name(env_name: str) -> str:
    """Return the ``AppConfig`` field of an ``AGENT_`` secret name (``AGENT_X_KEY`` gives ``x_key``)."""
    return env_name.removeprefix("AGENT_").lower()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI.

    Args:
        argv: Arguments. Defaults to ``sys.argv[1:]``.

    Returns:
        0 on success, 1 when a name fails, 2 on a usage or file error.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    commands = parser.add_subparsers(dest="command", required=True)

    export = commands.add_parser("manifest", help="Print the manifest of an env file as JSON.")
    export.add_argument("--env-file", type=Path, required=True)

    check = commands.add_parser("check", help="Compare an env file with a manifest or a file.")
    check.add_argument("--env-file", type=Path, required=True, help="The Mac env file.")
    source = check.add_mutually_exclusive_group(required=True)
    source.add_argument("--against", type=Path, help="A manifest from the `manifest` command.")
    source.add_argument("--against-env-file", type=Path, help="Another env file on this machine.")
    check.add_argument(
        "--allow-dummy",
        action="append",
        default=[],
        metavar="NAME",
        help="A secret name whose local value is a dummy on purpose. Repeat for more names.",
    )

    settings_check = commands.add_parser(
        "settings-check", help="Compare the digests of all effective settings (FRE-1992)."
    )
    settings_check.add_argument("--production", type=Path, required=True)
    settings_check.add_argument("--copy", required=True, help="A file, or - for standard input.")
    settings_check.add_argument("--allowed", type=Path, default=None)
    settings_check.add_argument("--allow-dummy", action="append", default=[], metavar="NAME")

    salt_command = commands.add_parser(
        "settings-salt", help="Print the salt of a settings manifest."
    )
    salt_command.add_argument("--production", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.command in ("settings-check", "settings-salt"):
        return _run_settings_command(args)
    names = parity_names()
    try:
        if args.command == "manifest":
            sys.stdout.write(json.dumps(build_manifest(read_values(args.env_file, names))) + "\n")
            return 0
        unknown = [n for n in args.allow_dummy if n not in SECRET_NAMES]
        if unknown:
            sys.stderr.write(f"--allow-dummy takes secret names only: {', '.join(unknown)}\n")
            return 2
        if args.against is not None:
            manifest = json.loads(args.against.read_text())
        else:
            manifest = build_manifest(read_values(args.against_env_file, names))
        findings = compare(
            manifest, read_values(args.env_file, names), allow_dummy=frozenset(args.allow_dummy)
        )
    except (FileNotFoundError, ValueError, KeyError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"parity check error: {type(exc).__name__}: {exc}\n")
        return 2
    sys.stdout.write(render(findings) + "\n")
    return 0 if all(f.ok for f in findings) else 1


def _run_settings_command(args: argparse.Namespace) -> int:
    """Run ``settings-check`` or ``settings-salt``. Return 0, 1 (a setting fails) or 2 (an error)."""
    try:
        production = parse_settings_manifest(args.production.read_text())
        if args.command == "settings-salt":
            sys.stdout.write(str(production["salt"]) + "\n")
            return 0
        unknown = [n for n in args.allow_dummy if n not in SECRET_NAMES]
        if unknown:
            sys.stderr.write(f"--allow-dummy takes secret names only: {', '.join(unknown)}\n")
            return 2
        copy_text = sys.stdin.read() if args.copy == "-" else Path(args.copy).read_text()
        findings = compare_settings(
            production,
            parse_settings_manifest(copy_text),
            load_allowed(args.allowed),
            allow_dummy=frozenset(_dummy_setting_name(n) for n in args.allow_dummy),
        )
    except (FileNotFoundError, ValueError, KeyError, yaml.YAMLError) as exc:
        sys.stderr.write(f"parity check error: {type(exc).__name__}: {exc}\n")
        return 2
    sys.stdout.write(render(findings, hide_match=True) + "\n")
    return 0 if all(f.ok for f in findings) else 1


if __name__ == "__main__":
    sys.exit(main())
