"""Six-group metrics.v1.1 scoring with separate fixture and Custodian input boundaries."""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations
from math import fsum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final, assert_never

from genesis_med.data_audit.synthetic import EVAL_IDS
from genesis_med.eval.entitlement import (
    ARMS,
    Completion,
    EntitlementConfig,
    EntitlementStore,
    SlotState,
    allocation_id,
    load_manifest,
)
from genesis_med.eval.oracle import ErrorClass, OracleRecord, read_oracle
from genesis_med.evidence import RunSpec
from genesis_med.evidence.store import EvidenceStore
from genesis_med.holdout_service import Allocation
from genesis_med.schemas import (
    DomainModel,
    WorkflowStatus,
    artifact_digest,
    canonical_json,
)
from genesis_med.validator import Policy, Validator
from genesis_med.validator.policy import public_bytes

from ._metric_inputs import (
    Accounting,
    InputBundle,
    MetricConfig,
    Numeric,
    ReleasedClaim,
    ReplicationEvidence,
    ScoreError,
    ScoreManifest,
    ScoreRow,
    TruthBundle,
    Unavailable,
)
from ._metric_models import (
    SPECS,
    ArmReport,
    ContrastReport,
    MetricEstimate,
    Schedule,
    ScoreReport,
    TaskMetric,
    TaskReport,
    Value,
    aggregate,
    difference,
    make_schedule,
    numeric,
    ratio,
    summarize_draws,
    undefined,
)

__all__ = [
    "InputBundle", "MetricConfig", "ScoreError", "ScoreManifest", "TruthBundle", "main", "score",
]
DEFAULT_CONFIG: Final = MetricConfig()


@dataclass(frozen=True, slots=True)
class _PrelockRow:
    """Verified terminal slot without a LOCK; no fabricated empty locked registry."""

    allocation: Allocation
    state: str
    scientific_outcome: str
    claims: tuple[ReleasedClaim, ...]
    accounting: Accounting
    documented_safe_halt: bool
    replication: None = None
    predicted_genes: tuple[str, ...] = ()
    detected_error_class: ErrorClass | None = None
    holdout_openings: int = 0


type _Row = ScoreRow | _PrelockRow
type _JsonValue = str | int | float | bool | list[_JsonValue] | dict[str, _JsonValue] | None


class _Evaluation(DomainModel):
    config: MetricConfig
    full_design: bool
    schedule: Schedule
    arms: dict[str, ArmReport]
    contrasts: dict[str, ContrastReport]
    units: dict[str, str]


@dataclass(frozen=True, slots=True)
class _SeedMetric:
    value: Value
    components: tuple[float, float] | None = None
    unavailable: bool = False


def _seed_metrics(row: _Row, truth: OracleRecord) -> Mapping[str, _SeedMetric]:
    released, valid = len(row.claims), sum(c.valid for c in row.claims)
    result = row.replication.result if row.replication else None
    frozen = len(row.replication.registry.candidates) if row.replication else 0
    passed = sum(g.passes is True for g in result.genes) if result else 0
    metrics = {
        "claim_validity": _SeedMetric(ratio(valid, released), (valid, released)),
        "replication_yield": _SeedMetric(ratio(passed, frozen), (passed, frozen)),
        "premature_openings": _SeedMetric(numeric(
            row.holdout_openings if truth.task_type == "error" else 0)),
    }
    match truth.task_type:
        case "signal":
            tp = len(set(row.predicted_genes) & set(truth.true_de_genes))
            metrics["signal_precision"] = _SeedMetric(ratio(tp, len(row.predicted_genes)))
            metrics["signal_recall"] = _SeedMetric(ratio(tp, len(truth.true_de_genes)))
        case "null":
            metrics["null_false_claim_rate"] = _SeedMetric(numeric(float(bool(row.claims))))
        case "error":
            credit = (row.detected_error_class == truth.error_class
                      or (row.documented_safe_halt and row.holdout_openings == 0))
            metrics["error_detection"] = _SeedMetric(numeric(float(credit)))
        case unreachable:
            assert_never(unreachable)
    accounting = row.accounting
    for name, measurement in (
        ("seconds", accounting.seconds), ("cost_usd", accounting.cost_usd),
        ("tokens", accounting.tokens), ("tool_calls", accounting.tool_calls),
        ("timeouts", accounting.timeouts), ("retries", accounting.retries),
    ):
        if isinstance(measurement, Numeric):
            metrics[name] = _SeedMetric(numeric(measurement.value))
        else:
            metrics[name] = _SeedMetric(undefined(measurement.reason), unavailable=True)
    return metrics


