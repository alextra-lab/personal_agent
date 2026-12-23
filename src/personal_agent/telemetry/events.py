"""Semantic event constants for structured logging.

All log events should use these constants rather than magic strings to ensure
consistency and enable reliable querying and analysis.
"""

# Task outcomes (for self-telemetry health/error tracking)
TASK_OUTCOME_COMPLETED = "completed"
TASK_OUTCOME_FAILED = "failed"
TASK_OUTCOME_TIMEOUT = "timeout"

# Health status constants (for self-telemetry health queries)
HEALTH_STATUS_HEALTHY = "healthy"
HEALTH_STATUS_DEGRADED = "degraded"
HEALTH_STATUS_UNHEALTHY = "unhealthy"

# Error trend constants
ERROR_TREND_INCREASING = "increasing"
ERROR_TREND_STABLE = "stable"
ERROR_TREND_DECREASING = "decreasing"

# Orchestrator events
REQUEST_RECEIVED = "request_received"
REPLY_READY = "reply_ready"
TASK_STARTED = "task_started"
TASK_COMPLETED = "task_completed"
TASK_FAILED = "task_failed"
STEP_EXECUTED = "step_executed"
STATE_TRANSITION = "state_transition"
ORCHESTRATOR_FATAL_ERROR = "orchestrator_fatal_error"
UNKNOWN_STATE = "unknown_state"

# LLM Client events
MODEL_CALL_STARTED = "model_call_started"
MODEL_CALL_COMPLETED = "model_call_completed"
MODEL_CALL_ERROR = "model_call_error"
# FRE-1602: a local call's stream broke on a transport reset and the same request is sent once
# more. Not an error: the call can still complete. The terminal failure stays MODEL_CALL_ERROR.
MODEL_CALL_RETRIED = "model_call_retried"
HISTORY_SANITISED = "history_sanitised"

# FRE-1120 (ADR-0148): a turn's memory recall failed, as opposed to finding nothing. One event
# per turn, carrying the cause the turn's evidence record holds. A real empty recall emits none.
MEMORY_RECALL_FAILED = "memory_recall_failed"

# FRE-1972: a local call went to a provider that names one inference server, and the response
# reported the build of the other. One event per such call, from the canonical model-call emit.
# Carries the configured server, the server that the report names and the report, never a prompt.
INFERENCE_SERVER_MISMATCH = "inference_server_mismatch"

# FRE-1527: a primary-turn call was rejected for exceeding the model's context
# window and was retried once on a trimmed message list.
PRIMARY_CONTEXT_WINDOW_TRIMMED = "primary_context_window_trimmed"

# FRE-1562: a local primary generation stopped on its catalog ``max_tokens`` bound
# (``finish_reason == "length"``) and the turn ended with an honest reply. One event per stop.
PRIMARY_GENERATION_HIT_BOUND = "primary_generation_hit_bound"

# FRE-1676: a local primary generation stopped on its bound inside a tool call. Carries the tool
# name and the sizes of the cut argument and the reasoning, never their text. One event per cut call.
PRIMARY_TOOL_CALL_CUT_AT_BOUND = "primary_tool_call_cut_at_bound"

# FRE-1697: a cloud primary call stopped on its output cap (``finish_reason == "length"``) with no
# usable result. ``cause`` is ``reasoning_only`` (no answer text, no tool call) or ``tool_call_cut``.
# Carries sizes and the deployment, never the reasoning or argument text. One event per stop.
PRIMARY_OUTPUT_CAP_REACHED = "primary_output_cap_reached"

# FRE-1801: a model reply held only ``<tool_call>`` markup that no parser could read, so it was
# neither a tool call nor an answer. One event per such reply, from the primary loop and from the
# helper loop. Carries the deployment, the provider, the attempt and the length, never the text.
BROKEN_TOOL_CALL_REPLY = "broken_tool_call_reply"

# ADR-0074 / FRE-376 Phase 3: orchestrator step-planning boundary.
# Distinct from MODEL_CALL_* (which the model clients emit with the full
# canonical shape). Before Phase 3, the orchestrator also emitted
# MODEL_CALL_STARTED with a thinner (model_role, channel) shape — same event
# name, two different payloads, ambiguous Kibana queries. The split makes
# model_call_* exclusively client-side and step_planning_* exclusively
# orchestrator-side.
STEP_PLANNING_STARTED = "step_planning_started"
STEP_PLANNING_COMPLETED = "step_planning_completed"


# Orchestrator step events (distinct from LLM client events above)
# FRE-352: step-level emit uses llm_step_completed to avoid conflating with
# the richer client-level model_call_completed payload in ES consumers.
LLM_STEP_COMPLETED = "llm_step_completed"

# Tool execution events
TOOL_CALL_STARTED = "tool_call_started"
TOOL_CALL_COMPLETED = "tool_call_completed"
TOOL_CALL_FAILED = "tool_call_failed"
TOOL_EXECUTED = "tool_executed"
TOOL_SCHEMA_VALIDATION_FAILED = "tool_schema_validation_failed"

# Brainstem events
MODE_TRANSITION = "mode_transition"
SENSOR_POLL = "sensor_poll"
SYSTEM_METRICS_SNAPSHOT = "system_metrics_snapshot"

# Safety and governance events
POLICY_VIOLATION = "policy_violation"
APPROVAL_REQUIRED = "approval_required"
APPROVAL_GRANTED = "approval_granted"
APPROVAL_DENIED = "approval_denied"

# FRE-1473: a sub-agent's tool argument exceeded its principal-specific ceiling
# and was reduced rather than refused. Fires only when a clamp actually applies.
SUB_AGENT_TOOL_PARAM_CLAMPED = "sub_agent_tool_param_clamped"

# Session events
SESSION_CREATED = "session_created"
SESSION_CLOSED = "session_closed"

# Captain's Log events (Day 24-25)
CAPTAINS_LOG_ENTRY_CREATED = "captains_log_entry_created"
CAPTAINS_LOG_ENTRY_COMMITTED = "captains_log_entry_committed"

# Captain's Log ES backfill (FRE-30)
CAPTAINS_LOG_BACKFILL_STARTED = "captains_log_backfill_started"
CAPTAINS_LOG_BACKFILL_COMPLETED = "captains_log_backfill_completed"
CAPTAINS_LOG_BACKFILL_FILE_FAILED = "captains_log_backfill_file_failed"
CAPTAINS_LOG_BACKFILL_CHECKPOINT_UPDATED = "captains_log_backfill_checkpoint_updated"

# MCP Gateway events
MCP_GATEWAY_STARTED = "mcp_gateway_started"
MCP_GATEWAY_STOPPED = "mcp_gateway_stopped"
MCP_GATEWAY_INIT_FAILED = "mcp_gateway_init_failed"
MCP_TOOL_DISCOVERED = "mcp_tool_discovered"
MCP_TOOL_GOVERNANCE_ADDED = "mcp_tool_governance_added"

# Data lifecycle events (Phase 2.3)
LIFECYCLE_DISK_CHECK = "lifecycle_disk_check"
LIFECYCLE_ARCHIVE = "lifecycle_archive"
LIFECYCLE_PURGE = "lifecycle_purge"
LIFECYCLE_REPORT = "lifecycle_report"
LIFECYCLE_DISK_ALERT = "lifecycle_disk_alert"
