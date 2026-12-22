"""FRE-696/FRE-851 — production reranker config lineage.

FRE-695/696 found the local llama.cpp Qwen3-Reranker stalls under sustained candidate load
(and times out at the 50-candidate cap), while the MLX runtime is reliable. The MLX 4B mxfp8
also out-separates the llama.cpp 4B (Youden's J 0.747 vs 0.71) at the same latency class, and
the FRE-696 latency curve (~0.11s/candidate) motivated lowering the rerank input cap 50 -> 25.

FRE-851 then moved the "reranker" role's PRIMARY target to Voyage rerank-2.5 (managed, ~250ms,
quality-equivalent per FRE-695's stored matrix) and retired the MLX 4B mxfp8 to a programmatic
fallback target under the "reranker_fallback" role (memory/reranker.py falls back to it on a
Voyage error/timeout).

FRE-1920: the prod pointers (the "reranker" and "reranker_fallback" deployments, their model ids and
endpoints) are stated in ``catalog_snapshot_golden.json``. This file asserts the cap, so the old 50 cap
fails loudly.
"""

from __future__ import annotations

from personal_agent.config.settings import AppConfig


def test_reranker_input_cap_default_is_25() -> None:
    """FRE-696 lowered the rerank input cap 50 -> 25 to bound per-recall latency (~2.8s).

    Asserted on the field default (not an instantiated Settings) so a live .env does not
    perturb the check.
    """
    assert AppConfig.model_fields["reranker_input_cap"].default == 25
