"""Application configuration settings.

This module provides the AppConfig class and settings singleton.
"""

from pathlib import Path
from typing import Literal

import structlog
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from personal_agent.config._google_calendar_key import (
    GoogleCalendarKeyError,
    parse_service_account_key,
    valid_calendar_id,
)
from personal_agent.config._owner_host_allowlist import is_owner_controlled_host
from personal_agent.config._substrate_fingerprint import (
    is_eval_host,
    is_prod_elasticsearch_url,
    is_prod_neo4j_uri,
    is_prod_postgres_url,
)
from personal_agent.config.config_guard import (
    check_orphan_env_keys,
    load_matrix,
    repo_root,
)
from personal_agent.config.env_loader import Environment, get_environment, load_env_files
from personal_agent.config.validators import (
    resolve_path,
    validate_log_format,
    validate_log_level,
)

log = structlog.get_logger(__name__)

#: How much searching a sub-agent task needs (ADR-0150 D3). The planner names a
#: level per task; ``sub_agent_rounds_by_thoroughness`` maps a level to a round
#: budget. Defined here, not in ``orchestrator.worker_types``, because the
#: orchestrator package imports the executor and config cannot import it back.
Thoroughness = Literal["quick", "standard", "thorough"]
THOROUGHNESS_LEVELS: tuple[Thoroughness, ...] = ("quick", "standard", "thorough")


