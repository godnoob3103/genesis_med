# SIZE_OK: Task 14 owns one fixed-pipeline module, its synthetic audit adapter and CLI.
"""Fixed Arm A; the caller owns allocation claims, continuing budgets and PLAN/LOCK authority."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from time import monotonic
from typing import Final, Literal, Protocol, assert_never, runtime_checkable

from pydantic import ValidationError

from genesis_med.data_audit.geo import (
    CacheManifest,
    CacheResource,
    DatasetCatalog,
    DatasetEntry,
    DatasetRole,
    GeoAudit,
    GeoError,
    audit_accession,
    write_audit,
)
from genesis_med.data_audit.synthetic import (
    CohortData,
    CorpusIntegrityError,
    load_discovery,
    load_snapshot,
    task_directory,
)
from genesis_med.holdout_service import (
    Allocation,
    BindingRequest,
    HoldoutClient,
    HoldoutError,
    HoldoutProtocolError,
    HoldoutTransportError,
    ReplicationResult,
    ScopeRecord,
    ScopeState,
)
from genesis_med.schemas import (
    ArtifactRef,
    AuditVerdict,
    CandidateRegistry,
    CohortManifest,
    Contrast,
    DomainModel,
    ResearchPlan,
    RetrievalProvenance,
    RunBudget,
    ScopeEnvelope,
    canonical_json,
    scope_digest,
)
from genesis_med.stat_engine import (
    CovariateColumn,
    DEConfig,
    DEResult,
    Smyth2004Runner,
    StatisticalInputError,
)
from genesis_med.stat_engine.bootstrap import BootstrapConfig, BootstrapResult, cluster_bootstrap
from genesis_med.stat_engine.gsea import (
    GENE_SET_VERSION,
    GMT_PATH,
    GSEAConfig,
    GSEAReport,
    run_gsea,
)
from genesis_med.stat_engine.registry import build_registry, write_registry
from genesis_med.stat_engine.score import (
    Completeness,
    Risks,
    ScoreEvidence,
    ScoreSelection,
    load_score_rules,
    score_candidates,
)
from genesis_med.validator.policy import public_bytes

ROOT: Final = Path(__file__).resolve().parents[3]
DEFAULT_PLAN: Final = ResearchPlan(
    question="Asthma versus control in synthetic airway epithelium",
    contrast=Contrast(case="asthma", control="control"),
    covariates=("batch", "smoking", "sex", "age"), gene_set_version=GENE_SET_VERSION)
type ScientificOutcome = Literal[
    "replication_pass", "replication_fail", "replication_inconclusive", "no_candidates"]


class ArmAError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ContinuingBudget(Protocol):
    """Caller-owned controller: check the original deadline and charge without restoring usage."""

    def check(self) -> RunBudget: ...

    def charge(self, tool: str) -> None: ...


class PreparedPlan(DomainModel):
    plan: ResearchPlan
    envelope: ScopeEnvelope


type PlanCallback = Callable[[ResearchPlan, Allocation], PreparedPlan]
type LockCallback = Callable[[BindingRequest], ScopeRecord]


@dataclass(frozen=True, slots=True)
class ArmAHooks:
    """Trusted host seams; lock returns the actual Task 11 server acknowledgement."""

    budget: ContinuingBudget
    prepare_plan: PlanCallback
    lock: LockCallback
    holdout: HoldoutClient
    report_ready: Callable[[ArtifactRef], None] | None = None


class ArmARequest(DomainModel):
    """Allocation must already be claimed; output_root contains A/<task>/<ten-digit seed>."""

    allocation: Allocation
    output_root: Path
    run_id: str
    corpus_root: Path = ROOT
    plan: ResearchPlan = DEFAULT_PLAN
    score_rules_path: Path = ROOT / "configs/score.yaml"
    gmt_path: Path = GMT_PATH


class ArmAScientificArtifact(DomainModel):
    version: Literal["arm-a.v1"] = "arm-a.v1"
    allocation: Allocation
    inputs: tuple[ArtifactRef, ...]
    plan: ResearchPlan
    envelope: ScopeEnvelope
    audit_manifest: CohortManifest
    audit: AuditVerdict
    statistics: DEResult
    pathways: GSEAReport
    bootstrap: BootstrapResult
    score_evidence: tuple[ScoreEvidence, ...]
    selection: ScoreSelection
    registry: CandidateRegistry
    replication: ReplicationResult | None
    provenance: tuple[str, ...]


class ArmAReport(DomainModel):
    version: Literal["arm-a-report.v1"] = "arm-a-report.v1"
    run_id: str
    arm: Literal["A"] = "A"
    scientific_outcome: ScientificOutcome
    scientific_artifact: ArtifactRef
    input_locations: tuple[str, ...]
    binding_acknowledged: bool
    holdout_calls: Literal[0, 1]
    tools: tuple[str, ...]
    tokens: Literal[0] = 0
    cost_usd: float = 0.
    wall_seconds: float


class ArmAReportCheckpoint(DomainModel):
    version: Literal["arm-a-report-ready.v1"] = "arm-a-report-ready.v1"
    report: ArmAReport
    artifacts: tuple[ArtifactRef, ...]
    deadline_utc: datetime


@dataclass(frozen=True, slots=True)
class ArmAResult:
    directory: Path
    scientific: ArmAScientificArtifact
    report: ArmAReport


def _write(path: Path, model: DomainModel) -> None:
    with path.open("xb") as stream:
        stream.write(canonical_json(model.model_dump(mode="json")))


def _cell(value: str) -> str:
    if any(character in value for character in '\t\r\n"'):
        raise ArmAError("unsupported-audit-metadata-cell")
    return value


def _audit(cohort: CohortData, directory: Path) -> GeoAudit:
    """Adapt verified synthetic discovery to Task 5's offline formats; no new audit algorithm."""
    manifest = cohort.manifest
    accession = manifest.task_id
    cache = directory / "audit-cache" / accession
    cache.mkdir(parents=True)
    excluded = {exclusion.sample_id for exclusion in manifest.exclusions}
    samples = tuple(sample for sample in manifest.samples if sample.sample_id not in excluded)
    positions = {sample_id: index for index, sample_id in enumerate(cohort.matrix.sample_ids)}
    characteristics = {
        "subject id": tuple(sample.subject_id for sample in samples),
        "disease": tuple(sample.group for sample in samples),
        "tissue": (manifest.tissue,) * len(samples),
        "baseline": tuple("yes" if sample.baseline else "no" for sample in samples),
    }
    for name in ("age", "sex", "treatment", "smoking", "batch"):
        values = tuple({"age": sample.age, "sex": sample.sex, "treatment": sample.treatment,
                        "smoking": sample.smoking, "batch": sample.batch}[name]
                       for sample in samples)
        if all(value is not None for value in values):
            characteristics[name] = tuple(str(value) for value in values)
    series = [f"!Series_geo_accession = {_cell(accession)}",
              f"!Series_platform_id = {_cell(manifest.platform)}",
              "!Sample_geo_accession\t" + "\t".join(_cell(s.sample_id) for s in samples)]
    series.extend("!Sample_characteristics_ch1\t" + "\t".join(
        f"{key}: {_cell(value)}" for value in values) for key, values in characteristics.items())
    series.extend(("!series_matrix_table_begin", "ID_REF\t" + "\t".join(
        sample.sample_id for sample in samples)))
    series.extend(gene + "\t" + "\t".join(str(cohort.matrix.values[positions[s.sample_id]][i])
                  for s in samples) for i, gene in enumerate(cohort.matrix.gene_ids))
    series.append("!series_matrix_table_end")
    soft = [f"^SERIES = {accession}", f"!Series_platform_id = {manifest.platform}"]
    for i, sample in enumerate(samples):
        soft.append(f"^SAMPLE = {sample.sample_id}")
        soft.extend(f"!Sample_characteristics_ch1 = {key}: {values[i]}"
                    for key, values in characteristics.items())
    payloads = {
        "series_matrix.txt": ("\n".join(series) + "\n").encode(),
        "soft.txt": ("\n".join(soft) + "\n").encode(),
        "annotation.tsv": ("probe_id\tgene_id\n" + "".join(
            f"{_cell(gene)}\t{_cell(gene)}\n" for gene in cohort.annotation.gene_ids)).encode(),
    }
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    resources = tuple(CacheResource(name=name, sha256=sha256(content).hexdigest())
                      for name, content in payloads.items())
    for name, content in payloads.items():
        with (cache / name).open("xb") as stream:
            stream.write(content)
    _write(cache / "cache.json", CacheManifest(accession=accession, platform=manifest.platform,
                                              retrieved_at=epoch, resources=resources))
    catalog = DatasetCatalog(datasets=(DatasetEntry(accession=accession,
        role=DatasetRole.DISCOVERY, tissue=manifest.tissue, phenotype=manifest.phenotype),))
    audit = audit_accession(accession, cache.parent, catalog)
    provenance = RetrievalProvenance(source="synthetic", identifier=accession, retrieved_at=epoch,
                                    resource_sha256=resources[0].sha256)
    audited_manifest = CohortManifest.model_validate(audit.manifest.model_dump(
        exclude={"manifest_sha256"}) | {"download": provenance,
        "exclusions": (*manifest.exclusions, *audit.manifest.exclusions)})
    audit = replace(audit, manifest=audited_manifest)
    write_audit(audit, directory / "audit")
    return audit


