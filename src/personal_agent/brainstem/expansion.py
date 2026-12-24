"""Brainstem expansion signal — the expansion budget.

The expansion_budget signal tells the gateway how many concurrent sub-agents
are safe to run.

See: docs/specs/COGNITIVE_ARCHITECTURE_REDESIGN_v2.md Section 4.8
"""

from __future__ import annotations

from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# Thresholds for resource pressure
_CPU_HIGH = 70.0
_CPU_CRITICAL = 90.0
_MEMORY_HIGH = 75.0
_MEMORY_CRITICAL = 90.0


def compute_expansion_budget(
    metrics: dict[str, Any],
    max_budget: int = 3,
) -> int:
    """Compute how many concurrent sub-agents are safe to run.

    Args:
        metrics: System metrics from brainstem sensors (poll_system_metrics()).
            Expected keys: perf_system_cpu_load, perf_system_mem_used.
            Optional key: active_inference_count (defaults to 0 if absent).
        max_budget: Maximum expansion budget when fully calm.

    Returns:
        Number of safe concurrent sub-agents (0 to max_budget).
    """
    cpu = metrics.get("perf_system_cpu_load")
    memory = metrics.get("perf_system_mem_used")
    active: int = metrics.get("active_inference_count", 0)

    if cpu is None or memory is None:
        logger.warning(
            "expansion_budget_missing_metrics",
            metrics=list(metrics.keys()),
            fallback_action="max_budget",
        )
        return max_budget

    budget = max_budget

    if cpu >= _CPU_CRITICAL:
        budget = 0
    elif cpu >= _CPU_HIGH:
        budget = min(budget, 1)

    if memory >= _MEMORY_CRITICAL:
        budget = 0
    elif memory >= _MEMORY_HIGH:
        budget = min(budget, 1)

    if active >= 2:
        budget = 0
    elif active >= 1:
        budget = min(budget, 1)

    logger.debug(
        "expansion_budget_computed",
        cpu_percent=cpu,
        memory_percent=memory,
        active_inference=active,
        budget=budget,
    )

    return max(0, budget)