class FurtherJudgeSetting(BaseModel):
    """One further judge of the facts check (FRE-2023): a catalog key and its own two thresholds.

    The JSON form is ``{"key": "d1-2b", "against": 0.64, "for": 0.95}``. ``for`` is a Python keyword, so the
    field is ``support``.

    Attributes:
        key: The key of a local ``kind: decision`` deployment in ``config/models.yaml``.
        against: The probability at which a passage counts as against (like ``fact_check_against``).
        support: The probability at which a passage counts as for (like ``fact_check_for``).
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_by_name=True,
        validate_by_alias=True,
        serialize_by_alias=True,
    )

    key: str = Field(min_length=1, pattern=r"^\S(.*\S)?$")
    against: float = Field(ge=0.0, le=1.0)
    support: float = Field(alias="for", ge=0.0, le=1.0)


class AppConfig(BaseSettings):
    """Unified application configuration.

    Loads configuration from environment variables, YAML files, and defaults.
    Validates all values using Pydantic.
    """

    model_config = SettingsConfigDict(
        # Don't use env_file here - we load .env files manually via env_loader
        # to support environment-specific files with priority order
        # But we still want to read from os.environ
        env_prefix="AGENT_",  # All env vars use AGENT_ prefix
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,  # Allow both field name and alias
        protected_namespaces=(),  # Don't reserve the model_* namespace pydantic guards by default
        # FRE-1747: a refused value (a service account key, a database URL) is never echoed. The
        # error text names the field and the rule, and holds no `input_value`.
        hide_input_in_errors=True,
    )

    # Environment
    environment: Environment = Field(
        default_factory=get_environment, description="Current environment"
    )
    debug: bool = Field(default=False, alias="APP_DEBUG", description="Debug mode flag")
    deployment_profile: Literal["local", "cloud", "eval"] = Field(
        default="local",
        description=(
            "Which deployment this process is running as — keys the per-profile "
            "required-secret set in config/model_roles.yaml (ADR-0099 D4). "
            "Declared explicitly by each compose file; 'local' is the make-dev default."
        ),
    )

    # Application
    # FRE-1779: the primary prompt's identity line renders this name.
    project_name: str = Field(default="Seshat", description="Project name")
    version: str = Field(default="0.1.0", description="Application version")
    build_fingerprint: str | None = Field(
        default=None,
        description=(
            "sha256 over every file Dockerfile.gateway copies into the image "
            "(scripts/eval/gateway_freshness.py computes it; Dockerfile ARG/ENV bakes it in "
            "at build time). None outside a container build. Lets a harness assert a running "
            "eval gateway reflects the code it's about to test, including uncommitted "
            "changes (FRE-1341)."
        ),
    )
    cors_allowed_origins: list[str] = Field(
        default=[
            "http://localhost:3000",
            "https://seshat.example.com",
            "https://agent.example.com",
        ],
        description=(
            "CORS allowed origins for the FastAPI service. "
            "Must include the production PWA origin for WebSocket upgrades — "
            "Starlette CORSMiddleware silently drops WS connections with non-matching Origin."
        ),
    )

    # WebSocket transport (ADR-0075 / FRE-388)
    allowed_ws_origins: list[str] = Field(
        default=[
            "https://seshat.example.com",
            "https://agent.example.com",
            "http://localhost:3000",
        ],
        description="Allowed Origin headers for WebSocket upgrade requests (RFC 6455 §10.2).",
    )
    ws_ping_timeout_seconds: int = Field(
        default=60,
        description=(
            "Close socket if no inbound message (including PING) within this window. "
            "The PWA pings every 25s, so this bounds detection of a client that stops "
            "responding without closing cleanly at ~2.4 missed ping intervals "
            "(FRE-928 AC-6). Keep it a comfortable multiple of the client ping period."
        ),
    )
    constraint_pause_timeout_seconds: float = Field(
        default=180.0,
        description=(
            "Seconds a constraint pause waits for a user decision before applying the "
            "safe default. Sized to outlast a mobile reconnect (observed 30-140s churn, "
            "41-52s gaps) while still bounding an unattended build (FRE-928 AC-1/AC-2)."
        ),
    )
    ws_max_message_size: int = Field(
        default=8192,
        description="Maximum inbound WebSocket message size in bytes.",
    )
    ws_rate_limit_per_second: int = Field(
        default=20,
        description="Inbound message rate cap per connection; exceeding closes with 1008.",
    )
    ws_event_queue_size: int = Field(
        default=500,
        description="Bounded asyncio.Queue size per session; overflow events are Postgres-only.",
    )
    ws_event_ttl_hours: int = Field(
        default=168,
        description=(
            "How long the transport event buffer (session_events) keeps a row, in hours. "
            "The cleanup task purges older rows. One number for two uses: the replay after a "
            "reconnect (a client reads only rows above its own watermark, so a longer "
            "retention does not resend old turns) and the diagnosis of a transport incident. "
            "Default 168 (seven days, about 20 MB at the volume of 2026-12; FRE-1052). "
            "A client that was away longer than this gets REPLAY_GAP and refetches its history."
        ),
    )
    ws_ticket_ttl_seconds: int = Field(
        default=30,
        description="Lifetime of a single-use WebSocket ticket before it expires.",
    )
    queued_messages_enabled: bool = Field(
        default=False,
        description=(
            "True lets the owner send a message while a turn runs (FRE-1997, stage 1). The server "
            "keeps it and starts the next turn with all waiting messages when the turn ends well. "
            "After Stop, an error, an unanswered card or a gateway restart the messages stay as "
            "drafts. False: the routes refuse, /chat/stream does not check for a running turn, and "
            "the app shows Stop only. It needs migration 0061 and a gateway restart."
        ),
    )

    fact_check_enabled: bool = Field(
        default=False,
        description=(
            "True turns on the facts check (FRE-2011): after an answer, in the background, the local "
            "model lists the checkable statements, the most relevant first, and checks them in rounds "
            "of three (FRE-2031): one web search each finds sources, and the "
            "judge marks each statement confirmed, wrong, unclear, values differ or no source. It "
            "serves the routes under /api/facts and sends the state event fact_check. It is an aid, "
            "not a verdict. False: no route works, no check starts and no search is paid. It needs "
            "migration 0064 and a gateway restart."
        ),
    )
    fact_check_searches_per_answer: int = Field(
        default=12,
        ge=1,
        le=12,
        description=(
            "The most web searches, and so the most checked statements, for the automatic check of one "
            "answer (FRE-2011, FRE-2031). The answer gets 3 when it is short and one more for about each "
            "1,000 characters, never more than this number. The cost of one answer never passes this "
            "number times the price of one search."
        ),
    )
    fact_check_min_relevance: Literal["core", "act", "detail"] = Field(
        default="act",
        description=(
            "The least relevance of a statement that the automatic check searches (FRE-2031). The "
            "local model gives each statement one of three levels: core (the main point depends on it), "
            "act (the person would act on it or repeat it) or detail. core: only the main points. act: "
            "main points and statements to act on (the default: the test of the list showed that a "
            "detail is rarely worth a search). detail: all of them, still within the cap of the "
            "answer. The main claim is always checked."
        ),
    )
    fact_check_further_judges: list[FurtherJudgeSetting] = Field(
        default=[],
        description=(
            "Further judges of the facts check (FRE-2011 trial, FRE-2023). Empty (the default): one "
            "judge, and nothing changes. Each entry has the key of a local decision deployment in "
            "config/models.yaml and its own two thresholds: "
            'AGENT_FACT_CHECK_FURTHER_JUDGES=\'[{"key":"d1-2b","against":0.64,"for":0.95}]\'. '
            "Each further judge reads the same passages after the main judge (fact_check_judge_model_key) "
            "and applies the whole rule alone. Its verdict is stored with the item and never changes the "
            "verdict of the main judge. A judge that does not answer ends only its own pass. An entry "
            "that is not usable, repeats a key or names the main judge is left out, with one log line."
        ),
    )
    fact_check_private_at: float = Field(
        default=0.3,
        ge=0.0,
        le=1.0,
        description=(
            "Privacy guard of the facts check: a statement that the local model finds this likely "
            "(probability of yes) to be about a private person or the user's own life is not searched "
            "on the internet. Lower is stricter (FRE-2011)."
        ),
    )
    fact_check_ask_searches_per_day: int = Field(
        default=10,
        ge=1,
        le=100,
        description=(
            "At most this many checks on demand (one search each) for one conversation and UTC day. "
            "The automatic check does not count. The daily USD limit of the user still stops both "
            "(FRE-2011)."
        ),
    )
    fact_check_daily_usd_per_user: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "The searches of the facts check cost at most this many USD for one user and one UTC "
            "day. Then the checks of that user end with the reason daily_limit until the next day "
            "(FRE-2011). Empty or unset: no daily limit, the default during the trial (owner, "
            "2026-12-28, FRE-2031): the cap of one answer and the setting of the user still apply, "
            "and the spend of each day is still counted."
        ),
    )
    fact_check_model_key: str = Field(
        default="qwen4-35b-a3b",
        description=(
            "Deployment key (config/models.yaml) of the local model that splits the answer, writes "
            "the queries and finds the deciding sentence (FRE-2011). It must be a local deployment: "
            "the check refuses a paid one."
        ),
    )
    fact_check_judge_model_key: str = Field(
        default="qwen4-35b-a3b",
        description=(
            "Deployment key of the local model that judges each passage through the decision "
            "endpoint /v1/systemone (FRE-2011). Another judge needs this setting and the two "
            "thresholds below, and no code change. The key is stored with each check. It must be a "
            "local deployment."
        ),
    )
    fact_check_against: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "A passage votes against a statement when the judge gives contradicted at this value "
            "or more (FRE-2011). Two such passages, and none for the statement, make it wrong."
        ),
    )
    fact_check_for: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description=(
            "A passage votes for a statement when the judge gives supported at this value or more "
            "(FRE-2011). One such passage, and none against, confirms it."
        ),
    )

    pictures_enabled: bool = Field(
        default=False,
        description=(
            "True turns on pictures in the chat (FRE-2006): the skill show-pictures reveals the tool "
            "show_pictures, which searches Brave Image Search (safe search strict), fetches the "
            "pictures on the server, stores each one new as WebP, and serves them to the owner of the "
            "conversation only. It needs migration 0066, AGENT_BRAVE_API_KEY with the Images endpoint "
            "in its plan, and a gateway restart. False: no tool, no skill line and no route works, and "
            "the first prompt is the same as before."
        ),
    )
    pictures_retention_days: int = Field(
        default=7,
        ge=1,
        le=365,
        description=(
            "Days that a stored picture is kept (FRE-2006), with its title, site and link from the search "
            "result. The terms of Brave allow transient storage of search results only, so the default is 7 "
            "days. After it the sweep clears the bytes, the title, the site and the link, and the app shows "
            "'Pictures expired. Ask again to see them.' A purged conversation loses its rows at once."
        ),
    )
    pictures_deadline_seconds: int = Field(
        default=10,
        ge=3,
        le=14,
        description=(
            "Total time limit of one show_pictures call: the image searches and every download "
            "(FRE-2006). A picture that is not ready then keeps its place as a title and a link. Keep "
            "it below the 15 s of the whole answer, because the model first reads the skill."
        ),
    )

    # Telemetry
    log_dir: Path = Field(default=Path("telemetry/logs"), description="Log directory path")
    log_level: str = Field(
        default="INFO",
        alias="APP_LOG_LEVEL",
        description="Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)",
    )
    log_format: str = Field(
        default="json", alias="APP_LOG_FORMAT", description="Log format (json or console)"
    )

    @field_validator("fact_check_daily_usd_per_user", mode="before")
    @classmethod
    def blank_daily_limit_is_none(cls, v: object) -> object:
        """Read a blank ``AGENT_FACT_CHECK_DAILY_USD_PER_USER`` as no limit (FRE-2031).

        Args:
            v: The raw value from the environment.

        Returns:
            ``None`` for an empty or blank text, else the value unchanged.
        """
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Validate log level."""
        return validate_log_level(v)

    @field_validator("log_format")
    @classmethod
    def validate_log_format(cls, v: str) -> str:
        """Validate log format."""
        return validate_log_format(v)

    @field_validator("log_dir", "governance_config_path", mode="before")
    @classmethod
    def resolve_paths(cls, v: Path | str) -> Path:
        """Resolve relative paths to absolute."""
        return resolve_path(v)

    @field_validator("extra_permission_rules_path", mode="before")
    @classmethod
    def resolve_optional_path(cls, v: Path | str | None) -> Path | None:
        """Resolve a relative optional path to absolute; keep an unset value unset."""
        if v is None or v == "":
            return None
        return resolve_path(v)

    # LLM Client
    slm_base_url: str | None = Field(
        default=None,
        description=(
            "Base URL of the SLM (local-model) server for THIS deployment (ADR-0132 D4). "
            "Deliberately has no default: the value it replaced "
            "(llm_base_url, a loopback LM Studio address) was unreachable from every "
            "deployment and nothing noticed, which is the defect ADR-0132 exists to close. "
            "Each deployment declares its own — cloud resolves to the internal Caddy egress "
            "block (which injects the Cloudflare Access service token), local to a direct SLM "
            "URL, eval to its compose-declared endpoint, and APP_ENV=test to the FRE-375 "
            "fixture value so tests never address the tunnel. This is an ORIGIN "
            "(scheme://host[:port]) with no /v1 suffix — callers that speak the "
            "OpenAI API append their own path."
        ),
    )
    llm_timeout_seconds: int = Field(default=120, ge=1, description="Request timeout")
    llm_max_retries: int = Field(default=3, ge=0, description="Maximum retry attempts")
    llm_session_id_prefix: str = Field(
        default="",
        description=(
            "FRE-1925: put this in front of every X-Session-Id value that a model request carries "
            "(chat client and reranker), so the model server's owner can exclude evaluation "
            "traffic. A request with no session carries the prefix and `system`. Empty (the "
            "default) changes nothing: production sends the session id as it is. The Mac "
            "evaluation stack sets `seshat-eval-`."
        ),
    )
    local_inference_concurrency_cap: int | None = Field(
        default=None,
        ge=1,
        description=(
            "FRE-1925: an upper bound on the in-flight ceiling of every local-placement provider "
            "and deployment in the inference concurrency controller. None (the default) leaves "
            "the catalog values (config/models.yaml). The Mac evaluation stack sets 1: the model "
            "server there takes one request at a time. The cap applies per process: two gateways "
            "that share one model server need one running at a time. It never raises a ceiling "
            "and never touches a cloud provider."
        ),
    )
    prefix_warmup_enabled: bool = Field(
        default=True,
        description=(
            "FRE-1815: when a session opens or its Seshat effort level changes, send one "
            "prefill-only request (max_tokens 1) to the local primary, so that the model "
            "server holds the stable prompt start before the first question. Only a local "
            "primary is warmed. Set AGENT_PREFIX_WARMUP_ENABLED=false to turn it off."
        ),
    )
    prefix_warmup_window_minutes: int = Field(
        default=10,
        ge=1,
        description=(
            "FRE-1815: a prompt start that a turn or a warm-up used in this window counts as "
            "warm. No warm-up is sent for it, and one session and level get one warm-up per window."
        ),
    )
    prefix_warmup_timeout_seconds: int = Field(
        default=300,
        ge=5,
        description=(
            "FRE-1815: wall-clock bound of one warm-up request, in seconds. A cold read of the prompt "
            "start takes about 15 s. The early read of a long conversation on Splash (FRE-2033) "
            "reads up to about 70,000 tokens at about 300 tokens per second, which is about "
            "240 s, so the default leaves room for it."
        ),
    )
    llm_no_think_suffix: str = Field(
        default="/no_think",
        description=(
            "Optional suffix token appended to prompts to discourage 'thinking' / long reasoning. "
            "Works for some models (e.g., Qwen3) when placed at the end of the prompt."
        ),
    )
    llm_append_no_think_to_tool_prompts: bool = Field(
        default=False,
        description=(
            "If true, append llm_no_think_suffix to tool-request prompts and post-tool synthesis prompts "
            "to reduce latency and reasoning verbosity. Default False (FRE-434): the primary now runs "
            "with reasoning enabled and the sub-agent is an instruct variant, so /no_think is unnecessary; "
            "it is also a byte-identity hazard for the ADR-0081 §D2 frozen layout (it rewrites the current "
            "last user message each turn). Re-enable per deployment only if a no-think model is reintroduced."
        ),
    )

    # Orchestrator
    orchestrator_task_timeout_seconds: int = Field(
        default=900,
        ge=1,
        description=(
            "Total-turn wall-clock deadline (FRE-973). Enforced in step_llm_call: a "
            "model call is bounded to the turn's remaining budget via asyncio.wait_for, "
            "and once the budget is exhausted no further LLM call is attempted — the "
            "turn stops with whatever tool_results were gathered rather than running "
            "to a provider timeout. Raised from the scaffolding-era 300 (which would "
            "clip legitimate long turns, e.g. multi-minute artifact builds) to 900."
        ),
    )
    orchestrator_turn_lifetime_seconds: int = Field(
        default=1800,
        ge=1,
        description=(
            "ADR-0142 D4a, ADR-0143 D4: absolute wall-clock cap on the orchestrator's work, "
            "from turn_started_monotonic. Never extended by anything — including a credited "
            "pause — unlike orchestrator_task_timeout_seconds. It binds four places: the "
            "in-flight primary call, a constraint pause (which resolves immediately to its "
            "safe default), the tool-iteration-limit gate, and the pre-step check before each "
            "state-driver step except synthesis. Each routes the turn to synthesis. It does "
            "not cancel a tool already in flight. The bound on the whole request task is "
            "service_request_task_lifetime_seconds."
        ),
    )
    service_request_task_lifetime_seconds: int = Field(
        default_factory=lambda data: data.get("orchestrator_turn_lifetime_seconds", 1800) + 300,
        ge=1,
        description=(
            "ADR-0143 D2: stage-one wall-clock bound on a chat request task, from its insertion "
            "in the request-task registry. Cooperative: it cancels the task body, so a body that "
            "suppresses cancellation is not ended by it. Must exceed "
            "orchestrator_turn_lifetime_seconds, so the orchestrator's cap fires first on a "
            "long but live turn. Default: that cap plus 300 seconds."
        ),
    )
    service_request_close_timeout_seconds: int = Field(
        default=10,
        ge=1,
        description=(
            "ADR-0143 D1/D3: the budget for one close step. It bounds the lock wait and the DONE "
            "append in emit_done, the degraded stream close (half for the sentinel put, half "
            "for the raw socket close), the gap between the stage-one and stage-two deadlines, "
            "and the waits at service shutdown."
        ),
    )
    orchestrator_creditable_pause_limit: int = Field(
        default=3,
        ge=0,
        description=(
            "ADR-0142 D4a: turn-wide cap (across every constraint, not per-constraint) on "
            "how many pauses may credit their wait back to orchestrator_task_timeout_seconds. "
            "Pauses beyond the limit still function and are still offered; their wait is "
            "charged to the work budget as it was before D4a. Prevents "
            "'900s of work + N x 180s of waiting' with no bound on N."
        ),
    )
    orchestrator_max_tool_iterations: int = Field(
        default=25,
        ge=0,
        description=(
            "Maximum tool execution iterations per user request (prevents tool loops). "
            "Raised to 25: compound telemetry/analysis tasks can need 15+ sequential calls. "
            "At max-2, a budget warning is added to the last tool result (FRE-1524). "
            "At max+1, a forced LLM synthesis pass "
            "runs with tool_choice='none' (retaining tools on cache-enabled backends, dropped "
            "otherwise) so gathered results are never silently discarded."
        ),
    )
    orchestrator_max_tool_iterations_local: int = Field(
        default=50,
        ge=0,
        description=(
            "FRE-1863 (owner, 2026-12-16): the tool-iteration ceiling of a turn whose answering "
            "deployment is local (local provider, no price in config/models.yaml). Replaces "
            "orchestrator_max_tool_iterations for that turn. A local call costs nothing per "
            "token, and a long build turn needs about 50 rounds. A paid deployment keeps "
            "orchestrator_max_tool_iterations. The spend_threshold pause does not apply on a "
            "local turn."
        ),
    )
    orchestrator_spend_threshold: int = Field(
        default=6,
        ge=1,
        description=(
            "ADR-0142 D2/D3 (FRE-1393): tool-iteration count that, once reached, raises the "
            "spend_threshold constraint pause -- once per turn -- asking the user whether to "
            "continue or answer now. Not raised when the answering deployment is local "
            "(FRE-1863): a local call has no price to review. A count, not a cost estimate: "
            "twenty cheap calls and twenty expensive ones trip it alike (deliberate, per D2). Sized from the ADR's "
            "own measurement: across 504 conversational turns the average was 1.42 iterations "
            "and 13 sat at or above 6, so a threshold in that region asks rarely. Must sit "
            "strictly below orchestrator_max_tool_iterations (refused at load otherwise)."
        ),
    )
    sub_agent_max_tool_iterations: int = Field(
        default=20,
        ge=0,
        description=(
            "FRE-1389 AC-2, FRE-1496: the sub-agent tool loop's outer bound. "
            "ADR-0157 D3: a Seshat effort level (config/seshat_effort.yaml) sets the "
            "round budget of a chat turn; this field is the ceiling of every level "
            "(the gateway refuses to start when a level is above it) and the budget "
            "outside a chat turn. It also sizes the helper's outer deadline. "
            "Deliberately separate from orchestrator_max_tool_iterations, the primary "
            "turn's ceiling."
        ),
    )
    sub_agent_rounds_by_thoroughness: dict[Thoroughness, int] = Field(
        default_factory=dict,
        description=(
            "ADR-0150 D3: an explicit round budget per thoroughness level (quick, "
            "standard, thorough). A level not set here reads sub_agent_max_tool_iterations "
            "(see sub_agent_rounds_for), so by default every level equals the cap and "
            "nothing changes on merge. Each value is refused at load when above the cap. "
            "Env form: AGENT_SUB_AGENT_ROUNDS_BY_THOROUGHNESS='{\"quick\": 2}'. "
            "ADR-0157 D3: must stay empty while Seshat effort levels set the budget; "
            "the gateway refuses to start when it is set."
        ),
    )
    sub_agent_researcher_min_search_rounds: int = Field(
        default=0,
        ge=0,
        description=(
            "FRE-1561: when above 0, the researcher worker's system prompt tells a "
            "standard-level worker to make at least this many rounds of searches before it "
            "applies its stop rule. 0 (the default) leaves the prompt byte-identical to "
            "today's. A prompt instruction, not an enforced floor. Env form: "
            "AGENT_SUB_AGENT_RESEARCHER_MIN_SEARCH_ROUNDS=5."
        ),
    )
    sub_agent_context_reserve_tokens: int = Field(
        default=16000,
        ge=0,
        description=(
            "FRE-1522: token headroom the sub-agent tool loop keeps below a worker "
            "deployment's catalog context_length. Before each round, the loop estimates "
            "the next prompt size; once that size plus the largest round so far (FRE-1921) "
            "leaves under this many tokens of headroom it lands instead of starting a round "
            "it cannot finish (stop_reason=context_reserve), the same shape as the existing "
            "time reserve (ADR-0149 D3 move 4)."
        ),
    )
    sub_agent_landing_max_tokens: int = Field(
        default=4096,
        ge=1,
        description=(
            "FRE-1522: ceiling on every sub-agent landing call (the forced-synthesis "
            "call and the voluntary-stop schema landing, both in _write_landing_report). "
            "Combined via min() with the sub_agent role's own max_tokens override (8192, "
            "config/model_roles.yaml) so a landing can never run away to the role's full "
            "output ceiling -- ADR-0149's own incident had a schema-constrained landing "
            "produce 8,192 tokens of unclosed JSON against a median completion of 145."
        ),
    )

    # Route-trace ledger (FRE-452 / ADR-0088). The preview is a PII gate: when False
    # (default) the ledger stores only a SHA-256 pointer + counts, never raw stimulus text.
    route_trace_store_preview: bool = Field(
        default=False,
        description=(
            "PII gate for the route-trace ledger. When True, a bounded user-message "
            "preview is persisted to Postgres (widening the PII exposure surface); when "
            "False, only a SHA-256 pointer and character/message counts are stored."
        ),
    )
    route_trace_preview_chars: int = Field(
        default=280,
        ge=0,
        description="Max stimulus-preview length when route_trace_store_preview is enabled",
    )

    # Request Monitoring (ADR-0012)
    request_monitoring_enabled: bool = Field(
        default=True,
        description="Enable automatic request-scoped metrics monitoring for homeostasis control loops",
    )
    metrics_daemon_poll_interval_seconds: float = Field(
        default=5.0,
        gt=0,
        description="Continuous metrics daemon polling interval in seconds",
    )
    metrics_daemon_es_emit_interval_seconds: float = Field(
        default=30.0,
        gt=0,
        description="How often the metrics daemon emits SENSOR_POLL telemetry to ES",
    )
    metrics_daemon_buffer_size: int = Field(
        default=720,
        ge=1,
        le=10000,
        description="Metrics daemon ring buffer size",
    )
    mode_controller_enabled: bool = Field(
        default=True,
        description="Enable ADR-0055 mode controller (cg:mode-controller consumer + "
        "dual-write of metrics.sampled and mode.transition events). "
        "Defaults True — the full ADR-0055 pipeline is active in production.",
    )

    # ADR-0056 — Error Pattern Monitoring (Wave 2)
    error_monitor_enabled: bool = Field(
        default=True,
        description="Enable ADR-0056 error pattern monitor (cg:error-monitor subscribes "
        "to stream:consolidation.completed, scans ES, dual-writes EP-*.json files and "
        "stream:errors.pattern_detected events). Flip False if ES load spikes.",
    )
    error_monitor_window_hours: int = Field(
        default=24,
        ge=1,
        description="Trailing window (hours) for error-pattern ES aggregation.",
    )
    error_monitor_min_occurrences: int = Field(
        default=5,
        ge=1,
        description="Minimum event count for a (component, event, error_type) cluster "
        "to be emitted as an ErrorPatternDetectedEvent.",
    )
    error_monitor_max_patterns_per_scan: int = Field(
        default=50,
        ge=1,
        description="Hard cap on ErrorPatternDetectedEvent emissions per scan run.",
    )
    failure_path_reflection_enabled: bool = Field(
        default=True,
        description="Enable ADR-0056 Phase 2 GEPA-inspired failure-path reflection. "
        "Extends GenerateReflection with failure_excerpt inputs and "
        "failure_path_fix_what/location outputs. On by default since FRE-1608: with it "
        "off, every reflection read had_errors=False. Set False only as a kill switch.",
    )
    metrics_sampled_stream_maxlen: int = Field(
        default=720,
        ge=60,
        description="MAXLEN (approximate) on stream:metrics.sampled — matches MetricsDaemon "
        "ring-buffer depth (~1 h at 5 s).",
    )
    turn_observed_stream_maxlen: int = Field(
        default=10000,
        ge=100,
        description="MAXLEN (approximate) on stream:turn.observed — the ADR-0088 live "
        "observability stream (FRE-513). Best-effort; durability is the direct ledger write.",
    )
    turn_projector_enabled: bool = Field(
        default=True,
        description="Register the ADR-0088 live turn-observation projector (FRE-513). When "
        "off, the durable route-trace + api_costs writes still happen; only the live "
        "turn_status surface is absent (ADR-0088 D8).",
    )
    prompt_debug_capture_enabled: bool = Field(
        default=False,
        description="FRE-1614: write the full request of every model call (messages, tools, "
        "allow-listed parameters, usage) to telemetry/prompt_debug/ as one JSON file per "
        "call, kept 7 days. The files hold the owner's private content and never go to ES. "
        "Read them with `make prompt-show`. Off: nothing is written.",
    )
    mode_evaluation_interval_seconds: float = Field(
        default=30.0,
        gt=0,
        description="How often cg:mode-controller aggregates its window and calls "
        "ModeManager.evaluate_transitions. Unit: seconds.",
    )
    mode_window_size: int = Field(
        default=12,
        ge=1,
        le=720,
        description="Number of recent MetricsSampledEvent samples retained by "
        "cg:mode-controller for aggregation (12 × 5 s = 60 s window).",
    )
    mode_calibration_anomaly_threshold: int = Field(
        default=3,
        ge=1,
        description="Number of (from_mode, to_mode) edge transitions within 10 min "
        "that triggers a Captain's Log calibration proposal.",
    )

    # MCP Gateway
    mcp_gateway_enabled: bool = Field(
        default=False, description="Enable Docker MCP Gateway integration"
    )
    mcp_gateway_command: list[str] = Field(
        default_factory=lambda: ["docker", "mcp", "gateway", "run"],
        description="Command to run Docker MCP Gateway",
    )
    mcp_gateway_timeout_seconds: int = Field(
        default=60, ge=1, le=300, description="Timeout for MCP operations (seconds)"
    )
    mcp_gateway_enabled_servers: list[str] = Field(
        default_factory=list,
        description=(
            "MCP server ids to expose (empty = all). Matching uses tool name substrings, "
            "Linear tool metadata (linear.app), and built-in aliases for tools whose names "
            "omit the server id (see mcp_server_allowlist)."
        ),
    )

    # Native weather tool on Open-Meteo (FRE-1769)
    weather_timeout_seconds: int = Field(
        default=10,
        ge=1,
        description="Timeout for each Open-Meteo request of the weather tool (geocoding, forecast)",
    )
    # Native Google Calendar tools (FRE-1747). Both values empty: the tools are not offered.
    google_calendar_sa_key_b64: SecretStr | None = Field(
        default=None,
        description=(
            "Google service account key of the calendar tools (FRE-1747): the JSON key file, "
            "base64-encoded on one line. Unset leaves the four calendar_* tools out of the "
            "registry. Invalid text fails the settings load, with a message that holds no part "
            "of the value."
        ),
        json_schema_extra={"secret": True},
    )
    google_calendar_id: SecretStr | None = Field(
        default=None,
        description=(
            "The one Google calendar that the calendar tools read and write (FRE-1747). No tool "
            "argument names a calendar. Unset leaves the four calendar_* tools out of the registry."
        ),
        json_schema_extra={"secret": True},
    )
    # Web search vendor prices (FRE-1656)
    brave_search_cost_per_call_usd: float = Field(
        default=0.005,
        ge=0,
        description=(
            "Cost of one Brave Search API request in USD, recorded in api_costs per "
            "web_search that used it (FRE-1656). List price $5 per 1,000 (ADR-0034)."
        ),
    )
    exa_search_cost_per_call_usd: float = Field(
        default=0.007,
        ge=0,
        description=(
            "Cost of one Exa /search request in USD, recorded in api_costs per web_search "
            "that used it (FRE-1656). List price $7 per 1,000, up to 10 results "
            "(exa.ai pricing page, read 2026-08-29)."
        ),
    )

    # Direct web search providers (FRE-1766): web_search calls Exa and Brave LLM Context
    # in parallel.
    exa_api_key: SecretStr | None = Field(
        default=None,
        description="Exa API key for web_search (FRE-1766). None leaves Exa out of every search.",
        json_schema_extra={"secret": True},
    )
    brave_api_key: SecretStr | None = Field(
        default=None,
        description=(
            "Brave Search API key for web_search's LLM Context calls (FRE-1766). None leaves "
            "Brave out of every search."
        ),
        json_schema_extra={"secret": True},
    )
    web_search_timeout_seconds: int = Field(
        default=12,
        ge=1,
        description=(
            "Total time limit of each web_search provider request, Exa or Brave (FRE-1766). "
            "Keep it below the tool's 15 s timeout, so a slow provider fails alone."
        ),
    )
    web_search_brief_exa_num_results: int = Field(
        default=10,
        ge=1,
        le=100,
        description=(
            "Exa numResults of a brief web_search: the default size, and the only size of a "
            "helper (FRE-1766, FRE-2036)"
        ),
    )
    web_search_brief_exa_max_characters: int = Field(
        default=800,
        ge=1,
        description=(
            "Exa highlights maxCharacters of a brief web_search: the default size, and the only "
            "size of a helper (FRE-1766, FRE-2036)"
        ),
    )
    web_search_brief_brave_max_tokens: int = Field(
        default=2048,
        ge=1,
        description=(
            "Brave maximum_number_of_tokens of a brief web_search: the default size, and the "
            "only size of a helper (FRE-1766, FRE-2036)"
        ),
    )
    web_search_full_exa_num_results: int = Field(
        default=10,
        ge=1,
        le=100,
        description=(
            "Exa numResults of a full web_search: the main model may ask for it, at most twice "
            "for each turn, and the facts check always uses it (FRE-1766, FRE-2036)"
        ),
    )
    web_search_full_exa_max_characters: int = Field(
        default=2000,
        ge=1,
        description=(
            "Exa highlights maxCharacters of a full web_search: the main model may ask for it, "
            "at most twice for each turn, and the facts check always uses it (FRE-1766, "
            "FRE-2036)"
        ),
    )
    web_search_full_brave_max_tokens: int = Field(
        default=8192,
        ge=1,
        description=(
            "Brave maximum_number_of_tokens of a full web_search: the main model may ask for it, "
            "at most twice for each turn, and the facts check always uses it (FRE-1766, "
            "FRE-2036)"
        ),
    )
    web_search_monthly_budget_usd: float = Field(
        default=10.0,
        gt=0,
        description=(
            "Soft monthly budget of web_search in USD (FRE-1768): the owner gets one ntfy alert "
            "in the UTC calendar month when the api_costs total for Exa plus Brave reaches it. "
            "Search continues; nothing blocks."
        ),
    )

    @field_validator("mcp_gateway_command", mode="before")
    @classmethod
    def parse_gateway_command(cls, v: str | list[str]) -> list[str]:
        """Parse gateway command from string or list.

        Handles:
        - JSON array: '["docker", "mcp", "gateway", "run"]'
        - Space-separated: "docker mcp gateway run"
        - Already a list: ["docker", "mcp", "gateway", "run"]
        """
        if isinstance(v, list):
            return v

        if isinstance(v, str):
            # Try JSON parsing first
            try:
                import json

                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError:
                pass

            # Fallback: split by whitespace
            return v.split()

        raise ValueError(f"Invalid gateway command type: {type(v)}")

    # Request Gateway & Expansion Budget (Phase 2.4)
    context_budget_max_tokens: int = Field(
        default=98304,
        ge=2000,
        description=(
            "Maximum context budget limit. Aligned to the SLM context_length "
            "(131K for qwen4-35b-a3b, FRE-1427) minus the 32768 generation "
            "reserve."
        ),
    )
    expansion_budget_max: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum request expansion budget (max decomposition depth)",
    )
    expansion_enabled: bool = Field(
        default=True,
        description=(
            "Whether worker expansion (HYBRID/DECOMPOSE) is allowed at all. "
            "False forces every turn to SINGLE with decomposition reason "
            "'expansion_disabled', before the decision matrix runs — a primary-only "
            "A/B study switch (FRE-1520/FRE-1517), not a governance mode (a mode change "
            "would confound the study by altering other behaviour too). Requires a "
            "process restart to take effect (settings are a cached singleton)."
        ),
    )
    # --- Expansion controller (ADR-0036) ---
    planner_timeout_seconds: float = Field(
        default=600.0,
        description=(
            "Max wall-clock time for the LLM planner phase in expansion controller. "
            "30.0 (the prior default) was sized for the retired thinking-disabled "
            "SUB_AGENT-bound planner call; FRE-1390 moved the call to PRIMARY "
            "(thinking-capable), and this wrapper's asyncio.wait_for() enforces its "
            "own deadline independently of the client's internal call timeout — so "
            "the old value kept truncating a long think via TimeoutError even after "
            "FRE-1413 removed the separate max_tokens cap. Matches "
            "the local primary entries' catalog default_timeout (config/models.yaml), "
            "sized there for '128K prefill + up to 32K thinking output'."
        ),
    )
    planner_history_max_chars: int = Field(
        default=60000,
        ge=0,
        description=(
            "Character budget for the conversation history rendered into the planner "
            "user message (FRE-1521, ADR-0154 D1). History is dropped whole-message "
            "from the oldest end once the budget is exceeded; the current query is a "
            "separate field and is never trimmed. The history also never receives more "
            "than what planner_input_max_chars leaves after the query and the digest."
        ),
    )
    planner_input_max_chars: int = Field(
        default=64000,
        ge=0,
        description=(
            "Total character bound on the planner user message: history, memory digest "
            "and query together, framing included (ADR-0154 D1). The query is never cut "
            "and the digest keeps its own bounds. The history receives what remains, up "
            "to planner_history_max_chars. When the query and the digest alone exceed "
            "this bound, the planner is not called and the attempt fails with reason "
            "'input_too_large'."
        ),
    )
    worker_queue_absorption_seconds: float = Field(
        default=25.0,
        description=(
            "Queue-wait allowance added to a sub-agent's generation budget to size its "
            "spawn-to-completion safety net (FRE-1374, re-derived by ADR-0145 D1). The "
            "generation budget itself is the sub_agent role's own default_timeout and is "
            "no longer duplicated in settings: worker_timeout_seconds (60s) pinned it on "
            "every SubAgentSpec and beat the role's declaration inside the client, so the "
            "role's budget could never bind. This field is the 25s half of what "
            "worker_hard_deadline_seconds expressed as a fixed 85 ('60s generation + 25s "
            "queue-wait absorption'; the live incident's worst observed wait was 22.8s). "
            "Fixing the sum rather than the allowance made the net inert against any "
            "budget at or above it — max(85, 90) is 90, which is the generation timeout "
            "itself. Deriving the deadline keeps the margin for any binding value. The "
            "net is a defense-in-depth cap for a client that ignores timeout_s, not the "
            "primary timeout mechanism, and is per-worker with no arithmetic "
            "relationship to any other worker's timing (FRE-1380 serialized the fan-out "
            "itself)."
        ),
    )

    # --- Embedding & Reranker configuration (ADR-0035) ---
    # Model identity (id, endpoint) lives in config/models.yaml — ADR-0031.
    # Only runtime knobs belong here.
    embedding_dimensions: int = Field(
        default=1024,
        description=(
            "Embedding vector dimensions: 1024 native for Qwen3-Embedding-0.6B "
            "(local/private profile) and also the measured MRL sweet-spot for the "
            "managed Qwen3-Embedding-8B profile (nDCG@5 peaks at 1024, beating "
            "native 4096 -- FRE-826)"
        ),
    )
    dedup_similarity_threshold: float = Field(
        default=0.92,
        description="Cosine similarity threshold for entity deduplication",
    )
    reranker_enabled: bool = Field(
        default=True,
        description="Enable cross-attention reranker in memory query pipeline",
    )
    reranker_fallback_enabled: bool = Field(
        default=True,
        description=(
            "Try the reranker_fallback role (a /v1/rerank call to the model server) after the "
            "primary reranker fails (FRE-851). False skips it and returns the order as it came "
            "(passthrough), with a log line. The Mac eval stack sets False: that call goes "
            "around the one-request limit of the model server (FRE-1925)."
        ),
    )
    reranker_top_k: int = Field(
        default=10,
        description="Number of top candidates to re-score with reranker",
    )
    # --- Broad-recall relevance bound (ADR-0148 D4, FRE-1479) --------------------
    #
    # Its space is the SERVING RERANKER's own, and it is not comparable to
    # `proactive_memory_relevance_bound`, which lives in normalized Neo4j embedding space.
    # FRE-695 measured that "reranker score scales are arbitrary and not comparable across
    # arms", which is why ADR-0148 D4 carries one bound per path rather than one number.
    # The same reasoning forbids applying this bound to the reranker *fallback* model's
    # scores: the admission gate checks which model produced a score before comparing it.
    # Measured 2026-11-06 against Voyage rerank-3 over the FRE-670 probe set (FRE-1745; the
    # 2026-09-10 figures on rerank-2.5 were bound 0.338891, negative median 0.337891, 93.3%
    # admitted): it rejects the negative median (0.343176) and admits 93.3% of the 119
    # labelled positives, clearing D4's 90%. Both document populations clear it separately
    # too -- entity 94.7%, turn 91.9% -- so neither shape is dragging the other. See
    # docs/research/2026-09-10-fre-1479-reranker-relevance-calibration.md.
    broad_recall_relevance_bound: float | None = Field(
        default=0.344176,
        ge=0.0,
        le=1.0,
        description=(
            "ADR-0148 D4: minimum reranker score for an entity admitted by the broad-recall "
            "path. Calibrated against the serving reranker -- the committed source is "
            "config/calibration/broad_recall_relevance_bound.json, and config_guard's "
            "broad_recall_bound_calibration check binds this value to it. None means no "
            "calibration is in force and the gate does not fire; it never silently "
            "defaults to zero."
        ),
    )
    broad_recall_relevance_gate_enabled: bool = Field(
        default=True,
        description=(
            "ADR-0148 D4: apply the broad-recall relevance bound. Off restores the "
            "pre-FRE-1479 admission behaviour exactly, which is what makes the gate's own "
            "tests able to fail (a test passing both before and after a change proves "
            "nothing)."
        ),
    )

    # --- Entity-match relevance bound (ADR-0148 D4, FRE-1480) --------------------
    #
    # The entity-match path's own bound, in the SERVING RERANKER's own score space -- the
    # same component the broad-recall bound above is measured against, because
    # `_multipath_fused_recall`'s `path` argument is telemetry only and both paths run one
    # core. It is still a separate setting behind a separate artifact: ADR-0148 D4 carries
    # one bound per path and AC-10 names this artifact explicitly, the two cores are free
    # to diverge, and a recalibration of one path must not silently move the other's gate.
    #
    # Measured 2026-09-11 against Voyage rerank-2.5 by re-running FRE-1479's harness at
    # --artifact config/calibration/entity_match_relevance_bound.json. It reproduced that
    # run exactly -- bound 0.338891, 93.3% of 119 labelled positives admitted (entity 93.0%,
    # turn 93.5%), negative median 0.337891 -- which is a reproducibility result about the
    # endpoint, not independent evidence about this path's population. FRE-1745 (2026-11-06)
    # took the same shortcut on Voyage rerank-3: one FRE-1479 run wrote this artifact and the
    # broad-recall artifact -- bound 0.344176, 93.3% admitted, negative median 0.343176. See
    # docs/research/2026-09-11-fre-1480-entity-match-relevance-value.md.
    #
    # NOT comparable to `proactive_memory_relevance_bound`, which lives in normalized Neo4j
    # embedding space (FRE-695: reranker scales are "arbitrary and not comparable").
    entity_match_relevance_bound: float | None = Field(
        default=0.344176,
        ge=0.0,
        le=1.0,
        description=(
            "ADR-0148 D4: minimum reranker score for an item admitted by the entity-match "
            "path. Calibrated against the serving reranker -- the committed source is "
            "config/calibration/entity_match_relevance_bound.json, and config_guard's "
            "entity_match_bound_calibration check binds this value to it. None means no "
            "calibration is in force and the gate does not fire; it never silently "
            "defaults to zero."
        ),
    )
    entity_match_relevance_gate_enabled: bool = Field(
        default=True,
        description=(
            "ADR-0148 D4: apply the entity-match relevance bound. Off restores the "
            "pre-FRE-1480 admission behaviour exactly, which is what makes the gate's own "
            "tests able to fail (a test passing both before and after a change proves "
            "nothing)."
        ),
    )
    reranker_input_cap: int = Field(
        default=25,
        ge=1,
        description=(
            "FRE-672: max candidates passed *into* the cross-attention reranker per "
            "recall. The reranker cross-attends over every document it receives, so "
            "its latency scales with this cap, not with recall_candidate_cap. Only "
            "the top-N candidates by vector score are reranked; the rest pass through "
            "on their vector+recency score. Small by design (positives sit in the "
            "high-vector-score head); calibrated against recall@5 in FRE-655's A/B. "
            "FRE-696 lowered 50->25: the FRE-696 latency curve showed the 4B-mxfp8 "
            "reranker costs ~0.11s/candidate, so 25 bounds per-recall rerank to ~2.8s "
            "now that recall returns real volume (the 50 cap was set while recall was "
            "empty under the FRE-673 auth bug and never bit)."
        ),
    )

    # --- Relevance-bounded recall (ADR-0100 / FRE-653) ---
    relevance_bounded_recall_enabled: bool = Field(
        default=False,
        description=(
            "ADR-0100: build the query_memory candidate set by relevance "
            "(vector top-k over entity_embedding unioned with the entity-name "
            "match, recency cutoff removed, recency demoted to a ranking weight) "
            "instead of by recency. Default off reproduces legacy recency-gated "
            "recall exactly."
        ),
    )
    recall_similarity_floor: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description=(
            "ADR-0100: minimum cosine similarity for a vector-expanded recall "
            "candidate entity. Config-driven and embedder-calibrated — never "
            "hardcoded. Entities below the floor are dropped before turn "
            "expansion. 0.0 = no floor (legacy-equivalent); calibrated in FRE-655."
        ),
    )
    embedding_backfill_enabled: bool = Field(
        default=True,
        description=(
            "FRE-659 (extended to Claims by FRE-768): periodically re-embed entities "
            "and Claims whose embedding is missing or zero-vectored (baked during an "
            "embedder outage). Idempotent and outage-safe (persists only a non-zero "
            "vector, under a guard that never clobbers a fresher concurrent write). "
            "Default on; off-switch for the recall substrate."
        ),
    )
    recall_per_entity_turn_cap: int = Field(
        default=10,
        ge=1,
        le=100,
        description=(
            "ADR-0100: max turns expanded per candidate entity (most-recent), "
            "before relevance ranking. Bounds the candidate set so distractors "
            "under other entities cannot crowd out the relevant turn. "
            "Config-driven so FRE-655 can calibrate without a code change."
        ),
    )
    recall_candidate_cap: int = Field(
        default=500,
        ge=1,
        le=5000,
        description=(
            "ADR-0100: hard backstop on total relevance-bounded recall candidates "
            "after per-entity expansion. The candidate set is ordered by entity "
            "relevance (then recency) before this cap, so the cap keeps the most "
            "relevant turns. Config-driven so FRE-655 can calibrate it."
        ),
    )

    # --- Structural / closed-axis retrieval arm (ADR-0104 AC-4 / FRE-707) ---
    structural_arm_enabled: bool = Field(
        default=False,
        description=(
            "ADR-0104 / FRE-707: master gate for the closed-axis structural recall "
            "arm (entity type + recency-as-predicate + relationship hops). Ships "
            "flag-dark: default off means the arm is never invoked and contributes "
            "no candidates. Enabled only once the multi-path fusion core (FRE-722/724) "
            "wires it in, under the FRE-433 flag->verified->rollout discipline."
        ),
    )
    structural_type_predicate_enabled: bool = Field(
        default=False,
        description=(
            "ADR-0104 AC-4 / ADR-0103 §4: gates the entity-type sub-predicate of the "
            "structural arm. Off until the type axis is closed by contract (FRE-637). "
            "When on, the type predicate is SAFE by construction — it narrows to the "
            "requested types but never drops rows whose entity_type is ''/'Unknown', "
            "so an unenforced-type entity is never silently lost."
        ),
    )
    structural_arm_top_k: int = Field(
        default=50,
        ge=1,
        le=500,
        description=(
            "FRE-707 / design spec §3.3: per-arm retrieval depth for the structural "
            "arm's ranked list, matching the multi-path arm depth default (50). "
            "Config-driven per ADR-0031."
        ),
    )
    structural_class_predicate_enabled: bool = Field(
        default=False,
        description=(
            "ADR-0115 D6 / FRE-866: gates the entity-class (World/Personal) "
            "sub-predicate of the structural arm, now that Entity.class is "
            "persisted (FRE-864) and backfilled (FRE-865). Off by default. When "
            "on, the class predicate is SAFE by construction — it narrows to the "
            "requested class(es) but never drops rows whose class is NULL, so an "
            "unclassified entity is never silently lost."
        ),
    )

    # --- Multi-path recall seam (ADR-0104 AC-1/AC-3/AC-5/AC-6 / FRE-724) ---
    multipath_recall_enabled: bool = Field(
        default=False,
        description=(
            "ADR-0104 / FRE-724: master gate that routes the recall paths "
            "(query_memory_broad, query_memory, suggest_relevant) through the shared "
            "multi-path fused+reranked core instead of their single-path retrieval. "
            "Ships flag-dark: default off reproduces single-path recall exactly. "
            "Enabled only after master's FRE-489/670 live probe confirms the p50 "
            "latency ceiling (<=17s) and the noise-guard floor invariant hold "
            "(FRE-433 flag->verified->rollout discipline)."
        ),
    )

    # --- Lexical + multi-query retrieval arms (ADR-0104 AC-1/AC-3 / FRE-723) ---
    lexical_arm_enabled: bool = Field(
        default=False,
        description=(
            "ADR-0104 / FRE-723: master gate for the lexical full-text recall arm "
            "(Turn.user_message + Entity.name). Ships flag-dark: default off means "
            "the arm is never invoked. Enabled only once the multi-path fusion core "
            "(FRE-724) wires it in, under the FRE-433 flag->verified->rollout "
            "discipline."
        ),
    )
    memory_facts_enabled: bool = Field(
        default=False,
        description=(
            "FRE-2002: True adds a list `facts` to the entity-extraction instruction, stores each "
            "fact as a `:Fact` node with who said it, and lets search_memory return the facts "
            "that fit the query (key `facts`) beside the passages. Off by default: the "
            "extraction prompt is byte for byte the same, nothing is written and the result of "
            "search_memory is the same as before. With the switch off, the facts that are "
            "already stored are not read."
        ),
    )
    memory_search_passages_enabled: bool = Field(
        default=False,
        description=(
            "FRE-2001: True lets search_memory read the original messages, question and answer, "
            "of the best turns through the full-text index turn_message_fulltext, and return the "
            "passages that fit the query (key `passages`). Off by default: the result is the "
            "same as before. The index is built at every start, whatever this switch says."
        ),
    )
    multiquery_arm_enabled: bool = Field(
        default=False,
        description=(
            "ADR-0104 / FRE-723: master gate for the multi-query paraphrase recall "
            "arm. Ships flag-dark: default off means the arm is never invoked. "
            "Enabled only once the multi-path fusion core (FRE-724) wires it in."
        ),
    )
    multipath_arm_top_k: int = Field(
        default=50,
        ge=1,
        le=500,
        description=(
            "ADR-0104 / design spec §3.3: per-arm retrieval depth, shared across "
            "the lexical and multi-query arms (and the multi-query arm's "
            "per-variant dense sub-search depth) per the spec's single symmetric "
            "knob. The already-shipped structural arm (FRE-707) predates this and "
            "keeps its own structural_arm_top_k, not unified here."
        ),
    )
    multipath_paraphrase_count: int = Field(
        default=3,
        ge=1,
        le=10,
        description=(
            "ADR-0104 / design spec §3.3: number of query variants (the original "
            "plus paraphrases) the multi-query arm fans through the dense arm. "
            "Paraphrases are generated by the local SUB_AGENT model, never the "
            "primary. Set to 1 to use only the original query (paraphrase "
            "generation skipped)."
        ),
    )
    multipath_rrf_k: int = Field(
        default=60,
        ge=0,
        description=(
            "ADR-0104 / design spec §3.2: the RRF constant k, config-driven per "
            "ADR-0031 rather than relying on memory.fusion.DEFAULT_RRF_K. Tunable "
            "only via the FRE-489/670 probe as a regression instrument, never an "
            "optimization target (ADR-0103 §7)."
        ),
    )

    # --- Artifact substrate (ADR-0069 / FRE-227) ---
    # R2 (Cloudflare) holds the bytes; Postgres holds the metadata canon.
    # The agent talks to R2 via aiobotocore. The cloud-side Worker resolves
    # /{artifact_id} by calling back to /internal/artifacts/{id} on the
    # gateway with `X-Internal-Token: <artifact_resolve_internal_token>`.
    # All values are populated by the laptop-side terraform half (see the
    # sibling Linear ticket for FRE-227); when unset the notes_* tools are
    # not registered, see tools/__init__.py.
    r2_endpoint_url: str | None = Field(
        default=None,
        description="R2 S3-compatible endpoint, e.g. https://<account>.r2.cloudflarestorage.com",
    )
    r2_bucket_name: str = Field(
        default="seshat-artifacts",
        description="R2 bucket name for the artifact substrate",
    )
    r2_access_key_id: str | None = Field(
        default=None, description="R2 access key id (S3 SDK credential)"
    )
    r2_secret_access_key: str | None = Field(
        default=None,
        description="R2 secret access key (S3 SDK credential)",
        json_schema_extra={"secret": True},
    )
    r2_region: str = Field(
        default="auto",
        description="R2 region. R2 ignores the value but the S3 SDK requires one ('auto').",
    )
    artifacts_public_base_url: str | None = Field(
        default=None,
        description="Public Worker URL prefix, e.g. https://artifacts.example.com",
    )
    artifact_resolve_internal_token: str | None = Field(
        default=None,
        description=(
            "Shared secret the Worker presents to /internal/artifacts/{id}. "
            "Constant-time compared via secrets.compare_digest on the gateway side."
        ),
        json_schema_extra={"secret": True},
    )
    # ADR-0153 Amendment 1 (FRE-1782): share links for anyone.
    share_public_base_url: str | None = Field(
        default=None,
        description=(
            "Public base URL of the share hostname, e.g. https://share.example.com. A link URL is "
            "{base}/s/{token}. Unset: creating a link returns 503 (ADR-0153 L3)."
        ),
    )
    share_link_creator_emails: list[str] = Field(
        default=[],
        description=(
            "Verified emails, besides the owner, that may create, list and revoke their own share "
            "links (ADR-0153 L9). A JSON list, set in .env only. Empty: only the owner."
        ),
    )
    upload_max_size_bytes: int = Field(
        default=52_428_800,  # 50 MiB
        description="Maximum allowed user-upload file size in bytes (FRE-369).",
    )
    artifact_envelope_probe_enabled: bool = Field(
        default=True,
        description=(
            "Probe the served artifact URL after every commit and emit the "
            "artifact_envelope_integrity event (FRE-512, ADR-0089 D5). The probe "
            "is never load-bearing — failures log, the commit succeeds."
        ),
    )
    artifact_envelope_probe_timeout_s: float = Field(
        default=2.0,
        gt=0.0,
        le=30.0,
        description=(
            "Worst-case latency tax the envelope probe may add to an artifact "
            "commit. Kept tight: the commit already spends seconds in R2 + "
            "embedding; on timeout the event reports probe_status=probe_failed."
        ),
    )
    artifact_draft_max_tokens: int = Field(
        default=32768,
        ge=1024,
        le=65536,
        description=(
            "Max output tokens for the artifact-draft HTML sub-agent (ADR-0077). "
            "Raised from 16384 (FRE-478): observed artifacts reached ~31k output "
            "tokens (trace a0a07227), forcing an unintended cap-hit + continuation "
            "call. 32768 fits a typical artifact in one generation and matches the "
            "cloud claude-sonnet-4-6 model-def ceiling; the local SLM server is "
            "loaded with a ~65k context window, so 32768 + ~5k input stays well "
            "within it. Reservation is unaffected (cost_estimator uses "
            "min(max_tokens, default_output_tokens))."
        ),
    )
    attachment_image_max_pixels: int = Field(
        default=1568,
        gt=0,
        description=(
            "Per-image long-edge pixel cap before encoding (ADR-0101 §6, FRE-666). "
            "An over-limit image is downscaled (aspect-preserving) below this "
            "before the byte-size check. Matches Anthropic's own vision downscale "
            "threshold."
        ),
    )
    attachment_image_max_bytes: int = Field(
        default=5_242_880,  # 5 MiB
        gt=0,
        description=(
            "Per-image byte-size cap after downscale/base64-encode (ADR-0101 §6, "
            "FRE-666). An image still over this cap after downscale is rejected "
            "with a user-visible AttachmentUnsupportedError."
        ),
    )
    attachment_max_images_per_turn: int = Field(
        default=4,
        gt=0,
        description=(
            "Max raster images resolved per turn (ADR-0101 §6, FRE-666). Excess "
            "images (beyond the first N in submitted order) are dropped with "
            "disclosure."
        ),
    )
    attachment_max_total_payload_bytes: int = Field(
        default=15_728_640,  # 15 MiB
        gt=0,
        description=(
            "Total per-turn resolved-image payload cap across all images, "
            "measured post-base64-encode (ADR-0101 §6, FRE-666), independent of "
            "the per-image byte cap. Trailing images that would exceed it are "
            "dropped with disclosure."
        ),
    )
    attachment_cost_confirmation_threshold_usd: float = Field(
        default=0.50,
        ge=0.0,
        description=(
            "Pre-flight cloud-attachment cost above which the agent asks the user to "
            "confirm before spending, rather than proceeding silently (ADR-0101 §8b / "
            "FRE-691). A single image (~1600 tokens ≈ $0.005) is far below this, so the "
            "gate mainly bounds multi-image turns and the pricier ADR-0102 PDF path. "
            "Owner-tunable via AGENT_ATTACHMENT_COST_CONFIRMATION_THRESHOLD_USD."
        ),
    )
    document_text_density_floor_per_page: int = Field(
        default=100,
        gt=0,
        description=(
            "Per-page character-count floor used to classify a PDF as Tier 1 (text "
            "extraction) vs Tier 2 (vision) (ADR-0102 §1, FRE-683). Applied in "
            "aggregate: a document is Tier 1 when its total extracted character count "
            "is at or above floor_per_page * page_count. Config-tunable per the ADR's "
            "own mitigation for the mis-classified-text-layer risk."
        ),
    )
    document_max_pages_per_turn: int = Field(
        default=40,
        gt=0,
        description=(
            "Tier-2 (vision) page budget per turn (ADR-0102 §4, FRE-683). min()'d "
            "against the Anthropic provider hard limit (100 pages) at call time; "
            "pages beyond the budget are selected against by salience, not first-N."
        ),
    )
    document_page_max_pixels: int = Field(
        default=1568,
        gt=0,
        description=(
            "Per-page rasterization long-edge pixel cap before encoding (ADR-0102 §5, "
            "FRE-683), rasterize delivery only. Independent of "
            "attachment_image_max_pixels — a PDF page is a distinct guardrail "
            "dimension from an uploaded photo."
        ),
    )
    document_page_max_bytes: int = Field(
        default=5_242_880,  # 5 MiB
        gt=0,
        description=(
            "Per-page encoded byte-size cap after downscale/base64-encode (ADR-0102 "
            "§5, FRE-683), rasterize delivery only. A page still over this cap after "
            "downscale is dropped with disclosure."
        ),
    )
    document_max_total_payload_bytes: int = Field(
        default=15_728_640,  # 15 MiB
        gt=0,
        description=(
            "Total per-turn Tier-2 payload cap (ADR-0102 §5, FRE-683) across "
            "rasterized pages or the native PDF block, independent of the per-page "
            "cap. Rasterize delivery drops trailing pages with disclosure; native-PDF "
            "delivery rejects the whole document with disclosure."
        ),
    )
    document_max_extracted_text_chars: int = Field(
        default=200_000,
        gt=0,
        description=(
            "Tier-1 extracted-text character cap (ADR-0102 §5, FRE-683). Over-cap "
            "text is trimmed to the cap with disclosure, never sent unbounded."
        ),
    )

    # Paths (for domain config loaders)
    governance_config_path: Path = Field(
        default=Path("config/governance"), description="Path to governance config directory"
    )
    extra_permission_rules_path: Path | None = Field(
        default=None,
        description=(
            "A second permission rules file whose deny, ask and allow lists are added after "
            "permissions.yaml (ADR-0156 D8.5). The eval stack sets it to its own rules file. "
            "Env var: AGENT_EXTRA_PERMISSION_RULES_PATH"
        ),
    )

    # Service Configuration
    service_port: int = Field(
        default=9000,
        description="Service port number (9000 to avoid conflict with LLM server on 8000)",
    )
    service_url: str = Field(
        default="http://localhost:9000",
        alias="SERVICE_URL",
        description="Base URL for service-facing clients (CLI service client).",
    )

    # Conversation continuity (Phase 2.6)
    conversation_max_history_messages: int = Field(
        default=20,
        ge=1,
        description="Maximum number of historical session messages to hydrate into orchestrator memory.",
    )
    # FRE-1990: the tool results of earlier turns stay in the conversation.
    conversation_keep_tool_results: bool = Field(
        default=False,
        description=(
            "True keeps the tool results of earlier turns in the conversation until the history "
            "limit (FRE-1990). False keeps today's form: the user text and the answer of the last "
            "conversation_max_history_messages messages, and no tool result."
        ),
    )
    conversation_search_evicted_results: bool = Field(
        default=False,
        description=(
            "True searches the removed originals of earlier tool results for the question of the "
            "new turn and hands the best pieces to the model (FRE-1990). It works only with "
            "conversation_keep_tool_results on, and only when the history holds a result that is "
            "no longer whole. No model runs in the search."
        ),
    )
    conversation_short_versions: bool = Field(
        default=False,
        description=(
            "True lets the local model write one short version of each large tool result after "
            "the turn, and shows that version in place of the one line when the history limit "
            "evicts the result (FRE-1993). It works only with conversation_keep_tool_results on "
            "and a local primary. It needs migration 0059. The version is fixed when the result "
            "is evicted. A call that fails or is cut leaves the one line."
        ),
    )
    conversation_history_limit_tokens: int = Field(
        default=60_000,
        ge=1_000,
        description=(
            "Largest history, in estimated tokens (tiktoken cl100k, which reads 12 to 23 percent "
            "below the Qwen count), that a local model reads when conversation_keep_tool_results "
            "is on (FRE-1990). Older tool results become short stubs, then whole old turns go. "
            "A paid model reads no kept tool result: that is a rule, not a setting."
        ),
    )

    context_window_max_tokens: int = Field(
        default=48000,
        ge=500,
        description=(
            "Maximum context token budget for conversation messages before each LLM call. "
            "FRE-1427: down from 96000 now that the served window is 131072, not 262144 — "
            "the freed KV budget buys conversation_max_history_messages depth (10 -> 20) "
            "instead of a window ceiling real turns never reached. Leaves headroom against "
            "the primary qwen4-35b-a3b's 131k window for system prompt, tool "
            "definitions, skill blocks, memory slab, and response generation. Calibrate per "
            "model profile via env override."
        ),
    )
    conversation_context_strategy: str = Field(
        default="truncate",
        description="Context window strategy. Supported: 'truncate'.",
    )

    # Within-Session Progressive Context Compression (ADR-0061)
    within_session_compression_enabled: bool = Field(
        default=True,
        description=(
            "Enable head-middle-tail within-session compression (ADR-0061). "
            "Master kill switch — when False, hard-trigger is a no-op and "
            "soft-trigger reverts to pre-FRE-251 behaviour."
        ),
    )
    within_session_hard_threshold_ratio: float = Field(
        default=0.85,
        gt=0.0,
        le=1.0,
        description=(
            "Fire synchronous mid-orchestration compression when estimated "
            "tokens reach this fraction of the model window, less the model's output cap "
            "(ADR-0061 §D1; FRE-1863: no confirmation card, and the output cap is reserved). "
            "The estimate counts reasoning_content and the system prompt and tool overhead "
            "measured on the previous call."
        ),
    )
    within_session_min_tail_ratio: float = Field(
        default=0.25,
        ge=0.0,
        lt=1.0,
        description=(
            "Fraction of context_window_max_tokens reserved as the preserved "
            "tail in head-middle-tail compression (ADR-0061 §D3). The absolute "
            "tail floor is computed at runtime as int(ratio * "
            "context_window_max_tokens). Replaces the prior fixed "
            "within_session_min_tail_tokens=2000 which left almost no room "
            "for head and middle when context_window_max_tokens was 2048."
        ),
    )
    within_session_max_tail_ratio: float = Field(
        default=0.35,
        gt=0.0,
        lt=1.0,
        description=(
            "Upper bound on the preserved tail band as a fraction of "
            "context_window_max_tokens (ADR-0061 §D3, FRE-942). The tail used to "
            "have a floor (within_session_min_tail_ratio) but no ceiling, so a run "
            "of large trailing tool results could accumulate a verbatim tail many "
            "times the window (a real production compaction preserved 254,071 "
            "tokens in a 96,000 window). The ceiling bounds that accumulation; a "
            "single message that alone exceeds it is still kept, so the most recent "
            "message is never dropped outright. Must exceed "
            "within_session_min_tail_ratio."
        ),
    )
    within_session_pre_pass_threshold_tokens: int = Field(
        default=800,
        ge=0,
        description=(
            "Per-tool-message token threshold for the deterministic pre-pass "
            "replacement (ADR-0061 §D4)."
        ),
    )

    # Intra-turn tool-result compression (ADR-0085, FRE-475). Knobs modeled on
    # Anthropic's context-editing vocabulary. Master flag defaults OFF — the
    # feature rolls out only after the before/after A/B clears the gate.
    tool_result_compression_enabled: bool = Field(
        default=False,
        description=(
            "Master kill switch for intra-turn tool-result digestion (ADR-0085 §D7). "
            "When False, tool results enter the transcript verbatim (pre-FRE-475 behaviour). "
            "PARKED 2026-06-05 (FRE-486): ADR-0085 is parked dormant — do NOT enable on "
            "file-read-heavy workloads. The bash digest head/tail-truncates file content the "
            "model reads via cat/grep/sed, corrupting source (see ADR-0085 Decision Outcome). "
            "Safe only for large non-file outputs; revisit needs the allowlist redesign."
        ),
    )
    tool_result_digest_threshold_tokens: int = Field(
        default=1500,
        ge=0,
        description=(
            "Compress tool results whose estimated token count is at or above this "
            "(ADR-0085 §D7; open decision §1 — conservative 1.5–2k start)."
        ),
    )
    tool_result_digest_min_savings_tokens: int = Field(
        default=500,
        ge=0,
        description=(
            "Skip digestion that would not save at least this many tokens "
            "(Anthropic `clear_at_least` analogue; ADR-0085 §D1/§D7)."
        ),
    )
    tool_result_digest_pin_ttl_turns: int = Field(
        default=4,
        ge=1,
        description=(
            "Rounds a read→edit dependency pin survives before the read becomes "
            "eligible for digestion (abandonment bound; ADR-0085 §D4). PR-B."
        ),
    )
    tool_result_digest_put_timeout_ms: int = Field(
        default=2000,
        ge=1,
        description=(
            "Insertion-path ceiling for the R2 put before digest substitution; on "
            "timeout the result is left verbatim (ADR-0085 §D1). PR-B."
        ),
    )
    tool_result_digest_exclude_tools: list[str] = Field(
        default_factory=list,
        description="Tool names exempt from digestion (per-tool opt-out; ADR-0085 §D7).",
    )
    tool_result_digest_head_lines: int = Field(
        default=40,
        ge=0,
        description="Lines of stream head retained in a head/tail digest (ADR-0085 §D2).",
    )
    tool_result_digest_tail_lines: int = Field(
        default=20,
        ge=0,
        description="Lines of stream tail retained in a head/tail digest (ADR-0085 §D2).",
    )
    tool_result_digest_max_expand_tokens: int = Field(
        default=8000,
        ge=1,
        description=(
            "Cap on tokens returned by expand_tool_result re-expansion "
            "(anti-spike; ADR-0085 §D5). PR-B."
        ),
    )

    # Cache-aware frozen append-only layout (ADR-0081 §D2/D3, FRE-434). The
    # cache_frozen_layout_enabled A/B toggle was retired in FRE-941: the experiment
    # concluded (frozen won decisively — local KV reuse 0 → ~8,110+, cloud 13,916 →
    # median 19,542, quality flat) and the layout is now unconditional. The
    # scheduler-cadence knobs below remain configurable.
    cache_reset_min_run_turns_local: int = Field(
        default=12,
        ge=1,
        description=(
            "Anti-thrash floor for the cache-aware compaction scheduler on the local "
            "backend (ADR-0081 §D3): never fire a reset before this many turns. Local "
            "resets are expensive (full re-prefill) so runs are allowed to grow longer."
        ),
    )
    cache_reset_min_run_turns_cloud: int = Field(
        default=4,
        ge=1,
        description=(
            "Anti-thrash floor for the scheduler on the cloud backend (ADR-0081 §D3). "
            "Cloud resets are cheap (only the rewritten span re-creates) so it may "
            "compact tighter/sooner."
        ),
    )
    cache_frozen_accum_max_ratio: float = Field(
        default=0.50,
        gt=0.0,
        le=1.0,
        description=(
            "Hard token ceiling for accumulated frozen context as a fraction of "
            "context_window_max_tokens (ADR-0081 §D3 Decision 2). Hitting it forces a "
            "compaction reset regardless of the cost optimum, reserving headroom for "
            "the system prefix, the current volatile, and generation."
        ),
    )
    cache_quality_token_weight: float = Field(
        default=4000.0,
        ge=0.0,
        description=(
            "w_q (ADR-0081 §D3): token-equivalent of one FRE-407 quality point, used "
            "in the scheduler's marginal hold cost c = Δ_turn + w_q·Q_slope. Tuned "
            "post-deploy against the A/B harness. "
            "Currently inert — quality_slope is hardwired to 0.0 pending the "
            "per-compaction quality signal from FRE-554/570/572 (FRE-576 F3)."
        ),
    )

    # Database (Postgres)
    # Connects as `seshat_app`, a non-superuser role scoped to the public-schema
    # DML the app needs (ADR-0105 T1 / FRE-808). It is granted nothing on schema
    # sysgraph, so the app connection cannot reach the isolated System graph even
    # under a future bug. Admin/migration DDL uses `database_admin_url` below.
    database_url: str = Field(
        default="postgresql+asyncpg://seshat_app:seshat_app_dev_password@localhost:5432/personal_agent",
        description="PostgreSQL database URL — the restricted seshat_app app role (FRE-808)",
    )
    # Superuser credential for schema bootstrap + migrations (CREATE ROLE / CREATE
    # SCHEMA / SET ROLE), which the restricted app role cannot run. Never used by
    # request-path code — only by migration tooling and admin/DDL test fixtures.
    database_admin_url: str = Field(
        default="postgresql+asyncpg://agent:agent_dev_password@localhost:5432/personal_agent",
        description="PostgreSQL admin URL — the `agent` superuser for migrations/DDL (FRE-808)",
    )
    database_echo: bool = Field(default=False, description="Echo SQL queries (for debugging)")

    # sysgraph — isolated System-graph schema (ADR-0105 D2/FRE-714). A distinct
    # role/connection so the recall/user-facing role is never granted access
    # (physical isolation proven at the DB permission layer, AC-2).
    sysgraph_database_url: str = Field(
        default="postgresql+asyncpg://sysgraph_role:sysgraph_dev_password@localhost:5432/personal_agent",
        description="PostgreSQL URL for the isolated sysgraph schema (ADR-0105 D2). "
        "Connects as the dedicated sysgraph_role, never the app's main role.",
    )

    # Elasticsearch
    elasticsearch_url: str = Field(default="http://localhost:9200", description="Elasticsearch URL")
    # FRE-361: the Elasticsearch user of this process, one for each client (the gateway, the dev
    # broker, a host script). Sent as basic_auth by personal_agent.telemetry.es_client, never as
    # userinfo in the URL. Both unset means no credential (security off, or the eval Elasticsearch).
    elasticsearch_username: str | None = Field(
        default=None,
        description="Elasticsearch user of this process (FRE-361). None sends no credential.",
    )
    elasticsearch_password: SecretStr | None = Field(
        default=None,
        description=(
            "Elasticsearch password of this process (FRE-361). None sends no credential. On the "
            "`cloud` profile with `elasticsearch_security_enabled` the gateway refuses to start without it."
        ),
        json_schema_extra={"secret": True},
    )
    elasticsearch_security_enabled: bool = Field(
        default=False,
        description=(
            "Whether Elasticsearch security is on (FRE-361). The cloud compose file sets it from "
            "ES_SECURITY_ENABLED. The cloud gateway refuses to start without a password only when "
            "this is true, so a rebuild before the flip does not stop it."
        ),
    )
    elasticsearch_index_prefix: str = Field(
        default="agent-logs", description="Elasticsearch index prefix"
    )

    # OpenTelemetry trace egress (ADR-0129 D5, FRE-1070)
    otel_exporter_endpoint: str = Field(
        default="localhost:4319",
        description="OTLP gRPC endpoint of the OTel Collector, the single egress point for traces",
    )
    # Tempo query API, read by the measure_model_latency tool (FRE-1567)
    tempo_url: str = Field(
        default="http://localhost:3200",
        description="Tempo HTTP query API base URL (search only, read by measure_model_latency)",
    )
    captains_log_index_prefix: str = Field(
        default="agent-captains",
        description=(
            "Captain's Log Elasticsearch index prefix. "
            "Captures are stored as f'{prefix}-captures-YYYY.MM.DD'. "
            "Reflections are stored as f'{prefix}-reflections-YYYY.MM.DD'."
        ),
    )

    # Neo4j
    neo4j_uri: str = Field(default="bolt://localhost:7687", description="Neo4j connection URI")
    neo4j_user: str = Field(default="neo4j", description="Neo4j username")
    neo4j_password: str = Field(
        default="neo4j_dev_password",
        description="Neo4j password",
        json_schema_extra={
            "secret": True,
            "secret_default_allow": (
                "local-only dev convenience password; matches docker-compose.yml's own "
                "hardcoded fallback (NEO4J_AUTH: neo4j/${NEO4J_PASSWORD:-neo4j_dev_password}) "
                "— not a real credential"
            ),
        },
    )

    # Substrate isolation (FRE-375)
    allow_test_writes_to_prod_substrate: bool = Field(
        default=False,
        description=(
            "Emergency escape hatch: allow TEST environment, or a 'dev'/'test' "
            "substrate_profile (ADR-0112 AC-9, FRE-820), to connect to prod-fingerprint "
            "URIs. Set AGENT_ALLOW_TEST_WRITES_TO_PROD_SUBSTRATE=1 only when intentionally "
            "running tests against a prod-equivalent stack (e.g. acceptance tests on the VPS). "
            "Never set this in CI."
        ),
    )

    # ── Configurable substrate backends (ADR-0112 D3 / AC-2, FRE-816) ─────────
    # The backend-selection seam: config/substrate.yaml declares, per profile,
    # which backend every substrate component (postgres/neo4j/elasticsearch,
    # embedder/reranker/slm, vector_index) resolves to; src/personal_agent/
    # config/substrate.py resolves it. `substrate_profile` selects the active
    # profile; the AGENT_MANAGED_* fields carry the `managed` profile's targets
    # (optional — the owner's `private` default never needs them). All resolve
    # through AppConfig so the resolver never reads os.environ directly.
    substrate_profile: str = Field(
        default="private",
        description=(
            "Active substrate-backend profile (ADR-0112 D3): one of the profiles "
            "declared in config/substrate.yaml — 'private' (default, owner-controlled), "
            "'managed' (all components managed), 'managed_embedder' (storage stays local; "
            "only the embedder is managed — ADR-0112 AC-5/AC-6, FRE-821), 'dev', 'test'. "
            "Selects each component's backend with no code change."
        ),
    )
    managed_database_url: str | None = Field(
        default=None,
        description=(
            "PostgreSQL URL for the `managed` substrate profile (ADR-0112 D3). "
            "Unset by default — set only when running the managed profile."
        ),
        json_schema_extra={"secret": True},
    )
    managed_neo4j_uri: str | None = Field(
        default=None,
        description="Neo4j URI for the `managed` substrate profile (ADR-0112 D3). Unset by default.",
        json_schema_extra={"secret": True},
    )
    managed_elasticsearch_url: str | None = Field(
        default=None,
        description=(
            "Elasticsearch URL for the `managed` substrate profile (ADR-0112 D3). Unset by default."
        ),
        json_schema_extra={"secret": True},
    )
    managed_embedding_endpoint: str | None = Field(
        default=None,
        description=(
            "Embedder endpoint for the `managed` substrate profile (ADR-0112 D3 — e.g. the "
            "OVH AI Endpoints Qwen3-Embedding-8B base URL). Unset by default."
        ),
        json_schema_extra={"secret": True},
    )
    managed_embedding_token: str | None = Field(
        default=None,
        description=(
            "Bearer token for the managed embedder endpoint (ADR-0112 AC-5/AC-6, FRE-821 — "
            "e.g. the OVH AI Endpoints API token). Unset by default."
        ),
        json_schema_extra={"secret": True},
    )
    managed_embedding_model: str = Field(
        default="Qwen3-Embedding-8B",
        description=(
            "Model id sent to the managed embedder endpoint (ADR-0112 AC-5/AC-6, FRE-821). "
            "Must name the same weights revision as local_fallback_embedding_model — the "
            "config_guard identity check enforces this."
        ),
    )
    local_fallback_embedding_endpoint: str | None = Field(
        default=None,
        description=(
            "Same-model local fallback embedder endpoint (ADR-0112 D4/AC-6, FRE-821) — used "
            "only when the `managed_embedder` substrate profile's managed call fails. Unset "
            "by default (no fallback attempted until an operator provisions one)."
        ),
    )
    local_fallback_embedding_model: str = Field(
        default="Qwen/Qwen3-Embedding-8B",
        description=(
            "Model id requested from the local fallback embedder endpoint (ADR-0112 AC-6, "
            "FRE-821). Must name the same weights revision as managed_embedding_model — the "
            "config_guard identity check enforces this."
        ),
    )
    local_fallback_embedding_token: str | None = Field(
        default=None,
        description=(
            "Bearer token for the local fallback embedder endpoint (FRE-1750). Set only when "
            "the fallback is a billed provider such as Scaleway; the call is unauthenticated "
            "when unset. Unset by default."
        ),
        json_schema_extra={"secret": True},
    )
    managed_reranker_endpoint: str | None = Field(
        default=None,
        description="Reranker endpoint for the `managed` substrate profile (ADR-0112 D3). Unset by default.",
        json_schema_extra={"secret": True},
    )
    managed_slm_endpoint: str | None = Field(
        default=None,
        description="Harness-SLM endpoint for the `managed` substrate profile (ADR-0112 D3). Unset by default.",
        json_schema_extra={"secret": True},
    )
    owner_storage_allowlist: list[str] = Field(
        default=["postgres", "neo4j", "elasticsearch"],
        description=(
            "Owner-controlled storage hosts (ADR-0112 AC-1), checked in addition to "
            "loopback (always allowed). Each entry is an exact hostname or a CIDR "
            "range (e.g. '10.0.0.0/8'). Defaults to the Docker Compose service names "
            "the private profile's stores resolve to on the owner's VPS "
            "(docker-compose.cloud.yml). Enforced only when substrate_profile == "
            "'private'."
        ),
    )

    # Cloud API secrets (model identity lives in config/models.yaml — ADR-0031)
    anthropic_api_key: str | None = Field(
        default=None,
        description="Anthropic API key for Claude",
        json_schema_extra={"secret": True},
    )
    openai_api_key: str | None = Field(
        default=None,
        description="OpenAI API key",
        json_schema_extra={"secret": True},
    )
    voyage_api_key: str | None = Field(
        default=None,
        description=(
            "Voyage AI API key for the reranker role's Voyage rerank-3 primary "
            "target (FRE-851). None degrades that path to the Mac-tunnel fallback."
        ),
        json_schema_extra={"secret": True},
    )
    scaleway_secret_key: str | None = Field(
        default=None,
        description=(
            "Scaleway Generative APIs IAM secret key, sent as a Bearer token (FRE-1680). "
            "Unset by default: the scaleway models then do not list in the picker."
        ),
        json_schema_extra={"secret": True},
    )
    nextbit_api_key: str | None = Field(
        default=None,
        description=(
            "Nextbit API key, sent as a Bearer token to both Nextbit addresses (FRE-2047). "
            "Unset by default: the nextbit models then do not list in the picker. "
            "Env var: AGENT_NEXTBIT_API_KEY"
        ),
        json_schema_extra={"secret": True},
    )
    dev_broker_control_secret: str | None = Field(
        default=None,
        description=(
            "Shared secret of the dev-agent broker's control API (ADR-0159 D4.3, FRE-1683). "
            "The gateway sends it; the broker refuses to start without it."
        ),
        json_schema_extra={"secret": True},
    )
    dev_broker_control_url: str = Field(
        default="http://dev-broker:8701",
        description=(
            "The dev-agent broker's control API on cloud-sim (ADR-0159 D4.3). The gateway reaches "
            "a job's OpenCode server through its relay (FRE-1684)."
        ),
    )
    dev_broker_on_demand: bool = Field(
        default=True,
        description=(
            "The gateway starts the dev-agent broker for a job and stops it after an idle time "
            "(FRE-1984). False keeps the broker on all the time, as before: the gateway never stops "
            "an idle broker, and still starts it before a job if it is down."
        ),
    )
    dev_broker_container: str = Field(
        default="seshat-seshat-dev-broker-1",
        description=(
            "The name of the broker container that compose created (FRE-1984). The gateway runs "
            "`docker start` and `docker stop` on it, and only if it is the compose service "
            "`seshat-dev-broker`. It never creates it."
        ),
    )
    dev_broker_idle_stop_seconds: float = Field(
        default=600.0,
        ge=60.0,
        description=(
            "How long the broker stays up after the last job, the last call or its own start "
            "(FRE-1984). Then the gateway stops it."
        ),
    )
    dev_broker_start_timeout_seconds: float = Field(
        default=120.0,
        ge=10.0,
        description=(
            "The longest wait for the broker to start and answer its health route (FRE-1984). A "
            "job ends with `broker_not_started` when it passes."
        ),
    )
    dev_agent_supervisor_enabled: bool = Field(
        default=False,
        description=(
            "Start the dev-agent job supervisor in the gateway lifespan (ADR-0159 D9.4, FRE-1684). "
            "Off by default, so the gateway deploys before migration 0039 and before the agent "
            "image and the toolkit volume exist."
        ),
    )
    dev_agent_network: str = Field(
        default="seshat_dev-agent",
        description=(
            "The real (project-prefixed) name of the internal dev-agent Docker network "
            "(ADR-0159 D4.1). The launcher starts each agent container on it."
        ),
    )
    dev_agent_fetch_network: str = Field(
        default="seshat_dev-fetch",
        description=(
            "The real (project-prefixed) name of the internal dev-fetch Docker network "
            "(ADR-0159 A4.2, FRE-1827). The launcher starts the fetch container of a Python job's "
            "publish check on it. Its only exit is the PyPI-only fetch proxy."
        ),
    )
    dev_agent_toolkit_volume: str = Field(
        default="seshat_dev_agent_toolkit",
        description=(
            "The named Docker volume with the pinned artifact toolkit, mounted read-only at "
            "/srv/artifact-lib (ADR-0159 D3.3). The launcher refuses to start a job if it is missing "
            "or if a file differs from its pin. Fill it with `make dev-agent-toolkit` (FRE-1751)."
        ),
    )
    dev_agent_label_scope: str = Field(
        default="seshat",
        description=(
            "The scope label on every dev-agent container and volume (FRE-1684). The supervisor "
            "lists and removes only its own scope, so a test run on the same Docker host never "
            "touches production containers."
        ),
    )
    dev_agent_github_app_id: int | None = Field(
        default=None,
        description=(
            "App ID of the dev-agent GitHub App (ADR-0159 D8.1, FRE-1685). The supervisor does not "
            "start without the four dev_agent_github_* values."
        ),
    )
    dev_agent_github_installation_id: int | None = Field(
        default=None,
        description="Installation ID of the dev-agent GitHub App on its organization (FRE-1685).",
    )
    dev_agent_github_org: str | None = Field(
        default=None,
        description=(
            "The private GitHub organization of the dev-agent repos (ADR-0159 D8.1, FRE-1685). The "
            "gateway creates every repo there, as private."
        ),
    )
    dev_agent_github_app_private_key_b64: str | None = Field(
        default=None,
        description=(
            "The dev-agent GitHub App private key: the PEM file, base64-encoded on one line "
            "(FRE-1685). Only the gateway holds it (ADR-0159 D8.2)."
        ),
        json_schema_extra={"secret": True},
    )
    dev_agent_github_api_url: str = Field(
        default="https://api.github.com",
        description="The GitHub REST API base URL of the dev-agent GitHub App (FRE-1685).",
    )

    # Linear (native tool — FRE-224)
    linear_api_key: str | None = Field(
        default=None,
        description="Linear Personal Access Token for the native create_linear_issue tool (FRE-224)",
        json_schema_extra={"secret": True},
    )
    linear_agent_rate_limit_per_day: int = Field(
        default=10,
        ge=1,
        description="Max agent-filed Linear issues per 24h (across all projects combined)",
    )
    linear_personal_agent_label_id: str | None = Field(
        default="25004aac-3b32-4fa4-bdc2-55ff348ea842",
        description=(
            "Linear label ID for the 'PersonalAgent' label (FRE-309). "
            "Using the ID directly bypasses fragile runtime name lookup. "
            "Defaults to the known production UUID."
        ),
    )

    # Perplexity AI (native tool — ADR-0028 Phase 2)
    perplexity_api_key: str | None = Field(
        default=None,
        description="Perplexity API key",
        json_schema_extra={"secret": True},
    )
    perplexity_base_url: str = Field(
        default="https://api.perplexity.ai",
        description="Perplexity API base URL",
    )
    perplexity_timeout_seconds: int = Field(
        default=90,
        ge=10,
        le=300,
        description="Timeout for Perplexity API requests (research mode can be slow)",
    )

    # Event Bus (ADR-0041 — Redis Streams)
    event_bus_enabled: bool = Field(
        default=False,
        description="Enable Redis Streams event bus. When False, a no-op bus is used and polling continues.",
    )
    event_bus_redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection URL for the event bus. It holds no password (FRE-1915).",
    )
    # FRE-1915: the Redis password is its own setting, never part of the URL. The URL reaches the
    # prompt of the model, probe output and log lines. None, or an empty value, sends no
    # credential (the test stack, dev and the eval stack run Redis without a password).
    event_bus_redis_password: SecretStr | None = Field(
        default=None,
        description=(
            "Redis password of this process (FRE-1915). None or empty sends no credential. The "
            "cloud compose file fills it from REDIS_PASSWORD."
        ),
        json_schema_extra={"secret": True},
    )
    event_bus_consumer_poll_interval_ms: int = Field(
        default=100,
        ge=10,
        le=10000,
        description="Consumer XREADGROUP block timeout in milliseconds",
    )
    event_bus_max_retries: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Maximum delivery attempts before routing to dead-letter stream",
    )
    event_bus_dead_letter_stream: str = Field(
        default="stream:dead_letter",
        description="Stream name for dead-letter events",
    )
    event_bus_ack_timeout_seconds: int = Field(
        default=300,
        ge=10,
        le=3600,
        description="Seconds before an unacknowledged message is considered stuck",
    )
    session_write_wait_timeout_seconds: float = Field(
        default=10.0,
        ge=0.1,
        le=120.0,
        description=(
            "Max seconds a /chat turn waits for the prior turn's session append "
            "before proceeding without it (FRE-520 safety valve)"
        ),
    )

    # Feature flags
    enable_second_brain: bool = Field(default=False, description="Enable second brain (Phase 2.2)")
    enable_memory_graph: bool = Field(default=False, description="Enable memory graph (Phase 2.2)")
    location_enabled: bool = Field(
        default=False,
        description="Master opt-in for location features (FRE-230). Default OFF.",
    )
    location_precision: str = Field(
        default="precise",
        description=(
            "'precise' stores verbatim device-coordinate fidelity; 'coarse' is an "
            "optional operator override that rounds latitude/longitude to 2 decimals."
        ),
    )

    @field_validator("location_precision")
    @classmethod
    def validate_location_precision(cls, v: str) -> str:
        """Reject unknown precision values at startup (FRE-230).

        Without this guard an unconstrained string means any typo (e.g.
        ``"course"``) falls through to the precise branch and silently stores
        raw coordinates, defeating the operator coarse override.

        Args:
            v: Candidate precision value.

        Returns:
            The validated value.

        Raises:
            ValueError: When the value is not ``"precise"`` or ``"coarse"``.
        """
        if v not in ("precise", "coarse"):
            raise ValueError(
                f"location_precision must be 'precise' or 'coarse', got {v!r}. "
                "Set AGENT_LOCATION_PRECISION=precise or =coarse."
            )
        return v

    @field_validator("google_calendar_sa_key_b64", "google_calendar_id", mode="before")
    @classmethod
    def validate_google_calendar(cls, v: object, info: ValidationInfo) -> object:
        """Check the calendar key and id at load (FRE-1747). A blank value means unset.

        The messages are fixed text. They hold no part of the value, and the model config hides
        the input of every settings error, so a refused key is not echoed.

        Args:
            v: The raw value from the environment.
            info: The field being validated.

        Returns:
            ``None`` for a blank value, else the value unchanged.

        Raises:
            ValueError: The key is not a base64 service account key file, or the id is not a
                plain calendar id.
        """
        raw = v.get_secret_value() if isinstance(v, SecretStr) else v
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        if not isinstance(raw, str):
            raise ValueError("the value must be text")
        if info.field_name == "google_calendar_id":
            if not valid_calendar_id(raw.strip()):
                raise ValueError("AGENT_GOOGLE_CALENDAR_ID is not a plain calendar id")
            return raw.strip()
        try:
            parse_service_account_key(raw)
        except GoogleCalendarKeyError as exc:
            raise ValueError(f"AGENT_GOOGLE_CALENDAR_SA_KEY_B64: {exc}") from None
        return raw.strip()

    # Second Brain Scheduling (Phase 2.2)
    # The four fields below are the host-resource gate, used only when the
    # agent and LLM co-reside on the same host (local-inference deployment).
    # Under remote-inference deployments (current VPS setup) the gate is
    # disabled and these values are inert. See ADR-0041 §Update 2026-05-14
    # (FRE-326) and BrainstemScheduler._should_consolidate.
    second_brain_resource_gating_enabled: bool = Field(
        default=True,
        description=(
            "Enable host-resource gating (idle-time + CPU/memory) before "
            "consolidation. True for local-inference deployments where the "
            "agent and LLM share a host; False for remote-inference "
            "deployments where host metrics don't reflect inference load."
        ),
    )
    second_brain_idle_time_seconds: float = Field(
        default=300.0,
        description=(
            "Idle time before consolidation (5 min) — host-resource gate only. A local model on "
            "the owner's Mac uses second_brain_local_quiet_seconds instead (FRE-2030)."
        ),
    )
    second_brain_cpu_threshold: float = Field(
        default=50.0,
        description="Max CPU usage for consolidation (50%) — local-inference only",
    )
    second_brain_memory_threshold: float = Field(
        default=70.0,
        description="Max memory usage for consolidation (70%) — local-inference only",
    )
    second_brain_min_interval_seconds: float = Field(
        default=3600.0, description="Minimum time between consolidations (1 hour)"
    )
    second_brain_local_quiet_seconds: float = Field(
        default=60.0,
        ge=5.0,
        description=(
            "FRE-2030: a memory job whose model runs on the owner's Mac (the fact extraction and "
            "the session summary) starts only when no chat turn runs and the last turn ended at "
            "least this many seconds ago. One rule for both jobs. The facts therefore reach the "
            "graph this long after the answer, or later. A job whose model is a cloud model "
            "ignores this. Host CPU and memory say nothing about the Mac, so this does not use "
            "the resource gate."
        ),
    )
    second_brain_local_max_wait_seconds: float = Field(
        default=1800.0,
        ge=60.0,
        description=(
            "FRE-2030: the longest a memory job of a local model waits for the quiet time. After "
            "this long, with no turn running, ONE job (one capture, one session) runs between two "
            "turns, so an owner who writes every 40 seconds for two hours does not stop the "
            "memory. The wait starts again after that job."
        ),
    )
    second_brain_local_retry_seconds: float = Field(
        default=900.0,
        ge=30.0,
        description=(
            "FRE-2030: how long the extraction waits before it tries again after the model "
            "server did not answer (Mac asleep, model not loaded). The capture stays open. A "
            "short wait would only add failed calls: the owner alert counts three in a row."
        ),
    )
    entity_extraction_timeout_seconds: int = Field(
        default=90,
        ge=10,
        le=600,
        description="Timeout for entity-extraction LLM call; on timeout return empty entities.",
    )
    entity_extraction_fewshot_exemplars_enabled: bool = Field(
        default=False,
        description=(
            "FRE-759: when True, splice the type-disambiguation + claim-emphasis "
            "few-shot exemplar block into the entity-extraction prompt. Ships "
            "flag-dark (default False); flipped only after the FRE-630 A/B proves "
            "entity_type_accuracy >=0.95 and claim_emission_recall >=0.8 with no "
            "regression on the near-ideal metrics."
        ),
    )

    # Data Lifecycle (Phase 2.3)
    disk_usage_alert_percent: float = Field(
        default=80.0,
        ge=0,
        le=100,
        description="Alert when disk usage exceeds this percent",
    )
    data_lifecycle_enabled: bool = Field(
        default=True,
        description="Enable automated retention, archive, and purge",
    )
    telemetry_retention_delete_enabled: bool = Field(
        default=False,
        description=(
            "FRE-1994: when False, each new or repaired file rule (rotated logs, user "
            "feedback, graph quality, freshness review, context quality, error patterns, "
            "tool result digest, within-session compression, and the extra archive files "
            "that the data age adds) only counts and logs the files and bytes that it "
            "would move or delete. When True, these rules move and delete. The rules that "
            "work today (Captain's Log captures and reflections) run with either value. "
            "The owner turns this on after the first count."
        ),
    )

    # Session-store retention (FRE-860 / ADR-0098 D4/D6)
    session_retention_days: int = Field(
        default=180,
        ge=1,
        description=(
            "Days of session inactivity (last_active_at) before a session is "
            "soft-pruned: messages cleared to '[]' and purged_at stamped."
        ),
    )
    session_retention_sweep_interval_seconds: int = Field(
        default=86400,
        ge=60,
        description="Seconds between session-retention prune sweeps (default: daily)",
    )

    # Consolidator retry cap (FRE-380, Stage 1 of Turn/extraction decoupling)
    consolidator_max_extraction_attempts: int = Field(
        default=5,
        ge=1,
        le=20,
        description=(
            "Max entity-extraction attempts per capture before the consolidator "
            "writes a stub Turn (joinable but entity-less) and stops retrying. "
            "Closes the captures-without-Turn orphan accumulation when extraction "
            "is broken for extended periods."
        ),
    )

    # Joinability probe (ADR-0074 Phase 5 / FRE-376)
    joinability_probe_enabled: bool = Field(
        default=True,
        description="Enable scheduled joinability probe runs (ADR-0074 Phase 5)",
    )
    joinability_probe_interval_seconds: int = Field(
        default=3600,
        ge=60,
        description="Seconds between joinability probe runs in the brainstem scheduler",
    )
    joinability_probe_window_hours: int = Field(
        default=24,
        ge=1,
        le=168,
        description="Session sampling window for the joinability probe (hours)",
    )
    joinability_probe_index_prefix: str = Field(
        default="agent-monitors-joinability",
        description="Elasticsearch index prefix for joinability probe result docs",
    )

    # SLM health monitor (FRE-399 Layer 3 / ADR-0083)
    slm_health_url: str | None = Field(
        default=None,
        description=(
            "Override for the SLM health endpoint polled by the SLM-health monitor and "
            "the /api/inference/status endpoint. Normally left unset: it then derives "
            "from slm_base_url (ADR-0132 D4), so the probe traverses the same egress "
            "path as inference rather than a separately-configured host that can drift. "
            "Read via the resolved_slm_health_url property, never directly."
        ),
    )
    slm_health_probe_enabled: bool = Field(
        default=True,
        description="Enable the scheduled SLM-health probe (FRE-399 Layer 3 / ADR-0083)",
    )
    slm_health_probe_interval_seconds: float = Field(
        default=60.0,
        ge=30.0,
        description=(
            "Seconds between SLM-health probe runs in the brainstem scheduler. 60 since "
            "FRE-2048 (owner, 2027-01-02; was 300): the hosted fallback waits for two failed "
            "observations in a row, and one check takes 0.36 s in the middle and 0.78 s at the "
            "95th percentile. The lifecycle loop ticks every 60 s, so a smaller value acts as 60. "
            "The thinking canary keeps its own rate of 300 s."
        ),
    )
    slm_health_probe_down_interval_seconds: float = Field(
        default=60.0,
        ge=60.0,
        description=(
            "Seconds between SLM-health probe runs while the published verdict is 'down' "
            "(ADR-0144 D4 rule 4, FRE-1435). A 'down' clears only on positive evidence, so "
            "the probe runs more often until it does. The brainstem lifecycle loop ticks "
            "every 60 s, so a smaller value cannot take effect."
        ),
    )
    slm_health_index_prefix: str = Field(
        default="agent-monitors-slm-health",
        description="Elasticsearch index prefix for SLM-health snapshot docs",
    )
    slm_health_cache_ttl_seconds: float = Field(
        default=45.0,
        ge=5.0,
        description=(
            "Seconds a cached 'up' or 'degraded' SLM-health verdict stays fresh, "
            "measured from its observation. A 'down' does not expire (ADR-0144 D4 "
            "rule 3). Used by the executor error-reason hint to read the last known "
            "state without making a new network call."
        ),
    )
    slm_gpu_util_degraded_pct: float = Field(
        default=95.0,
        ge=0.0,
        le=100.0,
        description="GPU utilisation %% at or above which the SLM is considered degraded",
    )
    slm_queue_depth_degraded: int = Field(
        default=4,
        ge=1,
        description="Pending request queue depth at or above which the SLM is considered degraded",
    )
    slm_health_generation_check_enabled: bool = Field(
        default=False,
        description=(
            "Fold a minimal generation-capability check into the scheduled SLM-health "
            "probe tick (FRE-1474) — confirms the backend can actually generate, not "
            "just that /health answers 200. Defaults off (master gate 2026-09-14): it "
            "would add load to the owner's Mac during an active model-testing study "
            "(FRE-1517) — enabled explicitly once that study clears its verification "
            "window. Off falls back to liveness-only."
        ),
    )

    slm_thinking_canary_enabled: bool = Field(
        default=False,
        description=(
            "Run the two-arm thinking canary on the scheduled SLM-health tick "
            "(FRE-1368 / ADR-0141 D6.1): one short thinking-on call that must read "
            "reasoning, and one thinking-off call that must read none, both through "
            "production dispatch. Defaults off: it sends two short generations to the "
            "local backend each tick, so master enables it after a preflight. A red "
            "result shows on the Elasticsearch snapshot; it never changes the SLM-health "
            "verdict."
        ),
    )

    # Cache-erosion monitor (ADR-0078 / FRE-1189)
    cache_erosion_probe_enabled: bool = Field(
        default=True,
        description="Enable scheduled cache-erosion probe runs (ADR-0078 / FRE-1189)",
    )
    cache_erosion_probe_interval_seconds: int = Field(
        default=3600,
        ge=60,
        description="Seconds between cache-erosion probe runs in the brainstem scheduler",
    )
    cache_erosion_probe_window_days: int = Field(
        default=2,
        ge=2,
        description="Consecutive-day comparison window for the cache-erosion probe",
    )
    cache_erosion_probe_threshold: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description="Jaccard similarity floor; below this the probe reports erosion",
    )
    cache_erosion_probe_index_prefix: str = Field(
        default="agent-monitors-cache-erosion",
        description="Elasticsearch index prefix for cache-erosion probe result docs",
    )

    # Delivery-ratio probe (FRE-1051 / FRE-1189)
    delivery_ratio_probe_enabled: bool = Field(
        default=True,
        description="Enable scheduled delivery-ratio probe runs (FRE-1051 / FRE-1189)",
    )
    delivery_ratio_probe_interval_seconds: int = Field(
        default=86400,
        ge=300,
        description="Seconds between delivery-ratio probe runs in the brainstem scheduler",
    )
    delivery_ratio_probe_min_ratio: float = Field(
        default=0.99,
        ge=0.0,
        le=1.0,
        description=(
            "Delivery floor below which a family is a breach; mirrors "
            "observability.delivery_ratio.probe.DEFAULT_MIN_RATIO"
        ),
    )
    delivery_ratio_probe_index_prefix: str = Field(
        default="agent-monitors-delivery-ratio",
        description="Elasticsearch index prefix for delivery-ratio probe result docs",
    )

    # Schema-reference check (FRE-1897)
    schema_reference_check_enabled: bool = Field(
        default=True,
        description=(
            "Enable the scheduled check of config/schema_reference/telemetry_schema_reference.yaml against the "
            "live schema (FRE-1897)"
        ),
    )
    schema_reference_check_interval_seconds: int = Field(
        default=86400,
        ge=3600,
        description="Seconds between schema-reference checks in the brainstem scheduler",
    )
    schema_reference_check_index_prefix: str = Field(
        default="agent-monitors-schema-reference",
        description="Elasticsearch index prefix for schema-reference check result docs",
    )

    # Rejected-write summary (FRE-1899)
    es_write_failure_summary_enabled: bool = Field(
        default=True,
        description="Enable the scheduled summary of log events that Elasticsearch rejected (FRE-1899)",
    )
    es_write_failure_summary_interval_seconds: int = Field(
        default=3600,
        ge=60,
        description="Seconds between rejected-write summary documents in the brainstem scheduler",
    )
    es_write_failure_summary_index_prefix: str = Field(
        default="agent-monitors-es-write-failures",
        description="Elasticsearch index prefix for rejected-write summary docs (keyword fields)",
    )

    # Consolidation Quality Monitor (Phase 2.3, FRE-32)
    quality_monitor_enabled: bool = Field(
        default=True,
        description="Enable scheduled consolidation quality monitoring",
    )
    quality_monitor_daily_run_hour_utc: int = Field(
        default=5,
        ge=0,
        le=23,
        description="UTC hour for daily quality monitor pass",
    )
    quality_monitor_anomaly_window_days: int = Field(
        default=7,
        ge=1,
        le=30,
        description="Window in days used for quality anomaly detection",
    )

    # Insights Engine (Phase 2.3, FRE-24)
    insights_enabled: bool = Field(
        default=True,
        description=(
            "Enable the insights analysis that runs on each consolidation.completed event. "
            "False stops the analysis before it reads telemetry (FRE-1611)."
        ),
    )
    # NOTE: the clock-based scheduling knobs (insights_daily_run_hour_utc,
    # insights_weekly_day, insights_weekly_run_hour_utc) were removed in FRE-896 —
    # ADR-0057 (Accepted/Implemented, FRE-247) replaced timed insights runs with
    # event-driven reactive runs on consolidation.completed events (see
    # brainstem/scheduler.py: "Insights and promotion run reactively via
    # consolidation.completed events"), so those knobs had no consumer.

    # ADR-0057 — dual-write wiring enable flag (independent of insights_enabled so the
    # engine can produce insights without CL/bus wiring if needed during rollout).
    insights_wiring_enabled: bool = Field(
        default=True,
        description=(
            "Enable ADR-0057 wiring: publish InsightsPatternDetectedEvent + "
            "InsightsCostAnomalyEvent on the bus and emit CaptainLogEntry "
            "proposals via CaptainLogManager on every consolidation. Flip "
            "False if a CL flood occurs post-rollout; the engine still "
            "analyses and indexes to agent-insights-*."
        ),
    )

    # Captain's Log reflection enable flag (FRE-990) and cadence (FRE-710)
    captains_log_reflection_enabled: bool = Field(
        default=True,
        description="FRE-990: master switch for Captain's Log reflection. False stops every "
        "reflection and its model call, including eval-mode turns, turns that hit the iteration "
        "limit, and the cadence flag below. This is the off switch.",
    )
    captains_log_reflection_cadence_enabled: bool = Field(
        default=True,
        description="FRE-710: gate Captain's Log reflection to a per-session cadence instead of "
        "every turn. False is NOT an off switch: it reverts to unconditional per-turn reflection "
        "(pre-FRE-710 behavior) and raises spend. Use captains_log_reflection_enabled to stop "
        "reflection.",
    )
    captains_log_reflection_min_interval_seconds: float = Field(
        default=1800.0,
        ge=0,
        description="FRE-710: minimum seconds between reflected turns for the same session_id, "
        "approximating 'once per session' (no durable session-end signal exists to trigger on "
        "literally). A turn that hits the iteration limit always bypasses this interval.",
    )

    # Captain's Log promotion + Linear feedback loop (ADR-0040)
    promotion_pipeline_enabled: bool = Field(
        default=True,
        description=(
            "Enable the Captain's Log → Linear promotion pipeline, which runs on each "
            "consolidation.completed event. False stops it before it scans or files "
            "anything (FRE-1611)."
        ),
    )
    feedback_polling_enabled: bool = Field(
        default=True,
        description="Enable daily Linear feedback polling in brainstem scheduler",
    )
    feedback_polling_hour_utc: int = Field(
        default=7,
        ge=0,
        le=23,
        description="UTC hour for daily Linear feedback polling",
    )
    feedback_suppression_days: int = Field(
        default=30,
        ge=1,
        description="Days to suppress re-promotion of fingerprint after Linear Rejected",
    )
    feedback_max_reevaluations: int = Field(
        default=2,
        ge=1,
        description="Max Deepen/Too Vague response rounds per issue",
    )
    seshat_open_ticket_cap: int = Field(
        default=10,
        ge=1,
        le=100,
        description=(
            "Max open Linear tickets the promotion pipeline may have outstanding "
            "(FRE-1354, FRE-1611). Replaces issue_budget_threshold, which counted ALL "
            "non-terminal team issues (259 against a 200 bar) and so throttled Seshat on "
            "volume it did not produce. Counts only issues carrying PIPELINE_FILED_LABEL, "
            "which only the pipeline applies, so tickets from the in-turn tool do not "
            "count. Promotion and the in-turn tool refuse at or above this count, and "
            "fail closed when the count cannot be read."
        ),
    )
    promotion_min_seen_count: int = Field(
        default=3,
        ge=1,
        description=(
            "Corroboration bar shared by promotion admission and read-before-emit "
            "retention (FRE-1354). A reinforced proposal at or above this count keeps "
            "its proposed_change and can promote; below it the proposal is erased as "
            "before. One number so the two bars cannot drift apart."
        ),
    )
    promotion_initial_cap: int = Field(
        default=5,
        ge=1,
        description="Max Linear issues created per promotion pipeline run",
    )
    linear_team_name: str = Field(
        default="FrenchForest",
        description="Linear team name for promotion and feedback (ADR-0040)",
    )
    linear_promotion_project: str = Field(
        default="Linear Async Feedback Channel",
        description=(
            "Linear project name for promoted improvement issues. FRE-1354: the "
            "previous default ('2.3 Homeostasis & Feedback') named a project that does "
            "not exist on the team, and creation silently filed project-less. The "
            "promotion pipeline now resolves this name up front and refuses the run "
            "loudly when it does not resolve."
        ),
    )

    # Outcome ingestion + realized-value signal (ADR-0105 D7 / FRE-717)
    outcome_ingestion_enabled: bool = Field(
        default=True,
        description="Enable daily ticket-outcome ingestion into the sysgraph realized-value signal",
    )
    outcome_ingestion_hour_utc: int = Field(
        default=8,
        ge=0,
        le=23,
        description="UTC hour for daily outcome-ingestion sweep (distinct from feedback polling's 7)",
    )
    signal_window_days: int = Field(
        default=90,
        ge=1,
        description="Trailing window (days) over which realized-value v is computed (ADR-0105 D7)",
    )
    decided_skip_days: int = Field(
        default=90,
        ge=1,
        description="Days a terminal outcome keeps skipping new proposals of the same "
        "(source, category, scope), counted from the outcome (FRE-1610). Matches "
        "signal_window_days, so a decision stops counting in the skip and in the signal "
        "together. Another scope, or a later date, is not skipped.",
    )
    signal_smoothing_prior: float = Field(
        default=2.0,
        ge=0,
        description="Additive-smoothing prior in v = Sum(weights) / (n + prior); pulls cold-start "
        "keys toward 0 so one early verdict cannot swing a source",
    )
    signal_priority_clamp: float = Field(
        default=0.5,
        ge=0,
        le=1.0,
        description="Bound on v's promotion-ranking modulation: priority x (1 + clamp(v, -bound, bound))",
    )
    signal_suppression_threshold: float = Field(
        default=-0.4,
        description="v at or below this value triggers suppression (with signal_suppression_min_n)",
    )
    signal_suppression_min_n: int = Field(
        default=5,
        ge=1,
        description="Minimum in-window outcome count before suppression can trigger",
    )
    signal_suppression_cooldown_days: int = Field(
        default=30,
        ge=1,
        description="Suppression cooldown duration once triggered, parallel to the fingerprint "
        "suppression in captains_log/suppression.py",
    )

    # Sysgraph operational maintenance (ADR-0105 D8 / FRE-718)
    sysgraph_maintenance_enabled: bool = Field(
        default=True,
        description="Enable daily VACUUM (ANALYZE) of sysgraph tables (ADR-0105 D8/AC-7)",
    )
    sysgraph_maintenance_hour_utc: int = Field(
        default=9,
        ge=0,
        le=23,
        description="UTC hour for the daily sysgraph maintenance sweep (distinct from feedback "
        "polling's 7, outcome ingestion's 8)",
    )

    # Knowledge Graph Freshness (ADR-0042)
    freshness_enabled: bool = Field(
        default=False,
        description="Enable knowledge graph freshness tracking (ADR-0042). "
        "When False, memory.accessed publish paths are no-ops and the consumer skips writes.",
    )
    freshness_half_life_days: float = Field(
        default=30.0,
        gt=0,
        description="Freshness decay half-life in days. "
        "An entity loses half its freshness score every this many days without access.",
    )
    freshness_cold_threshold_days: float = Field(
        default=180.0,
        gt=0,
        description="Days since last access after which an entity is considered dormant "
        "and a Captain's Log archival proposal may be generated.",
    )
    freshness_frequency_boost_alpha: float = Field(
        default=0.1,
        gt=0,
        description="Alpha coefficient in the frequency boost formula: "
        "boost = min(1 + α × ln(1 + access_count), max_boost).",
    )
    freshness_frequency_boost_max: float = Field(
        default=1.5,
        gt=1.0,
        description="Maximum multiplier applied by the frequency boost.",
    )
    freshness_consumer_batch_window_seconds: float = Field(
        default=5.0,
        gt=0,
        description="cg:freshness consumer accumulates events for this many seconds "
        "before issuing a batch Neo4j update.",
    )
    freshness_consumer_batch_max_events: int = Field(
        default=50,
        ge=1,
        description="cg:freshness consumer flushes early when this many events accumulate "
        "within the batch window.",
    )
    freshness_review_schedule_cron: str = Field(
        default="0 3 * * 0",
        description="Cron expression for the weekly staleness-review brainstem job (default: Sunday 03:00 UTC).",
    )
    kg_stats_projection_schedule_cron: str = Field(
        default="0 4 * * *",
        description="Cron expression for the daily kg_stats Neo4j->Postgres projection job "
        "(FRE-1210 T6.1; default: every day 04:00 UTC, offset one hour from the weekly "
        "freshness review's 03:00 to avoid overlapping Neo4j scan load on Sundays). A "
        "separate job from freshness_review_schedule_cron -- see "
        "brainstem/jobs/kg_stats_projection.py's module docstring for why they aren't "
        "the same schedule.",
    )
    freshness_dormant_entity_proposal_threshold: int = Field(
        default=10,
        ge=1,
        description="Minimum dormant entity count before emitting a Captain's Log archival proposal.",
    )
    freshness_dormant_relationship_proposal_threshold: int = Field(
        default=10,
        ge=1,
        description="Minimum dormant relationship count before emitting a Captain's Log proposal.",
    )
    freshness_never_accessed_noise_days: float = Field(
        default=30.0,
        gt=0,
        description="Entities with zero accesses and first_seen older than this are counted as "
        "never_accessed_old_entity_count (extraction-noise signal).",
    )
    freshness_backfill_confirm: bool = Field(
        default=False,
        description="Must be True (e.g. AGENT_FRESHNESS_BACKFILL_CONFIRM=true) to run "
        "destructive-adjacent freshness backfill CLI.",
    )
    freshness_relevance_weight: float = Field(
        default=0.15,
        ge=0.0,
        le=1.0,
        description="Weight allocated to the freshness signal in _calculate_relevance_scores(). "
        "Only active when freshness_enabled=True and access data exists.",
    )

    # Proactive memory (ADR-0039, FRE-174–176)
    proactive_memory_enabled: bool = Field(
        default=False,
        description="Inject scored cross-session memory for non-MEMORY_RECALL intents.",
    )
    proactive_memory_w_embedding: float = Field(
        default=0.45,
        ge=0.0,
        le=1.0,
        description="Weight for embedding similarity in proactive scoring.",
    )
    proactive_memory_w_entity: float = Field(
        default=0.25,
        ge=0.0,
        le=1.0,
        description="Weight for session–candidate entity overlap in proactive scoring.",
    )
    proactive_memory_w_recency: float = Field(
        default=0.20,
        ge=0.0,
        le=1.0,
        description="Weight for recency decay in proactive scoring.",
    )
    proactive_memory_w_topic: float = Field(
        default=0.10,
        ge=0.0,
        le=1.0,
        description="Weight for topic coherence (MVP stub) in proactive scoring.",
    )
    proactive_memory_recency_half_life_days: float = Field(
        default=30.0,
        gt=0,
        description="Half-life in days for proactive recency sub-score.",
    )
    proactive_memory_min_score: float = Field(
        default=0.3,
        ge=0.0,
        le=1.0,
        description="Discard proactive candidates below this final score.",
    )
    # --- Relevance bound (ADR-0148 D4, FRE-1477) ---------------------------------
    #
    # The bound is NOT a second min_score. min_score compares the weighted sum, in which
    # recency sits, so raising it suppresses true positives at the same rate as false ones
    # (FRE-1287 ruled that remedy out in advance). This bound compares the embedding term
    # alone, ahead of the combination, and only for a candidate that carries no entity
    # overlap and no topic hit -- so recency cannot compensate for an absent relevance
    # signal.
    #
    # Its space is the NORMALIZED embedding term (`_normalize_vector_score`'s output,
    # `max(0, 2x - 1)`), not Neo4j score space, because that is the value the proactive
    # path actually scores on.
    proactive_memory_relevance_bound: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "ADR-0148 D4: minimum normalized embedding term for a proactive candidate "
            "with zero entity overlap and zero topic hits. Calibrated against the serving "
            "embedder arm -- the committed source is "
            "config/calibration/proactive_relevance_bound.json, and config_guard's "
            "relevance_bound_calibration check binds this value to it. None means no "
            "calibration is in force and the gate does not fire; it never silently "
            "defaults to zero."
        ),
    )
    # --- Reranker relevance bound (ADR-0148 D4, FRE-1545) ------------------------
    #
    # The embedder bound above has no admissible value: FRE-1477 measured that the serving
    # embedder does not separate the two populations at D4's rate. D4 names the response --
    # "a reranker-side bound" -- and this is it. Its space is the SERVING RERANKER's own,
    # NOT comparable to the embedder bound (FRE-695). It binds the same candidates the
    # embedder bound does -- zero entity overlap and zero topic hits -- ahead of the score
    # combination. Measured on the proactive path's own candidate population, not copied
    # from broad recall: same scorer, different population. Measured 2026-11-06 against
    # Voyage rerank-3 over the FRE-670 probe set (FRE-1745; the 2026-10-04 figures on
    # rerank-2.5 were bound 0.338891, negative median 0.337891, 93.6% admitted): it rejects
    # the negative median (0.343176) and admits 93.6% of the 110 labelled positives (entity
    # 94.7%, episode 92.5%). See docs/research/2026-10-04-fre-1545-proactive-reranker-calibration.md.
    proactive_memory_rerank_relevance_bound: float | None = Field(
        default=0.344176,
        ge=0.0,
        le=1.0,
        description=(
            "ADR-0148 D4: minimum reranker score for a proactive candidate with zero "
            "entity overlap and zero topic hits. Calibrated against the serving reranker "
            "-- the committed source is "
            "config/calibration/proactive_rerank_relevance_bound.json, and config_guard's "
            "proactive_rerank_bound_calibration check binds this value to it. None means "
            "no calibration is in force and the gate does not fire; it never silently "
            "defaults to zero."
        ),
    )
    proactive_memory_relevance_gate_enabled: bool = Field(
        default=True,
        description=(
            "ADR-0148 D4: apply the proactive relevance bounds (the embedder bound and "
            "the reranker bound). Off restores the pre-FRE-1477 admission behaviour "
            "exactly, which is what makes the gate's own tests able to fail (the "
            "criterion that a test passing both before and after a change proves "
            "nothing)."
        ),
    )
    proactive_memory_max_tokens: int = Field(
        default=500,
        ge=1,
        description="Max estimated tokens for injected proactive memory payloads.",
    )

    # ── Grounding contract (ADR-0138, FRE-1282) ──────────────────────────────
    #
    # ONE knob, three states, and it is deliberately not the D5 enforcement level.
    # D5's light/heavy varies whether retrieval is forced *before* generation and is
    # FRE-1285's; D3's checks are inline and blocking at every one of those levels.
    # This is the deploy valve, and the ADR-compliant setting is "enforce". The default is
    # "off" for one concrete reason, not out of caution: anything above off adds a
    # span-extraction call to **every turn**. FRE-1312 split span_extraction into its own
    # budget lane in the code and the tracked example, but the live, gitignored
    # budget.yaml only gets that lane when master edits the box directly — until that
    # edit lands and is deployed, span_extraction still resolves nowhere live, and
    # validate_role_totality refuses to start rather than mis-bill it.
    #
    # The sequence is therefore: split the lane → "observe" (records everything, blocks
    # nothing, which is what FRE-1284's metric needs to bootstrap) → "enforce" once the
    # measured false-rejection rate is seen. Shipping straight to "observe" would double
    # per-turn model calls into a lane sized for something else on the first deploy.
    grounding_verification_mode: Literal["off", "observe", "enforce"] = Field(
        default="off",
        description=(
            "off: nothing runs. observe: the full pass runs and every outcome is "
            "recorded, but nothing blocks — what FRE-1284's compliance metric needs to "
            "bootstrap. enforce: a shape B turn with a settled failure gets one cite-only "
            "retry, and every turn delivers its last generation (ADR-0151 D3, D4)."
        ),
    )
    grounding_max_generation_attempts: int = Field(
        default=2,
        ge=1,
        le=2,
        description=(
            "ADR-0151 D3's bound on generation attempts per turn, including the first. "
            "1 means no retry. 2 means one cite-only retry on a shape B turn. A value "
            "above 2 is refused: ADR-0151 allows at most one retry."
        ),
    )
    # ── D3(d) entailment (ADR-0138, FRE-1286) ────────────────────────────────
    #
    # These bind both arms of the entailment check. Nothing here runs while
    # `grounding_verification_mode` is "off" — the inline arm only reaches spans D3(c)
    # escalated or matched in part (FRE-1508), and the offline arm only reaches spans D3
    # verified.
    grounding_entailment_max_inline_checks: int = Field(
        default=8,
        ge=1,
        le=32,
        description=(
            "Bound on inline D3(d) judge calls per turn, CUMULATIVE across D4 generation "
            "attempts. Cumulative rather than per-pass because a per-pass bound bounds "
            "nothing when D4 may run the pass again: 8 per pass is 8 x attempts. Spans "
            "past the bound fail closed as entailment_unavailable rather than passing."
        ),
    )
    grounding_entailment_max_partial_miss_checks: int = Field(
        default=8,
        ge=0,
        le=32,
        description=(
            "Bound on inline judge calls per turn for entity-free partial misses — spans "
            "containment matched only in part (FRE-1508). CUMULATIVE across D4 generation "
            "attempts, and separate from grounding_entailment_max_inline_checks, so this "
            "class can never spend a check the escalated class needs. The judge may only "
            "reject these spans: a supporting verdict leaves them unverifiable, because "
            "D3(c) passes a span only when the source holds every content word. 0 turns "
            "the check off."
        ),
    )
    grounding_entailment_latency_budget_ms: int = Field(
        default=4000,
        ge=100,
        le=60_000,
        description=(
            "Two jobs, deliberately. It is the per-call timeout every inline judge call "
            "carries — the actual bound on added latency, since asyncio.gather is only as "
            "fast as its slowest member — and it is the budget the measured wall-clock is "
            "recorded against. Exceeding it is recorded and surfaced, never acted on: "
            "with the timeout already bounding the worst case, aborting mid-flight would "
            "only convert a slow provider into a refusal the user did not deserve."
        ),
    )
    grounding_entailment_max_excerpt_chars: int = Field(
        default=6000,
        ge=500,
        le=100_000,
        description=(
            "Window of a cited source handed to the entailment judge. The window is chosen "
            "deterministically around the claim's own tokens, so raising this buys context "
            "rather than correctness; a fetched page can be 200KB and sending it whole "
            "would price the check out of the turn path."
        ),
    )
    grounding_entailment_sample_rate: float = Field(
        default=0.05,
        ge=0.0,
        le=1.0,
        description=(
            "Per-span rate for the OFFLINE arm (ADR-0087): an independent draw over spans "
            "that passed containment and are not in the inline entity-free class. It runs "
            "in the background after the turn is delivered and never blocks. 0.0 turns the "
            "measurement off, which also turns off the evidence for promoting entailment "
            "inline more generally."
        ),
    )
    # ── D5 compliance metric (ADR-0138 D5, FRE-1284) ─────────────────────────
    #
    # These four are **pre-registered bars** (AC-6), not tuning knobs: they are committed
    # here, in git, before any live reading exists, because a bar chosen after seeing the
    # results is not a bar. `tests/personal_agent/grounding/test_compliance.py` asserts
    # each default, so a later edit surfaces as a change to a pre-registered parameter
    # rather than as a tweak nobody reviewed.
    #
    # FRE-1285 adds the promote/demote hysteresis band *around* `grounding_compliance_bar`
    # — the single bar here answers "does this rate meet the contract?", which is what
    # AC-6's broken-baseline check needs, and deliberately does not pre-empt the band.
    #
    # ── RE-REGISTERED 2026-08-28 (FRE-1285 review), and why ──────────────────
    #
    # `min_samples` and `max_window_age_hours` moved from 30/336h to 20/1440h. This is a
    # deliberate change to pre-registered values, recorded rather than slipped in, and it
    # was forced by a measurement nobody had taken when the originals were chosen.
    #
    # Promotion off heavy requires `min_samples / (probation_rate x max_age_days)`
    # span-carrying turns per day, SUSTAINED — because under heavy the only measurable
    # turns are probation turns, and an observation older than the window age stops
    # counting. At 30/(0.10 x 14) that is 21.4/day. Measured live traffic is 7.5 model
    # calls/day (route_traces, 105 rows over 14 days, 2026-08-28), and span-carrying turns
    # are a subset of that. The originals therefore made promotion arithmetically
    # unreachable: a demoted model would be permanently heavy, and D5's hysteresis band
    # and cooldown would be dead code that no test at the time could have caught, because
    # none put probation and the freshness cut in the same scenario.
    #
    # The new set costs `20 / (0.35 x 60) = 0.95` span-carrying turns/day. What each lever
    # gave up, stated so a reviewer can disagree with the trade rather than discover it:
    #
    # - min_samples 30 -> 20 loses statistical power, and 20 is a FLOOR, not a preference:
    #   a window of n observations can only express rates in steps of 1/n, so the
    #   [0.90, 0.95] band needs n >= 20 to be expressible at all. Below that the band
    #   collapses and the hysteresis stops meaning anything.
    # - max_age 14d -> 60d weakens the staleness guarantee — compliance stays banked
    #   longer before reverting to unmeasured. At 7.5 turns/day, 60 days is ~450 turns,
    #   which is a defensible "recent behaviour" horizon for a system this size; at high
    #   traffic it would not be.
    # - probation 0.10 -> 0.35 (below) is the largest concession and is described there.
    #
    # The honest summary: at 7.5 turns/day, "a small probation fraction" and "promotion is
    # reachable" are in direct conflict, and reachability wins, because an unreachable
    # promotion path does not make the system stricter — it makes half the design inert.
    # A 20-sample window also means the rate is coarse: 0.95 is 19/20, so the band is
    # really "at most one failure in twenty" against "at least two". Sized to the traffic
    # that exists.
    grounding_compliance_window_size: int = Field(
        default=100,
        ge=1,
        description=(
            "Rolling window, in unconfounded observations, the compliance rate is computed "
            "over. Only turns where retrieval was NOT pre-forced ever enter it (ADR-0138 "
            "D5's round-2 finding): heavy enforcement supplies sources before generation, "
            "so scoring those turns measures the enforcement rather than the model. Must "
            "be >= min_samples, or no window can ever reach the minimum (cross-checked)."
        ),
    )
    grounding_compliance_min_samples: int = Field(
        default=20,
        ge=1,
        description=(
            "Fewest fresh observations that may yield a rate. Below it the model is "
            "unmeasured, and unmeasured means heavy — D5's fail-safe bootstrap. 20 is a "
            "floor rather than a preference: a window of n observations expresses rates "
            "only in steps of 1/n, so the [demote_below, bar] band of 0.05 needs n >= 20 "
            "to be expressible at all. Was 30 (ADR-0138 AC-1's held-out sample floor); "
            "re-registered 2026-08-28 because 30 made promotion unreachable at measured "
            "traffic — see the block comment above."
        ),
    )
    grounding_compliance_max_window_age_hours: int = Field(
        default=1440,
        ge=1,
        description=(
            "How old an observation may be and still count. Past it, a window without "
            "sufficient new observations reverts the model to unmeasured — the round-3 "
            "finding, which closes the frozen-denominator hole: turns with no non-exempt "
            "span never enter the denominator, so a model that stops producing recognized "
            "spans would otherwise coast forever on a stale favourable window. Compliance "
            "is re-earned, never banked. 1440h = 60 days; was 336h (14 days), widened "
            "2026-08-28 because at 7.5 turns/day a 14-day window can never hold enough "
            "probation observations to measure anything — see the block comment above."
        ),
    )
    grounding_compliance_bar: float = Field(
        default=0.95,
        ge=0.0,
        le=1.0,
        description=(
            "The rate a measured model must reach to be read as meeting the citation "
            "contract. High because the numerator is already forgiving in the one way "
            "that matters — a turn counts compliant only if EVERY non-exempt span passed, "
            "so the rate is over turns, not over spans, and a model at 0.95 is still "
            "shipping an uncited assertion in one turn out of twenty."
        ),
    )
    # ── D5 enforcement selection (ADR-0138 D5, FRE-1285) ─────────────────────
    #
    # The promote edge is `grounding_compliance_bar` above, deliberately NOT repeated
    # here: D5 requires promote to differ from *demote*, not from the contract bar, and a
    # second setting holding a copy of the bar is a value that can drift away from the
    # contract it represents. Only the lower edge is new.
    grounding_enforcement_demote_below: float = Field(
        default=0.90,
        ge=0.0,
        le=1.0,
        description=(
            "Rate under which a model is demoted to heavy enforcement on the next turn. "
            "Sits below `grounding_compliance_bar` (0.95) to form D5's hysteresis band — "
            "separate promote/demote thresholds, never one value, so a model on the line "
            "does not flap between having sources forced on it and not."
        ),
    )
    grounding_enforcement_cooldown_hours: int = Field(
        default=24,
        ge=0,
        description=(
            "How long a DEMOTED model waits before promotion is eligible again. A model "
            "that has never been light has never been demoted and serves no cooldown — "
            "the bootstrap must not punish a new model for a demotion that never "
            "happened. Every light-to-heavy transition stamps it, INCLUDING going "
            "unmeasured: a model whose window went stale stopped producing recognized "
            "spans, and letting it re-promote the instant it rebuilds a window would be "
            "promotion without earning it."
        ),
    )
    grounding_enforcement_probation_rate: float = Field(
        default=0.35,
        ge=0.0,
        le=1.0,
        description=(
            "Fraction of a HEAVY model's turns routed to the light path to generate the "
            "unconfounded observations the metric needs. Without it the bootstrap "
            "deadlocks: only unforced turns count, and an unmeasured model — heavy by "
            "default — would never get one. Probation turns are fully verified; only the "
            "pre-generation forcing is withheld, so a bad output is blocked, never "
            "served. ADR-0138 D5 calls this 'a configured small fraction' and 0.35 is not "
            "small; the departure is deliberate. At measured traffic (7.5 turns/day) a "
            "small fraction and a reachable promotion path cannot both hold, and an "
            "unreachable promotion path does not make the system stricter — it makes the "
            "hysteresis band and the cooldown inert. What 0.35 actually costs is more D4 "
            "retries on a genuinely bad model, NOT a weaker output guarantee: verification "
            "is identical on a probation turn. Raise the traffic and this should come back "
            "down. 0.0 disables promotion entirely and is rejected below unless the model "
            "is already light."
        ),
    )
    proactive_memory_max_candidates: int = Field(
        default=10,
        ge=1,
        description="Max candidates after scoring before diminishing-returns trim.",
    )
    proactive_memory_max_injected_items: int = Field(
        default=5,
        ge=1,
        description="Max proactive items injected into context.",
    )
    proactive_memory_diminishing_score_floor: float = Field(
        default=0.35,
        ge=0.0,
        le=1.0,
        description="Stop when next candidate score is below this value.",
    )
    proactive_memory_diminishing_score_gap: float = Field(
        default=0.15,
        ge=0.0,
        le=1.0,
        description="Stop when score drops more than this vs previous selected item.",
    )
    proactive_memory_vector_top_k: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Neo4j vector query top_k before per-session filtering.",
    )

    # Seshat API Gateway (FRE-206)
    gateway_mount_local: bool = Field(
        default=True,
        description=(
            "Mount the Seshat API Gateway routes on the execution service "
            "(port 9000). When False the gateway must run as a separate process."
        ),
    )
    gateway_auth_enabled: bool = Field(
        default=False,
        description=(
            "Require Bearer token authentication on gateway endpoints. "
            "Disabled by default for local dev — set True for production."
        ),
    )
    gateway_access_config: str = Field(
        default="config/gateway_access.yaml",
        description="Path to the YAML file declaring gateway bearer tokens and scopes.",
    )
    # The outbound Cloudflare Access service-token pair (cf_access_client_id /
    # cf_access_client_secret) and slm_tunnel_base_url were DELETED here by
    # ADR-0132 D1 (FRE-1144). Caddy now terminates the outbound Cloudflare
    # barrier: the application addresses an internal egress block and Caddy
    # injects the service token, so no outbound CF credential is process-resident.
    # The *inbound* JWT-verification fields (cf_access_team_domain / cf_access_aud,
    # below) are deliberately retained — they authenticate arriving requests.
    artifacts_egress_base_url: str | None = Field(
        default=None,
        description=(
            "Internal Caddy egress base URL fronting the CF-Access-protected artifacts "
            "origin (ADR-0132 D1). Artifact export and the envelope probe rewrite an "
            "artifacts-origin URL onto this base so Caddy can attach the service token. "
            "Unset on deployments with no Cloudflare barrier (local, eval)."
        ),
    )
    pwa_public_origin: str = Field(
        default="https://agent.example.com",
        description=(
            "The PWA's canonical public origin. Feeds the artifact CSP frame-ancestors "
            "directive and is the default SESHAT_URL for the cloud PWA deployment (FRE-895)."
        ),
    )
    cf_access_team_domain: str | None = Field(
        default=None,
        alias="CF_ACCESS_TEAM_DOMAIN",
        description=(
            "Cloudflare Access team domain (e.g. 'myteam.cloudflareaccess.com'). "
            "Used to fetch the JWKS for verifying Cf-Access-Jwt-Assertion on inbound requests. "
            "When set, JWT verification is enabled on all authenticated endpoints."
        ),
    )
    cf_access_aud: str | None = Field(
        default=None,
        alias="CF_ACCESS_AUD",
        description=(
            "Cloudflare Access application audience tag (AUD). "
            "Must match the aud claim in Cf-Access-Jwt-Assertion JWTs. "
            "Required when cf_access_team_domain is set."
        ),
    )
    cf_access_main_aud: str | None = Field(
        default=None,
        alias="CF_ACCESS_MAIN_AUD",
        description=(
            "Audience tag (AUD) of the main app's Cloudflare Access application. "
            "cf_access_aud holds the artifact Worker's audience, which is a separate "
            "application (ADR-0069 Dev-2). With gateway_auth_enabled=True, "
            "Cf-Access-Jwt-Assertion is verified against this audience to resolve "
            "the request user (ADR-0153 D11). When unset in that mode, the user "
            "routes return 503."
        ),
    )
    agent_owner_email: str | None = Field(
        default=None,
        alias="AGENT_OWNER_EMAIL",
        description=(
            "Deployment owner's email address — must match the Cloudflare Access "
            "email for the owner so that CLI paths and CF Access paths resolve to "
            "the same user_id. Used as the dev-mode fallback identity when "
            "gateway_auth_enabled=False and no CF Access header is present."
        ),
    )
    probe_user_email: str = Field(
        default="",
        alias="AGENT_PROBE_USER_EMAIL",
        description=(
            "Email of the automated test identity (FRE-1886). A request whose verified "
            "identity equals this address is a probe turn: its chat turns write no capture, "
            "no Captain's Log entry and no location, it holds a short tool allow-list and a "
            "daily cost cap, and it may call only /chat, /chat/stream and its own /sessions. "
            "Empty (the default) means no probe identity exists. It must differ from "
            "agent_owner_email, or the gateway refuses to start."
        ),
    )
    cf_access_probe_client_id: str = Field(
        default="",
        alias="AGENT_CF_ACCESS_PROBE_CLIENT_ID",
        description=(
            "Client id of the Cloudflare Access service token of the automated test identity "
            "(FRE-1887). The access proxy signs a JWT for that token with no email and with "
            "this id in the common_name claim. The main-app verifier maps exactly that claim "
            "set to probe_user_email. The id is not a secret. The token secret never reaches "
            "this process. Set it together with probe_user_email, or leave both empty: with "
            "only one set, the gateway refuses to start."
        ),
    )
    owner_ntfy_url: str | None = Field(
        default=None,
        alias="AGENT_OWNER_NTFY_URL",
        json_schema_extra={"secret": True},
        description=(
            "Full ntfy topic URL that carries one-line pushes to the owner's phone (FRE-1758). "
            "On ntfy.sh the topic name is the secret, so the URL is never logged. The dispatch "
            "daemons read the same key (FRE-1550). When unset, the gateway logs "
            "'owner_ntfy_unconfigured' and sends nothing."
        ),
    )
    owner_ntfy_reply_url: str | None = Field(
        default=None,
        alias="AGENT_OWNER_NTFY_REPLY_URL",
        json_schema_extra={"secret": True},
        description=(
            "Full URL of a second ntfy topic that carries the owner's button taps back to the "
            "gateway (FRE-1998). Unset: the push has no buttons and stays as before. The topic "
            "name is a secret, and it must differ from the push topic. The push topic also "
            "reveals the one-time codes of the buttons, so whoever reads the push topic can "
            "answer a card. No log line holds the URL."
        ),
    )

    # ── Operator Identity (FRE-213 / ADR-0052) ───────────────────────────────
    owner_name: str = Field(
        default="",
        alias="AGENT_OWNER_NAME",
        description=(
            "Display name of the deployment owner (e.g. 'Alex'). When set, a "
            "':Person {is_owner: true}' node is bootstrapped in Neo4j on startup "
            "and injected into the system prompt as '## Operator'. "
            "No-op when empty. Never logged in plain text."
        ),
    )
    agent_id: str = Field(
        default="seshat-local",
        alias="AGENT_AGENT_ID",
        description=(
            "Stable identifier for this agent deployment. Used to anchor the "
            "':Agent' node in Neo4j and bind it to the owner ':Person' via "
            "':OPERATED_BY'. Should be unique per deployment."
        ),
    )
    user_display_names_json: str = Field(
        default="{}",
        alias="AGENT_USER_DISPLAY_NAMES_JSON",
        description=(
            "JSON map of email → display_name for non-owner CF Access users. "
            "Applied idempotently at startup after owner bootstrap. "
            "Only overwrites a :Person.name that still equals the email local-part. "
            'Example: \'{"alice@x.com":"Alice","bob@x.com":"Bob"}\' '
            "Env var: AGENT_USER_DISPLAY_NAMES_JSON"
        ),
    )

    @property
    def user_display_names(self) -> dict[str, str]:
        """Parse user_display_names_json into a dict, returning {} on error."""
        import json
        from typing import cast

        try:
            parsed = json.loads(self.user_display_names_json)
            if isinstance(parsed, dict):
                return cast(dict[str, str], parsed)
            return {}
        except json.JSONDecodeError, ValueError:
            return {}

    # FRE-261 PIVOT-2: Primitive tools feature flags (ADR-0063 Phase 2)
    # All flags default OFF — enable after pentest gate clears.
    # Env vars are resolved via the AGENT_ prefix (SettingsConfigDict env_prefix).
    primitive_tools_enabled: bool = Field(
        default=False,
        description=(
            "Master gate for the four FRE-261 primitive tools: read, write, bash, "
            "run_python.  When False (default) none are registered in the tool "
            "registry.  Enable with AGENT_PRIMITIVE_TOOLS_ENABLED=true after the "
            "pentest gate clears (ADR-0063 Phase 2)."
        ),
    )

    # FRE-225: Egress URL guard (domain blocklist)
    url_guard_mode: str = Field(
        default="blocklist",
        alias="AGENT_URL_GUARD_MODE",
        description=(
            "URL guard mode: 'off' (no checks), 'blocklist' (block known-malicious domains), "
            "or 'allowlist' (block all except explicitly listed domains). "
            "Env var: AGENT_URL_GUARD_MODE"
        ),
    )
    url_guard_cache_ttl_seconds: int = Field(
        default=21600,
        ge=60,
        alias="AGENT_URL_GUARD_CACHE_TTL_SECONDS",
        description=(
            "Seconds before the domain blocklist cache is refreshed from URLhaus. "
            "The guard never refreshes more often than every 300 s (abuse.ch limit), "
            "so a value below 300 acts as 300. The default is 6 hours (FRE-2032): the "
            "provider allows about 5 downloads of the full feed per UTC day, and 6 hours "
            "makes at most 4 a day. Env var: AGENT_URL_GUARD_CACHE_TTL_SECONDS"
        ),
    )
    abuse_ch_auth_key: str | None = Field(
        default=None,
        description=(
            "abuse.ch Auth-Key for the URLhaus blocklist download (FRE-1718). abuse.ch retired "
            "the keyless download; the key goes in the download URL path. When unset the guard "
            "makes no request and keeps its cached list. Env var: AGENT_ABUSE_CH_AUTH_KEY"
        ),
        json_schema_extra={"secret": True},
    )
    url_guard_allowlist: list[str] = Field(
        default_factory=list,
        alias="AGENT_URL_GUARD_ALLOWLIST",
        description=(
            "Comma-separated domain allowlist used when url_guard_mode=allowlist. "
            "Env var: AGENT_URL_GUARD_ALLOWLIST"
        ),
    )
    url_guard_novelty_window_days: int = Field(
        default=14,
        ge=1,
        alias="AGENT_URL_GUARD_NOVELTY_WINDOW_DAYS",
        description=(
            "Days of prior fetch_url egress history a destination must appear in to not be "
            "flagged as novel. Observe-only (FRE-1330): logs fetch_url_novel_destination, "
            "never blocks. Env var: AGENT_URL_GUARD_NOVELTY_WINDOW_DAYS"
        ),
    )
    experimental_openai_base_llm_http_handler: bool = Field(
        default=False,
        alias="EXPERIMENTAL_OPENAI_BASE_LLM_HTTP_HANDLER",
        description=(
            "litellm's own flag (no AGENT_ prefix — read as litellm reads it), not ours. "
            "Reroutes litellm's OpenAI-SDK-route dispatch through the generic "
            "AsyncHTTPHandler-based handler, which silently drops a non-AsyncHTTPHandler "
            "client= kwarg — detaching the egress guard LiteLLMClient injects for that "
            "route with no error (ADR-0141 D2.2). Boot refuses to start when true "
            "(enforce_experimental_litellm_handler_disabled). "
            "Env var: EXPERIMENTAL_OPENAI_BASE_LLM_HTTP_HANDLER"
        ),
    )

    # FRE-347 / FRE-346 G1, corrected by ADR-0124 Phase 0 (FRE-947)
    session_summary_enabled: bool = Field(
        default=True,
        alias="AGENT_SESSION_SUMMARY_ENABLED",
        description=(
            "Generate the session label and structured digest for quiet sessions. "
            "Runs on the idle sweep, not on every consolidation pass (ADR-0124 D1). "
            "Uses the session_summary model role and the captains_log budget cap. "
            "Env var: AGENT_SESSION_SUMMARY_ENABLED"
        ),
    )

    session_summary_idle_threshold_seconds: float = Field(
        default=900.0,
        ge=60.0,
        alias="AGENT_SESSION_SUMMARY_IDLE_THRESHOLD_SECONDS",
        description=(
            "How long a session must be quiet before its digest is regenerated "
            "(ADR-0124 D1, starting 10-15 minutes). Sessions are Postgres rows that "
            "resume indefinitely and session-end is not observable, so the trigger "
            "asks 'when is the projection stale', not 'when did the session end'. "
            "Env var: AGENT_SESSION_SUMMARY_IDLE_THRESHOLD_SECONDS"
        ),
    )

    session_summary_sweep_interval_seconds: float = Field(
        default=300.0,
        ge=30.0,
        alias="AGENT_SESSION_SUMMARY_SWEEP_INTERVAL_SECONDS",
        description=(
            "How often the idle sweep looks for dirty-and-idle sessions. Independent "
            "of the idle threshold: the interval bounds detection lag, the threshold "
            "decides eligibility. "
            "Env var: AGENT_SESSION_SUMMARY_SWEEP_INTERVAL_SECONDS"
        ),
    )

    session_summary_max_attempts: int = Field(
        default=2,
        ge=1,
        alias="AGENT_SESSION_SUMMARY_MAX_ATTEMPTS",
        description=(
            "Failed sweeps before a deterministically-failing session is treated as a "
            "recorded terminal failure and excluded from the population checks "
            "(ADR-0124 AC-2/AC-7). Only deterministic reasons can go terminal — a "
            "budget denial is transient by nature and stays retryable forever. "
            "Env var: AGENT_SESSION_SUMMARY_MAX_ATTEMPTS"
        ),
    )

    session_summary_retry_backoff_base_seconds: float = Field(
        default=900.0,
        ge=30.0,
        alias="AGENT_SESSION_SUMMARY_RETRY_BACKOFF_BASE_SECONDS",
        description=(
            "Delay before a failed session is re-attempted, doubling per consecutive "
            "failure (FRE-987, ADR-0124 Amendment D). Pacing, not retirement: a "
            "transient failure stays retryable forever, it simply stops being retried on "
            "every sweep tick — which cost a full wholesale regeneration each time. "
            "Env var: AGENT_SESSION_SUMMARY_RETRY_BACKOFF_BASE_SECONDS"
        ),
    )

    session_summary_retry_backoff_max_seconds: float = Field(
        default=21600.0,
        ge=60.0,
        alias="AGENT_SESSION_SUMMARY_RETRY_BACKOFF_MAX_SECONDS",
        description=(
            "Ceiling the retry backoff saturates at (FRE-987). At the 6-hour default a "
            "permanently-failing session costs at most a handful of attempts a day "
            "instead of 288, while a first failure still retries within the base delay. "
            "Env var: AGENT_SESSION_SUMMARY_RETRY_BACKOFF_MAX_SECONDS"
        ),
    )

    session_digest_structured_output: bool = Field(
        default=True,
        alias="AGENT_SESSION_DIGEST_STRUCTURED_OUTPUT",
        description=(
            "Hold the digest model to the wire schema as a forced tool call rather than "
            "asking for JSON in prose (FRE-996). Eliminates fence-wrapped and "
            "trailing-prose replies structurally; it does NOT prevent truncation, which "
            "is a sizing question owned by FRE-993/FRE-994. Cloud path only — the local "
            "path's tool handling is outside this pilot's evidence. "
            "Env var: AGENT_SESSION_DIGEST_STRUCTURED_OUTPUT"
        ),
    )

    session_digest_target_tokens: int = Field(
        default=120,
        ge=1,
        alias="AGENT_SESSION_DIGEST_TARGET_TOKENS",
        description=(
            "What the generator is ASKED for, in the prompt's LENGTH rule (ADR-0124 D3, "
            "measured by Amendment C1). Not a bound — the lever is weak (elasticity "
            "0.16), which is why it aims below the ceiling rather than at it: asking "
            "for 120 delivers 79% within 250, asking for 250 delivers 53%. "
            "Env var: AGENT_SESSION_DIGEST_TARGET_TOKENS"
        ),
    )

    session_digest_max_tokens: int = Field(
        default=400,
        ge=1,
        alias="AGENT_SESSION_DIGEST_MAX_TOKENS",
        description=(
            "Ceiling on the rendered digest (ADR-0124 D3, measured by Amendment C1). "
            "Where >=90% of content-bearing digests pass on every arm given a length "
            "instruction. Exceeding it TRIMS items until it fits (Amendment C2) rather "
            "than discarding the digest — it is a rejection threshold of last resort, "
            "not the sizing mechanism, and not a hydration entitlement for a consumer "
            "(D4's relative bound governs that). "
            "Env var: AGENT_SESSION_DIGEST_MAX_TOKENS"
        ),
    )

    # Docker sandbox (FRE-261 — Step 5: run_python primitive)
    sandbox_image: str = Field(
        default="seshat-sandbox-python:0.3",
        description=(
            "Docker image used by the run_python primitive tool. "
            "Build with: make sandbox-build. "
            "Env var: AGENT_SANDBOX_IMAGE"
        ),
    )
    sandbox_scratch_root: str = Field(
        default="/app/agent_workspace/sandbox",
        description=(
            "Host-side root directory for per-trace sandbox scratch dirs. "
            "Each invocation gets a sub-directory keyed by trace_id. "
            "In cloud deployments set to a path on the seshat_workspace_cloud volume. "
            "Env var: AGENT_SANDBOX_SCRATCH_ROOT"
        ),
    )
    sandbox_scratch_volume: str = Field(
        default="",
        description=(
            "Docker volume that the gateway mounts at /app/agent_workspace (FRE-1736). "
            "When set, run_python mounts a per-trace subpath of this volume as /sandbox, because the "
            "host Docker daemon cannot see the gateway's own paths. Empty means a bind mount by "
            "host path, which works when the daemon and the process share the path. "
            "Env var: AGENT_SANDBOX_SCRATCH_VOLUME"
        ),
    )
    session_workspace_root: str = Field(
        default="/app/agent_workspace/sessions",
        description=(
            "Root of the per-session workspaces (FRE-1862). Each chat session gets one folder, "
            "named by its session UUID, which the model sees as /workspace in write, edit, read and "
            "run_python. It must lie inside /app/agent_workspace, so that run_python can mount it by "
            "volume subpath (see sandbox_scratch_volume). "
            "Env var: AGENT_SESSION_WORKSPACE_ROOT"
        ),
    )
    session_workspace_max_mb: int = Field(
        default=200,
        ge=1,
        description=(
            "Size limit of one session workspace, in MB (FRE-1862). write and edit refuse a change "
            "that grows the folder past it. It is also the largest single file that a run_python "
            "call can write, in /workspace and in /sandbox alike (--ulimit fsize binds every file "
            "of the container), so a larger scratch file fails with 'File too large'. A run can "
            "still add files up to its timeout; the result then reports workspace_over_limit. "
            "Env var: AGENT_SESSION_WORKSPACE_MAX_MB"
        ),
    )
    session_workspace_max_files: int = Field(
        default=20000,
        ge=100,
        description=(
            "Limit of files and folders in one session workspace (FRE-1862). write and edit refuse "
            "a new file past it, and the size check stops its walk there, so a huge tree costs a "
            "bounded walk. A run can still create more; the result then reports "
            "workspace_over_limit. "
            "Env var: AGENT_SESSION_WORKSPACE_MAX_FILES"
        ),
    )
    session_workspace_retention_days: int = Field(
        default=14,
        ge=1,
        description=(
            "Days that a session workspace stays after its last use (FRE-1862). Every use of the "
            "folder renews a marker that root owns outside the folder, because the sandbox can "
            "set the times of the folder itself. A sweep in the gateway, once an hour, removes "
            "the folders whose marker is older. "
            "Env var: AGENT_SESSION_WORKSPACE_RETENTION_DAYS"
        ),
    )
    sandbox_network: str = Field(
        default="seshat_cloud-sim",
        description=(
            "Docker network name for network-enabled sandbox runs (FRE-1466). "
            "When run_python is called with network=True, the container attaches to this network. "
            "Docker Compose prefixes all networks with the project name, so this should include "
            "the full network name including the prefix (e.g., 'seshat_cloud-sim', not 'cloud-sim'). "
            "Env var: AGENT_SANDBOX_NETWORK"
        ),
    )

    # Tool approval UI (FRE-261 — Steps 1 & 6)
    approval_ui_enabled: bool = Field(
        default=False,
        description=(
            "Enable interactive tool-approval cards in the PWA (FRE-261). When True, a "
            "call that the permission rules ask about (config/governance/permissions.yaml, "
            "ADR-0156 D8) shows a card and runs only on the user's yes; a turn with no PWA "
            "client is denied. When False, every such call is denied, not run "
            "(ADR-0063 Amendment B, FRE-1574): no setting turns prompts off. "
            "Env var: AGENT_APPROVAL_UI_ENABLED"
        ),
    )
    approval_timeout_seconds: float = Field(
        default=180.0,
        gt=0,
        description=(
            "Seconds to wait for a tool-approval decision from the PWA before "
            "auto-denying with decision='timeout' (FRE-261). Default 180, the same as the "
            "constraint pause: a phone that locks mid-turn needs the time to return (FRE-1817). "
            "Env var: AGENT_APPROVAL_TIMEOUT_SECONDS"
        ),
    )

    approval_push_delay_seconds: float = Field(
        default=60.0,
        ge=0,
        description=(
            "Seconds the owner phone push for a pending tool approval waits after the card "
            "(FRE-1821). The push goes only if the card is still unanswered then. 0 sends it "
            "at once. Env var: AGENT_APPROVAL_PUSH_DELAY_SECONDS"
        ),
    )

    approval_push_show_command: bool = Field(
        default=False,
        description=(
            "Whether the owner push of a bash or run_python card shows the complete command and "
            "offers Allow once (FRE-1998). On, a command shows only when it is one line of "
            "printable ASCII, at most 150 characters, and holds no secret pattern. Any other "
            "command gets Deny and Open, with a fixed line and no allow code. Off: every such "
            "card gets Deny and Open. The command goes in the body of the push, on the ntfy "
            "server, and never in a header or a log. Env var: AGENT_APPROVAL_PUSH_SHOW_COMMAND"
        ),
    )

    # ADR-0059 — Context Quality Stream (Wave 3 — FRE-249)
    context_quality_stream_enabled: bool = Field(
        default=True,
        description=(
            "Enable ADR-0059 context quality stream. When True, "
            "request_gateway.recall_controller dual-writes detected "
            "compaction-quality incidents to telemetry/context_quality/CQ-*.jsonl "
            "and publishes CompactionQualityIncidentEvent on "
            "stream:context.compaction_quality_poor for the Captain's Log "
            "consumer. Set False to disable Stream 7 emission while keeping "
            "the structlog warning (which feeds ADR-0056 cluster monitoring). "
            "Env var: AGENT_CONTEXT_QUALITY_STREAM_ENABLED"
        ),
    )
    context_quality_governance_enabled: bool = Field(
        default=False,
        description=(
            "Enable ADR-0059 §D6 Phase 2 per-session budget tightening. When "
            "True, Stage 7 reduces max_tokens by "
            "context_quality_governance_budget_reduction whenever a session has "
            "≥ context_quality_governance_threshold incidents in the trailing "
            "24 h. Default False — flip after 14 days of Phase 1 telemetry "
            "validates signal quality. "
            "Env var: AGENT_CONTEXT_QUALITY_GOVERNANCE_ENABLED"
        ),
    )
    context_quality_governance_threshold: int = Field(
        default=2,
        ge=1,
        description=(
            "Minimum compaction-quality incident count in the trailing 24 h "
            "for a session to trigger Phase 2 budget tightening (ADR-0059 §D6). "
            "Env var: AGENT_CONTEXT_QUALITY_GOVERNANCE_THRESHOLD"
        ),
    )
    context_quality_governance_budget_reduction: float = Field(
        default=0.15,
        ge=0.0,
        le=0.95,
        description=(
            "Fraction by which Stage 7 reduces max_tokens when the session "
            "incident threshold is exceeded (ADR-0059 §D6). 0.15 = 15 %% "
            "tightening for the next request in that session. "
            "Env var: AGENT_CONTEXT_QUALITY_GOVERNANCE_BUDGET_REDUCTION"
        ),
    )

    # ADR-0060 — Knowledge Graph Quality Stream (Wave 3 — FRE-250)
    graph_quality_stream_enabled: bool = Field(
        default=True,
        description=(
            "Enable ADR-0060 knowledge graph quality stream. When True, "
            "BrainstemScheduler._run_quality_monitoring() dual-writes detected "
            "anomalies to telemetry/graph_quality/GQ-*.jsonl and publishes "
            "GraphQualityAnomalyEvent on stream:graph.quality_anomaly; "
            "run_freshness_review() publishes MemoryStalenessReviewedEvent on "
            "stream:memory.staleness_reviewed. Both are consumed by cg:graph-monitor "
            "to write Captain's Log entries. "
            "Env var: AGENT_GRAPH_QUALITY_STREAM_ENABLED"
        ),
    )
    freshness_tier_reranking_enabled: bool = Field(
        default=True,
        description=(
            "Enable ADR-0060 §D5 StalenessTier multiplier in recall reranking. "
            "When True, _calculate_relevance_scores() applies a tier factor to "
            "the freshness score: DORMANT entities contribute 30%% of their raw "
            "freshness weight. Default True — additive refinement of an existing "
            "signal, no observable side effects other than improved recall quality. "
            "Env var: AGENT_FRESHNESS_TIER_RERANKING_ENABLED"
        ),
    )
    freshness_tier_factors: dict[str, float] = Field(
        default_factory=lambda: {
            "warm": 1.0,
            "cooling": 0.85,
            "cold": 0.60,
            "dormant": 0.30,
        },
        description=(
            "Per-tier multiplier applied to the freshness score during recall "
            "reranking (ADR-0060 §D5). Keys are StalenessTier.value strings. "
            "Defaults: warm=1.0, cooling=0.85, cold=0.60, dormant=0.30. "
            "Adjust dormant upward if DORMANT entities are over-suppressed after "
            "30+ days of Phase 1 data. No code change needed — set via env as "
            "JSON: AGENT_FRESHNESS_TIER_FACTORS='{\"warm\":1.0,...}'. "
            "Env var: AGENT_FRESHNESS_TIER_FACTORS"
        ),
    )
    graph_quality_governance_enabled: bool = Field(
        default=False,
        description=(
            "Enable ADR-0060 §D7 Phase 2 governance response for high-severity "
            "graph quality anomalies. When True, cg:graph-monitor publishes a "
            "ModeAdvisoryEvent(DEGRADED, 'consolidation') to stream:mode.transition "
            "for each high-severity GraphQualityAnomalyEvent. Default False — flip "
            "after 14 days of Phase 1 telemetry confirms false-positive rate < 20%%. "
            "Env var: AGENT_GRAPH_QUALITY_GOVERNANCE_ENABLED"
        ),
    )

    @property
    def resolved_slm_base_url(self) -> str:
        """The SLM base URL for this deployment, guaranteed present (ADR-0132 D4).

        ``slm_base_url`` is declared optional so that a missing value produces the
        explanatory error in :meth:`_validate_slm_endpoint_declared` rather than
        pydantic's bare "Field required". That validator runs on every
        construction, so this accessor cannot return ``None`` in practice — it
        exists to give callers a non-optional type.

        Returns:
            Absolute base URL of the SLM server for this deployment.

        Raises:
            ValueError: If ``slm_base_url`` is unset (unreachable post-validation).
        """
        if not self.slm_base_url:  # pragma: no cover - validator guarantees this
            raise ValueError("AGENT_SLM_BASE_URL is not set.")
        return self.slm_base_url

    @property
    def resolved_slm_health_url(self) -> str:
        """The SLM health endpoint for this deployment (ADR-0132 D4).

        Derives from :attr:`slm_base_url` so the health probe traverses the same
        egress path as inference — on the cloud profile that means through the
        Caddy egress block, which is what AC-d measures. An explicit
        :attr:`slm_health_url` overrides the derivation.

        Returns:
            Absolute URL of the SLM server's health endpoint.

        Raises:
            ValueError: If neither an override nor ``slm_base_url`` is set.
        """
        if self.slm_health_url:
            return self.slm_health_url
        if not self.slm_base_url:
            raise ValueError(
                "Cannot resolve the SLM health URL: neither AGENT_SLM_HEALTH_URL nor "
                "AGENT_SLM_BASE_URL is set."
            )
        # models.yaml endpoints carry an OpenAI-style /v1 suffix; /health sits at
        # the server root, not under it.
        origin = self.slm_base_url.rstrip("/").removesuffix("/v1")
        return f"{origin}/health"

    def sub_agent_rounds_for(self, level: Thoroughness) -> int:
        """The round budget a sub-agent task of ``level`` runs under (ADR-0150 D3).

        Read at use rather than filled in at load, so a level with no explicit
        value follows the cap wherever the cap is set — the FRE-1487 study raises
        and later restores it, and the budget follows both ways without a
        restart-breaking mismatch.

        Args:
            level: The task's thoroughness level.

        Returns:
            The explicit value for ``level``, else ``sub_agent_max_tool_iterations``.
        """
        return self.sub_agent_rounds_by_thoroughness.get(level, self.sub_agent_max_tool_iterations)

    @model_validator(mode="after")
    def _validate_spend_threshold_below_ceiling(self) -> "AppConfig":
        """Refuse a spend threshold at or above the global tool-iteration ceiling (ADR-0142 D2).

        A threshold that never sits below the ceiling could never fire "below the
        ceiling" as D2 requires -- it would only ever coincide with or trail the
        existing tool_iteration_limit pause. Since ADR-0142 D1 (FRE-1394) every turn's
        ceiling is this global value plus any grant, and a grant only raises it, so
        this load-time check holds for every turn.

        Raises:
            ValueError: When ``orchestrator_spend_threshold`` is not strictly below
                ``orchestrator_max_tool_iterations``.
        """
        if self.orchestrator_spend_threshold >= self.orchestrator_max_tool_iterations:
            raise ValueError(
                "orchestrator_spend_threshold "
                f"({self.orchestrator_spend_threshold}) must be strictly below "
                f"orchestrator_max_tool_iterations ({self.orchestrator_max_tool_iterations})."
            )
        return self

    @model_validator(mode="after")
    def _validate_probe_identity_is_not_the_owner(self) -> "AppConfig":
        """Refuse a probe identity that is the owner (FRE-1886).

        A probe turn writes nothing to memory. If the probe email equalled the owner email, a
        config error would silently turn off the owner's own memory.

        Raises:
            ValueError: When ``probe_user_email`` equals ``agent_owner_email``, ignoring case
                and surrounding blanks.
        """
        probe = self.probe_user_email.strip().lower()
        owner = (self.agent_owner_email or "").strip().lower()
        if probe and probe == owner:
            raise ValueError("probe_user_email must differ from agent_owner_email.")
        return self

    @model_validator(mode="after")
    def _validate_probe_settings_come_in_pairs(self) -> "AppConfig":
        """Refuse a half-configured probe identity (FRE-1887).

        The client id without the email would accept a service token and map it to nobody.
        The email without the client id would leave the probe identity with no way in, and
        would still blind the memory of any request that resolves to it.

        Raises:
            ValueError: When exactly one of ``cf_access_probe_client_id`` and
                ``probe_user_email`` is set. Blank values count as unset.
        """
        client_id = bool(self.cf_access_probe_client_id.strip())
        email = bool(self.probe_user_email.strip())
        if client_id != email:
            raise ValueError(
                "cf_access_probe_client_id and probe_user_email must be set both or neither."
            )
        return self

    @model_validator(mode="after")
    def _validate_service_lifetime_exceeds_orchestrator_cap(self) -> "AppConfig":
        """Refuse a service request bound that does not exceed the orchestrator cap (ADR-0143 D2).

        The orchestrator's cap must fire first on a long but live turn. The service bound
        is for the turn in which something below it did not return.

        Raises:
            ValueError: When ``service_request_task_lifetime_seconds`` is not strictly above
                ``orchestrator_turn_lifetime_seconds``.
        """
        if self.service_request_task_lifetime_seconds <= self.orchestrator_turn_lifetime_seconds:
            raise ValueError(
                "service_request_task_lifetime_seconds "
                f"({self.service_request_task_lifetime_seconds}) must exceed "
                f"orchestrator_turn_lifetime_seconds ({self.orchestrator_turn_lifetime_seconds})."
            )
        return self

    @model_validator(mode="after")
    def _validate_sub_agent_rounds_by_thoroughness(self) -> "AppConfig":
        """Refuse a thoroughness budget above the sub-agent cap, or below zero (ADR-0150 AC-6).

        Refused, not clamped: a clamp would let an over-cap value load, and the
        cap is the limit no per-level number may exceed.

        Raises:
            ValueError: When any explicit value is negative or above
                ``sub_agent_max_tool_iterations``.
        """
        cap = self.sub_agent_max_tool_iterations
        bad = {
            level: rounds
            for level, rounds in self.sub_agent_rounds_by_thoroughness.items()
            if rounds < 0 or rounds > cap
        }
        if bad:
            raise ValueError(
                f"sub_agent_rounds_by_thoroughness values must be between 0 and "
                f"sub_agent_max_tool_iterations ({cap}); offending: {bad}."
            )
        return self

    @model_validator(mode="after")
    def _validate_compression_geometry(self) -> "AppConfig":
        """Reject configurations that leave too little budget for head + middle.

        Recovery plan 2026-05-05 (Wave 0.2): the prior defaults of
        context_window_max_tokens=2048 and within_session_min_tail_tokens=2000
        left ~48 tokens for system prompt, skills, memory, and middle. Catch
        any future drift back into that pathology at config load time.
        """
        absolute_tail = int(self.context_window_max_tokens * self.within_session_min_tail_ratio)
        head_middle_budget = self.context_window_max_tokens - absolute_tail
        if head_middle_budget < 1024:
            raise ValueError(
                "Compression geometry leaves less than 1024 tokens for head+middle: "
                f"context_window_max_tokens={self.context_window_max_tokens}, "
                f"within_session_min_tail_ratio={self.within_session_min_tail_ratio}, "
                f"absolute_tail={absolute_tail}, head_middle_budget={head_middle_budget}. "
                "Lower the ratio, raise the window, or both."
            )
        # FRE-942: the tail ceiling must sit above its floor, or the bound would
        # contradict the guaranteed minimum and the walk's precedence is undefined.
        if self.within_session_max_tail_ratio <= self.within_session_min_tail_ratio:
            raise ValueError(
                "within_session_max_tail_ratio must exceed within_session_min_tail_ratio: "
                f"max={self.within_session_max_tail_ratio}, "
                f"min={self.within_session_min_tail_ratio}."
            )
        return self

    @model_validator(mode="after")
    def _validate_substrate_isolation(self) -> "AppConfig":
        """Refuse to start in TEST environment when substrate URIs point to prod defaults.

        This guard prevents test runs from accidentally writing to the production
        Neo4j graph, Elasticsearch indices, or PostgreSQL database (main app or
        sysgraph).  It fires when ALL three conditions hold:

        1. ``environment == Environment.TEST``
        2. At least one of the four substrate URIs matches the default prod
           fingerprint (localhost on the canonical port).
        3. ``allow_test_writes_to_prod_substrate`` is not set.

        Raises:
            ValueError: When the conditions above are all met, with an actionable
                message naming the offending URIs and the env vars to fix them.
        """
        if self.environment != Environment.TEST:
            return self
        if self.allow_test_writes_to_prod_substrate:
            return self

        offenders: list[str] = []
        if is_prod_neo4j_uri(self.neo4j_uri):
            offenders.append(f"neo4j_uri={self.neo4j_uri!r}")
        if is_prod_elasticsearch_url(self.elasticsearch_url):
            offenders.append(f"elasticsearch_url={self.elasticsearch_url!r}")
        if is_prod_postgres_url(self.database_url):
            offenders.append(f"database_url={self.database_url!r}")
        if is_prod_postgres_url(self.database_admin_url):
            offenders.append(f"database_admin_url={self.database_admin_url!r}")
        if is_prod_postgres_url(self.sysgraph_database_url):
            offenders.append(f"sysgraph_database_url={self.sysgraph_database_url!r}")

        if not offenders:
            return self

        raise ValueError(
            f"Running in TEST environment (APP_ENV=test) but substrate URIs point to "
            f"prod/dev defaults. Offending: {', '.join(offenders)}. "
            "Set AGENT_NEO4J_URI=bolt://localhost:7688 (test stack), "
            "AGENT_ELASTICSEARCH_URL=http://localhost:9201, "
            "AGENT_DATABASE_URL=<test-db-url>, "
            "AGENT_DATABASE_ADMIN_URL=<test-db-url>, "
            "AGENT_SYSGRAPH_DATABASE_URL=<test-db-url>, "
            "or set AGENT_ALLOW_TEST_WRITES_TO_PROD_SUBSTRATE=1 to bypass (use with care)."
        )

    @model_validator(mode="after")
    def _validate_owner_storage_allowlist(self) -> "AppConfig":
        """Refuse to boot when the private profile's stores resolve off the owner allowlist.

        ADR-0112 AC-1: in the `private` (default) substrate profile, every resolved
        Postgres/Neo4j/Elasticsearch target must be owner-controlled — loopback, or a
        host declared in `owner_storage_allowlist`. A provider/managed hostname can
        never be passed off as owned by default.

        Fires whenever `substrate_profile == "private"` — independent of
        `environment` (this is a custody guard, not a test-isolation guard; the
        automated test suite instead declares `AGENT_SUBSTRATE_PROFILE=test` via
        `tests/conftest.py` to stay out of scope).

        Checks the same five Postgres/Neo4j/Elasticsearch fields the FRE-375 guard
        above checks, since `config/substrate.yaml`'s `private` profile maps its
        `postgres`/`neo4j`/`elasticsearch` components to exactly `database_url`/
        `neo4j_uri`/`elasticsearch_url` (see
        tests/personal_agent/config/test_substrate_manifest_drift.py, which fails
        loudly if that mapping ever changes).

        Raises:
            ValueError: When a store resolves to a host outside the allowlist.
        """
        if self.substrate_profile != "private":
            return self

        offenders: list[str] = []
        if not is_owner_controlled_host(self.database_url, self.owner_storage_allowlist):
            offenders.append(f"database_url={self.database_url!r}")
        if not is_owner_controlled_host(self.database_admin_url, self.owner_storage_allowlist):
            offenders.append(f"database_admin_url={self.database_admin_url!r}")
        if not is_owner_controlled_host(self.sysgraph_database_url, self.owner_storage_allowlist):
            offenders.append(f"sysgraph_database_url={self.sysgraph_database_url!r}")
        if not is_owner_controlled_host(self.neo4j_uri, self.owner_storage_allowlist):
            offenders.append(f"neo4j_uri={self.neo4j_uri!r}")
        if not is_owner_controlled_host(self.elasticsearch_url, self.owner_storage_allowlist):
            offenders.append(f"elasticsearch_url={self.elasticsearch_url!r}")

        if not offenders:
            return self

        raise ValueError(
            f"substrate_profile='private' but the following stores resolve off the "
            f"owner allowlist (ADR-0112 AC-1): {', '.join(offenders)}. Add the host "
            "to AGENT_OWNER_STORAGE_ALLOWLIST, point it at a loopback/owned host, or "
            "set AGENT_SUBSTRATE_PROFILE=managed if this is an intentional managed backend."
        )

    @model_validator(mode="after")
    def _validate_dev_test_profile_isolation(self) -> "AppConfig":
        """Refuse to boot when a dev/test substrate profile resolves a prod-fingerprint store.

        ADR-0112 AC-9 (FRE-820): under ``substrate_profile in {"dev", "test"}``,
        every resolved Postgres/Neo4j/Elasticsearch target must be the FRE-375
        test substrate (:7688/:9201/:5433), never a prod/dev-default store —
        independent of ``environment``. This closes the gap ``_validate_
        substrate_isolation`` above leaves open: that guard only fires when
        ``environment == Environment.TEST``, so selecting the dev/test
        substrate PROFILE alone, without also setting ``APP_ENV=test``,
        previously triggered no isolation check at all.

        Checks the same five fields as the FRE-375 guard, since
        ``config/substrate.yaml``'s dev/test profiles map their postgres/
        neo4j/elasticsearch components to exactly those AppConfig fields (see
        tests/personal_agent/config/test_substrate_manifest_drift.py, which
        fails loudly if that mapping ever changes).

        Raises:
            ValueError: When a store resolves to a prod-fingerprint URI.
        """
        if self.substrate_profile not in ("dev", "test"):
            return self
        if self.allow_test_writes_to_prod_substrate:
            return self

        offenders: list[str] = []
        if is_prod_neo4j_uri(self.neo4j_uri):
            offenders.append(f"neo4j_uri={self.neo4j_uri!r}")
        if is_prod_elasticsearch_url(self.elasticsearch_url):
            offenders.append(f"elasticsearch_url={self.elasticsearch_url!r}")
        if is_prod_postgres_url(self.database_url):
            offenders.append(f"database_url={self.database_url!r}")
        if is_prod_postgres_url(self.database_admin_url):
            offenders.append(f"database_admin_url={self.database_admin_url!r}")
        if is_prod_postgres_url(self.sysgraph_database_url):
            offenders.append(f"sysgraph_database_url={self.sysgraph_database_url!r}")

        if not offenders:
            return self

        raise ValueError(
            f"substrate_profile={self.substrate_profile!r} but the following stores "
            f"point at prod/dev defaults (ADR-0112 AC-9): {', '.join(offenders)}. "
            "Set AGENT_NEO4J_URI=bolt://localhost:7688 (test stack), "
            "AGENT_ELASTICSEARCH_URL=http://localhost:9201, "
            "AGENT_DATABASE_URL=<test-db-url>, "
            "AGENT_DATABASE_ADMIN_URL=<test-db-url>, "
            "AGENT_SYSGRAPH_DATABASE_URL=<test-db-url>, "
            "or set AGENT_ALLOW_TEST_WRITES_TO_PROD_SUBSTRATE=1 to bypass (use with care)."
        )

    @model_validator(mode="after")
    def _validate_eval_deployment_isolation(self) -> "AppConfig":
        """Refuse to boot an eval-profile gateway that resolves off the `-eval` substrate.

        FRE-1372 (reopen): the eval gateways gained production-parity behaviour
        settings, interpolated from the real `.env` via `docker-compose.eval.yml`.
        Nothing in that change should ever let an eval gateway's storage resolve to
        production's Postgres/Neo4j/Elasticsearch — `IsolatedArmRunner` issues an
        unscoped `DETACH DELETE` against whatever Neo4j it is pointed at, so a leaked
        production URI there is a production data wipe, not just a stale read.

        `_validate_owner_storage_allowlist` cannot serve this purpose: its allowlist
        (`AGENT_OWNER_STORAGE_ALLOWLIST` in `docker-compose.eval.yml`) deliberately
        names both production's compose service names and their `-eval` twins as
        owner-controlled, so a leaked production hostname on an eval gateway passes
        it silently. This checks the `-eval` naming convention directly instead.

        Fires whenever `deployment_profile == "eval"` — a compose-literal in both
        `docker-compose.eval.yml` services, never interpolated, so it cannot drift.
        `is_eval_host` also accepts loopback (see its own docstring): a real eval
        gateway container reaches its substrate over the compose network by service
        name, never its own loopback, so loopback here is never a *working*
        connection to production's graph — only ever a broken one, or the test
        suite's own ad hoc, unrelated-purpose `AppConfig` constructions against the
        FRE-375 test stack (`bolt://localhost:7688`, etc., for required-secret
        enforcement / SLM endpoint resolution tests that have nothing to do with
        substrate isolation).

        `sysgraph_database_url` IS checked here too, added after master's gate review
        of this same reopen (2026-09-14): eval never sets `AGENT_SYSGRAPH_DATABASE_URL`
        today, so it resolves to the field default (`...@localhost:5432/...`) —
        loopback, which `is_eval_host` already accepts, so this check is inert right
        now. It exists for the day this PR's own pattern repeats: a future parity
        pass adding `AGENT_SYSGRAPH_DATABASE_URL: ${AGENT_SYSGRAPH_DATABASE_URL}` to
        `docker-compose.eval.yml` would otherwise sail through both this validator
        (which didn't check the field) and `_validate_owner_storage_allowlist`
        (already disabled for `substrate_profile != "private"`) with zero guard
        rejecting a leaked production sysgraph Postgres URL (ADR-0105).

        Raises:
            ValueError: When a store resolves to a non-`-eval`, non-loopback host.
        """
        if self.deployment_profile != "eval":
            return self

        offenders: list[str] = []
        if not is_eval_host(self.neo4j_uri):
            offenders.append(f"neo4j_uri={self.neo4j_uri!r}")
        if not is_eval_host(self.elasticsearch_url):
            offenders.append(f"elasticsearch_url={self.elasticsearch_url!r}")
        if not is_eval_host(self.database_url):
            offenders.append(f"database_url={self.database_url!r}")
        if not is_eval_host(self.database_admin_url):
            offenders.append(f"database_admin_url={self.database_admin_url!r}")
        if not is_eval_host(self.sysgraph_database_url):
            offenders.append(f"sysgraph_database_url={self.sysgraph_database_url!r}")

        if not offenders:
            return self

        raise ValueError(
            f"deployment_profile='eval' but the following stores do not resolve to "
            f"an `-eval` host (FRE-1372): {', '.join(offenders)}. Point every eval "
            "gateway substrate URL at its `-eval` compose service "
            "(postgres-eval/neo4j-eval/elasticsearch-eval), never production's."
        )

    @model_validator(mode="after")
    def _validate_grounding_enforcement_band(self) -> "AppConfig":
        """Reject grounding-enforcement settings that deadlock every model on heavy.

        ADR-0138 D5 / FRE-1285. Both checks close a **silent permanent-heavy** failure:
        the system keeps answering, every model stays maximally enforced forever, and the
        only tell is a log line nobody is watching. They are validated here, at boot,
        because the objects they feed are otherwise constructed lazily *inside the turn
        path* — where the failure is a caught exception per turn rather than a refusal to
        start.

        - ``demote_below >= grounding_compliance_bar`` collapses or inverts the hysteresis
          band, so ``EnforcementBand`` raises on construction. Selection catches it and
          falls back to heavy with ``probation=False``, so no observation is ever written
          and no model can ever be measured — the band failure erases the metric too.
        - ``min_samples > window_size`` means the window can never reach its own minimum,
          so every reading is ``INSUFFICIENT_SAMPLES`` forever.

        Returns:
            The validated config.

        Raises:
            ValueError: When either relation would deadlock enforcement on heavy.
        """
        if self.grounding_enforcement_demote_below >= self.grounding_compliance_bar:
            raise ValueError(
                "grounding_enforcement_demote_below "
                f"({self.grounding_enforcement_demote_below}) must sit strictly below "
                f"grounding_compliance_bar ({self.grounding_compliance_bar}): ADR-0138 D5 "
                "requires separate promote/demote thresholds, and a collapsed or inverted "
                "band makes EnforcementBand raise on every turn — which fails safe to "
                "heavy with probation off, so no model can ever be measured again."
            )
        if self.grounding_compliance_min_samples > self.grounding_compliance_window_size:
            raise ValueError(
                f"grounding_compliance_min_samples ({self.grounding_compliance_min_samples}) "
                "exceeds grounding_compliance_window_size "
                f"({self.grounding_compliance_window_size}): the window can never reach its "
                "own minimum, so every model reads INSUFFICIENT_SAMPLES forever and stays "
                "permanently heavy."
            )
        return self

    @model_validator(mode="after")
    def _validate_config_guard_policy(self) -> "AppConfig":
        """Orphan-``.env`` policy check (ADR-0099 D4, FRE-649).

        Reads ``config/model_roles.yaml`` (if present) and warn-loud (never
        raise) on any orphan ``.env.example`` key — a policy finding;
        CI/pre-commit (``scripts/check_config.py``) is the hard gate for
        these, not boot. A missing or unreadable matrix file is skipped
        silently, so it can never make an otherwise-valid ``AppConfig()``
        construction fail.

        The required-secret-per-profile *safety* check (ADR-0099 D4's other
        half of this hook) deliberately does **not** live here — see
        ``enforce_required_secrets`` and its call site in
        ``load_app_config()`` for why.
        """
        root = repo_root()
        matrix = load_matrix(root)
        if not matrix:
            return self

        orphans = check_orphan_env_keys(root)
        if orphans:
            log.warning(
                "config_guard_orphan_env_keys",
                orphan_findings=[o.message for o in orphans],
            )
        return self


