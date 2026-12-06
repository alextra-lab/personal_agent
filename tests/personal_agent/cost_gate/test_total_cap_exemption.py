"""FRE-1823 (ADR-0159 A1 Q1): the dev_agent role leaves the weekly ``_total`` cap.

AC-2: with the ``_total`` weekly counter full, a ``dev_agent`` reservation is admitted and a
``main_inference`` reservation is still refused. The pure tests need no database. The
integration tests run the same rule against Postgres counters.
"""

from __future__ import annotations

from decimal import Decimal

import asyncpg
import pytest

from personal_agent.cost_gate import (
    BudgetConfig,
    BudgetDenied,
    CapEntry,
    CostGate,
    OnDenialBehaviour,
    RoleConfig,
)
from personal_agent.cost_gate.gate import _window_start
from personal_agent.cost_gate.role_map import role_totality_findings


def _role() -> RoleConfig:
    return RoleConfig(
        default_output_tokens=256, safety_factor=1.0, on_denial=OnDenialBehaviour.RAISE
    )


def _config(
    *, capped: str, exempt: str, outside: list[str] | None = None, total: Decimal = Decimal("0")
) -> BudgetConfig:
    """A config with one capped role, one exempt role and a full (zero) weekly ``_total`` cap."""
    return BudgetConfig(
        version=1,
        roles={capped: _role(), exempt: _role()},
        caps=[
            CapEntry(time_window="daily", role=capped, cap_usd=Decimal("100")),
            CapEntry(time_window="weekly", role="_total", cap_usd=total),
        ],
        uncapped_roles=[exempt],
        outside_total_roles=[exempt] if outside is None else outside,
    )


def test_an_outside_role_has_no_total_cap_and_the_others_keep_it() -> None:
    """An outside role gets no ``_total`` cap. Other roles keep it."""
    config = _config(capped="main_inference", exempt="dev_agent")
    assert [c.role for c in config.caps_for("dev_agent")] == []
    assert [c.role for c in config.caps_for("main_inference")] == ["main_inference", "_total"]


def test_a_role_not_listed_outside_stays_in_the_total_cap() -> None:
    """An empty list keeps every role inside ``_total`` (the old behaviour)."""
    config = _config(capped="main_inference", exempt="dev_agent", outside=[])
    assert [c.role for c in config.caps_for("dev_agent")] == ["_total"]


def test_a_stale_outside_total_entry_is_a_finding() -> None:
    """A name that no role declares is drift, and the startup check reports it."""
    config = _config(capped="main_inference", exempt="dev_agent", outside=["gone_role"])
    findings = role_totality_findings(config, role_map={}, non_gated=set())
    assert any("outside_total_roles" in f and "gone_role" in f for f in findings)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_with_the_total_counter_full_dev_agent_is_admitted_and_main_inference_is_refused(
    db_pool: asyncpg.Pool, unique_role: str
) -> None:
    """AC-2: the full ``_total`` counter refuses a capped role and admits an outside role."""
    from personal_agent.config import settings

    # The cleanup fixture removes rows of unique_role. A refused reserve leaves no counter row.
    exempt = unique_role
    capped = f"{unique_role}_cap"
    config = _config(capped=capped, exempt=exempt)
    gate = CostGate(config=config, db_url=settings.database_url)
    await gate.connect()
    try:
        before = await db_pool.fetchval(
            "SELECT COALESCE(SUM(running_total), 0) FROM budget_counters "
            "WHERE role = '_total' AND time_window = 'weekly' AND window_start = $1",
            _window_start("weekly"),
        )
        rid = await gate.reserve(exempt, Decimal("0.10"))
        assert rid is not None
        with pytest.raises(BudgetDenied) as denied:
            await gate.reserve(capped, Decimal("0.10"))
        assert denied.value.role == "_total"
        after = await db_pool.fetchval(
            "SELECT COALESCE(SUM(running_total), 0) FROM budget_counters "
            "WHERE role = '_total' AND time_window = 'weekly' AND window_start = $1",
            _window_start("weekly"),
        )
        assert after == before, "an admitted dev_agent reservation must not add to _total"
        await gate.refund(rid)
    finally:
        await gate.disconnect()


def test_the_committed_template_keeps_dev_agent_outside_the_total_cap() -> None:
    """The template that CI loads has the same rule as the live file needs (AC-17)."""
    from personal_agent.cost_gate import load_budget_config
    from tests._helpers.budget_config import budget_config_path

    template = budget_config_path().with_name("budget.yaml.example")
    config = load_budget_config(template)
    assert "dev_agent" in config.outside_total_roles
    assert "_total" not in [c.role for c in config.caps_for("dev_agent")]
    assert "_total" in [c.role for c in config.caps_for("main_inference")]
