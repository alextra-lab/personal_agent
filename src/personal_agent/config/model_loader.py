"""Load and validate model configuration from YAML file.

This module provides the main entry point for loading model configuration:
- Loads config/models.yaml
- Validates against Pydantic schema
- Returns typed ModelConfig object

All configuration loaders live in the config/ module per ADR-0007.
"""

import functools
import json
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import structlog
from pydantic import JsonValue, ValidationError

from personal_agent.config.loader import ConfigLoadError, load_yaml_file
from personal_agent.config.setting_overrides import deployment_overrides, role_overrides
from personal_agent.config.settings import AppConfig
from personal_agent.llm_client.models import (
    INHERIT_DEPLOYMENT,
    ModelConfig,
    ModelDefinition,
    ModelKind,
    Placement,
    required_kind_for_role,
)

#: A parsed ``config/model_roles.yaml`` mapping.
_RoleMatrix = dict[str, object]

log = structlog.get_logger(__name__)

_REPO_CONFIG: Path = Path(__file__).resolve().parents[3] / "config"

#: The one deployment catalog (ADR-0121). ``config/models.cloud.yaml`` was
#: deleted in FRE-916 phase 2 after being proven comment-only-different from this
#: file, together with the ``AGENT_MODEL_CONFIG_PATH`` setting that selected it:
#: there is no longer a per-environment catalog choice, so the path is a constant
#: rather than configuration. The one legitimate environment difference the second
#: file used to carry is expressed as provider ``base_url`` instead.
CATALOG_PATH: Path = _REPO_CONFIG / "models.yaml"

#: Repo-relative form of :data:`CATALOG_PATH`, for attribution columns that
#: record which catalog a row was written under (ADR-0074). Deliberately relative
#: and stable: an absolute path would embed the deployment's filesystem layout in
#: every session row and differ between host and container.
CATALOG_RELPATH: str = "config/models.yaml"

#: Layer-3 bindings are merged into the real catalog only — a fixture or benchmark
#: file defines its own deployments, and injecting the repo's bindings would dangle
#: every reference. Matched on the full resolved path, not the basename: the
#: fixtures are called `models.yaml` too.
_REAL_CATALOGS: frozenset[Path] = frozenset({CATALOG_PATH})

#: Layer 3 role bindings (ADR-0121), merged into the same ModelConfig so all
#: three layers validate in one pass.
ROLE_BINDINGS_PATH: Path = Path(__file__).resolve().parents[3] / "config" / "model_roles.yaml"

#: The roles whose stored session selection a turn reads (FRE-1701). The turn launcher puts
#: only these into the per-turn selection (``set_current_selection`` in ``service/app.py``).
#: Other ``open`` roles are chosen elsewhere: ``artifact_builder`` by a saved constraint
#: choice, ``sub_agent`` by its binding (``inherit`` follows the primary, a deployment key does not,
#: FRE-2028). The selection write refuses them.
TURN_SELECTED_ROLES: frozenset[str] = frozenset({"primary"})

#: Neutral placeholder host baked into config/models*.yaml (FRE-895) — the real
#: SLM host never lands in tracked source. See settings.slm_base_url.
_SLM_TUNNEL_PLACEHOLDER_HOST = "slm.example.com"


def _resolve_slm_endpoints(config: ModelConfig, settings: AppConfig) -> ModelConfig:
    """Rewrite placeholder SLM endpoints to this deployment's SLM base (FRE-895).

    Any model endpoint pointed at ``_SLM_TUNNEL_PLACEHOLDER_HOST`` is rewritten to
    ``settings.slm_base_url`` (path preserved). Under ADR-0132 D4 that base is
    whatever the deployment declares — on the cloud profile it is the internal
    Caddy egress block, so the rewrite is what routes inference through the
    proxy that holds the Cloudflare credential.

    Args:
        config: The loaded model config to rewrite.
        settings: The specific ``AppConfig`` to resolve the override against —
            never the live global singleton implicitly, so a caller resolving
            against an explicit (e.g. test/eval) ``AppConfig`` (ADR-0112 D3/AC-2's
            "same interface, no code edit" seam) gets a deterministic result from
            *that* config, not whatever the current process happens to have set.
    """
    real_base = settings.slm_base_url
    if not real_base:
        return config

    real = urlparse(real_base.rstrip("/"))

    def _rewrite(url: str | None) -> str | None:
        if url is None:
            return None
        parsed = urlparse(url)
        if parsed.hostname != _SLM_TUNNEL_PLACEHOLDER_HOST:
            return None
        return parsed._replace(scheme=real.scheme, netloc=real.netloc).geturl()

    updated_models = dict(config.models)
    changed = False
    for role, definition in config.models.items():
        new_endpoint = _rewrite(definition.endpoint)
        if new_endpoint is not None:
            updated_models[role] = definition.model_copy(update={"endpoint": new_endpoint})
            changed = True

    # Rewrite the provider base_url too. Nothing dispatches off it yet — the SLM
    # models still carry their own endpoint — but ADR-0121 makes the provider the
    # authoritative locus, and FRE-917 unifies resolution onto it. Leaving the
    # placeholder host in that authoritative field is a trap for the first
    # consumer that reads it; rewrite it here so the two loci never disagree.
    updated_providers = dict(config.providers)
    for name, provider in config.providers.items():
        new_base = _rewrite(provider.base_url)
        if new_base is not None:
            updated_providers[name] = provider.model_copy(update={"base_url": new_base})
            changed = True

    if not changed:
        return config
    return config.model_copy(update={"models": updated_models, "providers": updated_providers})


class ModelConfigError(ConfigLoadError):
    """Raised when model configuration cannot be loaded or is invalid."""

    pass


class ModelRoleError(ModelConfigError):
    """Raised when a role cannot be resolved from config/model_roles.yaml.

    ADR-0099 D1 stage 2 (FRE-650): there is exactly one hand-edited home for
    role assignment (the matrix); a missing matrix, an undeclared role, or a
    resolved model key absent from the active profile's ``models:`` mapping
    is a deterministic failure — never a silent fallback.
    """

    pass


