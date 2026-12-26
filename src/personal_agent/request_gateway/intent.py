"""Stage 4: Intent Classification.

Deterministic (regex + heuristics) classification of user messages
into task types. Evolved from orchestrator/routing.py heuristic_routing().

The LLM is NOT used for classification -- that is the entire point.
Classification drives context assembly, not model selection.
"""

from __future__ import annotations

import re

from personal_agent.request_gateway.types import (
    Complexity,
    IntentResult,
    TaskType,
)

# ---------------------------------------------------------------------------
# Pattern banks -- evolved from orchestrator/routing.py
# ---------------------------------------------------------------------------

_MEMORY_RECALL_PATTERNS: re.Pattern[str] = re.compile(
    r"(?i)"
    # Resumptive reference (eval CP-19-v7): "The tool we discussed earlier — ..."
    r"(?:the\s+\w+\s+(?:we|I)\s+(?:discussed|mentioned|talked\s+about)(?:\s+earlier)?)"
    # Cross-session resumptive phrasing (CP-30): "What was that ... we discussed?"
    r"|(?:what\s+was\s+that\s+[\w\s]{1,80}?\s+(?:we|I)\s+(?:discussed|mentioned|talked\s+about))"
    r"|(?:what\s+(?:have\s+I|did\s+I|topics?\s+have\s+(?:I|we)|things?\s+have\s+I)\s+)"
    r"|(?:do\s+you\s+remember)"
    r"|(?:last\s+time\s+(?:we|I)\s+(?:asked|talked|discussed))"
    r"|(?:have\s+(?:we|I)\s+(?:discussed|talked|spoken))"
    r"|(?:what\s+(?:do\s+you\s+know|did\s+(?:I|we))\s+)"
    r"|(?:recall\s+(?:our|my|the)\s+)"
    # Include did/decide-on variants (CP-31): "What database did we decide on?"
    r"|(?:what\s+(?:(?:have\s+)?(?:I|we)\s+(?:decided|concluded|said)|[\w\s]{1,80}?\s+did\s+(?:I|we)\s+decide\s+on))",
)

_CODING_PATTERNS: re.Pattern[str] = re.compile(
    r"(?i)"
    r"(?:```)"
    r"|(?:(?:def|class|import)\s+\w+|from\s+\w+\s+import)"
    r"|(?:(?:debug|refactor|implement|fix|write|add)\s+(?:the\s+|this\s+|a\s+|an\s+|my\s+|new\s+)?"
    r"(?:code|function|class|module|test|endpoint|route|api|bug|CI|pipeline|failure))"
    r"|(?:traceback|stack\s*trace)"
    r"|(?:\b(?:unit|integration)\s*tests?\b)"
    r"|(?:pull\s*request|PR\s+review|code\s+review)"
    r"|(?:use\s+(?:claude\s+code|codex|copilot|cursor)\s+to\s+)",
)

_CODING_KEYWORDS: tuple[str, ...] = (
    "write a function",
    "code review",
    "unit test",
    "integration test",
    "fix the bug",
    "implement the",
    "add an endpoint",
    "add a new endpoint",
    "use claude code",
    "refactor",
)

# Word-boundary wrapped version of _CODING_KEYWORDS (FRE-1376). A bare substring
# check matched "implement the" inside "implement these"/"implement their" --
# the exact bug that misrouted a research query to DELEGATION. "test"-ending
# keywords get "s?" folded inside the boundary (not a trailing lookahead) so
# "unit test"/"unit tests" both match while "unit testing"/"unit tester" don't.
_CODING_KEYWORD_PATTERN: re.Pattern[str] = re.compile(
    r"(?i)(?:"
    + "|".join(
        rf"\b{re.escape(kw)}s?\b" if kw.endswith("test") else rf"\b{re.escape(kw)}\b"
        for kw in _CODING_KEYWORDS
    )
    + r")"
)

_ANALYSIS_PATTERNS: re.Pattern[str] = re.compile(
    r"(?i)"
    r"(?:(?:analyze|analyse|research|investigate|evaluate|compare)\s+)"
    r"|(?:think\s+step[\s-]*by[\s-]*step)"
    r"|(?:(?:deep|thorough|rigorous|careful)\s+(?:analysis|thinking|review))"
    r"|(?:trade[\s-]*offs?\s+(?:between|of))"
    r"|(?:(?:pros?\s+and\s+cons?|advantages?\s+and\s+disadvantages?))"
    r"|(?:recommend(?:ation)?s?\s+(?:for|on|about))",
)

