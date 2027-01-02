"""Cross-config guard checks (ADR-0099 D1/D4, FRE-649 — stage 1).

Shared by ``scripts/check_config.py`` (the CI/pre-commit CLI) and the tiered
startup hook in ``settings.py``, so there is exactly one implementation of
each check — never a second copy that can drift from the first.

Checks the intent declared in ``config/model_roles.yaml`` against the real
per-profile model-definition YAMLs and the documented environment template
(``.env.example``):

* **Forbidden-role divergence** (policy) — a role marked ``divergence: forbidden``
  resolves to different (but individually valid) models across active profiles.
* **Dangling model reference** (safety) — a role's resolved model name does not
  exist as a key under its active profile's ``models:`` mapping.
* **Committed secret** (safety) — a live (uncommented) assignment of an
  ``AppConfig`` secret-marked field's env var to a non-placeholder value in a
  tracked YAML or ``.env.example``.
* **Orphan ``.env`` key** (policy) — a documented ``AGENT_*`` key in
  ``.env.example`` that binds no ``AppConfig`` field.
* **Undocumented field** (policy) — an ``AppConfig`` field with no (or
  whitespace-only) ``description`` (ADR-0099 D4).
* **Secret field plaintext default** (policy) — a secret-marked field whose
  Python default is a real (non-empty, unexempted) value, or a field carrying
  the exemption key without the ``secret`` marker itself (metadata misuse).
* **Budget-role coverage** (safety, FRE-989) — ``ModelRole``, the cost-gate
  factory-name → budget-lane map and ``config/governance/budget.yaml`` must
  agree pairwise, and every declared role must be either capped or explicitly
  declared uncapped. A role present on one side only bills to the wrong budget
  with no signal at any layer.

Severity classes follow the ADR-0099 D4 table: safety findings hard-fail both
CI and (via the startup hook) process boot; policy findings hard-fail CI/
pre-commit but only warn-loud at startup.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml  # type: ignore[import-untyped]

if TYPE_CHECKING:
    from pydantic.fields import FieldInfo

    from personal_agent.config.settings import AppConfig
    from personal_agent.llm_client.models import Dialect

# model_loader.py imports from this module (resolve_role_model_key, ADR-0099
# D1 stage 2) — this module must never import model_loader.py back, or that
# becomes a cycle.

Severity = Literal["safety", "policy"]
#: A parsed YAML mapping (matrix, model-definition file, or role sub-mapping).
JSONDict = dict[str, object]

_EXEMPTION_RE = re.compile(r"#\s*fre-649-allow")

# A live (uncommented) KEY = value / KEY: value assignment line.
_ASSIGNMENT_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*(.+?)\s*$")

# Values that never count as a committed secret: shell interpolation, or the
# repo's angle-bracket placeholder convention (see .env.example).
_SAFE_VALUE_RE = re.compile(r"^(\$\{.*\}|<.*>)$")

# A per-profile role-assignment header (ADR-0099 D1 stage 2, FRE-650, retired these from
# config/*.yaml — role assignment lives only in config/model_roles.yaml).
_ROLE_HEADER_RE = re.compile(
    r"^\s*(entity_extraction|captains_log|session_summary|insights|compressor|embedding"
    r"|reranker)_role\s*:"
)

# Files scanned for committed secrets, relative to a fixture/repo root.
_SECRET_SCAN_GLOBS: tuple[str, ...] = (
    "config/*.yaml",
    "config/*.yml",
    "config/governance/*.yaml",
    ".env.example",
    "docker-compose*.yml",
)

# AGENT_-namespace .env.example keys legitimately consumed outside AppConfig
# (model-loader endpoints, infra scripts) — kept in sync with the equivalent
# allow-list in scripts/audit/config_inventory.py.
_KNOWN_ENV_ONLY: frozenset[str] = frozenset(
    {
        "AGENT_EMBEDDING_ENDPOINT",
        "AGENT_RERANKER_ENDPOINT",
        "AGENT_MCP_SECRETS_FILE",
        "AGENT_GATEWAY_TOKEN_PWA",
        "AGENT_GATEWAY_TOKEN_EXTERNAL_AGENT",
        "AGENT_CLOUDFLARE_TUNNEL_TOKEN",
    }
)


@dataclass(frozen=True)
class Finding:
    """A single guard violation."""

    check: str
    severity: Severity
    message: str

    def __str__(self) -> str:  # pragma: no cover - trivial
        """Render as ``[severity] check: message`` for CLI/log output."""
        return f"[{self.severity}] {self.check}: {self.message}"


def repo_root() -> Path:
    """Resolve the repository root (four levels up from this file).

    Mirrors the same convention already used by ``env_loader.load_env_files``
    and ``validators.resolve_path``, so all three agree on what "the repo" is
    regardless of the caller's current working directory.
    """
    return Path(__file__).resolve().parent.parent.parent.parent


def _strip_inline_comment(value: str) -> str:
    """Strip a trailing quote/whitespace so 'sk-ant-...' and "sk-ant-..." compare equal."""
    return value.strip().strip("'\"")


def _is_secret_marked(field: FieldInfo) -> bool:
    """A field is "secret" iff its ``json_schema_extra`` carries ``secret: True``.

    ADR-0099 D2 — derived from AppConfig metadata, no separately-edited list.
    The single predicate every secret-aware check (env-var mapping, plaintext-
    default detection) shares, so the marking convention can never drift
    out of sync between call sites.
    """
    extra = field.json_schema_extra
    return isinstance(extra, dict) and bool(extra.get("secret"))


def _secret_field_env_vars() -> dict[str, str]:
    """Map every accepted env-var spelling of a secret-marked field to its field name.

    Both the always-valid ``AGENT_<FIELD>`` spelling and a declared ``alias``
    (if any) are included, since either binds the field at runtime.
    """
    from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

    mapping: dict[str, str] = {}
    for name, field in AppConfig.model_fields.items():
        if not _is_secret_marked(field):
            continue
        mapping[f"AGENT_{name.upper()}"] = name
        if isinstance(field.alias, str) and field.alias:
            mapping[field.alias] = name
    return mapping


def _load_yaml(path: Path) -> JSONDict:
    if not path.is_file():
        return {}
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    return content if isinstance(content, dict) else {}


def _resolved_model_definition(profile_yaml: JSONDict, model_name: str) -> JSONDict | None:
    models = profile_yaml.get("models")
    if not isinstance(models, dict):
        return None
    definition = models.get(model_name)
    return definition if isinstance(definition, dict) else None


def load_matrix(root: Path) -> JSONDict:
    """Load ``config/model_roles.yaml`` under *root*, or ``{}`` if absent/empty."""
    return _load_yaml(root / "config" / "model_roles.yaml")


def load_deployment_manifest(root: Path) -> JSONDict:
    """Load ``config/deployment.yaml`` under *root*, or ``{}`` if absent/empty."""
    return _load_yaml(root / "config" / "deployment.yaml")


# ── Substrate backend-selection seam (ADR-0112 D3 / AC-2, FRE-816) ────────────

#: The D3 canonical substrate components every profile in ``config/substrate.yaml``
#: must declare. A profile omitting any of these is exactly ADR-0112 AC-2's
#: "fails if any D3-listed component is hardcoded/omitted" — an embedder-only
#: seam, or one omitting the search/vector index, must fail the guard.
REQUIRED_SUBSTRATE_COMPONENTS: frozenset[str] = frozenset(
    {"postgres", "neo4j", "elasticsearch", "embedder", "reranker", "slm", "vector_index"}
)

#: The source-grammar prefixes a substrate row's ``source`` may use (see
#: config/substrate.yaml + substrate.py). Kept here so the guard and the
#: resolver agree on one vocabulary.
_SUBSTRATE_SOURCE_KINDS: frozenset[str] = frozenset({"setting", "model_endpoint", "backed_by"})
_SUBSTRATE_BACKEND_KINDS: frozenset[str] = frozenset({"local", "managed"})


def load_substrate_manifest(root: Path) -> JSONDict:
    """Load ``config/substrate.yaml`` under *root*, or ``{}`` if absent/empty."""
    return _load_yaml(root / "config" / "substrate.yaml")


def _appconfig_field_names() -> frozenset[str]:
    """Every declared ``AppConfig`` field name (for ``setting:<field>`` validation)."""
    from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

    return frozenset(AppConfig.model_fields.keys())


def _check_substrate_row(
    profile: str,
    component: str,
    row: object,
    app_fields: frozenset[str],
    matrix_roles: JSONDict,
    declared_components: frozenset[str],
) -> list[Finding]:
    """Validate one ``(profile, component)`` row's ``kind`` + ``source`` reference."""
    findings: list[Finding] = []
    where = f"substrate profile '{profile}' component '{component}'"
    if not isinstance(row, dict):
        return [Finding("substrate_manifest_shape", "policy", f"{where}: not a mapping")]

    kind = row.get("kind")
    if kind not in _SUBSTRATE_BACKEND_KINDS:
        findings.append(
            Finding(
                "substrate_manifest_shape",
                "policy",
                f"{where}: invalid kind {kind!r} (expected one of {sorted(_SUBSTRATE_BACKEND_KINDS)})",
            )
        )

    source = row.get("source")
    if not isinstance(source, str) or ":" not in source:
        findings.append(
            Finding(
                "substrate_manifest_shape",
                "policy",
                f"{where}: source {source!r} must be '<kind>:<ref>' "
                f"(kinds: {sorted(_SUBSTRATE_SOURCE_KINDS)})",
            )
        )
        return findings

    source_kind, ref = source.split(":", 1)
    if source_kind not in _SUBSTRATE_SOURCE_KINDS:
        findings.append(
            Finding(
                "substrate_manifest_shape",
                "policy",
                f"{where}: unknown source kind {source_kind!r} in {source!r}",
            )
        )
    elif source_kind == "setting" and ref not in app_fields:
        findings.append(
            Finding(
                "substrate_source_dangling",
                "policy",
                f"{where}: source {source!r} names AppConfig field {ref!r} which does not exist",
            )
        )
    elif source_kind == "model_endpoint" and ref not in matrix_roles:
        findings.append(
            Finding(
                "substrate_source_dangling",
                "policy",
                f"{where}: source {source!r} names model role {ref!r} which is not declared "
                "in config/model_roles.yaml bindings:",
            )
        )
    elif source_kind == "backed_by" and ref not in declared_components:
        findings.append(
            Finding(
                "substrate_source_dangling",
                "policy",
                f"{where}: source {source!r} references component {ref!r} which this "
                "profile does not declare",
            )
        )
    return findings


