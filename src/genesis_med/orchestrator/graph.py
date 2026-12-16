import multiprocessing
from collections.abc import Mapping
from functools import partial
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import assert_never
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from genesis_med.evidence import RunSnapshot, RunSpec
from genesis_med.policy import (
    ALLOWED_TRANSITIONS,
    CASConflictError,
    TransitionDeniedError,
    apply_transition,
)
from genesis_med.schemas import (
    Phase,
    RegistryLockedError,
    TransitionEvent,
    WorkflowState,
    WorkflowStatus,
)

from .states import (
    GraphInput,
    OrchestrationError,
    PhaseAction,
    PhaseCompleted,
    PhaseHandler,
    PhaseResult,
    PhaseStopped,
    WorkflowProjection,
    WorkflowStores,
)


def _call_handler(handler: PhaseHandler, snapshot: RunSnapshot, result: Path) -> None:
    try:
        action = PhaseResult(action=handler(snapshot))
    except Exception as error:
        action = PhaseResult(action=PhaseStopped(status=WorkflowStatus.FAILED,
                                                reason=f"handler-exception:{type(error).__name__}"))
    result.write_text(action.model_dump_json(), encoding="utf-8")


def _execute_handler(handler: PhaseHandler, snapshot: RunSnapshot, timeout: float) -> PhaseAction:
    with TemporaryDirectory(prefix=".phase-", dir=snapshot.run.workspace) as directory:
        result = Path(directory) / "result.json"
        child = multiprocessing.get_context("spawn").Process(
            target=_call_handler, args=(handler, snapshot, result), daemon=True)
        try:
            child.start()
            child.join(timeout)
            if child.is_alive():
                return PhaseStopped(status=WorkflowStatus.FAILED, reason="handler-timeout")
            if child.exitcode != 0:
                return PhaseStopped(status=WorkflowStatus.FAILED, reason="handler-crashed")
            try:
                return PhaseResult.model_validate_json(result.read_bytes()).action
            except (OSError, ValidationError):
                return PhaseStopped(status=WorkflowStatus.FAILED, reason="handler-result-invalid")
        finally:
            if child.is_alive():
                child.terminate()
                child.join(1.0)
            if child.is_alive():
                child.kill()
                child.join(1.0)
            child.close()