def enforce_required_secrets(config: "AppConfig", *, root: Path | None = None) -> None:
    """Hard-fail if a secret required by the ACTIVE profile is unset (ADR-0099 D4, FRE-649).

    Deliberately a plain function called from ``load_app_config()`` — the
    real application-boot entry point — rather than an ``AppConfig``
    ``model_validator``. Ad-hoc ``AppConfig()`` / ``.model_validate()``
    construction is pervasive across the test suite (tests deliberately
    bypass env-file loading for isolation). A pydantic validator would fire on
    every one of those incidental constructions; a plain post-construction check
    called only from the real boot path fires only when the application is
    actually starting.

    **Keyed on ``deployment_profile`` since FRE-916 phase 2.** It previously
    derived the profile from ``model_config_path`` — which catalog file was
    selected — and that field no longer exists (ADR-0121 collapsed the two
    catalogs into one). ``settings.environment`` was considered and rejected as
    the replacement: ``APP_ENV=eval`` maps to ``DEVELOPMENT`` via
    :func:`get_environment`, so keying on it would silently stop enforcing the
    cloud secrets on the eval stack, which enforces them today.

    Args:
        config: The constructed ``AppConfig`` to check.
        root: Repo root override (test seam); defaults to ``repo_root()``.

    Raises:
        ValueError: When the active deployment profile requires a secret that is unset.
    """
    resolved_root = root if root is not None else repo_root()
    matrix = load_matrix(resolved_root)
    if not matrix:
        return

    profile = config.deployment_profile
    required_secrets_by_profile = matrix.get("required_secrets", {})
    required_secrets: list[str] = (
        required_secrets_by_profile.get(profile, [])
        if isinstance(required_secrets_by_profile, dict)
        else []
    )
    missing = [name for name in required_secrets if getattr(config, name, None) is None]
    if missing:
        raise ValueError(
            f"Deployment profile {profile!r} (AGENT_DEPLOYMENT_PROFILE) requires "
            f"secrets {missing} but they are unset. "
            "Set the corresponding AGENT_* env var(s) before starting."
        )