def check_substrate_manifest(root: Path) -> list[Finding]:
    """ADR-0112 AC-2 — every profile declares all D3 components; every source is well-formed.

    A component **omitted** from a profile is exactly AC-2's failure mode ("fails
    if any D3-listed component is hardcoded/omitted — an embedder-only seam, or
    one omitting the search/vector index, must fail this"). Also validates each
    row's ``kind`` and ``source`` reference so a malformed manifest is caught in
    CI/pre-commit, not at boot. All findings are ``policy`` (block CI/pre-commit;
    never wedge startup), consistent with the deployment-manifest checks.

    A **missing** ``config/substrate.yaml`` yields no findings (a fixture/test
    root legitimately has none) — mirroring the deployment-manifest checks.
    """
    manifest = load_substrate_manifest(root)
    if not manifest:
        return []

    profiles = manifest.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        return [
            Finding(
                "substrate_manifest_shape",
                "policy",
                "config/substrate.yaml declares no non-empty 'profiles:' mapping",
            )
        ]

    raw_bindings = load_matrix(root).get("bindings", {})
    matrix_roles: JSONDict = raw_bindings if isinstance(raw_bindings, dict) else {}
    app_fields = _appconfig_field_names()

    findings: list[Finding] = []
    for profile, rows in profiles.items():
        if not isinstance(rows, dict):
            findings.append(
                Finding(
                    "substrate_manifest_shape",
                    "policy",
                    f"substrate profile '{profile}' is not a mapping of components",
                )
            )
            continue
        declared = frozenset(rows.keys())
        for component in sorted(REQUIRED_SUBSTRATE_COMPONENTS - declared):
            findings.append(
                Finding(
                    "substrate_component_missing",
                    "policy",
                    f"substrate profile '{profile}' omits required component '{component}' "
                    "(ADR-0112 AC-2 — every D3 component must be selectable by profile)",
                )
            )
        for component, row in rows.items():
            findings.extend(
                _check_substrate_row(profile, component, row, app_fields, matrix_roles, declared)
            )
    return findings


def check_dev_test_profile_isolation(root: Path) -> list[Finding]:
    """ADR-0112 AC-9 (FRE-820) — dev/test substrate profiles never resolve managed/paid backends.

    The machine-checkable half of AC-9's "no live paid endpoint call": every
    component of the ``dev``/``test`` profiles in ``config/substrate.yaml``
    must declare ``kind: local`` AND must not source a ``managed_*``-prefixed
    AppConfig field — a row could otherwise "lie" (claim ``kind: local``
    while a ``setting:managed_*`` source still points at a paid endpoint)
    and pass a kind-only check.

    A missing manifest, or one declaring neither a ``dev`` nor ``test``
    profile, yields no findings (a fixture/test root legitimately has
    neither) — mirroring :func:`check_substrate_manifest`. Malformed rows
    (non-mapping, unparsable ``source``) are that function's job to report;
    this check simply skips them rather than duplicating shape validation.
    """
    manifest = load_substrate_manifest(root)
    profiles = manifest.get("profiles")
    if not isinstance(profiles, dict):
        return []

    findings: list[Finding] = []
    for profile_name in ("dev", "test"):
        rows = profiles.get(profile_name)
        if not isinstance(rows, dict):
            continue
        for component, row in rows.items():
            if not isinstance(row, dict):
                continue
            where = f"substrate profile '{profile_name}' component '{component}'"
            kind = row.get("kind")
            if kind != "local":
                findings.append(
                    Finding(
                        "dev_test_profile_not_local",
                        "policy",
                        f"{where} has kind={kind!r} — dev/test profiles must be "
                        "local-only (ADR-0112 AC-9: no live paid endpoint call)",
                    )
                )
            source = row.get("source")
            if isinstance(source, str) and ":" in source:
                source_kind, ref = source.split(":", 1)
                if source_kind == "setting" and ref.startswith("managed_"):
                    findings.append(
                        Finding(
                            "dev_test_profile_managed_source",
                            "policy",
                            f"{where} sources AppConfig field {ref!r} — a managed_*-"
                            "prefixed field under dev/test would still resolve a paid "
                            "endpoint even with kind: local (ADR-0112 AC-9)",
                        )
                    )
    return findings


def check_dangling_model_references(root: Path, matrix: JSONDict) -> list[Finding]:
    """AC-9 — every role must resolve to a model key the catalog actually defines.

    **Narrowed by FRE-916 phase 2 (ADR-0121).** This was
    ``check_forbidden_role_divergence_and_dangling_refs``, and its first half
    compared each ``divergence: forbidden`` role's resolved ``ModelDefinition``
    across the two active catalogs to catch *definition* drift — the same key
    backed by a different model in each file. Collapsing to one catalog makes
    that comparison impossible to fail, because there is nothing left to compare
    against: definition drift became unrepresentable rather than merely policed.

    **Repointed by ADR-0145 D4.** Reads ``bindings:`` (a role's ``deployment``
    key) rather than the retired ``roles:`` matrix (``all:``) — the two tables
    were folded into one. A ``deployment`` of ``inherit`` is resolved against
    the ``primary`` binding first (:func:`_resolve_inherit_deployment_key`,
    mirroring :func:`check_reasoning_declaration`); when it cannot resolve,
    this check stays silent — that failure is
    ``reasoning_declaration_inherit_unresolvable``'s to report, not a dangling
    reference.

    The dangling-reference half is retained unchanged in substance. A role
    pointing at a key the catalog does not define is still a live failure, and it
    is *safety* class — it wedges role resolution at runtime, so it must fail
    loudly rather than merely block CI.
    """
    from personal_agent.llm_client.models import INHERIT_DEPLOYMENT  # noqa: PLC0415

    findings: list[Finding] = []
    bindings = matrix.get("bindings", {})
    if not isinstance(bindings, dict):
        bindings = {}

    catalog_rel = "config/models.yaml"
    catalog_path = root / catalog_rel
    if not catalog_path.is_file():
        return findings

    catalog = _load_yaml(catalog_path)
    for role, binding_cfg in bindings.items():
        if not isinstance(binding_cfg, dict):
            # Shape is check_binding_shape's job; nothing to dereference here.
            continue
        model_name = binding_cfg.get("deployment")
        if not isinstance(model_name, str):
            continue
        if model_name == INHERIT_DEPLOYMENT:
            resolved = _resolve_inherit_deployment_key(bindings)
            if resolved is None:
                continue
            model_name = resolved
        if _resolved_model_definition(catalog, model_name) is None:
            findings.append(
                Finding(
                    check="dangling_model_reference",
                    severity="safety",
                    message=(
                        f"role '{role}' resolves to model '{model_name}', which has no "
                        f"matching entry under models: in {catalog_rel}"
                    ),
                )
            )
    return findings


def check_no_role_headers(root: Path) -> list[Finding]:
    """AC-2(a) — no config/*.yaml re-declares a role-assignment header (ADR-0099 D1 stage 4).

    Role assignment has lived ONLY in ``config/model_roles.yaml`` since stage 2 (FRE-650);
    the loader already ignores a ``<role>_role:`` header wherever it appears, so this can
    never wedge a boot (policy, not safety — ADR-0099 D4 defaults an unclassified finding
    to policy). But a reintroduced header is a maintainability regression that silently
    reopens the assignment-drift surface stage 2 closed, so stage 4 (FRE-652, the
    assembled-seam gate) makes the ADR's manual "grep returns zero" check a permanent
    CI/pre-commit gate instead of a one-time check.
    """
    findings: list[Finding] = []
    for path in sorted(root.glob("config/*.yaml")):
        if not path.is_file():
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = _ROLE_HEADER_RE.match(line)
            if match is None:
                continue
            findings.append(
                Finding(
                    check="role_header_reintroduced",
                    severity="policy",
                    message=(
                        f"{path.relative_to(root)}:{lineno}: declares '{match.group(1)}_role:' — "
                        "role assignment lives only in config/model_roles.yaml "
                        "(ADR-0099 D1 stage 2, FRE-650)"
                    ),
                )
            )
    return findings


