import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest
from pydantic import ValidationError

from genesis_med.policy import (
    CASConflictError,
    RunExistsError,
    RunNotFoundError,
    SQLiteWorkflowStore,
    StoreError,
    TransitionDeniedError,
    apply_transition,
)
from genesis_med.schemas import (
    CandidateRegistry,
    Phase,
    RegistryLockedError,
    TransitionEvent,
    WorkflowState,
    WorkflowStatus,
)


@pytest.fixture
def store(tmp_path: Path) -> SQLiteWorkflowStore:
    return SQLiteWorkflowStore(tmp_path / "workflow.db")


def event(state: WorkflowState, phase: Phase) -> TransitionEvent:
    return TransitionEvent(run_id=state.run_id, expected_version=state.version, phase=phase)


def advance_to_lock(store: SQLiteWorkflowStore, run_id: str = "r1") -> WorkflowState:
    state = store.create(run_id)
    for phase in tuple(Phase)[1:6]:
        state = store.transition(event(state, phase))
    registry = CandidateRegistry(scope_id="a" * 64, plan_sha256="b" * 64)
    return store.transition(TransitionEvent(run_id=run_id, expected_version=state.version,
                                            phase=Phase.LOCK, registry=registry))


def test_authorize_retrieve_persists_and_restarts(store: SQLiteWorkflowStore) -> None:
    state = store.create("r1")
    request = event(state, Phase.RETRIEVE)
    changed = store.transition(request)
    assert changed.phase is Phase.RETRIEVE and changed.version == 1
    restarted = SQLiteWorkflowStore(store.path)
    assert restarted.read("r1") == changed
    assert restarted.events("r1") == (request,)


def test_every_phase_is_sequential_and_registry_freezes_at_lock(store: SQLiteWorkflowStore) -> None:
    state = advance_to_lock(store)
    assert state.phase is Phase.LOCK and state.registry is not None and state.registry.locked
    state = store.transition(event(state, Phase.REPLICATE))
    state = store.transition(event(state, Phase.REPORT))
    assert tuple(item.phase for item in store.events("r1")) == tuple(Phase)[1:]
    assert state.version == 8


@pytest.mark.parametrize("phase", tuple(Phase)[:6])
def test_replicate_before_lock_has_exact_deny_reason(phase: Phase) -> None:
    state = WorkflowState(run_id="r1", phase=phase)
    with pytest.raises(TransitionDeniedError, match="holdout-before-lock") as error:
        apply_transition(state, event(state, Phase.REPLICATE))
    assert error.value.reason == "holdout-before-lock"


def test_invalid_skip_and_missing_registry_do_not_write(store: SQLiteWorkflowStore) -> None:
    state = store.create("r1")
    with pytest.raises(TransitionDeniedError, match="phase-order"):
        store.transition(event(state, Phase.DISCOVER))
    assert store.read("r1") == state and store.events("r1") == ()
    challenge = WorkflowState(run_id="other", phase=Phase.CHALLENGE)
    with pytest.raises(TransitionDeniedError, match="registry-required"):
        apply_transition(challenge, event(challenge, Phase.LOCK))


@pytest.mark.parametrize("phase", [Phase.LOCK, Phase.REPLICATE, Phase.REPORT])
def test_post_lock_registry_edits_reject_even_with_new_valid_digest(
    store: SQLiteWorkflowStore, phase: Phase,
) -> None:
    state = advance_to_lock(store)
    for next_phase in tuple(Phase)[7:]:
        if state.phase is phase:
            break
        state = store.transition(event(state, next_phase))
    replacement = CandidateRegistry(scope_id="c" * 64, plan_sha256="d" * 64)
    with pytest.raises(RegistryLockedError):
        store.transition(TransitionEvent(run_id="r1", expected_version=state.version,
                                        phase=phase, registry=replacement))
    assert store.read("r1") == state


@pytest.mark.parametrize("status", [WorkflowStatus.WAITING, WorkflowStatus.HALTED])
def test_wait_and_halt_resume_same_phase_and_preserve_versioned_log(
    store: SQLiteWorkflowStore, status: WorkflowStatus,
) -> None:
    initial = store.create("r1")
    paused = store.transition(TransitionEvent(run_id="r1", expected_version=0,
                                             phase=initial.phase, status=status,
                                             reason="Human review required"))
    with pytest.raises(TransitionDeniedError, match="resume-required"):
        store.transition(event(paused, Phase.RETRIEVE))
    resumed = store.transition(event(paused, Phase.AUTHORIZE))
    assert resumed.status is WorkflowStatus.ACTIVE and resumed.version == 2
    assert store.transition(event(resumed, Phase.RETRIEVE)).version == 3


