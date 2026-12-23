"""Static validation of the Elasticsearch index templates (FRE-534 / A2).

These tests are *static* — they parse the repo template JSON under
``docker/elasticsearch/`` and the registration in ``scripts/setup-elasticsearch.sh``
without touching a live cluster. They encode the FRE-533 reconciliation findings
so the "first-pass-wrong mappings" failure mode is caught in CI rather than in
production (this also seeds the FRE-540 A3 checker).

Source of truth: ``docs/research/2026-06-08-fre-533-telemetry-surface-reconciliation.md``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ES_DIR = REPO_ROOT / "docker" / "elasticsearch"
SETUP_SCRIPT = REPO_ROOT / "scripts" / "setup-elasticsearch.sh"


def _load(name: str) -> dict:
    return json.loads((ES_DIR / name).read_text())


def _dynamic_rule(template: dict, rule_name: str) -> dict | None:
    """Return the ``mapping`` block of a named dynamic_template, or None."""
    rules = template["template"]["mappings"].get("dynamic_templates", [])
    for entry in rules:
        if rule_name in entry:
            return entry[rule_name]
    return None


def _props(template: dict) -> dict:
    return template["template"]["mappings"]["properties"]


# --------------------------------------------------------------------------- #
# Every template file is structurally valid.
# --------------------------------------------------------------------------- #

TEMPLATE_FILES = sorted(p.name for p in ES_DIR.glob("*-index-template.json"))


@pytest.mark.parametrize("name", TEMPLATE_FILES)
def test_template_is_structurally_valid(name: str) -> None:
    """Every template file is valid JSON with index patterns and a mappings block."""
    tpl = _load(name)
    assert isinstance(tpl.get("index_patterns"), list) and tpl["index_patterns"]
    assert "mappings" in tpl["template"]
    assert "properties" in tpl["template"]["mappings"]


# --------------------------------------------------------------------------- #
# agent-logs (index-template.json) — trap fixes.
# --------------------------------------------------------------------------- #


def test_logs_has_ms_fields_as_float_rule() -> None:
    """agent-logs has the ms_fields_as_float rule (defeats the 0.0->long trap)."""
    tpl = _load("index-template.json")
    rule = _dynamic_rule(tpl, "ms_fields_as_float")
    assert rule is not None, "ms_fields_as_float rule missing (0.0->long trap)"
    assert rule["mapping"]["type"] == "float"


def test_logs_has_numeric_ratios_as_float_rule() -> None:
    """agent-logs covers generic numerics (ratio/rate/score/pct/cost) -> float (ADR-0090 D2).

    A new, not-yet-explicit float field first seen as a bare ``0`` would otherwise
    infer ``long`` and truncate every later non-integer value (the float->long trap).
    The rule must fire on the float-quantity name families and must NOT swallow
    genuine integer counters (``*_count``, ``iteration``, ``max_iterations``).
    Mirrors the agent-insights ``cost_ratio_as_float`` rule.
    """
    tpl = _load("index-template.json")
    rule = _dynamic_rule(tpl, "numeric_ratios_as_float")
    assert rule is not None, "numeric_ratios_as_float rule missing (float->long trap, ADR-0090 D2)"
    assert rule["mapping"]["type"] == "float"
    compiled = re.compile(rule["match"])
    for leaf in (
        "cache_hit_ratio",
        "success_rate",
        "quality_score",
        "completion_pct",
        "completion_percent",
        "extra_cost_usd",
        "confidence",
        "model_confidence",
    ):
        assert compiled.match(leaf), f"numeric_ratios_as_float should map leaf {leaf!r} -> float"
    for counter in ("widget_count", "retry_count", "iteration", "max_iterations", "total_steps"):
        assert not compiled.match(counter), (
            f"numeric_ratios_as_float must NOT coerce integer counter {counter!r} to float"
        )


def test_logs_threshold_floats_are_explicit() -> None:
    """The three threshold fields are pinned float, not dynamic long."""
    props = _props(_load("index-template.json"))
    for field in ("calibration_threshold", "governance_threshold", "threshold"):
        assert props.get(field, {}).get("type") == "float", f"{field} must be float"


def test_logs_cost_gate_money_fields_are_double() -> None:
    """cost_gate money fields are pinned double, not dynamic keyword (FRE-536).

    ``gate.py`` previously emitted these as ``str(Decimal)`` so they fell through
    to the default keyword mapping and could not be summed. FRE-536 renames them
    to ``*_usd`` and emits ``float(...)``; the template must pin each as double so
    the cost & budget dashboard can aggregate them.
    """
    props = _props(_load("index-template.json"))
    for field in (
        "amount_usd",
        "actual_cost_usd",
        "reserved_usd",
        "delta_usd",
        "reservation_amount_usd",
    ):
        assert props.get(field, {}).get("type") == "double", f"{field} must be double"


def test_logs_adr0092_turn_status_session_fields_explicit() -> None:
    """ADR-0092 turn_status session fields are explicitly mapped (FRE-571, ADR-0090 D6).

    FRE-570 added six session-scoped fields to the ``turn_status`` projector payload
    (``observability/topology/projector.py``). The agent-logs Guarded-dynamic done-bar
    (ADR-0090 §D6) requires each trap-class field to be explicitly mapped so it is never
    silently coerced if it ever lands in ``agent-logs-*``:

    * ``session_cost_usd`` → ``double`` — money; defeats the float->long trap and matches
      every sibling ``*_usd`` field (see ``test_logs_cost_gate_money_fields_are_double``).
    * ``session_context_tokens`` → ``long`` — token magnitude (matches ``total_tokens``).
    * ``compaction_count`` / ``cache_reset_count`` / ``quality_alert_count`` → ``integer``
      (matches the ``*_count`` convention).
    * ``quality_alert`` → ``object`` carrying ``severity`` (keyword; ``"high"``/``"low"``
      literal) and ``phases_fired`` (integer; emitted as a list of phase IDs).
    """
    props = _props(_load("index-template.json"))
    assert props.get("session_cost_usd", {}).get("type") == "double", (
        "session_cost_usd must be double (money; float->long trap)"
    )
    assert props.get("session_context_tokens", {}).get("type") == "long", (
        "session_context_tokens must be long"
    )
    for field in ("compaction_count", "cache_reset_count", "quality_alert_count"):
        assert props.get(field, {}).get("type") == "integer", f"{field} must be integer"
    qa = props.get("quality_alert", {})
    assert qa.get("type") == "object", "quality_alert must be an explicit object"
    qa_props = qa.get("properties", {})
    assert qa_props.get("severity", {}).get("type") == "keyword", (
        "quality_alert.severity must be keyword"
    )
    assert qa_props.get("phases_fired", {}).get("type") == "integer", (
        "quality_alert.phases_fired must be integer"
    )


def test_logs_context_occupancy_object_explicit() -> None:
    """FRE-593 context occupancy breakdown is an explicit object with four long leaves.

    ``budget.py`` emits ``context_occupancy={memory_tokens, tool_tokens,
    reasoning_tokens, total}`` on the ``context_budget_applied`` event. Per ADR-0090
    guarded-dynamic discipline every known numeric field is pinned explicitly so it can
    never be silently coerced. All four are token magnitudes → ``long`` (matching
    ``total_tokens``/``input_tokens``/``output_tokens``). It is an ES ``object`` mapping
    (flattened dotted leaves), *not* ``nested``. Note the breakdown carries its own
    ``total`` leaf inside the object — the flat top-level ``total`` field (consolidation
    counts, ``integer``) is a separate field and must remain untouched.
    """
    props = _props(_load("index-template.json"))
    occ = props.get("context_occupancy", {})
    assert occ.get("type") == "object", "context_occupancy must be an explicit object"
    assert "properties" in occ, "context_occupancy must declare its leaves explicitly"
    occ_props = occ["properties"]
    for leaf in ("memory_tokens", "tool_tokens", "reasoning_tokens", "total"):
        assert occ_props.get(leaf, {}).get("type") == "long", (
            f"context_occupancy.{leaf} must be long (token magnitude)"
        )
    # The flat consolidation `total` field is unrelated and stays integer.
    assert props.get("total", {}).get("type") == "integer", (
        "top-level flat `total` (consolidation counts) must stay integer"
    )


def test_logs_free_text_covers_genuine_long_text_leaves() -> None:
    """free_text maps the genuine long-text leaves to text."""
    tpl = _load("index-template.json")
    rule = _dynamic_rule(tpl, "free_text")
    assert rule is not None
    pattern = rule["match"]
    compiled = re.compile(pattern)
    for leaf in ("content", "content_value", "response_preview", "message_excerpt", "summary"):
        assert compiled.match(leaf), f"free_text should map leaf {leaf!r} -> text"
    assert rule["mapping"]["type"] == "text"


def test_logs_denial_reason_stays_keyword() -> None:
    """denial_reason stays keyword (it feeds a terms-agg donut)."""
    # denial_reason feeds a terms-agg donut (extraction_retry_health.ndjson);
    # text would break it. Explicit keyword with a raised ignore_above.
    tpl = _load("index-template.json")
    props = _props(tpl)
    assert props.get("denial_reason", {}).get("type") == "keyword"
    assert props["denial_reason"].get("ignore_above", 0) >= 1024
    free_text = _dynamic_rule(tpl, "free_text")
    assert not re.compile(free_text["match"]).match("denial_reason")


def test_logs_pins_engine_identity_fields_as_keyword() -> None:
    """FRE-1588: the engine a call was served by is aggregable, never analysed text.

    ``system_fingerprint`` (llama.cpp build) and ``response_model`` are compared
    by exact value across turns, so both are explicit ``keyword``. Additive: no
    existing field changes type.
    """
    props = _props(_load("index-template.json"))
    for field in ("system_fingerprint", "response_model"):
        assert props.get(field) == {"type": "keyword"}, f"{field} must be an explicit keyword"


def test_logs_pins_inference_server_as_keyword() -> None:
    """FRE-1972: the configured server name is aggregable, so a panel can split by server."""
    props = _props(_load("index-template.json"))
    assert props.get("inference_server") == {"type": "keyword"}


# --------------------------------------------------------------------------- #
# agent-logs field-growth bound (FRE-544 / ADR-0090 Guarded-dynamic + cap).
# --------------------------------------------------------------------------- #


def _settings(template: dict) -> dict:
    return template["template"].get("settings", {})


def test_logs_has_total_fields_cap_that_does_not_drop_docs() -> None:
    """agent-logs caps mapped fields and skips (not drops) beyond the cap (FRE-544).

    FRE-983: cap raised 300 -> 1000. The live cluster's agent-logs sat at ~292 of
    300 leaf fields and was actively dropping ~3% of docs' unmappable fields
    (parent_span_id, task_id, to_state, ...) via ignore_dynamic_beyond_limit. The
    raise was applied live but must live in the repo template too, or a
    setup-elasticsearch.sh re-run would silently regress it back to 300.
    """
    s = _settings(_load("index-template.json"))
    assert s.get("index.mapping.total_fields.limit") == 1000, (
        "agent-logs must cap dynamic field growth at 1000 (FRE-983 durable raise)"
    )
    # ignore_dynamic_beyond_limit=true → over-cap docs index (fields skipped to _source),
    # never rejected. Required: dropping telemetry docs is unacceptable for a catch-all.
    assert s.get("index.mapping.total_fields.ignore_dynamic_beyond_limit") is True, (
        "must skip over-cap dynamic fields, not reject the document"
    )


def test_logs_stays_guarded_dynamic_not_locked() -> None:
    """agent-logs stays dynamic:true (ADR-0090 Guarded-dynamic), keeping dynamic_templates live."""
    m = _load("index-template.json")["template"]["mappings"]
    assert m.get("dynamic") in (True, "true"), (
        "agent-logs must remain dynamic:true (Guarded-dynamic)"
    )
    assert m.get("dynamic_templates"), "dynamic_templates must remain (string/numeric safety)"


def test_logs_arguments_subtree_collapsed() -> None:
    """The arguments.* sprawl subtree is dynamic:false with its referenced subfields kept."""
    args = _props(_load("index-template.json")).get("arguments", {})
    assert args.get("type") == "object"
    assert args.get("dynamic") is False, "arguments must be dynamic:false to stop tool-arg sprawl"
    sub = args.get("properties", {})
    for f in ("name", "title", "trace_id"):
        assert sub.get(f, {}).get("type") == "keyword", f"arguments.{f} must stay keyword"
    # trace_id is a join key — keyword exact-match (ADR-0074).
    assert sub["trace_id"]["type"] == "keyword"


def test_logs_dashboard_referenced_fields_are_explicit() -> None:
    """All promoted dashboard-referenced fields are explicit so the cap can't skip a panel field."""
    props = _props(_load("index-template.json"))
    scalars = {
        "attempt_number": "long",
        "cpu_load": "float",
        "memory_used": "float",
        "from_state": "keyword",
        "role": "keyword",
        "provider": "keyword",
        "target_agent": "keyword",
        "title": "keyword",
        "trimmed": "boolean",
    }
    for field, typ in scalars.items():
        assert props.get(field, {}).get("type") == typ, f"{field} must be explicit {typ}"
    # nested referenced fields
    assert props["context_messages"]["properties"]["role"]["type"] == "keyword"
    assert props["messages_preview"]["properties"]["role"]["type"] == "keyword"
    assert props["phases"]["properties"]["offset_ms"]["type"] == "float"
    ps = props["phases_summary"]["properties"]
    for phase in ("llm_inference", "other", "persistence", "setup", "synthesis", "tool_execution"):
        assert ps[phase]["properties"]["duration_ms"]["type"] == "float", (
            f"phases_summary.{phase}.duration_ms must be explicit float"
        )


