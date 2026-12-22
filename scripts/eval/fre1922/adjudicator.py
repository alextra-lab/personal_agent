"""FRE-1922: the entity adjudicator. The frozen prompt, the request, the reply and the order rule.

ADR-0114 D5 stage 2 labels a candidate pair of entities with one of five labels. This module holds
the part of that decision that stage 1 scores and that stage 2 will reuse (FRE-1923 says "the same
prompt and model role"):

* :data:`SYSTEM_PROMPT`, the owner's rule in words, with invented examples only;
* :func:`build_messages`, which gives the model the entity type, both names and both descriptions
  and nothing else (no class, no similarity, no pair id);
* :func:`request_body`, which sends the catalog sampler of one mode of the local deployment;
* :func:`parse_reply`, where a reply that cannot be read counts as ``uncertain``;
* :func:`combine`, which turns the two orders of one pair into one label.

The prompt is frozen before the first scored call. :data:`PROMPT_SHA256` covers the prompt text,
the reply schema and the description cut, so a change to any of them changes the hash that
``run.py freeze`` wrote and that ``run.py score`` checks.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import yaml  # type: ignore[import-untyped]

Label = Literal["ALIAS_OF", "SUBSUMED_BY", "RELATED", "DISTINCT", "uncertain"]
Narrower = Literal["first", "second", "none"]

LABELS: tuple[Label, ...] = ("ALIAS_OF", "SUBSUMED_BY", "RELATED", "DISTINCT", "uncertain")
NARROWER: tuple[Narrower, ...] = ("first", "second", "none")

#: A description is cut here before it goes into the prompt (``create_entity`` embeds the whole
#: text; the cut only bounds the prompt).
DESCRIPTION_CHARS = 500
NO_DESCRIPTION = "(none recorded)"

DEPLOYMENT_KEY = "qwen4-35b-a3b"
MODE = "default"
#: Thinking counts toward ``max_tokens``. The cap is the most that fits in the 60 s call limit at
#: about 60 tokens a second; a reply cut by it is ``uncertain`` and is counted.
MAX_TOKENS = 3000
#: The efforts that the ``llamacpp_qwen4`` chat template accepts with thinking on. It answers
#: HTTP 500 to any other control set (config/models.yaml, the entry of ``qwen4-35b-a3b``).
_EFFORTS = ("xhigh", "high", "low")
_SAMPLER_KEYS = ("temperature", "top_p", "top_k", "min_p", "presence_penalty", "repeat_penalty")

SYSTEM_PROMPT = """\
You are the entity adjudicator of a personal knowledge graph. You get two entity records: Entity 1 \
and Entity 2. Each has a name and may have a description. Both have the same entity type. Decide \
how the two referents relate, and answer with one label.

The owner's rule: the same referent in context is an alias, and a narrower referent is \
SUBSUMED_BY.

Labels:
- ALIAS_OF: both names point at the same referent in context. Typical causes: a spelling or case \
variant, a plural, an abbreviation or an acronym, a translation, a short form of the full name, or \
a name with a generic extra word that does not change the referent. The two records can merge \
into one without losing a fact. Test: everything true of one is true of the other.
- SUBSUMED_BY: one referent is narrower than the other. It is a kind, a part, a member, an \
edition, a build or a specialisation of the other, and the other covers more. The two are not the \
same, so they must not merge: the narrower one is linked to the broader one. Test: every Entity X \
is an Entity Y, but not every Y is an X. Name the narrower one in "narrower".
- RELATED: different referents that belong together: siblings, versions or editions of one \
family, rivals, neighbours, a thing and its tool or part. Neither one is narrower than the other.
- DISTINCT: different referents with no useful relation.
- uncertain: the records do not let you decide. Use it, and not a guess, when a merge could be \
wrong.

Rules:
1. Similar spelling or a similar topic is not identity. Different numbers, versions, dates, \
places, people, brands or sides (such as Model 2 and Model 3, or Monday and Tuesday) are \
different referents.
2. Read the descriptions when they exist. A description wins over a name when they conflict. When \
a description is missing, judge on the names alone, and use uncertain when the names do not \
settle it.
3. The order of the two records carries no meaning.
4. A wrong merge corrupts the graph, and a missed merge costs one duplicate. Use ALIAS_OF only \
when you are confident.

