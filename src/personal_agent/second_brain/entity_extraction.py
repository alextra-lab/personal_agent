"""Entity extraction pipeline using local SLM or Claude (Phase 2.2).

This module provides structured entity and relationship extraction from
conversation text using local reasoning models (Qwen 8B, LFM 1.2B) or Claude 4.5.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import orjson

from personal_agent.captains_log.turn_evidence import mark_truncated
from personal_agent.config import load_model_config, resolve_role_model_key, settings
from personal_agent.config.model_loader import with_requested_mode
from personal_agent.cost_gate import BudgetDenied
from personal_agent.llm_client import (
    InferenceSlotTimeout,
    LLMConnectionError,
    LLMServerError,
    LLMTimeout,
    ModelRole,
)
from personal_agent.llm_client.concurrency import InferencePriority
from personal_agent.llm_client.models import Placement
from personal_agent.llm_client.role_failure_alerts import describe_failure
from personal_agent.llm_client.types import LLMModelNotServed
from personal_agent.memory.weight import AssertedBy
from personal_agent.telemetry import get_logger
from personal_agent.telemetry.spans import close_root_span, open_root_span
from personal_agent.telemetry.trace import SystemTraceContext, read_or_mint_trace_id

if TYPE_CHECKING:
    from opentelemetry.trace import Tracer

log = get_logger(__name__)


class ExtractionUnavailable(Exception):
    """The local model server did not take the extraction call (FRE-2030).

    Raised only for a deployment with local placement, for an error that is not a fault of the
    capture: the server is off or asleep (``LLMConnectionError``), it does not hold the model or
    answers 5xx (``LLMServerError``, ``LLMModelNotServed``), or no inference slot was free
    (``InferenceSlotTimeout``). The consolidator stops the pass and leaves the capture open. The
    attempt does not count towards ``consolidator_max_extraction_attempts``, because an owner's
    Mac that sleeps all night must not turn every open capture into a stub Turn that has lost its
    facts. A cloud deployment keeps the old behaviour: the fallback result, and a counted attempt.
    """


#: HTTP statuses of a tunnel or router with no origin behind it (bad gateway, service unavailable,
#: gateway timeout, the 520 to 529 family of the tunnel edge, and 530: the edge answers 530, with
#: error 1033 in the body, when the tunnel has no connector, that is when the Mac is off; FRE-2041).
#: A plain 500 is not among them: a request that crashes the server is a fault of the capture, and
#: it must reach the counted fallback.
_NO_ORIGIN_STATUSES = frozenset({502, 503, 504, *range(520, 531)})


def _is_server_unavailable(exc: Exception) -> bool:
    """Return whether ``exc`` means "the local server did not take the call".

    A refused connection, a model that the server does not hold, a wait for a slot that ran out,
    and a 5xx answer of the kind that a tunnel without an origin gives. Any other server error
    (a plain 500) and a generation timeout are not: they can follow from this capture.
    """
    if isinstance(exc, (LLMConnectionError, LLMModelNotServed, InferenceSlotTimeout)):
        return True
    if isinstance(exc, LLMServerError):
        _, status = describe_failure(exc)
        return status in _NO_ORIGIN_STATUSES
    return False


@dataclass(frozen=True)
class ExtractionModelOverride:
    """Eval-only per-call model/reasoning override for the FRE-766 benchmark.

    When passed to :func:`extract_entities_and_relationships`, the cloud path builds a
    client for *this* model (with ``budget_role="entity_extraction"`` so cost
    reservations stay in the intended lane) instead of resolving
    ``entity_extraction_role`` from global config. This lets the model×reasoning
    benchmark drive the real extractor across many cells **concurrently** without any
    global-config mutation (each worker carries its own override — no shared state).
    Not used in production (default ``None`` leaves the config path untouched).

    Attributes:
        model_id: Provider model id (e.g. ``"gpt-5.4"``).
        provider: Cloud provider (``"openai"`` / ``"anthropic"``).
        reasoning_effort: Discrete effort hint (low/medium/high/xhigh) or None
            (None = provider default; Claude uses adaptive thinking, so leave None).
        temperature: Sampling temperature or None (None = provider default).
        max_tokens: Max output tokens for the call.
    """

    model_id: str
    provider: str
    reasoning_effort: str | None = None
    temperature: float | None = None
    max_tokens: int = 8192


_EXTRACTION_SYSTEM_PROMPT = """\
You are a knowledge graph extraction expert building a personal memory system.
Reason carefully about (a) which entities and relationships have lasting knowledge value,
(b) the OUTPUT KIND of each entity (knowledge / ephemeral / finding) and, for knowledge
items, the KNOWLEDGE CLASS (World / Personal), and (c) the user's explicit STANCES and
personal situational CLAIMS — which you must emit as structured items, never flatten into
an entity's description.
Your final output must be valid JSON only — no markdown fences, no explanation text."""

_EXTRACTION_PROMPT_TEMPLATE = """\
Analyze this conversation and extract knowledge graph elements.

ENTITY TYPES — use EXACTLY one of these values, no others (ADR-0109 V2, 10-type):
  Person              — a real, named individual human. Not "User"/"Assistant", generic
                        roles, teams, orgs.
  Organization        — a named company, institution, agency, department, team, or
                        standards body. Not software products or locations.
  Location            — a named geographic or physical place. Not organizations named
                        after places, namespaces, repos.
  TechnicalArtifact   — a concrete, named engineered/built thing you install, run, call,
                        deploy, configure, process, or physically use — software or
                        hardware, and the data assets a system runs on (datasets,
                        benchmarks, gold files, prompts). Not a human-authored work you
                        read to understand (-> KnowledgeArtifact); not an abstract
                        method/idea (-> MethodOrConcept).
                        e.g. Python, Neo4j, FastAPI, a GPU, an oscilloscope.
  KnowledgeArtifact   — a concrete, named human-authored work whose purpose is to convey
                        understanding to a reader — a document, ADR, report, paper,
                        article, chapter, specification, or plan. Not a thing you
                        run/deploy/process (-> TechnicalArtifact); not the facts
                        extracted from it into the KG; not a broad field
                        (-> DomainOrTopic). e.g. an ADR, a research paper, a drafted
                        book chapter, an incident post-mortem report.
  MethodOrConcept     — a specific human-invented abstract idea, method, technique,
                        algorithm, data structure, pattern, or principle. Not a built
                        artifact; not a broad field; not a natural phenomenon.
                        e.g. GraphRAG, trie, Nash equilibrium, retrieval-augmented
                        generation.
  DomainOrTopic       — a broad field, domain, discipline, or subject area as a whole.
                        Not a specific technique within it (-> MethodOrConcept).
                        e.g. behavioral economics, cosmology, cybersecurity, game theory.
  Phenomenon          — a naturally-occurring physical/natural phenomenon, process,
                        effect, force, limit, or observable that exists independently of
                        human design. Not a human-invented method (-> MethodOrConcept);
                        not the quantity used to measure it (-> QuantityMeasure).
                        e.g. cosmic microwave background, gravity, photosynthesis, the
                        greenhouse effect, the diffraction limit.
  QuantityMeasure     — a named physical quantity, property, dimension, or unit of
                        measure — an axis along which things are measured. Not the
                        naturally-occurring phenomenon/effect/limit that exhibits it
                        (-> Phenomenon); not a human-invented method to compute it
                        (-> MethodOrConcept); not a specific measured value.
                        e.g. wavelength, mass, temperature, frequency, luminosity.
  Event               — a specific named occurrence, milestone, incident, release, or
                        time-bound activity. e.g. the Big Bang, ICLR 2024, a production
                        outage.

RELATIONSHIP TYPES — use EXACTLY one of these UPPER_SNAKE_CASE values, no others:
  PART_OF       — entity is a component or subset of another
  USES          — entity uses or depends on another
  RELATED_TO    — general semantic relationship
  SIMILAR_TO    — entities are comparable or equivalent
  CREATED_BY    — entity was created or authored by another
  LOCATED_IN    — entity is geographically within another

OUTPUT KIND — every entity MUST carry an "output_kind", EXACTLY one of these three
  (ADR-0115 — the routing axis, orthogonal to "class" below):
  knowledge  — durable user/world knowledge that belongs in the user's memory. This is the
               default for real subject-matter content, whether about the world or the user.
  finding    — the agent's OWN machinery discussed as a subject: infrastructure, tooling,
               telemetry, operations. Examples: a database discussed as infra ("Postgres is
               healthy"), healthchecks, log/telemetry review (sensor_poll,
               cost_gate_reaper_swept, DEBUG counts), harness internals (executor.py,
               ToolLoopGate, the consolidation job), connectivity pings. Judge by the SUBJECT
               of the turn, not the word alone: "our graph store is up" → Postgres is
               finding; "graph databases store nodes and edges" → Postgres is knowledge.
  ephemeral  — a single item that is transient noise with no lasting value even as a system
               observation. (A whole turn with no real content at all is handled by rule 8
               below — return empty entities/relationships arrays for those; use this value
               only for one item that is noise within an otherwise substantive turn.)

KNOWLEDGE CLASS — for "knowledge" items ONLY, every such entity MUST also carry a "class",
  EXACTLY one of these two (omit or ignore for finding/ephemeral items):
  World     — reusable, impersonal know-how: facts, concepts, products, techniques, and
              named people/orgs/places discussed as general knowledge. This is the default
              for real subject-matter content.
  Personal  — a named thing belonging to the USER'S OWN life: their doctor, employer, city of
              residence, their own project. (A first-person SITUATIONAL FACT such as
              "my lease ends in March" is NOT an entity — put it under "claims", below.)
  (There is NO "Stance" or "System" entity class. A stance is a RELATION — emit it under
  "stances", below. System-ness is expressed via output_kind=finding/ephemeral, above, never
  as a class value.)

