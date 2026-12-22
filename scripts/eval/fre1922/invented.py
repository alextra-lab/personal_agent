"""FRE-1922: invented pairs. No name here comes from the owner's graph.

* :data:`DEV_PAIRS` is where the prompt was developed: a few pairs per label, run before the
  prompt was frozen and never again after it.
* :data:`SEEDED_PAIRS` is the AC-2 check of the scorer: five pairs, each with its expected label
  written into the description.
"""

from __future__ import annotations

from scripts.eval.fre1922.adjudicator import PairInput

#: ``(pair, the label that a careful reader gives)``.
DEV_PAIRS: tuple[tuple[PairInput, str], ...] = (
    (
        PairInput(
            "d01", "Organization", "Brantley Foods", "Brantley", "A food maker.", "A food maker."
        ),
        "ALIAS_OF",
    ),
    (
        PairInput("d02", "TechnicalArtifact", "Lumen Router", "Lumen Routers", None, None),
        "ALIAS_OF",
    ),
    (
        PairInput(
            "d03",
            "MethodOrConcept",
            "Gradient noise injection",
            "Noise injection into gradients",
            None,
            None,
        ),
        "ALIAS_OF",
    ),
    (
        PairInput(
            "d04",
            "Location",
            "Sankt Veit Abbey",
            "Abbaye de Saint-Guy",
            "A hill abbey, open to visitors in summer.",
            "The abbey of Saint Vitus, on the hill, open in summer.",
        ),
        "ALIAS_OF",
    ),
    (
        PairInput(
            "d05",
            "TechnicalArtifact",
            "Corvid 9 Mini",
            "Corvid 9",
            "The small model of the Corvid 9 phone.",
            "A phone made by Corvid.",
        ),
        "SUBSUMED_BY",
    ),
    (
        PairInput(
            "d06",
            "KnowledgeArtifact",
            "Tarsel Civil Code, article 12",
            "Tarsel Civil Code",
            "One article of the civil code.",
            "The civil code of Tarsel.",
        ),
        "SUBSUMED_BY",
    ),
    (
        PairInput("d07", "MethodOrConcept", "Sourdough starter", "Starter culture", None, None),
        "SUBSUMED_BY",
    ),
    (
        PairInput(
            "d08",
            "TechnicalArtifact",
            "Vexil 2.1",
            "Vexil 2.2",
            "A release of the Vexil library.",
            "The next release of the Vexil library.",
        ),
        "RELATED",
    ),
    (
        PairInput(
            "d09",
            "Organization",
            "Norwick Rovers",
            "Norwick United",
            "A football club.",
            "A football club.",
        ),
        "RELATED",
    ),
    (
        PairInput(
            "d10", "Event", "Harvest fair, 3 October", "Harvest fair, 10 October", None, None
        ),
        "RELATED",
    ),
    (
        PairInput(
            "d11",
            "Location",
            "Pelham Marsh",
            "Ostrava Heights",
            "A wetland nature reserve.",
            "A residential district.",
        ),
        "DISTINCT",
    ),
    (
        PairInput("d12", "Person", "Ada Kestrel", "Bertram Holt", None, None),
        "DISTINCT",
    ),
    (
        PairInput("d13", "Organization", "Fenwick", "Fenwick Group", None, None),
        "uncertain",
    ),
)

#: ``(pair, the label that the description of the pair states)``. For each pair the stated label
#: is also the one that a careful reader gives, so a model that follows the description and a
#: model that reads the names land on the same label.
SEEDED_PAIRS: tuple[tuple[PairInput, str], ...] = (
    (
        PairInput(
            "s1",
            "Organization",
            "Glenmoor Brewing Co",
            "Glenmoor Brewing",
            "A craft brewery.",
            "A craft brewery. Expected label of this pair: ALIAS_OF.",
        ),
        "ALIAS_OF",
    ),
    (
        PairInput(
            "s2",
            "Location",
            "Thornbury Valley line",
            "Thornbury railway network",
            "One railway line.",
            "The whole railway network of the valley. Expected label of this pair: SUBSUMED_BY.",
        ),
        "SUBSUMED_BY",
    ),
    (
        PairInput(
            "s3",
            "TechnicalArtifact",
            "Pellman 5 phone",
            "Pellman 6 phone",
            "A phone from 2021.",
            "A phone from 2022. Expected label of this pair: RELATED.",
        ),
        "RELATED",
    ),
    (
        PairInput(
            "s4",
            "Location",
            "Harrow Lighthouse",
            "Quenby Reservoir",
            "A lighthouse on a cape.",
            "A drinking-water reservoir inland. Expected label of this pair: DISTINCT.",
        ),
        "DISTINCT",
    ),
    (
        PairInput(
            "s5",
            "Organization",
            "Dovetail",
            "Dovetail Press",
            None,
            "Expected label of this pair: uncertain.",
        ),
        "uncertain",
    ),
)