def check_orphan_env_keys(root: Path) -> list[Finding]:
    """AC-4 — a documented AGENT_* key in .env.example binding no AppConfig field."""
    from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

    env_example = root / ".env.example"
    if not env_example.is_file():
        return []

    bound: set[str] = set()
    for name, field in AppConfig.model_fields.items():
        bound.add(f"AGENT_{name.upper()}")
        if isinstance(field.alias, str) and field.alias:
            bound.add(field.alias)

    findings: list[Finding] = []
    for raw_line in env_example.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line.startswith("#") or not line:
            continue
        match = _ASSIGNMENT_RE.match(line)
        if not match:
            continue
        key = match.group(1)
        if not key.startswith("AGENT_"):
            continue
        if key in bound or key in _KNOWN_ENV_ONLY:
            continue
        findings.append(
            Finding(
                check="orphan_env_key",
                severity="policy",
                message=f".env.example documents '{key}' which binds no AppConfig field",
            )
        )
    return findings


def check_committed_secrets(root: Path) -> list[Finding]:
    """AC-8 — no live assignment of a secret-marked field's env var to a real value."""
    secret_env_vars = _secret_field_env_vars()
    findings: list[Finding] = []

    scanned: set[Path] = set()
    for pattern in _SECRET_SCAN_GLOBS:
        scanned.update(root.glob(pattern))

    for path in sorted(scanned):
        if not path.is_file():
            continue
        for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw_line.strip()
            if line.startswith("#") or not line:
                continue
            if _EXEMPTION_RE.search(raw_line):
                continue
            match = _ASSIGNMENT_RE.match(line)
            if not match:
                continue
            key, value = match.group(1), _strip_inline_comment(match.group(2))
            field_name = secret_env_vars.get(key)
            if field_name is None:
                continue
            if not value or _SAFE_VALUE_RE.match(value):
                continue
            findings.append(
                Finding(
                    check="committed_secret",
                    severity="safety",
                    message=(
                        f"{path.relative_to(root)}:{lineno}: committed value for secret field "
                        f"'{field_name}' (env var {key})"
                    ),
                )
            )
    return findings


def check_field_descriptions(fields: Mapping[str, FieldInfo] | None = None) -> list[Finding]:
    """ADR-0099 D4 — every AppConfig field must carry a non-empty description.

    A regression ratchet, not a cleanup: every real field already complies.
    Accepts an injected *fields* mapping so it is unit-testable against a
    throwaway model without a filesystem fixture root (this check has no
    YAML/root surface, unlike the matrix/manifest checks).
    """
    if fields is None:
        from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

        fields = AppConfig.model_fields

    findings: list[Finding] = []
    for name, field in fields.items():
        description = field.description
        if not isinstance(description, str) or not description.strip():
            findings.append(
                Finding(
                    "undocumented_field",
                    "policy",
                    f"AppConfig field '{name}' has no description (ADR-0099 D4)",
                )
            )
    return findings


def check_secret_field_plaintext_defaults(
    fields: Mapping[str, FieldInfo] | None = None,
) -> list[Finding]:
    """FRE-876 — no secret-marked field defaults to a real plaintext value.

    :func:`check_committed_secrets` (AC-8) only scans YAML/``.env`` text for a
    *committed* secret value; it never looks at a secret field's own Python
    default in ``settings.py``. A field may declare a documented, non-sensitive
    default (e.g. a local-only dev-convenience value already public elsewhere,
    such as a compose file's own hardcoded fallback) by adding
    ``"secret_default_allow": "<reason>"`` to its ``json_schema_extra`` alongside
    ``"secret": True`` — a considered exception, not a rubber stamp, mirroring
    the ``# fre-649-allow: <reason>`` convention :func:`check_committed_secrets`
    already uses. The exemption key on a field that is not itself secret-marked
    is flagged as metadata misuse (dead/contradictory declaration).

    A field declaring ``default_factory`` instead of a plain ``default`` is
    flagged unexempted too: ``field.default`` is ``PydanticUndefined`` in that
    case, so a hardcoded secret returned by the factory would otherwise pass
    silently — this static check has no safe way to invoke an arbitrary
    factory to inspect its return value.
    """
    if fields is None:
        from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

        fields = AppConfig.model_fields

    findings: list[Finding] = []
    for name, field in fields.items():
        extra = field.json_schema_extra
        is_secret = _is_secret_marked(field)
        allow_reason = extra.get("secret_default_allow") if isinstance(extra, dict) else None
        is_exempted = isinstance(allow_reason, str) and bool(allow_reason.strip())

        if not is_secret:
            if allow_reason:
                findings.append(
                    Finding(
                        "secret_default_allow_without_secret_marker",
                        "policy",
                        f"AppConfig field '{name}' declares 'secret_default_allow' but is not "
                        "'secret'-marked — remove the unused exemption or add 'secret': True",
                    )
                )
            continue

        if is_exempted:
            continue

        default = field.default
        has_plaintext_default = isinstance(default, str) and bool(default.strip())
        has_factory = field.default_factory is not None
        if has_plaintext_default or has_factory:
            reason = (
                "declares a non-empty plaintext default"
                if has_plaintext_default
                else "declares a default_factory, whose return value this static check cannot "
                "introspect"
            )
            findings.append(
                Finding(
                    "secret_field_plaintext_default",
                    "policy",
                    f"AppConfig field '{name}' is secret-marked but {reason} in settings.py; "
                    "secrets must default to None and be supplied via environment (or add a "
                    "considered 'secret_default_allow' exemption)",
                )
            )
    return findings


def check_embedding_fallback_identity(settings: AppConfig | None = None) -> list[Finding]:
    """ADR-0112 AC-6 (FRE-821) — managed + local-fallback embedder configs pin the same revision.

    Strips an optional provider prefix (e.g. ``"Qwen/"``) from either side, then
    compares what remains after ``casefold()``. Casing alone does not change the
    weights: Scaleway serves ``qwen3-embedding-8b`` where OVH serves
    ``Qwen3-Embedding-8B``, and it rejects the OVH casing (FRE-1750, checked live).
    A fuzzy or substring comparison would still not prove "same weights revision"
    (AC-6's bar). Output dimension and normalization/pooling are not checked here: both
    sides share the single ``embedding_dimensions`` request parameter by
    construction (no second field to drift), and pooling is a container command-
    line flag, not an AppConfig field — attested manually in the deploy runbook
    and cross-checked live by the probe script's rank-order sanity check.

    Args:
        settings: The ``AppConfig`` to compare. ``None`` constructs a fresh
            default instance (mirrors the other checks reading from the
            committed repo state, not a live singleton).

    Returns:
        A single-element list with one ``policy`` finding if the two model ids
        name different revisions, else an empty list.
    """
    from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

    if settings is None:
        settings = AppConfig()

    managed = settings.managed_embedding_model
    local = settings.local_fallback_embedding_model
    if _strip_provider_prefix(managed).casefold() == _strip_provider_prefix(local).casefold():
        return []
    return [
        Finding(
            "embedding_fallback_identity_mismatch",
            "policy",
            f"managed_embedding_model {managed!r} and local_fallback_embedding_model "
            f"{local!r} do not name the same weights revision (ADR-0112 AC-6 requires "
            "an identical model on both sides for a same-space failover)",
        )
    ]


