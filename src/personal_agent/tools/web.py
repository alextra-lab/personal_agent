"""Native web search tool: Exa and Brave LLM Context, called directly (FRE-1766).

``web_search`` sends each query to both providers in parallel and merges the results here.
Both are paid, third-party APIs: each search bills both vendors and sends them the query text.
It used to go through a self-hosted metasearch proxy (ADR-0034), removed by FRE-1763.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NoReturn
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import SecretStr

from personal_agent.config import settings
from personal_agent.llm_client.cost_tracker import record_vendor_cost
from personal_agent.security import create_guarded_http_client
from personal_agent.telemetry import TraceContext, get_logger
from personal_agent.tools import web_search_alerts
from personal_agent.tools.contract import ToolError, error_codes, render_json, result_tokens
from personal_agent.tools.types import ToolDefinition, ToolParameter

log = get_logger(__name__)

WebSearchCode = Literal["missing_query", "search_unavailable", "bad_query"]


class WebSearchError(ToolError[WebSearchCode]):
    """A ``web_search`` failure (ADR-0156 D6.1)."""


#: FRE-2036: the paragraph of the tool text about the size option, for a primary whose reading
#: speed is not known. It claims no speed. ``SIZE_TEXT_GLIMMER`` replaces it for Glimmer.
SIZE_TEXT = (
    "\n\nSize: 'brief' (default) returns short excerpts. 'full' returns longer excerpts, and "
    "each full search makes the person wait longer. Use 'full' in two cases only: the person asks "
    "you to look deeper, in detail or thoroughly, or a brief result showed the right page but not "
    "the detail you need. At most two full searches run for one question."
)

#: FRE-2036: the paragraph for Glimmer, word for word as tested on 2026-12-31 (the first step of 20
#: questions: 0 full of 43 searches with no ``size`` in the older calls). The numbers are Glimmer's
#: reading speed on the local server. No other model gets them.
SIZE_TEXT_GLIMMER = (
    "\n\nSize: 'brief' (default) returns short excerpts. 'full' returns longer excerpts. Why brief "
    "is the default: you read new text slowly, about 375 tokens a second. A full search adds about "
    "10,000 tokens, so each one makes the person wait about 25 seconds longer, and three make it "
    "more than a minute. In a blind test, answers from brief results were as good as answers from "
    "full results. Use 'full' in two cases only: the person asks you to look deeper, in detail or "
    "thoroughly, or a brief result showed the right page but not the detail you need. At most two "
    "full searches run for one question."
)

#: The example of the tested text. A helper has no ``size``, so its text leaves the example out.
SIZE_EXAMPLE = ', web_search(query="average monthly rainfall Lyon table", size="full")'

_SIZE_PARAMETER_TEXT = (
    "How much text each result carries. 'brief' (default): short excerpts. "
    "'full': longer excerpts, for when brief ones miss the detail you need."
)

#: FRE-2036: the most full searches of one turn. A further one runs brief.
MAX_FULL_SEARCHES_PER_TURN = 2

_DOWNGRADE_NOTE = (
    "This search ran brief, not full: at most two full searches run for one question, and this "
    "question has had two."
)

web_search_tool = ToolDefinition(
    result_retention="session",  # FRE-1990
    name="web_search",
    description=(
        "Search the live web when you need a fact about the real world that you are not "
        "certain of from training data — a specific brand, product, shop, price, current "
        "name, or availability. Returns titles, URLs and page excerpts. Each search goes to "
        "two search APIs at once, Exa and Brave, and their results are merged; both are "
        "third-party vendors that see the query text, and each search is paid. "
        "Excerpts keep the page's line breaks and markdown tables. "
        "A question about the world goes here, not to search_memory (what this system already "
        "knows) or recall_personal_history (the user's own past conversations). Naming a "
        "brand, product or shop without a result behind it is a guess, even when the question "
        "names it. Do not use it for arithmetic or reasoning that needs no outside fact. "
        "To read a page whose URL you have, use fetch_url. For a weather forecast or "
        "current conditions, use the weather tool, not this one."
        "\n\nCategories: general (default), news, it, science. 'news' searches recent news "
        "(past week). 'it' searches developer sites (GitHub, Stack Overflow, MDN, Hugging "
        "Face, Docker Hub). 'science' searches research sites (arXiv, PubMed, Semantic "
        "Scholar, Crossref, OpenAlex). Any other value searches the general web."
        f"{SIZE_TEXT}"
        "\n\nIf one of the two providers fails, the result carries 'degraded_retrieval': "
        "true, names the failed provider in 'failed_providers', and adds a "
        "'retrieval_warning' — treat such a result set with more caution than a normal result."
        '\n\nExamples: web_search(query="best tinned tuna brand France supermarket"), '
        f'web_search(query="asyncio TaskGroup cancel", categories="it"){SIZE_EXAMPLE}.'
    ),
    category="network",
    parameters=[
        ToolParameter(
            name="query",
            type="string",
            description="Search query text.",
            required=True,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="categories",
            type="string",
            description=(
                "Search category. Options: general (default), news (past week), "
                "it (developer sites), science (research sites). Any other value searches "
                "the general web."
            ),
            required=False,
            default=None,
            json_schema=None,
        ),
        ToolParameter(
            name="size",
            type="string",
            description=_SIZE_PARAMETER_TEXT,
            required=False,
            default=None,
            # The schema that was tested (FRE-2036): the registry sends ``json_schema`` as it is.
            json_schema={
                "type": "string",
                "enum": ["brief", "full"],
                "description": _SIZE_PARAMETER_TEXT,
            },
        ),
        ToolParameter(
            name="time_range",
            type="string",
            description=(
                "Filter results by time. "
                "Options: 'day', 'week', 'month', 'year'. "
                "Omit for no time filter."
            ),
            required=False,
            default=None,
            json_schema=None,
        ),
    ],
    risk_level="low",
    allowed_modes=["NORMAL", "ALERT", "DEGRADED"],
    requires_approval=False,
    requires_sandbox=False,
    timeout_seconds=15,
    error_codes=error_codes(WebSearchError),
    # FRE-1766: a recorded size='full' search (24 merged pages, markdown tables) measured 19,245
    # result tokens, and Exa returned up to 5,757 characters for a 2,000-character highlight limit.
    # The contract ceiling leaves headroom above that; brief stays far below. A full search for
    # recent things never meets the cut of the contract: ``web_search_executor`` drops its oldest
    # results first (FRE-2036).
    max_result_tokens=25_000,
    truncation_next_action="Call web_search again with a narrower query.",
)


def _edit_web_search(
    definitions: Sequence[dict[str, Any]],
    edit: Callable[[dict[str, Any], dict[str, Any]], None],
) -> list[dict[str, Any]]:
    """Return copies of tool definitions in which ``edit`` changed the ``web_search`` one.

    Args:
        definitions: Tool definitions in OpenAI format. Never changed.
        edit: Called with a copy of the function body and a copy of its ``properties``.

    Returns:
        A new list. A definition of another tool is the same object.
    """
    out: list[dict[str, Any]] = []
    for definition in definitions:
        function = definition.get("function")
        if not isinstance(function, dict) or function.get("name") != web_search_tool.name:
            out.append(dict(definition))
            continue
        body = dict(function)
        parameters = dict(body.get("parameters") or {})
        properties = dict(parameters.get("properties") or {})
        edit(body, properties)
        parameters["properties"] = properties
        body["parameters"] = parameters
        out.append({**definition, "function": body})
    return out


def with_glimmer_size_text(
    definitions: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Give the ``web_search`` definition the size paragraph that is true for Glimmer (FRE-2036).

    Args:
        definitions: Tool definitions in OpenAI format, as the registry builds them.

    Returns:
        New definitions. The paragraph of :data:`SIZE_TEXT` becomes :data:`SIZE_TEXT_GLIMMER`.
    """

    def edit(body: dict[str, Any], _properties: dict[str, Any]) -> None:
        body["description"] = str(body["description"]).replace(SIZE_TEXT, SIZE_TEXT_GLIMMER)

    return _edit_web_search(definitions, edit)


