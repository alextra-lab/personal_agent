"""Citation output format and turn-scoped resolution (ADR-0138 D1 and D3(a), FRE-1280).

ADR-0138 D1 requires that citation binding be **explicit by construction**: each
non-exempt span carries its own adjacent marker, and binding is never inferred from
proximity, clause or sentence boundaries. ``Ortiz [S1] is better than Nardin [S2]``,
never ``Ortiz is better than Nardin [S1]`` leaving it ambiguous which source covers what.

The binding rule, stated once so nothing downstream has to infer it:

    **A marker binds the contiguous text from the end of the previous marker (or the
    start of the text) up to its own opening bracket, whitespace trimmed.**

**What this module deliberately does not do.** It reports the binding the *format*
expresses. It does not decide whether a region of text was an assertion requiring a
citation — that is span extraction, which D1 requires to be "a named component, not a
regex" with measured recall and precision (FRE-1281, AC-7). So unmarked text is reported
as a neutral :class:`UncitedRegion` rather than as a violation: an earlier draft called it
an ``UNBOUND_SPAN``, which asserts a classification this module cannot perform.

For the same reason ``Paris is France's capital and has 2.1 million residents [S1]``
parses as **one** bound region. That parse is deterministic rather than ambiguous, but it
is *under-segmented* — two atomic propositions share one marker. Segmentation into atomic
claims is the extractor's job, and it runs before this format check in the finished
pipeline.

Resolution against the turn's registry lives here because D3(a) is this ticket's
requirement; deciding what to *do* about a citation that fails to resolve — block, retry,
refuse — is D4 and belongs to FRE-1282. Hence :func:`resolve_citations` reports an
outcome and never raises or blocks.
"""

from __future__ import annotations

import re
from enum import StrEnum
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

from personal_agent.grounding.source_registry import (
    IDENTIFIER_DIGEST_CHARS,
    RegisteredSource,
    SourceRegistry,
)

CITATION_MARKER_PATTERN = re.compile(rf"\[(S\d+@[0-9a-f]{{{IDENTIFIER_DIGEST_CHARS}}})\]")
"""The one citation marker form the contract recognises — ``[S1@a3f91c2b7d]``.

Built from :data:`~personal_agent.grounding.source_registry.IDENTIFIER_DIGEST_CHARS` so
the format and the registry that mints identifiers cannot drift apart. Bracketed text that
is not a well-formed identifier is ordinary prose, not a malformed citation: treating
``[see below]`` as a broken marker would manufacture violations out of normal writing.

**One exception, and only on the delivery path (FRE-1873).** ``[S31@11319d1ee56]`` has the
shape of an identifier with a hex run of the wrong length, which only a model that copied
an identifier badly writes. Prose does not look like that. It is a *broken marker*:
:func:`strip_citation_markers` and :func:`link_citation_markers` remove it, or link it
when the registry proves which source it meant. This pattern, and so the parse and the
violation count, still match the exact form only.
"""

_GROUP_SEPARATOR = r"[ \t]*[,;][ \t]*"

CITATION_GROUP_PATTERN = re.compile(
    rf"\[(S\d+@[0-9a-f]{{{IDENTIFIER_DIGEST_CHARS}}}"
    rf"(?:{_GROUP_SEPARATOR}S\d+@[0-9a-f]{{{IDENTIFIER_DIGEST_CHARS}}})*)\]"
)
"""One bracket holding one or more exact markers — ``[S1@a3f91c2b7d4e6f80, S2@0123456789abcdef]``.

FRE-1932: the model sometimes cites two sources for one claim inside one bracket, separated
by a comma or a semicolon. Group 1 is the text between the brackets, and
:data:`_IDENTIFIER_PATTERN` finds each identifier in it. A bracket with one marker is the
degenerate case, so this pattern matches everything :data:`CITATION_MARKER_PATTERN` does.
"""

_IDENTIFIER_PATTERN = re.compile(rf"S\d+@[0-9a-f]{{{IDENTIFIER_DIGEST_CHARS}}}")

_WORD_PATTERN = re.compile(r"\w")

