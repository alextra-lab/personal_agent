"""The calls of the facts check to the local model server (FRE-2011).

Two kinds of call, both plain HTTP to the origin of the deployment, as in the study of FRE-2009:

* ``chat``: ``POST /v1/chat/completions`` with temperature 0 and thinking off (split, query, chat judge).
* ``decide``: ``POST /v1/systemone``, the decision endpoint: one choice with a probability for each answer.
  It does not think and writes no text. Each call carries a new ``cache_salt``, because without one a repeat
  gives other probabilities.

The text model is the deployment ``fact_check_model_key`` and the judge is ``fact_check_judge_model_key``
(exchangeable by configuration). The check refuses a deployment that is not local: the
statements of the person never go to a paid model. The model id comes from the catalog.

Priority: every call takes a ``BACKGROUND`` slot of the deployment. Before it asks for the slot, a call waits
while a chat turn is live (``wait_for_idle``), because a free slot is taken at once and a waiting turn would
lose the model for the length of the call. One call already in flight still overlaps a turn that starts.

The text of the statement and of the page is never logged here.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any

import structlog

from personal_agent.config import settings
from personal_agent.fact_check.rule import Reading
from personal_agent.llm_client.concurrency import get_inference_concurrency_controller
from personal_agent.llm_client.models import Placement
from personal_agent.llm_client.priority import InferencePriority
from personal_agent.security import create_guarded_http_client

log = structlog.get_logger(__name__)

#: The question of the decision judge. Byte for byte the request of the 780-pair run of FRE-2009.
INSTRUCTIONS = "Does the passage support the statement? Use only the passage."
CRITERIA: dict[str, str] = {
    "supported": "The passage states or directly implies that the statement is true.",
    "contradicted": "The passage states something that shows that the statement is false.",
    "not_settled": "The passage does not give enough information to decide.",
}

_CALL_TIMEOUT_S = 120.0
_SLOT_WAIT_S = 300.0
#: How long a call waits for a live turn to end, and how often it looks.
_IDLE_POLL_S = 1.0
MAX_IDLE_WAIT_S = 900.0


class ModelUnavailableError(Exception):
    """The local model cannot serve the check: not local, no endpoint, an error or a bad answer."""


async def wait_for_idle(max_wait_s: float = MAX_IDLE_WAIT_S) -> None:
    """Wait until no chat turn is live in this process.

    Args:
        max_wait_s: The longest wait.

    Raises:
        ModelUnavailableError: A turn is still live after ``max_wait_s``.
    """
    from personal_agent.service.request_tasks import get_request_task_registry  # noqa: PLC0415

    deadline = time.monotonic() + max_wait_s
    while any(r.state == "live" for r in get_request_task_registry().records()):
        if time.monotonic() >= deadline:
            raise ModelUnavailableError("busy")
        await asyncio.sleep(_IDLE_POLL_S)


#: The question of the privacy guard. It is asked with the same endpoint as the judge, on the chat deployment.
PRIVATE_INSTRUCTIONS = (
    "Is this statement about a private person or the user's own life (family, friends, health, work, home, "
    "plans), and not about a public person, place, work, product or event?"
)
PRIVATE_CRITERIA = {
    "yes": (
        "The statement is about a private person or about the personal life of the user: family, friends, "
        "health, work, home or plans."
    ),
    "no": "The statement is about a public person, place, work, product or event, or about a general fact.",
}


def _private_yes(body: Any) -> float:
    answer = body["answers"]["v"]["probabilities"]
    yes, no = float(answer["yes"]), float(answer["no"])
    if abs(yes + no - 1.0) > 0.05 or not 0.0 <= yes <= 1.0:
        raise ValueError("the probabilities do not add up to 1")
    return yes


def _probabilities(body: Any) -> Reading:
    answer = body["answers"]["v"]["probabilities"]
    reading = Reading(
        supported=float(answer["supported"]),
        contradicted=float(answer["contradicted"]),
        not_settled=float(answer["not_settled"]),
    )
    if abs(reading.supported + reading.contradicted + reading.not_settled - 1.0) > 0.05:
        raise ValueError("the probabilities do not add up to 1")
    return reading


@dataclass(frozen=True)
class _Deployment:
    key: str
    model: str
    origin: str


def _resolve(key: str) -> _Deployment:
    """Read a deployment from the catalog and refuse one that is not local."""
    from personal_agent.config import load_model_config  # noqa: PLC0415

    config = load_model_config()
    definition = config.models.get(key)
    if definition is None:
        raise ModelUnavailableError("unknown_deployment")
    priced = (definition.input_cost_per_token or 0.0) > 0.0 or (
        definition.output_cost_per_token or 0.0
    ) > 0.0
    if config.placement_of(key) is not Placement.LOCAL or priced:
        raise ModelUnavailableError("not_local")
    endpoint = definition.endpoint
    if not endpoint and definition.provider:
        provider = config.providers.get(definition.provider)
        endpoint = provider.base_url if provider is not None else None
    if not endpoint:
        raise ModelUnavailableError("no_endpoint")
    return _Deployment(key, definition.id, endpoint.rstrip("/").removesuffix("/v1"))


class SlmClient:
    """The local models of the facts check: one for the text, one for the judge.

    Args:
        chat_key: The deployment of the split, the query and the deciding sentence. Defaults to
            ``settings.fact_check_model_key``.
        judge_key: The deployment of the decision judge. Defaults to ``settings.fact_check_judge_model_key``.

    Raises:
        ModelUnavailableError: A deployment is unknown, not local, or has no endpoint.
    """

    def __init__(self, chat_key: str | None = None, judge_key: str | None = None) -> None:
        """Resolve both deployments, their model ids and their origins."""
        self._chat_fixed = _resolve(chat_key) if chat_key else None
        self._judge_fixed = _resolve(judge_key) if judge_key else None
        self._send_today = True

    @property
    def _chat(self) -> _Deployment:
        """The chat deployment. Read from the setting at each call, so a change holds from the next job."""
        return self._chat_fixed or _resolve(settings.fact_check_model_key)

    @property
    def _judge(self) -> _Deployment:
        """The judge deployment. Read from the setting at each call."""
        return self._judge_fixed or _resolve(settings.fact_check_judge_model_key)

    async def _post(
        self, target: _Deployment, path: str, body: dict[str, Any], *, wait: bool = True
    ) -> Any:
        """Send one request in a BACKGROUND slot, after the live turns (unless ``wait`` is false)."""
        if wait:
            await wait_for_idle()
        controller = get_inference_concurrency_controller()
        try:
            async with controller.request_slot(
                target.key, priority=InferencePriority.BACKGROUND, timeout=_SLOT_WAIT_S
            ):
                async with create_guarded_http_client(timeout=_CALL_TIMEOUT_S) as client:
                    response = await client.post(f"{target.origin}{path}", json=body)
        except ModelUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - one reason code is enough, never the text
            raise ModelUnavailableError(type(exc).__name__) from exc
        if response.status_code >= 400:
            raise ModelUnavailableError(f"http_{response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise ModelUnavailableError("bad_json") from exc

    async def chat(self, system: str, user: str, *, max_tokens: int) -> str:
        """Ask the model for text, with temperature 0 and thinking off.

        Args:
            system: The system prompt (a fixed prompt of the check, never page text).
            user: The user message.
            max_tokens: The limit of the answer.

        Returns:
            The text of the answer.

        Raises:
            ModelUnavailableError: The call failed or the answer is not a chat answer.
        """
        chat = self._chat
        body = {
            "model": chat.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        data = await self._post(chat, "/v1/chat/completions", body)
        try:
            return str(data["choices"][0]["message"].get("content") or "")
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ModelUnavailableError("bad_chat_answer") from exc

    async def private(self, statement: str, *, wait: bool = True) -> float:
        """Return the probability that a statement is about a private person or the user's own life.

        The privacy guard of the facts check: a statement with a probability at or over the threshold is not
        searched on the internet. It fails closed: an answer that is missing or not valid raises, so that no
        search follows.

        Args:
            statement: The statement or the selected text.
            wait: ``False`` for the request of a person (the route): the call does not wait for an idle model.

        Returns:
            The probability of ``yes``, from 0 to 1.

        Raises:
            ModelUnavailableError: The call failed or the answer has no valid probabilities.
        """
        chat = self._chat
        body = {
            "model": chat.model,
            "cache_salt": uuid.uuid4().hex,
            "state": {"statement": statement},
            "questions": {
                "v": {
                    "type": "choice",
                    "instructions": PRIVATE_INSTRUCTIONS,
                    "criteria": PRIVATE_CRITERIA,
                }
            },
        }
        data = await self._post(chat, "/v1/systemone", body, wait=wait)
        try:
            return _private_yes(data)
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelUnavailableError("bad_private_answer") from exc

    async def decide(self, passage: str, statement: str, today: str) -> Reading:
        """Judge one passage against one statement with the decision endpoint.

        The page text goes only into ``state.passage``. ``today`` is the date of today, so that the judge can
        weigh an old page. When the server refuses the state with the date (HTTP 400 or 422), the call is
        sent once more without it, and later calls send none.

        Args:
            passage: One passage (untrusted page text).
            statement: The statement.
            today: The date of today, ISO form.

        Returns:
            The probabilities of the three choices.

        Raises:
            ModelUnavailableError: The call failed or the answer has no probabilities.
        """
        judge = self._judge
        for attempt in (0, 1):
            state = {"passage": passage, "statement": statement}
            if self._send_today:
                state["today"] = today
            body = {
                "model": judge.model,
                "cache_salt": uuid.uuid4().hex,
                "state": state,
                "questions": {
                    "v": {"type": "choice", "instructions": INSTRUCTIONS, "criteria": CRITERIA}
                },
            }
            try:
                data = await self._post(judge, "/v1/systemone", body)
            except ModelUnavailableError as exc:
                if attempt == 0 and self._send_today and str(exc) in ("http_400", "http_422"):
                    self._send_today = False
                    log.warning("fact_check_today_field_refused")
                    continue
                raise
            try:
                return _probabilities(data)
            except (KeyError, TypeError, ValueError) as exc:
                raise ModelUnavailableError("bad_decision_answer") from exc
        raise ModelUnavailableError("bad_decision_answer")  # pragma: no cover - the loop returns