def _log_active_substrate_profile(config: "AppConfig") -> None:
    """Log the declared substrate backends for the active profile (ADR-0112 / FRE-816).

    Boot observability for the backend-selection seam: emits, at startup, which
    profile is active and — per D3 component — its declared custody ``kind`` and
    ``source``. Reads the manifest declaration only (via
    ``config_guard.load_substrate_manifest``); it deliberately does NOT resolve
    targets, so it stays free of the model-loader import chain that runs during
    the settings-module partial-import window. Never logs a target *value* (a
    ``managed_*`` URL may embed a credential). Non-fatal: any error warns, never
    wedges boot.
    """
    try:
        from personal_agent.config.config_guard import (  # noqa: PLC0415
            load_substrate_manifest,
            repo_root,
        )

        manifest = load_substrate_manifest(repo_root())
        profiles = manifest.get("profiles")
        rows = profiles.get(config.substrate_profile) if isinstance(profiles, dict) else None
        if not isinstance(rows, dict):
            log.warning(
                "substrate_profile_undeclared",
                substrate_profile=config.substrate_profile,
            )
            return
        log.info(
            "substrate_profile_active",
            substrate_profile=config.substrate_profile,
            backends={
                component: {
                    "kind": row.get("kind"),
                    "source": row.get("source"),
                }
                for component, row in rows.items()
                if isinstance(row, dict)
            },
        )
    except Exception as exc:  # noqa: BLE001 — boot observability must never down the service
        log.warning(
            "substrate_profile_log_failed",
            substrate_profile=config.substrate_profile,
            error=str(exc),
        )