def without_size_option(
    definitions: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Take the size option out of the ``web_search`` definition, for a helper (FRE-2036).

    Args:
        definitions: Tool definitions in OpenAI format, as the registry builds them.

    Returns:
        New definitions without the ``size`` property, its paragraph and its example.
    """

    def edit(body: dict[str, Any], properties: dict[str, Any]) -> None:
        properties.pop("size", None)
        body["description"] = (
            str(body["description"]).replace(SIZE_TEXT, "").replace(SIZE_EXAMPLE, "")
        )

    return _edit_web_search(definitions, edit)


# ── Direct providers (FRE-1766) ─────────────────────────────────────────────

EXA_SEARCH_URL = "https://api.exa.ai/search"
BRAVE_LLM_CONTEXT_URL = "https://api.search.brave.com/res/v1/llm/context"

#: Brave LLM Context ``count``: how many pages Brave may draw its snippets from.
_BRAVE_COUNT = 20

ProviderName = Literal["exa", "brave"]
SearchSize = Literal["brief", "full"]
SearchCategory = Literal["general", "news", "it", "science"]
FailureKind = Literal["refusal", "bad_query"]
"""How a provider failed (FRE-1766), for the alert of FRE-1763 T3.

``refusal``: the provider did not serve the request — 401, 402, 403, 404, 405, 429, 5xx, a
timeout, a connection failure, a missing key or an unreadable response. A 404 or 405 means our
endpoint or integration is wrong, which no other query repairs (ADR-0160 D1.4).
``bad_query``: any other 4xx, so the provider rejected this query.
"""
ProviderOutcome = Literal["ok", "refused", "bad_query"]
"""``outcome`` of one ``provider_outcomes`` entry in ``web_search_completed`` (ADR-0160 D9.8)."""

#: ``api_costs`` model id of each provider's endpoint.
_COST_MODELS: Mapping[ProviderName, str] = {
    "exa": "exa/search",
    "brave": "brave/llm-context",
}

#: Domain lists of the ``it`` and ``science`` categories (owner decision, FRE-1766).
_CATEGORY_DOMAINS: Mapping[SearchCategory, tuple[str, ...]] = {
    "it": (
        "github.com",
        "stackoverflow.com",
        "developer.mozilla.org",
        "huggingface.co",
        "hub.docker.com",
    ),
    "science": (
        "arxiv.org",
        "pubmed.ncbi.nlm.nih.gov",
        "semanticscholar.org",
        "crossref.org",
        "openalex.org",
    ),
}

#: ``news`` category: Brave's freshness filter (past week).
_NEWS_FRESHNESS = "pw"

#: ``time_range`` argument -> (Brave ``freshness``, window for Exa ``startPublishedDate``).
_TIME_RANGES: Mapping[str, tuple[str, timedelta]] = {
    "day": ("pd", timedelta(days=1)),
    "week": ("pw", timedelta(weeks=1)),
    "month": ("pm", timedelta(days=31)),
    "year": ("py", timedelta(days=365)),
}

#: HTTP statuses that mean the provider refused to serve, not that the query was bad.
_REFUSAL_STATUSES = frozenset({401, 402, 403, 404, 405, 429})

#: An ISO 8601 date at the start of a string, as in one element of Brave's ``age`` list.
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

#: FRE-2037: the note of a search for recent things. This exact text was tested with Glimmer: 1 serious
#: date error in ten answers, against 10 for the same results without order and note.
_RECENT_NOTE = (
    "The results are sorted by date, newest last. Give each event its own date. The date of an "
    "article is not the date of an event. When the text does not say when something happened, say so."
)


@dataclass(frozen=True)
class SearchHit:
    """One page a provider returned.

    Attributes:
        title: Page title.
        url: Page URL, as the provider returned it.
        content: The provider's excerpts of the page, joined by a blank line. Line breaks
            and markdown tables are kept.
        provider: The provider that returned the page.
        published_date: The page's date as the provider gave it (Exa ``publishedDate``,
            Brave ``sources[url].age``), or ``None`` (ADR-0160 D9.1).
    """

    title: str
    url: str
    content: str
    provider: ProviderName
    published_date: str | None = None


@dataclass(frozen=True)
class ProviderFailure:
    """A provider that did not return results for one search.

    Attributes:
        provider: The provider.
        kind: ``refusal`` or ``bad_query`` (see :data:`FailureKind`).
        reason: Short cause, such as ``HTTP 429`` or ``timeout``. Never holds a key.
    """

    provider: ProviderName
    kind: FailureKind
    reason: str


@dataclass(frozen=True)
class ProviderCall:
    """What one provider call of a search did (FRE-1770, ADR-0160 D9.3 and D9.8).

    Attributes:
        provider: The provider.
        hits: The hits read from the response; empty when the call failed.
        failure: The failure, or ``None`` when the call returned a readable response.
        http_status: The response status, or ``None`` when no response came (a timeout, a
            connection error, a missing key).
        latency_ms: Time from sending the request to the end of reading the response.
        cost_usd: The ``api_costs`` value of the call, set for every HTTP 2xx (the vendor
            bills it, results or not); ``None`` when there was no 2xx.
    """

    provider: ProviderName
    hits: tuple[SearchHit, ...]
    failure: ProviderFailure | None
    http_status: int | None
    latency_ms: int
    cost_usd: float | None


@dataclass(frozen=True)
class ProviderRequest:
    """The request a search sends to each provider.

    Attributes:
        exa_body: JSON body of the Exa ``/search`` POST.
        brave_params: Query parameters of the Brave LLM Context GET.
    """

    exa_body: Mapping[str, object]
    brave_params: Mapping[str, str | int]


def resolve_category(categories: str | None) -> SearchCategory:
    """Map the ``categories`` argument to one supported category.

    The first comma-separated name that is ``news``, ``it`` or ``science`` wins. Any other
    value, or none, is ``general``.

    Args:
        categories: The ``categories`` argument, or ``None``.

    Returns:
        The category the search uses.
    """
    for name in (categories or "").split(","):
        match name.strip().lower():
            case "news":
                return "news"
            case "it":
                return "it"
            case "science":
                return "science"
            case _:
                continue
    return "general"


def build_provider_request(
    query: str,
    *,
    category: SearchCategory,
    size: SearchSize,
    time_range: str | None,
    now: datetime | None = None,
) -> ProviderRequest:
    """Build the Exa and Brave requests of one search.

    Args:
        query: Search query text.
        category: The resolved category.
        size: ``brief`` or ``full``; picks the configured result sizes.
        time_range: ``day``, ``week``, ``month`` or ``year``, or ``None``. Any other value
            is ignored.
        now: Current time, for the Exa date filter. Defaults to the clock.

    Returns:
        The request to send to each provider.
    """
    if size == "full":
        num_results = settings.web_search_full_exa_num_results
        max_characters = settings.web_search_full_exa_max_characters
        brave_tokens = settings.web_search_full_brave_max_tokens
    else:
        num_results = settings.web_search_brief_exa_num_results
        max_characters = settings.web_search_brief_exa_max_characters
        brave_tokens = settings.web_search_brief_brave_max_tokens

    exa_body: dict[str, object] = {
        "query": query,
        "type": "auto",
        "numResults": num_results,
        "contents": {"highlights": {"maxCharacters": max_characters}},
    }
    brave_query = query
    freshness: str | None = None

    domains = _CATEGORY_DOMAINS.get(category)
    if domains:
        exa_body["includeDomains"] = list(domains)
        brave_query = f"{query} ({' OR '.join(f'site:{d}' for d in domains)})"
    if category == "news":
        exa_body["category"] = "news"
        freshness = _NEWS_FRESHNESS

    window = _TIME_RANGES.get((time_range or "").strip().lower())
    if window is not None:
        freshness = window[0]
        start = (now or datetime.now(UTC)) - window[1]
        exa_body["startPublishedDate"] = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    brave_params: dict[str, str | int] = {
        "q": brave_query,
        "count": _BRAVE_COUNT,
        "maximum_number_of_tokens": brave_tokens,
        "safesearch": "off",
    }
    if freshness is not None:
        brave_params["freshness"] = freshness
    return ProviderRequest(exa_body=exa_body, brave_params=brave_params)


def normalize_url(url: str) -> str:
    """Return the duplicate-detection key of a URL.

    Scheme and host are lowercased; the fragment and a trailing slash of the path are
    removed. The path and query keep their case.

    Args:
        url: A result URL.

    Returns:
        The key two results share when they name the same page.
    """
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))


def _text(value: object) -> str:
    """Return ``value`` when it is a string, else an empty string."""
    return value if isinstance(value, str) else ""


def _joined(value: object) -> str:
    """Join a list of excerpt strings with a blank line; skip anything that is not a string."""
    if not isinstance(value, list):
        return ""
    return "\n\n".join(item for item in value if isinstance(item, str) and item)


def parse_exa_response(data: object) -> list[SearchHit]:
    """Read the hits of an Exa ``/search`` response.

    Args:
        data: The parsed JSON body.

    Returns:
        One hit per result that has a URL, in Exa's order.

    Raises:
        ValueError: The body is not an object with a ``results`` list.
    """
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise ValueError("Exa response has no results list")
    hits: list[SearchHit] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        url = _text(item.get("url"))
        if url:
            hits.append(
                SearchHit(
                    title=_text(item.get("title")),
                    url=url,
                    content=_joined(item.get("highlights")),
                    provider="exa",
                    published_date=_text(item.get("publishedDate")) or None,
                )
            )
    return hits


def _brave_age(value: object) -> str | None:
    """Read a Brave ``sources[url].age``: a string, or a list whose ISO date is preferred."""
    if isinstance(value, str):
        return value or None
    if not isinstance(value, list):
        return None
    texts = [item for item in value if isinstance(item, str) and item]
    return next((t for t in texts if _ISO_DATE.match(t)), texts[0] if texts else None)


def parse_brave_response(data: object) -> list[SearchHit]:
    """Read the hits of a Brave LLM Context response (``grounding.generic``).

    Args:
        data: The parsed JSON body.

    Returns:
        One hit per page that has a URL, in Brave's order.

    Raises:
        ValueError: The body is not an object with a ``grounding`` object.
    """
    grounding = data.get("grounding") if isinstance(data, dict) else None
    if not isinstance(grounding, dict):
        raise ValueError("Brave response has no grounding object")
    generic = grounding.get("generic")
    sources = data.get("sources") if isinstance(data, dict) else None
    sources = sources if isinstance(sources, dict) else {}
    hits: list[SearchHit] = []
    for item in generic if isinstance(generic, list) else []:
        if not isinstance(item, dict):
            continue
        url = _text(item.get("url"))
        if url:
            hits.append(
                SearchHit(
                    title=_text(item.get("title")),
                    url=url,
                    content=_joined(item.get("snippets")),
                    provider="brave",
                    published_date=_brave_age(_source_field(sources.get(url), "age")),
                )
            )
    return hits


def _source_field(source: object, name: str) -> object:
    """Return ``source[name]`` when ``source`` is an object, else ``None``."""
    return source.get(name) if isinstance(source, dict) else None


def exa_cost_usd(data: object) -> float:
    """Return the cost of an Exa call: ``costDollars.total``, else the configured price.

    Args:
        data: The parsed JSON body, or ``None`` when it did not parse.

    Returns:
        The non-negative ``costDollars.total`` number, or ``exa_search_cost_per_call_usd``
        when the body has none (ADR-0160 D9.3).
    """
    total = _source_field(_source_field(data, "costDollars"), "total")
    if isinstance(total, int | float) and not isinstance(total, bool) and total >= 0:
        return float(total)
    return settings.exa_search_cost_per_call_usd


def asks_for_recent(category: SearchCategory, time_range: str | None) -> bool:
    """Return whether a search looks for recent things: the news category or a time window.

    Args:
        category: The resolved category.
        time_range: The ``time_range`` argument of the call. An unknown value is no window.

    Returns:
        True for ``news``, and for a ``time_range`` that filters the results.
    """
    return category == "news" or (time_range or "").strip().lower() in _TIME_RANGES


def sort_by_date(hits: Sequence[SearchHit]) -> list[SearchHit]:
    """Sort hits by the day of their ``published_date``, newest last.

    Args:
        hits: The merged hits.

    Returns:
        A hit with no ISO date comes first. Hits of one day keep their order.
    """

    def day(hit: SearchHit) -> str:
        match = _ISO_DATE.match(hit.published_date or "")
        return match.group() if match else ""

    return sorted(hits, key=day)


def merge_hits(*ranked: Sequence[SearchHit]) -> list[SearchHit]:
    """Interleave each provider's ranked hits and drop duplicate URLs.

    Rank 1 of each provider comes first, then rank 2, and so on, so neither provider's
    results all sit behind the other's. A hit whose :func:`normalize_url` key was already
    seen is dropped.

    Args:
        *ranked: Each provider's hits, in that provider's order.

    Returns:
        The merged hits.
    """
    merged: list[SearchHit] = []
    seen: set[str] = set()
    for rank in range(max((len(hits) for hits in ranked), default=0)):
        for hits in ranked:
            if rank >= len(hits):
                continue
            key = normalize_url(hits[rank].url)
            if key not in seen:
                seen.add(key)
                merged.append(hits[rank])
    return merged


def classify_status(status_code: int) -> FailureKind:
    """Classify an HTTP error status of a provider.

    Args:
        status_code: The response status.

    Returns:
        ``bad_query`` for a 4xx other than 401, 402, 403, 404, 405 and 429; ``refusal``
        otherwise (ADR-0160 D1.4).
    """
    if 400 <= status_code < 500 and status_code not in _REFUSAL_STATUSES:
        return "bad_query"
    return "refusal"


def _secret(value: SecretStr | None) -> str:
    """Return a key's value, or an empty string when it is not set."""
    return value.get_secret_value().strip() if value is not None else ""