# Artifact / build intent (FRE-469): "build me an interactive HTML guide",
# "create a dashboard", "generate an HTML page". Routes such requests to
# TOOL_USE via _TOOL_INTENT_PATTERNS below — without it they fall through to
# CONVERSATIONAL, whose tool-iteration budget is capped at 6 vs 25 for tool_use.
# Precedent: FRE-256 _TOOL_INTENT_PATTERNS extension.
# FRE-929: Now also compiled separately to emit artifact_build_intent signal.
_ARTIFACT_BUILD_REGEX_STR: str = (
    r"(?:(?:build|make|create|generate)\s+"
    r"(?:me\s+|us\s+)?(?:an?\s+|the\s+|some\s+)?"
    r"(?:\w+\s+){0,3}?"
    r"(?:guide|web\s*page|web\s*site|page|website|dashboard|chart|graph|"
    r"diagram|artifact|visuali[sz]ation|infographic|mock-?up|prototype|"
    r"widget|report|slide\s*show|presentation|app|html|svg|interactive|"
    # FRE-1999: names that the owner uses for a page. Their verbs are the ones above.
    r"itinerary\b|handbook\b|document\b))"
    # FRE-1999: "write me a guide", "put together a page". The verbs are narrower here than
    # above, and so are the nouns: "write a document" and "write a report" are often answered in
    # the chat, and the late card at the build covers a miss.
    r"|(?:\b(?:write|put\s+together)\s+"
    r"(?:me\s+|us\s+)?(?:an?\s+|the\s+|some\s+)?"
    r"(?:\w+\s+){0,1}?"
    r"(?:guide|web\s*page|page|itinerary|handbook)\b)"
)

_ARTIFACT_BUILD_REGEX: re.Pattern[str] = re.compile(_ARTIFACT_BUILD_REGEX_STR, re.IGNORECASE)

_TOOL_INTENT_PATTERNS: re.Pattern[str] = re.compile(
    r"(?i)"
    r"(?:(?:search|find|look\s*up|grep|glob)\s+(?:for\s+)?)"
    r"|(?:(?:list|show|display)\s+(?:the\s+)?(?:tools?|files?|endpoints?))"
    r"|(?:(?:read|open|view)\s+(?:\w+\s+)*?(?:file|config|log|url|browser))"
    r"|(?:run\s+(?:the\s+)?(?:command|script|test))"
    # Explicit tool invocation
    r"|(?:(?:call|use|invoke|execute|run)\s+(?:the\s+)?(?:\w+\s+)?tool)"
    r"|(?:using\s+the\s+\w+\s+tool)"
    # Explicit tool name mention (native tools registered in tools.yaml)
    r"|(?:\b(?:search_memory|web_search|perplexity_query|get_library_docs|"
    r"read|write|bash|run_python|read_skill|"
    r"create_linear_issue|find_linear_issues|list_linear_projects)\b)"
    # Log/telemetry observation verbs ("see logs", "look at the logs")
    r"|(?:(?:see|look\s+at|read|tail|watch|show\s+me)\s+(?:the\s+|my\s+|your\s+)?"
    r"(?:logs?|errors?|telemetry|traces?|metrics?|events?))"
    # "query the telemetry/logs/metrics/…"
    r"|(?:query\s+(?:the\s+|my\s+|your\s+)?"
    r"(?:telemetry|logs?|elasticsearch|kibana|grafana|neo4j|memory|metrics?|traces?))"
    # Health / status / diagnostics (noun can be any word preceding a health term)
    r"|(?:health\s*check)"
    r"|(?:(?:check|inspect|monitor|diagnose|confirm|verify|report\s+on)\s+"
    r"(?:that\s+)?(?:the\s+|my\s+|your\s+)?\w+\s+(?:is\s+)?"
    r"(?:health(?:y|iness)?|status|errors?|logs?|infra(?:structure)?|performance|services?|reachable|up))"
    r"|(?:(?:check|inspect|monitor|diagnose|report\s+on)\s+"
    r"(?:the\s+|my\s+|your\s+)?(?:health|status|errors?|logs?|infra(?:structure)?|performance|services?))"
    r"|(?:(?:run|do|perform)\s+(?:a\s+)?(?:health|status|diagnostic|infra)\s*(?:check|report|scan)?)"
    # Bare-noun error/log observation — no leading verb (e.g. "errors in elasticsearch")
    r"|(?:\berrors?\s+(?:in|from|within)\s+(?:elasticsearch|kibana|grafana|the\s+logs?|telemetry|traces?))"
    r"|(?:what\s+errors?\s+(?:are\s+)?(?:in|from)\s+(?:the\s+)?(?:logs?|elasticsearch|telemetry))"
    # Artifact / build intent (FRE-469). See _ARTIFACT_BUILD_REGEX_STR above for rationale.
    r"|" + _ARTIFACT_BUILD_REGEX_STR,
)