def check_relevance_bound_calibration(
    root: Path, settings: AppConfig | None = None
) -> list[Finding]:
    """ADR-0148 D4 / AC-10 (FRE-1477) — every relevance bound traces to a live calibration.

    A relevance bound is a *measurement*, and a measurement describes the component that
    produced it. Four states are reportable, and none of them changes the configured
    value: this check reports, it never mutates settings, which is what leaves the
    previous bound in force while a staleness finding stands.

    * A bound is configured with no committed artifact behind it. This is the
      hand-written constant AC-10 exists to fail on.
    * The artifact names a component other than the one now serving. The bound was
      measured somewhere else, and separation does not transfer across arms or
      dimensions (FRE-694, FRE-695).
    * The artifact's bound and the configured value disagree.
    * A bound is configured even though the artifact reports that **no** value satisfies
      D4's two constraints. ADR-0148 AC-5 fails a bound configured in that reserved case.

    A standing incompatibility with **no** bound configured is deliberately not a finding.
    It is a measurement result awaiting an owner decision -- a reranker-side bound or a
    different arm -- not a repository violation, and ``scripts/check_config.py`` fails CI
    on any finding at all. Making it one would wedge every build until the owner acts. The
    committed artifact, the calibration harness's own report and the ticket handoff carry
    it instead.

    Args:
        root: The repository root.
        settings: The ``AppConfig`` to check. ``None`` constructs a fresh default
            instance, mirroring the other checks reading committed repo state.

    Returns:
        Every finding raised, or an empty list when the configured state is consistent.
    """
    from personal_agent.config.calibration import (  # noqa: PLC0415 — avoid import cycle
        load_relevance_calibration,
    )
    from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

    if settings is None:
        settings = AppConfig()

    configured = settings.proactive_memory_relevance_bound
    try:
        calibration = load_relevance_calibration(root)
    except ValueError as exc:
        return [Finding("relevance_bound_calibration_malformed", "policy", str(exc))]

    if calibration is None:
        if configured is None:
            return []
        return [
            Finding(
                "relevance_bound_calibration_missing",
                "policy",
                f"proactive_memory_relevance_bound is set to {configured} but no committed "
                "calibration stands behind it (ADR-0148 AC-10: a hand-written constant with "
                "no artifact is exactly the condition this fails on)",
            )
        ]

    findings: list[Finding] = []
    serving = (settings.managed_embedding_model, settings.embedding_dimensions)
    measured = (calibration.component.model, calibration.component.dimensions)
    if serving != measured:
        findings.append(
            Finding(
                "relevance_bound_calibration_stale",
                "policy",
                f"the proactive relevance bound was calibrated against "
                f"{measured[0]}@{measured[1]} on {calibration.measured_on}, but "
                f"{serving[0]}@{serving[1]} is serving. Separation does not transfer across "
                "arms or dimensions (FRE-694), so the bound must be re-measured. The "
                "previous bound stays in force until it is.",
            )
        )
    if calibration.incompatible and configured is not None:
        findings.append(
            Finding(
                "relevance_bound_configured_despite_incompatibility",
                "policy",
                f"proactive_memory_relevance_bound is set to {configured}, but the "
                f"calibration of {measured[0]}@{measured[1]} on {calibration.measured_on} "
                f"found no bound satisfying ADR-0148 D4: {calibration.incompatible_reason} "
                "A bound configured in that reserved case is chosen, not measured, which is "
                "the condition ADR-0148 AC-5 fails on.",
            )
        )
    if configured != calibration.bound_embedding_term:
        findings.append(
            Finding(
                "relevance_bound_calibration_mismatch",
                "policy",
                f"proactive_memory_relevance_bound is {configured} but the committed "
                f"calibration reports {calibration.bound_embedding_term} "
                "(normalized embedding term). The configured value must be the measured one.",
            )
        )
    return findings


def check_broad_recall_bound_calibration(
    root: Path, settings: AppConfig | None = None
) -> list[Finding]:
    """ADR-0148 D4 / AC-10 (FRE-1479) — the broad-recall bound traces to a live calibration.

    The reranker sibling of :func:`check_relevance_bound_calibration`, and separate from it
    because the two bounds live in incomparable score spaces (FRE-695) and are measured
    against different components. The five reportable states are the same, and none of them
    changes the configured value: this check reports, which is what leaves the previous
    bound in force while a staleness finding stands.

    * A bound is configured with no committed artifact behind it.
    * The artifact names a reranker other than the one now serving.
    * The artifact's bound and the configured value disagree.
    * A bound is configured even though the artifact reports that no value satisfies
      ADR-0148 D4's two constraints.
    * The artifact is malformed.

    A standing incompatibility with **no** bound configured is deliberately not a finding,
    for the reason FRE-1477 recorded: ``scripts/check_config.py`` fails CI on any finding,
    so making it one would wedge every build until the owner decides.

    The serving reranker is read through the ``reranker`` role, which is what
    ``memory/reranker.py`` itself resolves — not from a settings field — so the check
    compares against what would actually score a turn.

    Args:
        root: The repository root.
        settings: The ``AppConfig`` to check. ``None`` constructs a fresh default instance.

    Returns:
        Every finding raised, or an empty list when the configured state is consistent.
    """
    from personal_agent.config.calibration import (  # noqa: PLC0415 — avoid import cycle
        BROAD_RECALL_RELEVANCE_BOUND_FILE,
    )
    from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

    if settings is None:
        settings = AppConfig()
    return _check_reranker_bound_calibration(
        root,
        configured=settings.broad_recall_relevance_bound,
        filename=BROAD_RECALL_RELEVANCE_BOUND_FILE,
        finding_prefix="broad_recall_bound_calibration",
        setting_name="broad_recall_relevance_bound",
        path_label="broad-recall",
    )


def check_entity_match_bound_calibration(
    root: Path, settings: AppConfig | None = None
) -> list[Finding]:
    """ADR-0148 D4 / AC-10 (FRE-1480) — the entity-match bound traces to a live calibration.

    The entity-match sibling of :func:`check_broad_recall_bound_calibration`. Both measure
    the same component, because ``_multipath_fused_recall``'s ``path`` argument is telemetry
    only and one core serves both paths — but AC-10 requires one artifact per configured
    bound, and the two cores are free to diverge, so each binds to its own.

    Args:
        root: The repository root.
        settings: The ``AppConfig`` to check. ``None`` constructs a fresh default instance.

    Returns:
        Every finding raised, or an empty list when the configured state is consistent.
    """
    from personal_agent.config.calibration import (  # noqa: PLC0415 — avoid import cycle
        ENTITY_MATCH_RELEVANCE_BOUND_FILE,
    )
    from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

    if settings is None:
        settings = AppConfig()
    return _check_reranker_bound_calibration(
        root,
        configured=settings.entity_match_relevance_bound,
        filename=ENTITY_MATCH_RELEVANCE_BOUND_FILE,
        finding_prefix="entity_match_bound_calibration",
        setting_name="entity_match_relevance_bound",
        path_label="entity-match",
    )


def check_proactive_rerank_bound_calibration(
    root: Path, settings: AppConfig | None = None
) -> list[Finding]:
    """ADR-0148 D4 / AC-10 (FRE-1545) — the proactive reranker bound traces to a calibration.

    The proactive sibling of :func:`check_broad_recall_bound_calibration`. Same scorer, its
    own artifact: the bound is measured on the proactive path's candidate population, and
    AC-10 requires one artifact per configured bound.

    Args:
        root: The repository root.
        settings: The ``AppConfig`` to check. ``None`` constructs a fresh default instance.

    Returns:
        Every finding raised, or an empty list when the configured state is consistent.
    """
    from personal_agent.config.calibration import (  # noqa: PLC0415 — avoid import cycle
        PROACTIVE_RERANK_RELEVANCE_BOUND_FILE,
    )
    from personal_agent.config.settings import AppConfig  # noqa: PLC0415 — avoid import cycle

    if settings is None:
        settings = AppConfig()
    return _check_reranker_bound_calibration(
        root,
        configured=settings.proactive_memory_rerank_relevance_bound,
        filename=PROACTIVE_RERANK_RELEVANCE_BOUND_FILE,
        finding_prefix="proactive_rerank_bound_calibration",
        setting_name="proactive_memory_rerank_relevance_bound",
        path_label="proactive",
    )


def _check_reranker_bound_calibration(
    root: Path,
    *,
    configured: float | None,
    filename: str,
    finding_prefix: str,
    setting_name: str,
    path_label: str,
) -> list[Finding]:
    """The five reportable states shared by every reranker-scored path's bound.

    One body rather than one per path (FRE-1480). ADR-0148 D4 states one rule for every
    bound, so a second copy would become a second rule the moment either changed — the same
    argument FRE-1479's own harness made when it imported ``choose_bound`` instead of
    copying it.

    None of the five states changes the configured value: this check *reports*, which is
    what leaves the previous bound in force while a staleness finding stands.

    * A bound is configured with no committed artifact behind it.
    * The artifact names a reranker other than the one now serving.
    * The artifact's bound and the configured value disagree.
    * A bound is configured even though the artifact reports that no value satisfies
      ADR-0148 D4's two constraints.
    * The artifact is malformed.

    A standing incompatibility with **no** bound configured is deliberately not a finding,
    for the reason FRE-1477 recorded: ``scripts/check_config.py`` fails CI on any finding,
    so making it one would wedge every build until the owner decides.

    Args:
        root: The repository root.
        configured: The bound this path has configured, or None.
        filename: The path's committed artifact filename.
        finding_prefix: Prefix for this path's finding ids.
        setting_name: The setting's name, for the finding messages.
        path_label: Human-readable path name, for the finding messages.

    Returns:
        Every finding raised, or an empty list when the configured state is consistent.
    """
    from personal_agent.config.calibration import (  # noqa: PLC0415 — avoid import cycle
        load_reranker_calibration,
    )

    try:
        calibration = load_reranker_calibration(root, filename)
    except ValueError as exc:
        return [Finding(f"{finding_prefix}_malformed", "policy", str(exc))]

    if calibration is None:
        if configured is None:
            return []
        return [
            Finding(
                f"{finding_prefix}_missing",
                "policy",
                f"{setting_name} is set to {configured} but no committed "
                "calibration stands behind it (ADR-0148 AC-10: a hand-written constant with "
                "no artifact is exactly the condition this fails on)",
            )
        ]

    findings: list[Finding] = []
    serving = _serving_reranker_model()
    measured = calibration.component.model
    if serving is not None and serving != measured:
        findings.append(
            Finding(
                f"{finding_prefix}_stale",
                "policy",
                f"the {path_label} relevance bound was calibrated against {measured} on "
                f"{calibration.measured_on}, but {serving} is serving. Reranker score "
                "scales are arbitrary and not comparable across arms (FRE-695), so the "
                "bound must be re-measured. The previous bound stays in force until it is.",
            )
        )
    if calibration.incompatible and configured is not None:
        findings.append(
            Finding(
                f"{finding_prefix.replace('_calibration', '')}_configured_despite_incompatibility",
                "policy",
                f"{setting_name} is set to {configured}, but the calibration "
                f"of {measured} on {calibration.measured_on} found no bound satisfying "
                f"ADR-0148 D4: {calibration.incompatible_reason} A bound configured in that "
                "reserved case is chosen, not measured, which is the condition ADR-0148 "
                "AC-5 fails on.",
            )
        )
    if configured != calibration.bound:
        findings.append(
            Finding(
                f"{finding_prefix}_mismatch",
                "policy",
                f"{setting_name} is {configured} but the committed "
                f"calibration reports {calibration.bound}. The configured value must be "
                "the measured one.",
            )
        )
    return findings