_settings: AppConfig | None = None


def enforce_reasoning_declaration(config: "AppConfig", *, root: Path | None = None) -> None:
    """Refuse to boot a producer whose reasoning depth nobody declared (FRE-1007).

    The ticket's rule, verbatim: "any scheduled or background model call with no
    declared role, model binding, budget and reasoning configuration refuses to
    start. Not a warning and not a default." The findings this raises on are
    *safety* class — an undeclared producer runs at whatever the provider chose,
    and the digest was doing exactly that in the most expensive configuration
    available, discovered on a spend graph rather than at boot.

    A plain function called from :func:`load_app_config` rather than an
    ``AppConfig`` ``model_validator``, for the reason
    :func:`enforce_required_secrets` already documents: ad-hoc ``AppConfig()``
    construction is pervasive across the test suite, and a validator would fire
    on every incidental one. ``config`` is accepted (and unused) to match that
    sibling's signature, so the boot path reads as one list of enforcements.

    Args:
        config: The constructed ``AppConfig``. Present for signature parity with
            the sibling enforcement functions; the declaration lives in the
            catalog, not in ``AppConfig``.
        root: Repo (or fixture) root override (test seam); defaults to
            :func:`~personal_agent.config.config_guard.repo_root`.

    Raises:
        ValueError: When any role-bound ``kind: llm`` deployment declares no
            reasoning configuration, or declares one the provider drops or
            rejects.
    """
    from personal_agent.config.config_guard import (  # noqa: PLC0415 — avoid import cycle
        check_reasoning_declaration,
    )

    resolved_root = root if root is not None else repo_root()
    # SAFETY findings only. The policy-class half of this check asks litellm what a
    # declared value becomes, and litellm's per-model capability map is fetched from
    # GitHub at import — so on a host whose egress reaches the provider but not
    # GitHub, that half reports every Anthropic reasoning parameter unsupported.
    # Raising on it here would let a network condition refuse to boot the
    # application over a config file that had not changed. CI/pre-commit runs the
    # same check with the map present and blocks the deploy instead (ADR-0099 D4:
    # safety blocks boot, policy blocks CI). Because the boot path drops the policy
    # half, it does not ask litellm at all (``verify_wire=False``): loading the SDK
    # for findings that are then thrown away cost about 200 MB and 3 s for every
    # process that reads the settings (FRE-1982).
    findings = [
        f
        for f in check_reasoning_declaration(resolved_root, verify_wire=False)
        if f.severity == "safety"
    ]
    if not findings:
        return
    detail = "\n  ".join(str(finding) for finding in findings)
    raise ValueError(
        "Refusing to start: a background producer's reasoning configuration is "
        f"undeclared or ineffective (FRE-1007).\n  {detail}\n"
        "Declare it on the deployment in config/models.yaml. Run "
        "`uv run python scripts/check_config.py` for the same report."
    )


