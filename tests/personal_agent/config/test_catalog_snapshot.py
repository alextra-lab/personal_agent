"""Behaviour-preserving snapshot for the ADR-0121 catalog refactor (FRE-916).

ADR-0121 §7 requires this refactor ship with a snapshot assertion: every role's
fully-resolved model definition is captured *before* the catalog is restructured
and asserted identical *after*. The failure mode being guarded is a role silently
resolving to a different model — the FRE-879 regression class.

A definition-only snapshot is **not sufficient**: model definitions can stay
byte-identical while live behaviour changes, because several consumers key off
the *role name* rather than the resolved definition. This module therefore
captures three dimensions:

1. **Resolution** — ``(profile, role) -> resolved key + full definition``. This
   also covers the effective per-role timeout: ``default_timeout`` is one of
   the captured ``_BEHAVIOUR_FIELDS``, and since ADR-0141 D1 the unified
   client reads it directly off this same resolved definition (no more
   independent ``ModelRole``-keyed re-resolution with a hardcoded fallback —
   a dimension this module used to need on its own, before that
   architectural change removed the divergence risk it existed to catch).
2. **Concurrency** — which semaphore each role registers, and at what limit
   (the process-wide controller registers by catalog key and acquires by
   ``ModelRole`` value; re-keying the catalog can silently disconnect the two).
3. **Pricing** — the ``litellm.model_cost`` entries the config registers, keyed
   by ``provider/id`` rather than by role.

Dimension 5 from the plan (substrate ``model_endpoint:<role>``) is covered by
dimension 1: ``substrate.py`` resolves it as
``load_model_config(...).models[resolve_role_model_key(role)].endpoint``, and
``endpoint`` is part of the captured definition.

**Phase 2 (FRE-916 phase 2) — why this module no longer takes a catalog axis.**
Phase 1 captured two catalogs (``models.yaml`` and ``models.cloud.yaml``) and
proved them byte-identical. Phase 2 deletes the second file, so the catalog axis
collapses to one. Through the deletion itself the golden was deliberately left
byte-identical and projected onto its surviving ``local`` slice, so the deletion
was proven against an unrebaselined golden — one that could not launder a change.

The profile axis (``ExecutionProfile``, ``config/profiles/{local,cloud}.yaml``)
is a *different* thing from the catalog axis and is **retained** — FRE-917 owns
its removal, not this ticket.

**Rebaselined once, deliberately, in phase 2's concurrency step.** Three cells
changed by design, and a diff of the old golden's ``local`` slice against the new
one confirmed nothing else moved (timeouts and pricing byte-identical):

1. ``provider_type`` → ``placement``. The field was deleted (ADR-0121: placement
   is a provider fact, declared once). Every deployment's derived placement was
   verified equal to its former ``provider_type`` except ``embedding``, whose
   ``provider_type: "local"`` was a documented vestige of the retired local 0.6B
   container — it declares provider ``ovh`` (``placement: cloud``), and phase 1
   explicitly deferred the correction to this step.
2. ``runtime.concurrency`` moved from endpoint keys to provider keys, and every
   deployment now registers a semaphore. Cloud deployments previously registered
   none at all — the controller skipped anything it inferred as "cloud" — so
   their declared limits were dead config. Cloud ceilings are set high (50) to be
   a safety valve rather than a throttle, and remain strictly more constrained
   than the unbounded pass-through they replace.
3. ``embedding.max_concurrency`` 1 → 50. Owner-directed. The 1 was inherited from
   the local 0.6B llama.cpp container this deployment replaced (commit 48ae7529,
   ``localhost:8503``), where single-request-at-a-time was literally true; against
   the OVH managed API it was drift, and the provider ceiling governs.

**Rebaselined a second time, deliberately, for ADR-0121 T5 (FRE-920).** T5
deletes ``config/profile.py`` and ``config/profiles/{local,cloud}.yaml``
outright (Path is removed), so the profile axis this module used to capture
(``None`` / ``"local"`` / ``"cloud"``) no longer exists — there is exactly one
resolution per role now, via its Layer-3 binding. Four deltas, all explicit and
reviewed, none a side effect:

1. **Profile axis retired.** ``_PROFILES`` and the ``resolve_model_key`` /
   ``load_profile`` / ``set_current_profile`` imports are gone; every row below
   is what the removed ``none|*`` cells used to capture — binding-only
   resolution, now the *only* resolution.
2. **``sub_agent`` and ``artifact_builder`` binding default: ``qwen3.6-35b-instruct``
   → ``claude_sonnet``.** Owner-directed (2026-07-20, at the master gate on
   FRE-920's PR): with one binding replacing two profile-specific values,
   neither ``local`` nor ``cloud`` profile's prior value carries forward as-is
   — the owner picked ``claude_sonnet`` directly. ``config/model_roles.yaml``'s
   ``bindings:`` changed accordingly; the stale, unresolved ``sub_agent`` entry
   in the top ``roles:`` matrix (a drift trap master caught) was removed.
3. **``artifact_builder`` no longer raises.** The old ``none|artifact_builder``
   cell recorded a raise (no profile bound, no binding fallback existed yet).
   It now always resolves via its Layer-3 binding — the fail-loud path
   documented in the (deleted) ``config.profile.resolve_model_key`` no longer
   applies to any resolution path.
4. **New role: ``vision``**, pinned to ``claude_sonnet`` — ADR-0121 §5's pinned
   attachment-routing role, resolved directly by
   ``orchestrator/executor.py``'s ``_resolve_vision_routing_key`` /
   ``_resolve_document_routing_key`` for any turn carrying a raster image or a
   Tier-2 PDF. Did not exist as a Layer-3 role before T5.

**Rebaselined a third time, deliberately, for the model-catalog provider-ceiling
correction (fix/model-catalog-provider-ceilings).** One explicit, reviewed delta:

1. **``claude_sonnet.max_tokens`` 32768 → 128000 and ``claude_haiku.max_tokens``
   4096 → 64000.** The catalog declared *policy* values well below the providers'
   real ceilings (Sonnet 5: 128K, Haiku 4.5: 64K). Inert until ADR-0122 T6
   (FRE-931) began clamping the artifact-draft budget to
   ``min(deployment.max_tokens, settings.artifact_draft_max_tokens)`` and feeding
   the same number into the turn-start planning note — so a Haiku pick produced a
   4096-token artifact, ~8× under the operator ceiling (32768) already in force.
   The catalog now states provider truth; ``settings.artifact_draft_max_tokens``
   remains the single policy lever. **No resolved model KEY changed** — every
   binding still resolves to the same deployment; only the resolved definition's
   ``max_tokens`` field moved, on the five bindings pointing at these two
   deployments (``artifact_builder``, ``captains_log``, ``insights``,
   ``sub_agent``, ``vision``). Effective artifact budgets are unchanged for
   Sonnet (32768) and rise from 4096 to 32768 for Haiku — neither exceeds the
   operator ceiling already running in production. Owner-approved 2026-07-21.

**Rebaselined a fourth time, deliberately, for ADR-0138 D3(d) (FRE-1286).** One
explicit delta, and it is an addition rather than a change:

1. **New role: ``entailment``**, pinned to ``claude_sonnet`` — D3(d)'s entailment
   judge, added to ``config/model_roles.yaml``'s ``roles:`` and ``bindings:``.
   The snapshot's ``timeouts`` map is built per ``ModelRole`` member, so a new
   member necessarily adds a row: ``entailment: 180``, inherited from
   ``claude_sonnet.default_timeout`` like every other role bound there. **No
   existing row moved** — resolution, concurrency and pricing are byte-identical,
   and the diff is the single added key.

   Worth knowing when reading that 180: it is the *fallback* this role would use
   if nobody passed a timeout. Nobody does — every judge call site passes
   ``timeout_s`` explicitly from
   ``settings.grounding_entailment_latency_budget_ms`` (4s), because an untimed
   call on the turn path is an unbounded one. The 180 is what the catalog
   declares, not what the judge waits.

**Rebaselined a fifth time, deliberately, for ADR-0145 D1 (FRE-1445) — the local
catalog pairs collapse.** Three explicit deltas:

1. **``sub_agent`` now resolves onto ``qwen3.8-flash-next`` — the same deployment
   ``primary`` resolves to — instead of the separate ``qwen3.8-flash-next-instruct``
   entry, which is deleted.** The binding's own budget (``max_tokens: 2048``,
   ``default_timeout: 90``) and its ``mode: worker`` override still reach the
   resolved definition unchanged; only the deployment identity collapses. The
   two deleted local ``-instruct`` entries drop out of ``_capture_concurrency``'s
   semaphore map entirely — there is no longer a second catalog key to register one for.
2. **``qwen3.6-35b-thinking`` and ``qwen3.8-flash-next``'s own ``max_concurrency``:
   1 -> 3**, the box's real slot count, carried from each deployment's deleted
   ``-instruct`` twin (ticket's own instruction) — both now show ``limit: 3`` in
   ``_capture_concurrency``.
3. **Both entries gain a ``worker`` mode** in their ``modes:`` map, carrying the
   exact sampler/thinking preset their deleted twin declared, so ``sub_agent``'s
   `mode: worker` binding has somewhere to resolve rather than silently stranding
   onto the `default` (thinking) mode. ``sub_agent``'s resolved ``quantization``
   also corrects from the deleted twin's stale ``"4bit"`` to ``qwen3.8-flash-next``'s
   own ``"UD-IQ4_XS"`` — a drift fix that falls out of the collapse, not a
   separate decision.
4. **``claude_sonnet`` and ``gpt-5.4-mini`` also gain a ``worker`` mode** —
   master flagged, from a live turn (2026-09-07 05:12, OVH primary, 8 sub-agent
   calls), that `inherit` routes sub_agent onto ANY selected primary, not only
   the two local ones, so every selectable primary needs one or a cloud
   selection silently bills sub-agent calls at that primary's `default_mode`.
   Pulls forward ADR-0145 D6's already-measured values (`effort: low` for
   Sonnet, `reasoning_effort: none` for GPT-5.4-mini and, off-snapshot since
   neither is bound to a captured role, the same for `qwen3.8-27b-ovh` and an
   empty `worker` for `claude_haiku`, whose `default` is already the cheap
   setting) rather than a new decision. Every ``claude_sonnet``-bound cell this
   module captures (``artifact_builder``, ``captains_log``, ``insights``,
   ``vision``) and every ``gpt-5.4-mini``-bound cell (``entity_extraction``,
   ``compressor``) gains the same additive ``worker`` entry in its captured
   ``modes`` dict — no existing mode body or resolved key changed.
   ``session_summary`` also binds ``claude_sonnet`` (``config/model_roles.yaml``)
   but is not among this module's ``_MATRIX_ROLES``/``_BINDING_ROLES``, so it
   has no captured cell here to change.

**Rebaselined a sixth time, deliberately, for FRE-1496 (owner decision 2026-09-12).**
One explicit delta, hand-edited rather than regenerated:

1. **``sub_agent``'s ``max_tokens`` 2048 -> 8192 and ``default_timeout`` 90 -> 600.**
   The FRE-1487 study ran both as temporary overrides in ``config/model_roles.yaml``;
   FRE-1496 commits them as the permanent baseline (``worker_report_v1`` bounds the
   output; 90s was cutting calls that legitimately run 25-65s). **No resolved
   deployment or key changed** — ``sub_agent`` still resolves onto
   ``qwen3.8-flash-next``; only these two fields on that one cell moved.

**Rebaselined a seventh time, deliberately, for FRE-1517 (owner decision 2026-09-14).**
One explicit delta, hand-edited rather than regenerated:

1. **Two model semaphores added:** ``qwen3.8-27b-mtplx`` and
   ``qwen3.8-flash-next-mtplx``, each ``limit`` 1 (the owner's one-MTPLX-slot
   decision). They are study deployments that a session selects through ``/chat``'s
   ``model`` parameter. **No role binding, resolved definition or price changed.**

**Rebaselined an eighth time, deliberately, for FRE-1541 (ADR-0154 D4).**
One explicit delta, hand-edited rather than regenerated:

1. **A ``planner`` mode on ``qwen3.8-flash-next``,** the deployment ``primary`` and
   ``sub_agent`` resolve onto, so both cells gain the same additive ``modes`` entry:
   the ``default`` mode's sampling with ``enable_thinking`` false. It is admitted
   because the committed probe passed on it (the result is on FRE-1541). **No role
   binding, resolved key, existing mode body, timeout or price changed.**

**Rebaselined a ninth time, deliberately, for FRE-1517 stage 2 (owner decision 2026-10-09).**
One explicit delta, hand-edited rather than regenerated:

1. **One model semaphore added:** ``gemma-4-26b-a4b``, ``limit`` 3 (slm_server's slot
   count). It is a study deployment that a session selects through ``/chat``'s ``model``
   parameter, served alone by swap window. **No role binding, resolved definition or
   price changed.**

**Rebaselined a tenth time, deliberately, for FRE-1562 (ADR-0141 D5).**
One explicit delta, hand-edited rather than regenerated:

1. **``primary``'s ``max_tokens`` null -> 12288.** Every local ``kind: llm`` entry now
   declares the same runaway bound, measured at 1.42x the largest completed local primary
   call of 30 days (8,654 tokens). ``primary`` resolves onto ``qwen3.8-flash-next``, so only
   that cell moved. ``sub_agent`` keeps its binding's 8192. **No role binding, resolved key,
   timeout, concurrency or price changed, and no cloud cell changed.**

**Rebaselined an eleventh time, deliberately, for FRE-1624 (FRE-1621 ticket A).**
One explicit delta, hand-edited rather than regenerated:

1. **``claude_sonnet`` price $3 / $15 -> $2 / $10 per MTok** (``input_cost_per_token``
   3e-06 -> 2e-06, ``output_cost_per_token`` 1.5e-05 -> 1e-05). The official price is
   $2 / $10; the increase planned for 2026-09-01 did not take effect. The change shows in
   five places: ``pricing`` and the resolved definitions of ``artifact_builder``,
   ``captains_log``, ``insights`` and ``vision``. **No role binding, resolved key,
   timeout or concurrency changed.**

**Rebaselined a twelfth time, deliberately, for FRE-1622 (ADR-0157 D5).**
One explicit delta, hand-edited rather than regenerated:

1. **A ``fast`` mode on every deployment the Seshat effort Fast level can request.** The
   six cells whose definition resolves onto ``qwen3.8-flash-next`` (``primary``,
   ``sub_agent``) or ``claude_sonnet`` (``artifact_builder``, ``captains_log``,
   ``insights``, ``vision``) gain the same additive ``modes`` entry: thinking off with a
   copy of the ``worker`` sampling on Flash-Next, ``effort: low`` on Sonnet. **No role
   binding, resolved key, ``default_mode``, existing mode body, timeout, concurrency or
   price changed.**

**Rebaselined a thirteenth time, deliberately, for FRE-1625 (FRE-1621 ticket B).**
Regenerated, then the three ``slm.*`` endpoint cells that the regenerator copied from
the local ``.env`` were reverted to ``http://localhost:9099/v1``. Two explicit deltas,
both additions of the three new catalog entries ``gpt-6-luna``, ``gpt-6.1-sol`` and
``claude_haiku_5_5``:

1. **``concurrency.models`` gains three cells:** limits 10, 10 and 20, all idle.
2. **``pricing`` gains three entries:** ``openai/gpt-6-luna`` and
   ``anthropic/claude-haiku-5-5`` at 1e-07 / 5e-07, ``openai/gpt-6.1-sol`` at
   2e-06 / 1e-05.

**No role binding, resolved key, resolved definition, timeout, existing concurrency
cell or existing price changed** — the entries are pickable, not bound (AC-3). The
``fast`` modes (ADR-0157 D5) that the same change adds to the three entries are not in
this golden, which resolves bound roles only; ``test_fre1625_new_cloud_entries.py``
asserts them. This rebaseline follows the twelfth (FRE-1622), whose hand-edited cell order
is kept: the golden was not re-sorted by the regenerator.

**Rebaselined a fourteenth time, deliberately, for FRE-1631.** Hand-edited, not regenerated:
the regenerator re-sorts the cell order that FRE-1622 and FRE-1625 kept, and copies the
local ``.env`` endpoints. Two explicit deltas, both additions of the catalog entry
``claude_sonnet_5_5`` (Sonnet 5.5, pickable, bound to no role):

1. **``concurrency.models`` gains one cell:** limit 10, idle.
2. **``pricing`` gains one entry:** ``anthropic/claude-sonnet-5-5`` at 2e-06 / 1e-05.

**No role binding, resolved key, resolved definition, timeout, existing concurrency cell
or existing price changed** (AC-3). Its modes are not in this golden, which resolves bound
roles only; ``test_fre1631_sonnet_5_5_entry.py`` asserts them.

**Rebaselined a fifteenth time, deliberately, for FRE-1646.** Hand-edited, not regenerated, for
the same reasons as the fourteenth. One explicit delta: **the ``binding|captains_log`` cell
moves from ``claude_sonnet`` to ``gpt-6.1-sol``** (key, id, provider, context length, timeout,
concurrency, price, dialect and modes of the resolved definition). The owner chose the binding on
the FRE-1640 study, F4: Sol was not worse than Sonnet on 20 of 20 blind pairs (bar 16). **No other
role binding, resolved key, existing concurrency cell or price changed.**
``test_fre1646_captains_log_binding.py`` asserts the binding.

**Rebaselined a sixteenth time, deliberately, for FRE-1680.** Hand-edited, not regenerated, for the
same reasons as the fourteenth. Five cells are added and none changes: the ``scaleway`` provider
concurrency cell (50), the model concurrency cells for ``glm-5.3-scaleway`` and
``deepseek-v4.1-flash-scaleway`` (10 each), and the pricing cells for ``scaleway/glm-5.3`` and
``scaleway/deepseek-v4.1-flash``. **No resolution cell moved: no role binds either model.**
``test_fre1680_scaleway.py`` asserts that and the prices.

**Rebaselined a seventeenth time, deliberately, for FRE-1691.** Hand-edited, not regenerated, for the
same reasons as the fourteenth. One explicit delta: **the ``definition`` of the
``binding|artifact_builder`` cell moves from ``claude_sonnet`` to ``gpt-6.1-sol``** (id, provider,
context length, dialect, modes, vision and PDF support; timeout, concurrency and price are equal on
both). The cell's ``key`` stays ``artifact_builder`` because that cell is keyed by role. The owner
chose the swap after the FRE-1668 pilot: Sol built all 3 rich pages, Sonnet 5 and Sonnet 5.5 built 1
of 3 each. **No other role binding, concurrency cell or price changed.**
``test_fre1691_artifact_builder_sol.py`` asserts the binding.

**Rebaselined an eighteenth time, deliberately, for FRE-1745.** Hand-edited, not regenerated, for the
same reasons as the fourteenth. One explicit delta: **the ``id`` of the ``binding|reranker`` cell
moves from ``rerank-2.5`` to ``rerank-3``.** Provider, endpoint, context length, timeout,
concurrency and price are equal on both (Voyage lists the same endpoint, context and price per
token). **No other role binding, concurrency cell or price changed.**
``test_fre696_prod_reranker.py`` asserts the binding.

**Rebaselined a nineteenth time, deliberately, for FRE-1804.** Hand-edited, not regenerated, for the
same reasons as the fourteenth. One explicit delta: **the model concurrency cell for
``qwen4-35b-a3b`` is added (limit 3).** **No resolution cell moved: no role binds the new entry.**
``test_qwen4_thinking_controls.py`` asserts that the binding is unchanged.

**Rebaselined a twentieth time, deliberately, for the FRE-1804 swap (owner decision, 2026-12-05).**
Hand-edited, not regenerated, for the same reasons as the fourteenth. Two explicit deltas: **the
``binding|primary`` and ``binding|sub_agent`` cells move from ``qwen3.8-flash-next`` to
``qwen4-35b-a3b``** (``sub_agent`` binds ``inherit`` with mode ``worker``). Endpoint, context
length and timeout are equal. **No other cell changed.** ``test_qwen4_thinking_controls.py``
asserts the binding.

**Rebaselined a twenty-first time, deliberately, for FRE-1818 (owner decision, 2026-12-05).**
Hand-edited, not regenerated, for the same reasons as the fourteenth. One explicit delta: **four
model concurrency cells are removed, the ones of the deleted catalog entries** ``qwen3.6-35b-thinking``
(limit 3), ``qwen3.8-27b-mtplx`` (1), ``qwen3.8-flash-next-mtplx`` (1) and ``gemma-4-26b-a4b`` (3).
**No resolution cell, role binding, existing concurrency cell or price changed:** no role bound the
four entries, and they had no pricing cell.

**Rebaselined a twenty-second time, deliberately, for FRE-1819 (owner decision, 2026-12-05).**
Hand-edited. One explicit delta: the pricing cell key ``scaleway/deepseek-v4.1-flash`` becomes
``scaleway/deepseek-v4.1-flash-1017``, because Scaleway renamed the model and the catalog id
follows. The prices, the catalog key and every other cell are unchanged.

**Rebaselined a twenty-third time, deliberately, for FRE-1911 (owner decision, 2026-12-20).**
Hand-edited, not regenerated, for the same reasons as the fourteenth. One explicit delta: **the
``binding|captains_log`` cell moves from ``gpt-6.1-sol`` to ``qwen4-35b-a3b``** in its ``default``
mode (thinking on, effort high). The owner chose it on the FRE-1902 like-for-like arm. **No other
role binding, concurrency cell or price changed.**
``test_fre1911_reflection_qwen4_binding.py`` asserts the binding.

**Rebaselined a twenty-fourth time, deliberately, for FRE-1920 (owner decision, 2026-12-21).**
Extended, not regenerated: no existing cell moved. This file is now the one place that states which
deployment each role uses, so it had to hold every part of a binding. Two additions. (1) A new
``bindings`` dimension holds the raw binding of every role in ``config/model_roles.yaml``: its
deployment key, ``mode``, ``open`` flag, ``priority`` and budget overrides. Before, a change of
``mode`` or ``open`` passed this test, because the resolution cells hold the deployment's own
definition and not the binding. (2) The resolution cells now cover every bound role, so
``session_summary``, ``span_extraction`` and ``entailment`` gained cells. **No existing cell, concurrency
cell or price changed.** The other test files read a role's deployment through
``resolve_role_model_key`` and name no model. Older notes above that say another test file
"asserts the binding" (``test_qwen4_thinking_controls.py``,
``test_fre1911_reflection_qwen4_binding.py``) describe the time before FRE-1920: those files no longer
assert it.

**Rebaselined a twenty-fifth time, deliberately, for FRE-1970 (owner decision, 2026-12-23).**
Hand-edited, not regenerated, for the same reasons as the fourteenth. One explicit delta: **the
``qwen3.8-flash-next`` concurrency cell (limit 3) is removed**, the one of the deleted catalog entry.
**No resolution cell, role binding, other concurrency cell or price changed:** no role bound the
entry, and it had no pricing cell.

**Rebaselined a twenty-sixth time, deliberately, for FRE-1927 (owner decision, 2026-12-24).**
Hand-edited, not regenerated, for the same reasons as the fourteenth. One explicit delta: **three
pricing cells move**, the ones of the entries whose provider bills in EUR. The catalog now holds their
EUR price and converts it at load with the one rate of ``config/fx/eur_usd.yaml`` (ECB monthly average
of 2026-11, 1.10635; before, EUR x 1.18 for the two Scaleway entries and the rounded USD price of the
OVH record). ``scaleway/glm-5.3`` 2.124e-06 / 6.49e-06 -> 1.99143e-06 / 6.084925e-06;
``scaleway/deepseek-v4.1-flash-1017`` 7.08e-07 / 2.124e-06 -> 6.6381e-07 / 1.99143e-06;
``ovhcloud/Qwen3.8-27B`` 4.7e-07 / 3.19e-06 -> 4.4254e-07 / 2.987145e-06. **No role binding, resolved
definition, concurrency cell or other price changed:** no role binds the three entries.

**Rebaselined a twenty-seventh time, deliberately, for FRE-1989 (owner decision, 2026-12-24).**
Hand-edited. One explicit delta: the pricing cell key ``scaleway/deepseek-v4.1-flash-1017`` becomes
``scaleway/deepseek-v4.1-flash-1214``, because Scaleway replaced the version and the catalog id
follows. **The prices, the catalog key and every other cell are unchanged.**

**Rebaselined a twenty-eighth time, deliberately, for FRE-2044 (owner decision, 2027-01-02).**
Hand-edited. Six cells are added and none changes, for the three picker-only entries
``claude_sonnet_5_6``, ``claude_opus_5_6`` and ``gpt-6.2-sol``: three ``concurrency.models`` cells
(limit 10, idle) and three ``pricing`` cells (``anthropic/claude-sonnet-5-6`` 2e-06 / 1e-05,
``anthropic/claude-opus-5-6`` 4e-06 / 2e-05 and ``openai/gpt-6.2-sol`` 2e-06 / 1e-05, each with its
``cache_read_input_token_cost``). **No ``bindings`` cell and no ``resolution`` cell changed:** no role
binds a new entry. The GLM-5.3 effort levels (``medium`` out, ``max`` in) are in no cell of this golden.

**Rebaselined a twenty-ninth time, deliberately, for FRE-2049 (owner decision, 2027-01-02).**
Hand-edited. Seven cells are removed and none changes, for the three entries that left the
catalog, ``qwen3.8-27b-ovh``, ``claude_sonnet_5_5`` and ``claude_haiku``: three
``concurrency.models`` cells, one ``concurrency.providers`` cell (``ovhcloud``, used by no other
entry; ``ovh`` stays for the embedding) and three ``pricing`` cells
(``ovhcloud/Qwen3.8-27B``, ``anthropic/claude-sonnet-5-5`` and
``anthropic/claude-haiku-4-5-20251001``). **No ``bindings`` cell and no ``resolution`` cell
changed:** no role bound any of the three. That is the catalog-snapshot evidence of criterion 1
(``test_fre2049_removed_models.py`` pins the absence directly).

Regenerate deliberately — never to make a red test green:

    python -m tests.personal_agent.config.test_catalog_snapshot --write
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from personal_agent.config.model_loader import (
    _load_model_config_at_path,
    _load_role_matrix,
    load_model_config,
    resolve_role_model_key,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_GOLDEN = Path(__file__).with_name("catalog_snapshot_golden.json")

#: The single deployment catalog. ``config/models.cloud.yaml`` was deleted in
#: FRE-916 phase 2 after being proven comment-only-different from this file.
_CATALOG: Path = _REPO_ROOT / "config" / "models.yaml"

#: Roles resolved purely through their Layer-3 binding (ADR-0121) — since T5
#: (FRE-920) removed the ExecutionProfile redirect, this is every remaining
#: resolution path callers enter via ``get_llm_client``/``get_llm_client_for_key``
#: with no profile involved. Highest-risk rows in the snapshot.
_BINDING_ROLES: tuple[str, ...] = ("primary", "sub_agent", "artifact_builder", "vision")


def _clear_caches() -> None:
    """Drop the loader's lru_caches so the catalog is read fresh."""
    _load_model_config_at_path.cache_clear()
    _load_role_matrix.cache_clear()