_SELF_IMPROVE_PATTERNS: re.Pattern[str] = re.compile(
    r"(?i)"
    r"(?:(?:improve|optimize|enhance|change)\s+(?:your|the|my)\s+"
    r"(?:own|architecture|system|memory|routing|performance))"
    r"|(?:captain'?s?\s+log)"
    r"|(?:(?:your|the\s+agent'?s?)\s+(?:proposals?|improvements?|suggestions?))"
    r"|(?:what\s+(?:changes|improvements)\s+(?:would\s+you|have\s+you|do\s+you))"
    r"|(?:(?:propose|suggest)\s+(?:changes?\s+)?to\s+(?:your|the)\s+(?:own\s+)?(?:architecture|system))"
    r"|(?:modify\s+(?:yourself|your\s+own))",
)

_PLANNING_PATTERNS: re.Pattern[str] = re.compile(
    r"(?i)"
    # FRE-2015: "outline" is not here. A request for the outline of a conversation ("build an outline with
    # me", "add this to the outline") is a plain talk turn: it stays with the primary, which holds the
    # tool. A planning route would send it to workers, which never see the outline skill.
    r"(?:(?:plan|roadmap|break\s*down|decompose)\s+)"
    r"|(?:(?:create|write|draft)\s+(?:a\s+)?(?:plan|roadmap|timeline|schedule))"
    r"|(?:(?:next|upcoming)\s+(?:sprint|iteration|phase|steps?))"
    r"|(?:(?:implementation|project)\s+(?:plan|steps|phases?))"
    r"|(?:break\s+(?:this|it)\s+(?:\w+\s+)*?into\s+(?:tasks|steps|pieces))",
)

# ---------------------------------------------------------------------------
# Multi-step action verb detection for complexity estimation
# ---------------------------------------------------------------------------

_ACTION_VERBS: re.Pattern[str] = re.compile(
    r"(?i)\b(?:research|analyze|analyse|compare|draft|write|implement|"
    r"evaluate|investigate|recommend|design|plan|outline|create|build|"
    r"review|assess|benchmark|test|deploy|refactor|optimize)\b",
)

# ---------------------------------------------------------------------------
# Complexity estimation
# ---------------------------------------------------------------------------

_QUESTION_MARK_RE: re.Pattern[str] = re.compile(r"\?")
_SENTENCE_RE: re.Pattern[str] = re.compile(r"[.!?]+")


def _estimate_complexity(message: str, task_type: TaskType) -> Complexity:
    """Estimate task complexity from message properties.

    Heuristics considered:
    - Word count (short = simple, long = moderate/complex)
    - Question count (multiple questions = higher complexity)
    - Sentence count (multi-sentence = moderate+)
    - Action verb count (multiple distinct actions = complex)
    - Task type bias (analysis/planning inherently more complex)

    Args:
        message: The user's message text.
        task_type: Already-classified task type (some types bias complexity).

    Returns:
        Estimated complexity level.
    """
    word_count = len(message.split())
    question_count = len(_QUESTION_MARK_RE.findall(message))
    sentence_count = max(1, len(_SENTENCE_RE.split(message)))
    action_verb_count = len(_ACTION_VERBS.findall(message))

    # Short simple messages
    if word_count < 15 and question_count <= 1 and action_verb_count <= 1:
        return Complexity.SIMPLE

    # Multiple questions suggest moderate+
    if question_count >= 3:
        return Complexity.COMPLEX

    # Multiple action verbs in analysis/planning = complex multi-step request
    if action_verb_count >= 3 and task_type in (
        TaskType.ANALYSIS,
        TaskType.PLANNING,
        TaskType.DELEGATION,
    ):
        return Complexity.COMPLEX

    # Long messages with analysis intent
    if word_count > 100 and task_type in (TaskType.ANALYSIS, TaskType.PLANNING):
        return Complexity.COMPLEX

    # Medium messages or multi-sentence
    if word_count > 40 or sentence_count > 3 or question_count >= 2:
        return Complexity.MODERATE

    # Multi-verb tasks that did not hit the >= 3 threshold
    if action_verb_count >= 2:
        return Complexity.MODERATE

    return Complexity.SIMPLE