def test_logs_event_keys_stay_keyword() -> None:
    """event/event_type remain keyword (FRE-407/409 split — must not regress)."""
    props = _props(_load("index-template.json"))
    assert props.get("event", {}).get("type") == "keyword"
    assert props.get("event_type", {}).get("type") == "keyword"


# --------------------------------------------------------------------------- #
# New family templates — insights + slm-health.
# --------------------------------------------------------------------------- #


def test_insights_template_exists_and_fixes_join_key_and_costs() -> None:
    """Insights template fixes the component_id join key and pins cost floats."""
    tpl = _load("insights-index-template.json")
    assert "agent-insights-*" in tpl["index_patterns"]
    # join key: evidence.component_id resolves to keyword via ids_keyword (*_id).
    ids = _dynamic_rule(tpl, "ids_keyword")
    assert ids is not None and ids["mapping"]["type"] == "keyword"
    assert re.fullmatch(
        r".*\*_id|\*_id|.*_id", ids["match"].replace("^", "").replace("$", "")
    ) or ids["match"].endswith("_id")
    # cost/ratio/confidence defended as float.
    cost = _dynamic_rule(tpl, "cost_ratio_as_float")
    assert cost is not None and cost["mapping"]["type"] in ("float", "double")
    props = _props(tpl)
    assert props["insight_type"]["type"] == "keyword"
    assert props["record_type"]["type"] == "keyword"
    assert props["confidence"]["type"] in ("float", "double")
    assert props["evidence"]["properties"]["component_id"]["type"] == "keyword"
    assert props["evidence"]["properties"]["baseline_cost_usd"]["type"] in ("float", "double")


