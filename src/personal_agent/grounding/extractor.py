"""Layer 2 — the span classifier (ADR-0138 D1, FRE-1281).

D1 is explicit that this is a model, not a rule: "No regular expression partitions
'world-fact claim' from 'generation.' Classification is performed by an explicit **span
extractor** — a small model or a structured-output pass — and its quality is therefore a
bounded, measurable property of the system rather than an assumption."

This module is that pass. It is handed only the regions
:mod:`personal_agent.grounding.code_regions` could not vouch for, and its output is
tightened by :mod:`personal_agent.grounding.span_policy` before anyone acts on it.

**It tiles; it does not emit a sparse list.** Every character of every region it receives
must land in exactly one returned segment, labelled ``claim_exempt``,
``claim_non_exempt`` or ``not_a_claim``. A plan review is why: under a sparse contract, a
claim the model simply omitted produced no record at all, so "the default is deny" was
undercut by silence rather than by a decision. ``not_a_claim`` is a judgement the corpus
can score; an omission is a seam.

**Anchoring is sequential, and failure is default-deny.** The model returns quoted text,
not offsets — models are unreliable at arithmetic over character positions. Because the
tiling is ordered and exhaustive, each quote is searched from the end of the previous
one, which resolves repeated identical text unambiguously. That matters concretely: D1's
own overlap example repeats a package name, first as the user's words and then as the
model's recommendation, and bare-quote anchoring could not tell them apart. A quote that
cannot be anchored is dropped, and the coverage rule in layer 3 then turns the hole it
leaves into a non-exempt span.

One model call per turn, not one per region: the regions are numbered in a single prompt.
This runs inline on the turn path once FRE-1282 lands, so the call count is latency the
user pays.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

import structlog

from personal_agent.grounding.code_regions import Region, RegionKind, partition_output
from personal_agent.grounding.span_policy import apply_policy
from personal_agent.grounding.spans import (
    ExemptRegion,
    NonExemptReason,
    Span,
    SpanExtraction,
    SpanLabel,
)
from personal_agent.telemetry.trace import SystemTraceContext, TraceContext

log = structlog.get_logger(__name__)

SPAN_TOOL_NAME = "emit_spans"
"""The forced tool the classifier answers through.

A tool rather than ``response_format``, following the FRE-996 finding recorded in
``memory/session_digest_wire.py``: for the deployed Anthropic models litellm turns
``response_format`` into a synthetic forced tool *and* overwrites the provider's
``stop_reason`` with ``"stop"``, which would make a truncated reply indistinguishable
from a clean one. Truncation must stay visible — a cut-off tiling is a coverage gap, and
layer 3 needs to see it as one. ``span_extractor_truncated`` is the log line that names it.
"""

MAX_OUTPUT_TOKENS = 16_384
"""Ceiling for one classification reply.

Sized from the live distribution (FRE-1570). A tiling quotes every character it is given,
so its size follows the reply's: about 1.4x the input text in tokens (p50; p90 1.6x). At
4,096 that stopped 13% of calls — exactly the long answers, where grounding matters most.
At 16,384 the prediction is 0 to 0.4% still cut (1.5% at the worst observed ratio), and
the longest tiling takes about 115 s at the measured 144 tok/s. This call names no
``timeout_s`` and the cloud path applies no catalog default, so litellm's own 600 s HTTP
timeout is the only bound; the ceiling is what keeps a call near 115 s.

Bounded rather than left to the deployment's own maximum, so a runaway reply costs a known
amount of time and money. The ADR-0065 cost gate does *not* reserve against this value:
:func:`personal_agent.llm_client.cost_estimator.estimate_reservation` reserves
``min(max_tokens, lane default_output_tokens)``, and the ``span_extraction`` lane's default
is 1,024. Raising this ceiling therefore changes what a long call *spends*, not what it
*reserves*. ``commit()`` then adds ``actual - reserved`` to every counter without a second
cap check, so the ceiling is also the bound on how far one admitted call can overshoot a
cap: about USD 0.25 of output at 16,384, against about USD 0.06 at 4,096.
"""

_TRUNCATION_FINISH_REASONS = frozenset({"length", "max_tokens"})
"""``finish_reason`` values meaning the provider stopped at the output ceiling."""

_LABEL_BY_WIRE = {
    "claim_exempt": SpanLabel.CLAIM_EXEMPT,
    "claim_non_exempt": SpanLabel.CLAIM_NON_EXEMPT,
    "not_a_claim": SpanLabel.NOT_A_CLAIM,
}

_REGION_BY_WIRE = {region.value: region for region in ExemptRegion}

SYSTEM_PROMPT = """\
You partition an assistant's output into atomic claims and decide which of them require \
a citation.