def _statistical_input(audit: GeoAudit, plan: ResearchPlan) -> DEConfig:
    samples = audit.manifest.samples
    if any(sample.group not in (plan.contrast.case, plan.contrast.control) for sample in samples):
        raise ArmAError("discovery-contrast-mismatch")
    columns = []
    for name in plan.covariates:
        if name not in ("age", "sex", "smoking", "batch"):
            raise ArmAError("unsupported-covariate")
        values = tuple({"age": sample.age, "sex": sample.sex,
                        "smoking": sample.smoking, "batch": sample.batch}[name]
                       for sample in samples)
        categories = sorted({value for value in values if isinstance(value, str)})
        if len(categories) > 2:
            raise ArmAError("unsupported-covariate-levels")
        encoded = []
        for value in values:
            match value:
                case str():
                    encoded.append(float(categories.index(value)))
                case float():
                    encoded.append(value)
                case None:
                    raise ArmAError("missing-discovery-covariate")
                case unreachable:
                    assert_never(unreachable)
        columns.append(CovariateColumn(name=name, values=tuple(encoded)))
    return DEConfig(plan=plan, gene_ids=audit.normalized.gene_ids,
        expression=tuple(tuple(float(value) for value in row) for row in audit.normalized.values.T),
        disease=tuple(float(sample.group == plan.contrast.case) for sample in samples),
        covariates=tuple(columns))