Examples (invented):
- Zorvex Systems / Zorvex (Organization): ALIAS_OF. The short form of one company.
- Kelvarin 3 / Kelvarin 4 (TechnicalArtifact): RELATED. Two versions, not one thing.
- Quillfast 2 Pro build / Quillfast 2 (TechnicalArtifact): SUBSUMED_BY, narrower is the first. \
One build of the product.
- Marlowe Quay / Tessaly Harbour (Location): DISTINCT. Two places.
- Orrin / Orrin Labs, no descriptions (Organization): uncertain. The names alone do not say \
whether one company or two.

Answer with JSON only: {"reason": one short sentence, "label": one label, "narrower": "first", \
"second" or "none"}. "narrower" is "none" unless the label is SUBSUMED_BY.\
"""

REPLY_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "reason": {"type": "string", "maxLength": 240},
        "label": {"type": "string", "enum": list(LABELS)},
        "narrower": {"type": "string", "enum": list(NARROWER)},
    },
    "required": ["reason", "label", "narrower"],
    "additionalProperties": False,
}


def prompt_sha256() -> str:
    """Return the hash that freezes the prompt: its text, the reply schema and the cut."""
    material = json.dumps(
        {
            "system": SYSTEM_PROMPT,
            "schema": REPLY_SCHEMA,
            "description_chars": DESCRIPTION_CHARS,
            "no_description": NO_DESCRIPTION,
            "max_tokens": MAX_TOKENS,
            "mode": MODE,
        },
        sort_keys=True,
    )
    return hashlib.sha256(material.encode()).hexdigest()


@dataclass(frozen=True)
class PairInput:
    """What the model may see of one pair. There is no field for a class or a similarity.

    Attributes:
        pair_id: An opaque id. It does not go into the prompt.
        entity_type: The entity type of both records.
        name_a: Name of the first record, in the stored order.
        name_b: Name of the second record.
        desc_a: Description of the first record, or None.
        desc_b: Description of the second record, or None.
    """

    pair_id: str
    entity_type: str
    name_a: str
    name_b: str
    desc_a: str | None = None
    desc_b: str | None = None


@dataclass(frozen=True)
class Verdict:
    """The reply of one call.

    Attributes:
        label: The label. ``uncertain`` when the reply could not be read.
        narrower: Which record the model calls narrower, by position in the prompt.
        parsed: False when the reply was not valid JSON with a known label.
        reason: The model's one-sentence reason (empty when not parsed).
    """

    label: Label
    narrower: Narrower
    parsed: bool
    reason: str = ""


def _description(text: str | None) -> str:
    cleaned = " ".join((text or "").split())
    return cleaned[:DESCRIPTION_CHARS] if cleaned else NO_DESCRIPTION


def build_messages(pair: PairInput, *, reversed_order: bool) -> list[dict[str, str]]:
    """Build the chat messages for one pair in one order.

    Args:
        pair: The pair.
        reversed_order: True to show the second record as Entity 1.

    Returns:
        A system message and a user message. The user message holds the entity type, both names
        and both descriptions, and nothing else.
    """
    first = (pair.name_b, pair.desc_b) if reversed_order else (pair.name_a, pair.desc_a)
    second = (pair.name_a, pair.desc_a) if reversed_order else (pair.name_b, pair.desc_b)
    user = (
        f"Entity type: {pair.entity_type}\n\n"
        f"Entity 1\nName: {first[0]}\nDescription: {_description(first[1])}\n\n"
        f"Entity 2\nName: {second[0]}\nDescription: {_description(second[1])}"
    )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def load_sampler(
    models_yaml: Path, deployment: str = DEPLOYMENT_KEY, mode: str = MODE
) -> dict[str, object]:
    """Read one mode of a deployment from the catalog file.

    Args:
        models_yaml: Path of ``config/models.yaml``.
        deployment: The catalog key.
        mode: The mode name.

    Returns:
        A dict with the model id, the six sampler values of the mode as the catalog states them,
        the ``mode`` name and the ``chat_template_kwargs`` that the dialect sends for it. With
        thinking off these are ``{"preserve_thinking": false, "enable_thinking": false}`` and no
        effort key. With thinking on they add ``enable_thinking: true`` and the mode's effort.

    Raises:
        ValueError: The deployment or the mode is absent, the dialect is not ``llamacpp_qwen4``
            (the wire form here is that dialect's), or a thinking-on mode has an effort that the
            template does not accept.
    """
    catalog = yaml.safe_load(models_yaml.read_text())
    model = (catalog.get("models") or {}).get(deployment)
    if not isinstance(model, Mapping):
        raise ValueError(f"deployment {deployment!r} is not in the catalog")
    if model.get("dialect") != "llamacpp_qwen4":
        raise ValueError(f"{deployment!r} does not use the llamacpp_qwen4 dialect")
    spec = (model.get("modes") or {}).get(mode)
    if not isinstance(spec, Mapping):
        raise ValueError(f"{deployment!r} declares no mode {mode!r}")
    kwargs: dict[str, object] = {"preserve_thinking": False}
    if spec.get("enable_thinking") is True:
        if spec.get("reasoning_effort") not in _EFFORTS:
            raise ValueError(f"mode {mode!r} has an effort that the template does not accept")
        kwargs |= {"enable_thinking": True, "reasoning_effort": spec["reasoning_effort"]}
    else:
        kwargs["enable_thinking"] = False
    return {
        "model": model["id"],
        "mode": mode,
        "chat_template_kwargs": kwargs,
        **{key: spec[key] for key in _SAMPLER_KEYS},
    }


def request_body(
    pair: PairInput, *, reversed_order: bool, sampler: Mapping[str, object]
) -> dict[str, object]:
    """Build the request body of one call (non-streamed, grammar-bound reply).

    Args:
        pair: The pair.
        reversed_order: True to show the second record as Entity 1.
        sampler: The result of :func:`load_sampler`.

    Returns:
        The JSON body for ``/v1/chat/completions``.
    """
    return {
        "model": sampler["model"],
        "messages": build_messages(pair, reversed_order=reversed_order),
        "max_tokens": MAX_TOKENS,
        "stream": False,
        **{key: sampler[key] for key in _SAMPLER_KEYS},
        "chat_template_kwargs": dict(cast("Mapping[str, object]", sampler["chat_template_kwargs"])),
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "adjudication", "strict": True, "schema": REPLY_SCHEMA},
        },
    }


def parse_reply(text: str, finish_reason: str | None = "stop") -> Verdict:
    """Read one reply. Anything unreadable, or cut by the token cap, is ``uncertain``.

    Args:
        text: The message content.
        finish_reason: The finish reason of the call. Only ``stop`` is accepted as complete.

    Returns:
        The verdict. ``parsed`` is False for an unreadable reply.
    """
    unreadable = Verdict("uncertain", "none", parsed=False)
    if finish_reason != "stop":
        return unreadable
    try:
        data = json.loads(text)
    except json.JSONDecodeError, TypeError:
        return unreadable
    if not isinstance(data, dict):
        return unreadable
    label, narrower, reason = data.get("label"), data.get("narrower"), data.get("reason")
    if label not in LABELS or narrower not in NARROWER:
        return unreadable
    return Verdict(label, narrower, parsed=True, reason=reason if isinstance(reason, str) else "")


@dataclass(frozen=True)
class Combined:
    """The label of one pair after both orders.

    Attributes:
        label: The one label. ``uncertain`` when the two orders disagree.
        agreed: Whether the two orders gave the same label (and the same narrower record).
        forward: The verdict of the stored order.
        backward: The verdict of the reversed order.
    """

    label: Label
    agreed: bool
    forward: Verdict
    backward: Verdict


def _narrower_record(verdict: Verdict, *, reversed_order: bool) -> Literal["a", "b", "none"]:
    """Name the narrower record by its place in the stored order."""
    if verdict.label != "SUBSUMED_BY" or verdict.narrower == "none":
        return "none"
    first_is_a = not reversed_order
    if verdict.narrower == "first":
        return "a" if first_is_a else "b"
    return "b" if first_is_a else "a"


def combine(forward: Verdict, backward: Verdict) -> Combined:
    """Turn the two orders into one label.

    The rule: both orders must give the same label. A ``SUBSUMED_BY`` label must also name the
    same record as the narrower one in both orders, once the swap is undone. Any other case is a
    disagreement and counts as ``uncertain``. The scorer then treats ``uncertain`` as ``DISTINCT``,
    so a disagreement never merges.

    Args:
        forward: The verdict for the stored order.
        backward: The verdict for the reversed order.

    Returns:
        The combined label.
    """
    same_label = forward.label == backward.label
    if forward.label == "SUBSUMED_BY" and same_label:
        n_forward = _narrower_record(forward, reversed_order=False)
        n_backward = _narrower_record(backward, reversed_order=True)
        agreed = n_forward != "none" and n_forward == n_backward
    else:
        agreed = same_label
    label: Label = forward.label if agreed else "uncertain"
    return Combined(label, agreed, forward, backward)