def _serving_reranker_model() -> str | None:
    """The model id the ``reranker`` role resolves to, or None when it cannot resolve.

    Returns:
        The serving reranker's model id, or None. None suppresses only the staleness
        comparison — an unresolvable role is ``check_model_roles``'s finding to raise, and
        reporting it twice would say the bound is stale when the truth is that the role is
        broken.
    """
    from personal_agent.config.model_loader import (  # noqa: PLC0415 — avoid import cycle
        ModelRoleError,
        resolve_role_definition,
    )

    try:
        model_def = resolve_role_definition("reranker")
    except KeyError, ModelRoleError:
        return None
    return None if model_def is None else model_def.id


def _strip_provider_prefix(model_id: str) -> str:
    """Strip a leading ``'<org>/'`` provider prefix (e.g. ``'Qwen/'``), if present."""
    return model_id.split("/", 1)[1] if "/" in model_id else model_id


#: RoleBinding's own field names (ADR-0121 Layer 3, ADR-0145 D2/D4/D7) — a
#: bindings: entry declaring anything outside this set is silently ignored by
#: the Pydantic loader (RoleBinding does not forbid extra keys), so
#: check_binding_shape treats it as drift rather than letting it pass quietly.
_BINDING_FIELDS: frozenset[str] = frozenset(
    {"deployment", "open", "max_tokens", "mode", "default_timeout", "priority", "fallback"}
)


def check_binding_shape(matrix: JSONDict) -> list[Finding]:
    """Every role's binding declares a ``deployment`` key and no unknown keys (ADR-0145 D4).

    **Replaces ``check_matrix_shape``**, retired along with the ``roles:``
    matrix it validated (ADR-0145 D4 folded that matrix into ``bindings:``).
    The protective purpose carries over unchanged: ``RoleBinding``
    (``llm_client/models.py``) does not forbid extra keys, so a stray or
    misspelled key on a binding — including a resurrected per-profile key like
    ``local``/``cloud``/``divergence``, or the retired ``all`` — would be
    silently ignored by the Pydantic loader rather than raising. This check
    catches that drift at the CI/pre-commit layer, before it reaches a boot.
    """
    findings: list[Finding] = []
    bindings: dict[str, JSONDict] = matrix.get("bindings", {})  # type: ignore[assignment]
    for role, binding_cfg in bindings.items():
        if not isinstance(binding_cfg, dict):
            findings.append(
                Finding(
                    check="binding_shape",
                    severity="policy",
                    message=f"role '{role}' binding is not a mapping",
                )
            )
            continue
        deployment = binding_cfg.get("deployment")
        if not isinstance(deployment, str) or not deployment:
            findings.append(
                Finding(
                    check="binding_shape",
                    severity="policy",
                    message=f"role '{role}' declares no 'deployment' key",
                )
            )
        unknown = sorted(set(binding_cfg) - _BINDING_FIELDS)
        if unknown:
            findings.append(
                Finding(
                    check="binding_shape",
                    severity="policy",
                    message=(
                        f"role '{role}' declares {unknown}, which RoleBinding does not "
                        "define — silently ignored rather than raising (ADR-0145 D4)"
                    ),
                )
            )
    return findings


def _compose_deployment_profiles(compose_yaml: JSONDict) -> set[str]:
    """Every distinct ``AGENT_DEPLOYMENT_PROFILE`` value set across a compose file's services.

    Handles both the mapping (``KEY: value``) and list (``- KEY=value``) forms
    docker-compose's ``environment:`` block allows. Merge keys (``<<: *anchor``)
    are already resolved by the time PyYAML hands back *compose_yaml*.
    """
    services = compose_yaml.get("services")
    if not isinstance(services, dict):
        return set()

    values: set[str] = set()
    for service in services.values():
        if not isinstance(service, dict):
            continue
        environment = service.get("environment")
        if isinstance(environment, dict):
            value = environment.get("AGENT_DEPLOYMENT_PROFILE")
            if isinstance(value, str):
                values.add(value)
        elif isinstance(environment, list):
            for item in environment:
                if isinstance(item, str) and item.startswith("AGENT_DEPLOYMENT_PROFILE="):
                    values.add(item.split("=", 1)[1])
    return values


def check_deployment_manifest_matches_compose(root: Path, manifest: JSONDict) -> list[Finding]:
    """AC-5 — a profile's compose file must declare that same profile (ADR-0099 D2.2, FRE-651).

    **Re-pointed in FRE-916 phase 2 (ADR-0121).** This guard used to cross-check
    each profile's ``AGENT_MODEL_CONFIG_PATH`` override against its compose file.
    That variable is gone — there is one catalog now — so the guard follows the
    provenance question onto the field that replaced it as the per-deployment
    discriminator: ``AGENT_DEPLOYMENT_PROFILE``, which keys the required-secret
    set. Getting it wrong is the same class of failure the old check caught: a
    deployment silently running under another profile's configuration.

    ``local`` is exempt from the must-declare half because it is the field's
    default; a compose file that declares nothing is correctly ``local``. Any
    profile that IS declared must match its manifest row.

    ADR-0099 D4 lists "provenance-manifest ≠ actual compose" explicitly under
    the *policy* severity class — a mismatch here must block CI/pre-commit but
    never wedge startup.
    """
    findings: list[Finding] = []
    profiles: dict[str, JSONDict] = manifest.get("profiles", {})  # type: ignore[assignment]

    for profile, row in profiles.items():
        compose_rel = row.get("compose_file")
        if not isinstance(compose_rel, str):
            continue

        compose_path = root / compose_rel
        if not compose_path.is_file():
            findings.append(
                Finding(
                    check="deployment_manifest_mismatch",
                    severity="policy",
                    message=(
                        f"profile '{profile}' declares compose_file={compose_rel!r} in "
                        "config/deployment.yaml, but that file does not exist"
                    ),
                )
            )
            continue

        declared = _compose_deployment_profiles(_load_yaml(compose_path))

        if not declared:
            if profile != "local":
                findings.append(
                    Finding(
                        check="deployment_manifest_mismatch",
                        severity="policy",
                        message=(
                            f"profile '{profile}' sets no AGENT_DEPLOYMENT_PROFILE in "
                            f"{compose_rel}, so it would boot as 'local' and enforce local's "
                            "required-secret set (config/model_roles.yaml)"
                        ),
                    )
                )
            continue

        if declared != {profile}:
            findings.append(
                Finding(
                    check="deployment_manifest_mismatch",
                    severity="policy",
                    message=(
                        f"profile '{profile}' is declared in config/deployment.yaml but "
                        f"{compose_rel} sets AGENT_DEPLOYMENT_PROFILE={sorted(declared)}"
                    ),
                )
            )
    return findings


def check_budget_role_coverage(root: Path) -> list[Finding]:
    """Check that ModelRole, the cost-gate role map and budget.yaml agree.

    A **safety** check: a role declared on one side and not the others is not a
    style issue, it is spend billed to the wrong budget with no signal at any
    layer (FRE-989). ``study`` sat capped in ``budget.yaml`` with its own $5
    isolation lane while the resolver map had no entry for it, so the role-name
    door billed it to ``main_inference`` — for months, silently. This check is
    the CI half of that invariant; ``cost_gate.validate_role_totality`` is the
    startup half, and both delegate to the same ``role_totality_findings`` so
    the two can never disagree about what "consistent" means.

    The real ``budget.yaml`` is gitignored (owner ruling 2026-08-09, FRE-1209 —
    operational spend ceilings are deployment config, not source, and this repo
    is public), so a fresh clone has only ``budget.yaml.example``. Fall back to
    it: the invariant under test is the *role structure*, which the template
    carries in full — only the dollar amounts differ, and this check never reads
    them. A deployment whose real file has drifted is caught at startup by
    ``validate_role_totality``, which always reads the runtime file.

    Args:
        root: Repository root; ``config/governance/budget.yaml`` is read from
            it, falling back to ``budget.yaml.example`` when absent.

    Returns:
        One safety finding per inconsistency; empty when the three agree.
    """
    from personal_agent.cost_gate.policy import load_budget_config
    from personal_agent.cost_gate.role_map import role_totality_findings

    budget_path = root / "config" / "governance" / "budget.yaml"
    if not budget_path.exists():
        budget_path = budget_path.with_suffix(".yaml.example")
    if not budget_path.exists():
        return [
            Finding(
                check="budget_role_coverage",
                severity="safety",
                message=(
                    f"neither {root / 'config' / 'governance' / 'budget.yaml'} nor its "
                    f".example exists — cost-gate roles cannot be verified."
                ),
            )
        ]

    try:
        config = load_budget_config(budget_path)
    except Exception as exc:  # noqa: BLE001 — any load failure is a guard finding
        return [
            Finding(
                check="budget_role_coverage",
                severity="safety",
                message=f"could not load {budget_path}: {exc}",
            )
        ]

    return [
        Finding(check="budget_role_coverage", severity="safety", message=message)
        for message in role_totality_findings(config)
    ]