def _read_catalog_content(config_path: Path) -> dict[str, object]:
    """Read a catalog file and merge the Layer 3 bindings into it (ADR-0121)."""
    try:
        content = load_yaml_file(config_path, error_class=ModelConfigError)
        if not content:
            return {}
    except ConfigLoadError as e:
        raise ModelConfigError(f"Failed to load model config file: {e}") from None

    # Merge Layer 3 bindings so all three layers validate together (ADR-0121).
    if "roles" not in content and config_path.resolve() in _REAL_CATALOGS:
        raw = load_yaml_file(ROLE_BINDINGS_PATH, error_class=ModelConfigError) or {}
        content = {**content, "roles": raw.get("bindings", {})}
    return content


def _validate_catalog(content: Mapping[str, object]) -> ModelConfig:
    """Validate catalog content against the Pydantic schema."""
    try:
        config = ModelConfig.model_validate(content)
        log.info(
            "model_config_loaded",
            models_count=len(config.models),
            model_ids=[model.id for model in config.models.values()],
        )
        return config
    except ValidationError as e:
        # Format validation errors for better debugging
        error_messages = []
        for error in e.errors():
            field_path = " -> ".join(str(loc) for loc in error["loc"])
            error_msg = f"{field_path}: {error['msg']}"
            error_messages.append(error_msg)

        error_summary = "\n".join(error_messages)
        raise ModelConfigError(f"Model configuration validation failed:\n{error_summary}") from None
    except Exception as e:
        raise ModelConfigError(f"Unexpected error validating model config: {e}") from None


@functools.lru_cache(maxsize=8)
def _load_model_config_at_path(config_path_str: str) -> ModelConfig:
    """Load and validate model configuration for a resolved path."""
    config_path = Path(config_path_str)

    log.info("loading_model_config", config_path=str(config_path))

    content = _read_catalog_content(config_path)
    if not content:
        log.warning("model_config_empty", config_path=str(config_path))
        # Return empty config with empty models dict
        return ModelConfig(models={})

    return _validate_catalog(content)


def _with_role_deployment(
    content: Mapping[str, object], role: str, deployment: str
) -> dict[str, object]:
    """Return catalog content with one role bound to another deployment."""
    roles = content.get("roles")
    if not isinstance(roles, dict) or not isinstance(roles.get(role), dict):
        raise ModelConfigError(f"role {role!r} is not bound in config/model_roles.yaml bindings:")
    return {**content, "roles": {**roles, role: {**roles[role], "deployment": deployment}}}


def _with_deployment_fields(
    content: Mapping[str, object], key: str, fields: Mapping[str, object]
) -> dict[str, object]:
    """Return catalog content with edited fields on one deployment (FRE-1724)."""
    models = content.get("models")
    if not isinstance(models, dict) or not isinstance(models.get(key), dict):
        raise ModelConfigError(f"the deployment {key} is not in the catalog")
    if "endpoint" in fields:
        raise ModelConfigError("the endpoint of a deployment stays in the file")
    unknown = sorted(set(fields) - set(ModelDefinition.model_fields))
    if unknown:
        raise ModelConfigError(f"unknown fields: {', '.join(unknown)}")
    return {**content, "models": {**models, key: {**models[key], **fields}}}


@functools.lru_cache(maxsize=8)
def _load_model_config_with_overrides(
    config_path_str: str,
    overrides: tuple[tuple[str, str], ...],
    deployments: tuple[tuple[str, str], ...] = (),
) -> ModelConfig:
    """Return the catalog with the stored role bindings applied (FRE-1722).

    Each override goes through the model that loads the file. One that fails, for example
    after a deploy removed its deployment, is skipped. Every turn loads the catalog, so a stored
    row must never make this raise. The settings menu shows a skipped override as not usable.

    Args:
        config_path_str: The resolved path of a real catalog.
        overrides: ``(role, deployment)`` pairs from :func:`role_overrides`.
        deployments: ``(key, JSON fields)`` pairs from :func:`deployment_overrides` (FRE-1724). They
            apply first, because a role binding checks the deployment that it names.

    Returns:
        The catalog with each usable override applied.
    """
    config = _load_model_config_at_path(config_path_str)
    content: Mapping[str, object] = _read_catalog_content(Path(config_path_str))
    for key, fields_json in deployments:
        try:
            fields = json.loads(fields_json)
            if not isinstance(fields, dict):
                raise ModelConfigError(f"the stored value of {key} is not an object")
            candidate = _with_deployment_fields(content, key, fields)
            config = _validate_catalog(candidate)
        except ModelConfigError as exc:
            log.warning("deployment_override_skipped", deployment=key, error=str(exc))
            continue
        content = candidate
    for role, deployment in overrides:
        try:
            candidate = _with_role_deployment(content, role, deployment)
            config = _validate_catalog(candidate)
        except ModelConfigError as exc:
            log.warning("role_override_skipped", role=role, deployment=deployment, error=str(exc))
            continue
        content = candidate
    return config


def validate_role_override(role: str, deployment: str) -> None:
    """Check a proposed role binding with the model that loads the file (FRE-1722).

    Args:
        role: A role bound in ``config/model_roles.yaml``.
        deployment: The proposed deployment key, or ``INHERIT_DEPLOYMENT``.

    Raises:
        ModelConfigError: If the role is not bound or the catalog refuses the binding. The
            message states the reason.
    """
    content = _read_catalog_content(CATALOG_PATH)
    _validate_catalog(_with_role_deployment(content, role, deployment))


def validate_deployment_override(key: str, value: JsonValue) -> dict[str, JsonValue]:
    """Check a proposed deployment edit with the models that load the file (FRE-1724).

    Args:
        key: A deployment key of the catalog.
        value: The fields to change. A string does not coerce.

    Returns:
        The fields that differ from the file, in their canonical form. A later file change to any
        other field takes effect (FRE-1733). The result is empty when no field differs.

    Raises:
        ModelConfigError: If the catalog refuses the edit. The message states the reason.
    """
    if not isinstance(value, dict) or not value:
        raise ModelConfigError(f"{key} takes a non-empty object of deployment fields")
    content = _with_deployment_fields(_read_catalog_content(CATALOG_PATH), key, value)
    models = content["models"]
    assert isinstance(models, dict)
    try:
        definition = ModelDefinition.model_validate_json(json.dumps(models[key]), strict=True)
    except ValidationError as exc:
        reasons = "; ".join(
            f"{'.'.join(str(loc) for loc in err['loc'])}: {err['msg']}"
            for err in exc.errors(include_input=False, include_url=False)
        )
        raise ModelConfigError(reasons) from None
    _validate_catalog(content)
    dump = definition.model_dump(mode="json")
    file_definition = file_model_config().models[key]
    # Compare the values, not the dump: the list order of a dumped frozenset is not stable.
    return {
        field: dump[field]
        for field in sorted(value)
        if getattr(definition, field) != getattr(file_definition, field)
    }


