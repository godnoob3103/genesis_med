import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from math import isfinite
from pathlib import Path

from pydantic import ValidationError

from genesis_med.schemas import TransitionEvent, WorkflowState

from .transition import CASConflictError, apply_transition


class StoreError(RuntimeError):
    pass


class RunNotFoundError(StoreError):
    pass


class RunExistsError(StoreError):
    pass


class SQLiteWorkflowStore:
    def __init__(self, path: Path, timeout_seconds: float = 5.0) -> None:
        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("positive-finite-timeout-required")
        self.path = path.resolve()
        self.timeout_seconds = timeout_seconds
        with self._connection() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS workflow_runs ("
                               "run_id TEXT PRIMARY KEY, "
                               "version INTEGER NOT NULL CHECK(version>=0), "
                               "state_json TEXT NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS workflow_events ("
                               "run_id TEXT NOT NULL REFERENCES workflow_runs(run_id), "
                               "version INTEGER NOT NULL CHECK(version>0), "
                               "event_json TEXT NOT NULL, "
                               "PRIMARY KEY(run_id, version))")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.path, timeout=self.timeout_seconds,
                                         isolation_level="IMMEDIATE")) as connection:
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("PRAGMA foreign_keys=ON")
                with connection:
                    yield connection
        except sqlite3.Error as error:
            raise StoreError(str(error)) from error

    def create(self, run_id: str) -> WorkflowState:
        state = WorkflowState(run_id=run_id)
        with self._connection() as connection:
            try:
                connection.execute("INSERT INTO workflow_runs(run_id,version,state_json) "
                                   "VALUES(?,?,?)", (state.run_id, 0, state.model_dump_json()))
            except sqlite3.IntegrityError as error:
                if error.sqlite_errorcode in (sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,
                                               sqlite3.SQLITE_CONSTRAINT_UNIQUE):
                    raise RunExistsError(run_id) from error
                raise
        return state

    def read(self, run_id: str) -> WorkflowState:
        with self._connection() as connection:
            row = connection.execute("SELECT version,state_json FROM workflow_runs WHERE run_id=?",
                                     (run_id,)).fetchone()
        if row is None:
            raise RunNotFoundError(run_id)
        try:
            state = WorkflowState.model_validate_json(row[1])
        except ValidationError as error:
            raise StoreError(f"invalid-state: {run_id}: {error}") from error
        if state.version != row[0] or state.run_id != run_id:
            raise StoreError(f"invalid-state: identity/version mismatch for {run_id}")
        return state

    def transition(self, event: TransitionEvent) -> WorkflowState:
        event = TransitionEvent.model_validate(event)
        state = apply_transition(self.read(event.run_id), event)
        with self._connection() as connection:
            cursor = connection.execute("UPDATE workflow_runs SET version=?,state_json=? "
                                        "WHERE run_id=? AND version=?",
                                        (state.version, state.model_dump_json(), event.run_id,
                                         event.expected_version))
            if cursor.rowcount != 1:
                raise CASConflictError(event.run_id, event.expected_version)
            connection.execute("INSERT INTO workflow_events(run_id,version,event_json) "
                               "VALUES(?,?,?)",
                               (event.run_id, state.version, event.model_dump_json()))
        return state

    def events(self, run_id: str) -> tuple[TransitionEvent, ...]:
        with self._connection() as connection:
            if connection.execute("SELECT 1 FROM workflow_runs WHERE run_id=?",
                                  (run_id,)).fetchone() is None:
                raise RunNotFoundError(run_id)
            rows = connection.execute("SELECT event_json FROM workflow_events WHERE run_id=? "
                                      "ORDER BY version", (run_id,)).fetchall()
        try:
            return tuple(TransitionEvent.model_validate_json(row[0]) for row in rows)
        except ValidationError as error:
            raise StoreError(f"invalid-event: {run_id}: {error}") from error