# ── Mandatory reasoning declaration (FRE-1007, ADR-0121 Layer 2/3) ───────────

#: Deployment fields that carry a reasoning declaration on the LOCAL dispatch
#: path. The unified client sends these through litellm's ``extra_body``
#: mechanism as chat-template arguments (ADR-0141 D4); ``reasoning_effort`` is
#: never sent there. ``thinking_budget_tokens`` left this tuple under ADR-0145
#: D3b: it left the local dialect entirely (measured wire-inert, FRE-1430 F2 /
#: FRE-1423) and is no longer a field ``ModelDefinition`` or ``RoleBinding``
#: declares — a leftover reference here would accept a raw-YAML value neither
#: schema recognises any more, satisfying this guard while doing nothing.
_LOCAL_REASONING_FIELDS: tuple[str, ...] = ("disable_thinking",)

#: Deployment fields forwarded to litellm alongside the effort, which can make an
#: otherwise-valid effort illegal. Mirrors
#: :data:`personal_agent.llm_client.reasoning.WIRE_COMPANION_FIELDS`, restated here
#: rather than imported so reading the catalog never pulls the litellm SDK onto the
#: settings-import path. Kept to one name so the two cannot drift unnoticed.
_WIRE_COMPANION_FIELDS: tuple[str, ...] = ("temperature",)


def reasoning_wire_shape(
    model_id: str,
    provider: str,
    companion_params: Mapping[str, object],
    effort: str | None,
) -> tuple[JSONDict, str | None]:
    """Ask litellm what a declared reasoning effort becomes on the wire.

    Thin re-export of
    :func:`personal_agent.llm_client.reasoning.reasoning_wire_shape`, imported
    lazily. The implementation lives under ``llm_client/`` because it touches the
    litellm SDK, which the topology guard confines to that package
    (``tests/observability/topology/test_ci_teeth.py``) — a config check is not a
    good reason to make an exception to that rule. Lazy for the second reason
    too: ``config_guard`` is imported at settings-import time and must not pull
    litellm eagerly (mirrors :func:`check_budget_role_coverage`'s lazy
    ``cost_gate`` import).

    Args:
        model_id: The provider's own model id (e.g. ``"claude-sonnet-5"``).
        provider: The litellm provider name (e.g. ``"anthropic"``).
        companion_params: Other declared parameters forwarded on the same call,
            which can make an otherwise-valid effort illegal.
        effort: The declared effort, or ``None`` to probe the undeclared baseline.

    Returns:
        ``(transformed_params, error_message)`` — see the implementation's own
        docstring for the contract.
    """
    from personal_agent.llm_client.reasoning import (  # noqa: PLC0415 — SDK stays behind the seam
        reasoning_wire_shape as _probe,
    )

    return _probe(model_id, provider, companion_params, effort)


def _project_default_mode(deployment: JSONDict) -> JSONDict:
    """Project a deployment's default mode onto the pre-D3a field names this check reads.

    D3a moved sampler/thinking values off the top level and into ``modes:``
    (:class:`personal_agent.llm_client.models.ModeSpec`), in a vocabulary that
    differs per dialect — ``effort`` on Anthropic, ``reasoning_effort`` on
    OVH/OpenAI, ``enable_thinking`` on llama.cpp. Rewriting *which oracle* this
    check asks is D3b's job (the guard is meant to consult the declared
    dialect directly, not litellm's map); this only keeps the existing oracle
    fed with the same shape of input it read before the migration.
    """
    default_mode = deployment.get("default_mode")
    modes = deployment.get("modes")
    body: JSONDict = {}
    if isinstance(modes, dict) and isinstance(default_mode, str):
        candidate = modes.get(default_mode)
        if isinstance(candidate, dict):
            body = candidate

    projected = dict(deployment)
    if "reasoning_effort" in body:
        projected["reasoning_effort"] = body["reasoning_effort"]
    elif "effort" in body:
        projected["reasoning_effort"] = body["effort"]
    if "temperature" in body:
        projected["temperature"] = body["temperature"]
    if "enable_thinking" in body:
        # llamacpp_qwen's real lever (FRE-1430 F16) — an explicit choice either
        # way, unlike the old thinking_budget_tokens signal this check used to
        # accept, which FRE-1430 F2 found wire-inert.
        projected["disable_thinking"] = body["enable_thinking"] is False
        projected["_dialect_thinking_declared"] = True
    if "reasoning_effort" in body and deployment.get("dialect") in (
        "llamacpp_nemochonk",
        "splash_glimmer",
    ):
        # FRE-1909, FRE-2020: these local dialects have no enable_thinking. Their effort (inside
        # chat_template_kwargs for NemoChonk, top level for Glimmer) is their only thinking
        # control, so a set value is an explicit declaration. The catalog loader refuses a mode of
        # either dialect that sets none.
        projected["_dialect_thinking_declared"] = True
    if "budget_tokens" in body:
        # anthropic_budget's own lever (native thinking.enabled + budget_tokens,
        # FRE-1430 table) — a set value is an explicit thinking-on declaration,
        # same as enable_thinking above, just under a different dialect's name.
        projected["_dialect_thinking_declared"] = True
    return projected


def _effective_reasoning(deployment: JSONDict, binding: JSONDict) -> JSONDict:
    """Merge a Layer-3 binding's per-use overrides onto its deployment.

    Mirrors :func:`~personal_agent.config.model_loader.resolve_role_target`'s rule
    — a binding value overrides only when it is not ``None`` — so the guard checks
    the same effective configuration the runtime will build.
    """
    merged: JSONDict = dict(deployment)
    for field in (*_LOCAL_REASONING_FIELDS, "reasoning_effort", *_WIRE_COMPANION_FIELDS):
        value = binding.get(field)
        if value is not None:
            merged[field] = value
    return merged


def _resolved_dialect(effective: JSONDict, provider_def: JSONDict) -> Dialect | None:
    """The deployment's own dialect, or ``None`` when undeclared or unknown (ADR-0145 D3b).

    Args:
        effective: The deployment's effective configuration, already projected
            onto the pre-D3a field names this check reads.
        provider_def: The deployment's provider entry.

    Returns:
        The resolved :class:`~personal_agent.llm_client.models.Dialect`, or
        ``None`` when no dialect is declared, or the declared string names none
        that exists — an unknown dialect is the catalog loader's finding, not
        this check's.
    """
    from personal_agent.llm_client.models import Dialect  # noqa: PLC0415

    declared = effective.get("dialect") or provider_def.get("dialect")
    if not isinstance(declared, str):
        return None
    try:
        return Dialect(declared)
    except ValueError:
        return None


def _dialect_declares_effort(effective: JSONDict, provider_def: JSONDict, effort: object) -> bool:
    """Whether the deployment's own dialect vouches for this effort (ADR-0145 D3b).

    True only when the dialect's thinking lever **is** ``reasoning_effort`` and
    the declared value sits inside that dialect's own domain. Both Anthropic
    dialects fail the first test — their levers are ``effort`` and
    ``budget_tokens``, and litellm's transformation is what puts them on the
    wire — so they keep the litellm probe that follows this check.

    Args:
        effective: The deployment's effective configuration, already projected
            onto the pre-D3a field names this check reads.
        provider_def: The deployment's provider entry.
        effort: The declared effort value.

    Returns:
        ``True`` when the dialect is the authority for this value, so the
        litellm probe would add nothing and can be skipped.
    """
    from personal_agent.llm_client.models import (  # noqa: PLC0415
        DIALECT_FIELDS,
        DIALECT_VALUE_DOMAINS,
    )

    dialect = _resolved_dialect(effective, provider_def)
    if dialect is None:
        return False
    if "reasoning_effort" not in DIALECT_FIELDS[dialect]:
        return False
    domain = DIALECT_VALUE_DOMAINS.get(dialect, {}).get("reasoning_effort")
    return domain is None or effort in domain


