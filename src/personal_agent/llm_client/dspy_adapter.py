"""DSPy adapter for structured LLM outputs.

This module provides integration between the LLM client and DSPy for structured
outputs via Pydantic models. Based on E-008 prototype evaluation and ADR-0010.

Usage:
    from personal_agent.llm_client.dspy_adapter import configure_dspy_lm

    # Configure DSPy once at module level
    lm = configure_dspy_lm(role=ModelRole.PRIMARY)
    dspy.configure(lm=lm)

    # Use DSPy signatures
    class MySignature(dspy.Signature):
        input_field: str = dspy.InputField()
        output_field: str = dspy.OutputField()

    predictor = dspy.ChainOfThought(MySignature)
    result = predictor(input_field="value")

Design:
- DSPy handles structured output generation via signatures
- Uses LM Studio's OpenAI-compatible endpoint (/v1/chat/completions)
- Supports ModelRole-based model selection from models.yaml
- Thread-safe configuration (can create multiple dspy.LM instances)

Related:
- ADR-0010: Structured LLM Outputs via Pydantic Models
- E-008: DSPy Prototype Evaluation
- experiments/dspy_prototype/setup_dspy.py
"""

from typing import Any

from personal_agent.config import settings
from personal_agent.config.model_loader import ModelConfigError, load_model_config
from personal_agent.llm_client.models import ModelDefinition, Placement
from personal_agent.llm_client.types import ModelRole
from personal_agent.telemetry import get_logger

log = get_logger(__name__)

try:
    import dspy  # type: ignore[import-untyped]
except ImportError:
    dspy = None  # type: ignore[assignment,unused-ignore]

# FRE-1715: DSPy 3.4 defaults to engine="auto", which calls providers through its
# bundled client. This project's transport seam, reasoning_effort mapping and the
# response_cost that dspy_gate settles against all belong to the LiteLLM route.
_DSPY_ENGINE = "litellm"


def resolve_dspy_target(role: ModelRole | str) -> tuple[str, ModelDefinition, bool]:
    """Resolve a DSPy role to its deployment, definition and cloud-ness.

    Extracted from :func:`configure_dspy_lm` so the cost gate can ask "is this
    role's DSPy call paid?" without re-deriving the answer. A second copy of
    this resolution is precisely the drift FRE-989 exists to remove: the gate
    and the client must agree on which deployment a role runs, or the gate
    reserves for one model while the call bills another.

    Args:
        role: Model role — a :class:`ModelRole` or a raw role/deployment name.

    Returns:
        ``(deployment_key, model_definition, is_cloud)``. ``is_cloud`` is
        ``True`` when the deployment's placement is anything but ``LOCAL`` —
        i.e. when the call costs money and must be gated.

    Raises:
        ModelConfigError: If the role resolves to no deployment definition.
    """
    try:
        model_configs = load_model_config()
    except ModelConfigError as e:
        log.error("model_config_load_failed", error=str(e), component="dspy_adapter")
        raise

    role_key = role.value if hasattr(role, "value") else role

    # Resolve through the Layer-3 binding: `role_key` may be a ROLE name, and
    # since ADR-0121 the catalog is keyed by model, so a direct lookup misses.
    # resolve_role_target falls back to a key lookup for names with no binding,
    # so both a role and a deployment alias work here.
    from personal_agent.config.model_loader import resolve_role_target  # noqa: PLC0415

    deployment_key, model_def = resolve_role_target(role_key, config=model_configs)
    if not model_def:
        raise ModelConfigError(
            f"No model configured for role '{role_key}'. "
            f"Available roles: {list(model_configs.models.keys())}"
        )

    is_cloud = model_configs.placement_of(deployment_key) is not Placement.LOCAL
    return deployment_key, model_def, is_cloud


