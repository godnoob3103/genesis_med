from collections.abc import Mapping
from types import MappingProxyType
from typing import assert_never

from genesis_med.schemas import (
    Phase,
    RegistryLockedError,
    TransitionEvent,
    WorkflowState,
    WorkflowStatus,
)

ALLOWED_TRANSITIONS: Mapping[Phase, Phase | None] = MappingProxyType({
    Phase.AUTHORIZE: Phase.RETRIEVE,
    Phase.RETRIEVE: Phase.AUDIT_DATA,
    Phase.AUDIT_DATA: Phase.PLAN,
    Phase.PLAN: Phase.DISCOVER,
    Phase.DISCOVER: Phase.CHALLENGE,
    Phase.CHALLENGE: Phase.LOCK,
    Phase.LOCK: Phase.REPLICATE,
    Phase.REPLICATE: Phase.REPORT,
    Phase.REPORT: None,
})


class TransitionDeniedError(ValueError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class CASConflictError(RuntimeError):
    def __init__(self, run_id: str, expected_version: int) -> None:
        self.run_id = run_id
        self.expected_version = expected_version
        super().__init__(f"version-conflict: {run_id}, expected {expected_version}")


def apply_transition(state: WorkflowState, event: TransitionEvent) -> WorkflowState:
    if event.run_id != state.run_id:
        raise TransitionDeniedError("run-mismatch")
    if event.expected_version != state.version:
        raise CASConflictError(state.run_id, event.expected_version)
    if event.phase is Phase.REPLICATE and state.phase < Phase.LOCK:
        raise TransitionDeniedError("holdout-before-lock")
    if (state.phase >= Phase.LOCK and event.registry is not None
            and event.registry != state.registry):
        raise RegistryLockedError("registry-locked")
    match state.status:
        case (WorkflowStatus.REJECTED | WorkflowStatus.FAILED | WorkflowStatus.CANCELLED
              | WorkflowStatus.COMPLETED):
            raise TransitionDeniedError("terminal-state")
        case WorkflowStatus.WAITING | WorkflowStatus.HALTED:
            if event.phase is not state.phase or event.status not in (
                WorkflowStatus.ACTIVE, WorkflowStatus.CANCELLED, WorkflowStatus.FAILED,
            ):
                raise TransitionDeniedError("resume-required")
        case WorkflowStatus.ACTIVE:
            if event.phase is not state.phase:
                if event.phase is not ALLOWED_TRANSITIONS[state.phase]:
                    raise TransitionDeniedError("phase-order")
                if event.status is not WorkflowStatus.ACTIVE:
                    raise TransitionDeniedError("phase-advance-requires-active-status")
        case _:
            assert_never(state.status)
    if event.status is WorkflowStatus.COMPLETED and event.phase is not Phase.REPORT:
        raise TransitionDeniedError("report-before-completion-required")
    registry = state.registry if event.registry is None else event.registry
    if event.phase is Phase.LOCK:
        if registry is None:
            raise TransitionDeniedError("registry-required")
        registry = registry.lock()
    if (event.phase is state.phase and event.status is state.status
            and registry == state.registry and event.reason == state.reason):
        raise TransitionDeniedError("no-change")
    return WorkflowState(run_id=state.run_id, phase=event.phase, status=event.status,
                         version=state.version + 1, registry=registry, reason=event.reason)
