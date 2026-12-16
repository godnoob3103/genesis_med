from dataclasses import dataclass
from typing import Annotated, Literal, Protocol, TypedDict

from pydantic import Field

from genesis_med.evidence import RunSnapshot, ToolRun
from genesis_med.evidence.store import EvidenceStore
from genesis_med.policy import SQLiteWorkflowStore
from genesis_med.schemas import (
    CandidateRegistry,
    DomainModel,
    EvidenceItem,
    GroundedClaim,
    Phase,
    WorkflowState,
    WorkflowStatus,
)
from genesis_med.schemas.models import Identifier


class OrchestrationError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class WorkflowStores:
    workflow: SQLiteWorkflowStore
    evidence: EvidenceStore


class PhaseCompleted(DomainModel):
    kind: Literal["completed"] = "completed"
    tools: Annotated[tuple[ToolRun, ...], Field(min_length=1)]
    evidence: tuple[EvidenceItem, ...] = ()
    claims: tuple[GroundedClaim, ...] = ()
    registry: CandidateRegistry | None = None


class PhaseStopped(DomainModel):
    kind: Literal["stopped"] = "stopped"
    status: Literal[WorkflowStatus.WAITING, WorkflowStatus.REJECTED, WorkflowStatus.HALTED,
                    WorkflowStatus.FAILED, WorkflowStatus.CANCELLED]
    reason: Identifier


type PhaseAction = Annotated[PhaseCompleted | PhaseStopped, Field(discriminator="kind")]


class PhaseHandler(Protocol):
    def __call__(self, snapshot: RunSnapshot) -> PhaseAction: ...


class PhaseResult(DomainModel):
    action: PhaseAction


class WorkflowProjection(DomainModel):
    state: WorkflowState
    completed_phases: tuple[Phase, ...] = ()


class GraphInput(TypedDict):
    run_id: str