class WorkflowGraph:
    def __init__(self, stores: WorkflowStores, handlers: Mapping[Phase, PhaseHandler],
                 timeout_seconds: float = 30.0) -> None:
        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("positive-finite-timeout-required")
        self.stores, self.handlers, self.timeout_seconds = stores, dict(handlers), timeout_seconds
        builder: StateGraph[GraphInput, None, GraphInput, GraphInput] = StateGraph(GraphInput)
        builder.add_conditional_edges(START, self._route, [p.name for p in Phase] + [END])
        for phase, following in ALLOWED_TRANSITIONS.items():
            builder.add_node(phase.name, partial(self._step, phase))
            builder.add_conditional_edges(phase.name, self._route,
                                          [END] if following is None else [following.name, END])
        self.graph = builder.compile(checkpointer=False)

    def _read(self, run_id: str) -> tuple[WorkflowProjection, RunSnapshot]:
        events = self.stores.workflow.events(run_id)
        state, completed = WorkflowState(run_id=run_id), []
        try:
            for event in events:
                previous = state
                state = apply_transition(state, event)
                if state.phase is not previous.phase or state.status is WorkflowStatus.COMPLETED:
                    if (event.reason != "handler-completed" or previous.reason is None
                            or not previous.reason.startswith("handler-running:")):
                        raise OrchestrationError("invalid-event-log")
                    completed.append(previous.phase)
        except (CASConflictError, TransitionDeniedError,
                RegistryLockedError, ValidationError) as error:
            raise OrchestrationError("invalid-event-log") from error
        if (state != self.stores.workflow.read(run_id)
                or tuple(completed) != tuple(Phase)[:len(completed)]):
            raise OrchestrationError("invalid-event-log")
        snapshot = self.stores.evidence.snapshot(run_id)
        if snapshot.state != state or tuple(record.event for record in snapshot.events) != events:
            raise OrchestrationError("evidence-state-gap")
        for phase in completed:
            tools = tuple(t for t in snapshot.tools if t.phase is phase)
            if not tools or any(t.exit_code != 0 or t.status != "success" for t in tools):
                raise OrchestrationError("evidence-completion-gap")
        return WorkflowProjection(state=state, completed_phases=tuple(completed)), snapshot

    def read_status(self, run_id: str) -> WorkflowProjection:
        return self._read(run_id)[0]

    def transition(self, event: TransitionEvent) -> WorkflowState:
        event = TransitionEvent.model_validate(event)
        projection, snapshot = self._read(event.run_id)
        state = projection.state
        apply_transition(state, event)
        if event.phase is not state.phase or event.status is WorkflowStatus.COMPLETED:
            tools = tuple(t for t in snapshot.tools if t.phase is state.phase)
            if (event.reason != "handler-completed" or state.reason is None
                    or not state.reason.startswith("handler-running:") or not tools
                    or any(t.exit_code != 0 or t.status != "success" for t in tools)):
                raise OrchestrationError("handler-completion-required")
        self.stores.evidence.transition(event)
        return self.stores.workflow.transition(event)

    def create(self, run: RunSpec) -> WorkflowProjection:
        run = RunSpec.model_validate(run)
        self.stores.evidence.create_run(run)
        self.stores.workflow.create(run.run_id)
        self.transition(TransitionEvent(run_id=run.run_id, expected_version=0,
                                        phase=Phase.AUTHORIZE,
                                        status=WorkflowStatus.WAITING,
                                        reason="human-authorization-required"))
        return self.read_status(run.run_id)

    def resume(self, run_id: str, expected_version: int) -> WorkflowProjection:
        state = self.read_status(run_id).state
        if (state.reason == "handler-interrupted" or (state.reason is not None
                and state.reason.startswith("handler-running:"))):
            raise OrchestrationError("handler-in-flight")
        self.transition(TransitionEvent(run_id=run_id, expected_version=expected_version,
                                        phase=state.phase, reason="resumed"))
        return self.read_status(run_id)

    def _route(self, data: GraphInput) -> str:
        state = self.read_status(data["run_id"]).state
        return state.phase.name if state.status is WorkflowStatus.ACTIVE else END

    def _step(self, phase: Phase, data: GraphInput) -> GraphInput:
        projection, snapshot = self._read(data["run_id"])
        state = projection.state
        if state.phase is not phase or state.status is not WorkflowStatus.ACTIVE:
            raise OrchestrationError("phase-changed")
        if state.reason is not None and state.reason.startswith("handler-running:"):
            self.transition(TransitionEvent(run_id=state.run_id, expected_version=state.version,
                                            phase=phase, status=WorkflowStatus.HALTED,
                                            reason="handler-interrupted"))
            return data
        handler = self.handlers.get(phase)
        if handler is None:
            self.transition(TransitionEvent(run_id=state.run_id, expected_version=state.version,
                                            phase=phase, status=WorkflowStatus.WAITING,
                                            reason=f"handler-unavailable:{phase.name}"))
            raise OrchestrationError(f"handler-unavailable:{phase.name}")
        claimed = self.transition(TransitionEvent(run_id=state.run_id,
                                                  expected_version=state.version,
                                                  phase=phase,
                                                  reason=f"handler-running:{phase.name}:{uuid4()}"))
        snapshot = self.stores.evidence.snapshot(state.run_id)
        action = _execute_handler(handler, snapshot,
                                  min(self.timeout_seconds, snapshot.run.budget.timeout_seconds))
        match action:
            case PhaseStopped():
                self.transition(TransitionEvent(run_id=state.run_id,
                                                expected_version=claimed.version,
                                                phase=phase, status=action.status,
                                                reason=action.reason))
            case PhaseCompleted():
                following = ALLOWED_TRANSITIONS[phase]
                event = TransitionEvent(run_id=state.run_id, expected_version=claimed.version,
                                        phase=phase if following is None else following,
                                        status=(WorkflowStatus.COMPLETED if following is None
                                                else WorkflowStatus.ACTIVE),
                                        registry=action.registry, reason="handler-completed")
                apply_transition(self.stores.workflow.read(state.run_id), event)
                for tool in action.tools:
                    self.stores.evidence.append_tool(state.run_id, tool)
                if any(t.exit_code != 0 or t.status != "success" for t in action.tools):
                    self.transition(TransitionEvent(run_id=state.run_id,
                                                    expected_version=claimed.version, phase=phase,
                                                    status=WorkflowStatus.FAILED,
                                                    reason="handler-tool-failed"))
                    return data
                for item in action.evidence:
                    self.stores.evidence.append_evidence(state.run_id, item)
                for claim in action.claims:
                    self.stores.evidence.append_claim(state.run_id, claim)
                self.transition(event)
            case unreachable:
                assert_never(unreachable)
        return data

    def run(self, run_id: str) -> WorkflowProjection:
        self.graph.invoke({"run_id": run_id})
        return self.read_status(run_id)

    def restart(self, run_id: str) -> WorkflowProjection:
        return self.run(run_id)
