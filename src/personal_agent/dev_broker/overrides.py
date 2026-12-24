"""The owner's price and cap edits, as the broker sees them (FRE-1988).

The owner edits a model price or a budget cap in the settings menu. The gateway keeps the edit in
its process copy (``config/setting_overrides``). The broker is another process, and its role holds
no grant on ``settings_overrides``. It reads the view ``broker_overrides`` instead: the
``deployment.*`` and ``cap.*`` rows and no other row.

The broker reads the view at start and again when its copy is older than ``max_age_seconds``. An
edit reaches a call within that time. A read that fails keeps the copy that the broker holds, and
the next call after the interval tries again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

import asyncpg  # type: ignore[import-untyped]
import structlog

from personal_agent.config import load_model_config
from personal_agent.config.model_loader import ModelConfigError
from personal_agent.config.setting_overrides import (
    CAP_PARAMETER_PREFIX,
    DEPLOYMENT_PARAMETER_PREFIX,
    replace_overrides,
)
from personal_agent.cost_gate.policy import read_stored_overrides
from personal_agent.dev_broker.clock import Clock
from personal_agent.llm_client.models import ModelDefinition
from personal_agent.llm_client.pricing import register_model_pricing

log = structlog.get_logger(__name__)

#: The view that the broker's role may read. It holds the two families below and no other row.
BROKER_OVERRIDES_VIEW = "broker_overrides"
PREFIXES = (DEPLOYMENT_PARAMETER_PREFIX, CAP_PARAMETER_PREFIX)


class PriceOverrides:
    """Keeps the broker's copy of the owner's price and cap edits current."""

    def __init__(self, pool: asyncpg.Pool, clock: Clock, *, max_age_seconds: float = 30.0) -> None:
        """Initialise the reader.

        Args:
            pool: A pool as the broker's role.
            clock: The broker's time source.
            max_age_seconds: How old the copy may be before the next call reads the view again.
        """
        self._pool = pool
        self._clock = clock
        self._max_age = max_age_seconds
        self._lock = asyncio.Lock()
        self._read_at: float | None = None
        self._catalog: Mapping[str, ModelDefinition] | None = None

    async def refresh(self) -> Mapping[str, ModelDefinition]:
        """Read the view, apply the rows and register the prices again.

        Returns:
            The catalog with the owner's edits applied.

        Raises:
            asyncpg.PostgresError: If the view cannot be read (a missing grant, a missing view).
            ModelConfigError: If a stored edit does not fit the catalog.
        """
        stored = await read_stored_overrides(self._pool, PREFIXES, relation=BROKER_OVERRIDES_VIEW)
        replace_overrides(stored)
        model_config = load_model_config()
        register_model_pricing(model_config)
        self._catalog = model_config.models
        self._read_at = self._clock.now().timestamp()
        log.info("dev_broker_overrides_loaded", parameters=sorted(stored))
        return model_config.models

    async def catalog(
        self, fallback: Mapping[str, ModelDefinition]
    ) -> Mapping[str, ModelDefinition]:
        """Return the catalog that a call prices with.

        Args:
            fallback: The catalog that the broker started with. It applies until a read succeeds.

        Returns:
            The catalog with the owner's edits, at most ``max_age_seconds`` old.
        """
        now = self._clock.now().timestamp()
        if self._read_at is not None and now - self._read_at < self._max_age:
            return self._catalog or fallback
        async with self._lock:
            if self._read_at is not None and now - self._read_at < self._max_age:
                return self._catalog or fallback
            try:
                return await self.refresh()
            except (asyncpg.PostgresError, OSError, ModelConfigError, ValueError) as exc:
                # Keep what the broker holds. Try again after the interval, not on every call.
                log.warning("dev_broker_overrides_unread", error_type=type(exc).__name__)
                self._read_at = now
                return self._catalog or fallback