def file_model_config() -> ModelConfig:
    """Return the catalog as the file states it, with no override (FRE-1724)."""
    return _load_model_config_at_path(str(CATALOG_PATH))


def file_deployment_fields(key: str) -> JsonValue:
    """Return the fields of a deployment as the file states them, with no endpoint (FRE-1724).

    Args:
        key: A deployment key.

    Returns:
        The fields, or ``None`` when the file no longer holds this deployment.
    """
    definition = _load_model_config_at_path(str(CATALOG_PATH)).models.get(key)
    if definition is None:
        return None
    dump: JsonValue = definition.model_dump(
        mode="json", exclude_none=True, exclude={"endpoint", *definition.derived_price_fields}
    )
    return dump


def file_role_deployments() -> Mapping[str, str]:
    """Return the deployment that the config file binds to each role, with no override."""
    config = _load_model_config_at_path(str(CATALOG_PATH))
    return {role: binding.deployment for role, binding in config.roles.items()}


def role_binding_options(
    role: str,
    config: ModelConfig,
    *,
    is_provider_available: Callable[[str], bool],
    is_model_offered: Callable[[str], bool] | None = None,
) -> list[str]:
    """Return the values that the settings menu offers for a role binding (FRE-1722).

    Args:
        role: The role being edited.
        config: The catalog to read.
        is_provider_available: The predicate of ``build_provider_availability``.
        is_model_offered: The per-deployment predicate of ``build_model_offered`` (FRE-1816).
            ``None`` applies no per-model check.

    Returns:
        The kind-compatible deployment keys whose provider has its credential and that the
        per-model check offers, in catalog order. A non-primary llm role can also inherit the primary.
    """
    required = required_kind_for_role(role)
    options = [
        key
        for key, model in config.models.items()
        if model.kind is required
        and model.provider
        and is_provider_available(model.provider)
        and (is_model_offered is None or is_model_offered(key))
    ]
    if required is ModelKind.LLM and role != "primary":
        return [INHERIT_DEPLOYMENT, *options]
    return options


def load_model_config(
    config_path: Path | str | None = None,
    *,
    settings: AppConfig | None = None,
) -> ModelConfig:
    """Load and validate model configuration from YAML file.

    Args:
        config_path: Path (or path string) to a models.yaml file. If None, uses
            :data:`CATALOG_PATH` — the single deployment catalog. Callers pass an
            explicit path only for fixtures and tests; there is no longer a
            per-environment catalog choice (FRE-916 phase 2).
        settings: The ``AppConfig`` to resolve the FRE-895 SLM-tunnel override
            against. ``None`` uses the live global singleton — pass an explicit
            ``AppConfig`` (e.g. from :func:`personal_agent.config.substrate.resolve_substrate`)
            to resolve deterministically against *that* config instead.

    Returns:
        Validated ModelConfig object (not a raw dict). For the real catalog, a role binding that
        the owner stored in the settings menu wins over the file (FRE-1722).

    Raises:
        ModelConfigError: If configuration cannot be loaded, parsed, or validated.

    Example:
        >>> from personal_agent.config import load_model_config
        >>> config = load_model_config()
        >>> print(config.models["qwen4-35b-a3b"].id)
        unsloth/qwen4-35b-a3b
    """
    if settings is None:
        from personal_agent.config import settings as _live_settings  # noqa: PLC0415

        settings = _live_settings

    if config_path is None:
        config_path = CATALOG_PATH
    elif isinstance(config_path, str):
        config_path = Path(config_path)

    # Ensure config_path is a Path at this point and use a canonical key for caching.
    config_path = Path(config_path).resolve()

    if not config_path.exists():
        raise ModelConfigError(f"Model config file not found: {config_path}")

    if not config_path.is_file():
        raise ModelConfigError(f"Model config path is not a file: {config_path}")

    overrides = role_overrides()
    deployments = deployment_overrides()
    if (overrides or deployments) and config_path in _REAL_CATALOGS:
        config = _load_model_config_with_overrides(str(config_path), overrides, deployments)
    else:
        config = _load_model_config_at_path(str(config_path))
    return _resolve_slm_endpoints(config, settings)


@functools.lru_cache(maxsize=8)
def _load_role_matrix(root_str: str) -> _RoleMatrix:
    """Load and cache ``config/model_roles.yaml`` for a resolved repo root.

    Cached by resolved root path (mirrors :func:`_load_model_config_at_path`'s
    pattern) — tests pointing ``root`` at a fixture directory must call
    ``_load_role_matrix.cache_clear()`` afterwards to avoid cache bleed
    between fixture roots.
    """
    from personal_agent.config.config_guard import load_matrix  # noqa: PLC0415

    return load_matrix(Path(root_str))


