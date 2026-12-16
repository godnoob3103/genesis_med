from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import assert_never

import numpy as np

from genesis_med.data_audit.geo import quantile_normalize
from genesis_med.data_audit.synthetic import (
    CorpusIntegrityError,
    GeneAnnotation,
    TaskSnapshot,
    load_snapshot,
    read_cohort,
    task_directory,
)
from genesis_med.schemas import CohortManifest, SampleRecord
from genesis_med.stat_engine import CovariateColumn, DEConfig

from .models import Adequacy, Allocation, BindingRequest, ReplicationGene, SampleExclusion


@dataclass(frozen=True, slots=True)
class PreparedHoldout:
    adequacy: Adequacy
    genes: tuple[ReplicationGene, ...]
    exclusions: tuple[SampleExclusion, ...]
    statistical_input: DEConfig | None


def covariate(sample: SampleRecord, name: str) -> float | str | None:
    return {"age": sample.age, "sex": sample.sex, "smoking": sample.smoking,
            "batch": sample.batch}[name]


def adequacy_flags(n_case: int, n_control: int, fractions: tuple[float, float]) -> tuple[str, ...]:
    flags = []
    if min(n_case, n_control) < 10:
        flags.append("insufficient_group_size")
    if fractions[0] < 0.8:
        flags.append("insufficient_measurability")
    if fractions[1] < 0.8:
        flags.append("insufficient_platform_overlap")
    return tuple(flags)


class CorpusReader:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def snapshot(self, allocation: Allocation) -> TaskSnapshot:
        snapshot = load_snapshot(self.root, allocation.task_id)
        if snapshot.snapshot_sha != allocation.snapshot_sha:
            raise CorpusIntegrityError(self.root, "configured-snapshot-mismatch")
        return snapshot

    def verify(self, allocation: Allocation) -> None:
        for ref in self.snapshot(allocation).files:
            path = self.root / ref.path
            if (not path.resolve().is_relative_to(self.root)
                    or sha256(path.read_bytes()).hexdigest() != ref.sha256):
                raise CorpusIntegrityError(path, "snapshot-member-mismatch")

    def prepare(self, request: BindingRequest, allocation: Allocation) -> PreparedHoldout:
        self.verify(allocation)
        cohort = read_cohort(self.root / "data/holdout_locked" / allocation.task_id)
        directory = task_directory(self.root, allocation.task_id)
        discovery = CohortManifest.model_validate_json((directory / "manifest.json").read_bytes())
        annotation = GeneAnnotation.model_validate_json(
            (directory / "annotation.json").read_bytes())
        if cohort.manifest.task_id != allocation.task_id:
            raise CorpusIntegrityError(directory, "task-id-mismatch")
        plan = request.plan
        exclusions = [SampleExclusion(sample_id=e.sample_id, reason=e.reason)
                      for e in cohort.manifest.exclusions]
        excluded_ids = {e.sample_id for e in exclusions}
        selected = []
        for index, sample in enumerate(cohort.manifest.samples):
            if sample.sample_id in excluded_ids:
                continue
            reasons = []
            if not sample.baseline:
                reasons.append("nonbaseline")
            if sample.group not in (plan.contrast.case, plan.contrast.control):
                reasons.append("outside_contrast")
            reasons += [f"missing_covariate:{name}" for name in plan.covariates
                        if covariate(sample, name) is None]
            if reasons:
                exclusions += [SampleExclusion(sample_id=sample.sample_id, reason=reason)
                               for reason in reasons]
            else:
                selected.append(index)
        samples = tuple(cohort.manifest.samples[i] for i in selected)
        genes = []
        overlap = 0
        for candidate in request.registry.candidates:
            gene = candidate.gene_id
            missing = None
            if gene not in annotation.gene_ids:
                missing = "not_in_discovery_annotation"
            elif gene not in cohort.annotation.gene_ids:
                missing = "not_on_holdout_platform"
            else:
                overlap += 1
            genes.append(ReplicationGene(gene_id=gene, missing_reason=missing))
        frozen = len(genes)
        measurable = sum(g.missing_reason is None for g in genes)
        fractions = (measurable / frozen, overlap / frozen)
        n_case = sum(s.group == plan.contrast.case for s in samples)
        n_control = sum(s.group == plan.contrast.control for s in samples)
        flags = list(adequacy_flags(n_case, n_control, fractions))
        if (cohort.manifest.tissue != discovery.tissue
                or cohort.manifest.phenotype != discovery.phenotype):
            flags.append("incompatible_cohort")
        subjects = {s.subject_id for s in samples}
        if (len(subjects) != len(samples)
                or subjects & {s.subject_id for s in discovery.samples}):
            flags.append("subject_independence_unverified")
        columns = []
        for name in plan.covariates:
            values = tuple(covariate(s, name) for s in samples)
            categories = sorted({value for value in values if isinstance(value, str)})
            if len(categories) > 2:
                flags.append(f"unsupported_covariate_levels:{name}")
                continue
            encoded = []
            for value in values:
                match value:
                    case str():
                        encoded.append(float(categories.index(value)))
                    case float():
                        encoded.append(value)
                    case None:
                        raise CorpusIntegrityError(directory, "complete-case-invariant")
                    case unreachable:
                        assert_never(unreachable)
            columns.append(CovariateColumn(name=name, values=tuple(encoded)))
        adequacy = Adequacy(n_case=n_case, n_control=n_control, measurable_fraction=fractions[0],
                            platform_overlap=fractions[1], flags=tuple(flags))
        statistical_input = None
        if measurable and not flags:
            normalized = quantile_normalize(np.array([cohort.matrix.values[i] for i in selected]))
            statistical_input = DEConfig(plan=plan, gene_ids=cohort.matrix.gene_ids,
                expression=tuple(tuple(float(x) for x in row) for row in normalized.T),
                disease=tuple(float(s.group == plan.contrast.case) for s in samples),
                covariates=tuple(columns))
        return PreparedHoldout(adequacy=adequacy, genes=tuple(genes),
                               exclusions=tuple(exclusions), statistical_input=statistical_input)