def run_arm_a(request: ArmARequest, hooks: ArmAHooks) -> ArmAResult:
    """Execute once in a fresh namespace; interruptions propagate for caller reconciliation."""
    return _run_arm_a(request, hooks, prepared_workspace=False)


def run_prepared_arm_a(request: ArmARequest, hooks: ArmAHooks) -> ArmAResult:
    """Execute the fixed pipeline inside a validated, already-created workspace."""
    return _run_arm_a(request, hooks, prepared_workspace=True)


def continue_prepared_arm_a_report(
    request: ArmARequest, hooks: ArmAHooks, checkpoint: ArtifactRef,
) -> ArmAResult:
    """Publish the original report from a checkpoint authenticated by the owning assembly."""
    directory = request.output_root.resolve() / "A" / request.run_id
    ready = ArmAReportCheckpoint.model_validate_json(public_bytes(directory, checkpoint))
    if datetime.now(UTC) >= ready.deadline_utc:
        raise ArmAError("report-continuation-deadline")
    for ref in ready.artifacts:
        public_bytes(directory, ref)
    scientific = ArmAScientificArtifact.model_validate_json(
        public_bytes(directory, ready.report.scientific_artifact))
    if (ArmARequest.model_validate_json((directory / "request.json").read_bytes()) != request
            or scientific.allocation != request.allocation or scientific.plan != request.plan
            or ready.report.run_id != request.run_id):
        raise ArmAError("report-continuation-mismatch")
    for ref in scientific.inputs:
        public_bytes(request.corpus_root, ref)
    return _publish_report(ArmAResult(directory, scientific, ready.report), hooks.budget)