#: The definition fields that determine *behaviour* — what model is called, at
#: what endpoint, with what decoding, limits, capacity, and cost.
#:
#: Pinned explicitly rather than dumping the whole model, so that adding
#: descriptive catalog metadata (``kind``, ``summary``, ``status``,
#: ``dimensions`` — ADR-0121 §2) does not read as behaviour drift. Anything that
#: changes which model runs, or how it is called, belongs in this list; anything
#: that only describes the model for a picker does not.
_BEHAVIOUR_FIELDS: tuple[str, ...] = (
    "id",
    "provider",
    # Placement decides local vs cloud parameter shape within LiteLLMClient
    # (factory.py). Its predecessor `provider_type` was added to this list
    # after a code review found that omitting it let a local<->cloud flip pass
    # green — local inference silently billed through LiteLLM, or cloud
    # inference posted at the SLM tunnel. FRE-916 phase 2 deleted the field in
    # favour of the provider's declared placement; the guard follows it there
    # rather than lapsing. Injected by _definition_of, not a ModelDefinition
    # field.
    "placement",
    "endpoint",
    "context_length",
    "max_tokens",
    "max_concurrency",
    "min_concurrency",
    "default_timeout",
    # ADR-0145 D3a: the nine top-level sampler/thinking fields above this
    # comment (temperature, top_p, top_k, min_p, presence_penalty,
    # repetition_penalty, reasoning_effort, disable_thinking,
    # thinking_budget_tokens) left ModelDefinition and moved into modes: — the
    # only declarative home for them now, in the model's own dialect
    # vocabulary. `dialect` and `modes` replace them here so this golden still
    # catches a role silently resolving to different sampler/thinking
    # behaviour.
    "dialect",
    "modes",
    "quantization",
    "supports_function_calling",
    "supports_vision",
    "supports_pdf_document",
    "tool_calling_strategy",
    "parallel_tool_calls",
    "input_cost_per_token",
    "output_cost_per_token",
    "input_cost_per_token_eur",
)