def test_slm_health_template_covers_full_model() -> None:
    """slm-health template maps every field of the snapshot model, with the right type."""
    from personal_agent.observability.slm_health.snapshot import SlmHealthSnapshot

    tpl = _load("monitors-slm-health-index-template.json")
    assert "agent-monitors-slm-health-*" in tpl["index_patterns"]
    props = _props(tpl)
    # A field added to the model without a mapping would fall to dynamic mapping, where a
    # null never creates the mapping and a later value picks a type by its first sight.
    unmapped = set(SlmHealthSnapshot.model_fields) - set(props)
    assert not unmapped, f"snapshot fields with no template mapping: {sorted(unmapped)}"
    expected = {
        "status": "keyword",
        "reachable": "boolean",
        "model_loaded": "boolean",
        "gpu_util_pct": "float",
        "vram_used_mb": "float",
        "vram_total_mb": "float",
        "queue_depth": "integer",
        "latency_ema_ms": "float",
        "model_id": "keyword",
        "probe_latency_ms": "float",
        "generation_ok": "boolean",  # FRE-1474
        "generation_skip_reason": "text",  # FRE-1474
        "generation_probe_latency_ms": "float",  # FRE-1474
        "thinking_canary_ok": "boolean",  # FRE-1368
        "thinking_canary_skip_reason": "text",  # FRE-1368
        "thinking_canary_error": "text",  # FRE-1368
        "thinking_canary_on_reasoning_chars": "integer",  # FRE-1368
        "thinking_canary_off_reasoning_chars": "integer",  # FRE-1368
        "probed_at": "date",
        "trace_id": "keyword",  # join-key fix (was text)
        "error": "text",
        "kind": "keyword",
    }
    for field, typ in expected.items():
        assert props.get(field, {}).get("type") == typ, f"{field} must be {typ}"


