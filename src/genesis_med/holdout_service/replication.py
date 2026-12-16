from typing import assert_never

from genesis_med.stat_engine import StatisticalInputError, StatisticalRunner, bh_adjust

from .corpus import CorpusReader, PreparedHoldout, adequacy_flags
from .models import (
    Adequacy,
    BindingRequest,
    ReplicationGene,
    ReplicationResult,
    ScopeRecord,
    empty_result,
)


class Replicator:
    def __init__(self, reader: CorpusReader, runner: StatisticalRunner) -> None:
        self.reader, self.runner = reader, runner

    def run(self, record: ScopeRecord) -> ReplicationResult:
        request = record.binding
        if not request.registry.candidates:
            return empty_result(request)
        try:
            prepared = self.reader.prepare(request, record.allocation)
            result = self.evaluate(request, prepared)
        finally:
            self.reader.verify(record.allocation)
        return result

    def evaluate(self, request: BindingRequest, prepared: PreparedHoldout) -> ReplicationResult:
        genes, adequacy = prepared.genes, prepared.adequacy
        measurable = sum(g.missing_reason is None for g in genes)
        result_fields = {
            "scope_id": request.scope_id, "plan_sha256": request.plan.plan_sha256,
            "registry_sha256": request.registry.registry_sha256, "frozen_count": len(genes),
            "measurable_count": measurable, "holdout_opened": True, "adequacy": adequacy,
            "genes": genes, "sample_exclusions": prepared.exclusions,
            "protected_hashes_verified": True,
        }
        if measurable == 0:
            return ReplicationResult.model_validate(result_fields | {
                "verdict": "inconclusive", "reason": "no_measurable_genes"})
        if adequacy.flags:
            return ReplicationResult.model_validate(result_fields | {
                "verdict": "inconclusive", "reason": "inadequate_holdout"})
        assert prepared.statistical_input is not None
        try:
            statistics = self.runner.run_de(prepared.statistical_input)
        except StatisticalInputError as error:
            unavailable = Adequacy.model_validate(adequacy.model_dump() | {
                "flags": (*adequacy.flags, f"statistical_input:{error.code}")})
            return ReplicationResult.model_validate(result_fields | {"adequacy": unavailable,
                "verdict": "inconclusive", "reason": "inadequate_holdout"})
        available = {row.gene_id: row for row in statistics.genes}
        exclusions = {row.gene_id: row.reason for row in statistics.exclusions}
        frozen = {g.gene_id for g in genes if g.missing_reason is None}
        missing = frozen - available.keys()
        measured = tuple(ReplicationGene(gene_id=g.gene_id, missing_reason=(
            exclusions.get(g.gene_id, "nonfinite_statistics") if g.gene_id in missing
            else g.missing_reason)) for g in genes)
        measurable = sum(g.missing_reason is None for g in measured)
        if missing:
            fraction = measurable / len(genes)
            flags = adequacy_flags(adequacy.n_case, adequacy.n_control,
                                   (fraction, adequacy.platform_overlap))
            adequacy = Adequacy.model_validate(adequacy.model_dump() | {
                "measurable_fraction": fraction, "flags": (*adequacy.flags, *flags)})
            result_fields |= {"genes": measured, "measurable_count": measurable,
                              "adequacy": adequacy}
            if measurable == 0 or adequacy.flags:
                return ReplicationResult.model_validate(result_fields | {
                    "verdict": "inconclusive", "reason": (
                        "no_measurable_genes" if measurable == 0 else "inadequate_holdout")})
        adjusted = bh_adjust({g.gene_id: available[g.gene_id].p_value for g in measured
                              if g.missing_reason is None})
        q_values = {row.gene_id: row.q_value for row in adjusted.adjusted}
        candidates = {row.gene_id: row for row in request.registry.candidates}
        evaluated = []
        for gene in measured:
            if gene.missing_reason is not None:
                evaluated.append(gene)
                continue
            row = available[gene.gene_id]
            match candidates[gene.gene_id].direction:
                case "up":
                    direction_match = row.beta > 0
                case "down":
                    direction_match = row.beta < 0
                case unreachable:
                    assert_never(unreachable)
            evaluated.append(ReplicationGene(gene_id=gene.gene_id, beta=row.beta,
                p_value=row.p_value, q_value=q_values[gene.gene_id],
                direction_match=direction_match,
                passes=direction_match and q_values[gene.gene_id] <= 0.05))
        failed = any(g.passes is False for g in evaluated)
        verdict = "fail" if failed else "inconclusive" if measurable < len(genes) else "pass"
        reason = ("replication_failure" if failed else "incomplete_frozen_family"
                  if measurable < len(genes) else "all_frozen_genes_replicated")
        return ReplicationResult.model_validate(result_fields | {
            "verdict": verdict, "reason": reason, "genes": tuple(evaluated), "evaluated": True,
            "bh_family_size": adjusted.family_size,
            "dropped_covariates": statistics.dropped_covariates})