def _dialect_has_no_reasoning_lever(effective: JSONDict, provider_def: JSONDict) -> bool:
    """Whether the resolved dialect has no ``reasoning_effort``/``effort`` field at all.

    True only for ``anthropic_budget`` (Claude Haiku): its lever is
    ``budget_tokens``, and unlike every other dialect it has no field that
    expresses reasoning depth at all — not even an explicit "off" value. So an
    undeclared thinking value there is the vendor's own documented,
    deterministic default (no ``thinking`` block sent — ADR-0145 D6's own
    worker-mode row for this dialect: "thinking disabled"), not the
    unrequestable-default footgun this guard exists to catch on OVH
    (``xhigh``, FRE-1430 F3). A dialect this cannot resolve is NOT exempted —
    it falls through so the missing-declaration finding still applies.

    Args:
        effective: The deployment's effective configuration, already projected
            onto the pre-D3a field names this check reads.
        provider_def: The deployment's provider entry.

    Returns:
        ``True`` only for a resolved dialect declaring neither
        ``reasoning_effort`` nor ``effort`` in its accepted mode fields.
    """
    from personal_agent.llm_client.models import DIALECT_FIELDS  # noqa: PLC0415

    dialect = _resolved_dialect(effective, provider_def)
    if dialect is None:
        return False
    fields = DIALECT_FIELDS[dialect]
    return "reasoning_effort" not in fields and "effort" not in fields


def _check_one_reasoning_declaration(
    role: str,
    deployment_key: str,
    effective: JSONDict,
    provider_def: JSONDict,
    *,
    verify_wire: bool = True,
) -> list[Finding]:
    """Validate one role-bound deployment's effective reasoning declaration.

    Args:
        role: The role (or the ``/``-joined open roles) the deployment is checked for.
        deployment_key: The catalog key of the deployment.
        effective: The effective reasoning declaration of the deployment.
        provider_def: The provider row of the deployment.
        verify_wire: When ``False``, stop before the questions that go to litellm. Those
            produce policy findings only, so the safety findings stay the same.

    Returns:
        The findings for this deployment.
    """
    findings: list[Finding] = []
    where = f"role '{role}' -> deployment '{deployment_key}'"
    placement = provider_def.get("placement")
    effort = effective.get("reasoning_effort")
    declares_local = (
        effective.get("disable_thinking") is True
        or effective.get("_dialect_thinking_declared") is True
    )

    if placement == "local":
        # FRE-1804: llamacpp_qwen4 is the one local dialect that sends an effort, inside
        # chat_template_kwargs. Its value domain is checked at catalog load.
        from personal_agent.llm_client.models import DIALECT_FIELDS  # noqa: PLC0415

        local_dialect = _resolved_dialect(effective, provider_def)
        sends_effort = local_dialect is not None and "reasoning_effort" in DIALECT_FIELDS.get(
            local_dialect, frozenset()
        )
        if effort is not None and not sends_effort:
            findings.append(
                Finding(
                    "reasoning_vocabulary_mismatch",
                    "safety",
                    f"{where} declares reasoning_effort={effort!r}, which the local dispatch "
                    "path never sends (the unified client forwards chat-template arguments via "
                    "extra_body). It would read as configured while doing nothing — declare "
                    f"one of {list(_LOCAL_REASONING_FIELDS)} instead (FRE-1007).",
                )
            )
        if not declares_local:
            findings.append(
                Finding(
                    "reasoning_declaration_missing",
                    "safety",
                    f"{where} declares no reasoning configuration. A local producer must "
                    f"declare one of {list(_LOCAL_REASONING_FIELDS)} — running at the "
                    "backend's default by omission is a convention, not a choice (FRE-1007).",
                )
            )
        return findings

    # ── Cloud dispatch (LiteLLMClient) ───────────────────────────────────────
    model_id = str(effective.get("id") or deployment_key)
    litellm_provider = str(effective.get("provider") or "")
    companions = {
        field: effective[field]
        for field in _WIRE_COMPANION_FIELDS
        if effective.get(field) is not None
    }

    if effective.get("disable_thinking") is True and _uses_tools(effective):
        # `declares_local` is deliberately NOT used here (FRE-1441 self-review):
        # it is true whenever thinking was explicitly declared EITHER way
        # (`_dialect_thinking_declared` covers `enable_thinking: true` and any
        # `budget_tokens` value too), while this check exists only for the
        # actual disable footgun. Reusing it would false-flag a Haiku deployment
        # that correctly declares `budget_tokens` (thinking ON, with a budget)
        # on a tool-using role — the opposite configuration this check exists
        # to catch.
        findings.append(
            Finding(
                "thinking_disable_on_tool_model",
                "safety",
                f"{where} disables thinking on a tool-using deployment dispatched through "
                "litellm. That configuration can emit a tool call as visible text — the turn "
                "completes, the call never runs, and no error is raised. The supported cost "
                "lever is a lower reasoning_effort with thinking left on (FRE-1007).",
            )
        )

    if effort is None:
        if _dialect_has_no_reasoning_lever(effective, provider_def):
            # anthropic_budget (Claude Haiku): no field on this dialect expresses
            # a reasoning depth at all, so omission is the vendor's own
            # documented "no thinking" default rather than a choice nobody made
            # (ADR-0145 D3b/D6) — nothing to declare, nothing to verify.
            return findings
        return [
            *findings,
            Finding(
                "reasoning_declaration_missing",
                "safety",
                f"{where} declares no reasoning_effort, so the provider's own default "
                "applies at call time — chosen by omission rather than by anyone. Declare "
                "one explicitly; 'none' is the deliberate no-reasoning choice (FRE-1007).",
            ),
        ]

    # ── The declared dialect answers first (ADR-0145 D3b) ────────────────────
    # litellm's map is wrong about OVH at the *provider* level and cannot become
    # right: its supported-parameter list for `ovhcloud` is OpenAIGPTConfig's
    # base list, which has no `reasoning_effort`, and the transformation adds
    # nothing to it (FRE-1430 F8). So the guard would report a correct
    # declaration as unverified, or — the day litellm gains a cost-map row —
    # as rejected. A declared dialect states what the provider accepts, and
    # FRE-1430 F9 measured the provider honouring the value once the client
    # forwards it. Where litellm's transformation *is* the wire (Anthropic), its
    # map stays the oracle and the probe below still runs.
    if _dialect_declares_effort(effective, provider_def, effort):
        return findings

    # Everything below asks litellm and yields policy findings only. A caller that
    # keeps the safety findings alone (the boot path) must not load litellm for it.
    if not verify_wire:
        return findings

    from personal_agent.llm_client.reasoning import (  # noqa: PLC0415 — SDK stays behind the seam
        provider_reasoning_support,
    )

    if provider_reasoning_support(model_id, litellm_provider) is None:
        # litellm holds no capability record for this model, so its transformation
        # cannot be trusted either way — it reports every reasoning parameter
        # unsupported, `thinking` included. Concluding "forbidden" from that is
        # what refused to boot the application (see provider_reasoning_support).
        #
        # But *unknown* is not *verified* either, and saying nothing here would be
        # the worse mistake: on a CI runner that cannot reach the capability map,
        # every Anthropic-bound deployment would silently produce zero findings
        # and the run would go green having checked nothing — the same
        # declared-but-never-reaches-the-wire failure this guard exists to catch,
        # escaping boot and CI at once. So the inability to verify is reported
        # rather than skipped, at policy class so it blocks CI and never a boot.
        return [
            *findings,
            Finding(
                "reasoning_declaration_unverified",
                "policy",
                f"{where} declares reasoning_effort={effort!r}, but litellm holds no "
                f"capability record for {model_id!r}, so this run could not verify that the "
                "value reaches the provider. litellm fetches that map from GitHub at import "
                "— re-run with network access to it. Reported rather than skipped: a green "
                "check that verified nothing is worse than a red one (FRE-1007).",
            ),
        ]

    # ── Verification (policy class, deliberately) ────────────────────────────
    # These two ask litellm what the declared value BECOMES, which depends on a
    # model-capability map fetched from GitHub at import. That makes them exactly
    # right for CI/pre-commit, where the map is present and a wrong declaration is
    # caught before deploy — and exactly wrong for the boot path, where a network
    # condition would otherwise take the application down over a config file that
    # never changed. ADR-0099 D4's tiering already draws this line: safety blocks
    # boot, policy blocks CI.
    shape, error = reasoning_wire_shape(model_id, litellm_provider, companions, str(effort))
    if error is not None:
        findings.append(
            Finding(
                "reasoning_declaration_rejected",
                "policy",
                f"{where} declares reasoning_effort={effort!r}, which litellm REJECTS for "
                f"this model alongside its declared {sorted(companions)}: {error[:200]}",
            )
        )
    elif not shape:
        findings.append(
            Finding(
                "reasoning_declaration_ineffective",
                "policy",
                f"{where} declares reasoning_effort={effort!r}, but litellm drops it for "
                "this model — the request sends nothing and the provider's default still "
                "applies. A declaration that never reaches the wire is the same omission "
                "wearing a value (FRE-1007).",
            )
        )
    return findings


def _uses_tools(deployment: JSONDict) -> bool:
    """Whether a deployment presents tools to the model (ADR-0121 / FRE-1007)."""
    strategy = deployment.get("tool_calling_strategy")
    if isinstance(strategy, str):
        return strategy != "disabled"
    return deployment.get("supports_function_calling", True) is True