# --------------------------------------------------------------------------- #
# Captains 3-way split.
# --------------------------------------------------------------------------- #


def test_captains_three_way_split() -> None:
    """Captains is split three ways with the correct priority ladder."""
    assert not (ES_DIR / "captains-index-template.json").exists(), (
        "old straddling captains-index-template.json should be removed"
    )
    captures = _load("captains-captures-index-template.json")
    reflections = _load("captains-reflections-index-template.json")
    subagents = _load("captains-subagents-index-template.json")

    assert captures["index_patterns"] == ["agent-captains-captures-*"]
    assert reflections["index_patterns"] == ["agent-captains-reflections-*"]
    assert subagents["index_patterns"] == ["agent-captains-captures-subagents*"]

    assert captures["priority"] == 110
    assert reflections["priority"] == 110
    # subagents must out-rank captures for the overlapping index name.
    assert subagents["priority"] > captures["priority"]


def test_subagents_pins_its_shape() -> None:
    """Subagents template pins its own shape (chars/mode/booleans)."""
    props = _props(_load("captains-subagents-index-template.json"))
    for field in (
        "system_prompt_chars",
        "digest_chars",
        "context_chars",
        "full_output_chars",
        "skill_index_block_chars",
        "tool_result_chars_absorbed",
    ):
        assert props.get(field, {}).get("type") in ("long", "integer"), field
    assert props["mode"]["type"] == "keyword"
    assert props["memory_in_context"]["type"] == "boolean"
    assert props["success"]["type"] == "boolean"


def test_subagents_pins_tool_loop_fields() -> None:
    """FRE-1389: tool-loop activity fields are explicitly mapped, not dynamic."""
    props = _props(_load("captains-subagents-index-template.json"))
    assert props["tool_iterations"]["type"] == "integer"
    assert props["refused_tool_attempts"]["type"] == "keyword"
    assert props["stated_tool_gap"]["type"] == "keyword"


def test_subagents_pins_finish_reason() -> None:
    """ADR-0150 D6 (FRE-1492): finish_reason is explicit at the top level and per round."""
    props = _props(_load("captains-subagents-index-template.json"))
    assert props["finish_reason"]["type"] == "keyword"
    assert props["rounds"]["properties"]["finish_reason"]["type"] == "keyword"


