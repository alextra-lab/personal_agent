# Specifications

Technical specifications for agent components and features.

## Active Specs

- `COGNITIVE_ARCHITECTURE_REDESIGN_v2.md` — Canonical architecture (Slices 1–3 complete)
- `CONTEXT_INTELLIGENCE_SPEC.md` — Context management evolution (Phases 1-4 implemented, EVAL-10 pending)
- `SELF_IMPROVEMENT_FEEDBACK_LOOP_SPEC.md` — Linear feedback channel (ADR-0040; Phases 1–2 implemented, Phase 3 meta-learning pending)
- `CAPTAINS_LOG_ES_BACKFILL_SPEC.md` — Backlog item
- `DEV_BROKER_MEMORY_2026-12.md` — Measured memory of the job broker and options to lower it (FRE-1980; design only)

## Phase 4 Design Specs (Proposed — Implementation Pending)

- `RECALL_CLASSIFIER_L2_DESIGN.md` — Embedding-based implicit reference detection

## Implemented

- `PROACTIVE_MEMORY_DESIGN.md` — Proactive memory MVP (`suggest_relevant()`, ADR-0039); EVAL harness comparison table pending
- `SELF_TELEMETRY_TOOL_SPEC.md` — Agent self-inspection (implemented)
- `SEARXNG_WEB_SEARCH_TOOL_SPEC.md` — Web search tool via SearXNG (superseded: FRE-1763 removed SearXNG; `web_search` calls Exa and Brave directly)
- `CONVERSATION_CONTINUITY_SPEC.md` — Multi-turn context with LLM summarization (ADR-0038)
- `AGENT_HEALTH_TOOL_SPEC.md` — Health query types for self-telemetry (FRE-108/109/110)
- `SYSTEM_HEALTH_MONITORING_SPEC.md` — ADR-0012/0013 monitoring (Phase 2.3)
- `CLI_SERVICE_CLIENT_SPEC.md` — HTTP CLI client