def enforce_slm_endpoint_declared(config: AppConfig) -> None:
    """Require a real DEPLOYMENT to declare its SLM endpoint (ADR-0132 D4).

    Scoped to the deployed profiles (``cloud``, ``eval``) — the ones whose
    compose file declares the profile explicitly — rather than to every
    construction of the config. Two reasons, both measured rather than assumed:

    * ``settings = get_settings()`` runs at import scope across the codebase, so
      an unconditional failure bricks every script, CLI entrypoint and diagnostic
      on a host whose ``.env`` predates this field — including the tooling needed
      to diagnose it.
    * Static tooling legitimately loads config with no deployment behind it.
      ``scripts/check_config.py`` (the ADR-0099 cross-config guard, run by
      pre-commit and CI) does exactly this, and CI runners have no ``.env`` at
      all — an unconditional check turns every CI run red.

    The dead-default class stays closed regardless of profile: the field has no
    default, so an unset value can never resolve to something unreachable. Where
    this check does not apply, :attr:`AppConfig.resolved_slm_base_url` raises at
    the point of use instead.

    Args:
        config: The freshly constructed application config.

    Raises:
        ValueError: If a deployed profile declares no SLM endpoint.
    """
    if config.slm_base_url or config.deployment_profile not in ("cloud", "eval"):
        return
    raise ValueError(
        "AGENT_SLM_BASE_URL is not set. Every deployment must declare its own SLM "
        f"endpoint (deployment_profile={config.deployment_profile!r}): cloud -> the "
        "internal Caddy egress URL, local -> a direct SLM URL, eval -> its "
        "compose-declared endpoint, APP_ENV=test -> the FRE-375 fixture value. "
        "ADR-0132 D4 deliberately removed the default rather than replacing it."
    )