def test_subagents_pins_the_run_python_round_fields_unindexed() -> None:
    """FRE-1419: the code and the output of a helper's run_python call are stored, not indexed.

    ``index: false`` keeps a 50 KiB text out of the inverted index. An unmapped text would
    fall to the dynamic ``keyword`` mapping instead, and a later ``text`` PUT would fail.
    """
    rounds = _props(_load("captains-subagents-index-template.json"))["rounds"]["properties"]
    for field in ("code", "output"):
        assert rounds[field] == {"type": "text", "index": False}, field
    assert rounds["outcome"]["type"] == "keyword"
    assert rounds["error_code"]["type"] == "keyword"
    assert rounds["exit_code"]["type"] == "integer"
    for field in ("code_original_bytes", "output_original_bytes"):
        assert rounds[field]["type"] == "long", field
    for field in ("code_truncated", "output_truncated", "output_cut_for_helper"):
        assert rounds[field]["type"] == "boolean", field


def test_setup_script_patches_the_subagents_month_index() -> None:
    """FRE-1419: the monthly sub-agent index that exists already gets the new `rounds` fields."""
    script = SETUP_SCRIPT.read_text()
    assert re.search(
        r'apply_month_index_mapping "agent-captains-captures-subagents" \\\n\s+'
        r'"\$PROJECT_ROOT/docker/elasticsearch/captains-subagents-index-template\.json"',
        script,
    )


def test_subagents_pins_report_schema() -> None:
    """ADR-0150 D1 (FRE-1494): report_schema and the dropped-finding count are explicit.

    Additive ES fields on this template are the ADR's own named Negative
    Consequence — a reversible deploy class only when they are actually
    pinned here, not left to fall through to dynamic mapping.
    """
    props = _props(_load("captains-subagents-index-template.json"))
    assert props["report_schema"]["type"] == "keyword"
    assert props["findings_dropped_invalid_source"]["type"] == "integer"


def test_subagents_pins_skills_loaded() -> None:
    """FRE-1616 B3 / AC-6: the skills a worker loaded are a searchable keyword field.

    An additive field on this template: it is the reversible deploy class only when it is
    pinned here and not left to dynamic mapping.
    """
    props = _props(_load("captains-subagents-index-template.json"))
    assert props["skills_loaded"]["type"] == "keyword"


# --------------------------------------------------------------------------- #
# Self-improvement funnel (ADR-0105 D6, FRE-719).
# --------------------------------------------------------------------------- #


def test_reflections_source_and_ticket_outcome_are_explicit() -> None:
    """proposed_change.source and ticket_outcome are explicitly mapped keywords.

    FRE-715 added the ``source`` discriminator to ``ProposedChange`` but never
    mapped it in ES (it fell through to a dynamic keyword). FRE-719 (ADR-0105
    D6/AC-5) needs it explicit for the funnel's source facet. ``ticket_outcome``
    is the ADR-0105 D7 outcome, stamped by outcome_ingestion.py -- distinct from
    the pre-existing unrelated root-level ``outcome`` field (never populated by
    any CaptainLogEntry field; not reused to avoid a semantic collision).
    """
    props = _props(_load("captains-reflections-index-template.json"))
    assert props["proposed_change"]["properties"]["source"]["type"] == "keyword"
    assert props["ticket_outcome"]["type"] == "keyword"


def test_reflections_health_and_latency_fields_are_explicit() -> None:
    """FRE-1612: the funnel dashboard's health and latency fields have a pinned type.

    A date left to dynamic detection turns into a keyword if the first value in a new
    month is malformed, and a time-range panel then finds nothing.
    """
    props = _props(_load("captains-reflections-index-template.json"))
    assert props["had_errors"]["type"] == "boolean"
    assert props["telemetry_available"]["type"] == "boolean"
    assert props["filed_at"]["type"] == "date"
    assert props["ticket_outcome_at"]["type"] == "date"
    assert props["hours_to_outcome"]["type"] == "float"


def test_funnel_events_template_is_explicit_dynamic_false() -> None:
    """The new funnel-events family is dynamic:false with the throttle event's fields."""
    tpl = _load("captains-funnel-events-index-template.json")
    assert tpl["index_patterns"] == ["agent-captains-funnel-events-*"]
    mappings = tpl["template"]["mappings"]
    assert mappings.get("dynamic") is False
    props = mappings["properties"]
    assert props["@timestamp"]["type"] == "date"
    assert props["event_type"]["type"] == "keyword"
    assert props["current_count"]["type"] == "integer"
    assert props["threshold"]["type"] == "integer"


def test_funnel_events_template_maps_the_promotion_run_fields() -> None:
    """FRE-1612: with dynamic:false, an unmapped field is stored but cannot be queried."""
    props = _props(_load("captains-funnel-events-index-template.json"))
    for field in ("eligible", "filed", "linked", "open_pipeline_count", "cap"):
        assert props[field]["type"] == "integer", field


# --------------------------------------------------------------------------- #
# Registration parity: script <-> files, and stale-template teardown.
# --------------------------------------------------------------------------- #