BROKEN_MARKER_HEX_MIN = 4
BROKEN_MARKER_HEX_MAX = 32
"""The hex lengths a wrong-length marker may have and still count as a broken marker.

Below the minimum a prefix match proves nothing and ``[S1@ab]`` is likelier to be prose
(a handle, an address); above the maximum the text is not a mangled identifier.
"""

_BROKEN_ITEM = rf"S\d+@[0-9a-f]{{{BROKEN_MARKER_HEX_MIN},{BROKEN_MARKER_HEX_MAX}}}"

_MARKER_WITH_LEADING_SPACE = re.compile(
    rf"[ \t]?\[{_BROKEN_ITEM}(?:{_GROUP_SEPARATOR}{_BROKEN_ITEM})*\]"
)
"""A bracket of markers, exact or broken, together with the one space that introduced it.

Taking the space with the bracket is what lets ``residents [S1@…].`` become ``residents.``
without any global whitespace pass — see :func:`strip_citation_markers` for why a global
pass is not an option. A bracket may hold several markers (FRE-1932); a space inside the
bracket goes with it, and the one before it is taken once.
"""

_MARKER_WITH_LEADING_SPACE_CAPTURED = re.compile(
    rf"[ \t]?\[({_BROKEN_ITEM}(?:{_GROUP_SEPARATOR}{_BROKEN_ITEM})*)\]"
)
""":data:`_MARKER_WITH_LEADING_SPACE`, capturing the bracket's content for linking."""

_ITEM_CAPTURED = re.compile(
    rf"S(\d+)@([0-9a-f]{{{BROKEN_MARKER_HEX_MIN},{BROKEN_MARKER_HEX_MAX}}})"
)
"""One marker inside a bracket: index and hex run."""


class CitationViolationKind(StrEnum):
    """Format violations decidable from the output alone.

    Only one member today, and deliberately so: every other candidate — "this span needed
    a citation", "this source does not support the claim" — requires a classifier or a
    fetch, and belongs to FRE-1281 and FRE-1282 respectively. A violation here is one that
    the *format* proves.
    """

    MULTIPLY_BOUND = "multiply_bound"


class CitedSpan(BaseModel):
    """One region of text bound to one citation identifier.

    Attributes:
        text: The bound text, whitespace-trimmed.
        identifier: The identifier from the marker that binds it, without brackets.
        start: Offset of ``text`` in the parsed output.
        end: End offset, exclusive, so ``output[start:end] == text``.
    """

    model_config = ConfigDict(frozen=True)

    text: str
    identifier: str
    start: int
    end: int


class UncitedRegion(BaseModel):
    """Text carrying no citation marker — an observation, not a verdict.

    Whether the region *required* a citation is span extraction's call (FRE-1281). This
    states only what the format shows.

    Attributes:
        text: The unmarked text, whitespace-trimmed.
        start: Offset in the parsed output.
        end: End offset, exclusive.
    """

    model_config = ConfigDict(frozen=True)

    text: str
    start: int
    end: int


class CitationViolation(BaseModel):
    """One format violation, with the marker that caused it.

    Attributes:
        kind: Which violation.
        identifier: The offending marker's identifier.
        start: Offset of the marker in the parsed output.
        end: End offset, exclusive.
    """

    model_config = ConfigDict(frozen=True)

    kind: CitationViolationKind
    identifier: str
    start: int
    end: int


class CitationParse(BaseModel):
    """What the citation format expresses about one piece of model output.

    Attributes:
        spans: Every marker-bound region, in output order.
        uncited_regions: Every region carrying no marker, in output order.
        violations: Format violations proved by the output itself.
    """

    model_config = ConfigDict(frozen=True)

    spans: tuple[CitedSpan, ...] = ()
    uncited_regions: tuple[UncitedRegion, ...] = ()
    violations: tuple[CitationViolation, ...] = ()


class SpanResolution(BaseModel):
    """One span's citation resolved against this turn's registry (D3(a)).

    Attributes:
        span: The cited span.
        source: The source it resolves to, or None when this turn registered none under
            that identifier — a stale identifier from a previous turn, or an invented one.
    """

    model_config = ConfigDict(frozen=True)

    span: CitedSpan
    source: RegisteredSource | None

    @property
    def resolved(self) -> bool:
        """Whether the citation resolved to a source present in this turn's registry."""
        return self.source is not None


