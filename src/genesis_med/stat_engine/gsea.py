"""gsea.v1: moderated-t weighted KS with an arm-independent gene-label null."""

import math
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Final, Literal

import numpy as np
from numpy.typing import NDArray
from pydantic import Field

from genesis_med.schemas import DomainModel, ResearchPlan

from .bh import bh_adjust
from .protocol import DEResult, StatisticalInputError

GMT_PATH: Final = Path(__file__).resolve().parents[3] / "configs/genesets/hallmark_core.gmt"
GMT_SHA256: Final = "5efd1531f8fffaa65d1fd18b7d0670dac36a73ad2cbc5e8dfbb323f1c30dce16"
GENE_SET_VERSION: Final = f"sha256:{GMT_SHA256}"
PERMUTATIONS: Final = 1000


class GSEAConfig(DomainModel):
    plan: ResearchPlan
    task_id: Annotated[str, Field(min_length=1, pattern=r"\S")]
    gmt_path: Path = GMT_PATH
    gmt_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] = GMT_SHA256


class PathwayEnrichment(DomainModel):
    pathway_id: str
    description: str
    matched_genes: tuple[str, ...]
    missing_genes: tuple[str, ...]
    es: float
    nes: float
    null_mean_abs_es: float
    p_value: float
    q_value: float
    leading_edge: tuple[str, ...]


class SkippedPathway(DomainModel):
    pathway_id: str
    description: str
    matched_genes: tuple[str, ...]
    missing_genes: tuple[str, ...]
    reason: Literal["empty-set", "no-overlap", "no-misses", "zero-hit-weight",
                    "zero-null-hit-weight"]


class GSEAReport(DomainModel):
    method_version: Literal["gsea.v1"] = "gsea.v1"
    plan_sha256: str
    task_id: str
    gmt_sha256: str
    seed: int
    permutations: Literal[1000] = PERMUTATIONS
    ranked_gene_ids: tuple[str, ...]
    gene_set_count: int
    family_size: int
    pathways: tuple[PathwayEnrichment, ...]
    skipped: tuple[SkippedPathway, ...]


def _read_gmt(config: GSEAConfig) -> dict[str, tuple[str, frozenset[str]]]:
    """Verify the exact bytes before parsing tab-separated, inert identifiers."""
    try:
        content = config.gmt_path.read_bytes()
    except OSError as error:
        raise StatisticalInputError("gmt-read-error", str(config.gmt_path)) from error
    if sha256(content).hexdigest() != config.gmt_sha256:
        raise StatisticalInputError("gmt-digest-mismatch", str(config.gmt_path))
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise StatisticalInputError("malformed-gmt", "expected UTF-8") from error
    sets = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) < 2 or not fields[0].strip() or any(not g.strip() for g in fields[2:]):
            raise StatisticalInputError("malformed-gmt", f"line {number}")
        pathway_id, description, *genes = fields
        if pathway_id in sets:
            raise StatisticalInputError("duplicate-pathway-id", pathway_id)
        if len(set(genes)) != len(genes):
            raise StatisticalInputError("duplicate-gmt-gene", pathway_id)
        sets[pathway_id] = (description, frozenset(genes))
    return sets


def _walk(weights: NDArray[np.float64], hits: NDArray[np.bool_]) -> tuple[float, int] | None:
    """Return signed extremum and rank index, or undefined p=1 hit normalization."""
    hit_weights = weights * hits
    scale = float(np.max(hit_weights))
    if scale == 0.:
        return None
    hit_mass = np.cumsum(hit_weights / scale)
    miss_mass = np.cumsum(~hits)
    running = hit_mass / hit_mass[-1] - miss_mass / miss_mass[-1]
    upper, lower = int(np.argmax(running)), int(np.argmin(running))
    index = lower if -running[lower] > running[upper] else upper
    return float(running[index]), index