def test_setup_script_registration_parity() -> None:
    """Every template file is PUT by the setup script and vice-versa."""
    script = SETUP_SCRIPT.read_text()
    on_disk = {p.name for p in ES_DIR.glob("*-index-template.json")}
    for name in on_disk:
        assert name in script, f"{name} exists on disk but is not PUT by setup script"
    # Every template path the script references must exist on disk.
    referenced = set(re.findall(r"docker/elasticsearch/([\w-]+-index-template\.json)", script))
    for name in referenced:
        assert (ES_DIR / name).exists(), f"{name} is PUT by script but missing on disk"


def test_setup_script_patches_the_funnel_events_month_index() -> None:
    """FRE-1612: a dynamic:false monthly index needs an explicit mapping PUT.

    The funnel-events template is dynamic:false and the family has no write alias, so
    `apply_live_index_mapping` skips it. Without `apply_month_index_mapping`, a
    `promotion_run` field is stored on the existing month index but cannot be searched.
    """
    script = SETUP_SCRIPT.read_text()
    assert "apply_month_index_mapping() {" in script
    assert re.search(
        r'apply_month_index_mapping "agent-captains-funnel-events" \\\n\s+'
        r'"\$PROJECT_ROOT/docker/elasticsearch/captains-funnel-events-index-template\.json"',
        script,
    )


def test_setup_script_patches_the_topology_month_index() -> None:
    """FRE-1622 (ADR-0157 D8): ``seshat_effort`` and ``primary_mode`` are searchable this month.

    The topology template is dynamic:false and the monthly family has no write alias, so
    `put_and_apply_template` does not reach the month index that already exists.
    """
    script = SETUP_SCRIPT.read_text()
    assert re.search(
        r'apply_month_index_mapping "agent-topology" \\\n\s+'
        r'"\$PROJECT_ROOT/docker/elasticsearch/topology-index-template\.json"',
        script,
    )


# --------------------------------------------------------------------------- #
# ILM + retention for the daily/monthly diagnostic families (FRE-543).
# --------------------------------------------------------------------------- #

# (policy file, policy name, template file, retention_days)
ILM_FAMILIES = [
    ("insights-ilm-policy.json", "agent-insights-policy", "insights-index-template.json", 365),
    (
        "monitors-slm-health-ilm-policy.json",
        "agent-monitors-slm-health-policy",
        "monitors-slm-health-index-template.json",
        123,
    ),
    (
        "slm-requests-ilm-policy.json",
        "slm-requests",
        "slm-requests-index-template.json",
        30,
    ),
    (
        "user-turn-ratings-ilm-policy.json",
        "user-turn-ratings-policy",
        "user-turn-ratings-index-template.json",
        365,
    ),
    (
        "caddy-access-ilm-policy.json",
        "caddy-access-policy",
        "caddy-access-index-template.json",
        123,
    ),
    (
        "hermes-telemetry-ilm-policy.json",
        "hermes-telemetry-policy",
        "hermes-telemetry-index-template.json",
        123,
    ),
]


@pytest.mark.parametrize("policy_file, policy_name, template_file, retention_days", ILM_FAMILIES)
def test_ilm_policy_is_minage_delete_not_rollover(
    policy_file: str, policy_name: str, template_file: str, retention_days: int
) -> None:
    """Each family's ILM policy deletes by min_age (no rollover) at its retention window."""
    policy = _load(policy_file)["policy"]
    phases = policy["phases"]

    # Delete phase exists, deletes, and its min_age matches the documented retention.
    delete = phases["delete"]
    assert "delete" in delete["actions"], f"{policy_file}: delete phase must delete"
    assert delete["min_age"] == f"{retention_days}d", (
        f"{policy_file}: delete min_age must be {retention_days}d"
    )

    # No rollover anywhere — these are date-partitioned indices with no write-alias.
    for phase_name, phase in phases.items():
        assert "rollover" not in phase.get("actions", {}), (
            f"{policy_file}: {phase_name} must not use rollover (no write-alias)"
        )

    # Retention is recorded in _meta so the window is self-documenting (acceptance crit).
    assert policy["_meta"]["retention_days"] == retention_days, (
        f"{policy_file}: _meta.retention_days must record {retention_days}"
    )


@pytest.mark.parametrize("policy_file, policy_name, template_file, retention_days", ILM_FAMILIES)
def test_ilm_template_references_policy(
    policy_file: str, policy_name: str, template_file: str, retention_days: int
) -> None:
    """The family template binds new indices to its ILM policy."""
    settings = _load(template_file)["template"]["settings"]
    assert settings.get("index.lifecycle.name") == policy_name, (
        f"{template_file} must set index.lifecycle.name={policy_name}"
    )


@pytest.mark.parametrize("policy_file, policy_name, template_file, retention_days", ILM_FAMILIES)
def test_ilm_policy_registered_in_setup_script(
    policy_file: str, policy_name: str, template_file: str, retention_days: int
) -> None:
    """setup-elasticsearch.sh PUTs each policy and points at its file."""
    script = SETUP_SCRIPT.read_text()
    assert f"/_ilm/policy/{policy_name}" in script, f"{policy_name} not PUT by setup script"
    assert f"docker/elasticsearch/{policy_file}" in script, (
        f"{policy_file} path not referenced by setup script"
    )