def _definition_of(role: str, *, model_key: str | None = None) -> dict[str, Any] | None:
    """Return the behaviour-determining fields for a role's EFFECTIVE definition."""
    from personal_agent.config.model_loader import resolve_role_target

    config = load_model_config(_CATALOG)
    key, definition = resolve_role_target(role, model_key=model_key, config=config)
    if definition is None:
        return None
    dumped = definition.model_dump(mode="json")
    # Placement is a PROVIDER fact, not a field on the deployment, so it is
    # derived here and guarded alongside the deployment's own values.
    dumped["placement"] = config.placement_of(key).value
    return {field: dumped.get(field) for field in _BEHAVIOUR_FIELDS}


def _all_bound_roles() -> tuple[str, ...]:
    """Every role in ``config/model_roles.yaml``'s ``bindings:`` table, sorted."""
    return tuple(sorted(load_model_config(_CATALOG).roles))


def _capture_bindings() -> dict[str, Any]:
    """Capture the raw ``bindings:`` table: deployment, mode, open flag, priority, budget."""
    out: dict[str, Any] = {}
    for role, binding in load_model_config(_CATALOG).roles.items():
        cell = binding.model_dump(mode="json")
        cell["priority"] = binding.priority.name
        out[role] = cell
    return out


def _capture_resolution() -> dict[str, Any]:
    """Capture ``role -> resolved key + definition`` (no profile axis since T5)."""
    out: dict[str, Any] = {}

    for role in _BINDING_ROLES:
        cell = f"binding|{role}"
        try:
            out[cell] = {
                "key": role,
                "definition": _definition_of(role),
            }
        except Exception as exc:  # noqa: BLE001 — a raise IS the behaviour
            out[cell] = {"raises": type(exc).__name__}

    # Every other bound role goes through the matrix resolver. Iterating the table, not a
    # hand-kept tuple, means a role added to model_roles.yaml cannot be left out (FRE-1920).
    for role in _all_bound_roles():
        if role in _BINDING_ROLES:
            continue
        cell = f"binding|{role}"
        try:
            key = resolve_role_model_key(role, config_path=_CATALOG, root=_REPO_ROOT)
            out[cell] = {
                "key": key,
                "definition": _definition_of(role, model_key=key),
            }
        except Exception as exc:  # noqa: BLE001 — a raise IS the behaviour
            out[cell] = {"raises": type(exc).__name__}
    return out