async def _call_provider(
    provider: ProviderName,
    client: httpx.AsyncClient,
    request: ProviderRequest,
    trace_id: str,
) -> ProviderCall:
    """Call one provider and read its hits; never raises except on cancellation.

    Args:
        provider: The provider to call.
        client: The guarded HTTP client shared by the search.
        request: The search's provider requests.
        trace_id: Trace id for logging.

    Returns:
        What the call did: its hits or its failure, its status, latency and cost.
    """
    status: int | None = None
    cost: float | None = None
    started = time.monotonic()

    def failed(kind: FailureKind, reason: str) -> ProviderCall:
        return ProviderCall(
            provider=provider,
            hits=(),
            failure=ProviderFailure(provider, kind, reason),
            http_status=status,
            latency_ms=round((time.monotonic() - started) * 1000),
            cost_usd=cost,
        )

    key = _secret(settings.exa_api_key if provider == "exa" else settings.brave_api_key)
    if not key:
        log.warning(
            "web_search_failed",
            trace_id=trace_id,
            provider=provider,
            failure_kind="refusal",
            error="no API key configured",
        )
        return failed("refusal", "no API key configured")
    try:
        # A total deadline per provider, below the tool's own timeout, so one slow provider
        # cannot make the tool time out and lose the other provider's results. The client's
        # timeout bounds each phase (connect, each read), not the whole call.
        async with asyncio.timeout(settings.web_search_timeout_seconds):
            if provider == "exa":
                response = await client.post(
                    EXA_SEARCH_URL, headers={"x-api-key": key}, json=dict(request.exa_body)
                )
            else:
                response = await client.get(
                    BRAVE_LLM_CONTEXT_URL,
                    headers={"x-subscription-token": key, "Accept": "application/json"},
                    params=dict(request.brave_params),
                )
        status = response.status_code
        response.raise_for_status()
        # ADR-0160 D9.3: the vendor bills every 2xx, so the call costs from here on, even
        # when its body then does not parse.
        cost = _cost_per_call_usd(provider)
        data: object = response.json()
        if provider == "exa":
            cost = exa_cost_usd(data)
            hits = parse_exa_response(data)
        else:
            hits = parse_brave_response(data)
        return ProviderCall(
            provider=provider,
            hits=tuple(hits),
            failure=None,
            http_status=status,
            latency_ms=round((time.monotonic() - started) * 1000),
            cost_usd=cost,
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        kind = classify_status(status)
        log.warning(
            "web_search_failed",
            trace_id=trace_id,
            provider=provider,
            failure_kind=kind,
            status_code=status,
        )
        return failed(kind, f"HTTP {status}")
    except httpx.TimeoutException, TimeoutError:
        log.warning(
            "web_search_timeout",
            trace_id=trace_id,
            provider=provider,
            failure_kind="refusal",
            timeout_seconds=settings.web_search_timeout_seconds,
        )
        return failed("refusal", "timeout")
    except httpx.ConnectError:
        log.warning(
            "web_search_connect_failed",
            trace_id=trace_id,
            provider=provider,
            failure_kind="refusal",
        )
        return failed("refusal", "connection failed")
    except Exception as exc:  # noqa: BLE001 — any other failure is this provider's refusal
        log.warning(
            "web_search_failed",
            trace_id=trace_id,
            provider=provider,
            failure_kind="refusal",
            error_type=type(exc).__name__,
        )
        return failed("refusal", type(exc).__name__)


def _cost_per_call_usd(provider: ProviderName) -> float:
    """Return the configured cost of one call to ``provider``."""
    if provider == "exa":
        return settings.exa_search_cost_per_call_usd
    return settings.brave_search_cost_per_call_usd


async def _record_search_cost(
    provider: ProviderName, cost_usd: float, ctx: TraceContext, purpose: str = "web_search"
) -> None:
    """Write one ``api_costs`` row for a provider call that returned HTTP 2xx (ADR-0160 D9.3).

    Args:
        provider: The provider that was called.
        cost_usd: The call's cost (:attr:`ProviderCall.cost_usd`).
        ctx: Trace context that carries the trace and session ids.
        purpose: The ``api_costs.purpose`` of the row (``fact_check`` for the facts check, FRE-2011).
    """
    await record_vendor_cost(
        provider=provider,
        model=_COST_MODELS[provider],
        tokens=0,
        cost_usd=cost_usd,
        trace_id=ctx.trace_id,
        session_id=ctx.session_id,
        purpose=purpose,
    )


def _outcome_entry(call: ProviderCall) -> dict[str, object]:
    """Build one ``provider_outcomes`` entry of ``web_search_completed`` (ADR-0160 D9.8).

    Args:
        call: The provider call.

    Returns:
        ``provider``, ``http_status`` (only when a response came), ``outcome``,
        ``result_count``, ``latency_ms`` and, for Exa, ``cost_usd``.
    """
    outcome: ProviderOutcome
    if call.failure is None:
        outcome = "ok"
    elif call.failure.kind == "bad_query":
        outcome = "bad_query"
    else:
        outcome = "refused"
    entry: dict[str, object] = {"provider": call.provider}
    if call.http_status is not None:
        entry["http_status"] = call.http_status
    entry.update(outcome=outcome, result_count=len(call.hits), latency_ms=call.latency_ms)
    if call.provider == "exa":
        entry["cost_usd"] = call.cost_usd
    return entry


_FIRST_FAILURE_ACTION = "Call web_search once more with the same query."
_FINAL_FAILURE_ACTION = (
    "The user decides whether to try another source. End this lookup with a reply "
    "explaining what you could not verify."
)

_LOOKUP_FAILURES_MAX = 256
_lookup_failures: OrderedDict[tuple[str, str], int] = OrderedDict()
"""Failed searches per lookup, keyed by ``(trace_id, normalized query)`` (FRE-1930).

A trace id is one turn, so a count never reaches another turn or session. The bound keeps
a long-running process from collecting a key for every turn: the oldest key goes first.
"""


def _lookup_key(trace_id: str, query: str) -> tuple[str, str]:
    """Name one lookup within one turn: the same query, ignoring case and spacing."""
    return trace_id, " ".join(query.casefold().split())


def _note_lookup_failed(trace_id: str, query: str) -> int:
    """Count one more unserved search of this lookup in this turn.

    Args:
        trace_id: The turn's trace id.
        query: The search query.

    Returns:
        How many searches of this lookup have failed in this turn, this one included.
    """
    key = _lookup_key(trace_id, query)
    count = _lookup_failures.pop(key, 0) + 1
    _lookup_failures[key] = count
    while len(_lookup_failures) > _LOOKUP_FAILURES_MAX:
        _lookup_failures.popitem(last=False)
    return count


def _note_lookup_served(trace_id: str, query: str) -> None:
    """Forget the failures of a lookup that a search then served."""
    _lookup_failures.pop(_lookup_key(trace_id, query), None)


_FULL_SEARCHES_MAX_TURNS = 256
_full_searches: OrderedDict[str, int] = OrderedDict()
"""Full searches that were sent, per turn (FRE-2036), keyed by trace id. The bound keeps a long-running
process from collecting a key for every turn: the oldest key goes first."""


def _take_full_slot(trace_id: str) -> bool:
    """Count one full search of this turn, when the turn has one left.

    The check and the count run with no ``await`` between them, so calls that run at the same time
    (a model can send four at once) cannot pass the check together.

    Args:
        trace_id: The turn's trace id.

    Returns:
        True when the search may run full. False when the turn already sent the most.
    """
    count = _full_searches.pop(trace_id, 0)
    allowed = count < MAX_FULL_SEARCHES_PER_TURN
    _full_searches[trace_id] = count + 1 if allowed else count
    while len(_full_searches) > _FULL_SEARCHES_MAX_TURNS:
        _full_searches.popitem(last=False)
    return allowed


def _give_back_full_slot(trace_id: str) -> None:
    """Give back the slot of a full search that no provider served: the model got nothing."""
    count = _full_searches.pop(trace_id, 0) - 1
    if count > 0:
        _full_searches[trace_id] = count


def _raise_both_failed(
    failures: Sequence[ProviderFailure], trace_id: str, *, attempt: int = 1
) -> NoReturn:
    """Raise the error of a search that no provider served.

    Args:
        failures: Each provider's failure.
        trace_id: Trace id for logging.
        attempt: How many searches of this lookup have failed in this turn, this one
            included. The first failure allows one retry; a later one ends the lookup.

    Raises:
        WebSearchError: ``bad_query`` when every provider rejected the query, else
            ``search_unavailable``.
    """
    described = "; ".join(f"{f.provider}: {f.kind} ({f.reason})" for f in failures)
    log.error(
        "web_search_failed",
        trace_id=trace_id,
        failed_providers=[f"{f.provider}: {f.kind}: {f.reason}" for f in failures],
    )
    if all(f.kind == "bad_query" for f in failures):
        raise WebSearchError(
            "bad_query",
            f"Both search providers rejected the query. {described}.",
            retryable=False,
            next_action="Call web_search with a shorter or simpler query.",
        )
    final = attempt >= 2
    raise WebSearchError(
        "search_unavailable",
        f"No search provider returned results. {described}.",
        retryable=not final,
        next_action=_FINAL_FAILURE_ACTION if final else _FIRST_FAILURE_ACTION,
    )


async def web_search_executor(
    query: str = "",
    categories: str | None = None,
    size: str | None = None,
    time_range: str | None = None,
    *,
    ctx: TraceContext,
) -> dict[str, object]:
    """Search Exa and Brave LLM Context in parallel and merge their results (FRE-1766).

    Follows the executor contract of ``search_memory_executor``: keyword arguments that
    match the tool's parameter names, ``ctx`` for tracing, a plain dict on success (the
    ``ToolExecutionLayer`` wraps it in a ``ToolResult``), and ``WebSearchError`` on failure.

    Args:
        query: Search query text.
        categories: ``general``, ``news``, ``it`` or ``science``; anything else is general.
        size: ``brief`` (default) or ``full``; anything else is brief. A turn runs at most
            ``MAX_FULL_SEARCHES_PER_TURN`` full searches, and a further one runs brief (FRE-2036).
            A helper never names it: its call carries ``brief`` (``tools.yaml``).
        time_range: ``day``, ``week``, ``month`` or ``year``, or ``None``.
        ctx: Trace context for logging and cost rows.

    Returns:
        Dict with ``results`` (each ``title``, ``url``, ``content``, ``provider``, and
        ``published_date`` when the provider gave one), ``result_count``, ``query``,
        ``category``, ``providers_contributed``,
        ``failed_providers`` (each ``provider``, ``kind``, ``reason``) and
        ``degraded_retrieval``. A ``retrieval_warning`` is added when a provider failed. A
        search for recent things has its results in date order and a ``note`` (FRE-2037). A
        ``note`` also says so when a full search ran brief (FRE-2036). A full search for recent
        things that passes the tool's bound loses its oldest results, never the newest.

    Raises:
        WebSearchError: When the query is empty, or neither provider returned results.
    """
    query = (query or "").strip()
    if not query:
        raise WebSearchError(
            "missing_query",
            "query parameter is required and cannot be empty.",
            retryable=True,
            next_action="Call web_search again with a query.",
        )

    category = resolve_category(categories)
    trace_id = ctx.trace_id
    # FRE-2036: a full search takes one of the two slots of the turn when it is sent. The facts check
    # asks for full itself (``search_for_fact_check``) and takes no slot.
    wants_full = (size or "").strip().lower() == "full"
    resolved_size: SearchSize = "full" if wants_full and _take_full_slot(trace_id) else "brief"
    downgraded = wants_full and resolved_size == "brief"

    log.info(
        "web_search_started",
        trace_id=trace_id,
        query=query[:120],
        categories=category,
        size=resolved_size,
        size_downgraded=downgraded,
        time_range=time_range,
    )

    request = build_provider_request(
        query, category=category, size=resolved_size, time_range=time_range
    )
    providers: tuple[ProviderName, ProviderName] = ("exa", "brave")
    try:
        async with create_guarded_http_client(
            timeout=settings.web_search_timeout_seconds,
        ) as client:
            calls = await asyncio.gather(
                *(_call_provider(p, client, request, trace_id) for p in providers)
            )

        # ADR-0160 D9.3: one api_costs row per 2xx call, results or not.
        billed = [(call.provider, call.cost_usd) for call in calls if call.cost_usd is not None]
        for provider, cost_usd in billed:
            await _record_search_cost(provider, cost_usd, ctx)
    except BaseException:
        # A cancelled call or a timeout of the tool layer: the model got nothing, so the slot returns.
        if resolved_size == "full":
            _give_back_full_slot(trace_id)
        raise

    failures = [call.failure for call in calls if call.failure is not None]
    served = [call for call in calls if call.failure is None]
    contributed: list[ProviderName] = [call.provider for call in served]

    if not contributed:
        if resolved_size == "full":
            _give_back_full_slot(trace_id)  # the model got nothing, so its retry may run full
        # FRE-1768: one owner alert per outage when both providers refused.
        web_search_alerts.note_search_failed(failures, trace_id=trace_id)
        _raise_both_failed(failures, trace_id, attempt=_note_lookup_failed(trace_id, query))
    _note_lookup_served(trace_id, query)
    # FRE-1768: a served search ends an outage and may take the month to the budget.
    web_search_alerts.note_search_served(
        served_cost_usd=sum(cost_usd for _, cost_usd in billed), trace_id=trace_id
    )

    hits = merge_hits(*(call.hits for call in served))
    recent = asks_for_recent(category, time_range)
    if recent:
        hits = sort_by_date(hits)
    notes: list[str] = []
    if recent:
        notes.append(_RECENT_NOTE)
    if downgraded:
        notes.append(_DOWNGRADE_NOTE)

    def assemble(omitted: int) -> dict[str, object]:
        """Build the result without the ``omitted`` oldest hits."""
        shown = hits[omitted:]
        results: list[dict[str, object]] = []
        for h in shown:
            entry: dict[str, object] = {
                "title": h.title,
                "url": h.url,
                "content": h.content,
                "provider": h.provider,
            }
            if h.published_date is not None:
                entry["published_date"] = h.published_date
            results.append(entry)
        built: dict[str, object] = {
            "results": results,
            "result_count": len(shown),
            "query": query,
            "category": category,
            "providers_contributed": sorted(contributed),
            "failed_providers": [
                {"provider": f.provider, "kind": f.kind, "reason": f.reason} for f in failures
            ],
            "degraded_retrieval": bool(failures),
        }
        extra = [f"{omitted} older results were left out to fit the size limit."] if omitted else []
        if notes or extra:
            built["note"] = " ".join([*notes, *extra])
        if failures:
            failed = ", ".join(f"{f.provider} ({f.reason})" for f in failures)
            built["retrieval_warning"] = (
                f"A search provider failed this search: {failed}. Results came only from "
                f"{', '.join(sorted(contributed))}. Treat this result set with caution — it may "
                "miss what a healthy search would return."
            )
        return built

    # ADR-0160 D9.8: the result as the contract renders it (``render_content``), before
    # the contract's token bound.
    omitted = 0
    output = assemble(omitted)
    rendered = render_json({"ok": True, **output})
    # FRE-2036: the contract cuts a result from the end, and a search for recent things has the
    # newest hits and the note last. Over the bound, the oldest hits go, so that the newest and the
    # note stay. The first cut is in proportion to the excess; single hits go after that.
    bound = web_search_tool.max_result_tokens
    tokens = result_tokens(rendered)
    if recent and tokens > bound and len(hits) > 1:
        omitted = min(len(hits) - 1, int(len(hits) * (1 - bound / tokens)))
        while True:
            output = assemble(omitted)
            rendered = render_json({"ok": True, **output})
            if omitted >= len(hits) - 1 or result_tokens(rendered) <= bound:
                break
            omitted += 1
    hits = hits[omitted:]
    log.info(
        "web_search_completed",
        trace_id=trace_id,
        size=resolved_size,
        result_count=len(hits),
        result_chars=len(rendered),
        result_tokens=result_tokens(rendered),
        result_urls=[h.url for h in hits],
        # Flattened to "provider: kind: reason" strings. The name is kept from the SearXNG
        # path so existing telemetry queries keep reading it.
        unresponsive_engine_reasons=[f"{f.provider}: {f.kind}: {f.reason}" for f in failures],
        degraded_retrieval=bool(failures),
        provider_outcomes=[_outcome_entry(call) for call in calls],
    )
    return output


@dataclass(frozen=True)
class CheckSearch:
    """What one search of the facts check returned (FRE-2011).

    Attributes:
        hits: The merged hits of the providers that answered. Empty when both failed or found nothing.
        cost_usd: The cost of the billed provider calls of this search.
        providers_ok: The number of providers that answered.
    """

    hits: tuple[SearchHit, ...]
    cost_usd: float
    providers_ok: int


#: The providers that one search of the facts check calls.
_CHECK_PROVIDERS: tuple[ProviderName, ProviderName] = ("exa", "brave")


def fact_check_search_price_usd() -> float:
    """Return the configured price of one search of the facts check: one call to each of its providers.

    Returns:
        The sum of the per-call prices of Exa and Brave, in USD.
    """
    return sum(_cost_per_call_usd(p) for p in _CHECK_PROVIDERS)


@dataclass(frozen=True)
class ProviderSearch:
    """What one search of both providers returned, with no cost row written (FRE-2040).

    Attributes:
        calls: The call of each provider, in the order Exa, Brave.
        hits: The merged hits of the providers that answered.
        cost_usd: The cost of the billed calls: Exa's ``costDollars.total`` when it sent one.
    """

    calls: tuple[ProviderCall, ...]
    hits: tuple[SearchHit, ...]
    cost_usd: float


async def search_providers(
    query: str,
    *,
    client: httpx.AsyncClient,
    trace_id: str,
    category: SearchCategory = "general",
    size: SearchSize = "brief",
    time_range: str | None = None,
) -> ProviderSearch:
    """Search Exa and Brave once and return the calls. It writes no ``api_costs`` row.

    The model lab uses this, and keeps its own spend record. It is not ``web_search_executor``:
    it writes no cost row, sends no owner alert and never raises for a failed provider. The
    caller owns the HTTP client, so a test can pass a mock transport.

    Args:
        query: The search query.
        client: The HTTP client (``create_guarded_http_client`` in production).
        trace_id: Trace id for logging.
        category: The resolved category.
        size: ``brief`` or ``full``.
        time_range: ``day``, ``week``, ``month`` or ``year``, or ``None``.

    Returns:
        The calls, the merged hits of the providers that answered, and the billed cost.
    """
    request = build_provider_request(query, category=category, size=size, time_range=time_range)
    calls = tuple(
        await asyncio.gather(
            *(_call_provider(p, client, request, trace_id) for p in _CHECK_PROVIDERS)
        )
    )
    served = [call for call in calls if call.failure is None]
    return ProviderSearch(
        calls=calls,
        hits=tuple(merge_hits(*(call.hits for call in served))),
        cost_usd=sum(call.cost_usd for call in calls if call.cost_usd is not None),
    )


async def search_for_fact_check(query: str, *, ctx: TraceContext) -> CheckSearch:
    """Search Exa and Brave once for the facts check and record the cost with purpose ``fact_check``.

    It is not ``web_search_executor``: it never logs the query (the query holds the words of a statement),
    never writes the owner alerts of the search tool, and never raises for a failed provider.

    Args:
        query: The search query written by the local model.
        ctx: Trace context. ``trace_id`` and ``session_id`` must be UUIDs, or the cost row is skipped.

    Returns:
        The hits, the cost and the number of providers that answered.
    """
    request = build_provider_request(query, category="general", size="full", time_range=None)
    async with create_guarded_http_client(timeout=settings.web_search_timeout_seconds) as client:
        calls = await asyncio.gather(
            *(_call_provider(p, client, request, ctx.trace_id) for p in _CHECK_PROVIDERS)
        )
    cost = 0.0
    for call in calls:
        if call.cost_usd is not None:
            cost += call.cost_usd
            await _record_search_cost(call.provider, call.cost_usd, ctx, purpose="fact_check")
    served = [call for call in calls if call.failure is None]
    return CheckSearch(
        hits=tuple(merge_hits(*(call.hits for call in served))),
        cost_usd=cost,
        providers_ok=len(served),
    )