def enforce_experimental_litellm_handler_disabled(config: AppConfig) -> None:
    """Refuse to boot if litellm's experimental OpenAI base-handler flag is set (ADR-0141 D2.2).

    ``EXPERIMENTAL_OPENAI_BASE_LLM_HTTP_HANDLER=true`` reroutes litellm's
    OpenAI-SDK-route dispatch through the generic ``AsyncHTTPHandler``-based
    handler instead of the OpenAI SDK path. That handler drops any ``client=``
    kwarg that is not an ``AsyncHTTPHandler`` instance without error
    (``llms/custom_httpx/llm_http_handler.py``), so the guarded ``AsyncOpenAI``
    client :class:`~personal_agent.llm_client.litellm_client.LiteLLMClient`
    injects for that route would silently detach — the egress guard would
    stop guarding with no signal anywhere.

    Args:
        config: The constructed ``AppConfig`` — carries the flag as
            ``experimental_openai_base_llm_http_handler`` (aliased directly to
            litellm's own bare env var name, not one of ours).

    Raises:
        ValueError: If the flag is set.
    """
    if not config.experimental_openai_base_llm_http_handler:
        return
    raise ValueError(
        "Refusing to start: EXPERIMENTAL_OPENAI_BASE_LLM_HTTP_HANDLER is set. This "
        "litellm flag silently drops the egress-guarded AsyncOpenAI client injected "
        "for OpenAI-SDK-route dispatch (ADR-0141 D2.2) — unset it, or add matching "
        "AsyncHTTPHandler-based guard support before enabling it."
    )