def _publish_report(result: ArmAResult, budget: ContinuingBudget) -> ArmAResult:
    budget.check()
    path = result.directory / "report.json"
    if path.exists():
        public_bytes(result.directory, ArtifactRef(path="report.json", sha256=sha256(
            canonical_json(result.report.model_dump(mode="json"))).hexdigest()))
    else:
        _write(path, result.report)
    return result


def _run_arm_a(request: ArmARequest, hooks: ArmAHooks, *, prepared_workspace: bool) -> ArmAResult:
    started = monotonic()
    remaining = hooks.budget.check()
    deadline = datetime.now(UTC) + timedelta(seconds=remaining.timeout_seconds)
    allocation = request.allocation
    if allocation.arm != "A" or remaining.seed != allocation.seed:
        raise ArmAError("claimed-allocation-budget-mismatch")
    if request.run_id != f"{allocation.task_id}/{allocation.seed:010d}":
        raise ArmAError("namespace-mismatch")
    root = request.output_root.resolve()
    expected_directory = root / "A" / request.run_id
    directory = expected_directory.resolve()
    corpus = request.corpus_root.resolve()
    if (directory != expected_directory or not directory.is_relative_to(root)
            or any(root.is_relative_to(corpus / name)
            for name in ("data", "oracle", "src", "tests", "configs"))):
        raise ArmAError("namespace-mismatch")
    if prepared_workspace:
        if not directory.is_dir() or not (directory / "policy.json").is_file() or not (
            directory / "inputs/snapshot.json"
        ).is_file():
            raise ArmAError("prepared-workspace-mismatch")
        if request.plan.scope_id is None:
            raise ArmAError("scoped-plan-required")
    else:
        if directory.exists():
            raise ArmAError("output-exists")
        if request.plan.scope_id is not None:
            raise ArmAError("unscoped-plan-required")
    task_directory(corpus, allocation.task_id)
    if not prepared_workspace:
        directory.parent.mkdir(parents=True, exist_ok=True)
        try:
            directory.mkdir()
        except FileExistsError as error:
            raise ArmAError("output-exists") from error
    tools: list[str] = []

    def charge(tool: str) -> None:
        hooks.budget.check()
        hooks.budget.charge(tool)
        tools.append(tool)

    request_path = directory / "request.json"
    if request_path.exists():
        if ArmARequest.model_validate_json(request_path.read_bytes()) != request:
            raise ArmAError("prepared-request-mismatch")
    else:
        _write(request_path, request)
    charge("prepare_plan")
    prepared = hooks.prepare_plan(request.plan, allocation)
    expected = ScopeEnvelope(task_id=allocation.task_id, snapshot_sha=allocation.snapshot_sha,
        arm=allocation.arm, seed=allocation.seed, plan_sha256=request.plan.plan_sha256)
    if (prepared.plan.plan_sha256 != request.plan.plan_sha256 or prepared.envelope != expected
            or prepared.plan.scope_id != scope_digest(expected.model_dump(mode="json"))):
        raise ArmAError("plan-binding-mismatch")
    plan_path = directory / "plan.json"
    if plan_path.exists():
        if PreparedPlan.model_validate_json(plan_path.read_bytes()) != prepared:
            raise ArmAError("prepared-plan-mismatch")
    else:
        _write(plan_path, prepared)
    charge("load_discovery")
    snapshot = load_snapshot(corpus, allocation.task_id)
    if snapshot.snapshot_sha != allocation.snapshot_sha:
        raise CorpusIntegrityError(corpus, "claimed-snapshot-mismatch")
    cohort = load_discovery(corpus, allocation.task_id)
    charge("audit")
    audit = _audit(cohort, directory)
    de_input = _statistical_input(audit, prepared.plan)
    rules = load_score_rules(request.score_rules_path)
    prefix = task_directory(corpus, allocation.task_id).relative_to(corpus).as_posix() + "/"
    snapshot_path = task_directory(corpus, allocation.task_id) / "snapshot.json"
    inputs = (*(ref for ref in snapshot.files if ref.path.startswith(prefix)),
        ArtifactRef(path=prefix + "snapshot.json", sha256=sha256(
            snapshot_path.read_bytes()).hexdigest()),
        ArtifactRef(path="configs/score.yaml", sha256=sha256(
            request.score_rules_path.read_bytes()).hexdigest()),
        ArtifactRef(path="configs/genesets/hallmark_core.gmt", sha256=sha256(
            request.gmt_path.read_bytes()).hexdigest()))
    charge("de_bh")
    statistics = Smyth2004Runner().run_de(de_input)
    _write(directory / "de.json", statistics)
    charge("gsea")
    pathways = run_gsea(statistics, GSEAConfig(plan=prepared.plan, task_id=allocation.task_id,
                                              gmt_path=request.gmt_path))
    _write(directory / "gsea.json", pathways)
    charge("bootstrap")
    bootstrap = cluster_bootstrap(BootstrapConfig(de=de_input, task_id=allocation.task_id,
        subject_ids=tuple(sample.subject_id for sample in audit.manifest.samples)))
    _write(directory / "bootstrap.json", bootstrap)
    charge("score")
    flags = set(audit.verdict.risk_flags)
    evidence = tuple(ScoreEvidence(gene_id=row.gene_id, completeness=Completeness(
        discovery_statistics_complete=True, annotation_provenance=True,
        cohort_manifest_audit_hash=True, retrieved_literature_evidence=False,
        no_unresolved_duplicate_batch_flag=not bool(flags & {
            "duplicate-subjects", "subject-group-overlap", "batch-phenotype-confound"})),
        risks=Risks(batch_fully_confounded="batch-phenotype-confound" in flags,
                    subject_independence_unverified=audit.verdict.independence == "unverified",
                    ambiguous_probe_mapping=bool(audit.ambiguous_probes), gene_missingness=0.))
        for row in statistics.genes)
    selection = score_candidates(statistics, bootstrap, evidence, rules)
    _write(directory / "selection.json", selection)
    registry = build_registry(prepared.plan, selection).lock()
    write_registry(directory / "registry.json", registry)
    binding = BindingRequest(plan=prepared.plan, envelope=prepared.envelope, registry=registry)
    _write(directory / "binding.json", binding)
    replication = None
    if registry.candidates:
        charge("holdout_lock")
        ack = hooks.lock(binding)
        if (ack.binding != binding or ack.allocation != allocation
                or ack.state is not ScopeState.RESERVED or ack.result is not None):
            raise ArmAError("lock-acknowledgement-mismatch")
        _write(directory / "lock-ack.json", ack)
        charge("holdout_replicate")
        committed = hooks.holdout.replicate(binding)
        replication = committed.result
        if (committed.binding != binding or committed.allocation != allocation
                or replication is None
                or committed.state is not (ScopeState.TERMINAL_FAIL
                    if replication.verdict == "fail" else ScopeState.TERMINAL_OK)
                or replication.scope_id != binding.scope_id
                or replication.plan_sha256 != prepared.plan.plan_sha256
                or replication.registry_sha256 != registry.registry_sha256
                or replication.frozen_count != len(registry.candidates)
                or not replication.holdout_opened):
            raise ArmAError("replication-response-mismatch")
        _write(directory / "replication.json", committed)
    charge("report")
    scientific = ArmAScientificArtifact(allocation=allocation, inputs=inputs, plan=prepared.plan,
        envelope=prepared.envelope, audit_manifest=audit.manifest, audit=audit.verdict,
        statistics=statistics, pathways=pathways, bootstrap=bootstrap, score_evidence=evidence,
        selection=selection, registry=registry, replication=replication, provenance=(
            "Task 4 verified synthetic discovery; no oracle import or protected reads by Arm A",
            "Task 5 synthetic adapter; identity gene probes; epoch is not a fetch date",
            "Task 5 per-cohort quantile normalization; stat.v1; gsea.v1; score.v1",
            "No retrieved literature evidence; completeness r4 is false",
            "Trusted caller owns claim, budget, PLAN/LOCK operations and durable ledger outcome"))
    _write(directory / "scientific.json", scientific)
    outcome: ScientificOutcome = "no_candidates"
    if replication is not None:
        outcome = replication.scientific_outcome
    report = ArmAReport(run_id=request.run_id, scientific_outcome=outcome,
        scientific_artifact=ArtifactRef(path="scientific.json", sha256=sha256(canonical_json(
            scientific.model_dump(mode="json"))).hexdigest()),
        input_locations=(str(corpus), str(request.score_rules_path), str(request.gmt_path)),
        binding_acknowledged=replication is not None, holdout_calls=1 if replication else 0,
        tools=tuple(tools), wall_seconds=monotonic() - started)
    if hooks.report_ready is not None:
        paths = [directory / name for name in (
            "request.json", "plan.json", "de.json", "gsea.json", "bootstrap.json",
            "selection.json", "registry.json", "binding.json", "scientific.json")]
        paths.extend(path for name in ("audit", "audit-cache")
                     for path in (directory / name).rglob("*") if path.is_file())
        if replication is not None:
            paths.extend((directory / "lock-ack.json", directory / "replication.json"))
        checkpoint = ArmAReportCheckpoint(report=report, deadline_utc=deadline,
            artifacts=tuple(ArtifactRef(path=path.relative_to(directory).as_posix(),
                sha256=sha256(path.read_bytes()).hexdigest()) for path in sorted(paths)))
        _write(directory / "report-ready.json", checkpoint)
        hooks.report_ready(ArtifactRef(path="report-ready.json", sha256=sha256(canonical_json(
            checkpoint.model_dump(mode="json"))).hexdigest()))
    return _publish_report(ArmAResult(directory, scientific, report), hooks.budget)