def _carries_words(text: str) -> bool:
    """Whether ``text`` holds any word character.

    Punctuation and whitespace between a marker and the next one — a full stop closing the
    sentence the marker just cited — is not content and must not be reported as either an
    uncited region or a multiply-bound span.

    Args:
        text: Candidate region.

    Returns:
        True when at least one word character is present.
    """
    return _WORD_PATTERN.search(text) is not None


def parse_citations(text: str) -> CitationParse:
    """Parse citation markers out of model output and report what they bind.

    Args:
        text: The model's output for one turn.

    Returns:
        The spans each marker binds, the regions no marker binds, and any format
        violation the output itself proves.
    """
    spans: list[CitedSpan] = []
    uncited: list[UncitedRegion] = []
    violations: list[CitationViolation] = []

    cursor = 0
    for match in CITATION_GROUP_PATTERN.finditer(text):
        # A bracket may hold several markers (FRE-1932). Each is a citation of the same
        # region, so none of them is multiply bound by the others.
        identifiers = _IDENTIFIER_PATTERN.findall(match.group(1))
        region = text[cursor : match.start()]
        stripped = region.strip()

        if not _carries_words(stripped):
            # Nothing of its own to bind: an adjacent second marker re-cites the previous
            # span, which D1 rules a format violation rather than a second citation.
            violations.extend(
                CitationViolation(
                    kind=CitationViolationKind.MULTIPLY_BOUND,
                    identifier=identifier,
                    start=match.start(),
                    end=match.end(),
                )
                for identifier in identifiers
            )
        else:
            start = cursor + (len(region) - len(region.lstrip()))
            spans.extend(
                CitedSpan(
                    text=stripped,
                    identifier=identifier,
                    start=start,
                    end=start + len(stripped),
                )
                for identifier in identifiers
            )
        cursor = match.end()

    tail = text[cursor:]
    stripped_tail = tail.strip()
    if _carries_words(stripped_tail):
        start = cursor + (len(tail) - len(tail.lstrip()))
        uncited.append(
            UncitedRegion(text=stripped_tail, start=start, end=start + len(stripped_tail))
        )

    return CitationParse(
        spans=tuple(spans),
        uncited_regions=tuple(uncited),
        violations=tuple(violations),
    )


def strip_citation_markers(text: str) -> str:
    r"""Remove every citation marker from text, leaving the prose intact.

    A marker is an artifact of the **verification protocol**, not content. Once
    verification has consumed it, carrying it further is pure leakage — and the leak has
    two mouths, both of which this closes at one point (FRE-1282):

    - **The reader.** FRE-1283 instructs the model to emit markers and FRE-1296 renders
      real identifiers for it to copy, so without a strip the user receives raw
      ``[S1@a3f91c2b7d4e6f80]`` in the reply.
    - **Storage, and through it recall.** ``captains_log/capture.py`` persists the
      delivered reply as ``assistant_response``, and entity extraction reads captures. A
      marker surviving into an entity description would be re-injected by a later turn's
      recall, where — identifiers being turn-scoped by construction (D3(a)) — it would
      resolve to nothing and manufacture a D4 refusal on a turn that did nothing wrong.

    **The repair is local to each marker, and that is a correctness requirement rather
    than a nicety.** A first version tidied globally — collapse runs of spaces, strip each
    line's trailing whitespace — and a security review reproduced what that does to a reply
    containing code::

        "def f():\n    if x:\n        return 1"  ->  "def f():\n if x:\n return 1"

    Every indented code block, nested list and two-space hard break in every reply, in
    every mode, since this runs unconditionally. Whitespace is content in Markdown, so the
    only safe edit is the one the marker itself made necessary: the single space that used
    to separate the prose from the marker goes with it, and nothing else is touched.

    Args:
        text: Model output, possibly carrying markers.

    Returns:
        The same text with every well-formed marker removed, and every broken marker too
        (FRE-1873: ``[S<n>@<hex>]`` with a hex run of the wrong length). Other bracketed
        text is ordinary prose and is left alone, for the same reason
        :data:`CITATION_MARKER_PATTERN` does not match it.
    """
    return _MARKER_WITH_LEADING_SPACE.sub("", text)