@pytest.mark.parametrize("status", [WorkflowStatus.REJECTED, WorkflowStatus.FAILED,
                                     WorkflowStatus.CANCELLED])
def test_terminal_status_cannot_resume(store: SQLiteWorkflowStore, status: WorkflowStatus) -> None:
    store.create("r1")
    terminal = store.transition(TransitionEvent(run_id="r1", expected_version=0,
                                               phase=Phase.AUTHORIZE, status=status,
                                               reason="Stopped"))
    with pytest.raises(TransitionDeniedError, match="terminal-state"):
        store.transition(event(terminal, Phase.AUTHORIZE))


def test_noop_wrong_run_stale_version_and_duplicate_create_are_typed(
    store: SQLiteWorkflowStore,
) -> None:
    state = store.create("r1")
    with pytest.raises(RunExistsError):
        store.create("r1")
    with pytest.raises(RunNotFoundError):
        store.read("missing")
    with pytest.raises(TransitionDeniedError, match="no-change"):
        store.transition(event(state, Phase.AUTHORIZE))
    with pytest.raises(TransitionDeniedError, match="run-mismatch"):
        apply_transition(state, TransitionEvent(run_id="other", expected_version=0,
                                                phase=Phase.RETRIEVE))
    store.transition(event(state, Phase.RETRIEVE))
    with pytest.raises(CASConflictError):
        store.transition(event(state, Phase.RETRIEVE))


def test_same_version_concurrent_cas_has_exactly_one_winner(store: SQLiteWorkflowStore) -> None:
    request = event(store.create("r1"), Phase.RETRIEVE)
    barrier = Barrier(2, timeout=5)

    class SynchronizedStore(SQLiteWorkflowStore):
        def read(self, run_id: str) -> WorkflowState:
            state = super().read(run_id)
            barrier.wait()
            return state

    racing_store = SynchronizedStore(store.path)

    def attempt() -> str:
        try:
            racing_store.transition(request)
            return "winner"
        except CASConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(lambda _: attempt(), range(2)))
    assert sorted(outcomes) == ["conflict", "winner"]
    assert store.read("r1").version == 1
    assert len(store.events("r1")) == 1


def test_event_insert_failure_rolls_back_state_and_retry_succeeds(
    store: SQLiteWorkflowStore,
) -> None:
    state = store.create("r1")
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("CREATE TRIGGER interrupt_event BEFORE INSERT ON workflow_events "
                           "BEGIN SELECT RAISE(ABORT, 'injected interruption'); END")
    with pytest.raises(StoreError, match="injected interruption"):
        store.transition(event(state, Phase.RETRIEVE))
    assert SQLiteWorkflowStore(store.path).read("r1") == state
    assert store.events("r1") == ()
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("DROP TRIGGER interrupt_event")
    assert store.transition(event(state, Phase.RETRIEVE)).version == 1


def test_store_refuses_corrupted_snapshot(store: SQLiteWorkflowStore) -> None:
    store.create("r1")
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("UPDATE workflow_runs SET state_json = '{}' WHERE run_id = 'r1'")
    with pytest.raises(StoreError, match="invalid-state"):
        store.read("r1")


def test_store_revalidates_unchecked_model_copy_at_boundary(store: SQLiteWorkflowStore) -> None:
    state = store.create("r1")
    request = event(state, Phase.RETRIEVE).model_copy(update={"expected_version": -1})
    with pytest.raises(ValidationError):
        store.transition(request)
    assert store.read("r1") == state and store.events("r1") == ()


def test_completion_is_report_only_and_terminal(store: SQLiteWorkflowStore) -> None:
    initial = store.create("early")
    with pytest.raises(TransitionDeniedError, match="report-before-completion"):
        store.transition(TransitionEvent(run_id="early", expected_version=0,
                         phase=initial.phase, status=WorkflowStatus.COMPLETED))
    state = advance_to_lock(store)
    for phase in (Phase.REPLICATE, Phase.REPORT):
        state = store.transition(event(state, phase))
    completed = store.transition(TransitionEvent(run_id="r1", expected_version=state.version,
                                 phase=Phase.REPORT, status=WorkflowStatus.COMPLETED))
    with pytest.raises(TransitionDeniedError, match="terminal-state"):
        store.transition(event(completed, Phase.REPORT))