def resolve_role_model_key(
    role: str,
    *,
    config_path: Path | str | None = None,
    root: Path | None = None,
) -> str:
    """Resolve a role to its model key via ``config/model_roles.yaml`` (ADR-0145 D4).

    Every role resolves to its single ``bindings:`` entry's ``deployment`` value
    — the same table :func:`resolve_role_target` reads. (Before D4 this read a
    separate ``roles:`` matrix with an ``all:`` value; D4 deleted that matrix as
    a duplicate of ``bindings:`` and repointed this function at the one table.)
    There is no fallback — a missing matrix, an undeclared role, a binding with
    no ``deployment`` key, or a resolved key absent from the catalog's
    ``models:`` mapping all raise. A ``deployment`` of ``inherit`` resolves via
    :func:`resolve_inherited_deployment` rather than being returned literally
    (ADR-0145 D1). A role binding that the owner stored in the settings menu wins over the
    table (FRE-1722).

    Args:
        role: The binding's role name (e.g. ``"entity_extraction"``).
        config_path: Catalog path the resolved key is validated against.
            ``None`` uses :data:`CATALOG_PATH`, matching
            :func:`load_model_config`'s own convention. Tests point it at a
            fixture.
        root: Repo (or fixture) root containing ``config/model_roles.yaml``.
            Defaults to the real repo root; tests point this at a fixture.

    Returns:
        The resolved model key — a key in the active config's ``models:`` mapping.

    Raises:
        ModelRoleError: If the matrix is missing/empty, the role is undeclared,
            the binding declares no ``deployment`` key, or the resolved key is
            absent from the catalog's ``models:`` mapping.
    """
    from personal_agent.config.config_guard import repo_root  # noqa: PLC0415

    resolved_root = root if root is not None else repo_root()
    matrix = _load_role_matrix(str(resolved_root))
    if not matrix:
        raise ModelRoleError(
            f"config/model_roles.yaml is missing or empty under {resolved_root}; "
            f"cannot resolve role {role!r} (ADR-0099 D1 — no fallback)"
        )

    bindings = matrix.get("bindings", {})
    binding_cfg = bindings.get(role) if isinstance(bindings, dict) else None
    if binding_cfg is None:
        raise ModelRoleError(f"role {role!r} is not declared in config/model_roles.yaml bindings:")

    if config_path is None:
        config_path = CATALOG_PATH
    resolved_config_path = Path(config_path)
    if not resolved_config_path.is_absolute():
        resolved_config_path = (resolved_root / resolved_config_path).resolve()
    else:
        resolved_config_path = resolved_config_path.resolve()

    raw_model_key: object = binding_cfg.get("deployment") if isinstance(binding_cfg, dict) else None
    if not raw_model_key:
        raise ModelRoleError(
            f"role {role!r} declares no 'deployment' key in config/model_roles.yaml bindings:"
        )

    if not isinstance(raw_model_key, str):
        raise ModelRoleError(
            f"role {role!r} resolves to a non-string binding value {raw_model_key!r}"
        )
    model_key = raw_model_key

    resolved_config = load_model_config(resolved_config_path)
    # FRE-1722: a stored override wins over the matrix. Read it from the loaded catalog, which
    # has already skipped an override that no longer validates.
    if (
        resolved_root.resolve() == repo_root().resolve()
        and resolved_config_path in _REAL_CATALOGS
        and role in dict(role_overrides())
        and role in resolved_config.roles
    ):
        model_key = resolved_config.roles[role].deployment
    if model_key == INHERIT_DEPLOYMENT:
        model_key = resolve_inherited_deployment(resolved_config)
    if model_key not in resolved_config.models:
        raise ModelRoleError(
            f"role {role!r} resolves to model key {model_key!r} which is not "
            f"defined under models: in {resolved_config_path}"
        )
    return model_key


def resolve_inherited_deployment(config: ModelConfig) -> str:
    """Resolve the ``inherit`` sentinel to the session's primary deployment (ADR-0145 D1).

    A binding's ``deployment`` may name ``INHERIT_DEPLOYMENT`` instead of a
    literal catalog key, meaning "whatever the primary resolves to for this
    turn". That is the session's active primary selection
    (:func:`~personal_agent.config.selection.get_current_selection`) when one
    is carried, honoured through the same fail-closed guardrail every
    selection goes through; otherwise the ``primary`` role's own binding
    default. Every reader of a binding's ``deployment`` field must call this
    rather than treating the sentinel as a literal key — a sentinel resolved
    in one place and not another is worse than no sentinel (ADR-0145 D1 risk
    table).

    Args:
        config: The catalog to resolve the primary role against.

    Returns:
        The primary's resolved deployment key.
    """
    from personal_agent.config.selection import get_current_selection  # noqa: PLC0415

    return resolve_selected_deployment("primary", get_current_selection("primary"), config)


#: The catalog mode that the planner call requests (ADR-0154 D4) and that opens D2's gate.
PLANNER_MODE = "planner"