STANCES — the user's explicit first-person affect toward, or mastery of, a World concept
  ("I love X", "I prefer X over Y", "I'm learning X", "I've basically mastered X").
  A stance is NOT an entity and must NEVER be written into an entity's description.
  Each stance object:
    subject — always the literal string "owner"
    target  — the World concept it is about (this concept should ALSO appear in "entities")
    affect  — a SHORT phrase for the sentiment/preference ("loves it", "prefers over CR-V",
              "wants to learn"); use "" if the stance is purely a mastery/skill level
    mastery — a number 0.0-1.0 if a skill/learning level is stated or clearly implied,
              otherwise null (a pure preference like "I love it" has mastery = null)
    description — one sentence of context

CLAIMS — first-person SITUATIONAL FACTS about the user's own life/relationships/events that
  are assertions, not named entities ("my lease ends in March", "I saw the cardiologist
  today", "I'm actively shopping for a car"). These have no entity slot and are silently
  DROPPED today — you MUST emit them here instead.
  Each claim object:
    subject — always the literal string "owner"
    content — the fact as ONE self-contained declarative sentence
    facet   — a SHORT stable slot key naming WHAT the fact is about, as lower_snake_case
              (e.g. "lease_end_date", "employer", "current_city", "car_shopping_status").
              Two claims about the SAME underlying thing must share the SAME facet so a
              later value replaces the earlier one. Use "" if you cannot name a clear slot.
    update_kind — one of "new" | "correction" | "evolution":
              "correction" when the user is FIXING an earlier mistake ("actually…", "I was
              wrong", "not X, it's Y"); "evolution" when the fact CHANGED ("now…", "as of…",
              "we moved to…", "extended to…"); "new" otherwise (the default).
    stated_by — who stated the fact in THIS conversation: "user" when the User's message states
              it; "assistant" when only the Assistant's text states it — an assumption, a
              guess, an inference, a suggestion, or something the Assistant looked up
              ("since you're in Paris I'll assume a French branch" is the ASSISTANT's
              assumption, not a fact the user told you). When both speakers state it, "user".
              When the User accepts or confirms what the Assistant proposed ("yes, go with the
              Lyon office", "correct"), the User now states it: "user".
    description — optional one sentence of context

Do NOT put any provenance, timestamp, id, or record-date on stances or claims — the system
adds those, not you.

EXTRACTION RULES (follow strictly):
1. NEVER extract the protocol role labels "User" / "Assistant" / "System" / "Reasoning" as Person
   entities — these are chat-template role slots, not people.
   This does NOT preclude extracting the human operator (the person who speaks through the User
   slot) when they are named. If a turn contains "my name is Alex" or similar self-reference,
   extract Alex as a normal Person entity.
2. NEVER extract generic message artifacts: "Test message", "Another message", "Original message",
   "Quick test", "Test query", or any placeholder/test text
3. NEVER extract internal tool binding names that start with "mcp_" (e.g. mcp_perplexity_ask,
   mcp_docker, mcp_search, mcp_fetch_content) — extract the underlying service instead
   (e.g. "Perplexity" not "mcp_perplexity_ask", "Docker" not "mcp_docker")
   NEVER extract the native tool name "search_memory" as an entity — it is an internal
   capability, not user-discussed content (ADR-0026).
4. NEVER extract ephemeral data values as entities: temperatures ("7°C", "53°F"), dates used
   only as context ("March 6, 2026"), sky conditions ("Partly sunny"), generic time references
5. ONLY extract entities with knowledge recall value: would knowing this be useful in a future conversation?
6. Normalize entity names to canonical form with consistent diacritics and casing:
   - "Python" not "python", "Neo4j" not "neo4j", "LM Studio" not "lm studio"
   - "Météo France" not "Meteo France" or "Météo-France" (use the official accented form, no hyphen)
   - "Forcalquier" not "Forcqlquier" (correct spelling, not typos)
7. Deduplicate: if two names clearly refer to the same entity, use one canonical name only
8. If the exchange is an empty/placeholder/test artifact with no real content (e.g. "test
   message", a bare ping with no substance), return empty entities and relationships arrays.
   BUT a real operational turn the user actually engaged in — a healthcheck they ran, a
   telemetry/log review, a harness explainer — is NOT empty: emit its subjects as entities
   with output_kind=finding (see rule 11), do not drop them.
9. Write summaries as one concrete sentence about what was accomplished or learned
10. Describe the ENTITY, never the conversation. A description must be a standalone statement
    of what the thing IS — true whether or not this exchange ever happened, and useful to someone
    who never saw it. Write "A French baked dessert of cherries in a custard-like batter", not
    "A French dessert discussed as a cherry dish". Never write that something "was discussed",
    "was mentioned", "was reportedly" anything, and NEVER refer to the retrieval situation you
    are running in (e.g. "in the memory search context") — that is machinery leaking into the
    user's knowledge. If the exchange gave you no durable fact about the entity beyond its name,
    write a short definition from what the name denotes; do not describe the occasion instead.
11. Assign every entity an "output_kind" (knowledge | finding | ephemeral) and, for knowledge
    items, a "class" (World | Personal) per the definitions above. When the turn's SUBJECT is
    the agent's own infra/tooling/telemetry/healthcheck, the entity is output_kind=finding
    even if it names a general technology.
12. NEVER flatten a user stance into an entity description (no "a car the user loves",
    "central to the user's preference"). Emit it as a structured object in "stances".
13. NEVER drop a first-person situational fact. If it is an assertion about the user's life
    rather than a named entity, emit it in "claims".
14. Set each entity's "description_update_kind" from THIS TURN's intent (you are NOT comparing to
    any stored description — you cannot see one; judge only the conversation in front of you):
      "correction" — the turn EXPLICITLY corrects/contradicts an earlier statement about this
                     entity ("actually X is Y, not Z"; "I was wrong, it's …").
      "enrichment" — the turn SUBSTANTIVELY defines or explains the entity (a real definition or
                     characterization), not just a passing mention.
      "new"        — the default: a passing mention with no correction or defining intent.
    Emit "new" whenever unsure. This signal is about the entity's DESCRIPTION only — never a
    stance or a claim.
15. Set each claim's "stated_by" from the conversation text, never from what you think is true.
    A claim whose only source is the Assistant's text, with no User confirmation, gets "assistant".

GOOD EXAMPLES:
  ✓ {{"name": "Paris", "type": "Location", "output_kind": "knowledge", "class": "World", "description": "Capital of France, subject of weather inquiry"}}
  ✓ {{"name": "Qwen3.5", "type": "TechnicalArtifact", "output_kind": "knowledge", "class": "World", "description": "Local reasoning LLM used for entity extraction"}}
  ✓ {{"name": "Postgres", "type": "TechnicalArtifact", "output_kind": "finding", "description": "The agent's own database, referenced in a healthcheck"}}  ← System-natured: finding, not a class value
  ✓ {{"name": "GraphRAG", "type": "MethodOrConcept", "output_kind": "knowledge", "class": "World", "description": "Technique combining knowledge graphs with RAG retrieval"}}
  ✓ {{"name": "Neo4j", "type": "TechnicalArtifact", "output_kind": "knowledge", "class": "World", "description": "A graph database management system storing data as nodes and typed relationships", "description_update_kind": "enrichment"}}  ← the turn substantively defines it
  ✓ stance: {{"subject": "owner", "target": "Toyota RAV4 Hybrid", "affect": "loves the hybrid powertrain", "mastery": null, "description": "User strongly prefers the RAV4 Hybrid's drivetrain"}}
  ✓ claim:  {{"subject": "owner", "content": "The user's current car lease ends in March.", "stated_by": "user", "description": "Situational constraint driving purchase timing"}}

BAD EXAMPLES (never produce these):
  ✗ {{"name": "User", "type": "Person", ...}}
  ✗ {{"name": "Assistant", "type": "Person", ...}}
  ✗ {{"name": "mcp_perplexity_ask", "type": "TechnicalArtifact", ...}}  ← use "Perplexity" instead
  ✗ {{"name": "mcp_docker", "type": "TechnicalArtifact", ...}}           ← use "Docker" instead
  ✗ {{"name": "search_memory", "type": "TechnicalArtifact", ...}}        ← internal tool, not an entity
  ✗ {{"name": "Postgres", "type": "TechnicalArtifact", "class": "System", ...}}  ← System is not a class value; use output_kind=finding instead
  ✗ {{"name": "7°C", "type": "QuantityMeasure", ...}}                   ← ephemeral data value
  ✗ {{"name": "Météo-France", ...}}                               ← use "Météo France" (no hyphen)
  ✗ {{"name": "Test message", "type": "Message", ...}}
  ✗ {{"name": "DomainOrTopic", "type": "DomainOrTopic", ...}}
  ✗ {{"name": "Clafoutis", ..., "description": "A French baked dessert discussed as a cherry-filled dish in the memory search context"}}
        ← describes the occasion and leaks the machinery; write what a clafoutis IS
  ✗ {{"name": "Amlodipine", ..., "description": "A medication discussed as interacting with grapefruit"}}
        ← "discussed as" framing; write "A calcium channel blocker used to treat high blood pressure"
  ✗ {{"name": "Toyota RAV4 Hybrid", ..., "description": "a car the user loves"}}   ← stance flattened; emit a stance
  ✗ (silently omitting "my lease ends in March")                                   ← emit it as a claim
  ✗ {{"subject": "owner", "content": "The user wants a French branch under IDCC 2120.", "stated_by": "user"}}
        ← the User never said it; the Assistant wrote "I'll assume a French agence" → "stated_by": "assistant"
  ✗ {{"name": "my lease ends in March", "type": "Event", ...}}                     ← situational fact is a claim, not an entity
  ✗ {{"subject": "owner", "target": "...", "provenance": {{...}}}}                 ← never emit provenance; the system adds it

{fewshot_exemplars}Conversation:
User: {user_message}
Assistant: {assistant_response}

Return ONLY valid JSON (no markdown fences, no explanation):
{{
  "summary": "One concrete sentence about what was accomplished or discussed",
  "entities": [
    {{
      "name": "Canonical Entity Name",
      "type": "Person|Organization|Location|TechnicalArtifact|KnowledgeArtifact|MethodOrConcept|DomainOrTopic|Phenomenon|QuantityMeasure|Event",
      "output_kind": "knowledge|ephemeral|finding",
      "class": "World|Personal",
      "description": "One sentence with useful context beyond the name",
      "description_update_kind": "new|enrichment|correction",
      "properties": {{}}
    }}
  ],
  "relationships": [
    {{
      "source": "Entity Name 1",
      "target": "Entity Name 2",
      "type": "PART_OF|USES|RELATED_TO|SIMILAR_TO|CREATED_BY|LOCATED_IN",
      "weight": 0.1-1.0,
      "properties": {{}}
    }}
  ],
  "stances": [
    {{
      "subject": "owner",
      "target": "World Concept Name",
      "affect": "short phrase or empty string",
      "mastery": null,
      "description": "One sentence of context"
    }}
  ],
  "claims": [
    {{
      "subject": "owner",
      "content": "One self-contained declarative sentence about the user's situation",
      "facet": "lower_snake_case slot key, or empty string",
      "update_kind": "new|correction|evolution",
      "stated_by": "user|assistant",
      "description": "Optional one sentence of context"
    }}
  ]
}}\
"""

# FRE-759: flag-gated few-shot exemplar block targeting the two measured weak spots
# (entity_type_accuracy 0.80 — MethodOrConcept/DomainOrTopic/TechnicalArtifact confusion;
# claim_emission_recall 0.33 — under-emitted personal claims). Spliced into the prompt as a
# PRE-RENDERED ``.format()`` VALUE (never itself run through ``.format()``), so its literal
# JSON braces are inert — single braces here, not the ``{{ }}`` escaping the template
# constant uses. Ends with a trailing blank line so the ``{fewshot_exemplars}Conversation:``
# splice reads cleanly; empty when the flag is off, leaving the prompt byte-for-byte
# unchanged. Type names updated for ADR-0109 V2 (FRE-771) — the underlying disambiguation
# lesson (specific technique vs broad field vs concrete tool) is unchanged.
_EXTRACTION_FEWSHOT_EXEMPLARS = """\
TYPE & CLAIM DISAMBIGUATION EXEMPLARS (few-shot — study these boundary calls):

  TYPE — MethodOrConcept vs DomainOrTopic vs TechnicalArtifact (the ~20% the extractor gets wrong):
    - A specific human-invented IDEA, method, technique, or algorithm -> MethodOrConcept.
        "GraphRAG" -> MethodOrConcept; "self-consistency decoding" -> MethodOrConcept;
        "Nash equilibrium" -> MethodOrConcept.
    - The broad SUBJECT AREA / field a turn is about -> DomainOrTopic.
        a turn broadly about "machine learning" or "cosmology" as a field -> DomainOrTopic;
        "game theory" -> DomainOrTopic.
    - A concrete TOOL, product, framework, language, model, or piece of hardware ->
        TechnicalArtifact. "Neo4j" -> TechnicalArtifact; "Python" -> TechnicalArtifact;
        "gpt-5.4-mini" -> TechnicalArtifact.
    Contrast: "knowledge graphs" as the subject under discussion -> DomainOrTopic, but the
    specific technique "GraphRAG" -> MethodOrConcept, and the database "Neo4j" ->
    TechnicalArtifact.

  CLAIMS — first-person situational facts are UNDER-emitted; never drop them:
    - "I just started a new job at a fintech startup" -> emit a claim:
        {"subject":"owner","content":"The user recently started a job at a fintech startup.","facet":"employer","update_kind":"new","stated_by":"user"}
    - "We're relocating next month" -> emit a claim:
        {"subject":"owner","content":"The user is relocating next month.","facet":"current_city","update_kind":"evolution","stated_by":"user"}
    - Near-miss (NOT a claim): an impersonal geographic fact ("that city is in the south") is
      World knowledge -> a Location entity, not a claim. A claim is a first-person SITUATIONAL fact.

"""


# FRE-2002: the list of facts. The instruction text is the text that the study of FRE-1986 (stage 3)
# measured, word for word, with the line ``stated_by`` of that study. It is spliced into the template
# STRING, before ``.format()``, only when ``memory_facts_enabled`` is on. The template constant is
# never changed, so with the switch off the prompt and ``prompt_material_for_hash`` are byte for byte
# what they were. The two anchors must occur exactly once in the template.
_FACTS_INSTRUCTION = (
    "FACTS — what this conversation STATES about its subject matter: what happened, who did what to whom, why,\n"
    "  what was decided, how persons or things stand to one another, exact values with their unit and condition,\n"
    "  and what changed (before and now). Entities say what a thing IS. Facts say what is TRUE or HAPPENED.\n"
    '  A fact has no slot in "entities", so it is lost when you do not emit it here. This is not about the user\'s\n'
    "  own life (that is a claim).\n"
    "  Each fact object:\n"
    "    content — ONE self-contained declarative sentence, clear without the conversation, with full names\n"
    '              in place of "he", "she" or "it"\n'
    "    about   — the names of the entities that the fact is about\n"
    '    stated_by — "user" or "assistant": who stated it. A proposal of the Assistant that the User did not\n'
    '              accept is a proposal: write it as one ("The assistant proposed ...")\n'
    "  Emit the facts that somebody needs who asks about this subject weeks later, the most important first,\n"
    "  at most 12. State nothing that the conversation does not state.\n"
    "\n"
)
_FACTS_INSTRUCTION_ANCHOR = "Do NOT put any provenance, timestamp, id"
_FACTS_JSON_FORM = (
    '  "facts": [\n'
    '    {"content": "One self-contained declarative sentence", "about": ["Entity Name 1"], '
    '"stated_by": "user|assistant"}\n'
    "  ],\n"
)
_FACTS_JSON_ANCHOR = '  "stances": [\n'

#: The most facts that one turn stores. The instruction asks for at most 12.
MAX_FACTS_PER_TURN = 12
#: The most entity names that one fact names.
_MAX_FACT_ABOUT = 8
#: The longest fact that is stored. A longer one is shortened with a marker (ADR-0125 D5).
_MAX_FACT_CHARS = 1_000


def _extraction_template() -> str:
    """Return the extraction template, with the facts list spliced in when the switch is on.

    The decision point of ``memory_facts_enabled`` for the prompt (FRE-2002), shared by
    :func:`_build_extraction_prompt` and :func:`prompt_material_for_hash`, so the two cannot
    disagree. Off, it returns the template constant itself, so nothing changes by one byte.

    Returns:
        The template string. Its braces are the ``.format()`` form: the spliced text is escaped.

    Raises:
        RuntimeError: An anchor does not occur exactly once in the template. A reworded template
            must not drop the facts list without a sound.
    """
    if not settings.memory_facts_enabled:
        return _EXTRACTION_PROMPT_TEMPLATE
    template = _EXTRACTION_PROMPT_TEMPLATE
    for anchor in (_FACTS_INSTRUCTION_ANCHOR, _FACTS_JSON_ANCHOR):
        if template.count(anchor) != 1:
            raise RuntimeError(f"the facts anchor does not occur once in the template: {anchor!r}")
    escape = str.maketrans({"{": "{{", "}": "}}"})
    template = template.replace(
        _FACTS_INSTRUCTION_ANCHOR,
        _FACTS_INSTRUCTION.translate(escape) + _FACTS_INSTRUCTION_ANCHOR,
    )
    return template.replace(
        _FACTS_JSON_ANCHOR, _FACTS_JSON_FORM.translate(escape) + _FACTS_JSON_ANCHOR
    )


def _fewshot_block() -> str:
    """Return the few-shot exemplar block when the flag is on, else "" (FRE-759).

    The single decision point for the flag, shared by ``_build_extraction_prompt``
    (what the extractor sends) and ``prompt_material_for_hash`` (what the FRE-630
    harness hashes), so the two can never disagree. The block is a PRE-RENDERED
    value — never run through ``.format()`` — so its literal JSON braces are inert.

    Returns:
        The exemplar block string when ``entity_extraction_fewshot_exemplars_enabled``
        is set, otherwise the empty string (the extractor is then unchanged).
    """
    if settings.entity_extraction_fewshot_exemplars_enabled:
        return _EXTRACTION_FEWSHOT_EXEMPLARS
    return ""


def _build_extraction_prompt(user_message: str, assistant_response: str) -> str:
    """Render the extraction user prompt, splicing the flag-gated exemplar block.

    Args:
        user_message: The user turn text.
        assistant_response: The assistant turn text.

    Returns:
        The fully-rendered user prompt sent to the extractor. The exemplar block is
        passed as a ``.format()`` value, so any JSON braces inside it are literal.
    """
    return _extraction_template().format(
        user_message=user_message,
        assistant_response=assistant_response,
        fewshot_exemplars=_fewshot_block(),
    )


def prompt_material_for_hash() -> str:
    """Return the flag-aware prompt material the FRE-630 harness hashes (FRE-759).

    Concatenates the system prompt, the template, and the *rendered* few-shot block
    (but not the per-case user/assistant text), so a flag-ON run and a flag-OFF run
    get distinct ``prompt_hash`` stamps and an A/B never silently compares two
    different prompts. Flag-OFF this equals ``system + template`` exactly.

    Returns:
        The concatenated prompt material to hash.
    """
    return _EXTRACTION_SYSTEM_PROMPT + _extraction_template() + _fewshot_block()


_DEICTIC_USER_RE = re.compile(r"\bthe user\b(?!-)", re.IGNORECASE)
"""Matches a stored description referring to "the user" (FRE-1153).

Mirrors the render-time pattern in ``orchestrator/executor.py`` (FRE-1150):
word-bounded so "the username field" does not match; matches inside "the user's"
because the apostrophe is a ``\\b`` boundary, and the match span excludes the "'s"
suffix, which survives substitution unchanged. The trailing ``(?!-)`` excludes a
hyphenated compound like "the User-Agent string" — ``\\b`` treats a hyphen as a
boundary exactly like a space, so without this guard "User-Agent" would otherwise
match "the user" and get mangled into "the other party-Agent".
"""

_DEICTIC_REPLACEMENT = "the other party"
"""Identity-free stand-in for "the user" in a stored description (FRE-1153).

Unlike FRE-1150's render-time clarifier (an appended note), this REPLACES the phrase
so the stored text itself never asserts a claim about "the user" — but, like that
clarifier, it names no one: an entity description is stored globally
(visibility="group") and rendered to every authenticated reader, so substituting a
specific person's real name here would disclose their identity to every other
reader, a new privacy exposure this ticket has no mandate to introduce (cross-user
entity scoping is FRE-674's, not this ticket's).
"""


def resolve_deictic_description(description: str) -> str:
    """Rewrite a description's "the user" reference to a non-identifying phrase (FRE-1153).

    A description is stored globally and rendered to every authenticated reader, so a
    "the user" reference in it is a claim about whoever reads it next, not about the
    person it was actually extracted from (the incident: an entity named Susan
    carrying "The user's stated name in the conversation." — read by a different user,
    that asserts their name is Susan). Replacing it here means a newly extracted
    description can never carry that claim, regardless of what the extractor prompt
    does or does not manage to instruct the model to avoid — a deterministic
    guarantee, not a prompt-compliance hope.

    Args:
        description: The entity's description as returned by the extractor.

    Returns:
        ``description`` unchanged if it contains no "the user" reference; otherwise
        every occurrence replaced with :data:`_DEICTIC_REPLACEMENT`, capitalized when
        the match starts the string (the common case: "The user's ..." at the start of
        a one-sentence description).
    """
    if not description or not _DEICTIC_USER_RE.search(description):
        return description

    def _replace(match: re.Match[str]) -> str:
        if match.start() == 0:
            return _DEICTIC_REPLACEMENT[0].upper() + _DEICTIC_REPLACEMENT[1:]
        return _DEICTIC_REPLACEMENT

    return _DEICTIC_USER_RE.sub(_replace, description)


# High-precision person attribution when the model omits structured Person entities (eval CP-26).
_PROJECT_LEAD_PERSON_RE = re.compile(
    r"(?i)(?:the\s+)?project\s+lead\s+is\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b",
)


def _supplement_person_entities_from_user_message(
    user_message: str,
    entities: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Append Person entities from fixed phrases (e.g. project lead is Name Name).

    LLM extraction sometimes misses multi-token person names; this keeps graph
    checks (Neo4j entity by display name) aligned with user-stated roles.

    Args:
        user_message: User turn text.
        entities: Parsed entity dicts from the model.

    Returns:
        Entity list with any supplemented Person rows merged (deduped by name).
    """
    existing_lower = {str(e.get("name", "")).strip().lower() for e in entities if e.get("name")}
    out = list(entities)
    m = _PROJECT_LEAD_PERSON_RE.search(user_message or "")
    if not m:
        return out
    name = m.group(1).strip()
    if len(name.split()) < 2 or name.lower() in existing_lower:
        return out
    out.append(
        {
            "name": name,
            "type": "Person",
            "description": "Named individual (inferred from role attribution in message).",
            "properties": {},
        }
    )
    return out


#: Bound on logged fail-open detail (FRE-997), matching this file's own existing
#: precedent for diagnostic model output (``content_preview=content[:200]`` below).
#: The coerced fields are enum-typed and normally a single short token, but the
#: fail-open path exists precisely because the model can emit something
#: unexpected — this caps how much of that ever reaches the log index.
_MAX_REJECTED_VALUE_CHARS = 200


def _log_fail_open_default(
    *,
    field_name: str,
    rejected_value: str,
    default_value: str,
    trace_id: UUID | str | None,
    session_id: str | None,
) -> None:
    """Emit once, whenever a fail-open helper substitutes its default (FRE-997).

    Entity extraction has no receiving-side schema; four helpers silently default
    off-vocabulary model output (ADR-0115 D4) and, until this, nothing recorded
    that a substitution happened — a correct classification and a silently
    corrected wrong one were indistinguishable after the fact. This does not
    change the fail-open behaviour; it only makes it measurable.

    ``rejected_value`` is always the caller's own already-stringified candidate
    (each ``_normalize_*`` helper computes it via ``str(...)`` before comparing
    against its vocabulary), never a raw object re-stringified here — so this
    call introduces no new serialization risk.

    Args:
        field_name: Which field defaulted (``class``/``output_kind``/
            ``update_kind``/``description_update_kind``).
        rejected_value: The model's off-vocabulary value, truncated.
        default_value: The value substituted in its place.
        trace_id: Originating capture's trace_id (ADR-0074 §I3).
        session_id: Originating capture's session_id.
    """
    log.warning(
        "entity_extraction_fail_open_default",
        field_name=field_name,
        rejected_value=rejected_value[:_MAX_REJECTED_VALUE_CHARS],
        default_value=default_value,
        trace_id=str(trace_id) if trace_id else None,
        session_id=session_id,
    )


_VALID_ENTITY_CLASSES = frozenset({"World", "Personal"})

# ADR-0115 D1: the routing axis, orthogonal to class; off-vocabulary → "knowledge" (fail-open).
_VALID_OUTPUT_KINDS = frozenset({"knowledge", "ephemeral", "finding"})

# FRE-712: the extractor's contradiction signal per claim; off-vocabulary → "new".
_VALID_UPDATE_KINDS = frozenset({"new", "correction", "evolution"})

# FRE-725: the extractor's per-entity description signal; off-vocabulary → "new".
_VALID_DESCRIPTION_UPDATE_KINDS = frozenset({"new", "enrichment", "correction"})
_FACET_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _normalize_facet(value: Any) -> str:
    """Normalize a model-emitted facet to a stable lower-snake slot key (FRE-712).

    Lowercasing + snake-casing damps trivial cross-turn drift ("Lease End Date" and
    "lease_end_date" collapse to one slot). Returns "" when absent/empty, which the
    matcher treats as neutral (falls back to embedding similarity).

    Args:
        value: The raw ``facet`` field from the model (may be missing/None).

    Returns:
        A lower-snake slot key, or "" when there is nothing usable.
    """
    text = str(value or "").strip().lower()
    return _FACET_NON_ALNUM_RE.sub("_", text).strip("_")


def _normalize_update_kind(
    value: Any,
    *,
    trace_id: UUID | str | None = None,
    session_id: str | None = None,
) -> str:
    """Return a valid update_kind, defaulting off-vocabulary values to "new" (FRE-712).

    Args:
        value: The raw ``update_kind`` field from the model.
        trace_id: Originating capture's trace_id, for the fail-open signal (FRE-997).
        session_id: Originating capture's session_id, for the fail-open signal.

    Returns:
        One of "new"/"correction"/"evolution".
    """
    candidate = str(value or "").strip().lower()
    if candidate in _VALID_UPDATE_KINDS:
        return candidate
    _log_fail_open_default(
        field_name="update_kind",
        rejected_value=candidate,
        default_value="new",
        trace_id=trace_id,
        session_id=session_id,
    )
    return "new"


def _normalize_description_update_kind(
    value: Any,
    *,
    trace_id: UUID | str | None = None,
    session_id: str | None = None,
) -> str:
    """Return a valid per-entity description signal, defaulting off-vocabulary to "new" (FRE-725).

    Mirrors :func:`_normalize_update_kind` for the World-fact description enrichment/correction
    signal. Python owns the defaulting (like ``class``) so the correction gate keys on a stable,
    validated value.

    Args:
        value: The raw ``description_update_kind`` field from the model.
        trace_id: Originating capture's trace_id, for the fail-open signal (FRE-997).
        session_id: Originating capture's session_id, for the fail-open signal.

    Returns:
        One of "new"/"enrichment"/"correction".
    """
    candidate = str(value or "").strip().lower()
    if candidate in _VALID_DESCRIPTION_UPDATE_KINDS:
        return candidate
    _log_fail_open_default(
        field_name="description_update_kind",
        rejected_value=candidate,
        default_value="new",
        trace_id=trace_id,
        session_id=session_id,
    )
    return "new"


def _build_provenance(
    *,
    trace_id: UUID | str | None,
    session_id: str | None,
    turn_timestamp: datetime | None,
    extracted_at: datetime,
) -> dict[str, Any]:
    """Build the provenance block stamped onto every Stance and Claim (ADR-0098 D5).

    ``observed_at`` is the *turn* time (when the user asserted the fact), so a Claim
    can later be bitemporally superseded (ADR-0098 D2); it falls back to the
    extraction time only when the caller did not thread a ``turn_timestamp`` (e.g.
    direct/test callers). ``extracted_at`` is pipeline-forensics wall-clock only.

    Args:
        trace_id: Originating capture's trace_id (stamped, not asked of the LLM).
        session_id: Originating capture's session_id.
        turn_timestamp: The turn's timestamp; authoritative ``observed_at``.
        extracted_at: Wall-clock when extraction ran; forensics + fallback.

    Returns:
        Provenance dict with trace_id, session_id, source_type, observed_at, extracted_at.
    """
    observed = turn_timestamp or extracted_at
    return {
        "trace_id": str(trace_id) if trace_id else None,
        "session_id": session_id,
        "source_type": "conversation",
        "observed_at": observed.astimezone(timezone.utc).isoformat(),
        "extracted_at": extracted_at.isoformat(),
    }


# FRE-1020: co-authorship attribution. A claim earns the user tier only when the owner's
# own words clearly ground it — at least this share of its content words appear in the user
# message, and by this margin over the assistant's. Measured against the live 94-claim
# corpus: the split is stable across the whole threshold grid (18-28 % user-attributed), and
# at these values ~21 % earn the uplift. Deliberately conservative — a miss lands on the
# agent tier, which is exactly the pre-FRE-1020 confidence.
_USER_GROUNDING_FLOOR = 0.5
_USER_GROUNDING_MARGIN = 0.15

# A user_overlap this close below the floor is a near-miss worth recording: these are the
# rows that would flip if the thresholds were retuned.
_GROUNDING_BORDERLINE_BAND = 0.15

# FRE-1299: a Stance's ``affect`` text is often 1-3 words ("loves it"), unlike a Claim's
# self-contained declarative sentence — the corpus FRE-1020's thresholds were calibrated
# against. A single coincidental word match against that short a phrase can clear both the
# floor and the margin by chance, which would launder an agent-inferred stance as
# user-asserted — the wrong direction for a default-deny gate. Requiring at least two
# grounding terms before a stance can earn the user tier is a structural guard, not a
# retuned threshold; it is a no-op for Claims, whose ``min_terms=1`` default never excludes
# a non-empty term set.
_MIN_STANCE_GROUNDING_TERMS = 2

# Function words carry no grounding signal; they would float every claim's overlap toward
# whichever message is longer.
_GROUNDING_STOPWORDS = frozenset(
    """the a an is are was were be been being of to in on at for with and or but as by from
    that this these those it its he she they them his her their i you your my me we us our
    has have had do does did not no yes will would can could should may might must s t re
    user users owner about into over under more most very much many some any all""".split()
)
# Unicode-aware: ``[a-z0-9]+`` would split every accented word into fragments ("café" ->
# "caf", "résumé" -> "r"/"sum"), silently corrupting overlap for a corpus that is routinely
# French. ``[^\W_]`` is Python's unicode word class minus the underscore.
_GROUNDING_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _grounding_terms(text: str) -> set[str]:
    """Reduce a message to the content words usable as grounding evidence (FRE-1020).

    Args:
        text: Raw message text (may be empty).

    Returns:
        Lowercased content words longer than two characters, stopwords removed.
    """
    return {
        word
        for word in _GROUNDING_WORD_RE.findall((text or "").lower())
        if word not in _GROUNDING_STOPWORDS and len(word) > 2
    }


def _attribute_authorship(
    content: str,
    user_message: str,
    assistant_response: str,
    *,
    subject_kind: Literal["claim", "stance", "fact"] = "claim",
    min_terms: int = 1,
    trace_id: UUID | str | None = None,
    session_id: str | None = None,
) -> AssertedBy:
    """Derive a Claim's or Stance's co-authorship from the captured turn, in Python (FRE-1020).

    Originally a Claim-only classifier (FRE-1020); FRE-1299 reuses it unmodified in its
    matching logic for Stance ``affect`` text, adding only ``subject_kind`` (which failure
    family the borderline telemetry belongs to) and ``min_terms`` (a stricter grounding-term
    floor for the shorter Stance case — see :data:`_MIN_STANCE_GROUNDING_TERMS`). Both new
    parameters default to the pre-FRE-1299 Claim behaviour, so the Claim call site is
    unchanged.

    ADR-0098 D6 makes co-authorship the trust discriminator: the owner is the authority on
    their own life, so a fact they asserted outranks one the agent asserted or inferred.
    Before FRE-1020 nothing carried that axis — ``source_type`` was the hard-coded channel
    ``"conversation"`` for every claim — so confidence was constant and ADR-0098 D2's
    weaker-claim guard ("not naive last-write-wins") unreachable: the adjudicator's
    confidence comparison could never be unequal, leaving only the ``observed_at``
    staleness check to discriminate.

    The determination is made **here, from the role-partitioned captured text**, and never
    read from the model's output. ADR-0098 AC-9 requires trust to pin to independently
    recorded source identity rather than a self-attributed label: were the extractor allowed
    to declare a claim user-asserted, a hallucinated fact could mint the very credential
    that makes it outrank a correct one.

    Grounding is measured as the share of the claim's content words present in each
    speaker's message. The user tier requires clear dominance
    (:data:`_USER_GROUNDING_FLOOR` and :data:`_USER_GROUNDING_MARGIN`); everything else —
    including an unrecognisable or ungrounded claim — falls to the agent tier, which carries
    exactly the pre-FRE-1020 confidence.

    Near-miss decisions are logged with their raw overlap scores (mirroring the FRE-997
    fail-open signal convention in this module): the thresholds are tunable, and without the
    borderline rows there is no evidence on which to retune them.

    Args:
        content: The claim's fact sentence, or the stance's ``affect`` text.
        user_message: The turn's user message.
        assistant_response: The turn's assistant response.
        subject_kind: ``"claim"``, ``"stance"`` or ``"fact"`` — only names the borderline-telemetry
            event so the two failure families stay distinguishable in logs.
        min_terms: Minimum grounding-term count before the user tier is reachable at all.
            ``1`` (the default) never excludes a non-empty term set, so the Claim call site
            is unaffected; Stance passes :data:`_MIN_STANCE_GROUNDING_TERMS`.
        trace_id: Originating capture's trace_id, for the borderline signal (ADR-0074 §I3).
        session_id: Originating capture's session_id, for the borderline signal.

    Returns:
        ``"user"`` when the owner's own words clearly ground the content, else ``"agent"``.
    """
    terms = _grounding_terms(content)
    if len(terms) < min_terms:
        return "agent"
    user_overlap = len(terms & _grounding_terms(user_message)) / len(terms)
    agent_overlap = len(terms & _grounding_terms(assistant_response)) / len(terms)
    if (
        user_overlap >= _USER_GROUNDING_FLOOR
        and user_overlap > agent_overlap + _USER_GROUNDING_MARGIN
    ):
        return "user"
    if user_overlap >= _USER_GROUNDING_FLOOR - _GROUNDING_BORDERLINE_BAND:
        log.info(
            f"{subject_kind}_authorship_borderline",
            user_overlap=round(user_overlap, 3),
            agent_overlap=round(agent_overlap, 3),
            resolved_to="agent",
            trace_id=str(trace_id) if trace_id else None,
            session_id=session_id,
        )
    return "agent"


def _drop_assistant_stated_claims(
    claims: Sequence[dict[str, Any]],
    *,
    trace_id: UUID | str | None = None,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Remove the claims that only the assistant stated (FRE-1739).

    The extractor sees both speakers. Before this fix it turned the assistant's own
    assumption ("I'll assume a French agence") into a claim about the user. Such a claim is
    stored as a fact the user told us, and a later correction does not match it because the
    extractor names the corrected fact with a different facet.

    The extractor labels each claim with ``stated_by``. This function reads the label only to
    remove a claim, never to raise trust, so ADR-0098 AC-9 holds. A missing or unknown label
    keeps the claim, so a model that ignores the field loses no claim. A word-overlap rule
    was rejected: it dropped a user paraphrase ("meetings" in the text, "meeting" in the claim).

    The two checks answer different questions. ``stated_by`` decides whether a claim is stored.
    ``asserted_by`` (from :func:`_attribute_authorship`) decides how much a stored claim is
    trusted. Neither one reads or sets the other.

    Args:
        claims: The stamped claim dicts.
        trace_id: Originating capture's trace_id, for the drop signal (ADR-0074 §I3).
        session_id: Originating capture's session_id, for the drop signal.

    Returns:
        The claims whose ``stated_by`` is not ``"assistant"``, in the original order.
    """
    kept: list[dict[str, Any]] = []
    for claim in claims:
        if str(claim.get("stated_by") or "").strip().lower() == "assistant":
            log.info(
                "claim_dropped_assistant_stated",
                facet=claim.get("facet", ""),
                trace_id=str(trace_id) if trace_id else None,
                session_id=session_id,
            )
            continue
        kept.append(claim)
    return kept


_VALID_FACT_SPEAKERS = frozenset({"user", "assistant"})


def _normalize_facts(
    raw: Any,
    *,
    user_message: str,
    assistant_response: str,
    provenance: dict[str, Any],
    trace_id: UUID | str | None = None,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Validate the ``facts`` of one extraction and stamp who said each one (FRE-2002).

    A fact is **never dropped because the assistant said it**: the answer of the assistant is a
    source of what happened, and ``stated_by`` says who stated it. (Claims are the other case: a
    claim about the user that only the assistant stated is dropped, FRE-1739.) A fact that is not
    understood is dropped: no text, or not a mapping.

    ``stated_by`` is the label of the model, kept when it is ``user`` or ``assistant``. The label
    never raises trust (ADR-0098 AC-9, FRE-1739): ``asserted_by`` is derived here, in Python, from
    the words of the turn, exactly as for claims (:func:`_attribute_authorship`), and the search
    gives a fact the user tier only when both agree. A missing or unknown label falls back to the
    derived value (fail-open signal, FRE-997): ``user`` only when the words of the user ground the
    fact, else ``assistant``, the lower tier.

    Args:
        raw: The ``facts`` value as parsed. Anything but a list gives no fact.
        user_message: The user text of the turn: evidence for ``asserted_by``.
        assistant_response: The assistant text of the turn: the other half of the evidence.
        provenance: The provenance block of the turn (trace, session, ``observed_at``).
        trace_id: Originating capture's trace_id, for log lines.
        session_id: Originating capture's session_id, for log lines.

    Returns:
        At most :data:`MAX_FACTS_PER_TURN` dicts with ``content``, ``about``, ``stated_by``,
        ``asserted_by`` and ``provenance``, in the order of the model, without a repeated text.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        log.warning(
            "entity_extraction_facts_malformed",
            facts_value_type=type(raw).__name__,
            trace_id=str(trace_id) if trace_id else None,
            session_id=session_id,
        )
        return []
    facts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        content = " ".join(str(item.get("content") or "").split())
        key = content.casefold()
        if not content or key in seen:
            continue
        seen.add(key)
        about_raw = item.get("about")
        about_list: list[Any] = (
            about_raw if isinstance(about_raw, list) else [about_raw] if about_raw else []
        )
        about = list(
            dict.fromkeys(name[:200] for name in (str(x or "").strip() for x in about_list) if name)
        )[:_MAX_FACT_ABOUT]
        asserted_by = _attribute_authorship(
            content,
            user_message,
            assistant_response,
            subject_kind="fact",
            trace_id=trace_id,
            session_id=session_id,
        )
        label = str(item.get("stated_by") or "").strip().lower()
        if label not in _VALID_FACT_SPEAKERS:
            stated_by = "user" if asserted_by == "user" else "assistant"
            _log_fail_open_default(
                field_name="stated_by",
                rejected_value=label,
                default_value=stated_by,
                trace_id=trace_id,
                session_id=session_id,
            )
        else:
            stated_by = label
        facts.append(
            {
                "content": mark_truncated(content, _MAX_FACT_CHARS),
                "about": about,
                "stated_by": stated_by,
                "asserted_by": asserted_by,
                "provenance": dict(provenance),
            }
        )
    if len(facts) > MAX_FACTS_PER_TURN:
        log.info(
            "entity_extraction_facts_over_cap",
            facts_emitted=len(facts),
            facts_cap=MAX_FACTS_PER_TURN,
            trace_id=str(trace_id) if trace_id else None,
            session_id=session_id,
        )
    return facts[:MAX_FACTS_PER_TURN]


def _coerce_mastery(value: Any) -> float | None:
    """Coerce a model-emitted mastery value to a clamped float or None.

    Local SLMs emit ``"0.6"`` (str), ``0.6`` (num), or ``"null"``/None
    inconsistently; normalize so FRE-638's edge write receives a stable type.

    Args:
        value: The raw ``mastery`` field from the model.

    Returns:
        A float clamped to [0.0, 1.0], or None if absent/unparseable.
    """
    if value is None:
        return None
    try:
        mastery = float(value)
    except TypeError, ValueError:
        return None
    return max(0.0, min(1.0, mastery))


def _normalize_entity_class(
    entity: dict[str, Any],
    *,
    output_kind: str,
    trace_id: UUID | str | None = None,
    session_id: str | None = None,
) -> str:
    """Return a valid entity class, defaulting to World (fail-open, ADR-0115 D4).

    A missing or invalid class fails **open** to ``World`` (visible to the tutor).
    ``System`` is no longer a class value (ADR-0115 D1 — it left the class axis for
    the ``output_kind`` routing axis, see :func:`_normalize_output_kind`), so a model
    still emitting ``class="System"`` also falls open to ``World`` here.

    Only logs the fail-open signal when ``output_kind == "knowledge"``. The prompt
    tells the model to omit ``class`` entirely for finding/ephemeral entities, so a
    missing class there is compliant behaviour, not a coercion (FRE-1013) — logging
    it anyway inflated the FRE-997 signal with expected, harmless noise (measured:
    over a month of production traffic, the signal could not distinguish this case
    from a genuine gap on a knowledge entity). The ``World`` default is still applied
    unconditionally regardless of ``output_kind`` — every entity carries a ``class``
    property downstream, unchanged from before.

    Args:
        entity: An extracted entity dict.
        output_kind: This entity's already-normalized ``output_kind``.
        trace_id: Originating capture's trace_id, for the fail-open signal (FRE-997).
        session_id: Originating capture's session_id, for the fail-open signal.

    Returns:
        One of ``World`` / ``Personal``.
    """
    candidate = str(entity.get("class", "")).strip().capitalize()
    if candidate in _VALID_ENTITY_CLASSES:
        return candidate
    if output_kind == "knowledge":
        _log_fail_open_default(
            field_name="class",
            rejected_value=candidate,
            default_value="World",
            trace_id=trace_id,
            session_id=session_id,
        )
    return "World"


def _normalize_output_kind(
    entity: dict[str, Any],
    *,
    trace_id: UUID | str | None = None,
    session_id: str | None = None,
) -> str:
    """Return a valid output_kind, defaulting to knowledge (fail-open, ADR-0115 D4).

    A missing or invalid ``output_kind`` fails **open** to ``knowledge`` — an
    uncertain item is kept visible to the tutor rather than silently routed to
    ``ephemeral``/``finding`` on a hedging or malformed model response. This is
    ADR-0115's routing axis (FRE-997) — a wrong guess here routes the item as
    ``knowledge`` regardless, so this is the fail-open signal the audit called
    the consequential one.

    Args:
        entity: An extracted entity dict.
        trace_id: Originating capture's trace_id, for the fail-open signal (FRE-997).
        session_id: Originating capture's session_id, for the fail-open signal.

    Returns:
        One of ``knowledge`` / ``ephemeral`` / ``finding``.
    """
    candidate = str(entity.get("output_kind", "")).strip().lower()
    if candidate in _VALID_OUTPUT_KINDS:
        return candidate
    _log_fail_open_default(
        field_name="output_kind",
        rejected_value=candidate,
        default_value="knowledge",
        trace_id=trace_id,
        session_id=session_id,
    )
    return "knowledge"


def _finalize_extraction(
    result: dict[str, Any],
    *,
    trace_id: UUID | str | None,
    session_id: str | None,
    turn_timestamp: datetime | None,
    user_message: str = "",
    assistant_response: str = "",
) -> None:
    """Normalize entity class/output_kind and stamp provenance on stances/claims, in place.

    This is the Python side of the ADR-0098 D5 + ADR-0115 D1 contract: the LLM emits
    the semantic content of stances/claims/entities; Python owns the ``class`` +
    ``output_kind`` defaulting, the provenance + timestamp (the model cannot know
    real trace/session identity or wall-clock time), and both stances' and claims'
    ``asserted_by`` co-authorship — derived from the captured turn and always
    overwritten, never trusted from the model (FRE-1020 for claims, FRE-1299 for
    stances; ADR-0098 AC-9). Runs *after* Person
    supplementation so supplemented rows also receive a class and output_kind.
    Stances/claims are always *about* the user, so their ``output_kind`` is
    unconditionally ``knowledge`` — only entities can be System-natured and need the
    fail-open normalize. (Distinct from ``asserted_by``, which records *who asserted*
    the fact: a claim about the owner can still be one the agent asserted.)

    Args:
        result: The parsed extraction dict (mutated in place).
        trace_id: Originating capture's trace_id.
        session_id: Originating capture's session_id.
        turn_timestamp: The turn's timestamp for ``observed_at``.
        user_message: The turn's user message — grounding evidence for stance/claim
            co-authorship (FRE-1020, FRE-1299).
        assistant_response: The turn's assistant response — the other half of that
            evidence.
    """
    extracted_at = datetime.now(timezone.utc)
    provenance = _build_provenance(
        trace_id=trace_id,
        session_id=session_id,
        turn_timestamp=turn_timestamp,
        extracted_at=extracted_at,
    )

    for entity in result.get("entities", []):
        # FRE-1013: output_kind is normalized first because class's own fail-open
        # signal (below) needs it to tell a compliant omission (finding/ephemeral)
        # from a genuine gap (knowledge).
        output_kind = _normalize_output_kind(entity, trace_id=trace_id, session_id=session_id)
        entity["class"] = _normalize_entity_class(
            entity, output_kind=output_kind, trace_id=trace_id, session_id=session_id
        )
        entity["output_kind"] = output_kind
        # FRE-725: validated per-entity description enrichment/correction signal (Python owns
        # defaulting, like class) so the correction gate keys on a stable, in-vocabulary value.
        entity["description_update_kind"] = _normalize_description_update_kind(
            entity.get("description_update_kind"), trace_id=trace_id, session_id=session_id
        )
        # FRE-1153: a description is stored globally and rendered to every authenticated
        # reader, so an unresolved "the user" reference in it is a claim about whoever
        # reads it next. Python owns this rewrite, like the other entity normalization
        # above, so it holds regardless of what the extractor prompt produces. Only
        # rewrites when a description is actually present — a missing/None description
        # stays missing/None, unrelated to this fix.
        description = entity.get("description")
        if description:
            entity["description"] = resolve_deictic_description(description)

    stances = list(result.get("stances", []))
    for stance in stances:
        stance["subject"] = "owner"
        stance["class"] = "Stance"
        stance["output_kind"] = "knowledge"
        stance["mastery"] = _coerce_mastery(stance.get("mastery"))
        stance.setdefault("affect", "")
        stance.setdefault("description", "")
        # FRE-1299: co-authorship (ADR-0098 D6, extended from Claim), the same axis
        # register_memory_item's entitlement check reads. Always overwritten from the
        # captured text, never read from the model's output — same rationale as claims.
        stance["asserted_by"] = _attribute_authorship(
            str(stance.get("affect", "")),
            user_message,
            assistant_response,
            subject_kind="stance",
            min_terms=_MIN_STANCE_GROUNDING_TERMS,
            trace_id=trace_id,
            session_id=session_id,
        )
        stance["provenance"] = dict(provenance)
    result["stances"] = stances

    claims = list(result.get("claims", []))
    for claim in claims:
        claim["subject"] = "owner"
        claim["class"] = "Personal"
        claim["output_kind"] = "knowledge"
        claim.setdefault("description", "")
        # FRE-712: normalized slot key + validated contradiction signal (Python owns
        # defaulting, like class) so supersession keys on a stable facet and labels
        # correction-vs-evolution from an explicit signal rather than a heuristic.
        claim["facet"] = _normalize_facet(claim.get("facet"))
        claim["update_kind"] = _normalize_update_kind(
            claim.get("update_kind"), trace_id=trace_id, session_id=session_id
        )
        # FRE-1020: co-authorship (ADR-0098 D6) — the axis the D2 supersession guard
        # adjudicates on. Always *overwritten* from the captured text, never read from the
        # model's output, so the extractor cannot self-attribute a claim to the user and
        # mint the trust uplift that would let it outrank a correct claim (ADR-0098 AC-9).
        claim["asserted_by"] = _attribute_authorship(
            str(claim.get("content", "")),
            user_message,
            assistant_response,
            subject_kind="claim",
            trace_id=trace_id,
            session_id=session_id,
        )
        claim["provenance"] = dict(provenance)
    result["claims"] = _drop_assistant_stated_claims(
        claims, trace_id=trace_id, session_id=session_id
    )

    # FRE-2002: the facts are read only when the switch is on; off, whatever the model wrote under
    # "facts" is ignored, so the switch is a real off for the write path too.
    result["facts"] = (
        _normalize_facts(
            result.get("facts"),
            user_message=user_message,
            assistant_response=assistant_response,
            provenance=provenance,
            trace_id=trace_id,
            session_id=session_id,
        )
        if settings.memory_facts_enabled
        else []
    )


async def extract_entities_and_relationships(
    user_message: str,
    assistant_response: str,
    *,
    trace_id: UUID | str | None = None,
    session_id: str | None = None,
    attempt_number: int | None = None,
    turn_timestamp: datetime | None = None,
    model_override: ExtractionModelOverride | None = None,
    call_stats_sink: list[dict[str, Any]] | None = None,
    tracer: "Tracer | None" = None,
) -> dict[str, Any]:
    """Extract entities and relationships from conversation.

    Dispatches to a cloud provider or a local SLM based on the
    entity_extraction_role defined in config/models.yaml (ADR-0031).
    Both placements dispatch through ``LiteLLMClient`` (ADR-0141 D1); the
    branch below differs only in call parameters, not in client class.

    Args:
        user_message: User's message.
        assistant_response: Assistant's response.
        trace_id: Originating capture's trace_id, threaded through to
            structured logs for join-with-chat-request (FRE-307 D6).
        session_id: Originating capture's session_id. Threaded into the
            ``SystemTraceContext`` so the cost record carries the same
            session identity as the chat turn that produced the capture
            (ADR-0074 §I4 — avoids ``cost_record_missing_identity``).
        attempt_number: Sequential retry counter per trace_id (FRE-307);
            the consolidator computes this and passes it through so log
            lines are aggregable in Kibana ("median attempts to success").
        turn_timestamp: The originating turn's timestamp (ADR-0098 D5). Threaded
            from ``capture.timestamp`` so a Claim/Stance ``observed_at`` is the
            turn time — not the (lagging) consolidation-run time — which the
            bitemporal supersession in FRE-638 depends on. Falls back to
            extraction wall-clock when omitted.
        model_override: FRE-766 eval-only. When set, the cloud path builds a client
            for this specific model/reasoning (with ``budget_role="entity_extraction"``)
            instead of resolving the config role, so the benchmark can drive many cells
            concurrently without global-config mutation. ``None`` in production.
        call_stats_sink: FRE-766 eval-only. When provided, per-call usage / reasoning
            tokens / cost / error_class are appended for the benchmark. ``None`` in production.
        tracer: Tracer to open this call's per-capture root span with (FRE-1295).
            Defaults to the process-wide tracer; the consolidator passes its own
            tracer through so tests can inject an in-memory exporter.

    Returns:
        Dict with entities, relationships, entity_names, summary, and — new in
        FRE-637 — ``stances`` and ``claims`` (each provenance-stamped). Every
        entity additionally carries an ``output_kind`` (knowledge/ephemeral/finding,
        ADR-0115 D1) and, meaningfully only when ``output_kind == "knowledge"``, a
        ``class`` (World/Personal).

    Raises:
        BudgetDenied: Re-raised so the consolidator can write a
            ``consolidation_attempts`` row with ``outcome=budget_denied``
            and let the next scheduled tick re-pick the trace once the
            budget window rolls. Generic exceptions are still swallowed
            and surfaced as a fallback result.
    """
    # FRE-766: an eval-only model_override drives the cloud path directly (a specific
    # model + reasoning), bypassing global config resolution so the benchmark can run
    # many cells concurrently without shared-state races. Prod (override None) resolves
    # entity_extraction_role from config as before, and now also forwards the config's
    # reasoning_effort so that field is live.
    model_config = load_model_config()
    provider: str | None
    binding_mode: str | None = None
    local_placement = False
    if model_override is not None:
        entity_extraction_role = "entity_extraction"
        model_def = None
        provider = model_override.provider
        eff_reasoning_effort = model_override.reasoning_effort
        eff_temperature = model_override.temperature
        eff_model_id = model_override.model_id
    else:
        entity_extraction_role = resolve_role_model_key("entity_extraction")
        model_def = model_config.models.get(entity_extraction_role)
        # FRE-2030: the mode of the binding, not the deployment's default_mode. For Glimmer the
        # default is effort medium and the measured call (FRE-2019) was `worker` (effort low).
        # The same rule as the factory (``with_requested_mode``), so the two cannot disagree.
        binding = model_config.roles.get("entity_extraction")
        binding_mode = binding.mode if binding is not None else None
        if model_def is not None and binding_mode is not None:
            model_def = with_requested_mode(
                model_def,
                binding_mode,
                role="entity_extraction",
                deployment_key=entity_extraction_role,
            )
        resolved_mode = model_def.resolve_mode() if model_def else None
        local_placement = model_def is not None and (
            model_config.placement_of(entity_extraction_role) is Placement.LOCAL
        )
        provider = model_def.provider if model_def else None
        eff_reasoning_effort = resolved_mode.resolved_reasoning_effort if resolved_mode else None
        eff_temperature = resolved_mode.temperature if resolved_mode else None
        eff_model_id = model_def.id if model_def else entity_extraction_role

    prompt = _build_extraction_prompt(user_message, assistant_response)

    trace_id_str = str(trace_id) if trace_id else None
    log.info(
        "entity_extraction_started",
        entity_extraction_role=entity_extraction_role,
        provider=provider,
        model=eff_model_id,
        user_msg_len=len(user_message),
        assistant_msg_len=len(assistant_response),
        trace_id=trace_id_str,
    )

    try:
        # Call appropriate LLM and extract content
        # FRE-1295: the batch tick (consolidation) keeps one root span open
        # for its whole run (FRE-1069/ADR-0129 D3); SystemTraceContext.new
        # below reads whatever span is CURRENT, so without a per-capture span
        # here every capture processed in one tick would mint the SAME trace
        # id on its cost reservation -- collapsing N sessions onto one trace
        # and breaking ADR-0074 §8c joinability. open_root_span forces a
        # genuine fresh root (context=Context()) regardless of the tick's span
        # already being current, so this capture's model call, its trace_ctx,
        # and its budget_reservations row all agree on one new id.
        parent_trace_id = read_or_mint_trace_id()
        child_span, child_token, child_cv_tokens = open_root_span(
            "entity_extraction", tracer=tracer
        )
        try:
            log.info(
                "batch_child_trace_opened",
                trace_id=read_or_mint_trace_id(),
                parent_trace_id=parent_trace_id,
                session_id=session_id,
            )
            if provider is not None:
                # Cloud path: any provider via LiteLLM
                if model_override is not None:
                    from personal_agent.llm_client.litellm_client import LiteLLMClient

                    cloud_client = LiteLLMClient(
                        model_id=model_override.model_id,
                        provider=model_override.provider,
                        max_tokens=model_override.max_tokens,
                        budget_role="entity_extraction",
                    )
                else:
                    from personal_agent.llm_client.factory import get_llm_client_for_key

                    cloud_client = get_llm_client_for_key(
                        entity_extraction_role,
                        budget_role="entity_extraction",
                        mode=binding_mode,
                    )
                log.debug(
                    "entity_extraction_using_cloud",
                    model=eff_model_id,
                    provider=provider,
                    trace_id=trace_id_str,
                )

                # FRE-2030: a call on the owner's Mac ranks as background work and never retries
                # inside the call. Left out, the call would take the rank of the role binding
                # (USER_FACING) and compete with the owner's chat for a slot. The timeout stays
                # the deployment's own (600 s): under load Glimmer is 3 to 4 times slower.
                local_kwargs: dict[str, Any] = (
                    {
                        "priority": InferencePriority.BACKGROUND,
                        "priority_timeout": 60.0,
                        "max_retries": 0,
                    }
                    if local_placement
                    else {}
                )
                cloud_response = await cloud_client.respond(
                    role=ModelRole.ENTITY_EXTRACTION,
                    messages=[{"role": "user", "content": prompt}],
                    system_prompt=_EXTRACTION_SYSTEM_PROMPT,
                    temperature=eff_temperature,
                    reasoning_effort=eff_reasoning_effort,
                    trace_ctx=SystemTraceContext.new("entity_extraction", session_id=session_id),
                    **local_kwargs,
                )
                content = cloud_response["content"]
                model_used = eff_model_id
                # FRE-766: surface per-call usage/cost for the benchmark (eval-only; the
                # sink is None in production). error_class=None marks a clean call so the
                # smoke classifier can tell a provider rejection from a parse/empty miss.
                if call_stats_sink is not None:
                    _usage = dict(cloud_response.get("usage") or {})
                    call_stats_sink.append(
                        {
                            "usage": _usage,
                            "reasoning_tokens": _usage.get("reasoning_tokens"),
                            "cost_usd": cloud_response.get("cost_usd"),
                            "error_class": None,
                        }
                    )
            else:
                # Local SLM path — ADR-0141 D1: the same factory door as the
                # cloud branch above, keyed on the resolved deployment.
                from personal_agent.llm_client.factory import (  # noqa: PLC0415
                    get_llm_client_for_key,
                )

                local_client = get_llm_client_for_key(
                    entity_extraction_role, budget_role="entity_extraction"
                )
                model_role = ModelRole.ENTITY_EXTRACTION

                log.debug(
                    "entity_extraction_calling_local_llm",
                    entity_extraction_role=entity_extraction_role,
                    role=model_role.value,
                    max_tokens=10000,
                    trace_id=trace_id_str,
                )

                # Add system prompt to messages
                messages = [
                    {
                        "role": "system",
                        "content": _EXTRACTION_SYSTEM_PROMPT,
                    },
                    {"role": "user", "content": prompt},
                ]

                try:
                    llm_response = await local_client.respond(
                        role=model_role,
                        messages=messages,
                        system_prompt=None,  # Already in messages
                        tools=None,
                        max_tokens=10000,  # thinking_budget_tokens (≤3000) + JSON response headroom
                        max_retries=0,  # No retries: a timeout means the model is overloaded;
                        # retrying queues more work and blocks consolidation for ~27min
                        timeout_s=float(settings.entity_extraction_timeout_seconds),
                        priority=InferencePriority.BACKGROUND,
                        priority_timeout=60.0,
                        trace_ctx=SystemTraceContext.new(
                            "entity_extraction", session_id=session_id
                        ),
                    )
                except (LLMTimeout, InferenceSlotTimeout) as e:
                    log.warning(
                        "entity_extraction_timeout",
                        error=str(e),
                        error_type=type(e).__name__,
                        timeout_seconds=settings.entity_extraction_timeout_seconds,
                        message="Returning empty entities to avoid blocking consolidation.",
                        trace_id=trace_id_str,
                    )
                    return _default_extraction_result(user_message)

                # LLMResponse is a TypedDict - use dict access
                content = llm_response["content"]
                model_used = entity_extraction_role

                log.debug(
                    "entity_extraction_llm_response_received",
                    model=model_used,
                    response_len=len(content),
                    input_tokens=llm_response.get("usage", {}).get("prompt_tokens"),
                    output_tokens=llm_response.get("usage", {}).get("completion_tokens"),
                    trace_id=trace_id_str,
                )
        finally:
            close_root_span(child_span, child_token, child_cv_tokens)

        if not content:
            log.warning("extraction_empty_response", model=model_used, trace_id=trace_id_str)
            return _default_extraction_result(user_message)

        # Parse JSON response.
        # The adapters layer already strips <think>…</think> blocks before this point,
        # so content here is only the model's actual output (possibly with markdown fences).
        content = content.strip()
        if "```json" in content:
            start = content.find("```json") + 7
            end = content.find("```", start)
            content = content[start:end].strip()
        elif "```" in content:
            start = content.find("```") + 3
            end = content.find("```", start)
            content = content[start:end].strip()

        # Last-resort: find the outermost JSON object if there is surrounding text
        if not content.startswith("{"):
            brace_start = content.find("{")
            if brace_start != -1:
                content = content[brace_start:]

        try:
            result = orjson.loads(content)
        except orjson.JSONDecodeError as e:
            truncated = len(content) > 100 and not content.rstrip().endswith("}")
            log.error(
                "entity_extraction_json_parse_failed",
                error=str(e),
                content_len=len(content),
                likely_truncated=truncated,
                content_preview=content[:200],
                content_tail=content[-100:] if truncated else None,
                trace_id=trace_id_str,
            )
            return _default_extraction_result(user_message)

        entities = _supplement_person_entities_from_user_message(
            user_message,
            list(result.get("entities", [])),
        )
        result["entities"] = entities

        # ADR-0098 D5 + ADR-0115 D1: default entity class/output_kind and stamp
        # provenance on stances/claims. Runs after Person supplementation so
        # supplemented rows also get a class and output_kind.
        _finalize_extraction(
            result,
            trace_id=trace_id,
            session_id=session_id,
            turn_timestamp=turn_timestamp,
            user_message=user_message,
            assistant_response=assistant_response,
        )

        # Extract entity names for convenience
        entity_names = [e.get("name", "") for e in entities if e.get("name")]

        log.info(
            "entity_extraction_completed",
            entities_found=len(entity_names),
            relationships_found=len(result.get("relationships", [])),
            stances_found=len(result.get("stances", [])),
            claims_found=len(result.get("claims", [])),
            facts_found=len(result.get("facts", [])),
            model_used=model_used,
            trace_id=trace_id_str,
        )

        return {
            "summary": result.get("summary", ""),
            "entities": entities,
            "relationships": result.get("relationships", []),
            "entity_names": entity_names,
            "stances": result.get("stances", []),
            "claims": result.get("claims", []),
            "facts": result.get("facts", []),
        }

    except BudgetDenied as e:
        # FRE-307: surface budget pressure as a distinct, structured signal so
        # the auto-tuning monitor (FRE-311) and the Extraction Retry Health
        # Kibana panel can aggregate denial counts. Re-raise so the
        # consolidator records the attempt as outcome="budget_denied" rather
        # than the generic "extraction_returned_fallback" path below.
        log.warning(
            "entity_extraction_failed",
            error=str(e),
            error_type="BudgetDenied",
            trace_id=str(trace_id) if trace_id else None,
            attempt_number=attempt_number,
            denial_reason=e.denial_reason,
            role=e.role,
            cap=str(e.cap),
            spend=str(e.current_spend),
        )
        raise
    except Exception as e:
        # FRE-2030: a local server that did not take the call is not a fault of the capture. The
        # consolidator keeps the capture open and does not count the attempt.
        if local_placement and _is_server_unavailable(e):
            if call_stats_sink is not None:
                call_stats_sink.append(
                    {
                        "usage": {},
                        "reasoning_tokens": None,
                        "cost_usd": None,
                        "error_class": type(e).__name__,
                    }
                )
            log.warning(
                "entity_extraction_unavailable",
                error_type=type(e).__name__,
                trace_id=str(trace_id) if trace_id else None,
                attempt_number=attempt_number,
            )
            raise ExtractionUnavailable(type(e).__name__) from e
        # FRE-766: record the failure class for the eval smoke classifier (eval-only)
        # so a provider/param rejection is distinguished from a parse/empty miss rather
        # than silently scoring as an empty-fallback quality-zero.
        if call_stats_sink is not None:
            call_stats_sink.append(
                {
                    "usage": {},
                    "reasoning_tokens": None,
                    "cost_usd": None,
                    "error_class": type(e).__name__,
                }
            )
        log.error(
            "entity_extraction_failed",
            error=str(e),
            error_type=type(e).__name__,
            trace_id=str(trace_id) if trace_id else None,
            attempt_number=attempt_number,
            denial_reason=None,
            exc_info=True,
        )
        return _default_extraction_result(user_message)


DEFAULT_SUMMARY_CHAR_LIMIT = 400
"""Cap for :func:`default_extraction_summary` (ADR-0125 D5). Re-derived
2026-07-27 against real captures (``agent-captains-captures-*``, N=1864
non-empty user messages): p50=66, p90=151, p99=400 chars — this limit clears
p99, so it is a genuine safety cap rather than the dominant case, unlike the
retired 200-char idiom (p90 alone already exceeded it)."""


def default_extraction_summary(user_message: str) -> str:
    """The ``summary`` value used when extraction fails or has no better summary.

    Shortened-with-a-marker rather than silently clipped (ADR-0125 D5) — a
    consumer (``second_brain/consolidator.py``'s fallback-Turn detection) must
    reconstruct this exact value, so it is a shared function rather than
    duplicated inline logic.

    Args:
        user_message: The user's message.

    Returns:
        ``user_message`` unchanged if it fits :data:`DEFAULT_SUMMARY_CHAR_LIMIT`,
        otherwise its head plus an explicit truncation marker.
    """
    return mark_truncated(user_message, DEFAULT_SUMMARY_CHAR_LIMIT)


def _default_extraction_result(user_message: str) -> dict[str, Any]:
    """Return default extraction result when extraction fails.

    Args:
        user_message: User message

    Returns:
        Default extraction result dict
    """
    return {
        "summary": default_extraction_summary(user_message),
        "entities": [],
        "relationships": [],
        "entity_names": [],
        "stances": [],
        "claims": [],
        "facts": [],
    }