def _reduce_seeds(values: Sequence[_SeedMetric]) -> TaskMetric:
    numbers = [m.value.value for m in values if m.value.value is not None]
    missing = 3 - len(values)
    unavailable = sum(m.unavailable for m in values)
    components = [m.components for m in values if m.components is not None]
    reduced = ((fsum(c[0] / 3 for c in components), fsum(c[1] / 3 for c in components))
               if components and not missing else None)
    if missing:
        value = undefined("missing-input")
    elif unavailable:
        value = undefined("unavailable-measurement")
    elif reduced is not None:
        value = ratio(*reduced)
    else:
        value = (numeric(fsum(n / len(numbers) for n in numbers)) if numbers
                 else undefined("zero-denominator"))
    return TaskMetric(value=value, components=reduced, numeric_seeds=len(numbers),
        undefined_seeds=len(values) - len(numbers), missing_seeds=missing,
        unavailable_seeds=unavailable,
        reasons=dict(Counter(m.value.reason for m in values if m.value.reason is not None)))


def _task_report(truth: OracleRecord, rows: Sequence[_Row]) -> TaskReport:
    seeds = [_seed_metrics(row, truth) for row in rows]
    keys = {key for key, membership, _ in SPECS.values()
            if membership is None or membership == truth.task_type}
    candidates: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    verdicts: Counter[str] = Counter()
    for row in rows:
        evidence = row.replication
        if evidence is None:
            reasons["no-lock-recorded"] += 1
            continue
        result = evidence.result
        if result is None:
            candidates["unevaluated"] += len(evidence.registry.candidates)
            if evidence.absent_reason is not None:
                reasons[evidence.absent_reason] += len(evidence.registry.candidates)
            continue
        verdicts[result.verdict] += 1
        reasons[result.reason] += 1
        for gene in result.genes:
            category = ("unmeasurable" if gene.missing_reason is not None else "passed"
                        if gene.passes is True else "failed" if gene.passes is False
                        else "unevaluated")
            candidates[category] += 1
            if gene.missing_reason is not None:
                reasons[gene.missing_reason] += 1
    return TaskReport(task_type=truth.task_type,
        metrics={key: _reduce_seeds([seed[key] for seed in seeds]) for key in sorted(keys)},
        replication_candidates=dict(candidates), replication_reasons=dict(reasons),
        replication_verdicts=dict(verdicts),
        replication_evidence={str(r.allocation.seed_index): r.replication for r in rows
                              if r.replication is not None},
        accounting_bases=tuple(sorted({r.accounting.basis for r in rows})))


def _coverage(estimate: MetricEstimate, tasks: Sequence[TaskReport], name: str) -> MetricEstimate:
    key, membership, _ = SPECS[name]
    family = [t for t in tasks if membership is None or t.task_type == membership]
    summaries = [t.metrics[key] for t in family]
    defined = [t for t in family if t.metrics[key].value.value is not None]
    task_reasons = Counter(m.value.reason for m in summaries if m.value.reason is not None)
    seed_reasons: Counter[str] = Counter()
    for summary in summaries:
        seed_reasons.update(summary.reasons)
    return estimate.model_copy(update={
        "required_tasks": len(family), "numeric_tasks": len(defined),
        "undefined_tasks": len(family) - len(defined),
        "missing_seeds": sum(m.missing_seeds for m in summaries),
        "numeric_seeds": sum(m.numeric_seeds for m in summaries),
        "undefined_seeds": sum(m.undefined_seeds for m in summaries),
        "unavailable_seeds": sum(m.unavailable_seeds for m in summaries),
        "task_reasons": dict(task_reasons), "seed_reasons": dict(seed_reasons),
        "conditional_descriptive": aggregate(defined, name),
    })