# Owner rule 2026-10-03: a monthly index keeps the current month plus 3 full
# months. ILM ages an index from its creation on the 1st, so the delete age must
# cover the longest 4-month run (July to October): 123 days. A 30d delete on a
# monthly index removed all of agent-logs-2026-09 on 2026-10-01.
MONTHLY_MIN_RETENTION_DAYS = 123

# Policies for families that are NOT monthly. Every other policy file must meet
# the monthly floor, so a new family meets it by default.
NON_MONTHLY_POLICY_FILES = {
    "slm-requests-ilm-policy.json",  # daily slm-requests-YYYY-MM-DD (FRE-1106)
}


@pytest.mark.parametrize(
    "policy_file",
    sorted(
        p.name for p in ES_DIR.glob("*ilm-policy.json") if p.name not in NON_MONTHLY_POLICY_FILES
    ),
)
def test_monthly_policy_keeps_current_month_plus_three(policy_file: str) -> None:
    """A monthly family's delete age keeps the current month plus 3 full months."""
    policy = _load(policy_file)["policy"]
    min_age = policy["phases"]["delete"]["min_age"]
    assert min_age.endswith("d"), f"{policy_file}: delete min_age must be in days"
    assert int(min_age[:-1]) >= MONTHLY_MIN_RETENTION_DAYS, (
        f"{policy_file}: delete min_age {min_age} is below "
        f"{MONTHLY_MIN_RETENTION_DAYS}d (current month plus 3 full months)"
    )
    assert policy["_meta"]["retention_days"] == int(min_age[:-1]), (
        f"{policy_file}: _meta.retention_days must match the delete min_age"
    )


# --------------------------------------------------------------------------- #
# hermes-telemetry-* (FRE-1854): strict mapping, a raw wildcard sub-field, one pattern.
# --------------------------------------------------------------------------- #

_HERMES_KEYWORDS = (
    "kind",
    "level",
    "logger",
    "session",
    "turn",
    "platform",
    "model",
    "provider",
    "finish_reason",
    "aux_task",
)
_HERMES_INTEGERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "api_call_count",
)


def test_hermes_template_is_strict_and_matches_only_its_own_pattern() -> None:
    """A field that the filter did not plan makes Elasticsearch reject the event (second net)."""
    tpl = _load("hermes-telemetry-index-template.json")
    assert tpl["index_patterns"] == ["hermes-telemetry-*"]
    assert tpl["template"]["mappings"]["dynamic"] == "strict"
    assert tpl["template"]["settings"]["index.lifecycle.name"] == "hermes-telemetry-policy"


def test_hermes_template_maps_every_planned_field() -> None:
    """Keyword, integer, long and float fields of the shipper's output are all pinned."""
    hermes = _load("hermes-telemetry-index-template.json")["template"]["mappings"]["properties"][
        "hermes"
    ]["properties"]
    for name in _HERMES_KEYWORDS:
        assert hermes[name] == {"type": "keyword"}, name
    for name in _HERMES_INTEGERS:
        assert hermes[name] == {"type": "integer"}, name
    assert hermes["ts_ms"] == {"type": "long"}
    assert hermes["api_duration"] == {"type": "float"}


def test_hermes_message_is_text_with_a_wildcard_raw_sub_field() -> None:
    """The post-deploy leak scan runs a Lucene regexp on `hermes.message.raw` (a text field splits)."""
    message = _load("hermes-telemetry-index-template.json")["template"]["mappings"]["properties"][
        "hermes"
    ]["properties"]["message"]
    assert message["type"] == "text"
    assert message["fields"]["raw"] == {"type": "wildcard"}


def test_hermes_template_pins_the_names_that_the_shipper_and_the_dashboard_use() -> None:
    """Every field of the shipper's output and of the Grafana datasource exists in the mapping."""
    import yaml

    mapped = set(
        _load("hermes-telemetry-index-template.json")["template"]["mappings"]["properties"][
            "hermes"
        ]["properties"]
    )
    datasources = yaml.safe_load(
        (
            REPO_ROOT / "config" / "grafana" / "provisioning" / "datasources" / "datasources.yaml"
        ).read_text()
    )["datasources"]
    source = next(d for d in datasources if d["uid"] == "es-hermes-telemetry")
    assert source["jsonData"]["index"] == "hermes-telemetry-*"
    for key in ("logMessageField", "logLevelField"):
        assert source["jsonData"][key].removeprefix("hermes.") in mapped, key


