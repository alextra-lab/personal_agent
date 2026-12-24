"""The broker configuration (ADR-0159 D5.10–D5.13; FRE-1683).

The values live in ``config/dev_agent/broker.yaml``. This module loads them into a frozen model and
refuses a file whose limits cannot hold.
"""

from __future__ import annotations

from decimal import Decimal
from ipaddress import IPv4Network
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, model_validator

from personal_agent.config.fx import eur_usd_rate
from personal_agent.cost_gate.gate import RESERVATION_TTL_SECONDS

DEFAULT_BROKER_CONFIG_PATH = (
    Path(__file__).resolve().parents[3] / "config" / "dev_agent" / "broker.yaml"
)

#: Time that a timed-out call needs to settle before its cost-gate reservation expires.
_SETTLE_MARGIN_SECONDS = 10


class CardModel(BaseModel):
    """One model that the approval card of ``start_dev_job`` offers (ADR-0159 Amendment 1, Q2).

    Attributes:
        model: The catalog key.
        label: The name that the card shows.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str = Field(min_length=1)
    label: str = Field(min_length=1)


class BrokerConfig(BaseModel):
    """The broker's limits, models and listeners.

    Attributes:
        job_cap_usd: The cap that a job starts with, in USD (ADR-0159 A1.1). The gateway writes it
            to the job's token row. The owner's steps raise it from there (A1.7, A1.9).
        budget_step_usd: The size of one budget step, in USD (A1.1, A1.5). An Extend adds the
            smallest multiple of it that fits the refused call.
        month_cap_eur: The per-UTC-month ceiling in EUR. A month with no approved step has it.
        call_timeout_seconds: The longest time a model call can run (D5.10).
        boundary_guard_seconds: No call starts this close to a cost-gate boundary (D5.11).
        max_output_tokens: The most output tokens one call can request.
        prompt_overhead_tokens: Added to the byte length of a request to bound its prompt tokens.
        max_request_bytes: The largest request body that the model route reads.
        local_max_output_tokens: The most output tokens one call to a model on a local provider
            can request (FRE-1864, FRE-1983). A local call costs nothing, so the paid bound of
            ``max_output_tokens`` does not apply, and neither does the catalog's ``max_tokens``
            (that value binds the chat). Qwen4 at effort ``high`` can use 16,384 tokens on
            reasoning alone, so a job call can use 32,768.
        local_call_timeout_seconds: The longest time a call to a local model can run. It holds a
            full prompt window of prefill and ``local_max_output_tokens`` of output. There is no
            cost-gate reservation to outlive, so the TTL rule of ``call_timeout_seconds`` does not
            apply. The route passes it to the client as the call's wall-clock bound. OpenCode's
            ``headerTimeout`` (``docker/dev-agent/opencode.json``) must be above it.
        local_prompt_window_tokens: The largest prompt that the route sends to a local model. A
            larger prompt is refused as ``context_length_exceeded``, so that the agent compacts
            instead of retrying it. The model server gives each request its own context. The window
            and the largest output must fit that context (see ``config/dev_agent/broker.yaml``).
        local_max_concurrent_calls: The most calls to one local provider that the broker has in
            flight at once. The gateway's own model calls share the same server slots.
        models: The catalog keys that a job token can name.
        default_model: The model of a job whose card named none.
        card_models: The models that the approval card offers, in display order. The owner
            chooses one on the card. The model never chooses it (ADR-0159 Amendment 1, Q2).
        model_port: Port of the model route.
        control_port: Port of the control API.
        control_subnet: The ``cloud-sim`` subnet. The control API binds the broker's address in it.
        opencode_port: Port of the OpenCode server in the agent container.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    job_cap_usd: Decimal = Field(gt=0)
    budget_step_usd: Decimal = Field(gt=0)
    month_cap_eur: Decimal = Field(gt=0)
    call_timeout_seconds: float = Field(gt=0)
    boundary_guard_seconds: float = Field(ge=0)
    max_output_tokens: int = Field(gt=0)
    prompt_overhead_tokens: int = Field(ge=0)
    max_request_bytes: int = Field(gt=0)
    local_max_output_tokens: int = Field(gt=0)
    local_call_timeout_seconds: float = Field(gt=0)
    local_prompt_window_tokens: int = Field(gt=0)
    local_max_concurrent_calls: int = Field(ge=1)
    models: tuple[str, ...] = Field(min_length=1)
    default_model: str
    card_models: tuple[CardModel, ...] = Field(min_length=1)
    model_port: int = Field(gt=0, lt=65536)
    control_port: int = Field(gt=0, lt=65536)
    control_subnet: IPv4Network
    opencode_port: int = Field(gt=0, lt=65536)

    @model_validator(mode="after")
    def _limits_hold(self) -> BrokerConfig:
        """Refuse limits that would let a cost-gate reservation expire, or a call cross a window."""
        if self.call_timeout_seconds + _SETTLE_MARGIN_SECONDS > RESERVATION_TTL_SECONDS:
            raise ValueError(
                f"call_timeout_seconds {self.call_timeout_seconds} leaves less than "
                f"{_SETTLE_MARGIN_SECONDS} s to settle before the cost-gate TTL "
                f"({RESERVATION_TTL_SECONDS} s)"
            )
        if self.boundary_guard_seconds < self.call_timeout_seconds + _SETTLE_MARGIN_SECONDS:
            raise ValueError(
                f"boundary_guard_seconds must be at least call_timeout_seconds + "
                f"{_SETTLE_MARGIN_SECONDS}, or a call and its settle can cross a cost-gate window "
                "boundary"
            )
        if self.default_model not in self.models:
            raise ValueError(f"default_model {self.default_model!r} is not in models")
        offered = [card.model for card in self.card_models]
        if len(set(offered)) != len(offered):
            raise ValueError("card_models lists a model twice")
        if not set(offered) <= set(self.models):
            raise ValueError(f"card_models {offered} is not inside models")
        if self.default_model not in offered:
            raise ValueError(f"default_model {self.default_model!r} is not in card_models")
        if self.model_port == self.control_port:
            raise ValueError("model_port and control_port must differ")
        return self

    @property
    def month_cap_usd(self) -> Decimal:
        """The per-month ceiling in the ledger currency, before any approved step.

        It converts ``month_cap_eur`` with the one rate of ``config/fx/eur_usd.yaml`` (FRE-1927).
        """
        return self.month_cap_eur * eur_usd_rate()


def load_broker_config(path: Path = DEFAULT_BROKER_CONFIG_PATH) -> BrokerConfig:
    """Load and validate the broker configuration.

    Args:
        path: The YAML file.

    Returns:
        The validated, frozen config.

    Raises:
        pydantic.ValidationError: If a value is missing or a limit cannot hold.
    """
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    return BrokerConfig.model_validate(data)
