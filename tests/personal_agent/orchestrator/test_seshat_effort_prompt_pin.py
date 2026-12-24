"""FRE-1622 (ADR-0157 D7 rule 2, AC-5): Standard's D2 planner prompt is the prompt D7 qualified.

Standard is the default level, so its D2 prompt (a ``planner_asked`` turn, ``admit_single``
true) is a routing configuration under ADR-0154 D7. The hash below is the ``prompt_hash`` of the
prompt that the passing D7 run of FRE-1837 qualified (ADR-0154 Status Updates, 2026-12-06). A
change to Standard's values in ``config/seshat_effort.yaml``, to the planner text, or to the
sub-agent tools that governance grants changes the prompt, and this test fails until a new
passing D7 run is posted and the hash is updated with it.
"""

from __future__ import annotations

import hashlib

from personal_agent.config.seshat_effort import (
    effort_spec,
    get_seshat_effort,
    reset_current_effort,
    set_current_effort,
)
from personal_agent.orchestrator.expansion_controller import (
    _build_planner_system_prompt,
    _current_sub_agent_tool_surface,
)

#: The sub-agent tools governance grants in NORMAL mode, as production and the probe rendered
#: them for the qualifying run (FRE-1622, 2026-10-20). ``artifact_read`` joined with ADR-0154
#: Amendment 3 (FRE-1678, 2026-10-25), which admits this one configuration without a passing D7 run.
QUALIFIED_SURFACE = [
    "artifact_read",
    "fetch_url",
    "get_library_docs",
    "measure_model_latency",
    "notes_search",
    "read",
    "read_skill",
    "recall_personal_history",
    "run_python",
    "search_logs",
    "search_memory",
    "web_search",
]

#: The granted surface now also holds ``probe_services`` (FRE-1803) and ``price_check`` (FRE-1988).
#: The planner prompt lists neither, so the prompt below is the qualified one: the owner stopped a
#: change of it (FRE-1780).
GRANTED_SURFACE = sorted([*QUALIFIED_SURFACE, "probe_services", "price_check"])

#: ``prompt_hash`` of the planner prompt that the passing D7 run of FRE-1837 qualified (2026-12-06):
#: ``qwen4-35b-a3b``, llama.cpp ``b13000-8b8de44c2``, ``UD-Q8_K_XL``, mode ``qwen4_thinking_off``,
#: 13 of 13 thresholds, 0 invalid plans. The prompt holds the extended decline rule and the schema
#: lines that give the ``SINGLE`` answer first. The report and fingerprint are on FRE-1837. Earlier
#: pins: ``d13f0dca…`` (ADR-0154 Amendment 3, FRE-1678) and ``74d78c3a…`` (FRE-1622).
STANDARD_D2_PROMPT_SHA256 = "360fa1a1b2a610e7090f7545001abd5e2db29457d5b90e6c5cad9e32cd871678"


def test_standard_is_the_default_level() -> None:
    assert get_seshat_effort().default_level == "standard"


def test_the_granted_surface_is_the_qualified_surface_and_probe_services() -> None:
    assert sorted(_current_sub_agent_tool_surface("pin")) == GRANTED_SURFACE


def test_the_planner_prompt_does_not_name_probe_services() -> None:
    token = set_current_effort(effort_spec("standard"))
    try:
        prompt = _build_planner_system_prompt(GRANTED_SURFACE, admit_single=True)
    finally:
        reset_current_effort(token)
    assert "probe_services" not in prompt
    assert "price_check" not in prompt  # FRE-1988


def test_standards_d2_prompt_is_the_qualified_prompt() -> None:
    token = set_current_effort(effort_spec("standard"))
    try:
        prompt = _build_planner_system_prompt(GRANTED_SURFACE, admit_single=True)
    finally:
        reset_current_effort(token)
    assert hashlib.sha256(prompt.encode()).hexdigest() == STANDARD_D2_PROMPT_SHA256