def test_retired_captains_template_is_torn_down() -> None:
    """The retired straddling template is DELETEd, never PUT."""
    script = SETUP_SCRIPT.read_text()
    # The retired remote template must be DELETEd (else equal-priority overlap
    # with the split captures/reflections templates breaks the PUT).
    assert re.search(
        r"delete_resource.*?/_index_template/agent-captains-template", script, re.DOTALL
    ), "setup script must delete_resource the retired agent-captains-template"
    # And it must no longer PUT the old single straddling template body file.
    assert "captains-index-template.json" not in script
    # The retired path may appear only on a DELETE line, never a PUT.
    for line in script.splitlines():
        if "/_index_template/agent-captains-template" in line and "X PUT" in line:
            pytest.fail(f"retired template is still PUT: {line.strip()}")


# --------------------------------------------------------------------------- #
# FRE-558 — live-index mapping apply (idempotent post-template patch).
# --------------------------------------------------------------------------- #


def test_apply_live_index_mapping_function_exists() -> None:
    """setup-elasticsearch.sh declares an apply_live_index_mapping bash function."""
    assert "apply_live_index_mapping" in SETUP_SCRIPT.read_text()


def test_field_caps_validation_present() -> None:
    """setup-elasticsearch.sh validates applied mappings via _field_caps."""
    assert "_field_caps" in SETUP_SCRIPT.read_text()


def test_all_template_puts_paired_with_live_mapping() -> None:
    """Every index template PUT is wrapped so the live write index is also patched.

    All 12 template registrations must go through put_and_apply_template (which
    calls apply_live_index_mapping) rather than bare put_resource, so no family
    is silently left with a stale live-index mapping after a re-deploy.
    """
    script = SETUP_SCRIPT.read_text()
    for line in script.splitlines():
        if 'put_resource "Index template:' in line:
            pytest.fail(
                f"Template PUT not wrapped for live-index patch: {line.strip()}\n"
                "Use put_and_apply_template instead of put_resource for index templates."
            )


def test_live_mapping_skips_gracefully_on_404() -> None:
    """apply_live_index_mapping returns 0 (skip) when the alias has no write index yet.

    Families that use date-partitioned indices (no ILM write alias) must not cause
    the script to fail — they simply have no live write index to patch.
    """
    script = SETUP_SCRIPT.read_text()
    lines = script.splitlines()
    # At least one "404" check must lead to return 0 (skip) in nearby context.
    found_skip = False
    for i, line in enumerate(lines):
        if '"404"' in line or "'404'" in line:
            context = "\n".join(lines[max(0, i - 2) : min(len(lines), i + 5)])
            if "return 0" in context:
                found_skip = True
                break
    assert found_skip, (
        'Script must have at least one path where http_status=="404" leads to return 0 '
        "(skip). apply_live_index_mapping must skip cleanly when the alias is absent."
    )


# --------------------------------------------------------------------------- #
# FRE-1109 — three mutually-incompatible fields pinned as keyword.
# --------------------------------------------------------------------------- #


def test_logs_three_colliding_fields_are_explicit_keyword() -> None:
    """FRE-1109: status/priority/resolved are explicitly keyword (not dynamic).

    These three fields can arrive as either numeric or string from different producers:
    - status: HTTP code (numeric) vs. health word "up"/"success" (string)
    - priority: numeric level (long) vs. label "high"/"low" (keyword)
    - resolved: boolean (some producers) vs. "true"/"false" string (others)

    Without explicit mapping, the first document to arrive determines the type for the
    whole monthly index. Under monthly indices, a wrong guess persists for up to 31 days.
    The three fields must be pinned as keyword (accepts all values both producers emit)
    so type never depends on arrival order.
    """
    props = _props(_load("index-template.json"))
    for field in ("status", "priority", "resolved"):
        assert field in props, f"{field} must be explicitly defined in properties"
        assert props[field].get("type") == "keyword", (
            f"{field} must be keyword to accept both numeric and string values"
        )


def test_setup_script_continues_after_a_failed_month_index_patch() -> None:
    """FRE-1419: the function counts its own failure and returns 1; a bare call stops the script.

    Under ``set -e`` a bare ``apply_month_index_mapping`` call that fails skips every later
    template. Each call must carry ``|| true``; the function has counted the failure already.
    """
    script = SETUP_SCRIPT.read_text()
    calls = re.findall(r'^apply_month_index_mapping "[^"]+" \\\n\s+"[^"]+"(.*)$', script, re.M)
    assert len(calls) >= 3
    for tail in calls:
        assert tail.strip() == "|| true"


def test_captures_pins_the_turn_place_without_coordinates() -> None:
    """FRE-1884: the place of the turn is mapped, and the coordinates are not in the index.

    The types equal what dynamic mapping gives the current monthly index (checked against a
    live Elasticsearch), so one month does not disagree with the next.
    """
    place = _props(_load("captains-captures-index-template.json"))["turn_place"]["properties"]

    assert set(place) == {"place_status", "town", "country", "timezone", "local_time"}
    for name in ("place_status", "town", "country", "timezone"):
        assert place[name]["type"] == "keyword", name
    assert place["local_time"]["type"] == "date"
    assert place["local_time"]["ignore_malformed"] is True