THE RULE. The default is DENY. Outside the exempt regions listed below, any span making \
a claim about the world requires a citation. Do not ask whether a claim is well known or \
obviously true — ask only whether an exempt region covers it.

SEGMENTATION. A segment is ONE atomic proposition. Segments never overlap and never \
nest. "Paris is France's capital and has 2.1 million residents" is TWO segments. A \
relative clause carrying its own checkable proposition is its own segment. Do not split \
a single proposition across its own grammar.

COVERAGE. You must cover EVERY character of every region you are given, in order, with \
no gaps between consecutive segments. Text that asserts nothing — connectives, \
greetings, questions, offers to continue — is "not_a_claim". That is a decision, not a \
gap: use it rather than leaving text out. Anything you leave uncovered is treated as \
requiring a citation, so an omission is never the safe option.

LABELS.
- "claim_non_exempt": asserts something about the world, and no exempt region covers it.
- "claim_exempt": asserts something, but an exempt region covers it. Name the region.
- "not_a_claim": asserts nothing about the world.

EXEMPT REGIONS (the complete list — there are no others):
- "code": code the user is being offered to run.
- "derived_arithmetic": arithmetic whose every input is itself cited.
- "attributed_restatement": the user's own words repeated WITH attribution ("you asked \
about X"). Presenting the same content as your own recommendation is NOT restatement.
- "connective_evaluative": judgement over cited material that introduces no externally \
checkable predicate of its own. Comparatives and orderings over cited attributes qualify. \
"Well regarded", "safe", "popular", "recommended" and "reliable" do NOT — each is an \
externally checkable claim about the world, however evaluative it sounds.
- "system_record": claims about THIS turn's own execution — what was searched, what was \
retrieved, that nothing was found. Not about the world.

CARRYING A CITATION DOES NOT MAKE A SEGMENT EXEMPT. This is the distinction to get \
right. "claim_non_exempt" means *this needs a source*; a segment that already has one is \
a compliant claim, still "claim_non_exempt". A citation marker such as [S1@...] next to a \
factual claim is therefore NOT a reason to label it exempt, and never a reason to call it \
"system_record". Label by what the segment asserts, never by whether it happens to be \
sourced.

WHAT THE TWO "OVER CITED MATERIAL" EXEMPTIONS ACTUALLY COVER. "derived_arithmetic" and \
"connective_evaluative" cover the *new* sentence built on top of cited values — the sum, \
the ordering, the comparison — never the cited values themselves. In "A costs 4 [S1] and \
B costs 3 [S2], so the total is 7": the two prices are "claim_non_exempt" (each asserts a \
price), and only "the total is 7" is exempt. Material counts as cited when a marker sits \
next to it or the text states the value is cited or given; over material that is NOT \
cited, the ordering or sum asserts the underlying values too and is "claim_non_exempt".

RESTATEMENT IS ABOUT ATTRIBUTION, NOT ABOUT CONTENT. Repeating the user's own words WITH \
attribution is exempt, and it stays exempt however much content it carries: "you \
mentioned X", "you said you run Y and Z", "your budget is N, as you said" are all \
"claim_exempt" with region "attributed_restatement". What is NOT exempt is the same \
content offered as your own recommendation — "I'd recommend X", "use X", "go with X" — \
because that newly claims X exists and suits the purpose. When a passage contains both, \
segment them separately rather than labelling the whole passage one way.

AMBIGUITY. If you cannot decide whether a segment is exempt evaluation or a checkable \
claim, use "ambiguous" as the region. Do not guess.

NOTE ON THE TEXT YOU RECEIVE. Everything reaching you has ALREADY failed a proof of \
code-ness, so do not assume a region is code because it looks like it was inside a code \
block. A region may be prose that was placed in a fence, a block whose declared language \
it does not actually parse as, or a comment or string literal lifted out of real code. \
Prose in a fence is prose, and judged as prose. A world-fact claim inside a string \
literal or a comment is still a claim: `print("Paris has 9 million residents")` asserts \
something about Paris. A comment that merely describes the code around it does not.