def primary_declares_planner_mode(
    config: ModelConfig | None = None, *, trace_id: str | None = None
) -> bool:
    """Return whether this turn's primary deployment declares a ``planner`` mode (ADR-0154 D2).

    The gate of the routing change. It resolves the primary as the planner and primary
    clients do: the turn's selection through the guardrail, else the binding default
    (:func:`resolve_inherited_deployment`). It then applies the mode test of
    :func:`with_requested_mode`, so the gate and the mode the planner call runs cannot
    disagree. Fails closed: any error gives ``False``, so a deployment never reaches D2
    with an unverified thinking control.

    Args:
        config: The catalog to resolve against. ``None`` loads the live one.
        trace_id: The turn's trace id, for the failure log.

    Returns:
        ``True`` when the resolved primary deployment declares a ``planner`` mode.
    """
    try:
        resolved_config = config if config is not None else load_model_config()
        key = resolve_inherited_deployment(resolved_config)
        definition = resolved_config.models.get(key)
    except Exception as exc:
        log.warning(
            "planner_gate_resolve_failed",
            trace_id=trace_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return False
    return definition is not None and PLANNER_MODE in definition.modes


def with_requested_mode(
    definition: ModelDefinition, mode: str, *, role: str, deployment_key: str
) -> ModelDefinition:
    """Return ``definition`` with ``mode`` as its default mode, when it declares that mode.

    The one rule for a requested mode (ADR-0145 D2): the deployment's own mode of that
    name if it declares one, else its own ``default_mode`` unchanged, with the fallback
    logged. Used for a binding's ``mode`` and for a call site's request (ADR-0154 D4), so
    the two cannot disagree.

    Args:
        definition: The deployment's effective definition, already resolved.
        mode: The requested mode name.
        role: The role asking, for the fallback log.
        deployment_key: The catalog key of ``definition``, for the fallback log.

    Returns:
        A copy whose ``default_mode`` is ``mode``, or ``definition`` itself when it
        declares no such mode.
    """
    if mode in definition.modes:
        return definition.model_copy(update={"default_mode": mode})
    log.warning(
        "role_binding_mode_missing_on_deployment",
        role=role,
        requested_mode=mode,
        deployment=deployment_key,
        default_mode=definition.default_mode,
    )
    return definition


def fallback_target(role: str, key: str, config: ModelConfig) -> str | None:
    """Return the hosted fallback that ``role`` may use in place of the local ``key`` (FRE-2048).

    A static fact of the catalog, with no health state: the role binding permits a fallback
    (``fallback: true``), ``key`` is a local deployment, and it declares a ``fallback`` that
    the catalog holds.

    Args:
        role: The role that asks. A name with no binding never falls back.
        key: The deployment key the role resolved to.
        config: The catalog to read.

    Returns:
        The fallback deployment key, or ``None`` when the role may not or the entry has none.
    """
    binding = config.roles.get(role)
    if binding is None or not binding.fallback:
        return None
    definition = config.models.get(key)
    if definition is None or definition.fallback is None:
        return None
    if config.placement_of(key) is not Placement.LOCAL:
        return None
    return definition.fallback if definition.fallback in config.models else None


def fallback_is_active() -> bool:
    """Return whether the local model server counts as down for this call (FRE-2048).

    The state that the turn pinned (:func:`~personal_agent.config.selection.pin_turn_fallback`),
    else the live health verdict. Only a confirmed ``down`` counts: the last two consecutive
    observations, from a probe or a real call
    (:func:`~personal_agent.observability.slm_health.cache.verdict_is_confirmed_down`). One failed
    probe is often one slow answer, and it must not send text to a paid provider. An empty verdict
    (the first minutes after a start), an expired ``up`` and a ``degraded`` verdict all read as
    "not down".
    """
    from personal_agent.config.selection import get_turn_fallback  # noqa: PLC0415

    pinned = get_turn_fallback()
    if pinned is not None:
        return pinned
    from personal_agent.observability.slm_health.cache import (  # noqa: PLC0415
        verdict_is_confirmed_down,
    )

    return verdict_is_confirmed_down()


def active_fallback_target(role: str, key: str, config: ModelConfig) -> str | None:
    """Return the fallback key that answers for ``role`` on ``key`` right now, or ``None``.

    :func:`fallback_target`, and only while :func:`fallback_is_active` is true and the hosted
    provider has its credential (:meth:`ProviderDefinition.has_credential`, the test that
    ``is_provider_available`` uses for a cloud provider; no network call). Without the
    credential the local key stays: a call to the hosted provider would fail at once, and the
    owner would read an account error in place of the Mac error. Dispatch, the picker list and
    the picker mark all ask this one function, so they cannot disagree.
    """
    target = fallback_target(role, key, config)
    if target is None:
        return None
    provider = config.providers.get(config.models[target].provider or "")
    if provider is None:
        return None
    from personal_agent.config import settings  # noqa: PLC0415

    if not provider.has_credential(settings):
        return None
    return target if fallback_is_active() else None


def resolve_role_target(
    role: str,
    *,
    model_key: str | None = None,
    config: ModelConfig | None = None,
    allow_fallback: bool = True,
) -> tuple[str, ModelDefinition | None]:
    """Resolve a role to its deployment key and EFFECTIVE definition (ADR-0121).

    While the local model server is down, a role that may fall back (``fallback: true`` on
    its binding) resolves a local deployment with a ``fallback`` to that hosted entry, whole:
    its dialect, modes, limits, prices and placement (FRE-2048). The role's mode and budget
    then apply to the hosted entry as to any other. Use :func:`resolve_role_route` to learn
    the local key that was replaced.

    The deployment carries what the model *is*; the Layer-3 binding carries how
    this role *uses* it. Reading ``config.models[key]`` directly returns only the
    former, silently dropping per-use parameters.

    ADR-0145 D2 sorts the binding's fields by what kind of fact each one is,
    rather than gating all of them on whether the resolved key matches the
    binding's own deployment:

    * **Budget** (``max_tokens``, ``default_timeout``) always applies, on any
      resolved deployment. The role owns it — it describes the job, not the
      model, so it is valid regardless of a per-turn selection or an explicit
      ``model_key`` redirecting the role elsewhere. One limit applies (FRE-1700): a
      deployment that declares ``max_timeout`` lowers the role's ``default_timeout`` to
      that ceiling. The role still owns the number. The ceiling states the longest wait
      that the deployment accepts, and it never raises a timeout. It binds only the
      timeout that this function resolves. A call site that passes its own ``timeout_s``
      skips it.
    * **Mode** (``binding.mode``) resolves against whichever deployment the
      role actually lands on: that deployment's own mode of this name, if it
      declares one. If the resolved deployment declares no mode of that name,
      its own ``default_mode`` applies instead, and the fallback is logged.
    * **Sampler** fields (temperature, top_p, ...) have no field on the
      binding at all — they live only inside a mode on the model
      (:class:`~personal_agent.llm_client.models.ModeSpec`), so a value never
      crosses from one deployment's dialect onto another's.

    A binding's ``deployment`` (or an explicit ``model_key``) naming
    ``INHERIT_DEPLOYMENT`` is resolved via :func:`resolve_inherited_deployment`
    — the session's primary, not the literal sentinel string (ADR-0145 D1).

    Args:
        role: Role name (e.g. ``"sub_agent"``).
        model_key: Already-resolved key, when the caller resolved it through an
            active profile. ``None`` uses the role's binding.
        config: Catalog to resolve against. ``None`` loads the live one.
        allow_fallback: ``False`` reads the bound deployment, whatever the health state. Use it
            for a limit that belongs to the bound model and must not change while the hosted
            fallback answers (the time limit of a page build, FRE-2048).

    Returns:
        ``(deployment_key, effective_definition)``. Both, because every caller
        needs both — the definition to make the call, the key to acquire the
        right concurrency slot — and deriving the key separately would duplicate
        this resolution order at the call site. Definition is ``None`` when the
        key names no deployment.
    """
    key, definition, _ = resolve_role_route(
        role, model_key=model_key, config=config, allow_fallback=allow_fallback
    )
    return key, definition


def resolve_role_route(
    role: str,
    *,
    model_key: str | None = None,
    config: ModelConfig | None = None,
    allow_fallback: bool = True,
) -> tuple[str, ModelDefinition | None, str | None]:
    """Resolve a role like :func:`resolve_role_target`, and name the key that a fallback replaced.

    Args:
        role: Role name (e.g. ``"sub_agent"``).
        model_key: Already-resolved key, or ``None`` for the role's binding.
        config: Catalog to resolve against. ``None`` loads the live one.
        allow_fallback: ``False`` never replaces the key (see :func:`resolve_role_target`).

    Returns:
        ``(deployment_key, effective_definition, fallback_from)``. ``fallback_from`` is the
        local deployment key that the hosted ``deployment_key`` replaced, or ``None`` when no
        fallback applied (FRE-2048).
    """
    resolved_config = config if config is not None else load_model_config()
    binding = resolved_config.roles.get(role)
    key = model_key if model_key is not None else (binding.deployment if binding else role)
    if key == INHERIT_DEPLOYMENT:
        key = resolve_inherited_deployment(resolved_config)

    # FRE-2048: the one place where a fallback replaces the key, so that the client, the early
    # read, the warm-up, the limits and the stored record agree. Only the key changes: the role's
    # budget and mode below apply to the hosted entry.
    fallback_from: str | None = None
    target = active_fallback_target(role, key, resolved_config) if allow_fallback else None
    if target is not None:
        fallback_from, key = key, target

    definition = resolved_config.models.get(key)
    if definition is None or binding is None:
        return key, definition, fallback_from

    overrides: dict[str, object] = {
        field: value
        for field in ("max_tokens", "default_timeout")
        if (value := getattr(binding, field)) is not None
    }

    effective = definition.model_copy(update=overrides) if overrides else definition
    # FRE-1700: the deployment's ceiling lowers the role's budget, never raises it.
    if effective.max_timeout is not None and effective.default_timeout > effective.max_timeout:
        effective = effective.model_copy(update={"default_timeout": effective.max_timeout})
    if binding.mode is not None:
        effective = with_requested_mode(effective, binding.mode, role=role, deployment_key=key)
    return key, effective, fallback_from


def resolve_role_definition(
    role: str,
    *,
    model_key: str | None = None,
    config: ModelConfig | None = None,
    allow_fallback: bool = True,
) -> ModelDefinition | None:
    """Return a role's effective definition — see :func:`resolve_role_target`.

    Convenience wrapper for callers that need the definition but not the
    deployment key. Prefer :func:`resolve_role_target` when you also need the
    key (to acquire a concurrency slot, or to compare against a routing key).
    """
    return resolve_role_target(
        role, model_key=model_key, config=config, allow_fallback=allow_fallback
    )[1]


def resolve_active_context_length(role: str = "primary", *, fallback: int) -> int:
    """Return the active per-turn selection's model context window, or ``fallback``.

    Resolves through the per-turn selection contextvar (``config.selection``) and
    the role's binding default, so callers measure pressure against the real
    model window (e.g. 200K for cloud Sonnet, 131K for local Qwen) instead of a
    static, Qwen-calibrated constant. Shared by the in-turn compaction/consent
    gate (``orchestrator.executor._resolve_context_max``, FRE-972) and the
    pre-LLM gateway's Stage 7 budget trim (``request_gateway.pipeline``,
    FRE-978) — extracted here because ``request_gateway`` sits upstream of
    ``orchestrator`` and must not import from it.

    Args:
        role: Role name to resolve (``"primary"`` for the session's main model).
        fallback: Value to return when no model definition resolves, or
            resolution raises. Each caller carries its own historical
            constant here — the two current callers use different ones.

    Returns:
        The resolved model's ``context_length``, or ``fallback``.
    """
    try:
        from personal_agent.config.selection import get_current_selection  # noqa: PLC0415

        deployment_key, model_def = resolve_role_target(role, model_key=get_current_selection(role))
        if model_def is not None:
            return model_def.context_length
        log.warning("context_max_resolve_no_definition", deployment_key=deployment_key)
    except Exception as exc:
        log.warning("context_max_resolve_failed", error=str(exc), error_type=type(exc).__name__)
    return fallback


@dataclass(frozen=True)
class ActiveDeployment:
    """What the turn loop needs to know about the deployment that serves a role (FRE-1863).

    Attributes:
        deployment_key: The catalog key the role resolves to for the current turn.
        is_local: ``True`` when the deployment runs on a local provider and declares no
            positive price. A local entry carries no price field at all (``None`` reads as
            "free" for it); a cloud entry with an unset price falls back to litellm's
            registry, so placement is part of the test: an unpriced cloud deployment is
            never read as free.
        context_length: The deployment's context window, in tokens.
        max_tokens: The effective output cap of the role, or ``None`` when none is declared.
    """

    deployment_key: str
    is_local: bool
    context_length: int
    max_tokens: int | None


def resolve_active_deployment(
    role: str = "primary", *, model_key: str | None = None
) -> ActiveDeployment | None:
    """Return the facts of the deployment serving ``role`` in the current turn (FRE-1863).

    Resolves the same way as :func:`resolve_active_context_length`: through the per-turn
    selection contextvar and the role's binding default. When ``model_key`` is given, that
    deployment is read instead: a turn can answer from a deployment other than its role's
    (an image or a Tier-2 PDF pins the turn to the ``vision`` role), and its limits are the
    ones that apply. It fails closed: a key or selection that resolves to no definition, or
    any resolution error, returns ``None``, and a caller reads that as "paid, window
    unknown", which keeps the cautious limits.

    Args:
        role: Role name to resolve (``"primary"`` for the session's main model).
        model_key: A deployment key that overrides the role resolution, or ``None``.

    Returns:
        The active deployment, or ``None`` when it cannot be resolved.
    """
    try:
        from personal_agent.config.selection import get_current_selection  # noqa: PLC0415

        config = load_model_config()
        if model_key is not None:
            key, definition = model_key, config.models.get(model_key)
        else:
            key, definition = resolve_role_target(
                role, model_key=get_current_selection(role), config=config
            )
        if definition is None:
            return None
        priced = (definition.input_cost_per_token or 0.0) > 0.0 or (
            definition.output_cost_per_token or 0.0
        ) > 0.0
        return ActiveDeployment(
            deployment_key=key,
            is_local=config.placement_of(key) is Placement.LOCAL and not priced,
            context_length=definition.context_length,
            max_tokens=definition.max_tokens,
        )
    except Exception as exc:
        log.warning(
            "active_deployment_resolve_failed", error=str(exc), error_type=type(exc).__name__
        )
        return None


def is_selectable_binding(role: str, key: str, config: ModelConfig) -> bool:
    """Whether ``key`` is a legal user selection for ``role`` (ADR-0121 §6).

    Authorization is the **intersection** of a role-side and a model-side fact:
    the role is ``open`` (a blast-radius policy on the role) AND the key names a
    valid, ``kind``-compatible catalog entry (intrinsic to the model). Both
    halves are required and both fail closed — a pinned role, an unknown key, or
    a wrong-kind key all return ``False``.

    This is the single predicate behind both guardrail actions: the resolver
    (:func:`resolve_selected_deployment`) falls back to the default when it is
    ``False``, and the selection write API rejects the write when it is
    ``False``. (Provider *availability* — health — is a read-time concern layered
    on top by FRE-918/AC-5; existence + kind + open are the T2 checks.)

    Args:
        role: The role a selection is proposed for.
        key: The proposed catalog deployment key.
        config: The catalog to validate against.

    Returns:
        ``True`` iff ``role`` is open and ``key`` is a valid, kind-compatible
        deployment; ``False`` otherwise.
    """
    binding = config.roles.get(role)
    if binding is None or not binding.open:
        return False
    definition = config.models.get(key)
    if definition is None:
        return False
    return definition.kind is required_kind_for_role(role)


def resolve_selected_deployment(role: str, selection: str | None, config: ModelConfig) -> str:
    """Resolve the effective deployment key for a role given an advisory selection.

    Fail-closed (ADR-0121 §6): the ``selection`` is honoured ONLY when
    :func:`is_selectable_binding` accepts it (open role + valid, kind-compatible
    key). Otherwise the role's configured binding default wins — never an
    arbitrary or empty model. Pinned roles are never consulted, so a selection
    row that exists for a pinned role (injected directly, bypassing the write
    API) is structurally ignored (AC-4a).

    Args:
        role: The role being resolved.
        selection: The advisory selected key (from the selection store or a
            client), or ``None`` when the session has no selection for this role.
        config: The catalog to resolve against.

    Returns:
        The deployment key to run this role on — the honoured selection, or the
        role's configured binding default (its own name when the role is
        unbound, matching :func:`resolve_role_target`'s fallback). A binding
        default of ``INHERIT_DEPLOYMENT`` resolves to the primary's own
        deployment (ADR-0145 D1) — never returned as the literal sentinel.
        Recursion-safe: the catalog validator
        (:meth:`~personal_agent.llm_client.models.ModelConfig._bindings_are_valid_and_kind_compatible`)
        rejects a ``primary`` binding that names ``inherit``, so this is never
        called for ``role="primary"`` with a default of ``inherit`` itself.
    """
    binding = config.roles.get(role)
    default_key = binding.deployment if binding else role
    if default_key == INHERIT_DEPLOYMENT:
        default_key = resolve_inherited_deployment(config)
    if selection is None:
        return default_key
    return selection if is_selectable_binding(role, selection, config) else default_key


def role_candidates(
    role: str,
    config: ModelConfig,
    provider_availability: Mapping[str, bool],
    *,
    served_model_ids: Mapping[str, Collection[str]],
    is_listed: Callable[[str], bool] | None = None,
) -> list[str]:
    """Return the selectable, available candidate deployment keys for a role (ADR-0121 §3/§6, AC-5).

    Authorization is the same intersection :func:`is_selectable_binding` enforces —
    ``open`` (role-side) AND ``kind``-compatible (model-side) — with two further,
    read-time-only conditions layered on top: the deployment's provider must be
    currently available, and, for a LOCAL deployment, its id must be confirmed
    served (FRE-1415). A pinned role always returns an empty list, so this is
    safe to call for any role name without the caller pre-checking ``open``.

    FRE-1415: before this, availability was checked per *provider* only — every
    LOCAL deployment under one provider (e.g. ``slm_local``) inherited the same
    reachability bit, so a host serving one model still showed every declared
    local deployment as available. A LOCAL deployment is now additionally
    gated on ``model.id`` — not the catalog key — being present in that
    deployment's provider's served-id set, so two catalog keys that share one
    served id (``disable_thinking`` variants) both stay available together
    (AC-2) while an unloaded sibling does not (AC-1). CLOUD deployments are
    unaffected by the served set (AC-3): a reachable cloud provider offers its
    declared catalog, less any entry that its own model list lacks (FRE-1816).

    Args:
        role: The role to compute candidates for.
        config: The loaded catalog.
        provider_availability: Provider key -> currently available, from a fresh
            per-provider health check
            (:func:`personal_agent.llm_client.provider_health.check_all_providers`).
            A provider absent from this mapping is treated as unavailable
            (fail-closed).
        served_model_ids: LOCAL provider key -> served model ids, from
            :func:`personal_agent.llm_client.provider_health.check_local_served_ids`.
            A LOCAL provider absent from this mapping — an unreachable host, a
            probe failure, or simply never checked — fails every one of its
            deployments closed (AC-4/AC-5): never a silent fall-through to
            "everything available". Ignored entirely for CLOUD deployments.
        is_listed: Per-deployment predicate on the catalog key (FRE-1816): a CLOUD
            deployment is dropped when its provider's own model list was read and lacks
            its id (:func:`personal_agent.llm_client.offered_models.is_cloud_model_listed`).
            ``None`` applies no list check.

    Returns:
        Deployment keys whose ``kind`` matches the role's requirement, whose
        provider is available, and — for LOCAL deployments — whose id is
        confirmed served — the exact set AC-1 through AC-5 assert the picker
        may offer.
    """
    binding = config.roles.get(role)
    if binding is None or not binding.open:
        return []
    required = required_kind_for_role(role)
    candidates: list[str] = []
    for key, model in config.models.items():
        if model.kind is not required:
            continue
        provider_key = model.provider or ""
        is_local = config.placement_of(key) is Placement.LOCAL
        local_served = False
        if is_local:
            served = served_model_ids.get(provider_key)
            local_served = (
                provider_availability.get(provider_key, False)
                and served is not None
                and model.id in served
            )
        if is_local:
            # FRE-2048: a local entry that the server does not serve stays selectable while the
            # role falls back to a hosted entry that is available and listed.
            if not local_served and not _fallback_is_offered(
                role, key, config, provider_availability, is_listed
            ):
                continue
        elif not provider_availability.get(provider_key, False):
            continue
        elif is_listed is not None and not is_listed(key):
            continue
        candidates.append(key)
    return candidates


def _fallback_is_offered(
    role: str,
    key: str,
    config: ModelConfig,
    provider_availability: Mapping[str, bool],
    is_listed: Callable[[str], bool] | None,
) -> bool:
    """Return whether the local ``key`` answers through an available hosted fallback now."""
    target = active_fallback_target(role, key, config)
    if target is None:
        return False
    provider_key = config.models[target].provider or ""
    if not provider_availability.get(provider_key, False):
        return False
    return is_listed is None or is_listed(target)


def resolve_active_attribution(
    *,
    trace_id: str | None = None,
) -> tuple[str | None, str]:
    """Resolve the active primary model id and its config path string.

    ADR-0074 (FRE-376) requires every new session and every assistant
    message to carry the model attribution that was in effect when the row
    was written. This helper centralises the lookup so the service layer
    and the Redis event consumer both produce identical attribution.

    Args:
        trace_id: Originating chat trace, threaded through for log
            correlation on the warning path (ADR-0074 §I3). Optional because
            this helper is also called from startup smoke checks where no
            trace exists.

    The primary resolves the way the executor resolves it for the turn
    (FRE-1773): against the per-turn selection
    (:func:`~personal_agent.config.selection.get_current_selection`) when one
    is carried, else the ``primary`` binding. Outside a turn the selection is
    empty, so the binding applies.

    Returns:
        ``(primary_model_id, model_config_path_str)`` — ``primary_model_id``
        is ``None`` only if the config has no ``primary`` role assignment
        (degenerate startup config); ``model_config_path_str`` is always
        :data:`CATALOG_RELPATH`, retained so existing session/message rows keep a
        populated attribution column (ADR-0121 step 4 migrates this dimension to
        provider + model properly).
    """
    config_path_str = CATALOG_RELPATH
    try:
        # Resolve through the binding: "primary" is a ROLE, and since ADR-0121
        # the catalog is keyed by model, so models.get("primary") returns None
        # and every session/message would lose its model attribution.
        from personal_agent.config.selection import get_current_selection  # noqa: PLC0415

        _, primary = resolve_role_target("primary", model_key=get_current_selection("primary"))
        primary_id = primary.id if primary is not None else None
    except Exception as exc:  # noqa: BLE001 — keep the chat-turn path live
        log.warning(
            "model_attribution_resolve_failed",
            error=str(exc),
            config_path=config_path_str,
            trace_id=trace_id,
        )
        primary_id = None
    return primary_id, config_path_str


# Expected vision-capable roles on the deployed profiles (ADR-0101 §5).
# FRE-734: the drift that broke production was these roles unflagged in the
# deployed config file — so the startup guard checks these specific roles,
# not merely "some model is vision-capable".
#: Names expected to be vision-capable on the deployed config. A mix of ROLES
#: (primary, sub_agent) and DEPLOYMENT keys (claude_sonnet, claude_haiku) —
#: resolve_role_target handles both, since a name with no binding falls back to
#: a direct key lookup. A raw models[...] lookup would warn about the roles on
#: every boot now that ADR-0121 keys the catalog by model.
_EXPECTED_VISION_ROLES: tuple[str, ...] = (
    "primary",
    "sub_agent",
    "claude_sonnet",
    "claude_haiku",
)


def check_vision_capabilities(*, trace_id: str | None = None) -> tuple[list[str], list[str]]:
    """Log the active config's vision-capable roles and warn on drift (ADR-0101 §5).

    Startup drift guard (FRE-734). Vision broke in production once because the
    then-deployed second config file was never given the ``supports_vision`` flag
    that ``config/models.yaml`` carried, so every image turn failed routing while
    CI stayed green. FRE-916 phase 2 removed that whole class of drift by
    collapsing to a single catalog — this guard is retained because a role can
    still be re-bound to a deployment that lacks the flag. It emits a startup
    signal — an info line listing the
    vision-capable roles, plus a role-aware warning when an expected production
    role is not flagged — so the drift is visible in logs at boot, not discovered
    by a user.

    Non-fatal by design: vision is not load-bearing, so a config gap must not down
    the gateway; the CI parity test
    (``test_deployed_vision_capable_models_flagged``) is the real gate. Any failure
    loading the config is swallowed and logged, never raised.

    Args:
        trace_id: Optional trace correlation id. Startup has no request context,
            so this is normally None.

    Returns:
        ``(capable_roles, missing_roles)`` — ``capable_roles`` is every role key in
        the active config with ``supports_vision=True`` (sorted); ``missing_roles``
        is the subset of ``_EXPECTED_VISION_ROLES`` absent or not vision-flagged.
        Both empty lists on a load failure.
    """
    config_path_str = CATALOG_RELPATH
    try:
        cfg = load_model_config()
    except Exception as exc:  # noqa: BLE001 — startup diagnostic must never down the service
        log.warning(
            "vision_capabilities_check_failed",
            error=str(exc),
            config_path=config_path_str,
            trace_id=trace_id,
        )
        return [], []

    capable = sorted(key for key, model in cfg.models.items() if model.supports_vision)
    missing = [
        name
        for name in _EXPECTED_VISION_ROLES
        if (definition := resolve_role_target(name, config=cfg)[1]) is None
        or not definition.supports_vision
    ]

    log.info(
        "vision_capabilities_at_startup",
        vision_capable_roles=capable,
        config_path=config_path_str,
        trace_id=trace_id,
    )
    if missing:
        log.warning(
            "vision_capable_roles_missing",
            missing_roles=missing,
            config_path=config_path_str,
            remedy=(
                "Set supports_vision: true on these roles in the active model config "
                "(ADR-0101 §5; FRE-734 config-parity drift)."
            ),
            trace_id=trace_id,
        )
    return capable, missing