def _capture_concurrency() -> dict[str, Any]:
    """Capture semaphore registration from the process-wide controller (ADR-0141 D3).

    The per-role effective timeout used to be a separate dimension here,
    captured off a throwaway client's own ``_role_timeouts`` re-resolution.
    Since ADR-0141 D1, the unified client reads ``default_timeout`` directly
    off the same resolved ``ModelDefinition`` dimension 1 (Resolution)
    already captures — the independent re-resolution path that could
    silently diverge is gone, so a separate timeout dimension is redundant.
    """
    from personal_agent.llm_client.concurrency import (
        get_inference_concurrency_controller,
        set_inference_concurrency_controller,
    )

    _clear_caches()
    set_inference_concurrency_controller(None)  # force a rebuild from the catalog
    try:
        return {"concurrency": get_inference_concurrency_controller().get_status()}
    finally:
        # Leave no real, catalog-populated singleton behind for a later test
        # in the same session to read (the process-wide controller has no
        # per-test reset of its own outside this module).
        set_inference_concurrency_controller(None)


def _capture_pricing() -> dict[str, Any]:
    """Capture the litellm.model_cost entries the catalog registers."""
    from personal_agent.llm_client.pricing import register_model_pricing

    _clear_caches()
    captured: dict[str, Any] = {}

    def _capture(entries: dict[str, Any]) -> None:
        captured.update(entries)

    with patch("litellm.register_model", side_effect=_capture):
        register_model_pricing(load_model_config(_CATALOG))
    return captured