# ---------------------------------------------------------------------------
# Main classification
# ---------------------------------------------------------------------------


def classify_intent(user_message: str) -> IntentResult:
    """Classify user message into a task type with complexity estimate.

    Deterministic classification using regex patterns and heuristics.
    No LLM call. This is Stage 4 of the gateway pipeline.

    Priority order (first match wins):
    1. Memory recall (highest priority -- specific intent)
    2. Self-improvement (agent self-referential)
    3. Coding (maps to DELEGATION; the primary handles it, FRE-1385)
    4. Planning
    5. Analysis/reasoning
    6. Tool use
    7. Conversational (default)

    Args:
        user_message: The raw user message text.

    Returns:
        IntentResult with task type, complexity, confidence, and signals.
    """
    signals: list[str] = []

    # 1. Memory recall
    if _MEMORY_RECALL_PATTERNS.search(user_message):
        signals.append("memory_recall_pattern")
        task_type = TaskType.MEMORY_RECALL
        confidence = 0.9
        complexity = _estimate_complexity(user_message, task_type)
        return IntentResult(
            task_type=task_type,
            complexity=complexity,
            confidence=confidence,
            signals=signals,
        )

    # 2. Self-improvement
    if _SELF_IMPROVE_PATTERNS.search(user_message):
        signals.append("self_improve_pattern")
        task_type = TaskType.SELF_IMPROVE
        confidence = 0.85
        complexity = _estimate_complexity(user_message, task_type)
        return IntentResult(
            task_type=task_type,
            complexity=complexity,
            confidence=confidence,
            signals=signals,
        )

    # 3. Coding -> DELEGATION (stays SINGLE with the primary, FRE-1869)
    if _CODING_PATTERNS.search(user_message) or _CODING_KEYWORD_PATTERN.search(user_message):
        signals.append("coding_pattern")
        task_type = TaskType.DELEGATION
        confidence = 0.85
        complexity = _estimate_complexity(user_message, task_type)
        return IntentResult(
            task_type=task_type,
            complexity=complexity,
            confidence=confidence,
            signals=signals,
        )

    # 4. Planning
    if _PLANNING_PATTERNS.search(user_message):
        signals.append("planning_pattern")
        task_type = TaskType.PLANNING
        confidence = 0.8
        complexity = _estimate_complexity(user_message, task_type)
        return IntentResult(
            task_type=task_type,
            complexity=complexity,
            confidence=confidence,
            signals=signals,
        )

    # 5. Analysis / reasoning
    if _ANALYSIS_PATTERNS.search(user_message):
        signals.append("analysis_pattern")
        task_type = TaskType.ANALYSIS
        confidence = 0.8
        complexity = _estimate_complexity(user_message, task_type)
        return IntentResult(
            task_type=task_type,
            complexity=complexity,
            confidence=confidence,
            signals=signals,
        )

    # 6. Tool use
    if _TOOL_INTENT_PATTERNS.search(user_message):
        # FRE-929: Check for artifact_build_intent separately to emit distinct signal.
        # The artifact-build regex is still in the union (unchanged), but we now
        # also emit this signal when it matches for better observability.
        if _ARTIFACT_BUILD_REGEX.search(user_message):
            signals.append("artifact_build_intent")
        signals.append("tool_intent_pattern")
        task_type = TaskType.TOOL_USE
        confidence = 0.8
        complexity = _estimate_complexity(user_message, task_type)
        return IntentResult(
            task_type=task_type,
            complexity=complexity,
            confidence=confidence,
            signals=signals,
        )

    # 7. Default: conversational
    signals.append("no_special_patterns")
    task_type = TaskType.CONVERSATIONAL
    complexity = _estimate_complexity(user_message, task_type)
    return IntentResult(
        task_type=task_type,
        complexity=complexity,
        confidence=0.7,
        signals=signals,
    )