_LINKABLE_HOST = re.compile(r"[a-z0-9.-]+")
"""The host characters a link label may hold — plain ASCII DNS names only.

The host becomes Markdown link text, so a character outside this set (a ``[``, a ``]``, an
IPv6 literal, a Unicode homoglyph) is refused rather than escaped.
"""

_UNSAFE_URL_CHARS = re.compile(r"[\s<>\x00-\x1f\x7f]")
"""Characters that cannot sit inside a ``<…>`` CommonMark link destination."""


def _markdown_link(url: str) -> str | None:
    r"""Return ``[host](<url>)`` for a safe web URL, or None when ``url`` is not one.

    Args:
        url: A registered source's referent.

    Returns:
        The Markdown link, or None when the scheme is not ``http``/``https``, the host is not
        a plain DNS name, the URL carries a user name or password, or the URL holds
        whitespace, a control character, ``<`` or ``>``. An IPv6 literal or a Unicode host
        is therefore stripped rather than linked.
        ``|`` and ``\\`` are percent-encoded: GFM splits a table cell on ``|`` even inside a
        link, and a backslash is an escape inside the destination.
    """
    if _UNSAFE_URL_CHARS.search(url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host or not _LINKABLE_HOST.fullmatch(host):
        return None
    if parts.username is not None or parts.password is not None:
        # A credential in a URL is never put in front of the reader as a link.
        return None
    label = host.removeprefix("www.")
    destination = url.replace("\\", "%5C").replace("|", "%7C")
    return f"[{label}](<{destination}>)"


def _resolve_broken_marker(
    registry: SourceRegistry, index: str, digest: str
) -> RegisteredSource | None:
    """Resolve a wrong-length marker to the one source it provably meant (FRE-1873).

    Both halves must hold: the source's ordinal is ``index`` and one of the two hex runs is
    a prefix of the other. The index alone is never enough, because a model that mangles the
    digest may also have the wrong ordinal, and a link to the wrong page is worse than none.
    ``index`` is compared as text, so ``S031`` does not name source 31.

    Args:
        registry: This turn's registry.
        index: The digits after ``S``.
        digest: The hex run after ``@``, whose length is not :data:`IDENTIFIER_DIGEST_CHARS`.

    Returns:
        The source, or None when this turn registered none that matches.
    """
    prefix = f"S{index}@"
    for source in registry.sources():
        if not source.identifier.startswith(prefix):
            continue
        minted = source.identifier.removeprefix(prefix)
        if minted.startswith(digest) or digest.startswith(minted):
            return source
        return None
    return None


class MalformedMarker(BaseModel):
    """A broken marker found in model output (FRE-1873).

    Attributes:
        text: The marker without brackets. Used to count each marker once; never logged.
        index: The digits after ``S``.
        hex_length: Length of the hex run, which is not :data:`IDENTIFIER_DIGEST_CHARS`.
    """

    model_config = ConfigDict(frozen=True)

    text: str
    index: str
    hex_length: int


def find_malformed_markers(text: str) -> tuple[MalformedMarker, ...]:
    """Return every broken marker in ``text``, in output order.

    Args:
        text: Model output, markers intact.

    Returns:
        One entry per occurrence of ``[S<n>@<hex>]`` whose hex run has a length other than
        :data:`IDENTIFIER_DIGEST_CHARS` and within the broken-marker range.
    """
    return tuple(
        MalformedMarker(text=item.group(0), index=item.group(1), hex_length=len(item.group(2)))
        for bracket in _MARKER_WITH_LEADING_SPACE_CAPTURED.finditer(text)
        for item in _ITEM_CAPTURED.finditer(bracket.group(1))
        if len(item.group(2)) != IDENTIFIER_DIGEST_CHARS
    )


def link_citation_markers(text: str, registry: SourceRegistry) -> str:
    """Turn each marker that resolves to a real web source into a link, and strip the rest.

    Owner decision, FRE-442 (2026-10-23): a marker becomes a link when it resolves in this
    turn's registry (D3(a)) to a source that has a web URL as its referent. Registration
    already applied D2 admissibility, so a resolved source is one the turn really retrieved.
    The link shows where a claim came from. It does not certify the claim: verification
    outcomes are recorded apart and are not consulted here.

    A broken marker (wrong hex length) links only when :func:`_resolve_broken_marker` proves
    which source it meant (FRE-1873).

    Every other marker — one this turn never minted, or one whose source has no referent
    (a memory node, the user's words, a ``web_search`` result set) — is removed exactly as
    :func:`strip_citation_markers` removes it. The repair stays local to each marker for the
    reason that function gives.

    Args:
        text: Model output, possibly carrying markers.
        registry: This turn's registry.

    Returns:
        The text with each resolvable web marker replaced by `` ([host](<url>))`` and every
        other marker removed.
    """

    def _link_for(item: re.Match[str]) -> str:
        index, digest = item.group(1), item.group(2)
        if len(digest) == IDENTIFIER_DIGEST_CHARS:
            source = registry.resolve(f"S{index}@{digest}")
        else:
            source = _resolve_broken_marker(registry, index, digest)
        if source is None or source.referent is None:
            return ""
        link = _markdown_link(source.referent)
        return f" ({link})" if link is not None else ""

    def _replace(match: re.Match[str]) -> str:
        # One bracket may hold several markers (FRE-1932): each is treated as if written
        # alone, so the result is one link per marker that resolves and nothing for the rest.
        return "".join(_link_for(item) for item in _ITEM_CAPTURED.finditer(match.group(1)))

    return _MARKER_WITH_LEADING_SPACE_CAPTURED.sub(_replace, text)


_NEAR_MISS_CANDIDATE_PATTERN = re.compile(r"\[[^\]]*@[^\]]*\]")
"""A bracketed, ``@``-bearing span — the shape a citation marker takes when malformed.

Only ``]`` is excluded from the character classes, not ``[``. Excluding both would let a
malformed marker carrying a nested ``[`` before its digest (``[S1@[0123]]``) match
nothing at all, since the class could not cross the inner bracket either — the exact gap
an ADR-0139 D1 plan review caught. Excluding only ``]`` still bounds each candidate to
"the next ``]`` after this ``[``", so two adjacent well-formed markers are scanned as two
independent candidates rather than conflated into one run. A bracket that holds several
exact markers is one candidate, and :data:`CITATION_GROUP_PATTERN` accepts it (FRE-1932).
"""


def count_near_miss_markers(text: str) -> int:
    """Count citation-shaped strings that fail the well-formed marker pattern.

    ADR-0139 D1's near-miss signal: a candidate that is citation-shaped — bracketed,
    containing ``@`` — but does not match :data:`CITATION_MARKER_PATTERN`. FRE-1327's
    ``[S@bash-tempo-trace-dba5b2]`` is the worked case: it fails on ordinal, hex and
    length, so it scores as an ordinary no-source outcome today, indistinguishable from
    not trying to cite at all.

    Deliberately narrow, and deliberately does not resolve a candidate against the
    registry: resolution on registry-minted attributes only is D7's job (FRE-1355), kept
    separate so a near-miss can never be rescued into a citation by construction.

    Args:
        text: The model's output for one turn, markers intact.

    Returns:
        How many candidates failed the well-formed pattern.
    """
    return sum(
        1
        for candidate in _NEAR_MISS_CANDIDATE_PATTERN.findall(text)
        if not CITATION_GROUP_PATTERN.fullmatch(candidate)
    )


def resolve_citations(parse: CitationParse, registry: SourceRegistry) -> tuple[SpanResolution, ...]:
    """Resolve each parsed span's citation against this turn's registry (D3(a)).

    Reports; never blocks. A citation that does not resolve is a fact about the turn, and
    what follows from it — block, retry with forced retrieval, or the explicit no-source
    statement — is D4 and lands with FRE-1282.

    Args:
        parse: The output of :func:`parse_citations`.
        registry: This turn's registry. Resolution is scoped to it by construction, so a
            valid identifier from a previous turn resolves to nothing.

    Returns:
        One resolution per span, in output order.
    """
    return tuple(
        SpanResolution(span=span, source=registry.resolve(span.identifier)) for span in parse.spans
    )