def configure_dspy_lm(
    role: ModelRole | str,
    base_url: str | None = None,
    timeout_s: int | None = None,
    mode: str | None = None,
) -> Any:
    """Configure and return a DSPy LM instance for the specified model role.

    Supports both local (LM Studio) and cloud (Anthropic, OpenAI) models.
    Cloud models are identified by the ``provider`` field in models.yaml; they
    use the appropriate API key and do not need a custom ``api_base``.

    Args:
        role: Model role to lookup — either a ModelRole enum or a raw string
            role name (e.g. ``"captains_log_role"`` value from models.yaml).
        base_url: Local LM Studio base URL override. Ignored for cloud models.
        timeout_s: Timeout in seconds. Defaults to settings.llm_timeout_seconds for a cloud
            model, and to the deployment's own ``default_timeout`` for a local one (FRE-1911).
        mode: A named catalog mode that the call site asks for, as
            ``get_llm_client_for_key(mode=...)`` takes it (FRE-1911). A caller that passes a
            deployment key as ``role`` has lost the role binding's ``mode``, and passes it here.
            ``None`` keeps the catalogue's ``default_mode``.

    Returns:
        Configured dspy.LM instance ready to use with dspy.configure().

    Raises:
        ImportError: If dspy package is not installed.
        ModelConfigError: If model configuration is missing for role.

    Notes:
        - Local models: ``"openai/{model_id}"`` format, api_base = localhost endpoint
        - Cloud Anthropic: ``"anthropic/{model_id}"`` format, api_key from settings
        - Cloud OpenAI: ``"openai/{model_id}"`` format, api_key from settings (no api_base)
        - LiteLLM (used by DSPy) routes based on model string prefix
    """
    if dspy is None:
        raise ImportError(
            "dspy package is required for structured outputs. Install with: uv add dspy>=3.1.0"
        )

    # Accept both ModelRole enum and plain string role names (logging only —
    # resolve_dspy_target does its own normalisation).
    role_key = role.value if hasattr(role, "value") else role

    # `is_cloud` is derived from PLACEMENT, not from whether `provider` is set:
    # under ADR-0121 every deployment names a provider — including local ones
    # (slm_local) — so `provider is not None` no longer means "cloud", and local
    # deployments would be routed through LiteLLM as "slm_local/<id>" with no
    # api_base. See resolve_dspy_target for the check itself.
    _deployment_key, model_def, is_cloud = resolve_dspy_target(role)
    if mode is not None:
        from personal_agent.config.model_loader import with_requested_mode  # noqa: PLC0415

        model_def = with_requested_mode(
            model_def, mode, role=str(role_key), deployment_key=_deployment_key
        )

    model_id = model_def.id
    # FRE-1911: a local deployment states its own request budget (Qwen4: 600 s), as every other
    # local call reads it. The 120 s cloud default is below a thinking-on reflection's worst case.
    effective_timeout = timeout_s or (
        settings.llm_timeout_seconds if is_cloud else model_def.default_timeout
    )

    if is_cloud:
        # ── Cloud model path ─────────────────────────────────────────────────
        # LiteLLM routing uses "{provider}/{model_id}" strings natively.
        litellm_model = f"{model_def.provider}/{model_id}"

        api_key: str
        if model_def.provider == "anthropic":
            api_key = settings.anthropic_api_key or ""
        elif model_def.provider == "openai":
            api_key = settings.openai_api_key or ""
        else:
            api_key = ""

        log.info(
            "dspy_lm_configured",
            role=role_key,
            model=model_id,
            provider=model_def.provider,
            is_cloud=True,
            timeout_s=effective_timeout,
            component="dspy_adapter",
        )

        # FRE-1007: forward the deployment's declared reasoning depth. DSPy builds
        # its own litellm call, so without this the declaration reached every cloud
        # client EXCEPT this one — and this is Captain's Log reflection's *primary*
        # path (the manual client below is only its fallback), so the producer the
        # ticket cites as "the one that declares anything" was in fact running
        # undeclared here. Passed as a plain kwarg; dspy.LM forwards its extra
        # kwargs to litellm.
        lm_kwargs: dict[str, Any] = {}
        resolved_effort = model_def.resolve_mode().resolved_reasoning_effort
        if resolved_effort is not None:
            lm_kwargs["reasoning_effort"] = resolved_effort

        return dspy.LM(
            model=litellm_model,
            api_key=api_key,
            model_type="chat",
            timeout=effective_timeout,
            engine=_DSPY_ENGINE,
            **lm_kwargs,
        )

    # ── Local model path (existing behaviour) ────────────────────────────────
    effective_base_url = base_url or model_def.endpoint or settings.resolved_slm_base_url

    # Ensure base_url includes /v1 (required by LiteLLM routing)
    if not effective_base_url.endswith("/v1"):
        if effective_base_url.endswith("/v1/"):
            effective_base_url = effective_base_url.rstrip("/")
        else:
            effective_base_url = f"{effective_base_url.rstrip('/')}/v1"

    log.info(
        "dspy_lm_configured",
        role=role_key,
        model=model_id,
        base_url=effective_base_url,
        is_cloud=False,
        timeout_s=effective_timeout,
        component="dspy_adapter",
    )

    # FRE-1902: the parameters of every other local call. The Qwen4 template refuses a body
    # without ``chat_template_kwargs`` (FRE-1804), so this path sent a body that the server
    # answered with an error and the reflection fell to the manual client. It also ran at
    # DSPy's default sampler, not the one that the resolved mode declares. Both now come from
    # the builder that the client uses (thinking control, samplers, ``extra_body``), so the
    # two cannot drift. A mode that declares nothing for a key adds no key.
    from personal_agent.config import load_model_config  # noqa: PLC0415
    from personal_agent.llm_client.litellm_client import _dialect_params  # noqa: PLC0415

    local_kwargs: dict[str, Any] = {}
    dialect = model_def.resolve_dialect(load_model_config().providers.get(model_def.provider or ""))
    if dialect is not None:
        local_kwargs = _dialect_params(dialect, model_def.resolve_mode())

    return dspy.LM(
        model=f"openai/{model_id}",
        api_base=effective_base_url,
        api_key="lm-studio",  # Dummy key (LiteLLM requires non-empty)
        model_type="chat",
        timeout=effective_timeout,
        engine=_DSPY_ENGINE,
        **local_kwargs,
    )


