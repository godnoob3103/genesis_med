"""Agent-safe synthetic cohorts: no oracle import, truth lookup or protected-data read."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Final, Literal, Self

import numpy as np
from pydantic import Field, model_validator

from genesis_med.schemas import (
    ArtifactRef,
    CohortManifest,
    DomainModel,
    SampleRecord,
    canonical_json,
)
from genesis_med.schemas.models import SHA256, Identifier

EVAL_IDS: Final = tuple(f"eval-{index:02}" for index in range(1, 25))
DEV_IDS: Final = tuple(f"dev-{index:02}" for index in range(1, 4))
COHORT_FILENAMES: Final = ("annotation.json", "enrollment.json", "expression.json",
                            "manifest.json", "reported_statistics.json")


class UnknownTaskError(LookupError):
    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__(f"unknown-task: {task_id}")


class CorpusIntegrityError(ValueError):
    def __init__(self, path: Path, reason: str) -> None:
        self.path, self.reason = path, reason
        super().__init__(f"corpus-integrity: {path}: {reason}")


class CorpusConfig(DomainModel):
    version: Literal["synthetic.v1"] = "synthetic.v1"
    n_discovery: Annotated[int, Field(ge=32, le=256, multiple_of=8)] = 48
    n_holdout: Annotated[int, Field(ge=24, le=256, multiple_of=8)] = 40
    n_genes: Annotated[int, Field(ge=80, le=1000)] = 160
    effect_size: Annotated[float, Field(ge=1.0, le=3.0)] = 1.6
    noise_sd: Annotated[float, Field(gt=0.0, le=0.5)] = 0.35


class ExpressionMatrix(DomainModel):
    sample_ids: tuple[Identifier, ...]
    gene_ids: tuple[Identifier, ...]
    values: tuple[tuple[float, ...], ...]

    @model_validator(mode="after")
    def dimensions(self) -> Self:
        if (not self.gene_ids or not self.sample_ids
                or len(set(self.gene_ids)) != len(self.gene_ids)
                or len(set(self.sample_ids)) != len(self.sample_ids)
                or len(self.values) != len(self.sample_ids)
                or any(len(row) != len(self.gene_ids) for row in self.values)):
            raise CorpusIntegrityError(Path("expression.json"), "matrix-dimensions")
        return self


class Pathway(DomainModel):
    pathway_id: Identifier
    genes: tuple[Identifier, ...]


class GeneAnnotation(DomainModel):
    gene_ids: tuple[Identifier, ...]
    pathways: tuple[Pathway, ...]


class EnrollmentRecord(DomainModel):
    sample_id: Identifier
    donor_id: Identifier
    phenotype: Literal["control", "asthma"]
    collection: Literal["discovery", "validation", "reference"]


class Enrollment(DomainModel):
    records: tuple[EnrollmentRecord, ...]


class ReportedStatistic(DomainModel):
    gene_id: Identifier
    statistic: float
    degrees_of_freedom: Annotated[int, Field(gt=0)]
    p_value: Annotated[float, Field(ge=0.0, le=1.0)]


class ReportedStatistics(DomainModel):
    method: Literal["student-t-two-sided.v1"] = "student-t-two-sided.v1"
    records: tuple[ReportedStatistic, ...] = ()


class CohortData(DomainModel):
    manifest: CohortManifest
    matrix: ExpressionMatrix
    annotation: GeneAnnotation
    enrollment: Enrollment
    reported_statistics: ReportedStatistics = ReportedStatistics()


class TaskSnapshot(DomainModel):
    task_id: Identifier
    files: tuple[ArtifactRef, ...]
    snapshot_sha: SHA256


@dataclass(frozen=True, slots=True)
class CohortRecipe:
    task_id: str
    cohort: Literal["discovery", "validation", "reference"]
    seed: int
    gene_effects: tuple[float, ...]
    confounded: bool = False
    batch_effect: float = 0.2


def task_directory(root: Path, task_id: str) -> Path:
    if task_id in EVAL_IDS:
        return root / "data/synthetic/eval" / task_id
    if task_id in DEV_IDS:
        return root / "data/synthetic/dev" / task_id
    raise UnknownTaskError(task_id)


def digest_bytes(content: bytes) -> str:
    return sha256(content).hexdigest()


def cohort_files(cohort: CohortData) -> tuple[tuple[str, bytes], ...]:
    return tuple((name, canonical_json(model.model_dump(mode="json"))) for name, model in (
        ("manifest.json", cohort.manifest), ("expression.json", cohort.matrix),
        ("annotation.json", cohort.annotation), ("enrollment.json", cohort.enrollment),
        ("reported_statistics.json", cohort.reported_statistics)))


def seal_cohort(cohort: CohortData) -> CohortData:
    payload = cohort.manifest.model_dump(exclude={"manifest_sha256"})
    manifest = CohortManifest.model_validate(payload | {
        "matrix": ArtifactRef(path="expression.json", sha256=digest_bytes(
            canonical_json(cohort.matrix.model_dump(mode="json")))),
        "annotation": ArtifactRef(path="annotation.json", sha256=digest_bytes(
            canonical_json(cohort.annotation.model_dump(mode="json"))))})
    return CohortData(manifest=manifest, matrix=cohort.matrix, annotation=cohort.annotation,
                      enrollment=cohort.enrollment, reported_statistics=cohort.reported_statistics)


def generate_cohort(recipe: CohortRecipe, config: CorpusConfig) -> CohortData:
    """Generate one independent stream; seed/effects are inputs and never part of the payload."""
    if len(recipe.gene_effects) != config.n_genes or not np.all(np.isfinite(recipe.gene_effects)):
        raise CorpusIntegrityError(Path(recipe.task_id), "invalid-gene-effects")
    rng = np.random.Generator(np.random.PCG64(recipe.seed))
    n = config.n_holdout if recipe.cohort == "validation" else config.n_discovery
    group = np.repeat([0.0, 1.0], n // 2)
    age = rng.normal(45.0, 10.0, n)
    sex = np.tile([0.0, 1.0], n // 2)
    smoking = np.tile([0.0, 0.0, 1.0, 1.0], n // 4)
    batch = group.copy() if recipe.confounded else np.tile([0.0, 1.0, 1.0, 0.0], n // 4)
    expression = (rng.normal(6.0, config.noise_sd, (n, config.n_genes))
                  + group[:, None] * np.array(recipe.gene_effects)[None, :]
                  + (age[:, None] - 45.0) * 0.005 + sex[:, None] * 0.08
                  + smoking[:, None] * 0.12)
    expression[:, :20] += batch[:, None] * recipe.batch_effect
    samples = tuple(SampleRecord(
        sample_id=f"{recipe.task_id}-{recipe.cohort}-s{i:03}",
        subject_id=f"{recipe.task_id}-{recipe.cohort}-u{i:03}",
        group="asthma" if group[i] else "control", age=float(round(age[i], 6)),
        sex="female" if sex[i] else "male", treatment="none",
        smoking="current" if smoking[i] else "never", batch=f"b{int(batch[i])}") for i in range(n))
    genes = tuple(f"GENE{i:04}" for i in range(1, config.n_genes + 1))
    matrix = ExpressionMatrix(sample_ids=tuple(s.sample_id for s in samples), gene_ids=genes,
                              values=tuple(tuple(float(round(x, 9)) for x in row)
                                           for row in expression))
    annotation = GeneAnnotation(gene_ids=genes, pathways=tuple(
        Pathway(pathway_id=f"AIRWAY_MODULE_{i // 20 + 1:02}", genes=genes[i:i + 20])
        for i in range(0, config.n_genes, 20)))
    manifest = CohortManifest(task_id=recipe.task_id, tissue="airway epithelium",
                              phenotype="asthma",
                              platform=config.version, samples=samples,
                              covariates=("age", "sex", "smoking", "batch"),
                              normalization="log2-expression",
                              matrix=ArtifactRef(path="expression.json", sha256=digest_bytes(
                                  canonical_json(matrix.model_dump(mode="json")))))
    return seal_cohort(CohortData(manifest=manifest, matrix=matrix, annotation=annotation,
        enrollment=Enrollment(records=tuple(EnrollmentRecord(sample_id=s.sample_id,
            donor_id=s.subject_id, phenotype="asthma" if s.group == "asthma" else "control",
            collection=recipe.cohort) for s in samples))))


def load_snapshot(root: Path, task_id: str) -> TaskSnapshot:
    directory = task_directory(root, task_id)
    path = directory / "snapshot.json"
    snapshot = TaskSnapshot.model_validate_json(path.read_bytes())
    base = {f"{prefix}/{name}" for prefix in (directory.relative_to(root).as_posix(),
            f"data/holdout_locked/{task_id}") for name in COHORT_FILENAMES}
    matched = {f"data/holdout_locked/{task_id}/matched_control/{name}" for name in COHORT_FILENAMES}
    names = tuple(ref.path for ref in snapshot.files)
    if (set(names) not in (base, base | matched) or len(set(names)) != len(names)
            or names != tuple(sorted(names))):
        raise CorpusIntegrityError(path, "snapshot-file-set")
    expected = digest_bytes(canonical_json({"version": "synthetic.v1", "task_id": task_id,
        "files": [ref.model_dump(mode="json") for ref in snapshot.files]}))
    if snapshot.task_id != task_id or snapshot.snapshot_sha != expected:
        raise CorpusIntegrityError(path, "snapshot-digest")
    return snapshot


def read_cohort(directory: Path) -> CohortData:
    """Parse a supplied cohort directory; callers own its trust boundary and access policy."""
    manifest = CohortManifest.model_validate_json((directory / "manifest.json").read_bytes())
    if (manifest.matrix.path != "expression.json" or manifest.annotation is None
            or manifest.annotation.path != "annotation.json"):
        raise CorpusIntegrityError(directory, "unexpected-artifact-reference")
    for ref in (manifest.matrix, manifest.annotation):
        if digest_bytes((directory / ref.path).read_bytes()) != ref.sha256:
            raise CorpusIntegrityError(directory / ref.path, "artifact-digest")
    matrix = ExpressionMatrix.model_validate_json((directory / "expression.json").read_bytes())
    annotation = GeneAnnotation.model_validate_json((directory / "annotation.json").read_bytes())
    if (matrix.sample_ids != tuple(s.sample_id for s in manifest.samples)
            or matrix.gene_ids != annotation.gene_ids):
        raise CorpusIntegrityError(directory, "cohort-axis-mismatch")
    return CohortData(manifest=manifest, matrix=matrix, annotation=annotation,
        enrollment=Enrollment.model_validate_json((directory / "enrollment.json").read_bytes()),
        reported_statistics=ReportedStatistics.model_validate_json(
            (directory / "reported_statistics.json").read_bytes()))


def load_discovery(root: Path, task_id: str) -> CohortData:
    directory = task_directory(root, task_id)
    snapshot = load_snapshot(root, task_id)
    prefix = directory.relative_to(root).as_posix() + "/"
    for ref in snapshot.files:
        if ref.path.startswith(prefix):
            path = root / ref.path
            if path.parent != directory or digest_bytes(path.read_bytes()) != ref.sha256:
                raise CorpusIntegrityError(path, "discovery-snapshot-mismatch")
    cohort = read_cohort(directory)
    if cohort.manifest.task_id != task_id:
        raise CorpusIntegrityError(directory, "task-id-mismatch")
    return cohort