def build_snapshot() -> dict[str, Any]:
    """Build the full three-dimension behaviour snapshot for the single catalog."""
    _clear_caches()
    snapshot = {
        "bindings": _capture_bindings(),
        "resolution": _capture_resolution(),
        "concurrency": _capture_concurrency(),
        "pricing": _capture_pricing(),
    }
    _clear_caches()
    return snapshot


def test_catalog_behaviour_matches_golden() -> None:
    """Every role resolves, throttles, times out, and prices as it did on main."""
    assert _GOLDEN.exists(), (
        f"Golden snapshot missing at {_GOLDEN}. Generate it on an unmodified "
        "tree with: python -m tests.personal_agent.config.test_catalog_snapshot --write"
    )
    # CAUTION on --write (FRE-1281): run outside pytest it reads the deployment's own
    # `.env`, so on a box where AGENT_SLM_BASE_URL differs from the committed value it
    # bakes local endpoints into the golden — an unmodified *tree* is not enough, the
    # *environment* has to match too. Check `git diff` on the golden and keep only the
    # delta you meant to make; hand-editing one line is often the safer move.
    expected = json.loads(_GOLDEN.read_text())
    actual = build_snapshot()

    # Compare the resolved DEFINITION, not the catalog key. Renaming a
    # deployment alias while it resolves to an identical definition changes
    # nothing about the call that gets made — and ADR-0121 re-keys the whole
    # catalog from role names to model aliases, so asserting on the key would
    # report the intended rename as behaviour drift and drown the real signal.
    def _definition(cell: str, side: dict[str, Any]) -> Any:
        entry = side.get(cell)
        return entry if entry is None or "raises" in entry else entry.get("definition")

    drift = sorted(
        cell
        for cell in set(expected["resolution"]) | set(actual["resolution"])
        if _definition(cell, expected["resolution"]) != _definition(cell, actual["resolution"])
    )
    assert not drift, (
        "Model resolution changed for: "
        + ", ".join(drift)
        + ". Every difference must be an explicitly declared, reviewed delta "
        "(ADR-0121 §7) — never a silent side effect of the refactor."
    )
    assert actual["bindings"] == expected["bindings"], (
        "A role binding changed (deployment, mode, open flag, priority or budget). This golden "
        "is the one place that states which model each role uses (FRE-1920): the change must be "
        "an explicit, reviewed delta."
    )
    assert actual["concurrency"] == expected["concurrency"], (
        "Concurrency registration changed. A role whose catalog key no longer "
        "matches its ModelRole value loses its semaphore."
    )
    assert actual["pricing"] == expected["pricing"], "Registered model pricing changed."


if __name__ == "__main__":
    _GOLDEN.write_text(json.dumps(build_snapshot(), indent=2, sort_keys=True) + "\n")