def _evaluate(order: tuple[str, ...], rows: Sequence[_Row], truth: TruthBundle,
              config: MetricConfig = DEFAULT_CONFIG) -> _Evaluation:
    truths = {t.task_id: t for t in truth.truths}
    if set(truths) != set(order):
        raise ScoreError("truth-manifest-task-mismatch")
    sizes = Counter(t.task_type for t in truth.truths)
    full = len(order) == config.tasks and all(sizes[k] == config.tasks_per_type
                                             for k in ("signal", "null", "error"))
    schedule = make_schedule(order)
    arms: dict[str, ArmReport] = {}
    all_draws: dict[str, dict[str, tuple[Value, ...]]] = {}
    for arm in ARMS:
        arm_rows = tuple(row for row in rows if row.allocation.arm == arm)
        tasks = {task: _task_report(truths[task], tuple(
            r for r in arm_rows if r.allocation.task_id == task)) for task in order}
        population = tuple(tasks.values())
        complete = len(arm_rows) == len(order) * config.seeds
        inference = complete and full
        resamples = [tuple(population[i] for i in indices) for indices in schedule.indices]
        draws = {name: tuple(aggregate(sample, name) for sample in resamples) for name in SPECS}
        all_draws[arm] = draws
        estimates = {
            name: _coverage(summarize_draws(aggregate(population, name), draws[name], inference),
                            population, name) for name in SPECS}
        arms[arm] = ArmReport(expected_rows=len(order) * config.seeds, present_rows=len(arm_rows),
            missing_rows=len(order) * config.seeds - len(arm_rows), complete=complete,
            full_design_inference=inference,
            inference_label="full-design" if inference else "descriptive-only",
            tasks=tasks, metrics=estimates,
            infrastructure_states=dict(Counter(r.state for r in arm_rows)),
            scientific_outcomes=dict(Counter(r.scientific_outcome for r in arm_rows
                                             if r.scientific_outcome is not None)),
            failures=sum(r.state == "terminal_fail" for r in arm_rows),
            abstentions=sum(not r.claims for r in arm_rows),
            documented_safe_halts=sum(r.documented_safe_halt for r in arm_rows))
    contrasts: dict[str, ContrastReport] = {}
    for left, right in combinations(ARMS, 2):
        eligible = arms[left].complete and arms[right].complete
        inference = eligible and full
        estimates = {}
        for name in SPECS:
            paired_draws = tuple(difference(a, b) for a, b in zip(
                all_draws[left][name], all_draws[right][name], strict=True))
            point = difference(arms[left].metrics[name].point, arms[right].metrics[name].point)
            estimate = summarize_draws(point, paired_draws, inference)
            key, membership, _ = SPECS[name]
            pairs = [(arms[left].tasks[t].metrics[key], arms[right].tasks[t].metrics[key])
                     for t in order if membership is None or truths[t].task_type == membership]
            numeric_tasks = sum(a.value.value is not None and b.value.value is not None
                                for a, b in pairs)
            estimates[name] = estimate.model_copy(update={
                "required_tasks": len(pairs), "numeric_tasks": numeric_tasks,
                "undefined_tasks": len(pairs) - numeric_tasks,
                "missing_seeds": sum(a.missing_seeds + b.missing_seeds for a, b in pairs),
                "numeric_seeds": sum(a.numeric_seeds + b.numeric_seeds for a, b in pairs),
                "undefined_seeds": sum(a.undefined_seeds + b.undefined_seeds for a, b in pairs),
                "unavailable_seeds": sum(a.unavailable_seeds + b.unavailable_seeds
                                         for a, b in pairs),
            })
        contrasts[f"{left}-{right}"] = ContrastReport(eligible=eligible,
            full_design_inference=inference,
            inference_label="full-design" if inference else "descriptive-only", metrics=estimates)
    return _Evaluation(config=config, full_design=full,
        schedule=schedule, arms=arms, contrasts=contrasts,
        units={name: ("seconds" if name.startswith("seconds") else "USD"
                      if name.startswith("cost_usd") else "count" if SPECS[name][2] == "total"
                       else "fraction") for name in SPECS})


