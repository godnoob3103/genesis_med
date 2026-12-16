from collections.abc import Mapping
from pathlib import Path

from genesis_med.schemas import Candidate, CandidateRegistry, ResearchPlan

from .protocol import StatisticalInputError
from .score import ScoreSelection


def build_registry(plan: ResearchPlan, selection: ScoreSelection) -> CandidateRegistry:
    plan = ResearchPlan.model_validate(plan)
    selection = ScoreSelection.model_validate(selection)
    if plan.scope_id is None:
        raise StatisticalInputError("scope-required")
    if plan.plan_sha256 != selection.plan_sha256:
        raise StatisticalInputError("selection-plan-mismatch")
    return CandidateRegistry(scope_id=plan.scope_id, plan_sha256=plan.plan_sha256,
                             candidates=selection.candidates)


def update_candidate(registry: CandidateRegistry, gene_id: str,
                     changes: Mapping[str, object]) -> CandidateRegistry:
    registry = CandidateRegistry.model_validate(registry)
    if registry.locked:
        registry.with_candidates(registry.candidates)
    if gene_id not in {row.gene_id for row in registry.candidates}:
        raise StatisticalInputError("unknown-candidate", gene_id)
    return registry.with_candidates(tuple(
        Candidate.model_validate(row.model_dump() | dict(changes))
        if row.gene_id == gene_id else row
        for row in registry.candidates))


def write_registry(path: Path, registry: CandidateRegistry) -> None:
    registry = CandidateRegistry.model_validate(registry)
    if not registry.locked:
        raise ValueError("locked-registry-required")
    with path.open("x", encoding="utf-8", newline="\n") as destination:
        destination.write(registry.model_dump_json(indent=2) + "\n")


def read_registry(path: Path) -> CandidateRegistry:
    registry = CandidateRegistry.model_validate_json(path.read_text(encoding="utf-8"))
    if not registry.locked:
        raise ValueError("locked-registry-required")
    return registry