def run_gsea(result: DEResult, config: GSEAConfig) -> GSEAReport:
    """Rank all finite DE genes by (-t, ID); test each estimable GMT set.

    Seed = unsigned big-endian integer of all SHA256 bytes of UTF-8
    (plan_sha256 + task_id + "gsea"), with no separators or truncation.
    Each pathway uses the same PCG64 rank-label permutation schedule (1000 draws).
    NES divides ES by mean absolute null ES; two-sided p includes ties and a
    plus-one correction: (1 + count(|null ES| >= |ES|)) / 1001.
    """
    config = GSEAConfig.model_validate(config)
    result = DEResult.model_validate(result)
    if result.plan_sha256 != config.plan.plan_sha256:
        raise StatisticalInputError("gsea-plan-mismatch")
    if config.plan.gene_set_version != f"sha256:{config.gmt_sha256}":
        raise StatisticalInputError("gsea-gene-set-version-mismatch")
    genes = tuple(sorted(result.genes, key=lambda row: (-row.moderated_t, row.gene_id)))
    ranked = tuple(row.gene_id for row in genes)
    if len(set(ranked)) != len(ranked):
        raise StatisticalInputError("duplicate-gene-id")
    if any(not gene.strip() for gene in ranked):
        raise StatisticalInputError("gene-ids-required")
    sets = _read_gmt(config)
    seed = int.from_bytes(sha256((config.plan.plan_sha256 + config.task_id + "gsea")
                                .encode("utf-8")).digest(), "big", signed=False)
    weights = np.abs(np.array([row.moderated_t for row in genes], dtype=np.float64))
    universe = frozenset(ranked)
    pathways = []
    skipped = []
    for pathway_id, (description, members) in sorted(sets.items()):
        matched = tuple(gene for gene in ranked if gene in members)
        missing = tuple(sorted(members - universe))
        reason: Literal["empty-set", "no-overlap", "no-misses", "zero-hit-weight",
                        "zero-null-hit-weight"] | None = None
        if not members:
            reason = "empty-set"
        elif not matched:
            reason = "no-overlap"
        elif len(matched) == len(ranked):
            reason = "no-misses"
        if reason is not None:
            skipped.append(SkippedPathway(pathway_id=pathway_id, description=description,
                           matched_genes=matched, missing_genes=missing, reason=reason))
            continue
        hits = np.array([gene in members for gene in ranked], dtype=np.bool_)
        observed = _walk(weights, hits)
        if observed is None:
            skipped.append(SkippedPathway(pathway_id=pathway_id, description=description,
                           matched_genes=matched, missing_genes=missing, reason="zero-hit-weight"))
            continue
        es, peak = observed
        rng = np.random.Generator(np.random.PCG64(seed))
        null = []
        for _ in range(PERMUTATIONS):
            draw = _walk(weights, hits[rng.permutation(len(ranked))])
            if draw is None:
                reason = "zero-null-hit-weight"
            else:
                null.append(abs(draw[0]))
        if reason is not None:
            skipped.append(SkippedPathway(pathway_id=pathway_id, description=description,
                           matched_genes=matched, missing_genes=missing, reason=reason))
            continue
        null_mean = math.fsum(null) / PERMUTATIONS
        extreme = sum(value >= abs(es) or math.isclose(value, abs(es), rel_tol=1e-12,
                                                      abs_tol=1e-15) for value in null)
        edge = tuple(gene for index, gene in enumerate(ranked) if gene in members
                     and (index <= peak if es >= 0. else index > peak))
        pathways.append(PathwayEnrichment(pathway_id=pathway_id, description=description,
                        matched_genes=matched, missing_genes=missing, es=es, nes=es / null_mean,
                        null_mean_abs_es=null_mean, p_value=(1 + extreme) / (PERMUTATIONS + 1),
                        q_value=1., leading_edge=edge))
    adjusted = bh_adjust({row.pathway_id: row.p_value for row in pathways})
    q_values = {row.gene_id: row.q_value for row in adjusted.adjusted}
    pathways = [PathwayEnrichment.model_validate(row.model_dump() | {
                "q_value": q_values[row.pathway_id]}) for row in pathways]
    return GSEAReport(plan_sha256=config.plan.plan_sha256, task_id=config.task_id,
                      gmt_sha256=config.gmt_sha256, seed=seed, ranked_gene_ids=ranked,
                      gene_set_count=len(sets), family_size=adjusted.family_size,
                      pathways=tuple(sorted(pathways, key=lambda row: (-row.nes, row.pathway_id))),
                      skipped=tuple(skipped))