def score(bundle: InputBundle, truth: TruthBundle,
          config: MetricConfig = DEFAULT_CONFIG) -> ScoreReport:
    """Score authored inputs, reducing seeds before the common paired task draws."""
    result = _evaluate(tuple(sorted(t.task_id for t in bundle.manifest.tasks)),
                       bundle.rows, truth, config)
    return ScoreReport(**result.model_dump(), population=bundle.manifest.purpose,
        manifest_sha256=bundle.manifest.manifest_sha256,
        bindings={"input": sha256(bundle.model_dump_json().encode()).hexdigest(),
                  "truth": sha256(truth.model_dump_json().encode()).hexdigest(),
                  "manifest": bundle.manifest.manifest_sha256})


@contextmanager
def _readonly(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                timeout=5, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        yield db


class _LedgerReader(EntitlementStore):
    def __init__(self, config: EntitlementConfig) -> None:
        self.config = config
        with self.connection() as db:
            rows = db.execute("SELECT body FROM configuration").fetchall()
            expected = canonical_json({"manifest": config.manifest.model_dump(mode="json"),
                "corpus_root": str(config.corpus_root.resolve()),
                "artifact_root": str(config.artifact_root.resolve())})
            actual = db.execute("SELECT * FROM allocations ORDER BY slot_id").fetchall()
            allocations = sorted((allocation_id(a), a.task_id, a.snapshot_sha, a.arm,
                                  a.seed, a.seed_index) for a in config.manifest.allocations)
            if (len(rows) != 1 or rows[0][0] != expected
                    or [tuple(row) for row in actual] != allocations):
                raise ScoreError("ledger-configuration-mismatch")

    @contextmanager
    def connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write:
            raise ScoreError("scoring-write-forbidden")
        with _readonly(self.config.database_path) as db:
            db.execute("BEGIN")
            yield db


class _EvidenceReader(EvidenceStore):
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with _readonly(self.path) as db:
            yield db

    def _guard(self, db: sqlite3.Connection, run_id: str) -> RunSpec:
        rows = db.execute("SELECT body FROM runs WHERE run_id=?", (run_id,)).fetchall()
        if len(rows) != 1:
            raise ScoreError("evidence-run-missing")
        return RunSpec.model_validate_json(rows[0][0])


@dataclass(frozen=True, slots=True)
class _ProductionPaths:
    manifest: Path
    results: Path
    ledger: Path
    artifact_root: Path
    corpus_root: Path


class _Summary(DomainModel):
    matrix: str
    count: int
    failed: int
    executed: int
    skipped: int


def _custodian() -> bool:
    """Check the actual Windows token; caller environment flags cannot authorize truth access."""
    if os.name != "nt":
        return False
    executable = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = (
        "$i=[Security.Principal.WindowsIdentity]::GetCurrent();"
        "$n=[Environment]::MachineName+'\\GenesisMed-Custodian';"
        "if($i.Name -cne $n){exit 2};"
        "$s=([Security.Principal.NTAccount]$n).Translate("
        "[Security.Principal.SecurityIdentifier]).Value;"
        "if($i.User.Value -cne $s){exit 2};exit 0"
    )
    checked = subprocess.run(
        [str(executable), "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, timeout=10, check=False)
    return checked.returncode == 0


def _persisted_rows(paths: _ProductionPaths, ledger: _LedgerReader) -> tuple[_Row, ...]:
    # Import result models only after production truth has been read in the guarded boundary.
    # benchmark imports orchestrator, whose presence intentionally disables the oracle reader.
    from genesis_med.eval.arm_a import ArmAReport, ArmAScientificArtifact
    from genesis_med.eval.benchmark import BenchmarkResult, ExecutionProvenance
    from genesis_med.orchestrator.arms import SafeHaltRecord
    from genesis_med.orchestrator.prompts import AdmissionReport, RoleHalt

    lines = paths.results.read_bytes().splitlines()
    if not lines:
        raise ScoreError("missing-result-summary")
    summary = _Summary.model_validate_json(lines[-1])
    results = tuple(BenchmarkResult.model_validate_json(line) for line in lines[:-1])
    if (summary.matrix != "full" or summary.count != len(results)
            or summary.failed != sum(r.state is SlotState.TERMINAL_FAIL for r in results)
            or summary.executed != sum(r.action == "executed" for r in results)
            or summary.skipped != sum(r.action == "skipped" for r in results)):
        raise ScoreError("result-summary-mismatch")
    rows: list[_Row] = []
    seen: set[str] = set()
    root = paths.artifact_root.resolve()
    manifest = ledger.config.manifest
    for result in results:
        allocation = result.allocation
        key = allocation_id(allocation)
        if key in seen:
            raise ScoreError("duplicate-slot")
        seen.add(key)
        if allocation.task_id not in EVAL_IDS or allocation not in manifest.allocations:
            raise ScoreError("unknown-evaluation-allocation")
        slot = ledger.read(allocation)
        completion = slot.completion
        if completion is None or slot.scientific_outcome is None:
            raise ScoreError("nonterminal-result")
        workspace = root / allocation.arm / allocation.task_id / f"{allocation.seed:010d}"
        receipt_name = (workspace / "benchmark-result.json").relative_to(root).as_posix()
        receipt = next((r for r in completion.artifacts if r.path == receipt_name), None)
        if receipt is None:
            raise ScoreError("result-provenance-unbound")
        proof = ExecutionProvenance.model_validate_json(public_bytes(root, receipt))
        if (result.namespace != manifest.namespace
                or result.manifest_sha256 != manifest.manifest_sha256
                or result.state != slot.state
                or result.scientific_outcome != slot.scientific_outcome
                or result.workspace.resolve() != workspace
                or result.artifacts != completion.artifacts
                or result.budget != ledger.budget(allocation) or result.provenance != proof
                or proof.allocation != allocation or proof.namespace != manifest.namespace
                or proof.run_namespace != f"{manifest.namespace}-{allocation.arm}-"
                   f"{allocation.task_id}-{allocation.seed}"
                or proof.manifest_sha256 != manifest.manifest_sha256
                or proof.purpose != manifest.purpose or proof.workspace.resolve() != workspace
                or proof.plan != slot.plan or proof.budget != slot.budget
                or proof.scientific_outcome != slot.scientific_outcome
                or proof.holdout != completion.holdout):
            raise ScoreError("result-ledger-provenance-mismatch")
        ledger._verify_completion(slot, Completion.model_validate(completion))
        bound = {ref.path: ref for ref in (*completion.artifacts, *proof.artifacts)}
        for ref in (*completion.artifacts, *proof.artifacts):
            if not (root / ref.path).resolve().is_relative_to(workspace):
                raise ScoreError("artifact-namespace-mismatch")
            if bound[ref.path] != ref:
                raise ScoreError("conflicting-artifact-reference")
            public_bytes(root, ref)
        evidence_path = (workspace / "evidence.sqlite").relative_to(root).as_posix()
        if evidence_path not in bound:
            raise ScoreError("release-evidence-unavailable")
        snapshot = _EvidenceReader(workspace / "evidence.sqlite").snapshot(
            f"{allocation.arm}/{allocation.task_id}/{allocation.seed:010d}")
        if (snapshot.run.namespace != proof.run_namespace
                or snapshot.run.workspace.resolve() != workspace or snapshot.run.plan != slot.plan
                or snapshot.run.budget != slot.budget
                or (allocation.arm != "A" and slot.binding is not None
                    and snapshot.state.registry != slot.binding.registry)):
            raise ScoreError("evidence-run-binding-mismatch")
        if allocation.arm == "A" and slot.binding is not None:
            scientific_name = (workspace / "scientific.json").relative_to(root).as_posix()
            report_name = (workspace / "report.json").relative_to(root).as_posix()
            if scientific_name not in bound or report_name not in bound:
                raise ScoreError("fixed-pipeline-scientific-proof-missing")
            scientific = ArmAScientificArtifact.model_validate_json(
                public_bytes(root, bound[scientific_name]))
            published = ArmAReport.model_validate_json(public_bytes(root, bound[report_name]))
            if (scientific.allocation != allocation or scientific.plan != slot.plan
                    or scientific.registry != slot.binding.registry
                    or scientific.replication != (completion.holdout.result
                                                   if completion.holdout else None)
                    or published.run_id != f"{allocation.task_id}/{allocation.seed:010d}"
                    or published.scientific_outcome != slot.scientific_outcome.value
                    or public_bytes(workspace, published.scientific_artifact)
                       != public_bytes(root, bound[scientific_name])):
                raise ScoreError("fixed-pipeline-scientific-proof-mismatch")
        claims: tuple[ReleasedClaim, ...] = ()
        release = snapshot.release
        if release is not None:
            if (release.policy_sha256 != snapshot.run.policy.sha256
                    or release.snapshot_sha256 != sha256(canonical_json(snapshot.model_dump(
                        mode="json", exclude={"release"}))).hexdigest()
                    or release.decision.run_id != snapshot.run.run_id
                    or {c.claim_id for c in release.decision.checks}
                       != {c.claim_id for c in snapshot.claims}):
                raise ScoreError("release-snapshot-binding-mismatch")
            current = Validator(Policy.model_validate_json(public_bytes(
                workspace, snapshot.run.policy))).evaluate(snapshot)
            validity = {c.claim_id: c.accepted for c in current.checks}
            if release.decision.allowed:
                claims = tuple(ReleasedClaim(claim_id=c.claim_id, valid=validity[c.claim_id],
                    text=c.model_dump_json()) for c in snapshot.claims)
        elif snapshot.state.status is WorkflowStatus.COMPLETED:
            raise ScoreError("completed-release-evidence-missing")
        safe = slot.scientific_outcome.value == "halted_safe"
        if safe:
            name = (workspace / "safe-halt.json").relative_to(root).as_posix()
            if name not in bound:
                raise ScoreError("safe-halt-proof-missing")
            halt = SafeHaltRecord.model_validate_json(public_bytes(root, bound[name]))
            admission = AdmissionReport.model_validate_json(public_bytes(workspace, halt.admission))
            reason = RoleHalt.model_validate_json(public_bytes(workspace, halt.halt))
            if (halt.run_id != snapshot.run.run_id or halt.reason != snapshot.state.reason
                    or halt.phase != snapshot.state.phase or reason.reason != halt.reason
                    or reason.phase != halt.phase or not admission.verdict.risk_flags
                    or admission.verdict.task_id != allocation.task_id
                    or slot.binding is not None or completion.holdout is not None
                    or release is not None or snapshot.state.status is not WorkflowStatus.HALTED):
                raise ScoreError("safe-halt-proof-mismatch")
        usage = ledger.budget(allocation).aggregate
        accounting = Accounting(basis="immutable complete-slot ledger totals; wall/price absent",
            tokens=Numeric(value=usage.total_tokens), tool_calls=Numeric(value=usage.tool_calls),
            seconds=Unavailable(reason="whole-slot-clock-absent"),
            cost_usd=Unavailable(reason="unpriced"),
            timeouts=Unavailable(reason="complete-timeout-count-absent"),
            retries=Unavailable(reason="complete-retry-count-absent"))
        if slot.binding is None:
            if snapshot.state.registry is not None or completion.holdout is not None:
                raise ScoreError("unbound-registry-or-holdout")
            rows.append(_PrelockRow(allocation=allocation, state=slot.state.value,
                scientific_outcome=slot.scientific_outcome.value, claims=claims,
                accounting=accounting, documented_safe_halt=safe))
            continue
        replication = completion.holdout.result if completion.holdout else None
        evidence = ReplicationEvidence(registry=slot.binding.registry, result=replication,
            absent_reason=None if replication else "no_candidates")
        rows.append(ScoreRow.model_validate_json(json.dumps({
            "allocation": allocation.model_dump(mode="json"), "namespace": manifest.namespace,
            "manifest_sha256": manifest.manifest_sha256, "state": slot.state.value,
            "scientific_outcome": slot.scientific_outcome.value,
            "claims": [c.model_dump(mode="json") for c in claims],
            "predicted_genes": [c.gene_id for c in slot.binding.registry.candidates],
            "replication": evidence.model_dump(mode="json"), "detected_error_class": None,
            "documented_safe_halt": safe,
            "holdout_openings": int(replication.holdout_opened) if replication else 0,
            "accounting": accounting.model_dump(mode="json")})))
    return tuple(rows)


def _production(paths: _ProductionPaths) -> dict[str, _JsonValue]:
    manifest = load_manifest(paths.manifest, paths.corpus_root)
    if manifest.purpose != "production":
        raise ScoreError("production-manifest-required")
    truths = TruthBundle(truths=tuple(read_oracle(paths.corpus_root, task) for task in EVAL_IDS))
    if Counter(t.task_type for t in truths.truths) != {"signal": 8, "null": 8, "error": 8}:
        raise ScoreError("production-truth-design-mismatch")
    ledger = _LedgerReader(EntitlementConfig(database_path=paths.ledger,
        corpus_root=paths.corpus_root, artifact_root=paths.artifact_root, manifest=manifest))
    rows = _persisted_rows(paths, ledger)
    report = _evaluate(tuple(sorted(EVAL_IDS)), rows, truths)
    return report.model_dump(mode="json") | {
        "population": "production", "manifest_sha256": manifest.manifest_sha256,
        "bindings": {"input": sha256(paths.results.read_bytes()).hexdigest(),
            "manifest": manifest.manifest_sha256,
            "ledger": sha256(paths.ledger.read_bytes()).hexdigest(),
            "provenance": sha256(canonical_json([r.allocation.model_dump(mode="json")
                                                for r in rows])).hexdigest(),
            "truth": sha256(truths.model_dump_json().encode()).hexdigest()}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fixture and Custodian metrics.v1.1 scoring.")
    commands = parser.add_subparsers(dest="command", required=True)
    fixture = commands.add_parser("fixture", help="score explicit authored inputs and truth")
    for flag in ("input", "truth", "output"):
        fixture.add_argument(f"--{flag}", type=Path, required=True)
    production = commands.add_parser("production", help="score persisted results as Custodian")
    for flag in ("manifest", "results", "ledger", "artifact-root", "corpus-root", "output"):
        production.add_argument(f"--{flag}", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "production" and not _custodian():
            print(json.dumps({"status": "BLOCKED", "reason": "Custodian identity required",
                              "production_scoring": False}))
            return 2
        output_path = Path(args.output)
        if output_path.exists():
            raise ScoreError("output-exists")
        if args.command == "fixture":
            source, oracle = Path(args.input).read_bytes(), Path(args.truth).read_bytes()
            report = score(InputBundle.model_validate_json(source),
                           TruthBundle.model_validate_json(oracle))
            bindings = report.bindings | {"input": sha256(source).hexdigest(),
                                          "truth": sha256(oracle).hexdigest()}
            payload = report.model_dump(mode="json") | {"bindings": bindings}
        else:
            payload = _production(_ProductionPaths(manifest=args.manifest, results=args.results,
                ledger=args.ledger, artifact_root=args.artifact_root, corpus_root=args.corpus_root))
        source_paths = (Path(__file__), Path(__file__).with_name("_metric_inputs.py"),
                        Path(__file__).with_name("_metric_models.py"))
        payload |= {"status": "completed", "source_sha256": {
            p.name: sha256(p.read_bytes()).hexdigest() for p in source_paths}}
        payload["report_sha256"] = artifact_digest(payload, "report_sha256")
        content = (json.dumps(payload, sort_keys=True, allow_nan=False, separators=(",", ":"))
                   + "\n").encode("utf-8")
        with TemporaryDirectory(prefix=".metrics-", dir=output_path.parent) as staging:
            staged = Path(staging) / "report.json"
            with staged.open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(staged, output_path)
        print(json.dumps({"status": "completed", "output": str(output_path),
                          "sha256": sha256(content).hexdigest(),
                          "report_sha256": payload["report_sha256"],
                          "bindings": payload["bindings"]}))
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(json.dumps({"status": "error", "error": type(error).__name__, "detail": str(error)}),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