def _open_llm_roles(bindings: JSONDict) -> set[str]:
    """Roles whose binding is ``open: true`` and requires ``kind: llm`` (ADR-0145 D3b).

    Mirrors the authorization rule behind
    :func:`personal_agent.config.model_loader.is_selectable_binding` (role-side
    ``open`` AND model-side ``kind``) without a live
    :class:`~personal_agent.config.model_loader.ModelConfig` — this module must
    never import ``model_loader`` (see the note at the top of this file).

    Args:
        bindings: The ``bindings:`` mapping from ``config/model_roles.yaml``.

    Returns:
        The names of roles an end user may point at any ``kind: llm`` entry.
    """
    from personal_agent.llm_client.models import ModelKind, required_kind_for_role  # noqa: PLC0415

    return {
        role
        for role, binding in bindings.items()
        if isinstance(binding, dict)
        and binding.get("open") is True
        and required_kind_for_role(role) is ModelKind.LLM
    }


def _reachable_llm_deployment_keys(models: JSONDict, bindings: JSONDict) -> set[str]:
    """Every ``kind: llm`` deployment key a real turn can reach (ADR-0145 D3b, FRE-1421 F15).

    The bound set — one key per binding that names a ``kind: llm`` entry,
    whatever that role's ``open`` policy — union the open-selectable set: when
    at least one role is ``open`` to ``kind: llm``,
    :func:`personal_agent.config.model_loader.role_candidates` offers that role
    every ``kind: llm`` catalog entry, not only the one its own binding names
    (``glm-5.3-scaleway`` reaches a real turn exactly this way, and no binding
    names it). Live-only conditions (provider health, served-id confirmation)
    are outside this check's remit; declaration correctness does not depend on
    reachability at read time.

    Args:
        models: The ``models:`` mapping from ``config/models.yaml``.
        bindings: The ``bindings:`` mapping from ``config/model_roles.yaml``.

    Returns:
        Deployment keys this check must validate.
    """

    def _is_llm(deployment: object) -> bool:
        return isinstance(deployment, dict) and deployment.get("kind", "llm") == "llm"

    bound = {
        binding["deployment"]
        for binding in bindings.values()
        if isinstance(binding, dict)
        and isinstance(binding.get("deployment"), str)
        and _is_llm(models.get(binding["deployment"]))
    }
    if not _open_llm_roles(bindings):
        return bound
    return bound | {key for key, deployment in models.items() if _is_llm(deployment)}


def _resolve_inherit_deployment_key(bindings: JSONDict) -> str | None:
    """Resolve the ``inherit`` sentinel to primary's raw deployment key, statically.

    ADR-0145 D1 (FRE-1443 AC-4): this module reads ``config/model_roles.yaml``
    as raw YAML rather than a validated :class:`~personal_agent.llm_client.models.ModelConfig`
    (see the no-cycle-with-``model_loader`` note at the top of this file), so it
    cannot call :func:`~personal_agent.config.model_loader.resolve_inherited_deployment`
    — there is no live per-turn selection to resolve at this static, boot/CI
    layer. It resolves against the ``primary`` binding's own declared
    deployment instead, mirroring what an unselected turn would land on.

    Args:
        bindings: The ``bindings:`` mapping from ``config/model_roles.yaml``.

    Returns:
        Primary's declared deployment key, or ``None`` when it cannot be
        resolved (no ``primary`` binding, no string deployment, or primary
        itself names ``inherit`` — which cannot resolve recursively here).
    """
    from personal_agent.llm_client.models import INHERIT_DEPLOYMENT  # noqa: PLC0415

    primary_binding = bindings.get("primary")
    if not isinstance(primary_binding, dict):
        return None
    primary_deployment = primary_binding.get("deployment")
    if not isinstance(primary_deployment, str) or primary_deployment == INHERIT_DEPLOYMENT:
        return None
    return primary_deployment


def check_reasoning_declaration(root: Path, *, verify_wire: bool = True) -> list[Finding]:
    """FRE-1007 — every selectable llm deployment declares its reasoning depth, effectively.

    The ticket's rule: a scheduled or background model call with no declared
    reasoning configuration must refuse to start — not warn, not default. The
    subtlety this check exists for is that *declaring* is not enough. Two real
    values pass review on sight and still leave the producer running at the
    provider's default:

    * an effort litellm **drops** for that model (``'none'`` on Anthropic), and
    * an effort litellm **rejects** for that model given the deployment's other
      declared parameters (any effort beside ``gpt-5.4-mini``'s pinned
      ``temperature: 0.0``, which would be an outage rather than a cost change).

    So the check runs the declared value through litellm's own transformation for
    that exact model and requires a non-empty, non-raising result. Non-``llm``
    deployments (embedding, reranker) have no reasoning concept and are skipped by
    kind.

    ADR-0145 D3b / FRE-1421 F15: a bound-but-pinned deployment is checked WITH its
    binding's own per-use overrides — the exact effective configuration a real
    turn resolves. A deployment reachable only through an ``open`` role's picker
    (:func:`_reachable_llm_deployment_keys`) has no such binding, so it is checked
    bare; a user-selected substitute would carry none of another role's overrides
    either.

    Args:
        root: Repository (or fixture) root holding ``config/``.
        verify_wire: Ask litellm what each declared value becomes (policy findings).
            The boot path passes ``False``: it keeps the safety findings only, which
            do not need litellm, so reading the settings no longer loads the SDK
            (about 200 MB and 3 s, FRE-1982). CI and pre-commit keep the default.

    Returns:
        One **safety** finding per violation — this fails CI and refuses boot,
        rather than warning. Empty when every selectable deployment has declared.
        With ``verify_wire=True`` it also holds the policy findings of the
        litellm probe.
    """
    catalog = _load_yaml(root / "config" / "models.yaml")
    matrix = load_matrix(root)
    models = catalog.get("models")
    providers = catalog.get("providers")
    bindings = matrix.get("bindings")
    if not isinstance(models, dict) or not isinstance(bindings, dict):
        return []
    provider_rows: JSONDict = providers if isinstance(providers, dict) else {}

    from personal_agent.llm_client.models import INHERIT_DEPLOYMENT

    findings: list[Finding] = []
    checked: set[str] = set()
    for role, binding in sorted(bindings.items()):
        if not isinstance(binding, dict):
            continue
        deployment_key = binding.get("deployment")
        if not isinstance(deployment_key, str):
            continue
        if deployment_key == INHERIT_DEPLOYMENT:
            resolved_key = _resolve_inherit_deployment_key(bindings)
            if resolved_key is None:
                # ADR-0145 D1 (FRE-1443 AC-4): an unresolvable `inherit` must not
                # silently drop this role from coverage — that is exactly the
                # "looks like a dangling binding" failure this guard exists to
                # catch, just reached through the sentinel instead of a typo.
                findings.append(
                    Finding(
                        "reasoning_declaration_inherit_unresolvable",
                        "safety",
                        f"role {role!r} binds to deployment 'inherit', but the 'primary' "
                        "role binding does not resolve to a real deployment, so this run "
                        "could not verify this role's reasoning declaration (ADR-0145 D1).",
                    )
                )
                continue
            deployment_key = resolved_key
        deployment = models.get(deployment_key)
        if not isinstance(deployment, dict):
            # A dangling binding is check_dangling_model_references' finding.
            continue
        if deployment.get("kind", "llm") != "llm":
            continue
        provider_def = provider_rows.get(str(deployment.get("provider") or ""))
        if not isinstance(provider_def, dict):
            continue
        findings.extend(
            _check_one_reasoning_declaration(
                role,
                deployment_key,
                _effective_reasoning(_project_default_mode(deployment), binding),
                provider_def,
                verify_wire=verify_wire,
            )
        )
        checked.add(deployment_key)

    role_label = "/".join(sorted(_open_llm_roles(bindings)))
    for deployment_key in sorted(_reachable_llm_deployment_keys(models, bindings) - checked):
        deployment = models[deployment_key]
        provider_def = provider_rows.get(str(deployment.get("provider") or ""))
        if not isinstance(provider_def, dict):
            continue
        findings.extend(
            _check_one_reasoning_declaration(
                role_label,
                deployment_key,
                _effective_reasoning(_project_default_mode(deployment), {}),
                provider_def,
                verify_wire=verify_wire,
            )
        )
    return findings


def run_all_checks(root: Path) -> list[Finding]:
    """Run every check against *root* and return all findings."""
    matrix = load_matrix(root)
    manifest = load_deployment_manifest(root)

    findings: list[Finding] = []
    findings.extend(check_binding_shape(matrix))
    findings.extend(check_dangling_model_references(root, matrix))
    findings.extend(check_no_role_headers(root))
    findings.extend(check_orphan_env_keys(root))
    findings.extend(check_committed_secrets(root))
    findings.extend(check_field_descriptions())
    findings.extend(check_secret_field_plaintext_defaults())
    findings.extend(check_deployment_manifest_matches_compose(root, manifest))
    findings.extend(check_substrate_manifest(root))
    findings.extend(check_dev_test_profile_isolation(root))
    findings.extend(check_embedding_fallback_identity())
    findings.extend(check_relevance_bound_calibration(root))
    findings.extend(check_broad_recall_bound_calibration(root))
    findings.extend(check_entity_match_bound_calibration(root))
    findings.extend(check_proactive_rerank_bound_calibration(root))
    findings.extend(check_budget_role_coverage(root))
    findings.extend(check_reasoning_declaration(root))
    return findings