@runtime_checkable
class HooksFactory(Protocol):
    def __call__(self, request: ArmARequest) -> ArmAHooks: ...


def main(argv: Sequence[str] | None = None, *, hooks: ArmAHooks | None = None) -> int:
    """CLI host accepts --request JSON and optional trusted --callbacks module:factory."""
    parser = argparse.ArgumentParser(description="Fixed Arm A with caller-owned PLAN/LOCK hooks")
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--callbacks", help="trusted host factory; it owns its client resources")
    args = parser.parse_args(argv)
    try:
        request = ArmARequest.model_validate_json(args.request.read_bytes())
        if hooks is None and args.callbacks:
            module, separator, name = args.callbacks.partition(":")
            if not separator or not module or not name:
                raise ArmAError("invalid-callback-factory")
            factory = getattr(import_module(module), name, None)
            if not isinstance(factory, HooksFactory):
                raise ArmAError("invalid-callback-factory")
            hooks = factory(request)
        if hooks is None:
            raise ArmAError("callbacks-required")
        result = run_arm_a(request, hooks)
    except ArmAError as error:
        print(canonical_json({"status": "error", "code": error.code}).decode())
        return 2
    except (CorpusIntegrityError, GeoError, StatisticalInputError, HoldoutError,
            HoldoutProtocolError, HoldoutTransportError, ValidationError, OSError) as error:
        print(canonical_json({"status": "error", "code": type(error).__name__,
                              "message": str(error)}).decode())
        return 2
    print(result.report.model_dump_json())
    return 0


if __name__ == "__main__":
    sys.exit(main())
