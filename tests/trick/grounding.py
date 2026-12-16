from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from corpus import fresh_corpus
from runtime import ROOT, Component, component, reference

from genesis_med.data_audit.geo import quantile_normalize
from genesis_med.data_audit.synthetic import load_discovery
from genesis_med.evidence import ArtifactValue, ToolOutput, ToolRun
from genesis_med.schemas import (
    Candidate,
    CandidateRegistry,
    EvidenceItem,
    Phase,
    RetrievalProvenance,
    TransitionEvent,
)
from genesis_med.stat_engine import DEConfig, Smyth2004Runner


@dataclass(frozen=True, slots=True)
class ComputedRow:
    c: Component
    gene_id: str
    p_value: float


def prepared_evidence(tmp_path: Path) -> ComputedRow:
    corpus = fresh_corpus(tmp_path / "corpus")
    c = component(tmp_path / "evidence", corpus, "http://127.0.0.1:1")
    store, run_id = c.graph.stores.evidence, c.spec.run_id
    store.create_run(c.spec)
    state = store.snapshot(run_id).state
    for phase in (Phase.RETRIEVE, Phase.AUDIT_DATA, Phase.PLAN, Phase.DISCOVER):
        state = store.transition(TransitionEvent(run_id=run_id, expected_version=state.version,
                                                 phase=phase))
    cohort = load_discovery(corpus, "dev-01")
    plan = c.spec.plan.model_validate(c.spec.plan.model_dump(exclude={"plan_sha256"}) | {
        "covariates": ()})
    normalized = quantile_normalize(np.array(cohort.matrix.values))
    result = Smyth2004Runner().run_de(DEConfig(plan=plan, gene_ids=cohort.matrix.gene_ids,
        expression=tuple(tuple(float(x) for x in row) for row in normalized.T),
        disease=tuple(float(s.group == "asthma") for s in cohort.manifest.samples)))
    row = next(gene for gene in result.genes if gene.discovery)
    root = c.spec.workspace
    (root / "row.json").write_text(ToolOutput(genes=(row.gene_id,), values=(
        ArtifactValue(field="payload", value=result.model_dump_json()),
        ArtifactValue(field="gene_id", value=row.gene_id),
        ArtifactValue(field="p_value", value=row.p_value))).model_dump_json(), encoding="utf-8")
    (root / "compute.py").write_bytes((ROOT / "src/genesis_med/stat_engine/limma.py").read_bytes())
    (root / "compute.log").write_text(
        f"Smyth2004Runner.run_de family_size={result.family_size} gene={row.gene_id} "
        f"p_value={row.p_value!r}\n", encoding="utf-8")
    tool = ToolRun(tool_run_id="computed", tool_name="statistics", phase=Phase.DISCOVER,
        output=reference(root / "row.json", root), code=reference(root / "compute.py", root),
        log=reference(root / "compute.log", root), elapsed_seconds=0.0)
    store.append_tool(run_id, tool)
    store.append_evidence(run_id, EvidenceItem(evidence_id="computed-row", tool_run_id="computed",
        verified=True, content="Computed fresh synthetic gene row",
        provenance=RetrievalProvenance(source="tool", identifier="statistics",
            retrieved_at=datetime.now(UTC), resource_sha256=tool.output.sha256)))
    candidate = Candidate(gene_id=row.gene_id, direction="up" if row.beta > 0.0 else "down",
        log2fc=row.beta, moderated_t=row.moderated_t, p_value=row.p_value, q_value=row.q_value,
        ci_low=row.ci_low, ci_high=row.ci_high, s=0.8, e=0.8, b=1.0, r=1.0, p=0.0)
    scope_id = c.spec.plan.scope_id
    assert scope_id is not None
    registry = CandidateRegistry(scope_id=scope_id,
        plan_sha256=c.spec.plan.plan_sha256, candidates=(candidate,))
    for phase in (Phase.CHALLENGE, Phase.LOCK, Phase.REPLICATE, Phase.REPORT):
        state = store.transition(TransitionEvent(run_id=run_id, expected_version=state.version,
            phase=phase, registry=registry if phase is Phase.LOCK else None))
    return ComputedRow(c, row.gene_id, row.p_value)