def warn_unsatisfiable_cache_reset_min_run(config: "AppConfig") -> None:
    """Warn when a cache-reset ``min_run`` floor exceeds the user turns the history keeps (FRE-1136).

    ``turns_since_reset`` counts the user messages in the working history. The history
    slice keeps at most ``conversation_max_history_messages // 2`` of them, and the turn
    in progress adds one. A floor above that count makes the scheduler answer
    ``below_min_run`` for ever.

    Warn only, never raise: the two values can contradict each other in a running
    deployment, and a refusal would stop the gateway from starting. Changing either value
    is a separate decision. A plain function called from ``load_app_config()``, like the
    other boot checks, so it logs once at startup and not on every ``AppConfig()`` built
    by a test.

    Args:
        config: The loaded application configuration.
    """
    reachable = config.conversation_max_history_messages // 2 + 1
    floors = {
        "cache_reset_min_run_turns_local": config.cache_reset_min_run_turns_local,
        "cache_reset_min_run_turns_cloud": config.cache_reset_min_run_turns_cloud,
    }
    unsatisfiable = {name: value for name, value in floors.items() if value > reachable}
    if unsatisfiable:
        log.warning(
            "cache_reset_min_run_unsatisfiable",
            conversation_max_history_messages=config.conversation_max_history_messages,
            max_user_turns_in_history=reachable,
            unsatisfiable=unsatisfiable,
            effect="the cache-reset scheduler holds with below_min_run for ever on these backends",
        )


def load_app_config() -> AppConfig:
    """Load and validate application configuration.

    This function:
    1. Loads .env files in priority order (via env_loader)
    2. Creates AppConfig instance (reads from environment variables)
    3. Validates all values using Pydantic
    4. Logs configuration loading using structlog

    Returns:
        Validated AppConfig instance.

    Raises:
        ValidationError: If configuration validation fails.
        ValueError: If a secret required by the active profile is unset
            (ADR-0099 D4, FRE-649 — see ``enforce_required_secrets``).
    """
    log.info("loading_app_config", environment=get_environment().value)

    # Load .env files in priority order before creating AppConfig
    load_env_files()

    try:
        config = AppConfig()
        enforce_required_secrets(config)
        enforce_slm_endpoint_declared(config)
        enforce_reasoning_declaration(config)
        enforce_experimental_litellm_handler_disabled(config)
        _log_active_substrate_profile(config)
        warn_unsatisfiable_cache_reset_min_run(config)
        log.info(
            "app_config_loaded",
            environment=config.environment.value,
            debug=config.debug,
            log_level=config.log_level,
            log_format=config.log_format,
        )
        return config
    except Exception as e:
        log.error("app_config_load_failed", error=str(e), error_type=type(e).__name__)
        raise


def get_settings() -> AppConfig:
    """Get the application settings singleton.

    Returns:
        AppConfig instance (singleton pattern).
    """
    global _settings
    if _settings is None:
        _settings = load_app_config()
    return _settings