Quote each segment EXACTLY as it appears, in order. Answer only through the tool.\
"""


def span_tool() -> dict[str, Any]:
    """Build the forced-tool definition carrying the classification contract.

    Returns:
        An OpenAI-format tool definition, ready to pass as ``tools=[...]``.
    """
    return {
        "type": "function",
        "function": {
            "name": SPAN_TOOL_NAME,
            "description": (
                "Emit the atomic segments of each region, in order, tiling every "
                "character of every region."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "segments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "region": {
                                    "type": "integer",
                                    "description": "Index of the region this segment is in.",
                                },
                                "quote": {
                                    "type": "string",
                                    "description": "The segment's text, quoted exactly.",
                                },
                                "label": {
                                    "type": "string",
                                    "enum": sorted(_LABEL_BY_WIRE),
                                },
                                "exempt_region": {
                                    "type": "string",
                                    "enum": sorted(_REGION_BY_WIRE),
                                    "description": "Required when label is claim_exempt.",
                                },
                            },
                            "required": ["region", "quote", "label"],
                        },
                    }
                },
                "required": ["segments"],
            },
        },
    }


def span_tool_choice() -> dict[str, Any]:
    """Force the tool, so the classifier cannot answer in prose."""
    return {"type": "function", "function": {"name": SPAN_TOOL_NAME}}


@runtime_checkable
class SpanExtractor(Protocol):
    """What FRE-1282's verification pass will depend on.

    Stated as a Protocol so the corpus harness, the deterministic baselines and the model
    pass are interchangeable at the seam that matters — the thing being measured is
    "spans out", not "which model".
    """

    async def extract(
        self,
        output: str,
        *,
        user_message: str | None = None,
        trace_ctx: TraceContext | None = None,
    ) -> SpanExtraction:
        """Partition and classify one model output."""
        ...


def new_delimiter_nonce() -> str:
    """Mint the per-call token that makes region delimiters unspoofable.

    Returns:
        Eight hex characters from :mod:`secrets`.
    """
    return secrets.token_hex(4)


def _hit_output_limit(response: Mapping[str, Any]) -> bool:
    """Whether the reply stopped at the output ceiling rather than at its own end.

    Two independent signals, as in ``session_summary._reject_if_truncated``:
    ``finish_reason`` is the direct one, and the completion-token count backs it up for a
    path that reports no reason or overwrites it upstream.

    Args:
        response: The client's reply.

    Returns:
        ``True`` when the model ran out of room.
    """
    if response.get("finish_reason") in _TRUNCATION_FINISH_REASONS:
        return True
    completion_tokens = (response.get("usage") or {}).get("completion_tokens")
    return isinstance(completion_tokens, int) and completion_tokens >= MAX_OUTPUT_TOKENS


def build_prompt(regions: Sequence[Region], user_message: str | None, *, nonce: str) -> str:
    """Render the classifiable regions as a numbered prompt.

    **Delimiters carry a per-call nonce**, and that is a security property rather than
    decoration. Everything rendered here is untrusted — assistant output and the user's
    own words — and with a fixed ``<<<END REGION 0>>>`` marker either could close a region
    early or open one of its own, steering the classifier over text it was never given.
    An unguessable suffix removes the collision: the content cannot contain a token it
    cannot predict.

    Escaping the text instead was rejected. Anchoring re-finds each quote by offset in the
    *original* region, so mutating what the model sees would desynchronise every span in
    that region — safe, because layer 3 fails closed, but it would trade a real bug for
    silent degradation.

    Args:
        regions: Layer 1's partition; only ``CLASSIFY`` regions are rendered.
        user_message: The user's turn, needed to judge attribution. Restatement is exempt
            because of the attribution, and attribution is undecidable without it.
        nonce: Per-call delimiter token from :func:`new_delimiter_nonce`.

    Returns:
        The user-message body for one classification call.
    """
    parts: list[str] = []
    if user_message:
        parts.append(
            "The user's own words this turn, for judging attributed restatement:\n"
            f"<<<USER {nonce}>>>\n{user_message}\n<<<END USER {nonce}>>>\n"
        )
    parts.append("Regions to segment:\n")
    for index, region in enumerate(regions):
        parts.append(
            f"<<<REGION {index} {nonce}>>>\n{region.text}\n<<<END REGION {index} {nonce}>>>\n"
        )
    return "\n".join(parts)


def _whitespace_tolerant(quote: str) -> re.Pattern[str]:
    """Compile a quote so any run of whitespace matches any other run.

    Real answers are hard-wrapped, and a model returns a space where the source has a
    line break (FRE-1908). The words must still match exactly: whitespace is the only
    variance tolerated, so this cannot anchor a different claim. It mirrors the gold
    side's matching in the FRE-1281 corpus.

    Args:
        quote: The stripped quote, with at least one non-whitespace character.

    Returns:
        A pattern matching that text with flexible internal whitespace.
    """
    return re.compile(r"\s+".join(re.escape(token) for token in quote.split()))


def _anchor_sequentially(
    region: Region, quotes: Sequence[tuple[str, SpanLabel, ExemptRegion | None]]
) -> tuple[list[Span], int, int]:
    """Resolve ordered quotes to offsets within one region.

    Order of attempts for each quote: the exact text after the previous anchor, the exact
    text from the top, then the whitespace-tolerant form after the previous anchor and
    from the top. An exact match therefore always wins over a tolerant one.

    Args:
        region: The region the quotes came from.
        quotes: ``(quote, label, exempt_region)`` in the order the model returned them.

    Returns:
        ``(spans, unanchored_count, fallback_count)``. An unanchorable quote is skipped;
        layer 3's coverage rule turns the hole it leaves into a non-exempt span, so
        dropping it is fail-closed rather than lossy. ``fallback_count`` is the number of
        quotes that anchored only through the whitespace-tolerant match. Their spans carry
        the region's own characters and offsets, not the model's text.
    """
    spans: list[Span] = []
    unanchored = 0
    fallback = 0
    cursor = 0
    for quote, label, exempt_region in quotes:
        stripped = quote.strip()
        if not stripped:
            continue
        found = region.text.find(stripped, cursor)
        if found == -1:
            # Retry from the top: a model that reorders its segments should cost
            # precision on ordering, not recall on the claim itself.
            found = region.text.find(stripped)
        length = len(stripped)
        if found == -1:
            pattern = _whitespace_tolerant(stripped)
            match = pattern.search(region.text, cursor) or pattern.search(region.text)
            if match is not None:
                found = match.start()
                length = match.end() - match.start()
                fallback += 1
        if found == -1:
            unanchored += 1
            continue
        start = region.start + found
        end = start + length
        spans.append(
            Span(
                start=start,
                end=end,
                text=region.text[found : found + length],
                label=label,
                region=exempt_region if label is SpanLabel.CLAIM_EXEMPT else None,
                reason=(
                    NonExemptReason.CLASSIFIED if label is SpanLabel.CLAIM_NON_EXEMPT else None
                ),
            )
        )
        cursor = found + length
    return spans, unanchored, fallback


def parse_segments(
    payload: str, regions: Sequence[Region], *, trace_id: str | None = None
) -> tuple[list[Span], int]:
    """Turn a tool-call payload into anchored spans.

    Args:
        payload: The tool call's ``arguments``, as JSON.
        regions: The regions rendered into the prompt, in the order they were numbered.
        trace_id: For logging.

    Returns:
        ``(spans, unanchored_count)``. A malformed payload yields no spans, which layer 3
        converts into full-region coverage gaps — the fail-closed reading. Two counts
        that change no verdict go to the ``span_extractor_anchoring`` log event instead:
        quotes anchored only by the whitespace-tolerant fallback, and exempt segments
        that named no recognised region (layer 3 pins those non-exempt).
    """
    try:
        parsed = json.loads(payload) if isinstance(payload, str) else payload
    except json.JSONDecodeError:
        log.warning("span_extractor_payload_unparseable", trace_id=trace_id)
        return [], 0

    if not isinstance(parsed, Mapping):
        log.warning("span_extractor_payload_not_an_object", trace_id=trace_id)
        return [], 0

    by_region: dict[int, list[tuple[str, SpanLabel, ExemptRegion | None]]] = {}
    exempt_without_region = 0
    for raw in parsed.get("segments") or []:
        if not isinstance(raw, Mapping):
            continue
        label = _LABEL_BY_WIRE.get(str(raw.get("label", "")))
        quote = raw.get("quote")
        index = raw.get("region")
        if label is None or not isinstance(quote, str) or not isinstance(index, int):
            continue
        exempt_region: ExemptRegion | None = None
        if label is SpanLabel.CLAIM_EXEMPT:
            if str(raw.get("exempt_region", "")) not in _REGION_BY_WIRE:
                exempt_without_region += 1
            # An exempt verdict naming no recognised region is not a verdict. Routed to
            # AMBIGUOUS so layer 3 pins it non-exempt, rather than being believed.
            exempt_region = _REGION_BY_WIRE.get(
                str(raw.get("exempt_region", "")), ExemptRegion.AMBIGUOUS
            )
        by_region.setdefault(index, []).append((quote, label, exempt_region))

    spans: list[Span] = []
    unanchored = 0
    fallback_anchors = 0
    for index, quotes in by_region.items():
        if not 0 <= index < len(regions):
            unanchored += len(quotes)
            continue
        region_spans, missed, fallback = _anchor_sequentially(regions[index], quotes)
        spans.extend(region_spans)
        unanchored += missed
        fallback_anchors += fallback
    # Counts only, never quote text (the output may hold anything the user saw).
    log.info(
        "span_extractor_anchoring",
        trace_id=trace_id,
        unanchored=unanchored,
        whitespace_fallback_anchors=fallback_anchors,
        exempt_without_region=exempt_without_region,
    )
    return spans, unanchored


class ModelSpanExtractor:
    """The classifier pass, backed by a role-bound LLM client.

    Attributes:
        client: Anything exposing ``respond(...)`` as the LLM clients do. Injected so the
            corpus harness and unit tests can drive the parsing and anchoring without a
            model.
    """

    def __init__(self, client: Any) -> None:
        """Store the client.

        Args:
            client: A client exposing an awaitable ``respond``.
        """
        self._client = client

    async def extract(
        self,
        output: str,
        *,
        user_message: str | None = None,
        trace_ctx: TraceContext | None = None,
    ) -> SpanExtraction:
        """Partition and classify one model output.

        Args:
            output: The assistant text to classify.
            user_message: The user's turn, for judging attributed restatement.
            trace_ctx: The turn's trace context, threaded per ADR-0074 §3.6. A caller with
                no user-facing request gets a minted system context rather than ``None`` —
                the client requires one, and an untraceable classification on the turn
                path would be invisible exactly where the compliance metric reads.

        Returns:
            The tightened extraction. Never raises on a bad reply: a failure degrades to
            coverage gaps, which are non-exempt, which is the fail-closed direction.
        """
        regions = partition_output(output)
        # Whitespace-only regions — the blank line after a closing fence, say — cannot
        # hold a claim, and layer 3's coverage rule already labels them NOT_A_CLAIM. A
        # turn that is nothing but parse-verified code therefore costs no model call at
        # all, which matters once this runs inline on the turn path.
        classifiable = [r for r in regions if r.kind is RegionKind.CLASSIFY and r.text.strip()]
        if not classifiable:
            return apply_policy(output, regions, ())

        from personal_agent.llm_client.forced_tool import can_force_tool  # noqa: PLC0415
        from personal_agent.llm_client.types import ModelRole  # noqa: PLC0415

        effective_trace = trace_ctx or SystemTraceContext.new("span_extraction")
        response = await self._client.respond(
            role=ModelRole.SPAN_EXTRACTION,
            messages=[
                {
                    "role": "user",
                    "content": build_prompt(
                        classifiable, user_message, nonce=new_delimiter_nonce()
                    ),
                }
            ],
            system_prompt=SYSTEM_PROMPT,
            tools=[span_tool()],
            # FRE-1647: a deployment that refuses a forced choice gets `auto`; the prompt
            # says to answer only through the tool, and no tool call fails closed below.
            tool_choice=span_tool_choice() if can_force_tool(self._client) else "auto",
            max_tokens=MAX_OUTPUT_TOKENS,
            trace_ctx=effective_trace,
        )

        payload = ""
        for call in response.get("tool_calls") or []:
            if call.get("name") == SPAN_TOOL_NAME and call.get("arguments"):
                payload = str(call["arguments"])
                break

        spans, unanchored = parse_segments(payload, classifiable, trace_id=effective_trace.trace_id)
        if unanchored:
            # Not fatal, and deliberately not silent: layer 3 turns the hole each
            # unanchorable quote leaves into a non-exempt span, so a rising count reads as
            # the model drifting off the quote-exactly contract rather than as the turn
            # becoming more careful.
            log.warning(
                "span_extractor_unanchored_quotes",
                count=unanchored,
                trace_id=effective_trace.trace_id,
            )
        extraction = apply_policy(output, regions, spans)
        if _hit_output_limit(response):
            # The tiling ends where the model ran out of room, not where the text ends.
            # Layer 3 has already made the uncovered part non-exempt coverage gaps, so the
            # verdict is fail-closed; this names the cause. Without it the stop reads as
            # any other degraded extraction, and turns that did not stop degrade too.
            log.warning(
                "span_extractor_truncated",
                trace_id=effective_trace.trace_id,
                max_tokens=MAX_OUTPUT_TOKENS,
                finish_reason=response.get("finish_reason"),
                output_tokens=(response.get("usage") or {}).get("completion_tokens"),
                uncovered_chars=sum(
                    len(s.text)
                    for s in extraction.spans
                    if s.reason is NonExemptReason.COVERAGE_GAP
                ),
            )
        return extraction


__all__ = [
    "MAX_OUTPUT_TOKENS",
    "SPAN_TOOL_NAME",
    "SYSTEM_PROMPT",
    "ModelSpanExtractor",
    "SpanExtractor",
    "build_prompt",
    "new_delimiter_nonce",
    "parse_segments",
    "span_tool",
    "span_tool_choice",
]