def create_dspy_predictor(
    signature: type,
    module_type: str = "chain_of_thought",
    role: ModelRole = ModelRole.PRIMARY,
    base_url: str | None = None,
    timeout_s: int | None = None,
) -> Any:
    """Create a configured DSPy predictor for the given signature.

    This is a convenience function that combines LM configuration and predictor
    creation in one call. Useful for one-off predictions.

    Args:
        signature: DSPy signature class defining input/output fields.
        module_type: Type of DSPy module. Options: "predict", "chain_of_thought", "react".
        role: Model role for model selection. Defaults to PRIMARY.
        base_url: Optional LM Studio base URL.
        timeout_s: Optional timeout in seconds.

    Returns:
        Configured DSPy predictor (Predict, ChainOfThought, or ReAct).

    Raises:
        ValueError: If invalid module_type is specified.
        ImportError: If dspy package is not installed.
        ModelConfigError: If model configuration is missing.

    Example:
        >>> import dspy
        >>> from personal_agent.llm_client.dspy_adapter import create_dspy_predictor
        >>>
        >>> class AnswerQuestion(dspy.Signature):
        ...     question: str = dspy.InputField()
        ...     answer: str = dspy.OutputField()
        >>>
        >>> predictor = create_dspy_predictor(AnswerQuestion, module_type="chain_of_thought")
        >>> result = predictor(question="What is Python?")
        >>> print(result.answer)

    Notes:
        - This function configures DSPy globally (dspy.configure())
        - For multiple predictors, consider calling configure_dspy_lm() once
        - ChainOfThought recommended for complex reasoning tasks
        - ReAct not recommended for tool execution (per E-008 Test Case C)
    """
    if dspy is None:
        raise ImportError("dspy package is required. Install with: uv add dspy>=3.1.0")

    # Configure DSPy with the specified model role
    lm = configure_dspy_lm(role=role, base_url=base_url, timeout_s=timeout_s)
    dspy.configure(lm=lm)

    # Create predictor based on module type
    if module_type == "predict":
        return dspy.Predict(signature)
    elif module_type == "chain_of_thought":
        return dspy.ChainOfThought(signature)
    elif module_type == "react":
        return dspy.ReAct(signature)
    else:
        raise ValueError(
            f"Invalid module_type '{module_type}'. Options: 'predict', 'chain_of_thought', 'react'"
        )
